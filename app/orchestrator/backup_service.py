import logging
import os
import stat
import time
import zipfile
from pathlib import Path
from threading import Event

from app.models.workspace import Workspace
from app.orchestrator.podman_service import podman_service

logger = logging.getLogger("aifactory.backup")

_SKIPPED_PARTS = {".venv", ".cache", "__pycache__"}
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


class BackupCancelled(RuntimeError):
    pass


def _walk_workspace(src_dir: Path):
    """Yield ``(relative_path, open binary file)`` for regular workspace files.

    The workspace owner can change the tree while it is being read, and the
    worker reads it as root. ``os.fwalk`` descends through directory
    descriptors without following symlinks, and each file is opened relative
    to its directory with ``O_NOFOLLOW``, so a directory or file swapped for a
    symlink mid-walk cannot make the backup read outside the workspace.
    ``O_NONBLOCK`` keeps a FIFO from blocking the walk; only regular files are
    archived.
    """
    if not hasattr(os, "fwalk"):  # Windows development only; no worker runs there.
        for root, _dirs, files in os.walk(src_dir):
            for name in files:
                full_path = Path(root) / name
                if full_path.is_symlink() or not full_path.is_file():
                    continue
                yield full_path.relative_to(src_dir), full_path.open("rb")
        return
    for root, dirs, files, root_fd in os.fwalk(src_dir, follow_symlinks=False):
        dirs[:] = [name for name in dirs if name not in _SKIPPED_PARTS]
        relative_root = Path(root).relative_to(src_dir)
        for name in files:
            if name in _SKIPPED_PARTS:
                continue
            try:
                fd = os.open(
                    name, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC, dir_fd=root_fd
                )
            except OSError:
                continue  # A symlink (ELOOP), or the file vanished.
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                os.close(fd)
                continue
            os.set_blocking(fd, True)
            yield relative_root / name, os.fdopen(fd, "rb")


def create_workspace_zip_backup(
    storage_path: str | Path, output_zip_path: Path, *,
    cancelled: Event | None = None, max_bytes: int | None = None,
) -> Path:
    """Pack all files from the workspace persistent directory into a .zip archive."""
    src_dir = Path(storage_path)
    if not src_dir.exists():
        src_dir.mkdir(parents=True, exist_ok=True)

    output_zip_path.parent.mkdir(parents=True, exist_ok=True)
    total_bytes = 0
    with zipfile.ZipFile(output_zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
        for rel_path, source in _walk_workspace(src_dir):
            with source:
                # Skip temp/lock/git cache files if huge
                if any(part in _SKIPPED_PARTS for part in rel_path.parts):
                    continue
                if cancelled and cancelled.is_set():
                    raise BackupCancelled("Backup cancelled")
                try:
                    info = _zip_info(rel_path, os.fstat(source.fileno()))
                    with zipf.open(info, "w", force_zip64=True) as output:
                        while chunk := source.read(256 * 1024):
                            if cancelled and cancelled.is_set():
                                raise BackupCancelled("Backup cancelled")
                            total_bytes += len(chunk)
                            if max_bytes is not None and total_bytes > max_bytes:
                                raise BackupCancelled("Backup exceeds the configured transfer limit")
                            output.write(chunk)
                except BackupCancelled:
                    raise
                except Exception as exc:
                    logger.warning(f"Skipped archiving {rel_path}: {exc}")
    return output_zip_path


def _zip_info(rel_path: Path, st: os.stat_result) -> zipfile.ZipInfo:
    """The ``ZipInfo.from_file`` metadata, taken from an already open file."""
    date_time = time.localtime(st.st_mtime)[:6]
    if date_time[0] < 1980:
        date_time = (1980, 1, 1, 0, 0, 0)
    elif date_time[0] > 2107:
        date_time = (2107, 12, 31, 23, 59, 59)
    info = zipfile.ZipInfo(rel_path.as_posix(), date_time)
    info.external_attr = (st.st_mode & 0xFFFF) << 16
    info.file_size = st.st_size
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


def restore_workspace_from_zip(zip_file_path: Path, target_storage_dir: Path) -> None:
    """Extract files from an uploaded zip archive safely into the workspace storage dir.

    Entries must stay inside the target (ZipSlip), and the extracted path is
    re-checked after resolving symlinks, so a symlink already present in the
    workspace cannot redirect a write outside it. Symlink entries are skipped.
    Nothing calls this today; it is not safe against a workspace that changes
    during extraction, so route a future caller through app.workspace_fs.
    """
    target_storage_dir.mkdir(parents=True, exist_ok=True)
    root = target_storage_dir.resolve()
    with zipfile.ZipFile(zip_file_path, "r") as zipf:
        for member in zipf.infolist():
            filename = member.filename.replace("\\", "/")
            parts = Path(filename).parts
            if not parts or filename.startswith("/") or ".." in parts or ":" in parts[0]:
                continue
            if stat.S_ISLNK(member.external_attr >> 16):
                continue
            destination = (root / filename).resolve()
            if destination != root and root not in destination.parents:
                continue
            zipf.extract(member, target_storage_dir)


async def snapshot_workspace_to_image(workspace: Workspace, new_template_id: str) -> tuple[bool, str]:
    """Create a new local Podman image from a running or stopped workspace container."""
    image_tag = f"localhost/aifactory-custom-{new_template_id}:latest"
    success = await podman_service.commit_container(workspace.container_name, image_tag)
    if not success:
        return False, f"Failed to snapshot container {workspace.container_name}"
    return True, image_tag
