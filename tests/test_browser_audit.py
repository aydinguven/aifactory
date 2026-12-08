"""Audit of browser workspaces: viewers, file transfers and clipboard copies."""

import asyncio
import hashlib
import importlib.util
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
from fastapi.responses import StreamingResponse
from sqlalchemy import update

import app.proxy.router as proxy
from app.auth.dependencies import session_cookie_names
from app.browser_audit import browser_audit
from app.log_forwarding import BROWSER_LOGGER
from app.models.user import User, UserRole
from app.models.workspace import Workspace, WorkspaceStatus

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "aifactory_browser_server_audit", ROOT / "containers" / "browser-chromium" / "server.py"
)
server_module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = server_module
spec.loader.exec_module(server_module)


async def _register(client, db_session, username):
    response = await client.post(
        "/api/auth/register",
        json={"username": username, "email": f"{username}@example.com", "password": "Password123!"},
    )
    body = response.json()
    await db_session.execute(
        update(User)
        .where(User.id == body["user"]["id"])
        .values(cpu_quota_override=8, memory_mb_quota_override=8192)
    )
    await db_session.commit()
    return body["user"]["id"], body["access_token"]


async def _running_workspace(client, db_session, token, template_id="browser-chromium", flavor_id="t1.small"):
    created = await client.post(
        "/api/workspaces",
        headers={"Authorization": f"Bearer {token}"},
        json={"name": f"Ws {template_id}", "template_id": template_id, "flavor_id": flavor_id},
    )
    assert created.status_code == 201, created.text
    workspace_id = created.json()["id"]
    workspace = await db_session.get(Workspace, workspace_id)
    workspace.status = WorkspaceStatus.RUNNING
    await db_session.commit()
    return workspace_id


def _audited(caplog, action):
    return [
        record.event for record in caplog.records
        if getattr(record, "event", {}).get("action") == action
    ]


@pytest.fixture
def upstream(monkeypatch):
    """The container's answer to proxied HTTP requests."""
    reply = {"status": 200, "headers": {}}
    seen = []

    async def fake(workspace, request, path, custom_port=None, public_share=False, cookie_path=None):
        seen.append((request.method, path))

        async def body():
            yield b"x"

        return StreamingResponse(body(), status_code=reply["status"], headers=reply["headers"])

    monkeypatch.setattr(proxy, "proxy_remote_http", fake)
    return {"reply": reply, "seen": seen}


@pytest.mark.asyncio
async def test_file_uploads_and_downloads_are_audited_with_the_user(client, db_session, upstream, caplog):
    _, token = await _register(client, db_session, "files-owner")
    workspace_id = await _running_workspace(client, db_session, token)
    auth = {"Authorization": f"Bearer {token}"}

    with caplog.at_level(logging.INFO, logger=BROWSER_LOGGER):
        upstream["reply"].update(status=201)
        response = await client.put(f"/proxy/{workspace_id}/files/rapor.pdf", headers=auth, content=b"12345")
        assert response.status_code == 201
        upstream["reply"].update(status=200, headers={"Content-Length": "1"})
        assert (await client.get(f"/proxy/{workspace_id}/files/rapor.pdf", headers=auth)).status_code == 200
        # The panel polls the listing; that is not a transfer.
        assert (await client.get(f"/proxy/{workspace_id}/files", headers=auth)).status_code == 200
        upstream["reply"].update(status=403, headers={})
        await client.put(f"/proxy/{workspace_id}/files/kapali.txt", headers=auth, content=b"x")

    [upload, denied] = _audited(caplog, "workspace.browser.file_upload")
    assert upload["outcome"] == "success" and upload["actor"] == "files-owner"
    assert upload["target"] == workspace_id
    assert upload["details"]["file"] == "rapor.pdf" and upload["details"]["bytes"] == 5
    assert denied["outcome"] == "denied" and denied["details"]["file"] == "kapali.txt"
    [download] = _audited(caplog, "workspace.browser.file_download")
    assert download["details"] == {
        "owner_id": download["details"]["owner_id"], "file": "rapor.pdf", "bytes": 1, "status": 200,
    }


@pytest.mark.asyncio
async def test_other_workspace_types_are_not_audited_as_browser_transfers(client, db_session, upstream, caplog):
    _, token = await _register(client, db_session, "files-terminal")
    workspace_id = await _running_workspace(client, db_session, token, "terminal-rocky", "t1.micro")
    with caplog.at_level(logging.INFO, logger=BROWSER_LOGGER):
        await client.get(f"/proxy/{workspace_id}/files/a.txt", headers={"Authorization": f"Bearer {token}"})
    assert upstream["seen"] == [("GET", "/files/a.txt")]
    assert _audited(caplog, "workspace.browser.file_download") == []


class FakeContainer:
    """server.py's event store behind the controller's request_workspace."""

    def __init__(self, status=200):
        self.state = server_module.State()
        self.status = status
        self.calls = []

    async def request(self, workspace, method, path, body=b"", headers=None, query=""):
        self.calls.append((method, path, dict(headers or {}), query))
        if self.status != 200:
            return self.status, b"{}"
        assert headers[proxy.PASTE_TOKEN_HEADER] == workspace.workspace_token
        params = parse_qs(query)
        payload = self.state.take_events(int(params["after"][0]), params.get("boot", [""])[0])
        body = json.dumps(payload, ensure_ascii=False).encode()
        # request_workspace reads at most this much of a reply.
        return 200, body[: proxy.MAX_INTERNAL_RESPONSE_BYTES]

    def copy(self, text):
        data = text.encode()
        return self.state.add_event(
            "clipboard", chars=len(text), bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), mode="out",
            text=text[: server_module.MAX_EVENT_TEXT_CHARS],
            **({"text_truncated": True} if len(text) > server_module.MAX_EVENT_TEXT_CHARS else {}),
        )


async def _open_viewer(db_session, workspace_id, token, src_ip="10.0.0.7"):
    """proxy_websocket with a fake VNC socket; returns (task, release)."""
    connected = asyncio.Event()
    release = asyncio.Event()

    async def remote(websocket, workspace, path, custom_port=None, on_connected=None):
        assert on_connected is not None
        on_connected()
        connected.set()
        await release.wait()

    async def noop(**_):
        pass

    socket = SimpleNamespace(
        accept=noop, close=noop, query_params={},
        cookies={session_cookie_names()[0]: token},
        client=SimpleNamespace(host=src_ip),
    )
    proxy_websocket_remote = proxy.proxy_remote_websocket
    proxy.proxy_remote_websocket = remote
    try:
        task = asyncio.create_task(proxy.proxy_websocket(socket, workspace_id, "websockify", db_session))
        await asyncio.wait_for(connected.wait(), 2)
    finally:
        proxy.proxy_remote_websocket = proxy_websocket_remote
    return task, release


async def _until(condition, timeout=3):
    for _ in range(int(timeout / 0.02)):
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met")


@pytest.mark.asyncio
async def test_viewer_sessions_and_clipboard_copies_are_audited(client, db_session, monkeypatch, caplog):
    owner_id, token = await _register(client, db_session, "viewer-owner")
    workspace_id = await _running_workspace(client, db_session, token)
    container = FakeContainer()
    monkeypatch.setattr(proxy, "request_workspace", container.request)
    monkeypatch.setattr(browser_audit, "poll_seconds", 0.05)

    with caplog.at_level(logging.INFO, logger=BROWSER_LOGGER):
        task, release = await _open_viewer(db_session, workspace_id, token)
        [connect] = _audited(caplog, "workspace.browser.connect")
        assert connect["actor"] == "viewer-owner" and connect["src_ip"] == "10.0.0.7"
        assert connect["target"] == workspace_id and connect["details"]["owner_id"] == owner_id

        first = container.copy("ilk kopya")
        await _until(lambda: _audited(caplog, "workspace.browser.clipboard_copy"))
        # Copied just before the viewer left: the final drain still gets it.
        last = container.copy("son kopya")
        release.set()
        await asyncio.wait_for(task, 3)

    copies = _audited(caplog, "workspace.browser.clipboard_copy")
    assert [copy["details"]["sha256"] for copy in copies] == [first["sha256"], last["sha256"]]
    assert all(copy["actor"] == "viewer-owner" and copy["src_ip"] == "10.0.0.7" for copy in copies)
    assert copies[0]["details"]["chars"] == len("ilk kopya")
    assert copies[0]["details"]["clipboard_mode"] == "out"
    [disconnect] = _audited(caplog, "workspace.browser.disconnect")
    assert disconnect["actor"] == "viewer-owner" and "duration_seconds" in disconnect["details"]
    # Nothing is left behind once the last viewer is gone, in the controller
    # or in the container (acknowledged).
    assert workspace_id not in browser_audit._collectors
    assert not container.state.events
    assert [copy["details"]["text"] for copy in copies] == ["ilk kopya", "son kopya"]

    # The next viewer is not credited with the previous session's copies.
    _, admin_token = await _register(client, db_session, "viewer-next")
    await db_session.execute(update(User).where(User.username == "viewer-next").values(role=UserRole.ADMIN))
    await db_session.commit()
    with caplog.at_level(logging.INFO, logger=BROWSER_LOGGER):
        task, release = await _open_viewer(db_session, workspace_id, admin_token)
        await asyncio.sleep(0.2)
        release.set()
        await asyncio.wait_for(task, 3)
    assert len(_audited(caplog, "workspace.browser.clipboard_copy")) == 2


@pytest.mark.asyncio
async def test_long_copies_are_collected_in_replies_that_fit_and_logged_cut(client, db_session, monkeypatch, caplog):
    from app.config import settings

    _, token = await _register(client, db_session, "long-copies")
    workspace_id = await _running_workspace(client, db_session, token)
    container = FakeContainer()
    monkeypatch.setattr(proxy, "request_workspace", container.request)
    monkeypatch.setattr(browser_audit, "poll_seconds", 0.05)
    monkeypatch.setattr(settings, "BROWSER_LOG_TEXT_CHARS", 3000)

    # 4-byte characters and quotes: the worst case for the JSON reply size.
    texts = [f"{index}" + "😀\"" * 3000 for index in range(25)]
    for text in texts:
        container.copy(text)
    with caplog.at_level(logging.INFO, logger=BROWSER_LOGGER):
        task, release = await _open_viewer(db_session, workspace_id, token)
        await _until(lambda: len(_audited(caplog, "workspace.browser.clipboard_copy")) == len(texts), timeout=5)
        release.set()
        await asyncio.wait_for(task, 3)

    copies = _audited(caplog, "workspace.browser.clipboard_copy")
    assert [copy["details"]["sha256"] for copy in copies] == [
        hashlib.sha256(text.encode()).hexdigest() for text in texts
    ]
    assert all(copy["details"]["text"] == text[:3000] and copy["details"]["text_truncated"] is True
               for copy, text in zip(copies, texts))
    assert copies[0]["details"]["chars"] == len(texts[0])


@pytest.mark.asyncio
async def test_two_viewers_share_one_collector_and_copies_are_recorded_once(
    client, db_session, monkeypatch, caplog
):
    _, owner_token = await _register(client, db_session, "shared-owner")
    admin_id, admin_token = await _register(client, db_session, "shared-admin")
    await db_session.execute(update(User).where(User.id == admin_id).values(role=UserRole.ADMIN))
    await db_session.commit()
    workspace_id = await _running_workspace(client, db_session, owner_token)
    container = FakeContainer()
    monkeypatch.setattr(proxy, "request_workspace", container.request)
    monkeypatch.setattr(browser_audit, "poll_seconds", 0.05)

    with caplog.at_level(logging.INFO, logger=BROWSER_LOGGER):
        owner_task, owner_release = await _open_viewer(db_session, workspace_id, owner_token)
        admin_task, admin_release = await _open_viewer(db_session, workspace_id, admin_token, "10.0.0.9")
        container.copy("ortak")
        await _until(lambda: _audited(caplog, "workspace.browser.clipboard_copy"))
        admin_release.set()
        owner_release.set()
        await asyncio.wait_for(asyncio.gather(owner_task, admin_task), 3)

    [copy] = _audited(caplog, "workspace.browser.clipboard_copy")
    assert copy["actor"] == "shared-owner,shared-admin"
    assert copy["details"]["viewers"] == ["shared-owner", "shared-admin"]
    assert len(_audited(caplog, "workspace.browser.connect")) == 2
    assert len(_audited(caplog, "workspace.browser.disconnect")) == 2


@pytest.mark.asyncio
async def test_old_containers_without_the_endpoint_are_asked_only_once(client, db_session, monkeypatch, caplog):
    _, token = await _register(client, db_session, "old-image")
    workspace_id = await _running_workspace(client, db_session, token)
    container = FakeContainer(status=404)
    monkeypatch.setattr(proxy, "request_workspace", container.request)
    monkeypatch.setattr(browser_audit, "poll_seconds", 0.02)

    with caplog.at_level(logging.INFO, logger=BROWSER_LOGGER):
        task, release = await _open_viewer(db_session, workspace_id, token)
        await asyncio.sleep(0.2)
        release.set()
        await asyncio.wait_for(task, 3)

    assert len(container.calls) == 1
    assert len(_audited(caplog, "workspace.browser.connect")) == 1
    assert len(_audited(caplog, "workspace.browser.disconnect")) == 1


@pytest.mark.asyncio
async def test_non_browser_websockets_are_not_audited(client, db_session, monkeypatch, caplog):
    _, token = await _register(client, db_session, "ws-terminal")
    workspace_id = await _running_workspace(client, db_session, token, "terminal-rocky", "t1.micro")
    seen = {}

    async def remote(websocket, workspace, path, custom_port=None, on_connected=None):
        seen["on_connected"] = on_connected

    monkeypatch.setattr(proxy, "proxy_remote_websocket", remote)

    async def noop(**_):
        pass

    socket = SimpleNamespace(
        accept=noop, close=noop, query_params={},
        cookies={session_cookie_names()[0]: token}, client=SimpleNamespace(host="10.0.0.7"),
    )
    with caplog.at_level(logging.INFO, logger=BROWSER_LOGGER):
        await proxy.proxy_websocket(socket, workspace_id, "ws", db_session)
    assert seen["on_connected"] is None
    assert _audited(caplog, "workspace.browser.connect") == []
