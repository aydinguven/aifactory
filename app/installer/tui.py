"""Animated terminal UI for the interactive installer.

``create_ui`` (app/installer/ui.py) picks this class only on a capable
terminal; automation, pipes and the root updater keep the plain
:class:`InstallerUI` and its unchanged output. deploy/aifactory-tui.sh draws
the splash and the bootstrap steps in the same visual language and passes the
detected colour depth and glyph set on through the environment.

Only the standard library is used: the installer runs before the virtualenv
exists.
"""

from __future__ import annotations

import collections
import os
import re
import select
import sys
import tempfile
import textwrap
import threading
import time
from contextlib import contextmanager

from app.installer.ui import InstallerUI

try:  # POSIX terminals only; create_ui falls back to the plain UI otherwise.
    import termios
    import tty
except ImportError:  # pragma: no cover - not reachable on supported hosts
    termios = None
    tty = None


DEFAULT_LOG = "/var/log/aifactory-setup.log"
LOG_ENV = "AIFACTORY_SETUP_LOG"
SPLASH_ENV = "AIFACTORY_TUI_SPLASH"

_PALETTES = {
    "truecolor": {
        "brand": "38;2;230;0;57",
        "gold": "38;2;223;207;138",
        "ok": "38;2;63;185;80",
        "warn": "38;2;219;171;9",
        "muted": "38;2;125;133;144",
        "glow": "1;38;2;245;200;66",
    },
    "256": {
        "brand": "38;5;160",
        "gold": "38;5;186",
        "ok": "38;5;71",
        "warn": "38;5;178",
        "muted": "38;5;245",
        "glow": "1;38;5;221",
    },
    "16": {
        "brand": "31",
        "gold": "33",
        "ok": "32",
        "warn": "33",
        "muted": "2",
        "glow": "1;33",
    },
    "none": {"brand": "", "gold": "", "ok": "", "warn": "", "muted": "2", "glow": "1"},
}

_GLYPHS = {
    "unicode": {
        "bar": "│",
        "active": "◆",
        "done": "◇",
        "ok": "✓",
        "fail": "✗",
        "warn": "▲",
        "end": "└",
        "dot": "·",
        "pointer": "›",
        "on": "●",
        "off": "○",
        "ellipsis": "…",
        "mask": "•",
        "cursor": "▏",
        "fill": "━",
        "head": "╸",
        "rest": "─",
        "spinner": "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏",
        "move": "↑/↓",
        "toggle": "←/→",
        "tagline": "Yapay Zeka Geliştirme Platformu",
    },
    "ascii": {
        "bar": "|",
        "active": "*",
        "done": "o",
        "ok": "+",
        "fail": "x",
        "warn": "!",
        "end": "`",
        "dot": "-",
        "pointer": ">",
        "on": "(*)",
        "off": "( )",
        "ellipsis": "...",
        "mask": "*",
        "cursor": "_",
        "fill": "=",
        "head": ">",
        "rest": "-",
        "spinner": "|/-\\",
        "move": "up/down",
        "toggle": "left/right",
        "tagline": "Yapay Zeka Gelistirme Platformu",
    },
}

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-_]")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

HIDE_CURSOR = "\x1b[?25l"
SHOW_CURSOR = "\x1b[?25h"


def detect_color(environment: dict[str, str] | None = None) -> str:
    env = os.environ if environment is None else environment
    forwarded = env.get("AIFACTORY_TUI_COLOR", "")
    if forwarded in _PALETTES:
        return forwarded
    if env.get("NO_COLOR"):
        return "none"
    if env.get("COLORTERM", "") in {"truecolor", "24bit"}:
        return "truecolor"
    if "256color" in env.get("TERM", ""):
        return "256"
    return "16"


def detect_glyphs(stream=None, environment: dict[str, str] | None = None) -> str:
    env = os.environ if environment is None else environment
    forwarded = env.get("AIFACTORY_TUI_GLYPHS", "")
    if forwarded in _GLYPHS:
        return forwarded
    encoding = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
    # The Linux virtual console has neither Braille nor most symbols.
    if encoding == "utf8" and env.get("TERM", "") != "linux":
        return "unicode"
    return "ascii"


def format_elapsed(seconds: float) -> str:
    whole = int(seconds)
    if whole >= 60:
        return f"{whole // 60}m {whole % 60:02d}s"
    return f"{whole}s"


def clean_output_line(text: str) -> str:
    """One line of command output, safe to print inside the UI."""
    text = text.rsplit("\r", 1)[-1]
    return _CONTROL.sub("", _ANSI.sub("", text)).replace("\t", " ").rstrip()


class Style:
    def __init__(self, color: str, glyphs: str):
        self.color = color if color in _PALETTES else "none"
        self.glyph_set = glyphs if glyphs in _GLYPHS else "ascii"
        self.palette = _PALETTES[self.color]
        self.glyphs = _GLYPHS[self.glyph_set]

    def paint(self, text: str, *names: str) -> str:
        codes = []
        for name in names:
            code = "1" if name == "bold" else self.palette.get(name, "")
            if code:
                codes.append(code)
        if not codes or not text:
            return text
        return f"\x1b[{';'.join(codes)}m{text}\x1b[0m"

    def __getattr__(self, name: str) -> str:
        try:
            return self.__dict__["glyphs"][name]
        except KeyError:
            raise AttributeError(name) from None


class TerminalUI(InstallerUI):
    """Arrow-key menus, inline prompts and a live view of the running plan."""

    FRAME_SECONDS = 0.08

    def __init__(
        self,
        *,
        stream=None,
        input_fd: int | None = None,
        color: str | None = None,
        glyphs: str | None = None,
        animate: bool | None = None,
        show_header: bool | None = None,
    ):
        super().__init__(secret_fn=self._secret)
        self.stream = stream or sys.stdout
        self.output = self.stream
        self.style = Style(
            color or detect_color(), glyphs or detect_glyphs(self.stream)
        )
        self.animate = (
            os.environ.get("AIFACTORY_NO_ANIMATION") != "1"
            if animate is None
            else animate
        )
        if input_fd is None:
            try:
                input_fd = sys.stdin.fileno()
            except (AttributeError, OSError, ValueError):
                input_fd = -1
        self.input_fd = input_fd
        self.keys = bool(termios) and input_fd >= 0 and os.isatty(input_fd)
        self.log_path = ""
        self._cursor_hidden = False
        if show_header is None:
            show_header = os.environ.get(SPLASH_ENV) != "1"
        if show_header:
            self._header()
            # A delegated installer continues under this header.
            os.environ[SPLASH_ENV] = "1"

    # --- drawing -----------------------------------------------------------

    def _emit(self, text: str) -> None:
        self.stream.write(text)
        self.stream.flush()

    def _line(self, text: str = "") -> None:
        self._emit(text + "\n")

    def _columns(self, fd: int | None = None) -> int:
        try:
            columns = os.get_terminal_size(
                self.stream.fileno() if fd is None else fd
            ).columns
        except (AttributeError, OSError, ValueError):
            columns = 80
        return max(40, columns)

    def _fit(self, text: str, width: int) -> str:
        if width <= 0:
            return ""
        if len(text) <= width:
            return text
        ellipsis = self.style.ellipsis
        return text[: max(0, width - len(ellipsis))] + ellipsis

    def _gutter(self, glyph: str, *colors: str) -> str:
        return f"  {self.style.paint(glyph, *colors)}  "

    def _bar_prefix(self) -> str:
        return self._gutter(self.style.bar, "muted")

    def _bar(self, text: str = "") -> None:
        prefix = self._bar_prefix()
        self._line(prefix + text if text else prefix.rstrip())

    def _header(self) -> None:
        paint = self.style.paint
        self._line()
        self._line(
            "  "
            + paint("TCMB ", "bold")
            + paint("AI FACTORY", "brand", "bold")
            + paint(f"  {self.style.dot}  Setup", "muted")
        )
        self._line("  " + paint(self.style.tagline, "muted"))
        self._line()

    def _hide_cursor(self) -> None:
        self._cursor_hidden = True
        self._emit(HIDE_CURSOR)

    def _show_cursor(self) -> None:
        if self._cursor_hidden:
            self._cursor_hidden = False
            self._emit(SHOW_CURSOR)

    def _redraw(self, lines: list[str], drawn: int) -> int:
        """Replace the last ``drawn`` lines with ``lines``."""
        text = (f"\x1b[{drawn}A" if drawn else "") + "\r\x1b[J"
        self._emit(text + "".join(line + "\n" for line in lines))
        return len(lines)

    def _answered(self, label: str, answer: str, *, muted: bool = False) -> str:
        width = self._columns() - 6
        label = self._fit(label, width)
        answer = self._fit(answer, max(8, width - len(label) - 3))
        paint = self.style.paint
        return (
            self._gutter(self.style.done, "muted")
            + paint(f"{label} {self.style.dot} ", "muted")
            + (paint(answer, "muted") if muted else answer)
        )

    def _head(self, label: str) -> str:
        return self._gutter(self.style.active, "brand") + self.style.paint(
            self._fit(label, self._columns() - 6), "bold"
        )

    def _block(self, glyph: str, color: str, text: str) -> None:
        """A message with its own marker; later lines hang under the bar."""
        width = self._columns() - 8
        first = True
        for paragraph in text.splitlines() or [""]:
            for line in textwrap.wrap(paragraph, width) or [""]:
                if first:
                    self._line(self._gutter(glyph, color) + self.style.paint(line, "bold"))
                    first = False
                else:
                    self._bar(line)

    # --- output ------------------------------------------------------------

    def write(self, message: str = "") -> None:
        text = str(message)
        if text.startswith("\n"):
            self._bar()
            text = text.lstrip("\n")
        if text.startswith("ERROR: "):
            self._bar()
            self._block(self.style.fail, "brand", text[len("ERROR: "):])
            if self.log_path:
                self._bar(self.style.paint(f"Full output: {self.log_path}", "muted"))
            self._line(self._gutter(self.style.end, "muted").rstrip())
            return
        if text.startswith("WARNING: "):
            self._block(self.style.warn, "warn", text[len("WARNING: "):])
            return
        width = self._columns() - 8
        for paragraph in text.splitlines() or [""]:
            for line in textwrap.wrap(paragraph, width) or [""]:
                self._bar(line)

    def data(self, text: str) -> None:
        # Machine-readable output stays copyable: no gutter, no wrapping.
        self._line(text)

    def show_plan(self, title: str, lines: list[str]) -> None:
        self._bar()
        self._line(self._head(title))
        self._bar()
        width = self._columns() - 12
        digits = len(str(len(lines)))
        for index, line in enumerate(lines, start=1):
            number = self.style.paint(str(index).rjust(digits), "muted")
            self._bar(f"{number}  {self._fit(line, width)}")
        self._bar()

    def summary(self, title: str, rows: list[tuple[str, str]]) -> None:
        paint = self.style.paint
        self._bar()
        self._line(self._gutter(self.style.active, "gold") + paint(title, "bold"))
        self._bar()
        width = max((len(key) for key, _ in rows), default=0)
        for key, value in rows:
            self._bar(f"{paint(key.ljust(width), 'muted')}  {value}")
        self._line(self._gutter(self.style.end, "muted").rstrip())

    def close(self) -> None:
        self._show_cursor()

    # --- keyboard ----------------------------------------------------------

    @contextmanager
    def _key_mode(self):
        saved = termios.tcgetattr(self.input_fd)
        try:
            # cbreak keeps ISIG: Ctrl-C still raises KeyboardInterrupt.
            # TCSANOW keeps keys typed ahead of the prompt.
            tty.setcbreak(self.input_fd, termios.TCSANOW)
            self._hide_cursor()
            yield
        finally:
            termios.tcsetattr(self.input_fd, termios.TCSANOW, saved)
            self._show_cursor()

    def _read_byte(self) -> bytes:
        data = os.read(self.input_fd, 1)
        if not data:
            raise EOFError
        return data

    def _read_key(self) -> str:
        data = self._read_byte()
        if data == b"\x1b":
            sequence = b""
            while len(sequence) < 12 and select.select([self.input_fd], [], [], 0.03)[0]:
                sequence += self._read_byte()
                if len(sequence) == 1 and sequence not in (b"[", b"O"):
                    break
                if len(sequence) >= 2 and (
                    sequence[:1] == b"O" or 0x40 <= sequence[-1] <= 0x7E
                ):
                    break
            return {
                b"[A": "up",
                b"OA": "up",
                b"[B": "down",
                b"OB": "down",
                b"[C": "right",
                b"OC": "right",
                b"[D": "left",
                b"OD": "left",
                b"[H": "home",
                b"[F": "end",
            }.get(sequence, "")
        if data in (b"\r", b"\n"):
            return "enter"
        if data in (b"\x7f", b"\x08"):
            return "backspace"
        if data == b"\x03":
            raise KeyboardInterrupt
        if data == b"\x04":
            raise EOFError
        if data == b"\x15":
            return "clear"
        if data == b"\x17":
            return "word"
        if data == b"\t":
            return "tab"
        first = data[0]
        extra = 0
        if first >= 0xF0:
            extra = 3
        elif first >= 0xE0:
            extra = 2
        elif first >= 0xC0:
            extra = 1
        for _ in range(extra):
            data += self._read_byte()
        character = data.decode("utf-8", "replace")
        return character if character.isprintable() else ""

    # --- prompts -----------------------------------------------------------

    def choose(self, title: str, options: list[tuple[str, str]], default: int = 1) -> str:
        if not self.keys:
            return super().choose(title, options, default)
        style = self.style
        index = min(max(default, 1), len(options)) - 1
        width = self._columns() - 28
        hint = f"{style.move} to move, enter to select"
        drawn = 0
        with self._key_mode():
            while True:
                lines = [self._head(title)]
                for position, (_, label) in enumerate(options):
                    selected = position == index
                    pointer = style.paint(style.pointer, "brand") if selected else " "
                    number = style.paint(str(position + 1), "muted")
                    text = self._fit(label, width)
                    text = style.paint(text, "bold") if selected else text
                    suffix = (
                        style.paint(" (recommended)", "muted")
                        if position == default - 1
                        else ""
                    )
                    lines.append(f"{self._bar_prefix()}{pointer} {number}  {text}{suffix}")
                lines.append(self._bar_prefix() + style.paint(hint, "muted"))
                drawn = self._redraw(lines, drawn)
                key = self._read_key()
                if key == "enter":
                    break
                if key in {"up", "k"}:
                    index = (index - 1) % len(options)
                elif key in {"down", "j", "tab"}:
                    index = (index + 1) % len(options)
                elif key == "home":
                    index = 0
                elif key == "end":
                    index = len(options) - 1
                elif key.isdigit() and 1 <= int(key) <= len(options):
                    index = int(key) - 1
            self._redraw([self._answered(title, options[index][1])], drawn)
        return options[index][0]

    def _edit(self, label: str, *, default: str = "", mask: bool = False) -> str:
        style = self.style
        buffer: list[str] = []
        drawn = 0
        with self._key_mode():
            while True:
                room = self._columns() - 9
                if buffer:
                    shown = style.mask * len(buffer) if mask else "".join(buffer)
                    if len(shown) > room:
                        shown = style.ellipsis + shown[-(room - len(style.ellipsis)):]
                    field = shown + style.paint(style.cursor, "brand")
                    hint = "enter to confirm"
                else:
                    field = style.paint(style.cursor, "brand") + style.paint(
                        self._fit(default, room), "muted"
                    )
                    hint = (
                        "enter keeps the default, tab edits it"
                        if default
                        else "type a value, enter to confirm"
                    )
                drawn = self._redraw(
                    [
                        self._head(label),
                        self._bar_prefix() + field,
                        self._bar_prefix() + style.paint(hint, "muted"),
                    ],
                    drawn,
                )
                key = self._read_key()
                if key == "enter":
                    break
                if key == "backspace":
                    if buffer:
                        buffer.pop()
                elif key == "clear":
                    buffer.clear()
                elif key == "word":
                    while buffer and buffer[-1] == " ":
                        buffer.pop()
                    while buffer and buffer[-1] != " ":
                        buffer.pop()
                elif key == "tab":
                    if not buffer and default and not mask:
                        buffer.extend(default)
                elif len(key) == 1:
                    buffer.append(key)
            value = "".join(buffer)
            if mask:
                answer, muted = (style.mask * 8 if value else "(empty)"), not value
            elif value.strip():
                answer, muted = value.strip(), False
            else:
                answer, muted = (default or "(none)"), not default
            self._redraw([self._answered(label, answer, muted=muted)], drawn)
        return value

    def ask(self, label: str, default: str = "") -> str:
        if not self.keys:
            return super().ask(label, default)
        return self._edit(label, default=default).strip() or default

    def _secret(self, prompt: str) -> str:
        if not self.keys:
            import getpass

            return getpass.getpass(prompt)
        return self._edit(prompt.strip().rstrip(":"), mask=True)

    def confirm(self, label: str, default: bool = True) -> bool:
        if not self.keys:
            return super().confirm(label, default)
        style = self.style
        answer = default
        drawn = 0
        hint = f"{style.toggle} to change, enter to confirm (y/n)"
        with self._key_mode():
            while True:
                choices = []
                for value, text in ((True, "Yes"), (False, "No")):
                    if value == answer:
                        choices.append(
                            style.paint(style.on, "brand") + " " + style.paint(text, "bold")
                        )
                    else:
                        choices.append(style.paint(f"{style.off} {text}", "muted"))
                drawn = self._redraw(
                    [
                        self._head(label),
                        self._bar_prefix() + "   ".join(choices),
                        self._bar_prefix() + style.paint(hint, "muted"),
                    ],
                    drawn,
                )
                key = self._read_key().lower()
                if key == "enter":
                    break
                if key == "y":
                    answer = True
                    break
                if key == "n":
                    answer = False
                    break
                if key in {"left", "right", "up", "down", "tab", "h", "l", "j", "k"}:
                    answer = not answer
            self._redraw([self._answered(label, "Yes" if answer else "No")], drawn)
        return answer

    # --- running a plan ----------------------------------------------------

    def _open_log(self):
        """The setup log that receives command output while a plan runs."""
        path = os.environ.get(LOG_ENV) or DEFAULT_LOG
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(path, flags, 0o600)
        except OSError:
            try:
                descriptor, path = tempfile.mkstemp(
                    prefix="aifactory-setup.", suffix=".log"
                )
            except OSError:
                return None
        self.log_path = path
        os.environ[LOG_ENV] = path
        return os.fdopen(descriptor, "ab", buffering=0)

    def run_plan(self, plan) -> None:
        started = time.monotonic()
        self._bar()
        with _LivePlan(self, plan) as live:
            plan.execute(observer=live)
        self._bar()
        self._line(
            self._gutter(self.style.ok, "ok")
            + self.style.paint(f"{plan.title} completed successfully", "bold")
            + self.style.paint(
                f"  {self.style.dot}  {format_elapsed(time.monotonic() - started)}",
                "muted",
            )
        )


class _LivePlan:
    """Draws the running step of a plan and keeps command output off screen.

    While the plan runs, stdout and stderr of this process (and so of every
    command it starts) point at a pipe. A reader thread copies the pipe to the
    setup log and remembers the last lines; a renderer thread animates the
    current step on the real terminal. Finished steps are printed once and
    scroll away normally, so the live area is only a few lines high.

    The hooks are called by ``InstallPlan.execute`` on the main thread.
    """

    LIVE_LINES = 4

    def __init__(self, ui: TerminalUI, plan):
        self.ui = ui
        self.style = ui.style
        self.total = len(plan.steps)
        self.done = 0
        self.label = ""
        self.step_began = 0.0
        self.started = time.monotonic()
        self.frame = 0
        self.drawn = 0
        self.failed_drawn = False
        self.rolling_back = False
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.quiet = threading.Event()
        self.read_end = -1
        self.tail: collections.deque[str] = collections.deque(maxlen=200)
        self.partial = ""
        self.log = None
        self.terminal = -1
        self.saved: tuple[int, int] | None = None
        self.reader: threading.Thread | None = None
        self.renderer: threading.Thread | None = None

    # --- terminal and capture ----------------------------------------------

    def __enter__(self) -> "_LivePlan":
        self.ui.stream.flush()
        sys.stdout.flush()
        sys.stderr.flush()
        self.terminal = os.dup(self.ui.stream.fileno())
        self.log = self.ui._open_log()
        try:
            read_end, write_end = os.pipe()
            self.saved = (os.dup(1), os.dup(2))
            os.dup2(write_end, 1)
            os.dup2(write_end, 2)
            os.close(write_end)
        except OSError:
            # Without the capture the commands simply print as they always did.
            self.saved = None
        else:
            self.read_end = read_end
            self.reader = threading.Thread(
                target=self._pump, args=(read_end,), daemon=True
            )
            self.reader.start()
        self._put(HIDE_CURSOR)
        if self.ui.animate:
            self.renderer = threading.Thread(target=self._animate, daemon=True)
            self.renderer.start()
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        self.stop.set()
        if self.renderer is not None:
            self.renderer.join(timeout=2)
        if self.saved is not None:
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except (OSError, ValueError):
                pass
            os.dup2(self.saved[0], 1)
            os.dup2(self.saved[1], 2)
            os.close(self.saved[0])
            os.close(self.saved[1])
            if self.reader is not None:
                # A command may have left a child holding the pipe; do not wait.
                self.reader.join(timeout=2)
        with self.lock:
            self._clear()
            if exc_type is not None and not self.failed_drawn and self.label:
                interrupted = issubclass(exc_type, KeyboardInterrupt)
                self._draw_failure(interrupted=interrupted)
            self._put(SHOW_CURSOR)
        if self.log is not None:
            try:
                self.log.close()
            except OSError:
                pass
        os.close(self.terminal)
        return False

    def _put(self, text: str) -> None:
        try:
            os.write(self.terminal, text.encode("utf-8", "replace"))
        except OSError:
            pass

    def _pump(self, read_end: int) -> None:
        try:
            while True:
                if not select.select([read_end], [], [], 0.05)[0]:
                    self.quiet.set()
                    continue
                self.quiet.clear()
                data = os.read(read_end, 65536)
                if not data:
                    break
                if self.log is not None:
                    try:
                        self.log.write(data)
                    except (OSError, ValueError):
                        pass
                self._remember(data.decode("utf-8", "replace"))
        except OSError:
            pass
        finally:
            self.read_end = -1
            self.quiet.set()
            os.close(read_end)

    def _settle(self) -> None:
        """Wait until the reader has seen everything a finished command wrote."""
        if self.read_end < 0:
            return
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except (OSError, ValueError):
            pass
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            read_end = self.read_end
            if read_end < 0:
                return
            try:
                pending = bool(select.select([read_end], [], [], 0)[0])
            except (OSError, ValueError):
                return
            if not pending and self.quiet.is_set():
                return
            time.sleep(0.01)

    def _remember(self, text: str) -> None:
        with self.lock:
            *lines, self.partial = (self.partial + text).split("\n")
            for line in lines:
                line = clean_output_line(line)
                if line:
                    self.tail.append(line)

    def _last_line(self) -> str:
        partial = clean_output_line(self.partial)
        if partial:
            return partial
        return self.tail[-1] if self.tail else ""

    # --- drawing -----------------------------------------------------------

    def _clear(self) -> None:
        if self.drawn:
            self._put(f"\x1b[{self.drawn}A\r\x1b[J")
            self.drawn = 0

    def _permanent(self, line: str) -> None:
        self._clear()
        self._put(line + "\n")

    def _progress(self, columns: int) -> str:
        style = self.style
        width = max(10, min(36, columns - 40))
        filled = width * self.done // max(1, self.total)
        cells = []
        glow = self.frame % (width + 14) if self.ui.animate else -1
        for position in range(width):
            if position < filled:
                color = "glow" if position in (glow, glow - 1) else "brand"
                cells.append(style.paint(style.fill, color))
            elif position == filled and filled:
                cells.append(style.paint(style.head, "brand"))
            else:
                cells.append(style.paint(style.rest, "muted"))
        counter = f"  {min(self.done + 1, self.total)}/{self.total}"
        total = style.paint(
            f"  {style.dot}  {format_elapsed(time.monotonic() - self.started)}", "muted"
        )
        return "".join(cells) + counter + total

    def _draw(self) -> None:
        if not self.label:
            return
        style = self.style
        ui = self.ui
        columns = ui._columns(self.terminal)
        prefix = ui._bar_prefix()
        elapsed = format_elapsed(time.monotonic() - self.step_began)
        label = ui._fit(self.label, columns - 12 - len(elapsed))
        if ui.animate:
            spinner = style.spinner[self.frame % len(style.spinner)]
            # A highlight travels across the label while the step runs.
            position = self.frame % (len(label) + 12) - 3
            start, end = max(0, position), max(0, position + 3)
            shown = label[:start] + style.paint(label[start:end], "glow") + label[end:]
        else:
            spinner = style.dot
            shown = label
        marker = "warn" if self.rolling_back else "brand"
        lines = [
            f"{prefix}{style.paint(spinner, marker)} {shown}  {style.paint(elapsed, 'muted')}",
            f"{prefix}  {style.paint(ui._fit(self._last_line(), columns - 10), 'muted')}",
            prefix.rstrip(),
            prefix + self._progress(columns),
        ]
        text = (f"\x1b[{self.drawn}A" if self.drawn else "") + "\r"
        self._put(text + "".join(f"\x1b[2K{line}\n" for line in lines))
        self.drawn = len(lines)

    def _animate(self) -> None:
        while not self.stop.wait(TerminalUI.FRAME_SECONDS):
            try:
                with self.lock:
                    self.frame += 1
                    self._draw()
            except Exception:  # noqa: BLE001 - drawing must never stop an install
                return

    def _draw_failure(self, *, interrupted: bool = False) -> None:
        style = self.style
        ui = self.ui
        prefix = ui._bar_prefix()
        elapsed = format_elapsed(time.monotonic() - self.step_began)
        columns = ui._columns(self.terminal)
        verdict = "interrupted" if interrupted else "failed"
        self._permanent(
            f"{prefix}{style.paint(style.fail, 'warn' if interrupted else 'brand')} "
            f"{ui._fit(self.label, columns - 30)}  "
            f"{style.paint(f'{verdict} after {elapsed}', 'muted')}"
        )
        self.failed_drawn = True
        if interrupted:
            return
        partial = clean_output_line(self.partial)
        recent = [*self.tail, *([partial] if partial else [])][-12:]
        if recent:
            self._put(prefix.rstrip() + "\n")
            for line in recent:
                self._put(
                    f"{prefix}  {style.paint(ui._fit(line, columns - 10), 'muted')}\n"
                )

    # --- plan hooks --------------------------------------------------------

    def step_started(self, index: int, total: int, step) -> None:
        with self.lock:
            self.total = total
            self.done = index
            self.label = step.description
            self.step_began = time.monotonic()
            self.tail.clear()
            self.partial = ""
            if self.log is not None:
                try:
                    self.log.write(f"\n--- {step.description}\n".encode("utf-8"))
                except (OSError, ValueError):
                    pass
            self._draw()

    def step_finished(self, index: int, total: int, step) -> None:
        style = self.style
        with self.lock:
            seconds = time.monotonic() - self.step_began
            # Instant steps need no timing.
            elapsed = format_elapsed(seconds) if seconds >= 1 else ""
            columns = self.ui._columns(self.terminal)
            self._permanent(
                f"{self.ui._bar_prefix()}{style.paint(style.ok, 'ok')} "
                f"{self.ui._fit(step.description, columns - 16)}  "
                f"{style.paint(elapsed, 'muted')}".rstrip()
            )
            self.done = index + 1
            self.label = ""

    def step_failed(self, index: int, total: int, step, error: BaseException) -> None:
        # The failed command has exited; its last words may still be in the pipe.
        self._settle()
        with self.lock:
            self._draw_failure()
            self.label = ""

    def rollback_started(self) -> None:
        with self.lock:
            self.rolling_back = True
            self.label = "Rolling back to the previous release"
            self.step_began = time.monotonic()
            self.tail.clear()
            self.partial = ""
            self._draw()

    def rollback_finished(self, succeeded: bool) -> None:
        style = self.style
        with self.lock:
            elapsed = format_elapsed(time.monotonic() - self.step_began)
            if succeeded:
                marker = style.paint(style.ok, "warn")
                text = "Rolled back to the previous release"
            else:
                marker = style.paint(style.fail, "brand")
                text = "Automatic rollback failed"
            self._permanent(
                f"{self.ui._bar_prefix()}{marker} {text}  {style.paint(elapsed, 'muted')}"
            )
            self.label = ""
