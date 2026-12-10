"""Workspace file access must not follow symlinks out of the workspace.

The workspace owner controls the storage directory and can replace a path
component with a symlink after the worker validated the path. These tests hand
the worker such a path directly (as if the swap happened right after the
check) and expect the descriptor-level check to refuse it.
"""
import base64
import os
import sys
import zipfile

import pytest

from app import workspace_fs
from app.orchestrator.backup_service import (
    create_workspace_zip_backup,
    restore_workspace_from_zip,
)
from app.worker_transfers import WorkerTransfers

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="symlinks and FIFOs need a POSIX worker"
)


@pytest.fixture
def layout(tmp_path):
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    (outside / "secret").write_bytes(b"host secret")
    (workspace / "escape").symlink_to(outside, target_is_directory=True)
    return workspace, outside


def _unchecked_store(workspace):
    # Mirrors _safe_workspace_path after a component was swapped for a symlink.
    return WorkerTransfers(lambda name, path: workspace / path if path else workspace)


def test_download_through_swapped_symlink_is_refused(layout):
    workspace, _ = layout
    store = _unchecked_store(workspace)
    with pytest.raises(PermissionError):
        store.command("transfer.open", {
            "transfer_id": "read", "purpose": "download",
            "container_name": "test", "path": "escape/secret"})
    assert not store.items


def test_download_through_symlink_inside_workspace_still_works(layout):
    workspace, _ = layout
    (workspace / "real").mkdir()
    (workspace / "real" / "data").write_bytes(b"payload")
    (workspace / "alias").symlink_to(workspace / "real", target_is_directory=True)
    store = _unchecked_store(workspace)
    opened = store.command("transfer.open", {
        "transfer_id": "read", "purpose": "download",
        "container_name": "test", "path": "alias/data"})
    assert opened["size"] == 7
    data = store.command("transfer.read", {"transfer_id": "read", "offset": 0})
    assert base64.b64decode(data["data"]) == b"payload"
    store.command("transfer.close", {"transfer_id": "read"})


def test_download_of_fifo_is_refused_without_blocking(layout):
    workspace, _ = layout
    os.mkfifo(workspace / "pipe")
    store = _unchecked_store(workspace)
    with pytest.raises(IsADirectoryError):
        store.command("transfer.open", {
            "transfer_id": "read", "purpose": "download",
            "container_name": "test", "path": "pipe"})


def test_upload_into_swapped_symlink_directory_is_refused(layout):
    workspace, outside = layout
    store = _unchecked_store(workspace)
    store.command("transfer.open", {
        "transfer_id": "up", "purpose": "upload",
        "container_name": "test", "path": "escape/planted"})
    store.command("transfer.write", {
        "transfer_id": "up", "offset": 0, "data": base64.b64encode(b"evil").decode()})
    with pytest.raises(PermissionError):
        store.command("transfer.finish", {"transfer_id": "up"})
    assert sorted(path.name for path in outside.iterdir()) == ["secret"]


def test_upload_replaces_leaf_symlink_instead_of_its_target(layout):
    workspace, outside = layout
    (workspace / "link").symlink_to(outside / "secret")
    workspace_fs.replace_file(workspace, workspace / "link", _BytesSource(b"new"), 1024)
    assert (outside / "secret").read_bytes() == b"host secret"
    assert not (workspace / "link").is_symlink()
    assert (workspace / "link").read_bytes() == b"new"


def test_mkdir_and_delete_through_swapped_symlink_are_refused(layout):
    workspace, outside = layout
    with pytest.raises(PermissionError):
        workspace_fs.make_dirs(workspace, workspace / "escape" / "planted")
    with pytest.raises(PermissionError):
        workspace_fs.remove(workspace, workspace / "escape" / "secret")
    assert sorted(path.name for path in outside.iterdir()) == ["secret"]


def test_make_dirs_and_remove_inside_workspace(layout):
    workspace, outside = layout
    workspace_fs.make_dirs(workspace, workspace / "a" / "b" / "c")
    assert (workspace / "a" / "b" / "c").is_dir()
    (workspace / "a" / "b" / "c" / "file").write_bytes(b"x")
    workspace_fs.remove(workspace, workspace / "a")
    assert not (workspace / "a").exists()
    # Deleting a symlink removes the link, never what it points at.
    workspace_fs.remove(workspace, workspace / "escape")
    assert not (workspace / "escape").exists()
    assert (outside / "secret").read_bytes() == b"host secret"
    with pytest.raises(FileNotFoundError):
        workspace_fs.remove(workspace, workspace / "missing")


def test_backup_never_follows_symlinks_or_reads_fifos(layout, tmp_path):
    workspace, _ = layout
    (workspace / "notes.txt").write_bytes(b"mine")
    (workspace / "sub").mkdir()
    (workspace / "sub" / "deep.txt").write_bytes(b"deep")
    (workspace / "file-link").symlink_to(layout[1] / "secret")
    (workspace / ".venv").mkdir()
    (workspace / ".venv" / "big").write_bytes(b"skip")
    os.mkfifo(workspace / "pipe")
    archive = create_workspace_zip_backup(workspace, tmp_path / "backup.zip")
    with zipfile.ZipFile(archive) as zipf:
        assert sorted(zipf.namelist()) == ["notes.txt", "sub/deep.txt"]
        assert zipf.read("sub/deep.txt") == b"deep"


def test_restore_skips_entries_that_escape(layout, tmp_path):
    workspace, outside = layout
    archive = tmp_path / "restore.zip"
    with zipfile.ZipFile(archive, "w") as zipf:
        zipf.writestr("ok.txt", b"fine")
        zipf.writestr("../outside/zipslip", b"evil")
        zipf.writestr("escape/through-link", b"evil")
        link = zipfile.ZipInfo("link-entry")
        link.external_attr = (0o120777) << 16
        zipf.writestr(link, "/etc/passwd")
    restore_workspace_from_zip(archive, workspace)
    assert (workspace / "ok.txt").read_bytes() == b"fine"
    assert not (workspace / "link-entry").exists()
    assert sorted(path.name for path in outside.iterdir()) == ["secret"]


class _BytesSource:
    def __init__(self, data: bytes):
        import io

        self._buffer = io.BytesIO(data)

    def seek(self, offset):
        return self._buffer.seek(offset)

    def read(self, size=-1):
        return self._buffer.read(size)


@pytest.mark.asyncio
async def test_file_list_hides_metadata_of_files_outside_the_workspace(layout):
    from app.worker_agent import WorkerAgent

    workspace, outside = layout
    (workspace / "host-file").symlink_to(outside / "secret")
    (workspace / "real").mkdir()
    (workspace / "alias").symlink_to(workspace / "real", target_is_directory=True)
    (workspace / "notes.txt").write_bytes(b"12345")
    agent = WorkerAgent()
    agent.registry = {"test": {"workspace_id": "id", "storage_path": str(workspace)}}
    listing = await agent.handle_file_command("files.list", {"container_name": "test", "path": ""})
    items = {item["name"]: item for item in listing["items"]}
    assert items["host-file"]["size_bytes"] == 0 and not items["host-file"]["is_dir"]
    assert not items["escape"]["is_dir"]
    assert items["alias"]["is_dir"] and items["real"]["is_dir"]
    assert items["notes.txt"]["size_bytes"] == 5
    assert [item["name"] for item in listing["items"]][:2] == ["alias", "real"]
