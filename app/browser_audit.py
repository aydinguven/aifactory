"""Audit trail of browser (Chromium) workspaces.

What crosses between a user's PC and the remote browser, and who was
connected when it did:

- ``workspace.browser.connect`` / ``workspace.browser.disconnect``: a viewer
  opened or closed the VNC WebSocket. Recorded by the proxy, with the
  signed-in user (the owner, or an admin opening someone else's workspace).
- ``workspace.browser.file_upload`` / ``workspace.browser.file_download``:
  ``PUT`` / ``GET /files/<name>`` through the proxy. A download is recorded
  when it starts.
- ``workspace.browser.clipboard_copy``: the remote clipboard changed while
  someone was connected, so the text could reach the viewer's PC. This
  travels inside the VNC stream, which the proxy cannot read; the container
  watches its own clipboard and this module collects those events
  (``GET /_aifactory/events``) every few seconds while a viewer is
  connected, and once more after the last one leaves.
- Panel paste into the browser is ``workspace.browser_paste`` in
  workspace_routes.

All of them go to browser.log (aifactory.browser), not audit.log, and are
forwarded to QRadar with the audit events. Clipboard events carry the
text's length and SHA-256 and its first BROWSER_LOG_TEXT_CHARS characters
(``text``; ``text_truncated`` when cut). Set it to 0 to log no text.
The controller runs one process, so one collector per workspace sees every
viewer.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from itertools import count
from urllib.parse import urlencode

from app.audit import browser_event

logger = logging.getLogger("aifactory.browser_audit")

EVENTS_PATH = "/_aifactory/events"
POLL_SECONDS = 5.0
FINAL_DRAIN_SECONDS = 10.0
# Responses per drain; each holds at most 100 events.
MAX_PAGES = 10
# Containers created before this feature: no token, or no endpoint.
UNSUPPORTED_STATUSES = frozenset({403, 404, 405})


def logged_text(text, *, truncated: bool = False) -> dict:
    """The ``text`` (and ``text_truncated``) details for a clipboard event.

    Keeps the first ``BROWSER_LOG_TEXT_CHARS`` characters; 0 keeps none, so
    only the length and SHA-256 are logged.
    """
    from app.config import settings

    limit = max(0, int(settings.BROWSER_LOG_TEXT_CHARS))
    if not isinstance(text, str) or not text or limit == 0:
        return {}
    details = {"text": text[:limit]}
    if truncated or len(text) > limit:
        details["text_truncated"] = True
    return details


def outcome_for(status_code: int) -> str:
    if status_code < 400:
        return "success"
    return "denied" if status_code in {401, 403} else "failure"


async def is_browser_workspace(db, workspace) -> bool:
    from app.database import release_read_only_connection
    from app.orchestrator.templates import resolve_template

    try:
        template = await resolve_template(db, workspace.template_id)
        # A custom template is a database read; the WebSocket or download
        # that follows must not hold a pool connection.
        await release_read_only_connection(db)
    except Exception:  # noqa: BLE001 - auditing must never break the proxy
        logger.warning("Template lookup failed for workspace %s", workspace.id, exc_info=True)
        return False
    return bool(template and template.ide_type == "browser")


@dataclass(frozen=True)
class Viewer:
    username: str
    role: str
    src_ip: str


def viewer_for(user, src_ip: str) -> Viewer:
    return Viewer(
        username=user.username,
        role=getattr(user.role, "value", str(user.role)),
        src_ip=src_ip,
    )


@dataclass
class _Collector:
    workspace: object
    viewers: dict[int, Viewer] = field(default_factory=dict)
    # Left since the last drain; their copies may still be waiting.
    departed: list[Viewer] = field(default_factory=list)
    boot: str = ""
    last_seq: int = 0
    dropped: int = 0
    unsupported: bool = False
    task: asyncio.Task | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class BrowserAudit:
    def __init__(self) -> None:
        self._collectors: dict[str, _Collector] = {}
        self._session_ids = count(1)
        self.poll_seconds = POLL_SECONDS

    # ---- viewer sessions ------------------------------------------------
    def open(self, workspace, viewer: Viewer) -> int:
        """A viewer's VNC WebSocket is open; returns its session id."""
        session_id = next(self._session_ids)
        browser_event(
            "workspace.browser.connect",
            actor=viewer.username,
            actor_role=viewer.role,
            src_ip=viewer.src_ip,
            target=workspace.id,
            owner_id=workspace.user_id,
        )
        collector = self._collectors.get(workspace.id)
        if collector is None:
            collector = self._collectors[workspace.id] = _Collector(workspace=workspace)
        collector.viewers[session_id] = viewer
        if collector.task is None or collector.task.done():
            collector.task = asyncio.create_task(self._poll(collector))
        return session_id

    async def close(self, workspace, session_id: int, *, started: float, close_code: int) -> None:
        collector = self._collectors.get(workspace.id)
        viewer = collector.viewers.pop(session_id, None) if collector else None
        if viewer is None:
            return
        browser_event(
            "workspace.browser.disconnect",
            actor=viewer.username,
            actor_role=viewer.role,
            src_ip=viewer.src_ip,
            target=workspace.id,
            owner_id=workspace.user_id,
            duration_seconds=round(time.monotonic() - started),
            close_code=close_code,
        )
        collector.departed.append(viewer)
        if collector.viewers:
            return
        # The last viewer left: collect what is still waiting, then stop.
        if collector.task:
            collector.task.cancel()
            await asyncio.gather(collector.task, return_exceptions=True)
            collector.task = None
        try:
            await asyncio.wait_for(self.drain(collector), FINAL_DRAIN_SECONDS)
        except Exception:  # noqa: BLE001 - includes the timeout
            logger.warning("Final clipboard audit drain failed for workspace %s", workspace.id, exc_info=True)
        if collector.viewers:
            # Someone connected during the drain.
            collector.task = asyncio.create_task(self._poll(collector))
        elif self._collectors.get(workspace.id) is collector:
            del self._collectors[workspace.id]

    async def _poll(self, collector: _Collector) -> None:
        while True:
            await asyncio.sleep(self.poll_seconds)
            try:
                await self.drain(collector)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep collecting
                logger.warning("Clipboard audit drain failed for workspace %s",
                               collector.workspace.id, exc_info=True)

    # ---- clipboard events -----------------------------------------------
    async def drain(self, collector: _Collector) -> None:
        from app.agents.manager import AgentCommandError, AgentUnavailable
        from app.proxy import router

        async with collector.lock:
            if collector.unsupported:
                return
            workspace = collector.workspace
            for _ in range(MAX_PAGES):
                query = urlencode({"after": collector.last_seq, "boot": collector.boot})
                try:
                    status_code, body = await router.request_workspace(
                        workspace,
                        "GET",
                        EVENTS_PATH,
                        headers={router.PASTE_TOKEN_HEADER: workspace.workspace_token or ""},
                        query=query,
                    )
                except (AgentUnavailable, AgentCommandError, TimeoutError, OSError) as exc:
                    logger.info("Clipboard audit for workspace %s waits: %s", workspace.id, exc)
                    return
                if status_code in UNSUPPORTED_STATUSES:
                    collector.unsupported = True
                    logger.info(
                        "Workspace %s does not report clipboard events (HTTP %s); "
                        "recreate it on a current browser image to audit copies.",
                        workspace.id, status_code,
                    )
                    return
                if status_code != 200:
                    logger.warning("Clipboard audit for workspace %s: container HTTP %s",
                                   workspace.id, status_code)
                    return
                try:
                    data = json.loads(body)
                except ValueError:
                    logger.warning("Clipboard audit for workspace %s: unreadable reply", workspace.id)
                    return
                if not isinstance(data, dict):
                    return
                boot = str(data.get("boot") or "")
                if boot != collector.boot:
                    # The container restarted; its numbering starts again.
                    collector.boot, collector.last_seq, collector.dropped = boot, 0, 0
                events = data.get("events") or []
                self._record(collector, events)
                dropped = int(data.get("dropped") or 0)
                if dropped > collector.dropped:
                    logger.warning(
                        "Workspace %s dropped %s clipboard event(s) before they were collected",
                        workspace.id, dropped - collector.dropped,
                    )
                    collector.dropped = dropped
                # The container forgets events only when a later request
                # acknowledges them (after=...). Ask until nothing is left,
                # or the next viewer would be credited with these copies.
                if not events:
                    break
            collector.departed.clear()

    def _record(self, collector: _Collector, events: list) -> None:
        workspace = collector.workspace
        present = list(dict.fromkeys([*collector.viewers.values(), *collector.departed]))
        names = list(dict.fromkeys(viewer.username for viewer in present))
        single = present[0] if len(present) == 1 else None
        for event in events:
            if not isinstance(event, dict) or event.get("type") != "clipboard":
                continue
            try:
                seq = int(event.get("seq"))
            except (TypeError, ValueError):
                continue
            if seq <= collector.last_seq:
                continue
            collector.last_seq = seq
            browser_event(
                "workspace.browser.clipboard_copy",
                actor=",".join(names),
                actor_role=single.role if single else "",
                src_ip=single.src_ip if single else "",
                target=workspace.id,
                owner_id=workspace.user_id,
                viewers=names if len(names) > 1 else None,
                chars=event.get("chars"),
                bytes=event.get("bytes"),
                sha256=event.get("sha256"),
                clipboard_mode=event.get("mode"),
                copied_at=event.get("ts"),
                **logged_text(event.get("text"), truncated=bool(event.get("text_truncated"))),
            )


browser_audit = BrowserAudit()
