#!/usr/bin/env python3
"""Front door of the browser workspace, on the one port the proxy tunnels.

- ``/`` and the noVNC library: the client page (static files).
- ``/files``: the Downloads folder, so files can be uploaded into the remote
  browser and downloaded from it. ``GET /files`` lists it together with what
  the workspace allows, ``GET /files/<name>`` downloads one file and
  ``PUT /files/<name>`` uploads one (the raw body is the file).
- ``POST /clipboard``: puts text on the remote browser's clipboard. Only the
  AI Factory controller calls it, after its DLP check (the panel's "send"
  when pasting into the workspace is otherwise closed); it needs the
  workspace's paste token, which the controller's proxy never forwards from
  a browser.
- ``GET /_aifactory/events``: clipboard changes seen while someone was
  connected, for the controller's browser.log: the text (its first
  ``MAX_EVENT_TEXT_CHARS`` characters), its length and SHA-256. Same token
  as ``POST /clipboard``. ``after`` acknowledges what the controller already
  recorded; ``boot`` tells it the container restarted.
- Any WebSocket upgrade: piped byte for byte to websockify, which listens on
  loopback only and bridges to the VNC socket.

Standard library only: the image's python3 comes with websockify.
"""

from __future__ import annotations

import collections
import hashlib
import hmac
import http.server
import json
import os
import secrets
import select
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

CHUNK = 1024 * 1024
# Chromium's partial downloads; they are not files yet.
PARTIAL_SUFFIXES = (".crdownload",)
UPLOAD_PREFIX = ".aifactory-upload-"
# A cross-site page cannot send a custom header without a CORS preflight.
WRITE_HEADER = "X-AIFactory-Files"
PASTE_TOKEN_HEADER = "X-AIFactory-Paste-Token"
MAX_PASTE_BYTES = 1024 * 1024
EVENTS_PATH = "/_aifactory/events"
# Kept until the controller collects them; the oldest go first.
MAX_EVENTS = 1000
EVENTS_PER_RESPONSE = 100
# One response stays well below the controller's 64 KB read limit; a single
# event (at most MAX_EVENT_TEXT_CHARS of text, JSON-escaped) always fits.
EVENTS_RESPONSE_BYTES = 48 * 1024
# Text kept per clipboard event; the length and SHA-256 cover all of it.
MAX_EVENT_TEXT_CHARS = 4000


def _direction(value: str | None, default: str) -> str:
    """Normalise a both/in/out/none switch; anything else means both."""
    value = (value or default).strip().lower()
    return value if value in {"both", "in", "out", "none"} else "both"


@dataclass(frozen=True)
class Config:
    web_root: Path
    files_dir: Path
    websocket_port: int
    clipboard: str = "out"
    files: str = "both"
    # Set per workspace by the worker; empty disables POST /clipboard.
    paste_token: str = ""
    clipboard_command: tuple[str, ...] = ("xclip", "-selection", "clipboard", "-in")
    # Prints the clipboard as text; fails while it is empty or holds no text.
    clipboard_read_command: tuple[str, ...] = (
        "xclip", "-selection", "clipboard", "-out", "-target", "UTF8_STRING",
    )
    clipboard_poll_seconds: float = 1.0

    @property
    def panel_paste(self) -> bool:
        return bool(self.paste_token)

    @property
    def can_upload(self) -> bool:
        return self.files in {"both", "in"}

    @property
    def can_download(self) -> bool:
        return self.files in {"both", "out"}

    @classmethod
    def from_env(cls) -> "Config":
        home = Path(os.environ.get("HOME", "/home/browser"))
        return cls(
            web_root=Path(os.environ.get("AIFACTORY_BROWSER_WEB_ROOT", "/opt/aifactory-browser/web")),
            files_dir=Path(os.environ.get("AIFACTORY_BROWSER_FILES_DIR", str(home / "Downloads"))),
            websocket_port=int(os.environ.get("AIFACTORY_BROWSER_WEBSOCKIFY_PORT", "6081")),
            # Defaults match entrypoint.sh.
            clipboard=_direction(os.environ.get("AIFACTORY_BROWSER_CLIPBOARD"), "out"),
            files=_direction(os.environ.get("AIFACTORY_BROWSER_FILES"), "both"),
            paste_token=os.environ.get("AIFACTORY_BROWSER_PASTE_TOKEN", ""),
        )


def log(message: str) -> None:
    print(f"aifactory-browser: {message}", file=sys.stderr, flush=True)


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


@dataclass
class State:
    """What the request handlers and the clipboard watcher share."""

    boot: str = field(default_factory=lambda: secrets.token_hex(8))
    lock: threading.Lock = field(default_factory=threading.Lock)
    # Open VNC WebSockets: the clipboard only leaves while someone watches.
    viewers: int = 0
    events: collections.deque = field(default_factory=lambda: collections.deque(maxlen=MAX_EVENTS))
    seq: int = 0
    dropped: int = 0
    # Panel pastes the controller already audited; not copies out.
    panel_pastes: collections.deque = field(default_factory=lambda: collections.deque(maxlen=20))

    def add_viewer(self, delta: int) -> None:
        with self.lock:
            self.viewers = max(0, self.viewers + delta)

    def has_viewers(self) -> bool:
        with self.lock:
            return self.viewers > 0

    def add_event(self, kind: str, **fields) -> dict:
        with self.lock:
            self.seq += 1
            if len(self.events) == self.events.maxlen:
                self.dropped += 1
            event = {"seq": self.seq, "ts": utc_now(), "type": kind, **fields}
            self.events.append(event)
            return event

    def take_events(self, after: int, boot: str) -> dict:
        """Forget what the controller acknowledged and return what follows."""
        with self.lock:
            if boot != self.boot:
                after = 0  # a cursor from before this container started
            while self.events and self.events[0]["seq"] <= after:
                self.events.popleft()
            pending, size = [], 0
            for event in self.events:
                event_bytes = len(json.dumps(event, ensure_ascii=False).encode("utf-8")) + 2
                if pending and (
                    len(pending) >= EVENTS_PER_RESPONSE or size + event_bytes > EVENTS_RESPONSE_BYTES
                ):
                    break
                pending.append(event)
                size += event_bytes
            return {
                "boot": self.boot,
                "events": pending,
                "more": len(self.events) > len(pending),
                "dropped": self.dropped,
            }


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class ClipboardWatcher(threading.Thread):
    """Records each new clipboard text while a viewer is connected.

    Xvnc hands the clipboard to the connected client whenever it changes
    (SendCutText), so a change seen here is text that can leave the
    workspace. Its first MAX_EVENT_TEXT_CHARS characters, length and SHA-256
    are kept until the controller collects them; the container log gets only
    the length and hash. Polling misses a copy that is replaced again within
    one interval.
    """

    def __init__(self, config: Config, state: State):
        super().__init__(name="clipboard-watcher", daemon=True)
        self.config = config
        self.state = state
        self.last: str | None = None
        self.stopped = threading.Event()

    def read(self) -> bytes | None:
        try:
            result = subprocess.run(
                self.config.clipboard_read_command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None
        return result.stdout

    def check(self) -> dict | None:
        """One poll; returns the event it recorded, if any."""
        if not self.state.has_viewers():
            return None
        data = self.read()
        # Empty, or not text (an image): keep the last value, so a read that
        # fails once does not report the same text twice.
        if not data:
            return None
        sha = digest(data)
        if sha == self.last:
            return None
        self.last = sha
        with self.state.lock:
            from_panel = sha in self.state.panel_pastes
        if from_panel:
            return None
        text = data.decode("utf-8", "replace")
        fields = {"chars": len(text), "bytes": len(data), "sha256": sha, "mode": self.config.clipboard,
                  "text": text[:MAX_EVENT_TEXT_CHARS]}
        if len(text) > MAX_EVENT_TEXT_CHARS:
            fields["text_truncated"] = True
        event = self.state.add_event("clipboard", **fields)
        log(f"clipboard changed: {len(text)} chars, sha256 {sha[:16]}")
        return event

    def run(self) -> None:
        while not self.stopped.wait(self.config.clipboard_poll_seconds):
            try:
                self.check()
            except Exception as exc:  # noqa: BLE001 - keep watching
                log(f"clipboard watcher: {exc}")


def clean_name(raw: str) -> str | None:
    """A plain file name inside the Downloads folder, or None."""
    name = urllib.parse.unquote(raw)
    if not name or name.startswith(".") or "/" in name or "\\" in name:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        return None
    if len(name.encode("utf-8", "surrogateescape")) > 255:
        return None
    return name


def content_disposition(name: str) -> str:
    fallback = "".join(
        char if 32 <= ord(char) < 127 and char not in '"\\;' else "_" for char in name
    )
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{urllib.parse.quote(name, safe='')}"


def numbered(name: str, index: int) -> str:
    """report.pdf -> report (1).pdf, the way browsers name a second copy."""
    stem, dot, suffix = name.rpartition(".")
    if not dot or not stem:
        return f"{name} ({index})"
    return f"{stem} ({index}).{suffix}"


def make_handler(config: Config, state: State):
    class Handler(http.server.SimpleHTTPRequestHandler):
        server_version = "aifactory-browser"
        sys_version = ""
        protocol_version = "HTTP/1.1"
        # Unbuffered: after a WebSocket upgrade no client bytes may be left
        # behind in a read buffer the pipe does not see.
        rbufsize = 0

        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(config.web_root), **kwargs)

        def log_message(self, format, *args):  # noqa: A002 - stdlib signature
            pass  # file transfers are logged explicitly; the rest is noise

        # ---- routing -------------------------------------------------
        def _route(self) -> str | None:
            """The file name part of /files/<name>, "" for /files, else None."""
            path = urllib.parse.urlsplit(self.path).path
            if path == "/files":
                return ""
            if path.startswith("/files/"):
                return path[len("/files/"):]
            return None

        def _is_upgrade(self) -> bool:
            return "websocket" in self.headers.get("Upgrade", "").lower()

        def do_GET(self):
            if self._is_upgrade():
                self._proxy_websocket()
                return
            if urllib.parse.urlsplit(self.path).path == EVENTS_PATH:
                self._events()
                return
            route = self._route()
            if route is None:
                super().do_GET()
            elif route == "":
                self._list_files()
            else:
                self._download(route)

        def do_HEAD(self):
            if self._route() is None:
                super().do_HEAD()
            else:
                self.send_error(405)

        def do_POST(self):
            self.close_connection = True
            if urllib.parse.urlsplit(self.path).path == "/clipboard":
                self._paste()
            else:
                self.send_error(405)

        def do_PUT(self):
            # A refused upload leaves its body unread on the connection.
            self.close_connection = True
            route = self._route()
            if not route:
                self.send_error(405)
                return
            self._upload(route)

        def list_directory(self, path):
            self.send_error(404)
            return None

        # ---- helpers -------------------------------------------------
        def _send_json(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _fail(self, status: int, message: str) -> None:
            self._send_json(status, {"error": message})

        def _write_allowed(self) -> bool:
            if self.headers.get(WRITE_HEADER) != "1":
                return False
            site = self.headers.get("Sec-Fetch-Site")
            return site in (None, "same-origin")

        # ---- files ---------------------------------------------------
        def _list_files(self) -> None:
            files = []
            if config.can_download:
                try:
                    entries = list(os.scandir(config.files_dir))
                except OSError:
                    entries = []
                for entry in entries:
                    if entry.name.startswith(".") or entry.name.endswith(PARTIAL_SUFFIXES):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    files.append({"name": entry.name, "size": info.st_size, "modified": int(info.st_mtime)})
                files.sort(key=lambda item: item["modified"], reverse=True)
            self._send_json(200, {
                "clipboard": config.clipboard,
                "panel_paste": config.panel_paste,
                "upload": config.can_upload,
                "download": config.can_download,
                "files": files,
            })

        def _download(self, raw: str) -> None:
            if not config.can_download:
                self._fail(403, "Dosya indirme bu workspace'te kapalı.")
                return
            name = clean_name(raw)
            if name is None:
                self._fail(400, "Geçersiz dosya adı.")
                return
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(config.files_dir / name, flags)
            except OSError:
                self._fail(404, "Dosya bulunamadı.")
                return
            with os.fdopen(fd, "rb") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode):
                    self._fail(404, "Dosya bulunamadı.")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(info.st_size))
                self.send_header("Content-Disposition", content_disposition(name))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                remaining = info.st_size
                while remaining > 0:
                    chunk = source.read(min(CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            log(f"file downloaded: {name} ({info.st_size} bytes)")

        def _upload(self, raw: str) -> None:
            if not config.can_upload:
                self._fail(403, "Dosya yükleme bu workspace'te kapalı.")
                return
            if not self._write_allowed():
                self._fail(403, "İstek reddedildi.")
                return
            name = clean_name(raw)
            if name is None:
                self._fail(400, "Geçersiz dosya adı.")
                return
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self._fail(411, "Dosya boyutu bilinmiyor.")
                return
            if length < 0:
                self._fail(400, "Geçersiz dosya boyutu.")
                return

            config.files_dir.mkdir(parents=True, exist_ok=True)
            received = 0
            try:
                fd, temporary_name = tempfile.mkstemp(prefix=UPLOAD_PREFIX, dir=config.files_dir)
            except OSError:
                self._fail(500, "Dosya kaydedilemedi.")
                return
            temporary = Path(temporary_name)
            try:
                with os.fdopen(fd, "wb") as target:
                    while received < length:
                        chunk = self.rfile.read(min(CHUNK, length - received))
                        if not chunk:
                            break
                        target.write(chunk)
                        received += len(chunk)
                if received != length:
                    self._fail(400, "Dosya eksik geldi.")
                    return
                final = self._claim_name(temporary, name)
            except OSError as exc:
                self._fail(507 if exc.errno == 28 else 500, "Dosya kaydedilemedi.")
                return
            finally:
                temporary.unlink(missing_ok=True)
            log(f"file uploaded: {final} ({received} bytes)")
            self._send_json(201, {"name": final, "size": received})

        def _token_ok(self) -> bool:
            """The controller's own request: the proxy never forwards the token."""
            supplied = self.headers.get(PASTE_TOKEN_HEADER, "")
            return bool(config.paste_token) and hmac.compare_digest(
                supplied.encode("utf-8"), config.paste_token.encode("utf-8")
            )

        def _events(self) -> None:
            if not self._token_ok():
                self._fail(403, "İstek reddedildi.")
                return
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            try:
                after = int(query.get("after", ["0"])[0])
            except ValueError:
                after = 0
            boot = query.get("boot", [""])[0]
            self._send_json(200, state.take_events(after, boot))

        def _paste(self) -> None:
            """Text from the controller (already DLP-checked) to the X clipboard."""
            if not self._token_ok():
                self._fail(403, "İstek reddedildi.")
                return
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self._fail(411, "Metin boyutu bilinmiyor.")
                return
            if not 0 < length <= MAX_PASTE_BYTES:
                self._fail(413, "Metin çok uzun.")
                return
            data = self.rfile.read(length)
            try:
                data.decode("utf-8")
            except UnicodeDecodeError:
                self._fail(400, "Metin UTF-8 değil.")
                return
            with state.lock:
                state.panel_pastes.append(digest(data))
            try:
                # xclip keeps serving the selection from a background child,
                # so its output must not be a pipe this call waits on.
                subprocess.run(
                    config.clipboard_command,
                    input=data,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=True,
                    timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                self._fail(500, "Metin tarayıcı panosuna konamadı.")
                return
            log(f"panel paste: {len(data)} bytes")
            self._send_json(200, {"bytes": len(data)})

        @staticmethod
        def _claim_name(temporary: Path, name: str) -> str:
            """Hard-link the upload under a free name; never overwrite a file."""
            for index in range(0, 1000):
                candidate = name if index == 0 else numbered(name, index)
                try:
                    os.link(temporary, config.files_dir / candidate)
                    return candidate
                except FileExistsError:
                    continue
            raise OSError("no free file name")

        # ---- VNC WebSocket -------------------------------------------
        def _proxy_websocket(self) -> None:
            try:
                upstream = socket.create_connection(("127.0.0.1", config.websocket_port), timeout=10)
            except OSError:
                self.send_error(502)
                return
            upstream.settimeout(None)
            self.close_connection = True
            head = [self.requestline]
            head += [f"{key}: {value}" for key, value in self.headers.items()]
            client = self.connection
            state.add_viewer(1)
            try:
                upstream.sendall(("\r\n".join(head) + "\r\n\r\n").encode("latin-1"))
                sockets = [client, upstream]
                while True:
                    readable, _, _ = select.select(sockets, [], [])
                    for source in readable:
                        data = source.recv(65536)
                        if not data:
                            return
                        (upstream if source is client else client).sendall(data)
            except OSError:
                pass
            finally:
                state.add_viewer(-1)
                upstream.close()

    return Handler


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    state: State


def make_server(config: Config, host: str, port: int, state: State | None = None) -> Server:
    state = state or State()
    server = Server((host, port), make_handler(config, state))
    server.state = state
    return server


def main() -> None:
    config = Config.from_env()
    port = int(os.environ.get("AIFACTORY_BROWSER_PORT", "6080"))
    server = make_server(config, "0.0.0.0", port)
    # With "none" nothing crosses in either direction (no SendCutText), and
    # without the token nobody could collect the events.
    watching = config.clipboard != "none" and config.panel_paste
    if watching:
        ClipboardWatcher(config, server.state).start()
    log(
        f"listening on {port} (clipboard: {config.clipboard}, files: {config.files}, "
        f"panel paste: {'on' if config.panel_paste else 'off'}, "
        f"clipboard audit: {'on' if watching else 'off'})"
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
