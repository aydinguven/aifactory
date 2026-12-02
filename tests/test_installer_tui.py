"""Terminal UI of the installer: selection rules, prompts, the live plan view
and the shell bootstrap helpers. Everything runs on a pseudo-terminal."""

from __future__ import annotations

import io
import os
import pty
import re
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path

import pytest

from app.installer.engine import InstallPlan, PlanStep
from app.installer.platform import InstallerError
from app.installer.tui import TerminalUI, clean_output_line, format_elapsed
from app.installer.ui import InstallerUI, create_ui

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TUI_SCRIPT = PROJECT_ROOT / "deploy" / "aifactory-tui.sh"


def _text(screen: str) -> str:
    """What is left on screen once colours and cursor movement are removed."""
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", screen)


class Terminal:
    """A pseudo-terminal whose output is collected in the background."""

    def __init__(self):
        self.master, self.slave = pty.openpty()
        # Keys are typed before the prompt reads them; a real terminal would
        # echo that type-ahead, which is not what these tests look at.
        attributes = termios.tcgetattr(self.slave)
        attributes[3] &= ~termios.ECHO
        termios.tcsetattr(self.slave, termios.TCSANOW, attributes)
        self.stream = os.fdopen(os.dup(self.slave), "w", encoding="utf-8")
        self.chunks: list[bytes] = []
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        while True:
            try:
                data = os.read(self.master, 65536)
            except OSError:
                return
            if not data:
                return
            self.chunks.append(data)

    def type(self, keys: bytes) -> None:
        os.write(self.master, keys)

    def type_after(self, shown: bytes, keys: bytes) -> None:
        """Type once ``shown`` is on screen, i.e. while the prompt reads keys.

        Control keys such as Ctrl-D mean something else to the terminal
        driver until the prompt has switched it to single-key input.
        """

        def wait() -> None:
            deadline = time.monotonic() + 10
            while shown not in b"".join(self.chunks) and time.monotonic() < deadline:
                time.sleep(0.01)
            os.write(self.master, keys)

        threading.Thread(target=wait, daemon=True).start()

    def close(self) -> str:
        self.stream.close()
        os.close(self.slave)
        self.reader.join(timeout=5)
        os.close(self.master)
        return _text(b"".join(self.chunks).decode("utf-8", "replace"))

    def ui(self, **options) -> TerminalUI:
        options.setdefault("color", "none")
        options.setdefault("glyphs", "ascii")
        options.setdefault("animate", False)
        options.setdefault("show_header", False)
        return TerminalUI(stream=self.stream, input_fd=self.slave, **options)


@pytest.fixture
def terminal():
    value = Terminal()
    try:
        yield value
    finally:
        if not value.stream.closed:
            value.close()


def test_plain_ui_without_a_terminal(monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(sys, "stdout", io.StringIO())

    assert type(create_ui()) is InstallerUI


def test_plain_ui_on_request_or_dumb_terminal(monkeypatch, terminal):
    monkeypatch.setattr(sys, "stdout", terminal.stream)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("AIFACTORY_PLAIN", raising=False)

    assert type(create_ui(plain=True)) is InstallerUI
    monkeypatch.setenv("AIFACTORY_PLAIN", "1")
    assert type(create_ui()) is InstallerUI
    monkeypatch.delenv("AIFACTORY_PLAIN")
    monkeypatch.setenv("TERM", "dumb")
    assert type(create_ui()) is InstallerUI


def test_terminal_ui_on_a_terminal(monkeypatch, terminal):
    monkeypatch.setattr(sys, "stdout", terminal.stream)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("AIFACTORY_TUI_SPLASH", "1")
    monkeypatch.delenv("AIFACTORY_PLAIN", raising=False)

    assert isinstance(create_ui(), TerminalUI)


def test_menu_follows_arrows_and_numbers(terminal):
    ui = terminal.ui()
    options = [("a", "Alpha"), ("b", "Beta"), ("c", "Gamma")]

    terminal.type(b"\x1b[B\x1b[B\x1b[A\r")
    assert ui.choose("Pick", options) == "b"
    terminal.type(b"3\r")
    assert ui.choose("Pick", options) == "c"
    terminal.type(b"\r")
    assert ui.choose("Pick", options, default=2) == "b"

    screen = terminal.close()
    assert "Pick - Beta" in screen
    assert "Pick - Gamma" in screen


def test_text_prompt_default_edit_and_secret(terminal):
    ui = terminal.ui()

    terminal.type(b"\r")
    assert ui.ask("URL", "http://127.0.0.1") == "http://127.0.0.1"
    terminal.type(b"  worker-01x\x7f \r")
    assert ui.ask("Name", "default") == "worker-01"
    terminal.type(b"\t:8443\r")
    assert ui.ask("URL", "https://host") == "https://host:8443"
    terminal.type(b"s3cret pass\r")
    assert ui.secret("Password: ") == "s3cret pass"

    screen = terminal.close()
    assert "s3cret" not in screen
    assert "Password - ********" in screen


def test_confirm_keys(terminal):
    ui = terminal.ui()

    terminal.type(b"\r")
    assert ui.confirm("Proceed?", False) is False
    terminal.type(b"\x1b[C\r")
    assert ui.confirm("Proceed?", False) is True
    terminal.type(b"n")
    assert ui.confirm("Proceed?", True) is False
    terminal.close()


def test_interrupt_restores_the_terminal(terminal):
    ui = terminal.ui()
    before = termios.tcgetattr(terminal.slave)

    terminal.type_after(b"enter to confirm", b"\x04")
    with pytest.raises(EOFError):
        ui.ask("Name")

    assert termios.tcgetattr(terminal.slave) == before
    terminal.close()
    assert b"".join(terminal.chunks).endswith(b"\x1b[?25h")


def test_install_answers_through_the_terminal_ui(terminal):
    from app.installer.models import DeploymentRole

    ui = terminal.ui()
    terminal.type(
        b"https://controller.example\rworker-id\r/root/token\rcompute-01\r\r"
    )
    result = ui.collect_install_config(DeploymentRole.WORKER)

    assert result.controller_url == "https://controller.example"
    assert result.worker_id == "worker-id"
    assert result.worker_name == "compute-01"
    assert result.workspace_root == "/var/lib/aifactory/workspaces"
    terminal.close()


def _echo(text: str):
    return lambda: subprocess.run(["echo", text], check=True)


def test_live_plan_keeps_command_output_in_the_log(terminal, tmp_path, monkeypatch):
    log = tmp_path / "setup.log"
    monkeypatch.setenv("AIFACTORY_SETUP_LOG", str(log))
    ui = terminal.ui()
    plan = InstallPlan(
        "Install",
        [
            PlanStep("one", "First step", _echo("output-of-first")),
            PlanStep("two", "Second step", _echo("output-of-second")),
        ],
    )
    stdout_before = os.fstat(1)

    ui.run_plan(plan)

    assert os.fstat(1) == stdout_before
    screen = terminal.close()
    assert "+ First step" in screen
    assert "+ Second step" in screen
    assert "Install completed successfully" in screen
    assert "output-of-first" not in screen
    written = log.read_text(encoding="utf-8")
    assert "--- First step" in written
    assert "output-of-first" in written
    assert "output-of-second" in written
    assert log.stat().st_mode & 0o777 == 0o600


def test_live_plan_shows_the_output_of_a_failed_step(terminal, tmp_path, monkeypatch):
    monkeypatch.setenv("AIFACTORY_SETUP_LOG", str(tmp_path / "setup.log"))
    ui = terminal.ui()
    rolled_back = []

    def fail():
        subprocess.run(["sh", "-c", "echo no such registry >&2"], check=True)
        raise InstallerError("Command failed (125): podman pull")

    plan = InstallPlan(
        "Update",
        [PlanStep("one", "First step", _echo("fine")), PlanStep("two", "Pull image", fail)],
        on_failure=lambda: rolled_back.append(True),
    )
    stdout_before = os.fstat(1)

    with pytest.raises(InstallerError, match="podman pull"):
        ui.run_plan(plan)
    ui.write("ERROR: Command failed (125): podman pull")

    assert rolled_back == [True]
    assert os.fstat(1) == stdout_before
    screen = terminal.close()
    assert "x Pull image" in screen
    assert "no such registry" in screen
    assert "Rolled back to the previous release" in screen
    assert f"Full output: {tmp_path / 'setup.log'}" in screen
    assert "completed successfully" not in screen


def test_plan_reports_each_step_to_the_observer():
    events = []

    class Observer:
        def step_started(self, index, total, step):
            events.append(("started", index, total, step.key))

        def step_finished(self, index, total, step):
            events.append(("finished", index, total, step.key))

    plan = InstallPlan(
        "Plan",
        [PlanStep("a", "A", lambda: None), PlanStep("b", "B", lambda: None)],
    )
    plan.execute(observer=Observer())

    assert events == [
        ("started", 0, 2, "a"),
        ("finished", 0, 2, "a"),
        ("started", 1, 2, "b"),
        ("finished", 1, 2, "b"),
    ]


def test_plan_survives_a_broken_observer():
    applied = []

    class Broken:
        def step_started(self, index, total, step):
            raise RuntimeError("drawing failed")

        step_finished = None

    InstallPlan("Plan", [PlanStep("a", "A", lambda: applied.append("a"))]).execute(
        observer=Broken()
    )

    assert applied == ["a"]


def test_plan_reports_failure_and_rollback_result():
    events = []

    class Observer:
        def step_failed(self, index, total, step, error):
            events.append(("failed", step.key, str(error)))

        def rollback_started(self):
            events.append("rollback")

        def rollback_finished(self, succeeded):
            events.append(("rolled-back", succeeded))

    def explode():
        raise InstallerError("boom")

    def broken_rollback():
        raise InstallerError("disk full")

    with pytest.raises(InstallerError, match="boom"):
        InstallPlan(
            "Plan", [PlanStep("a", "A", explode)], on_failure=lambda: None
        ).execute(observer=Observer())
    with pytest.raises(InstallerError, match="rollback also failed: disk full"):
        InstallPlan(
            "Plan", [PlanStep("a", "A", explode)], on_failure=broken_rollback
        ).execute(observer=Observer())

    assert events == [
        ("failed", "a", "boom"),
        "rollback",
        ("rolled-back", True),
        ("failed", "a", "boom"),
        "rollback",
        ("rolled-back", False),
    ]


def test_output_lines_are_safe_to_draw():
    assert clean_output_line("progress 10%\rprogress 90%\x1b[0m\x07") == "progress 90%"
    assert clean_output_line("\x1b[31mError:\x1b[0m\tfailed  ") == "Error: failed"
    assert format_elapsed(7.9) == "7s"
    assert format_elapsed(125) == "2m 05s"


def _bootstrap(script: str, tmp_path: Path, **environment: str) -> tuple[int, str]:
    """Run shell lines that use deploy/aifactory-tui.sh on a pseudo-terminal."""
    master, slave = pty.openpty()
    env = {
        "PATH": os.environ["PATH"],
        "TERM": "xterm-256color",
        "LC_ALL": "C",
        "AIFACTORY_NO_ANIMATION": "1",
        "AIFACTORY_SETUP_LOG": str(tmp_path / "setup.log"),
        **environment,
    }
    process = subprocess.Popen(
        [
            "bash",
            "-c",
            f'set -Eeuo pipefail\nsource "{TUI_SCRIPT}"\n'
            f'aif_tui_start "{PROJECT_ROOT}"\n{script}',
        ],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        cwd=tmp_path,
    )
    os.close(slave)
    chunks = []
    while True:
        try:
            data = os.read(master, 65536)
        except OSError:
            break
        if not data:
            break
        chunks.append(data)
    os.close(master)
    return process.wait(timeout=30), _text(b"".join(chunks).decode("utf-8", "replace"))


def test_bootstrap_ui_runs_steps_behind_the_log(tmp_path):
    status, screen = _bootstrap(
        'aif_section "Preparing"\n'
        'aif_check "Operating system" "Rocky Linux 10"\n'
        'aif_step "Quiet step" sh -c "echo hidden-step-output"\n'
        'aif_tui_finish\n'
        'echo "TUI=${AIF_TUI} LOG=${AIFACTORY_SETUP_LOG} SPLASH=${AIFACTORY_TUI_SPLASH}"\n',
        tmp_path,
    )

    assert status == 0
    assert "TCMB" in screen and "AI FACTORY" in screen
    assert "+ Operating system" in screen
    assert "+ Quiet step" in screen
    assert "hidden-step-output" not in screen
    assert f"TUI=1 LOG={tmp_path / 'setup.log'} SPLASH=1" in screen
    assert "hidden-step-output" in (tmp_path / "setup.log").read_text()


def test_bootstrap_ui_shows_why_a_step_failed(tmp_path):
    status, screen = _bootstrap(
        'aif_step "Install packages" sh -c "echo mirror unreachable >&2; exit 7"\n'
        "echo not-reached\n",
        tmp_path,
    )

    assert status == 7
    assert "x Install packages" in screen
    assert "mirror unreachable" in screen
    assert "Setup stopped" in screen
    assert "not-reached" not in screen


def test_bootstrap_ui_stays_plain_without_a_terminal(tmp_path):
    result = subprocess.run(
        [
            "bash",
            "-c",
            f'source "{TUI_SCRIPT}"; aif_tui_start "{PROJECT_ROOT}"; echo "TUI=${{AIF_TUI}}"',
        ],
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"], "TERM": "xterm-256color"},
        cwd=tmp_path,
        check=True,
    )

    assert result.stdout == "TUI=0\n"
    assert result.stderr == ""


def test_bootstrap_ui_honours_plain_flag_on_a_terminal(tmp_path):
    master, slave = pty.openpty()
    process = subprocess.run(
        [
            "bash",
            "-c",
            f'source "{TUI_SCRIPT}"; aif_tui_start "{PROJECT_ROOT}" --plain install; '
            'echo "TUI=${AIF_TUI}"',
        ],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env={"PATH": os.environ["PATH"], "TERM": "xterm-256color"},
        cwd=tmp_path,
        check=True,
    )
    os.close(slave)
    screen = os.read(master, 65536).decode()
    os.close(master)

    assert process.returncode == 0
    assert screen.strip() == "TUI=0"


def test_setup_script_falls_back_when_the_ui_file_is_missing():
    setup = (PROJECT_ROOT / "deploy" / "aifactory-setup.sh").read_text(encoding="utf-8")

    assert 'if [[ -r "${SCRIPT_DIR}/aifactory-tui.sh" ]]; then' in setup
    assert setup.index("AIF_TUI=0") < setup.index('source "${SCRIPT_DIR}/aifactory-tui.sh"')
