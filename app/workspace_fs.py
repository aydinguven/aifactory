"""Race-free file access inside a workspace's storage directory.

Workspace storage is mounted into the user's container, so its owner can
create, rename and replace anything in it at any moment, including turning a
directory into a symbolic link that points outside the workspace. The worker
runs as root, so validating a path and then opening it by name is a
time-of-check/time-of-use race (the CVE-2018-15664 ``docker cp`` class): a
user who swaps a path component between the check and the open makes the
worker read or write files on the host.

Every operation here therefore opens first and checks second. The opened
descriptor's real location is read back from ``/proc/self/fd`` and must lie
inside the workspace root; all further work goes through that descriptor
(``dir_fd``), never through the name again. Symbolic links that stay inside
the workspace keep working.

Workers run on Linux. Local development on macOS uses the same descriptor
operations but checks the location by resolving the path; on Windows, which
has no ``dir_fd`` support, the operations fall back to plain path calls.
"""
from __future__ import annotations

import os
import secrets
import shutil
import stat
from pathlib import Path

_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_PROC_FD = Path("/proc/self/fd")
_HAS_PROC_FD = _PROC_FD.is_dir()
# Descriptor-relative calls are POSIX only; Windows development falls back to
# name-based calls (no worker runs there).
_FD_SAFE = (
    os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.mkdir in os.supports_dir_fd
    and shutil.rmtree.avoids_symlink_attacks
)


def _inside(root: Path, path: Path) -> bool:
    return path == root or root in path.parents


def _real_root(root: Path) -> Path:
    return Path(os.path.realpath(root))


def _check_path(root: Path, path: Path) -> None:
    if not _inside(_real_root(root), Path(os.path.realpath(path))):
        raise PermissionError("Workspace dışındaki dosyalara erişilemez.")


def is_inside(root: Path, path: Path) -> bool:
    """Whether ``path``, with symlinks resolved, is inside ``root`` (metadata only)."""
    return _inside(_real_root(root), Path(os.path.realpath(path)))


def _check_fd(fd: int, root: Path, fallback: Path) -> None:
    if _HAS_PROC_FD:
        actual = Path(os.readlink(_PROC_FD / str(fd)))
    else:
        actual = Path(os.path.realpath(fallback))
    if not _inside(_real_root(root), actual):
        raise PermissionError("Workspace dışındaki dosyalara erişilemez.")


def open_beneath(root: Path, target: Path, flags: int) -> int:
    """Open ``target`` and return its descriptor only if it lies inside ``root``."""
    fd = os.open(target, flags | _O_CLOEXEC)
    try:
        _check_fd(fd, root, target)
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_dir_beneath(root: Path, target: Path) -> int:
    return open_beneath(root, target, os.O_RDONLY | _O_DIRECTORY)


def open_file_for_read(root: Path, target: Path):
    """Open a regular file inside ``root`` for reading.

    ``O_NONBLOCK`` keeps a FIFO planted in the workspace from blocking the
    worker; anything that is not a regular file is refused.
    """
    if not _FD_SAFE:
        _check_path(root, target)
        return target.open("rb")
    fd = open_beneath(root, target, os.O_RDONLY | _O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise IsADirectoryError("Yalnızca normal dosyalar indirilebilir.")
        if _O_NONBLOCK:
            os.set_blocking(fd, True)
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def replace_file(root: Path, target: Path, source, chunk_size: int) -> None:
    """Atomically write ``source`` (a binary file object) to ``target``.

    The temporary file is created with ``O_EXCL | O_NOFOLLOW`` inside the
    verified parent directory, and the rename is relative to that directory,
    so neither step can be redirected outside the workspace. Replacing an
    existing leaf symbolic link replaces the link itself, not its target.
    """
    if not _FD_SAFE:
        _check_path(root, target.parent)
        temporary = target.parent / f".aifactory-upload-{secrets.token_hex(8)}"
        try:
            with temporary.open("xb") as output:
                source.seek(0)
                shutil.copyfileobj(source, output, chunk_size)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        return
    parent = open_dir_beneath(root, target.parent)
    try:
        name = f".aifactory-upload-{secrets.token_hex(8)}"
        fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC,
            0o600,
            dir_fd=parent,
        )
        try:
            with os.fdopen(fd, "wb") as output:
                source.seek(0)
                shutil.copyfileobj(source, output, chunk_size)
                output.flush()
                os.fsync(output.fileno())
            os.replace(name, target.name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                pass
    finally:
        os.close(parent)


def make_dirs(root: Path, target: Path) -> None:
    """``mkdir -p`` for ``target`` that never creates anything outside ``root``.

    Each missing component is created relative to its verified parent and is
    reopened with ``O_NOFOLLOW`` before the next one is created under it.
    """
    real_root = _real_root(root)
    try:
        relative = Path(os.path.realpath(target)).relative_to(real_root)
    except ValueError:
        raise PermissionError("Workspace dışındaki dosyalara erişilemez.") from None
    if not _FD_SAFE:
        target.mkdir(parents=True, exist_ok=True)
        return
    fd = open_dir_beneath(root, real_root)
    try:
        for part in relative.parts:
            if part in {"", ".", ".."}:
                raise PermissionError("Geçersiz dizin adı.")
            try:
                os.mkdir(part, 0o755, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(
                part, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC, dir_fd=fd
            )
            os.close(fd)
            fd = child
    finally:
        os.close(fd)


def remove(root: Path, target: Path) -> None:
    """Delete a file or a directory tree inside ``root``.

    The entry is looked up without following links, relative to its verified
    parent; ``shutil.rmtree`` with ``dir_fd`` is itself symlink-attack safe.
    """
    if target.name in {"", ".", ".."}:
        raise PermissionError("Workspace kök dizini silinemez.")
    if not _FD_SAFE:
        _check_path(root, target.parent)
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        elif target.exists() or target.is_symlink():
            target.unlink()
        else:
            raise FileNotFoundError("Dosya veya dizin bulunamadı.")
        return
    parent = open_dir_beneath(root, target.parent)
    try:
        try:
            info = os.stat(target.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            raise FileNotFoundError("Dosya veya dizin bulunamadı.") from None
        if stat.S_ISDIR(info.st_mode):
            shutil.rmtree(target.name, dir_fd=parent)
        else:
            os.unlink(target.name, dir_fd=parent)
    finally:
        os.close(parent)
