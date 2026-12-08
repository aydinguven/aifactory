"""The browser workspace's front door: page, file transfers, WebSocket pipe."""

import hashlib
import importlib.util
import json
import socket
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "containers" / "browser-chromium" / "server.py"

spec = importlib.util.spec_from_file_location("aifactory_browser_server", SERVER)
server_module = importlib.util.module_from_spec(spec)
# dataclasses look the module up while it is still executing.
sys.modules[spec.name] = server_module
spec.loader.exec_module(server_module)


def start(tmp_path: Path, files: str = "both", websocket_port: int = 1, paste_token: str = ""):
    web = tmp_path / "web"
    web.mkdir(exist_ok=True)
    (web / "index.html").write_text("<!DOCTYPE html><title>t</title>", encoding="utf-8")
    downloads = tmp_path / "Downloads"
    downloads.mkdir(exist_ok=True)
    sink = tmp_path / "remote-clipboard.txt"
    config = server_module.Config(
        web_root=web,
        files_dir=downloads,
        websocket_port=websocket_port,
        files=files,
        paste_token=paste_token,
        # Stands in for xclip: what it reads is what the remote clipboard holds.
        clipboard_command=(
            sys.executable,
            "-c",
            f"import sys; open({str(sink)!r}, 'wb').write(sys.stdin.buffer.read())",
        ),
    )
    server = server_module.make_server(config, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}", downloads


def request(url, method="GET", data=None, headers=None):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()


def upload(base, name, data, headers=None):
    return request(
        f"{base}/files/{urllib.request.quote(name, safe='')}",
        method="PUT",
        data=data,
        headers={"X-AIFactory-Files": "1", **(headers or {})},
    )


@pytest.fixture
def running(tmp_path):
    server, base, downloads = start(tmp_path)
    yield base, downloads
    server.shutdown()
    server.server_close()


def test_serves_the_page_but_no_directory_listing(running):
    base, _ = running
    assert request(f"{base}/")[0] == 200
    assert request(f"{base}/core/")[0] == 404


def test_lists_downloads_without_hidden_or_partial_files(running):
    base, downloads = running
    (downloads / "rapor.txt").write_bytes(b"abc")
    (downloads / ".bashrc").write_bytes(b"x")
    (downloads / "yarim.crdownload").write_bytes(b"x")
    status, _, body = request(f"{base}/files")
    payload = json.loads(body)
    assert status == 200
    assert [item["name"] for item in payload["files"]] == ["rapor.txt"]
    assert payload["clipboard"] == "out" and payload["upload"] and payload["download"]


def test_upload_never_overwrites_and_download_round_trips(running):
    base, downloads = running
    status, _, body = upload(base, "özet.pdf", b"one")
    assert status == 201 and json.loads(body)["name"] == "özet.pdf"
    status, _, body = upload(base, "özet.pdf", b"two")
    assert json.loads(body)["name"] == "özet (1).pdf"
    assert (downloads / "özet.pdf").read_bytes() == b"one"
    # No temporary upload files are left behind.
    assert sorted(path.name for path in downloads.iterdir()) == ["özet (1).pdf", "özet.pdf"]

    status, headers, body = request(f"{base}/files/{urllib.request.quote('özet (1).pdf')}")
    assert status == 200 and body == b"two"
    assert headers["Content-Disposition"].startswith("attachment;")
    assert headers["Content-Type"] == "application/octet-stream"


def test_upload_needs_a_same_origin_request(running):
    base, downloads = running
    status, _, _ = request(f"{base}/files/a.txt", method="PUT", data=b"x")
    assert status == 403
    status, _, _ = upload(base, "a.txt", b"x", {"Sec-Fetch-Site": "cross-site"})
    assert status == 403
    assert not (downloads / "a.txt").exists()


@pytest.mark.parametrize("name", ["../kacak.txt", "..", ".bashrc", "a/b.txt", "a\nb.txt"])
def test_names_stay_inside_downloads(running, name):
    base, downloads = running
    assert upload(base, name, b"x")[0] == 400
    assert request(f"{base}/files/{urllib.request.quote(name, safe='')}")[0] == 400
    assert not (downloads.parent / "kacak.txt").exists()


def test_direction_switch_blocks_downloads(tmp_path):
    server, base, downloads = start(tmp_path, files="in")
    try:
        (downloads / "rapor.txt").write_bytes(b"abc")
        payload = json.loads(request(f"{base}/files")[2])
        assert payload["download"] is False and payload["files"] == []
        assert request(f"{base}/files/rapor.txt")[0] == 403
        assert upload(base, "yeni.txt", b"x")[0] == 201
    finally:
        server.shutdown()
        server.server_close()


def test_upload_switch_blocks_uploads(tmp_path):
    server, base, downloads = start(tmp_path, files="out")
    try:
        assert upload(base, "yeni.txt", b"x")[0] == 403
        assert not (downloads / "yeni.txt").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_websocket_upgrade_is_piped_to_websockify(tmp_path):
    backend = socket.create_server(("127.0.0.1", 0))
    seen = {}
    checked = threading.Event()

    def websockify():
        connection, _ = backend.accept()
        with connection:
            head = b""
            while b"\r\n\r\n" not in head:
                head += connection.recv(4096)
            seen["head"] = head
            connection.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n")
            seen["frame"] = connection.recv(4096)
            connection.sendall(b"pong")
            # Stay connected until the test has looked at the viewer count.
            checked.wait(5)

    threading.Thread(target=websockify, daemon=True).start()
    server, base, _ = start(tmp_path, websocket_port=backend.getsockname()[1])
    try:
        client = socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=5)
        with client:
            client.sendall(
                b"GET /websockify HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\n"
                b"Connection: Upgrade\r\nSec-WebSocket-Key: abc\r\n\r\n"
            )
            response = b""
            while b"\r\n\r\n" not in response:
                response += client.recv(4096)
            assert response.startswith(b"HTTP/1.1 101")
            client.sendall(b"ping")
            assert client.recv(4096) == b"pong"
            # The clipboard watcher only polls while a viewer is connected.
            assert server.state.has_viewers()
            checked.set()
        for _ in range(50):
            if not server.state.has_viewers():
                break
            threading.Event().wait(0.05)
        assert not server.state.has_viewers()
        assert seen["head"].startswith(b"GET /websockify HTTP/1.1\r\n")
        assert b"Sec-WebSocket-Key: abc" in seen["head"]
        assert seen["frame"] == b"ping"
    finally:
        server.shutdown()
        server.server_close()
        backend.close()


def test_panel_paste_needs_the_workspace_token(tmp_path):
    server, base, _ = start(tmp_path, paste_token="s3cret")
    sink = tmp_path / "remote-clipboard.txt"
    try:
        payload = json.loads(request(f"{base}/files")[2])
        assert payload["panel_paste"] is True and payload["clipboard"] == "out"
        text = "Gizli olmayan özet".encode("utf-8")
        assert request(f"{base}/clipboard", method="POST", data=text)[0] == 403
        wrong = {"X-AIFactory-Paste-Token": "nope"}
        assert request(f"{base}/clipboard", method="POST", data=text, headers=wrong)[0] == 403
        assert not sink.exists()
        right = {"X-AIFactory-Paste-Token": "s3cret"}
        status, _, body = request(f"{base}/clipboard", method="POST", data=text, headers=right)
        assert status == 200 and json.loads(body)["bytes"] == len(text)
        assert sink.read_bytes() == text
    finally:
        server.shutdown()
        server.server_close()


TOKEN = {"X-AIFactory-Paste-Token": "s3cret"}


def events(base, after=0, boot="", headers=TOKEN):
    query = urllib.parse.urlencode({"after": after, "boot": boot})
    status, _, body = request(f"{base}/_aifactory/events?{query}", headers=headers)
    return status, (json.loads(body) if status == 200 else None)


def test_clipboard_events_need_the_token_and_are_forgotten_once_acknowledged(tmp_path):
    server, base, _ = start(tmp_path, paste_token="s3cret")
    try:
        assert events(base, headers={})[0] == 403
        assert events(base, headers={"X-AIFactory-Paste-Token": "nope"})[0] == 403
        first = server.state.add_event("clipboard", chars=3, bytes=3, sha256="a" * 64, mode="out")
        second = server.state.add_event("clipboard", chars=4, bytes=4, sha256="b" * 64, mode="out")

        status, payload = events(base)
        assert status == 200 and payload["more"] is False
        assert [event["seq"] for event in payload["events"]] == [first["seq"], second["seq"]]
        boot = payload["boot"]

        _, payload = events(base, after=first["seq"], boot=boot)
        assert [event["seq"] for event in payload["events"]] == [second["seq"]]
        _, payload = events(base, after=second["seq"], boot=boot)
        assert payload["events"] == []
        # A cursor from an earlier container start acknowledges nothing here.
        third = server.state.add_event("clipboard", chars=1, bytes=1, sha256="c" * 64, mode="out")
        _, payload = events(base, after=99, boot="older")
        assert [event["seq"] for event in payload["events"]] == [third["seq"]]
    finally:
        server.shutdown()
        server.server_close()


def test_events_endpoint_is_closed_without_a_token(tmp_path):
    server, base, _ = start(tmp_path)
    try:
        assert events(base, headers={"X-AIFactory-Paste-Token": ""})[0] == 403
    finally:
        server.shutdown()
        server.server_close()


def test_clipboard_watcher_records_new_text_only_while_watched_and_skips_panel_pastes(tmp_path):
    server, base, _ = start(tmp_path, paste_token="s3cret")
    sink = tmp_path / "remote-clipboard.txt"
    # Stands in for `xclip -out`: fails while the clipboard is empty.
    reader = (
        sys.executable,
        "-c",
        f"import sys, pathlib; p = pathlib.Path({str(sink)!r}); "
        "sys.exit(1) if not p.exists() else sys.stdout.buffer.write(p.read_bytes())",
    )
    config = server_module.Config(
        web_root=tmp_path, files_dir=tmp_path, websocket_port=1,
        paste_token="s3cret", clipboard_read_command=reader,
    )
    watcher = server_module.ClipboardWatcher(config, server.state)
    try:
        sink.write_bytes("gizli özet".encode("utf-8"))
        assert watcher.check() is None  # nobody connected: nothing leaves
        server.state.add_viewer(1)
        event = watcher.check()
        text = "gizli özet".encode("utf-8")
        assert event["chars"] == len("gizli özet") and event["bytes"] == len(text)
        assert event["sha256"] == hashlib.sha256(text).hexdigest() and event["mode"] == "out"
        assert watcher.check() is None  # unchanged

        # Panel paste text was audited by the controller; it is not a copy.
        pasted = b"panelden gelen metin"
        assert request(f"{base}/clipboard", method="POST", data=pasted, headers=TOKEN)[0] == 200
        assert sink.read_bytes() == pasted
        assert watcher.check() is None

        sink.unlink()
        assert watcher.check() is None  # empty or not text
        sink.write_bytes(b"ikinci")
        assert watcher.check()["sha256"] == hashlib.sha256(b"ikinci").hexdigest()

        _, payload = events(base)
        assert [item["sha256"] for item in payload["events"]] == [
            hashlib.sha256(text).hexdigest(), hashlib.sha256(b"ikinci").hexdigest(),
        ]
        assert [item["text"] for item in payload["events"]] == ["gizli özet", "ikinci"]
        assert not any("text_truncated" in item for item in payload["events"])

        # Long text: the event keeps its start, the hash covers all of it.
        long_text = "x" * (server_module.MAX_EVENT_TEXT_CHARS + 10)
        sink.write_bytes(long_text.encode())
        event = watcher.check()
        assert event["text"] == long_text[: server_module.MAX_EVENT_TEXT_CHARS]
        assert event["text_truncated"] is True and event["chars"] == len(long_text)
    finally:
        server.shutdown()
        server.server_close()


def test_event_replies_stay_under_the_controller_read_limit(tmp_path):
    server, base, _ = start(tmp_path, paste_token="s3cret")
    try:
        # Worst case per event: 4-byte characters and JSON-escaped quotes.
        text = "😀\"" * (server_module.MAX_EVENT_TEXT_CHARS // 2)
        for _ in range(30):
            server.state.add_event("clipboard", chars=len(text), bytes=0, sha256="a" * 64, mode="out", text=text)
        boot, after, seen = "", 0, 0
        while True:
            query = urllib.parse.urlencode({"after": after, "boot": boot})
            status, _, body = request(f"{base}/_aifactory/events?{query}", headers=TOKEN)
            assert status == 200 and len(body) < 64 * 1024
            payload = json.loads(body)
            if not payload["events"]:
                break
            boot, after = payload["boot"], payload["events"][-1]["seq"]
            seen += len(payload["events"])
        assert seen == 30
    finally:
        server.shutdown()
        server.server_close()


def test_panel_paste_is_off_without_a_token(tmp_path):
    server, base, _ = start(tmp_path)
    try:
        assert json.loads(request(f"{base}/files")[2])["panel_paste"] is False
        headers = {"X-AIFactory-Paste-Token": ""}
        assert request(f"{base}/clipboard", method="POST", data=b"x", headers=headers)[0] == 403
    finally:
        server.shutdown()
        server.server_close()
