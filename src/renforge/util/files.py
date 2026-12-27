from __future__ import annotations

import errno
import hashlib
import json
import os
import secrets
import stat
import struct
import tempfile
from collections.abc import Mapping
from pathlib import Path, PurePath
from typing import Any, Iterable, Iterator, NoReturn, Union

DATA_ENCODING: str = "utf-8"
FILE_MODE: int = 0o644
_PRIVATE_DIR_MODE: int = 0o700
_PRIVATE_FILE_MODE: int = 0o600
_MODE_MASK: int = 0o777
_TEMP_ATTEMPTS: int = 32
_REPARSE_POINT: int = 0x400


class PrivatePathError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def receipt_path(project_root: str | Path, path: str | Path) -> str:
    """Name ``path`` for a write receipt (``files_touched``).

    A file inside the project is named by its project-relative POSIX path; a
    file outside it, such as one in a session's savedir, by its absolute
    POSIX path. A relative ``path`` is relative to the project root, never to
    the server's working directory.

    The path is resolved, so a receipt names where links lead (a receipt only
    reports). A path that cannot be resolved, such as a link loop
    (``RuntimeError`` on Python 3.11 and 3.12), is named as given, made
    absolute; so is the project root, since a receipt is built after the
    write and must not fail it.
    """
    root = receipt_root(project_root)
    return _receipt_name(root, receipt_target(root, path))


def receipt_root(project_root: str | Path) -> Path:
    """Resolve ``project_root`` once, for :func:`receipt_target` and :func:`receipt_names` to share."""
    return _resolve_or_absolute(Path(project_root).expanduser())


def receipt_target(root: Path, path: str | Path) -> Path:
    """Return the native path a receipt for ``path`` names, anchored at ``root`` and resolved.

    For a reply that labels a written directory beside its receipt, such as
    a save's ``savedir``, so the label and the receipt name the same place.
    ``root`` comes from :func:`receipt_root`.
    """
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    return _resolve_or_absolute(candidate)


def receipt_names(root: Path, targets: Iterable[Path]) -> list[str]:
    """Name ``targets`` that :func:`receipt_target` already resolved, without resolving them again.

    For a caller that must name exactly what it resolved once: a directory
    it also labels, or files it published under a resolved directory, whose
    names a later link must not redirect. ``root`` is the one from
    :func:`receipt_root` that the targets were anchored at.
    """
    return [_receipt_name(root, Path(target)) for target in targets]


def _resolve_or_absolute(path: Path) -> Path:
    """Resolve ``path``, or make it absolute as given when it cannot be resolved."""
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path.absolute()


def _receipt_name(root: PurePath, resolved: PurePath) -> str:
    """Name a resolved path relative to the resolved root, or absolute outside it, with ``/``."""
    try:
        return resolved.relative_to(root).as_posix()
    except ValueError:
        return resolved.as_posix()


def _open_regular_nofollow(path: Path) -> tuple[int, os.stat_result]:
    target = Path(path)
    before = target.lstat()
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
        raise OSError(errno.ELOOP, "path is not a regular non-symlink file", str(target))
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    # A file swapped for a FIFO after the lstat above would block the open
    # until a writer appears; non-blocking, it returns and fstat refuses it.
    # The flag changes nothing for a regular file.
    flags |= getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(target), flags)
    try:
        opened = os.fstat(fd)
        after = target.lstat()
        if (
            not stat.S_ISREG(opened.st_mode)
            or stat.S_ISLNK(after.st_mode)
            or not stat.S_ISREG(after.st_mode)
            or (opened.st_dev, opened.st_ino) != (after.st_dev, after.st_ino)
        ):
            raise OSError(errno.EAGAIN, "file changed while opening", str(target))
        return fd, opened
    except Exception:
        os.close(fd)
        raise


def hash_file_nofollow(path: Path) -> str:
    """Hash one stable regular-file descriptor without following the leaf."""
    fd, _opened = _open_regular_nofollow(path)
    try:
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        return digest.hexdigest()
    finally:
        os.close(fd)


def resolved_inside(path: Path, root: Path) -> bool:
    """Compare canonical paths without conflating case-sensitive Windows siblings."""
    if not path.is_relative_to(root):
        return False
    prefix = path.parts[:len(root.parts)]
    if prefix == root.parts:
        return True
    # Windows path equality folds case even on a case-sensitive directory.
    # Accept a different spelling only when it names the same directory.
    identity = _folder_id(root)
    return identity is not None and _folder_id(Path(*prefix)) == identity


def resolves_inside(path: Path, root: Path) -> bool:
    """Whether ``path``, after following links, is ``root`` or inside it.

    A project's ``game`` folder can itself be a link; scanning through one
    that points elsewhere would read files outside the project.
    """
    try:
        return resolved_inside(Path(path).resolve(), Path(root).resolve())
    except (OSError, RuntimeError):
        return False


# RenForge's own state in a project (project.RENFORGE_CACHE_DIR).
PROJECT_STATE_DIR: str = ".renforge"


def game_scan_root(game: Path, project_root: Path) -> Path | None:
    """Where the project's ``game`` folder really is, or None when no scan may read it.

    ``game`` can itself be a link. It is scanned only when it resolves to a
    folder strictly inside *project_root* and outside RenForge's own state
    folder: a ``game/`` that is the project root, or that lies in that
    state, would make a scan or the dashboard file view read RenForge's
    state as game files.
    """
    try:
        root = Path(project_root).resolve()
        real = Path(game).resolve()
    except (OSError, RuntimeError):
        return None
    if real == root or not resolved_inside(real, root) or real.is_relative_to(root / PROJECT_STATE_DIR):
        return None
    # By identity too: on a case-insensitive volume (macOS) ``.RENFORGE`` is
    # the state folder, yet not string-relative to ``.renforge``.
    refused = {_folder_id(root), _folder_id(root / PROJECT_STATE_DIR)} - {None}
    folder = real
    while folder != root:
        if _folder_id(folder) in refused:
            return None
        folder = folder.parent
    return real


def _folder_id(path: Path) -> tuple[int, int] | None:
    """``(st_dev, st_ino)`` of *path*, or None when it is missing or has no file number."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino) if st.st_ino else None


def _open_project_file(path: Path) -> int:
    """Open an approved canonical path through pinned directory handles."""
    if os.name != "nt" and not _posix_dir_fd_supported():
        raise OSError(errno.ENOTSUP, "directory-relative reads unavailable", str(path))
    try:
        fd, _opened = open_regular_at_nofollow(path.parent, path.name)
    except ValueError as exc:
        raise OSError(errno.ELOOP, "invalid project file path", str(path)) from exc
    return fd


def read_text_nofollow(path: Path, *, encoding: str = "utf-8", errors: str = "strict") -> str:
    """Read a canonical regular file, refusing links in every component."""
    fd = _open_project_file(path)
    # Text mode, like Path.read_text: universal newlines.
    with open(fd, "r", encoding=encoding, errors=errors) as handle:
        return handle.read()


def copy_regular_file_nofollow(
    source: Path,
    destination: Path,
    *,
    max_bytes: int,
) -> int:
    """Copy a regular source descriptor to a new file without following links."""
    source_fd, source_st = _open_regular_nofollow(source)
    target = Path(destination)
    target.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    destination_fd: int | None = None
    try:
        destination_fd = os.open(str(target), flags, stat.S_IMODE(source_st.st_mode))
        copied = 0
        while True:
            chunk = os.read(source_fd, min(1024 * 1024, max_bytes - copied + 1))
            if not chunk:
                break
            copied += len(chunk)
            if copied > max_bytes:
                raise OSError(errno.EFBIG, "file exceeds copy quota", str(source))
            view = memoryview(chunk)
            while view:
                written = os.write(destination_fd, view)
                if written <= 0:
                    raise OSError(errno.EIO, "could not write copied file", str(target))
                view = view[written:]
        os.fsync(destination_fd)
        return copied
    except Exception:
        if destination_fd is not None:
            os.close(destination_fd)
            destination_fd = None
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        raise
    finally:
        os.close(source_fd)
        if destination_fd is not None:
            os.close(destination_fd)


def _basename(name: str) -> str:
    if _leaf_name(Path(name)) != name:
        raise ValueError("name must be a basename: %s" % name)
    return name


def _temp_candidate() -> str:
    # Fixed length: a temp name built from the leaf overflowed the 255-unit
    # file name limit for a long but valid leaf.
    return ".rf-%s.tmp" % secrets.token_hex(8)


def _require_directory(path: Path) -> None:
    # Windows reports a path under a file as missing rather than ENOTDIR, so
    # the fallbacks check the immediate parent here. A missing folder means
    # the session stopped; a file in its place does not.
    if path.is_dir():
        return
    if os.path.lexists(path):
        raise NotADirectoryError(errno.ENOTDIR, "not a directory", str(path))
    raise FileNotFoundError(errno.ENOENT, "directory does not exist", str(path))


def open_regular_at_nofollow(directory: Path, name: str) -> tuple[int, os.stat_result]:
    """Open regular file *name* directly in *directory* without following links.

    Every component of *directory* is opened without following links, so pass
    a resolved path. Returns a read-only descriptor the caller closes. A leaf
    link or non-regular file raises ``OSError``, a linked directory component
    ``ValueError``, and a missing file or directory ``FileNotFoundError``.
    On Windows the leaf is opened at a pinned directory handle too; only a
    POSIX build without ``dir_fd`` checks the leaf alone.
    """
    leaf = _basename(name)
    if os.name == "nt":
        return _open_regular_at_nofollow_windows(Path(directory), leaf)
    if not _posix_dir_fd_supported():
        return _open_regular_nofollow(Path(directory) / leaf)
    dir_fd = _open_directory_chain_nofollow_posix(Path(directory), action="read")
    try:
        # O_NONBLOCK: a FIFO swapped in must fail the S_ISREG check, not hang the open.
        flags = _open_flags(
            os.O_RDONLY,
            getattr(os, "O_NOFOLLOW", 0),
            getattr(os, "O_NONBLOCK", 0),
            getattr(os, "O_BINARY", 0),
        )
        fd = os.open(leaf, flags, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise OSError(errno.EINVAL, "path is not a regular file", str(Path(directory) / leaf))
        return fd, opened
    except Exception:
        os.close(fd)
        raise


def make_directory_at_nofollow(path: Path, *, mode: int = _PRIVATE_DIR_MODE) -> None:
    """Create the folder *path* unless it exists, never through a link.

    Only the leaf is created, at a descriptor for its parent, and the parent's
    components are all opened without following links; nothing is resolved,
    so pass a path that is already canonical. A missing parent raises
    ``FileNotFoundError``, a parent that is a file ``NotADirectoryError``, a
    linked component or leaf ``ValueError``, and a leaf that is not a folder
    ``OSError``.
    """
    target = _absolute_path(path)
    leaf = _leaf_name(target)
    if os.name == "nt" or not _posix_dir_fd_supported():
        _make_directory_fallback(target)
        return
    parent_fd = _open_directory_chain_nofollow_posix(target.parent, action="savedir")
    try:
        try:
            os.mkdir(leaf, mode, dir_fd=parent_fd)
        except FileExistsError:
            pass
        flags = _open_flags(os.O_RDONLY, getattr(os, "O_DIRECTORY", 0), getattr(os, "O_NOFOLLOW", 0))
        try:
            leaf_fd = os.open(leaf, flags, dir_fd=parent_fd)
        except OSError as exc:
            try:
                st = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
            except OSError:
                st = None
            if _is_loop_error(exc) or (st is not None and stat.S_ISLNK(st.st_mode)):
                raise _symlink_error(target, action="savedir") from exc
            raise
        os.close(leaf_fd)
    finally:
        os.close(parent_fd)


def list_directory_nofollow(path: Path) -> list[str]:
    """Names in the folder *path*, reached without following any link.

    The names of :func:`scan_directory_nofollow`, with its errors, without
    reading each entry's metadata on POSIX.
    """
    if os.name == "nt":
        return [name for name, _st in _scan_directory_windows(Path(path))]
    # Unlike scan_directory_nofollow, names alone need no stat(dir_fd=...).
    if not _posix_dir_fd_supported() or os.listdir not in getattr(os, "supports_fd", set()):
        return os.listdir(_listing_target_by_path(path))
    dir_fd = _open_directory_chain_nofollow_posix(Path(path), action="list")
    try:
        return os.listdir(dir_fd)
    finally:
        os.close(dir_fd)


def scan_directory_nofollow(path: Path) -> list[tuple[str, os.stat_result]]:
    """Each entry of the folder *path* with its own metadata, never through a link.

    Every component is opened without following links, so a folder swapped
    for a link raises ``ValueError`` instead of listing the link's target.
    Entries are listed, and each one's metadata read without following it,
    at that same pinned descriptor (Windows: handle), so a linked entry
    reports itself. An entry that cannot be stat'ed (it vanished, or access
    is denied) is left out. A missing folder raises ``FileNotFoundError``.
    POSIX without ``dir_fd`` refuses a linked component, then lists and
    stats by path.
    """
    if os.name == "nt":
        return _scan_directory_windows(Path(path))
    if (
        not _posix_dir_fd_supported()
        or os.listdir not in getattr(os, "supports_fd", set())
        or os.stat not in getattr(os, "supports_dir_fd", set())
    ):
        target = _listing_target_by_path(path)
        return _stat_entries(os.listdir(target), lambda name: os.lstat(target / name))
    dir_fd = _open_directory_chain_nofollow_posix(Path(path), action="list")
    try:
        return _stat_entries(os.listdir(dir_fd), lambda name: _lstat_at_posix(dir_fd, name))
    finally:
        os.close(dir_fd)


def _listing_target_by_path(path: Path) -> Path:
    # POSIX without dir_fd: refuse a linked component, then list by path.
    target = _absolute_path(path)
    for component in _path_components(target):
        try:
            component.lstat()
        except FileNotFoundError:
            continue
        if _component_is_link(component):
            raise _symlink_error(component, action="list")
    return target


def _stat_entries(
    names: Iterable[str], lstat_entry: Any
) -> list[tuple[str, os.stat_result]]:
    """``(name, metadata)`` for each name; one that cannot be stat'ed is skipped."""
    entries: list[tuple[str, os.stat_result]] = []
    for name in names:
        try:
            st = lstat_entry(name)
        except OSError:
            continue
        if st is not None:
            entries.append((name, st))
    return entries


def _make_directory_fallback(target: Path) -> None:
    # Windows (and POSIX without dir_fd): refuse a link or reparse point at
    # any existing component, then create the leaf by path.
    for component in _path_components(target):
        try:
            component.lstat()
        except FileNotFoundError:
            continue
        if _component_is_link(component):
            raise _symlink_error(component, action="savedir")
    _require_directory(target.parent)
    try:
        target.mkdir()
    except FileExistsError:
        if _component_is_link(target):
            raise _symlink_error(target, action="savedir") from None
        if not target.is_dir():
            raise


def _read_fd_bounded(source_fd: int, *, max_bytes: int, label: str) -> Iterable[bytes]:
    copied = 0
    while True:
        chunk = os.read(source_fd, min(1024 * 1024, max_bytes - copied + 1))
        if not chunk:
            return
        copied += len(chunk)
        if copied > max_bytes:
            raise OSError(errno.EFBIG, "file exceeds copy quota", label)
        yield chunk


def replace_file_at_nofollow(
    directory: Path,
    name: str,
    source_fd: int,
    *,
    mode: int,
    mtime_ns: int,
    max_bytes: int,
) -> int:
    """Copy *source_fd* into *directory*/*name*, replacing it atomically.

    The copy goes to an exclusively created temp name at an anchored
    directory descriptor (Windows: handle), gets the timestamps, and is
    renamed over *name*, so a published file always carries them. On POSIX
    a link already at *name* is replaced, never followed; on Windows a link
    or reparse point there is refused (``ValueError``). On failure the temp
    is removed and *name* is untouched. A missing *directory* is never
    created (``FileNotFoundError``; a file in its place raises
    ``NotADirectoryError``). Returns the number of bytes copied.
    """
    leaf = _basename(name)
    mode &= _MODE_MASK
    target_dir = Path(directory)
    if os.name == "nt":
        # Windows has no file mode to keep; the copy is anchored the same way.
        return _replace_file_windows(
            target_dir, leaf, source_fd, mtime_ns=mtime_ns, max_bytes=max_bytes
        )
    if not _posix_dir_fd_supported():
        raise OSError("anchored nofollow writes require dir_fd support")
    dir_fd = _open_directory_chain_nofollow_posix(target_dir, action="copy")
    temp_name: str | None = None
    fd = -1
    try:
        flags = _open_flags(
            os.O_WRONLY,
            os.O_CREAT,
            os.O_EXCL,
            getattr(os, "O_NOFOLLOW", 0),
            getattr(os, "O_BINARY", 0),
        )
        for _ in range(_TEMP_ATTEMPTS):
            candidate = _temp_candidate()
            try:
                fd = os.open(candidate, flags, _PRIVATE_FILE_MODE, dir_fd=dir_fd)
            except FileExistsError:
                continue
            temp_name = candidate
            break
        else:
            raise OSError(errno.EEXIST, "failed to allocate a nofollow temporary file", str(target_dir))
        copied = 0
        for chunk in _read_fd_bounded(source_fd, max_bytes=max_bytes, label=str(target_dir / leaf)):
            view = memoryview(chunk)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError(errno.EIO, "could not write copied file", str(target_dir / leaf))
                view = view[written:]
            copied += len(chunk)
        os.fchmod(fd, mode)
        os.utime(fd, ns=(mtime_ns, mtime_ns))
        os.fsync(fd)
        owned, fd = fd, -1
        os.close(owned)
        os.rename(temp_name, leaf, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        temp_name = None
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
        return copied
    finally:
        if fd >= 0:
            os.close(fd)
        if temp_name is not None:
            try:
                os.unlink(temp_name, dir_fd=dir_fd)
            except OSError:
                pass
        os.close(dir_fd)


def write_exclusive_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(target), flags, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        raise


def _write_atomic_chunks(
    path: str | os.PathLike[str],
    chunks: Iterable[str | bytes],
    *,
    encoding: str,
    mode: int,
    follow_symlinks: bool,
    max_bytes: int | None = None,
) -> None:
    destination = Path(path).expanduser()
    if follow_symlinks:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination = destination.resolve()
        _write_atomic_chunks_follow(destination, chunks, encoding=encoding, mode=mode, max_bytes=max_bytes)
        return
    _write_atomic_anchored(
        destination,
        chunks,
        encoding=encoding,
        mode=mode,
        max_bytes=max_bytes,
    )


def _write_atomic_chunks_follow(
    destination: Path,
    chunks: Iterable[str | bytes],
    *,
    encoding: str,
    mode: int,
    max_bytes: int | None,
) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=destination.name, suffix=".tmp", dir=str(destination.parent))
    try:
        owned = fd
        fd = -1
        _write_chunks_to_fd(owned, chunks, encoding=encoding, mode=mode, max_bytes=max_bytes, own_fd=True)
        if not hasattr(os, "fchmod"):
            os.chmod(temp_name, mode)
        os.replace(temp_name, destination)
    finally:
        if fd >= 0:
            os.close(fd)
        if os.path.exists(temp_name):
            os.remove(temp_name)


def _leaf_name(path: Path) -> str:
    name = path.name
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        raise ValueError("destination name must be a basename: %s" % path)
    return name


def _iter_encoded_chunks(
    chunks: Iterable[str | bytes],
    *,
    encoding: str,
    max_bytes: int | None,
) -> Iterable[bytes]:
    written = 0
    for chunk in chunks:
        encoded = chunk.encode(encoding) if isinstance(chunk, str) else chunk
        written += len(encoded)
        if max_bytes is not None and written > max_bytes:
            raise ValueError("atomic-write payload exceeds %d bytes" % max_bytes)
        yield encoded


def _write_chunks_to_fd(
    fd: int,
    chunks: Iterable[str | bytes],
    *,
    encoding: str,
    mode: int,
    max_bytes: int | None,
    own_fd: bool,
) -> None:
    handle = os.fdopen(fd, "wb") if own_fd else os.fdopen(fd, "wb", closefd=False)
    try:
        for encoded in _iter_encoded_chunks(
            chunks,
            encoding=encoding,
            max_bytes=max_bytes,
        ):
            handle.write(encoded)
        handle.flush()
        os.fsync(handle.fileno())
        if hasattr(os, "fchmod"):
            os.fchmod(handle.fileno(), mode)
    finally:
        handle.close()


def _symlink_error(path: Path | str, *, action: str) -> ValueError:
    return ValueError("%s destination must not be a symlink: %s" % (action, path))


def _is_loop_error(exc: OSError) -> bool:
    return exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", errno.ELOOP)}


def _posix_dir_fd_supported() -> bool:
    supported = getattr(os, "supports_dir_fd", set())
    return all(fn in supported for fn in (os.mkdir, os.open, os.rename, os.unlink))


def _open_directory_chain_nofollow_posix(
    path: Path,
    *,
    action: str = "atomic-write",
    create: bool = False,
) -> int:
    """Open every directory component relative to the previously pinned one.

    Only the last component is opened for reading (a caller lists it or
    fsyncs it). Each ancestor is opened search-only where the platform has
    such a handle, so a folder below an ancestor the user may traverse but
    not list is still reached.
    """
    target = _absolute_path(path)
    flags = _open_flags(os.O_RDONLY, getattr(os, "O_DIRECTORY", 0), getattr(os, "O_NOFOLLOW", 0))
    ancestor_flags = _ancestor_open_flags(flags)
    anchor = Path(target.anchor) if target.anchor else Path.cwd()
    relative_parts = target.parts[1:] if target.anchor else target.parts
    fd = _open_ancestor_posix(str(anchor), ancestor_flags if relative_parts else flags, flags)
    try:
        current_path = anchor
        last = len(relative_parts) - 1
        for index, part in enumerate(relative_parts):
            current_path = current_path / part
            part_flags = flags if index == last else ancestor_flags
            try:
                child_fd = _open_ancestor_posix(part, part_flags, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
                child_fd = _open_ancestor_posix(part, part_flags, flags, dir_fd=fd)
            except OSError as exc:
                try:
                    child = os.stat(part, dir_fd=fd, follow_symlinks=False)
                except OSError:
                    child = None
                if _is_loop_error(exc) or (child is not None and stat.S_ISLNK(child.st_mode)):
                    raise _symlink_error(current_path, action=action) from exc
                raise
            try:
                if not stat.S_ISDIR(os.fstat(child_fd).st_mode):
                    raise OSError(errno.ENOTDIR, "path component is not a directory", str(current_path))
            except Exception:
                os.close(child_fd)
                raise
            os.close(fd)
            fd = child_fd
        return fd
    except Exception:
        os.close(fd)
        raise


def _ancestor_open_flags(read_flags: int) -> int:
    """Flags for a directory that is only traversed, never listed.

    Linux has ``O_PATH`` and some other systems ``O_SEARCH``; both need only
    search permission on the folder. With ``O_DIRECTORY`` and ``O_NOFOLLOW``
    kept, a link in that place still fails the open. A platform with neither
    opens the ancestor for reading, as before.
    """
    search = getattr(os, "O_PATH", 0) or getattr(os, "O_SEARCH", 0)
    if not search:
        return read_flags
    return _open_flags(search, getattr(os, "O_DIRECTORY", 0), getattr(os, "O_NOFOLLOW", 0))


def _open_ancestor_posix(name: str, flags: int, read_flags: int, *, dir_fd: int | None = None) -> int:
    """Open one chain component with *flags*, or with *read_flags* where they are refused.

    *flags* may be the search-only flags of :func:`_ancestor_open_flags`.
    Only ``EINVAL`` for those flags falls back; any other error is raised.
    """
    try:
        return os.open(name, flags, dir_fd=dir_fd)
    except OSError as exc:
        # A kernel older than the headers Python was built with rejects the
        # search-only flag itself; fall back to the read-only open.
        if flags == read_flags or exc.errno != errno.EINVAL:
            raise
        return os.open(name, read_flags, dir_fd=dir_fd)


def _lstat_at_posix(dir_fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except TypeError:
        try:
            return os.lstat(name, dir_fd=dir_fd)
        except FileNotFoundError:
            return None


def _reject_leaf_symlink_posix(dir_fd: int, name: str, destination: Path) -> None:
    st = _lstat_at_posix(dir_fd, name)
    if st is not None and stat.S_ISLNK(st.st_mode):
        raise _symlink_error(destination, action="atomic-write")


def _write_atomic_anchored_posix(
    destination: Path,
    chunks: Iterable[str | bytes],
    *,
    encoding: str,
    mode: int,
    max_bytes: int | None,
) -> None:
    name = _leaf_name(destination)
    parent = _absolute_path(destination).parent
    destination = parent / name
    dir_fd = _open_directory_chain_nofollow_posix(parent, create=True)
    temp_name: str | None = None
    fd = -1
    try:
        _reject_leaf_symlink_posix(dir_fd, name, destination)
        flags = _open_flags(
            os.O_WRONLY,
            os.O_CREAT,
            os.O_EXCL,
            getattr(os, "O_NOFOLLOW", 0),
            getattr(os, "O_BINARY", 0),
        )
        last_error: BaseException | None = None
        for _ in range(_TEMP_ATTEMPTS):
            candidate = _temp_candidate()
            try:
                fd = os.open(candidate, flags, mode, dir_fd=dir_fd)
                temp_name = candidate
                break
            except FileExistsError as exc:
                last_error = exc
                continue
            except OSError as exc:
                if _is_loop_error(exc):
                    raise _symlink_error(parent / candidate, action="atomic-write") from exc
                raise
        else:
            raise OSError("failed to allocate a nofollow temporary file in %s" % parent) from last_error
        owned = fd
        fd = -1
        _write_chunks_to_fd(owned, chunks, encoding=encoding, mode=mode, max_bytes=max_bytes, own_fd=True)
        if not hasattr(os, "fchmod"):
            os.chmod(temp_name, mode, dir_fd=dir_fd)
        _reject_leaf_symlink_posix(dir_fd, name, destination)
        os.rename(temp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        temp_name = None
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
    finally:
        if fd >= 0:
            os.close(fd)
        if temp_name is not None:
            try:
                os.unlink(temp_name, dir_fd=dir_fd)
            except OSError:
                pass
        os.close(dir_fd)


def _append_nofollow_posix(path: Path, data: bytes, *, mode: int) -> None:
    name = _leaf_name(path)
    parent = _absolute_path(path).parent
    path = parent / name
    dir_fd = _open_directory_chain_nofollow_posix(parent, action="append", create=True)
    try:
        flags = _open_flags(
            os.O_WRONLY,
            os.O_CREAT,
            os.O_APPEND,
            getattr(os, "O_NOFOLLOW", 0),
            getattr(os, "O_BINARY", 0),
        )
        try:
            fd = os.open(name, flags, mode, dir_fd=dir_fd)
        except OSError as exc:
            if _is_loop_error(exc):
                raise _symlink_error(path, action="append") from exc
            raise
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("append destination is not a regular file: %s" % path)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError(errno.EIO, "could not append", str(path))
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)


def _write_atomic_anchored(
    destination: Path,
    chunks: Iterable[str | bytes],
    *,
    encoding: str,
    mode: int,
    max_bytes: int | None,
) -> None:
    if os.name == "nt":
        _write_atomic_anchored_windows(
            destination, chunks, encoding=encoding, mode=mode, max_bytes=max_bytes
        )
        return
    if not _posix_dir_fd_supported():
        raise OSError("anchored nofollow writes require dir_fd support")
    _write_atomic_anchored_posix(
        destination, chunks, encoding=encoding, mode=mode, max_bytes=max_bytes
    )


def append_nofollow(path: str | os.PathLike[str], data: bytes, *, mode: int = 0o600) -> None:
    """Append to a regular file through a nofollow directory descriptor."""
    target = Path(path).expanduser()
    if os.name == "nt":
        _append_nofollow_windows(target, data, mode=mode)
        return
    if not _posix_dir_fd_supported():
        raise OSError("anchored nofollow writes require dir_fd support")
    _append_nofollow_posix(target, data, mode=mode)


def write_atomic(
    path: str | os.PathLike[str],
    data: Union[str, bytes],
    *,
    encoding: str = DATA_ENCODING,
    mode: int = FILE_MODE,
    follow_symlinks: bool = True,
) -> None:
    _write_atomic_chunks(
        path,
        (data,),
        encoding=encoding,
        mode=mode,
        max_bytes=None,
        follow_symlinks=follow_symlinks,
    )


def write_json_atomic(
    path: str | os.PathLike[str],
    data: Any,
    *,
    encoding: str = DATA_ENCODING,
    mode: int = FILE_MODE,
    follow_symlinks: bool = True,
    max_bytes: int | None = None,
) -> None:
    chunks = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).iterencode(data)
    _write_atomic_chunks(
        path,
        chunks,
        encoding=encoding,
        mode=mode,
        follow_symlinks=follow_symlinks,
        max_bytes=max_bytes,
    )


def ensure_private_directory(path: Path) -> Path:
    """Create or validate a private directory. Never repairs unsafe paths."""
    target = Path(path).expanduser()
    if os.name == "nt":
        return _ensure_private_directory_windows(target)
    return _ensure_private_directory_posix(target)


def ensure_nofollow_directory(path: Path) -> Path:
    """Create a directory without traversing symlink/reparse-point components."""
    target = _reject_link_components(
        Path(path).expanduser(),
        code="PRIVATE_DIRECTORY_UNSAFE",
        include_leaf=True,
    )
    _materialize_ancestor_dirs(target / ".leaf", code="PRIVATE_DIRECTORY_UNSAFE")
    try:
        st = target.lstat()
    except FileNotFoundError:
        raise PrivatePathError(
            "PRIVATE_DIRECTORY_UNSAFE",
            "directory was not created: %s" % target,
        )
    if _component_is_link(target):
        raise PrivatePathError(
            "PRIVATE_DIRECTORY_UNSAFE",
            "directory must not be a symlink or reparse point: %s" % target,
        )
    if not stat.S_ISDIR(st.st_mode):
        raise PrivatePathError(
            "PRIVATE_DIRECTORY_UNSAFE",
            "path is not a directory: %s" % target,
        )
    return target


def read_regular_file_nofollow(path: Path, *, max_bytes: int) -> bytes:
    """Read a private regular file without following links."""
    if not isinstance(max_bytes, int) or max_bytes < 0:
        raise PrivatePathError("PRIVATE_FILE_UNSAFE", "max_bytes must be a non-negative integer")
    target = Path(path).expanduser()
    if os.name == "nt":
        return _read_regular_file_windows(target, max_bytes=max_bytes)
    return _read_regular_file_posix(target, max_bytes=max_bytes)


def atomic_write_private_json(path: Path, payload: Mapping[str, Any], *, max_bytes: int) -> None:
    """Atomically publish private JSON with exclusive no-follow temporaries."""
    if not isinstance(payload, Mapping):
        raise PrivatePathError("PRIVATE_FILE_UNSAFE", "payload must be a mapping")
    if not isinstance(max_bytes, int) or max_bytes < 0:
        raise PrivatePathError("PRIVATE_FILE_UNSAFE", "max_bytes must be a non-negative integer")
    target = Path(path).expanduser()
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(DATA_ENCODING)
    if len(encoded) > max_bytes:
        raise PrivatePathError(
            "PRIVATE_FILE_UNSAFE",
            "private JSON payload exceeds %d bytes" % max_bytes,
        )
    if os.name == "nt":
        _atomic_write_private_bytes_windows(target, encoded)
    else:
        _atomic_write_private_bytes_posix(target, encoded)


def _private_error(code: str, message: str, cause: BaseException | None = None) -> NoReturn:
    err = PrivatePathError(code, message)
    if cause is not None:
        raise err from cause
    raise err


def _dir_unsafe(message: str, cause: BaseException | None = None) -> NoReturn:
    _private_error("PRIVATE_DIRECTORY_UNSAFE", message, cause)


def _file_unsafe(message: str, cause: BaseException | None = None) -> NoReturn:
    _private_error("PRIVATE_FILE_UNSAFE", message, cause)


def _is_symlink(path: Path) -> bool:
    try:
        return stat.S_ISLNK(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def fsync_directory(path: Path) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _open_flags(*bits: int) -> int:
    flags = 0
    for bit in bits:
        flags |= bit
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    return flags


def _absolute_path(path: Path) -> Path:
    target = Path(path).expanduser()
    return target if target.is_absolute() else (Path.cwd() / target)


def _path_components(path: Path) -> list[Path]:
    """Root-to-leaf components without resolving symlinks."""
    target = _absolute_path(path)
    current = Path(target.anchor)
    components = [current] if target.anchor else []
    for part in target.parts[1:]:
        current = current / part
        components.append(current)
    return components


def _component_is_link(path: Path) -> bool:
    if os.name == "nt":
        return path.is_symlink() or _win_is_reparse(path)
    return _is_symlink(path)


# A Windows reparse tag with this bit is a name surrogate: it redirects to
# another file or folder (symlinks, junctions and the like). Cloud-file
# placeholders and deduplicated files lack it.
_REPARSE_TAG_NAME_SURROGATE: int = 0x20000000


def _windows() -> bool:
    return os.name == "nt"


def _lstat(path: Path) -> os.stat_result:
    return os.lstat(path)


def is_link(path: Path) -> bool:
    """True when *path* itself is a symlink or, on Windows, a junction or other name-surrogate reparse point.

    Only these redirect to another tree. Other Windows reparse points, such
    as cloud-file placeholders (OneDrive Files On-Demand) or deduplicated
    files, are ordinary folders and files to a project scan; a reparse point
    whose tag cannot be read counts as a link. A missing path is not a link;
    any other ``lstat`` error is raised.
    """
    try:
        st = _lstat(Path(path))
    except FileNotFoundError:
        return False
    return _stat_is_link(st)


def _stat_is_link(st: os.stat_result) -> bool:
    """:func:`is_link` for an ``lstat`` result."""
    if stat.S_ISLNK(st.st_mode):
        return True
    if not _windows() or not getattr(st, "st_file_attributes", 0) & _REPARSE_POINT:
        return False
    # A tag of 0 (unreadable, or a non-surrogate point lstat traversed)
    # counts as a link. That is the safe side: a link is resolved and must
    # stay inside the scanned tree, so misclassifying a placeholder as a
    # link costs a resolve, never a skipped folder that stays inside.
    tag = getattr(st, "st_reparse_tag", 0)
    return not tag or bool(tag & _REPARSE_TAG_NAME_SURROGATE)


SCRIPT_SUFFIX: str = ".rpy"


def scan_target(path: Path, tree: Path, *, suffix: str | None = SCRIPT_SUFFIX) -> Path | None:
    """The path a scan of *tree* reads for *path*, or None when it must not follow it.

    *tree* is the scanned folder (a project's ``game/``), already resolved,
    and *path* names an entry of a folder known to be inside it: one
    :func:`walk_project` yielded, or *tree* itself. Such an entry that is
    not a link is returned as given. A link is resolved once, strictly
    (a dangling link or a loop is refused), and returned resolved only when
    the target is inside *tree* and, when *suffix* is given, its name ends
    in *suffix*. A game folder is untrusted: a link in it must not make a
    scan read RenForge's own state, another project file, or anything else
    on the machine. The caller reads exactly the returned path, without
    following a link at its leaf (:func:`read_project_text`), so what was
    checked is what is read.
    """
    target = Path(path)
    try:
        if not is_link(target):
            return target
        real = target.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not resolved_inside(real, tree) or (suffix is not None and not real.name.endswith(suffix)):
        return None
    return real


def link_refused(path: Path, tree: Path, *, suffix: str | None = SCRIPT_SUFFIX) -> bool:
    """Whether *path* is a link that :func:`scan_target` refuses.

    Unlike :func:`scan_target`, which fails closed, an entry whose link
    state cannot be read raises that ``OSError``: it is not known to be a
    link, so a caller that must not miss a script reports the error
    instead of skipping it.
    """
    if not is_link(Path(path)):
        return False
    try:
        real = path.resolve(strict=True)
    except (FileNotFoundError, NotADirectoryError, RuntimeError):
        return True
    except OSError as exc:
        if _is_loop_error(exc):
            return True
        raise
    return not resolved_inside(real, tree) or (suffix is not None and not real.name.endswith(suffix))


def scan_stat(path: Path, tree: Path, *, suffix: str | None = SCRIPT_SUFFIX) -> os.stat_result | None:
    """The ``stat`` of what a scan of *tree* reads for *path* (see :func:`scan_target`), or None.

    One ``lstat`` for an entry that is not a link, so listing a large
    project costs no more than before.
    """
    try:
        st = _lstat(path)
        if not _stat_is_link(st):
            return st
    except OSError:
        return None
    target = scan_target(path, tree, suffix=suffix)
    if target is None:
        return None
    try:
        return target.stat()
    except OSError:
        return None


def read_project_text(
    path: Path, tree: Path, *, suffix: str = SCRIPT_SUFFIX, encoding: str = "utf-8", errors: str = "strict"
) -> str:
    """Read a file found by a scan of the resolved *tree*, following a link only as :func:`scan_target` allows.

    Raises ``OSError`` for a link that leads out of *tree*, to a name
    without *suffix*, or nowhere, and for anything that is not a regular
    file (a link swapped in after the check included).
    """
    return read_text_nofollow(_checked_target(path, tree, suffix), encoding=encoding, errors=errors)


def read_project_lines(
    path: Path, tree: Path, *, suffix: str = SCRIPT_SUFFIX, encoding: str = "utf-8", errors: str = "strict"
) -> list[str]:
    """:func:`read_project_text` split as ``readlines`` splits it, without holding the whole text as well."""
    fd = _open_project_file(_checked_target(path, tree, suffix))
    with open(fd, "r", encoding=encoding, errors=errors) as handle:
        return handle.readlines()


def _checked_target(path: Path, tree: Path, suffix: str) -> Path:
    target = scan_target(path, tree, suffix=suffix)
    if target is None:
        raise OSError(errno.EACCES, "path leads out of the scanned folder", str(path))
    # A walk may reach an ordinary file through an in-tree directory alias.
    # Canonicalize only its parent, then pin every component during the open.
    try:
        parent = target.parent.resolve(strict=True)
    except RuntimeError as exc:
        raise OSError(errno.ELOOP, "loop in project directory", str(path)) from exc
    if not resolved_inside(parent, tree):
        raise OSError(errno.EACCES, "parent outside the scanned folder", str(path))
    return parent / target.name


def walk_project(top: str | Path, tree: str | Path | None = None) -> Iterator[tuple[str, list[str], list[str]]]:
    """Walk ``top`` like :func:`os.walk`, entering a linked folder only when it resolves inside ``tree``.

    ``tree`` defaults to ``top``. Ren'Py enters a symlinked folder or
    junction under ``game/`` (``renpy.loader.walkdir`` uses
    ``DirEntry.is_dir()``), so a link that leads to another folder of the
    scanned tree is walked. One that leads out of ``tree``, or whose link
    state or target cannot be read (for example a POSIX folder listed
    without search permission), is pruned. Pruning is done here because
    ``os.walk`` and pathlib may enter a Windows junction, depending on the
    Python version. A folder that is not a link lies inside its parent, so
    it is entered without a resolve; only links cost one. Each real folder
    is walked once: the folders reached without a link first, in
    :func:`os.walk` order, then each linked folder not walked yet, under the
    link's path. So a folder reachable both ways keeps its plain path, a
    link loop ends, and links add no work to a scan. A link to ``top`` or
    one of its ancestors is not entered: it would walk ``top`` again from
    above. ``top`` itself is walked as given: a caller checks where it
    leads first, with :func:`game_scan_root` or :func:`resolves_inside`.
    Files are listed as found: a caller reads one with
    :func:`read_project_text`.
    """
    try:
        top_real = Path(top).resolve()
        tree_real = top_real if tree is None else Path(tree).resolve()
    except (OSError, RuntimeError):
        return
    # Folders by their real path as a string: Windows Path equality ignores
    # case, and a case-sensitive folder there can hold Scenes and scenes.
    # Both sides come from the file system's own names, so one folder is one key.
    walked: set[str] = {os.fspath(top_real)}
    covered: set[Path] = set()
    _cover(top_real, tree_real, covered)
    above_top = {os.fspath(folder) for folder in covered}
    # Linked folders, walked after the plain tree: (path, real folder).
    links: list[tuple[str, Path]] = []
    yield from _walk_folders(os.fspath(top), top_real, tree_real, walked, links)
    for path, real in links:  # grows while it is walked
        key = os.fspath(real)
        if key in walked or key in above_top:
            continue
        walked.add(key)
        yield from _walk_folders(path, real, tree_real, walked, links)


def _walk_folders(
    top: str, top_real: Path, tree: Path, walked: set[str], links: list[tuple[str, Path]]
) -> Iterator[tuple[str, list[str], list[str]]]:
    """:func:`os.walk` of *top* entering only folders not yet walked; a linked folder is queued on *links*."""
    real_of = {top: top_real}
    for current, dirs, filenames in os.walk(top, followlinks=True):
        current_real = real_of.pop(current, None)
        kept = []
        for name in dirs:
            child = os.path.join(current, name)
            found = _folder_real(Path(child), current_real, tree)
            if found is None:
                continue
            real, linked = found
            if linked:
                links.append((child, real))
            elif os.fspath(real) not in walked:
                walked.add(os.fspath(real))
                real_of[child] = real
                kept.append(name)
        dirs[:] = kept
        yield current, dirs, filenames


def _cover(folder: Path, tree: Path, covered: set[Path]) -> None:
    """Add *folder* and its ancestors up to *tree* to *covered*, stopping at one already there."""
    while folder not in covered:
        covered.add(folder)
        if folder == tree or folder.parent == folder or not folder.is_relative_to(tree):
            return
        folder = folder.parent


def _folder_real(path: Path, parent_real: Path | None, tree: Path) -> tuple[Path, bool] | None:
    """Where the folder *path* really is and whether it is a link, or None when the walk must not enter it."""
    try:
        linked = is_link(path)
        if not linked and parent_real is not None:
            return parent_real / path.name, False
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None  # fail closed: its link state or target cannot be read
    if not resolves_inside(path, tree):
        return None
    return real, linked


def _reject_link_components(path: Path, *, code: str, include_leaf: bool) -> Path:
    """Fail closed when any existing component is a symlink/reparse point.

    Callers should pass canonical absolute project paths so host aliases such as
    macOS ``/var`` → ``/private/var`` are already resolved. The project root is
    not required to be mode-private — only free of intermediate link components.
    """
    target = _absolute_path(path)
    components = _path_components(target)
    if not include_leaf and components:
        components = components[:-1]
    for component in components:
        try:
            if os.name == "nt":
                exists = component.exists() or component.is_symlink() or _win_is_reparse(component)
            else:
                component.lstat()
                exists = True
        except FileNotFoundError:
            continue
        except OSError as exc:
            _private_error(code, "failed to inspect path component: %s" % component, exc)
        if not exists:
            continue
        if _component_is_link(component):
            _private_error(
                code,
                "path component must not be a symlink or reparse point: %s" % component,
            )
    return target


def _materialize_ancestor_dirs(path: Path, *, code: str) -> None:
    """Create missing non-leaf ancestors as real directories; never through links."""
    for component in _path_components(path)[:-1]:
        try:
            st = component.lstat()
        except FileNotFoundError:
            try:
                os.mkdir(str(component))
            except FileExistsError:
                if _component_is_link(component):
                    _private_error(
                        code,
                        "path component must not be a symlink or reparse point: %s" % component,
                    )
                continue
            except OSError as exc:
                _private_error(code, "failed to create path component: %s" % component, exc)
            continue
        except OSError as exc:
            _private_error(code, "failed to inspect path component: %s" % component, exc)
        if _component_is_link(component):
            _private_error(
                code,
                "path component must not be a symlink or reparse point: %s" % component,
            )
        if not stat.S_ISDIR(st.st_mode):
            _private_error(code, "path component is not a directory: %s" % component)


def _lstat_or(path: Path, *, code: str) -> os.stat_result:
    try:
        return path.lstat()
    except FileNotFoundError:
        _private_error(code, "path does not exist: %s" % path)
    except OSError as exc:
        _private_error(code, "failed to stat path: %s" % path, exc)


def _validate_posix_dir(path: Path) -> Path:
    st = _lstat_or(path, code="PRIVATE_DIRECTORY_UNSAFE")
    if stat.S_ISLNK(st.st_mode):
        _dir_unsafe("private directory must not be a symlink: %s" % path)
    if not stat.S_ISDIR(st.st_mode):
        _dir_unsafe("private path is not a directory: %s" % path)
    if st.st_uid != os.geteuid():
        _dir_unsafe("private directory is not owned by the current user: %s" % path)
    if (st.st_mode & _MODE_MASK) != _PRIVATE_DIR_MODE:
        _dir_unsafe("private directory mode must be 0700: %s" % path)
    return path


def _validate_posix_file_stat(st: os.stat_result, path: Path) -> None:
    if not stat.S_ISREG(st.st_mode):
        _file_unsafe("private path is not a regular file: %s" % path)
    if st.st_uid != os.geteuid():
        _file_unsafe("private file is not owned by the current user: %s" % path)
    if (st.st_mode & _MODE_MASK) != _PRIVATE_FILE_MODE:
        _file_unsafe("private file mode must be 0600: %s" % path)


def _validate_posix_fd(fd: int, path: Path, expected: os.stat_result | None = None) -> os.stat_result:
    try:
        st = os.fstat(fd)
    except OSError as exc:
        _file_unsafe("failed to fstat private file: %s" % path, exc)
    _validate_posix_file_stat(st, path)
    if expected is not None and (st.st_dev != expected.st_dev or st.st_ino != expected.st_ino):
        _file_unsafe("private file identity changed during open: %s" % path)
    return st


def _ensure_private_directory_posix(path: Path) -> Path:
    target = _reject_link_components(path, code="PRIVATE_DIRECTORY_UNSAFE", include_leaf=True)
    if _is_symlink(target) or target.exists():
        return _validate_posix_dir(target)

    _materialize_ancestor_dirs(target, code="PRIVATE_DIRECTORY_UNSAFE")
    try:
        os.mkdir(str(target), _PRIVATE_DIR_MODE)
    except FileExistsError:
        _reject_link_components(target, code="PRIVATE_DIRECTORY_UNSAFE", include_leaf=True)
        return _validate_posix_dir(target)
    except OSError as exc:
        _dir_unsafe("failed to create private directory: %s" % target, exc)

    validated = _validate_posix_dir(target)
    parent = target.parent
    fsync_directory(parent if parent != target else validated)
    return validated


def _read_regular_file_posix(path: Path, *, max_bytes: int) -> bytes:
    target = _reject_link_components(path, code="PRIVATE_FILE_UNSAFE", include_leaf=True)
    st = _lstat_or(target, code="PRIVATE_FILE_UNSAFE")
    _validate_posix_file_stat(st, target)
    if st.st_size > max_bytes:
        _file_unsafe("private file exceeds %d bytes: %s" % (max_bytes, target))

    flags = _open_flags(os.O_RDONLY, getattr(os, "O_NOFOLLOW", 0))
    try:
        fd = os.open(str(target), flags)
    except OSError as exc:
        _file_unsafe("failed to open private file: %s" % target, exc)
    try:
        _validate_posix_fd(fd, target, expected=st)
        payload = os.read(fd, max_bytes + 1)
    except PrivatePathError:
        raise
    except OSError as exc:
        _file_unsafe("failed to read private file: %s" % target, exc)
    finally:
        os.close(fd)

    if len(payload) > max_bytes:
        _file_unsafe("private file exceeds %d bytes: %s" % (max_bytes, target))
    return payload


def _open_private_temp_posix(directory: Path, *, prefix: str) -> tuple[int, Path]:
    flags = _open_flags(os.O_WRONLY, os.O_CREAT, os.O_EXCL, getattr(os, "O_NOFOLLOW", 0))
    last_error: BaseException | None = None
    for _ in range(_TEMP_ATTEMPTS):
        temp_path = directory / ("%s.%s.tmp" % (prefix, secrets.token_hex(8)))
        try:
            fd = os.open(str(temp_path), flags, _PRIVATE_FILE_MODE)
        except FileExistsError as exc:
            last_error = exc
            continue
        except OSError as exc:
            _file_unsafe("failed to create private temporary file in %s" % directory, exc)
        try:
            _validate_posix_fd(fd, temp_path)
        except PrivatePathError:
            try:
                os.close(fd)
            finally:
                try:
                    os.unlink(str(temp_path))
                except OSError:
                    pass
            raise
        return fd, temp_path
    _file_unsafe("failed to allocate a private temporary file in %s" % directory, last_error)


def _require_private_parent(path: Path) -> Path:
    try:
        return ensure_private_directory(path.parent)
    except PrivatePathError as exc:
        if exc.code == "PRIVATE_DIRECTORY_UNSAFE":
            _file_unsafe(exc.message, exc)
        raise


def _require_existing_private_file_posix(path: Path) -> None:
    if not (path.exists() or _is_symlink(path)):
        return
    if _is_symlink(path):
        _file_unsafe("private file destination must not be a symlink: %s" % path)
    st = _lstat_or(path, code="PRIVATE_FILE_UNSAFE")
    _validate_posix_file_stat(st, path)


def _atomic_write_private_bytes_posix(path: Path, data: bytes) -> None:
    target = _reject_link_components(path, code="PRIVATE_FILE_UNSAFE", include_leaf=True)
    parent = _require_private_parent(target)
    _require_existing_private_file_posix(target)

    fd, temp_path = _open_private_temp_posix(parent, prefix=".%s" % target.name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            _validate_posix_fd(handle.fileno(), temp_path)
        if _is_symlink(target):
            _file_unsafe("private file destination must not be a symlink: %s" % target)
        os.replace(str(temp_path), str(target))
        fsync_directory(parent)
    except PrivatePathError:
        raise
    except OSError as exc:
        _file_unsafe("failed to publish private file: %s" % target, exc)
    finally:
        try:
            if temp_path.exists() or _is_symlink(temp_path):
                os.unlink(str(temp_path))
        except OSError:
            pass


# --- Windows: reject reparse points; protected current-user DACL ---


def _win_attrs(path: Path) -> int:
    import ctypes
    from ctypes import wintypes

    get_attrs = ctypes.windll.kernel32.GetFileAttributesW  # type: ignore[attr-defined]
    get_attrs.argtypes = [wintypes.LPCWSTR]
    get_attrs.restype = wintypes.DWORD
    value = int(get_attrs(str(path)))
    if value == 0xFFFFFFFF:
        err = ctypes.GetLastError()
        if err in {2, 3}:
            raise FileNotFoundError(str(path))
        raise OSError(err, "GetFileAttributesW failed for %s" % path)
    return value


def _win_is_reparse(path: Path) -> bool:
    try:
        st = os.stat(str(path), follow_symlinks=False)
        attrs = getattr(st, "st_file_attributes", None)
        if attrs is not None:
            return bool(attrs & _REPARSE_POINT)
    except FileNotFoundError:
        return False
    except OSError as exc:
        _file_unsafe("failed to inspect path attributes: %s" % path, exc)
    try:
        return bool(_win_attrs(path) & _REPARSE_POINT)
    except FileNotFoundError:
        return False
    except OSError as exc:
        _file_unsafe("failed to inspect path attributes: %s" % path, exc)


def _win_advapi_kernel() -> tuple[Any, Any]:
    """Load kernel32/advapi32 with WinDLL so GetLastError is reliable."""
    import ctypes

    # WinDLL (stdcall) + use_last_error is required: cdll/windll without
    # use_last_error can report stale errors after a failed security call.
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]
    return kernel32, advapi32


def _win_bind_sid_apis(kernel32: Any, advapi32: Any) -> None:
    """Declare pointer-width argtypes for SID helpers.

    Without argtypes, ctypes defaults integer arguments to c_int (32-bit). A
    64-bit PSID from TOKEN_USER then raises ``OverflowError: int too long to
    convert`` on ConvertSidToStringSidW — the Windows CI failure mode.
    """
    import ctypes
    from ctypes import wintypes

    if getattr(advapi32, "_renforge_sid_bound", False):
        return

    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL

    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL

    # PSID is a pointer: must be c_void_p (pointer-width), never c_int.
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL

    # SetFileSecurityW ignores PROTECTED_DACL_SECURITY_INFORMATION; use
    # SetNamedSecurityInfoW so SE_DACL_PROTECTED actually sticks on NTFS.
    advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD

    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL

    # Out-params are pointer-to-pointer (PSID*, PACL*, PSECURITY_DESCRIPTOR*).
    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD

    advapi32.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetSecurityDescriptorControl.restype = wintypes.BOOL

    advapi32.GetAce.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetAce.restype = wintypes.BOOL

    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE

    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    advapi32._renforge_sid_bound = True  # type: ignore[attr-defined]


def _win_sid_to_string(advapi32: Any, kernel32: Any, sid_ptr: Any) -> str:
    """Convert a PSID pointer to SDDL form with pointer-safe ctypes."""
    import ctypes
    from ctypes import wintypes

    if not sid_ptr:
        raise OSError("null SID pointer")
    # Accept either a c_void_p or a raw int; always pass pointer-width.
    if not isinstance(sid_ptr, ctypes.c_void_p):
        sid_ptr = ctypes.c_void_p(int(sid_ptr))
    string_sid = wintypes.LPWSTR()
    if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(string_sid)):
        raise OSError(ctypes.get_last_error(), "ConvertSidToStringSidW failed")
    try:
        value = string_sid.value
        if not value:
            raise OSError("ConvertSidToStringSidW returned an empty SID")
        return str(value)
    finally:
        # LocalFree the native buffer held by the LPWSTR out-param.
        if string_sid:
            kernel32.LocalFree(string_sid)


def _win_current_sid() -> str:
    import ctypes
    from ctypes import wintypes

    kernel32, advapi32 = _win_advapi_kernel()
    _win_bind_sid_apis(kernel32, advapi32)

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(),
        0x0008,  # TOKEN_QUERY
        ctypes.byref(token),
    ):
        raise OSError(ctypes.get_last_error(), "OpenProcessToken failed")
    try:
        size = wintypes.DWORD(0)
        # First call sizes the buffer; ERROR_INSUFFICIENT_BUFFER (122) is expected.
        advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        if size.value == 0:
            raise OSError(ctypes.get_last_error(), "GetTokenInformation size query failed")
        buf = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(token, 1, buf, size.value, ctypes.byref(size)):
            raise OSError(ctypes.get_last_error(), "GetTokenInformation failed")

        class _SID_AND_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

        class _TOKEN_USER(ctypes.Structure):
            _fields_ = [("User", _SID_AND_ATTRIBUTES)]

        user = ctypes.cast(buf, ctypes.POINTER(_TOKEN_USER)).contents
        return _win_sid_to_string(advapi32, kernel32, user.User.Sid)
    finally:
        kernel32.CloseHandle(token)


def _win_set_protected_dacl(path: Path) -> None:
    import ctypes
    from ctypes import wintypes

    kernel32, advapi32 = _win_advapi_kernel()
    _win_bind_sid_apis(kernel32, advapi32)

    sddl = "D:P(A;;FA;;;%s)(A;;FA;;;SY)(A;;FA;;;BA)" % _win_current_sid()
    sd = ctypes.c_void_p()
    size = wintypes.ULONG()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(sd), ctypes.byref(size)
    ):
        raise OSError(
            ctypes.get_last_error(),
            "ConvertStringSecurityDescriptorToSecurityDescriptorW failed",
        )
    try:
        dacl_present = wintypes.BOOL(0)
        dacl_defaulted = wintypes.BOOL(0)
        dacl = ctypes.c_void_p()
        if not advapi32.GetSecurityDescriptorDacl(
            sd,
            ctypes.byref(dacl_present),
            ctypes.byref(dacl),
            ctypes.byref(dacl_defaulted),
        ):
            raise OSError(ctypes.get_last_error(), "GetSecurityDescriptorDacl failed")
        if not dacl_present or not dacl:
            raise OSError("security descriptor has no DACL")
        # SE_FILE_OBJECT=1; DACL_SECURITY_INFORMATION|PROTECTED_DACL_SECURITY_INFORMATION
        status = advapi32.SetNamedSecurityInfoW(
            str(path),
            1,
            0x00000004 | 0x80000000,
            None,
            None,
            dacl,
            None,
        )
        if status != 0:
            raise OSError(status, "SetNamedSecurityInfoW failed for %s" % path)
    finally:
        if sd:
            kernel32.LocalFree(sd)


def _win_validate_protected_dacl(path: Path) -> None:
    import ctypes
    from ctypes import wintypes

    kernel32, advapi32 = _win_advapi_kernel()
    _win_bind_sid_apis(kernel32, advapi32)

    class _ACL(ctypes.Structure):
        _fields_ = [
            ("AclRevision", wintypes.BYTE),
            ("Sbz1", wintypes.BYTE),
            ("AclSize", wintypes.WORD),
            ("AceCount", wintypes.WORD),
            ("Sbz2", wintypes.WORD),
        ]

    class _ACE_HEADER(ctypes.Structure):
        _fields_ = [("AceType", wintypes.BYTE), ("AceFlags", wintypes.BYTE), ("AceSize", wintypes.WORD)]

    sd = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    status = advapi32.GetNamedSecurityInfoW(
        str(path),
        1,  # SE_FILE_OBJECT
        0x00000004,  # DACL_SECURITY_INFORMATION
        None,
        None,
        ctypes.byref(dacl),
        None,
        ctypes.byref(sd),
    )
    if status != 0:
        raise OSError(status, "GetNamedSecurityInfoW failed for %s" % path)
    try:
        if not dacl:
            raise OSError("missing DACL on %s" % path)
        control = wintypes.DWORD()
        revision = wintypes.DWORD()
        if not advapi32.GetSecurityDescriptorControl(sd, ctypes.byref(control), ctypes.byref(revision)):
            raise OSError(ctypes.get_last_error(), "GetSecurityDescriptorControl failed")
        if not (control.value & 0x1000):  # SE_DACL_PROTECTED
            raise OSError("DACL is not protected on %s" % path)

        allowed = {_win_current_sid(), "S-1-5-18", "S-1-5-32-544"}
        protected = bool(control.value & 0x1000)  # SE_DACL_PROTECTED
        inherited_ace = False
        acl = ctypes.cast(dacl, ctypes.POINTER(_ACL)).contents
        for index in range(acl.AceCount):
            ace = ctypes.c_void_p()
            if not advapi32.GetAce(dacl, index, ctypes.byref(ace)):
                raise OSError(ctypes.get_last_error(), "GetAce failed")
            header = ctypes.cast(ace, ctypes.POINTER(_ACE_HEADER)).contents
            if header.AceType != 0:  # ACCESS_ALLOWED_ACE_TYPE
                raise OSError("unexpected ACE type on %s" % path)
            # INHERITED_ACE — reject inherited trustees even when the SD bit is sticky.
            if header.AceFlags & 0x10:
                inherited_ace = True
            # ACCESS_ALLOWED_ACE: header (4) + Mask (4) + SidStart
            sid_ptr = ctypes.c_void_p(int(ace.value or 0) + 8)
            sid_text = _win_sid_to_string(advapi32, kernel32, sid_ptr)
            if sid_text not in allowed:
                raise OSError("unexpected trustee on private path %s" % path)
        # Prefer SE_DACL_PROTECTED. Some volumes keep an explicit-only DACL without
        # persisting that control bit; accept those when no ACE is inherited.
        if not protected and inherited_ace:
            raise OSError("DACL is not protected on %s" % path)
        if not protected and acl.AceCount == 0:
            raise OSError("DACL is not protected on %s" % path)
    finally:
        if sd:
            kernel32.LocalFree(sd)


def _ensure_private_directory_windows(path: Path) -> Path:
    target = _reject_link_components(path, code="PRIVATE_DIRECTORY_UNSAFE", include_leaf=True)
    exists = target.exists() or target.is_symlink() or _win_is_reparse(target)
    if exists:
        if target.is_symlink() or _win_is_reparse(target):
            _dir_unsafe("private directory must not be a reparse point: %s" % target)
        if not target.is_dir():
            _dir_unsafe("private path is not a directory: %s" % target)
        try:
            _win_validate_protected_dacl(target)
        except OSError as exc:
            _dir_unsafe("private directory DACL is unsafe: %s" % target, exc)
        return target

    _materialize_ancestor_dirs(target, code="PRIVATE_DIRECTORY_UNSAFE")
    try:
        target.mkdir(exist_ok=False)
    except FileExistsError:
        return _ensure_private_directory_windows(target)
    except OSError as exc:
        _dir_unsafe("failed to create private directory: %s" % target, exc)
    try:
        _win_set_protected_dacl(target)
        _win_validate_protected_dacl(target)
    except OSError as exc:
        _dir_unsafe("failed to protect private directory: %s" % target, exc)
    return target


def _read_regular_file_windows(path: Path, *, max_bytes: int) -> bytes:
    import ctypes
    from ctypes import wintypes

    target = _reject_link_components(path, code="PRIVATE_FILE_UNSAFE", include_leaf=True)
    if target.is_symlink() or _win_is_reparse(target):
        _file_unsafe("private file must not be a reparse point: %s" % target)
    if not target.is_file():
        _file_unsafe("private path is not a regular file: %s" % target)
    try:
        _win_validate_protected_dacl(target)
    except OSError as exc:
        _file_unsafe("private file DACL is unsafe: %s" % target, exc)

    kernel32, _advapi32 = _win_advapi_kernel()
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    create_file.restype = wintypes.HANDLE
    read_file = kernel32.ReadFile
    read_file.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    read_file.restype = wintypes.BOOL
    get_file_type = kernel32.GetFileType
    get_file_type.argtypes = [wintypes.HANDLE]
    get_file_type.restype = wintypes.DWORD
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    handle = create_file(
        str(target),
        0x80000000,  # GENERIC_READ
        0x00000001,  # FILE_SHARE_READ
        None,
        3,  # OPEN_EXISTING
        0x00200000 | 0x02000000,  # FILE_FLAG_SEQUENTIAL_SCAN | FILE_FLAG_BACKUP_SEMANTICS
        None,
    )
    invalid = wintypes.HANDLE(-1).value
    if handle == invalid or handle is None:
        _file_unsafe(
            "failed to open private file: %s" % target,
            OSError(ctypes.get_last_error(), "CreateFileW"),
        )
    try:
        if get_file_type(handle) != 1:  # FILE_TYPE_DISK
            _file_unsafe("private path is not a regular file: %s" % target)
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            size = min(65536, remaining)
            buf = ctypes.create_string_buffer(size)
            read = wintypes.DWORD(0)
            if not read_file(handle, buf, size, ctypes.byref(read), None):
                _file_unsafe(
                    "failed to read private file: %s" % target,
                    OSError(ctypes.get_last_error(), "ReadFile"),
                )
            if read.value == 0:
                break
            chunks.append(buf.raw[: read.value])
            remaining -= read.value
        payload = b"".join(chunks)
        if len(payload) > max_bytes:
            _file_unsafe("private file exceeds %d bytes: %s" % (max_bytes, target))
        return payload
    finally:
        close_handle(handle)


def _atomic_write_private_bytes_windows(path: Path, data: bytes) -> None:
    target = _reject_link_components(path, code="PRIVATE_FILE_UNSAFE", include_leaf=True)
    if target.is_symlink() or (target.exists() and _win_is_reparse(target)):
        _file_unsafe("private file destination must not be a reparse point: %s" % target)
    parent = _require_private_parent(target)
    if target.exists():
        if target.is_symlink() or _win_is_reparse(target) or not target.is_file():
            _file_unsafe("private file destination is unsafe: %s" % target)
        try:
            _win_validate_protected_dacl(target)
        except OSError as exc:
            _file_unsafe("private file destination DACL is unsafe: %s" % target, exc)

    last_error: BaseException | None = None
    for _ in range(_TEMP_ATTEMPTS):
        temp_path = parent / (".%s.%s.tmp" % (target.name, secrets.token_hex(8)))
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            fd = os.open(str(temp_path), flags, _PRIVATE_FILE_MODE)
        except FileExistsError as exc:
            last_error = exc
            continue
        except OSError as exc:
            _file_unsafe("failed to create private temporary file in %s" % parent, exc)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            _win_set_protected_dacl(temp_path)
            _win_validate_protected_dacl(temp_path)
            if target.exists() and (target.is_symlink() or _win_is_reparse(target)):
                _file_unsafe("private file destination must not be a reparse point: %s" % target)
            os.replace(str(temp_path), str(target))
            _win_set_protected_dacl(target)
            _win_validate_protected_dacl(target)
            return
        except PrivatePathError:
            raise
        except OSError as exc:
            _file_unsafe("failed to publish private file: %s" % target, exc)
        finally:
            try:
                if temp_path.exists():
                    temp_path.unlink()
            except OSError:
                pass
    _file_unsafe("failed to allocate a private temporary file in %s" % parent, last_error)


# --- Windows: directory-handle anchored create / rename / append ---

_WIN_GENERIC_READ = 0x80000000
_WIN_GENERIC_WRITE = 0x40000000
_WIN_DELETE = 0x00010000
_WIN_SYNCHRONIZE = 0x00100000
_WIN_FILE_APPEND_DATA = 0x0004
_WIN_FILE_LIST_DIRECTORY = 0x0001
_WIN_FILE_ADD_FILE = 0x0002
_WIN_FILE_ADD_SUBDIRECTORY = 0x0004
_WIN_FILE_TRAVERSE = 0x0020
_WIN_FILE_READ_ATTRIBUTES = 0x0080
_WIN_FILE_SHARE_ALL = 0x00000007
_WIN_OPEN_EXISTING = 3
_WIN_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_WIN_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_WIN_FILE_ATTRIBUTE_NORMAL = 0x80
_WIN_FILE_ATTRIBUTE_DIRECTORY = 0x10
_WIN_FILE_OPEN = 1
_WIN_FILE_CREATE = 2
_WIN_FILE_OPEN_IF = 3
_WIN_FILE_DIRECTORY_FILE = 0x00000001
_WIN_FILE_SYNCHRONOUS_IO_NONALERT = 0x00000020
_WIN_FILE_NON_DIRECTORY_FILE = 0x00000040
_WIN_FILE_OPEN_REPARSE_POINT = 0x00200000
_WIN_OBJ_CASE_INSENSITIVE = 0x00000040
_WIN_FILE_RENAME_INFORMATION = 10
_WIN_INVALID_HANDLE = 0xFFFFFFFFFFFFFFFF
# NtCreateFile failures callers tell apart, as the errno Python maps to the
# matching OSError subclass (FileNotFoundError, NotADirectoryError, ...).
_WIN_NTSTATUS_ERRNO: dict[int, int] = {
    0xC0000034: errno.ENOENT,  # STATUS_OBJECT_NAME_NOT_FOUND
    0xC000003A: errno.ENOENT,  # STATUS_OBJECT_PATH_NOT_FOUND
    0xC0000035: errno.EEXIST,  # STATUS_OBJECT_NAME_COLLISION
    0xC0000103: errno.ENOTDIR,  # STATUS_NOT_A_DIRECTORY
    0xC00000BA: errno.EISDIR,  # STATUS_FILE_IS_A_DIRECTORY
}
# FILETIME counts 100 ns ticks from 1601-01-01; the Unix epoch is this many later.
_WIN_EPOCH_AS_FILETIME = 116444736000000000
_WIN_FILE_ATTRIBUTE_READONLY = 0x1
_WIN_FILE_FULL_DIRECTORY_INFO = 14  # FILE_INFO_BY_HANDLE_CLASS
_WIN_FILE_FULL_DIRECTORY_RESTART_INFO = 15
_WIN_ERROR_NO_MORE_FILES = 18
# FILE_FULL_DIR_INFO up to its FileName: NextEntryOffset, FileIndex, the
# creation/access/write/change times, EndOfFile, AllocationSize,
# FileAttributes, FileNameLength (bytes) and EaSize.
_WIN_FULL_DIR_INFO = struct.Struct("<IIqqqqqqIII")


def _utf16_units(name: str) -> int:
    """Length of *name* in UTF-16 code units, as Windows counts it.

    A character outside the BMP (an emoji) is two units, so ``len(name)``
    under-counts it.
    """
    return len(name.encode("utf-16-le", "surrogatepass")) // 2


def _win_dir_entry_stat(attributes: int, size: int, times: tuple[int, int, int]) -> os.stat_result:
    """An ``os.stat_result`` for one directory record, as ``os.lstat`` would see it.

    *times* are the access, write and change FILETIMEs. A reparse point (a
    link or junction) is ``S_IFLNK`` so callers never take it for a regular
    file or a folder.
    """
    if attributes & _REPARSE_POINT:
        mode = stat.S_IFLNK | 0o777
    elif attributes & _WIN_FILE_ATTRIBUTE_DIRECTORY:
        mode = stat.S_IFDIR | 0o777
    else:
        mode = stat.S_IFREG | 0o666
    if attributes & _WIN_FILE_ATTRIBUTE_READONLY:
        mode &= ~0o222
    atime_ns, mtime_ns, ctime_ns = ((value - _WIN_EPOCH_AS_FILETIME) * 100 for value in times)
    return os.stat_result((
        mode, 0, 0, 1, 0, 0, size,
        atime_ns // 10**9, mtime_ns // 10**9, ctime_ns // 10**9,
        atime_ns / 1e9, mtime_ns / 1e9, ctime_ns / 1e9,
        atime_ns, mtime_ns, ctime_ns,
    ))


def _win_parse_full_dir_info(raw: bytes) -> list[tuple[str, os.stat_result]]:
    """Entries of one ``FileFullDirectoryInfo`` buffer, without ``.`` and ``..``."""
    entries: list[tuple[str, os.stat_result]] = []
    offset = 0
    while True:
        (
            next_offset, _index, _created, accessed, written, changed,
            size, _allocated, attributes, name_bytes, _ea_size,
        ) = _WIN_FULL_DIR_INFO.unpack_from(raw, offset)
        start = offset + _WIN_FULL_DIR_INFO.size
        name = raw[start:start + name_bytes].decode("utf-16-le", "surrogatepass")
        if name not in (".", ".."):
            entries.append((name, _win_dir_entry_stat(attributes, size, (accessed, written, changed))))
        if not next_offset:
            return entries
        offset += next_offset


def _win_nt_status_error(status: int, message: str, name: str | None = None) -> OSError:
    """The ``OSError`` for a failed NT call, with the matching subclass.

    The few statuses callers tell apart map to an errno directly; any other
    goes through ``RtlNtStatusToDosError`` so, for example, access denied is
    a ``PermissionError``.
    """
    import ctypes

    code = status & 0xFFFFFFFF
    text = "%s (NTSTATUS 0x%08X)" % (message, code)
    mapped = _WIN_NTSTATUS_ERRNO.get(code)
    if mapped is not None:
        return OSError(mapped, text, name)
    to_dos = _win_ntdll().RtlNtStatusToDosError
    to_dos.argtypes = [ctypes.c_ulong]
    to_dos.restype = ctypes.c_ulong
    return OSError(None, text, name, int(to_dos(code)))


def _win_ntdll() -> Any:
    import ctypes

    return ctypes.WinDLL("ntdll", use_last_error=True)  # type: ignore[attr-defined]


def _win_unicode_string(name: str) -> tuple[Any, Any]:
    import ctypes
    from ctypes import wintypes

    class UNICODE_STRING(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", wintypes.LPWSTR),
        ]

    buf = ctypes.create_unicode_buffer(name)
    us = UNICODE_STRING()
    units = _utf16_units(name)
    us.Length = units * 2
    us.MaximumLength = (units + 1) * 2
    us.Buffer = ctypes.cast(buf, wintypes.LPWSTR)
    return us, buf


def _win_nt_create(
    *,
    root: int,
    name: str,
    access: int,
    disposition: int,
    options: int,
    share: int = _WIN_FILE_SHARE_ALL,
    attributes: int = _WIN_FILE_ATTRIBUTE_NORMAL,
) -> int:
    import ctypes
    from ctypes import wintypes

    class OBJECT_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.ULONG),
            ("RootDirectory", wintypes.HANDLE),
            ("ObjectName", ctypes.c_void_p),
            ("Attributes", wintypes.ULONG),
            ("SecurityDescriptor", ctypes.c_void_p),
            ("SecurityQualityOfService", ctypes.c_void_p),
        ]

    class IO_STATUS_BLOCK(ctypes.Structure):
        _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_void_p)]

    ntdll = _win_ntdll()
    ntdll.NtCreateFile.restype = ctypes.c_long
    ntdll.NtCreateFile.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.ULONG,
        ctypes.c_void_p,
        wintypes.ULONG,
    ]
    us, buf = _win_unicode_string(name)
    oa = OBJECT_ATTRIBUTES()
    oa.Length = ctypes.sizeof(OBJECT_ATTRIBUTES)
    oa.RootDirectory = root
    oa.ObjectName = ctypes.cast(ctypes.byref(us), ctypes.c_void_p)
    oa.Attributes = _WIN_OBJ_CASE_INSENSITIVE
    iosb = IO_STATUS_BLOCK()
    handle = wintypes.HANDLE()
    status = ntdll.NtCreateFile(
        ctypes.byref(handle),
        access,
        ctypes.byref(oa),
        ctypes.byref(iosb),
        None,
        attributes,
        share,
        disposition,
        options,
        None,
        0,
    )
    _ = buf
    if status < 0:
        raise _win_nt_status_error(status, "NtCreateFile failed for %s" % name, name)
    return int(handle.value or 0)


def _win_close(handle: int) -> None:
    if not handle:
        return
    kernel32, _advapi32 = _win_advapi_kernel()
    kernel32.CloseHandle.argtypes = [__import__("ctypes").wintypes.HANDLE]  # type: ignore[attr-defined]
    kernel32.CloseHandle.restype = __import__("ctypes").wintypes.BOOL  # type: ignore[attr-defined]
    kernel32.CloseHandle(handle)


def _win_handle_info(handle: int) -> Any:
    import ctypes
    from ctypes import wintypes

    class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    kernel32, _advapi32 = _win_advapi_kernel()
    info = BY_HANDLE_FILE_INFORMATION()
    get_info = kernel32.GetFileInformationByHandle
    get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(BY_HANDLE_FILE_INFORMATION)]
    get_info.restype = wintypes.BOOL
    if not get_info(handle, ctypes.byref(info)):
        raise OSError(ctypes.get_last_error(), "GetFileInformationByHandle failed")
    return info


def _win_reject_reparse_handle(handle: int, path: Path, *, action: str) -> Any:
    info = _win_handle_info(handle)
    if info.dwFileAttributes & _REPARSE_POINT:
        raise _symlink_error(path, action=action)
    return info


def _open_directory_nofollow_windows(
    path: Path,
    *,
    action: str = "atomic-write",
    writable: bool = False,
) -> int:
    import ctypes
    from ctypes import wintypes

    kernel32, _advapi32 = _win_advapi_kernel()
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    create_file.restype = wintypes.HANDLE
    access = (
        _WIN_FILE_LIST_DIRECTORY
        | _WIN_FILE_TRAVERSE
        | _WIN_FILE_READ_ATTRIBUTES
        | _WIN_SYNCHRONIZE
    )
    if writable:
        access |= _WIN_FILE_ADD_FILE | _WIN_FILE_ADD_SUBDIRECTORY
    handle = create_file(
        str(path),
        access,
        _WIN_FILE_SHARE_ALL,
        None,
        _WIN_OPEN_EXISTING,
        _WIN_FILE_FLAG_BACKUP_SEMANTICS | _WIN_FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    invalid = wintypes.HANDLE(-1).value
    if handle == invalid or handle is None:
        raise OSError(ctypes.get_last_error(), "CreateFileW failed for %s" % path)
    try:
        info = _win_reject_reparse_handle(handle, path, action=action)
        if not (info.dwFileAttributes & _WIN_FILE_ATTRIBUTE_DIRECTORY):
            raise ValueError("path is not a directory: %s" % path)
        return int(handle)
    except Exception:
        _win_close(int(handle))
        raise


def _open_directory_chain_nofollow_windows(
    path: Path,
    *,
    action: str = "atomic-write",
    create: bool = False,
    writable: bool = True,
    listable: bool = False,
) -> int:
    """Open every Windows directory component relative to a pinned handle.

    The returned handle may add files unless *writable* is false. A
    read-only chain (*writable* false) opens each component with traverse
    and read-attributes access only, so a traverse-only ancestor still
    works; *listable* adds list access on the last component.
    """
    target = _absolute_path(path)
    anchor = Path(target.anchor)
    access = (
        _WIN_FILE_LIST_DIRECTORY
        | _WIN_FILE_TRAVERSE
        | _WIN_FILE_READ_ATTRIBUTES
        | _WIN_SYNCHRONIZE
    )
    read_access = _WIN_FILE_TRAVERSE | _WIN_FILE_READ_ATTRIBUTES | _WIN_SYNCHRONIZE
    parts = target.parts[1:]
    handles: list[tuple[int, Path]] = [
        (_open_directory_nofollow_windows(anchor, action=action), anchor)
    ]

    def reopen_last_writable() -> None:
        old_handle, current_path = handles[-1]
        if len(handles) == 1:
            new_handle = _open_directory_nofollow_windows(
                current_path,
                action=action,
                writable=True,
            )
        else:
            parent_handle = handles[-2][0]
            new_handle = _win_nt_create(
                root=parent_handle,
                name=current_path.name,
                access=access | _WIN_FILE_ADD_FILE | _WIN_FILE_ADD_SUBDIRECTORY,
                disposition=_WIN_FILE_OPEN,
                options=_WIN_FILE_SYNCHRONOUS_IO_NONALERT
                | _WIN_FILE_DIRECTORY_FILE
                | _WIN_FILE_OPEN_REPARSE_POINT,
                attributes=_WIN_FILE_ATTRIBUTE_DIRECTORY,
            )
            try:
                _win_reject_reparse_handle(new_handle, current_path, action=action)
            except Exception:
                _win_close(new_handle)
                raise
        _win_close(old_handle)
        handles[-1] = (new_handle, current_path)

    try:
        for index, part in enumerate(parts):
            parent_handle, parent_path = handles[-1]
            current_path = parent_path / part
            if writable:
                part_access = access
            elif listable and index == len(parts) - 1:
                part_access = read_access | _WIN_FILE_LIST_DIRECTORY
            else:
                part_access = read_access
            try:
                child = _win_nt_create(
                    root=parent_handle,
                    name=part,
                    access=part_access,
                    disposition=_WIN_FILE_OPEN,
                    options=_WIN_FILE_SYNCHRONOUS_IO_NONALERT
                    | _WIN_FILE_DIRECTORY_FILE
                    | _WIN_FILE_OPEN_REPARSE_POINT,
                    attributes=_WIN_FILE_ATTRIBUTE_DIRECTORY,
                )
            except OSError:
                if not create:
                    raise
                reopen_last_writable()
                child = _win_nt_create(
                    root=handles[-1][0],
                    name=part,
                    access=access,
                    disposition=_WIN_FILE_OPEN_IF,
                    options=_WIN_FILE_SYNCHRONOUS_IO_NONALERT
                    | _WIN_FILE_DIRECTORY_FILE
                    | _WIN_FILE_OPEN_REPARSE_POINT,
                    attributes=_WIN_FILE_ATTRIBUTE_DIRECTORY,
                )
            try:
                info = _win_reject_reparse_handle(child, current_path, action=action)
                if not (info.dwFileAttributes & _WIN_FILE_ATTRIBUTE_DIRECTORY):
                    raise OSError(errno.ENOTDIR, "path component is not a directory", str(current_path))
            except Exception:
                _win_close(child)
                raise
            handles.append((child, current_path))
        if writable:
            reopen_last_writable()
        final_handle = handles.pop()[0]
        return final_handle
    finally:
        for handle, _path in handles:
            _win_close(handle)


def _win_write_handle(handle: int, data: bytes, *, flush: bool = True) -> None:
    import ctypes
    from ctypes import wintypes

    kernel32, _advapi32 = _win_advapi_kernel()
    write_file = kernel32.WriteFile
    write_file.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    write_file.restype = wintypes.BOOL
    view = memoryview(data)
    while view:
        written = wintypes.DWORD(0)
        chunk = bytes(view[:65536])
        buf = ctypes.create_string_buffer(chunk, len(chunk))
        if not write_file(handle, buf, len(chunk), ctypes.byref(written), None):
            raise OSError(ctypes.get_last_error(), "WriteFile failed")
        if written.value <= 0:
            raise OSError(errno.EIO, "could not write file")
        view = view[written.value :]
    if flush:
        _win_flush_handle(handle)


def _win_flush_handle(handle: int) -> None:
    import ctypes
    from ctypes import wintypes

    kernel32, _advapi32 = _win_advapi_kernel()
    flush = kernel32.FlushFileBuffers
    flush.argtypes = [wintypes.HANDLE]
    flush.restype = wintypes.BOOL
    if not flush(handle):
        raise OSError(ctypes.get_last_error(), "FlushFileBuffers failed")


def _win_rename_at(file_handle: int, dir_handle: int, name: str) -> None:
    import ctypes
    from ctypes import wintypes

    class FILE_RENAME_INFO(ctypes.Structure):
        _fields_ = [
            ("ReplaceIfExists", wintypes.DWORD),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
            ("FileName", wintypes.WCHAR * (_utf16_units(name) + 1)),
        ]

    class IO_STATUS_BLOCK(ctypes.Structure):
        _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_void_p)]

    ntdll = _win_ntdll()
    set_info = ntdll.NtSetInformationFile
    set_info.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.c_int,
    ]
    set_info.restype = ctypes.c_long
    info = FILE_RENAME_INFO()
    info.ReplaceIfExists = 1
    info.RootDirectory = dir_handle
    info.FileNameLength = _utf16_units(name) * ctypes.sizeof(wintypes.WCHAR)
    info.FileName = name
    iosb = IO_STATUS_BLOCK()
    status = set_info(
        file_handle,
        ctypes.byref(iosb),
        ctypes.byref(info),
        ctypes.sizeof(info),
        _WIN_FILE_RENAME_INFORMATION,
    )
    if status < 0:
        raise _win_nt_status_error(status, "NtSetInformationFile rename failed", name)


def _reject_leaf_reparse_windows(dir_handle: int, name: str, destination: Path) -> None:
    try:
        handle = _win_nt_create(
            root=dir_handle,
            name=name,
            access=_WIN_FILE_READ_ATTRIBUTES | _WIN_SYNCHRONIZE,
            disposition=_WIN_FILE_OPEN,
            options=_WIN_FILE_SYNCHRONOUS_IO_NONALERT
            | _WIN_FILE_OPEN_REPARSE_POINT
            | _WIN_FILE_NON_DIRECTORY_FILE,
        )
    except OSError:
        return
    try:
        _win_reject_reparse_handle(handle, destination, action="atomic-write")
    finally:
        _win_close(handle)


def _encode_chunks(chunks: Iterable[str | bytes], *, encoding: str, max_bytes: int | None) -> bytes:
    return b"".join(
        _iter_encoded_chunks(chunks, encoding=encoding, max_bytes=max_bytes)
    )


def _write_atomic_anchored_windows(
    destination: Path,
    chunks: Iterable[str | bytes],
    *,
    encoding: str,
    mode: int,
    max_bytes: int | None,
) -> None:
    del mode
    name = _leaf_name(destination)
    parent = _absolute_path(destination).parent
    destination = parent / name
    dir_handle = _open_directory_chain_nofollow_windows(parent, create=True)
    temp_handle = 0
    temp_name: str | None = None
    try:
        _reject_leaf_reparse_windows(dir_handle, name, destination)
        payload = _encode_chunks(chunks, encoding=encoding, max_bytes=max_bytes)
        temp_handle, temp_name = _win_create_temp_at(dir_handle, parent)
        _win_write_handle(temp_handle, payload)
        _reject_leaf_reparse_windows(dir_handle, name, destination)
        _win_rename_at(temp_handle, dir_handle, name)
        temp_name = None
    finally:
        if temp_handle:
            _win_close(temp_handle)
        if temp_name is not None:
            _win_delete_at(dir_handle, temp_name)
        _win_close(dir_handle)


def _win_create_temp_at(dir_handle: int, parent: Path) -> tuple[int, str]:
    """Create a new temp file at *dir_handle*; return its write handle and name."""
    last_error: BaseException | None = None
    for _ in range(_TEMP_ATTEMPTS):
        candidate = _temp_candidate()
        try:
            handle = _win_nt_create(
                root=dir_handle,
                name=candidate,
                access=_WIN_GENERIC_WRITE | _WIN_DELETE | _WIN_SYNCHRONIZE,
                disposition=_WIN_FILE_CREATE,
                options=_WIN_FILE_SYNCHRONOUS_IO_NONALERT
                | _WIN_FILE_NON_DIRECTORY_FILE
                | _WIN_FILE_OPEN_REPARSE_POINT,
            )
        except OSError as exc:
            last_error = exc
            continue
        return handle, candidate
    raise OSError("failed to allocate a nofollow temporary file in %s" % parent) from last_error


def _win_delete_at(dir_handle: int, name: str) -> None:
    """Best-effort delete of the file *name* at *dir_handle* (a leftover temp)."""
    try:
        leftover = _win_nt_create(
            root=dir_handle,
            name=name,
            access=_WIN_DELETE | _WIN_SYNCHRONIZE,
            disposition=_WIN_FILE_OPEN,
            options=_WIN_FILE_SYNCHRONOUS_IO_NONALERT
            | _WIN_FILE_NON_DIRECTORY_FILE
            | _WIN_FILE_OPEN_REPARSE_POINT,
        )
    except OSError:
        return
    try:
        import ctypes
        from ctypes import wintypes

        class FILE_DISPOSITION_INFO(ctypes.Structure):
            _fields_ = [("DeleteFile", wintypes.BOOLEAN)]

        kernel32, _advapi32 = _win_advapi_kernel()
        info = FILE_DISPOSITION_INFO(True)
        set_info = kernel32.SetFileInformationByHandle
        set_info.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        set_info.restype = wintypes.BOOL
        set_info(leftover, 4, ctypes.byref(info), ctypes.sizeof(info))
    finally:
        _win_close(leftover)


def _win_set_file_times(handle: int, mtime_ns: int) -> None:
    """Set last-write and last-access time on *handle*; creation time is kept."""
    import ctypes
    from ctypes import wintypes

    ticks = mtime_ns // 100 + _WIN_EPOCH_AS_FILETIME
    filetime = wintypes.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)
    kernel32, _advapi32 = _win_advapi_kernel()
    set_time = kernel32.SetFileTime
    set_time.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    set_time.restype = wintypes.BOOL
    if not set_time(handle, None, ctypes.byref(filetime), ctypes.byref(filetime)):
        raise ctypes.WinError(ctypes.get_last_error())


def _open_existing_directory_windows(
    directory: Path, *, action: str, writable: bool, listable: bool = False
) -> int:
    """Pinned handle for the existing folder *directory*; nothing is created.

    A linked or reparse component raises ``ValueError``. A missing folder
    raises ``FileNotFoundError`` and a file in its place
    ``NotADirectoryError``; any other failure is classified the way
    :func:`_require_directory` would, then re-raised.
    """
    try:
        return _open_directory_chain_nofollow_windows(
            directory, action=action, create=False, writable=writable, listable=listable
        )
    except (FileNotFoundError, NotADirectoryError):
        raise
    except OSError:
        _require_directory(directory)
        raise


def _open_regular_at_nofollow_windows(directory: Path, leaf: str) -> tuple[int, os.stat_result]:
    """Windows body of :func:`open_regular_at_nofollow`.

    The folder chain is opened read-only without following reparse points,
    the leaf is opened at that handle with ``FILE_OPEN_REPARSE_POINT``, and
    the handle is returned as a CRT descriptor. A leaf reparse point or a
    non-regular file raises ``OSError``.
    """
    import msvcrt

    path = directory / leaf
    dir_handle = _open_existing_directory_windows(directory, action="read", writable=False)
    try:
        handle = _win_nt_create(
            root=dir_handle,
            name=leaf,
            access=_WIN_GENERIC_READ | _WIN_SYNCHRONIZE,
            disposition=_WIN_FILE_OPEN,
            options=_WIN_FILE_SYNCHRONOUS_IO_NONALERT
            | _WIN_FILE_NON_DIRECTORY_FILE
            | _WIN_FILE_OPEN_REPARSE_POINT,
        )
    finally:
        _win_close(dir_handle)
    try:
        if _win_handle_info(handle).dwFileAttributes & _REPARSE_POINT:
            raise OSError(errno.ELOOP, "path is a link or reparse point", str(path))
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | getattr(os, "O_NOINHERIT", 0))
    except BaseException:
        _win_close(handle)
        raise
    # The descriptor owns the handle from here on.
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise OSError(errno.EINVAL, "path is not a regular file", str(path))
        return fd, opened
    except BaseException:
        os.close(fd)
        raise


def _scan_directory_windows(path: Path) -> list[tuple[str, os.stat_result]]:
    """Windows body of :func:`scan_directory_nofollow`.

    The folder chain is opened read-only without following reparse points,
    with list access on the folder itself only, and its entries are read
    from that pinned handle with ``GetFileInformationByHandleEx``.
    """
    import ctypes
    from ctypes import wintypes

    handle = _open_existing_directory_windows(path, action="list", writable=False, listable=True)
    try:
        kernel32, _advapi32 = _win_advapi_kernel()
        query = kernel32.GetFileInformationByHandleEx
        query.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        query.restype = wintypes.BOOL
        buf = ctypes.create_string_buffer(64 * 1024)
        info_class = _WIN_FILE_FULL_DIRECTORY_RESTART_INFO
        entries: list[tuple[str, os.stat_result]] = []
        while True:
            if not query(handle, info_class, buf, len(buf)):
                error = ctypes.get_last_error()
                if error == _WIN_ERROR_NO_MORE_FILES:
                    return entries
                raise ctypes.WinError(error)
            info_class = _WIN_FILE_FULL_DIRECTORY_INFO
            entries.extend(_win_parse_full_dir_info(buf.raw))
    finally:
        _win_close(handle)


def _replace_file_windows(
    directory: Path,
    name: str,
    source_fd: int,
    *,
    mtime_ns: int,
    max_bytes: int,
) -> int:
    """Windows body of :func:`replace_file_at_nofollow`.

    Mirrors the POSIX body: the existing folder opened at a pinned handle (a
    stopped session's folder stays gone), a fresh temp there, the timestamps
    set on the temp handle, then a rename at the same handle. A reparse
    point already at *name* is refused (``ValueError``). Returns the number
    of bytes copied.
    """
    target = directory / name
    dir_handle = _open_existing_directory_windows(directory, action="copy", writable=True)
    temp_handle = 0
    temp_name: str | None = None
    try:
        _reject_leaf_reparse_windows(dir_handle, name, target)
        temp_handle, temp_name = _win_create_temp_at(dir_handle, directory)
        copied = 0
        for chunk in _read_fd_bounded(source_fd, max_bytes=max_bytes, label=str(target)):
            _win_write_handle(temp_handle, chunk, flush=False)
            copied += len(chunk)
        _win_flush_handle(temp_handle)
        _win_set_file_times(temp_handle, mtime_ns)
        _reject_leaf_reparse_windows(dir_handle, name, target)
        _win_rename_at(temp_handle, dir_handle, name)
        temp_name = None
        return copied
    finally:
        if temp_handle:
            _win_close(temp_handle)
        if temp_name is not None:
            _win_delete_at(dir_handle, temp_name)
        _win_close(dir_handle)


def _append_nofollow_windows(path: Path, data: bytes, *, mode: int) -> None:
    del mode
    name = _leaf_name(path)
    parent = _absolute_path(path).parent
    path = parent / name
    dir_handle = _open_directory_chain_nofollow_windows(parent, action="append", create=True)
    handle = 0
    try:
        handle = _win_nt_create(
            root=dir_handle,
            name=name,
            access=_WIN_FILE_APPEND_DATA | _WIN_FILE_READ_ATTRIBUTES | _WIN_SYNCHRONIZE,
            disposition=_WIN_FILE_OPEN_IF,
            options=_WIN_FILE_SYNCHRONOUS_IO_NONALERT
            | _WIN_FILE_NON_DIRECTORY_FILE
            | _WIN_FILE_OPEN_REPARSE_POINT,
        )
        _win_reject_reparse_handle(handle, path, action="append")
        info = _win_handle_info(handle)
        if info.dwFileAttributes & _WIN_FILE_ATTRIBUTE_DIRECTORY:
            raise OSError("append destination is not a regular file: %s" % path)
        _win_write_handle(handle, data)
    finally:
        if handle:
            _win_close(handle)
        _win_close(dir_handle)
