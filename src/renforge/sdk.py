from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Iterable

import errno
import http.client
import json
import os
import re
import shutil
import ssl
import stat
import sys
import tarfile
import tempfile
import urllib.request
import uuid
import zipfile
from urllib.error import HTTPError, URLError

from .launch_env import LaunchError
from .util.files import list_directory_nofollow, open_regular_at_nofollow, resolved_inside

DEFAULT_RENPY_VERSION: Final = "8.5.3"
RENPY_SDK_ENV: Final = "RENPY_SDK_HOME"
RENPY_SDK_CACHE_ENV: Final = "RENPY_SDK_CACHE_DIR"
RENPY_SDK_STABLE_ENV: Final = "RENPY_SDK_STABLE_VERSION"
RENPY_SDK_BASE_URL_ENV: Final = "RENPY_SDK_BASE_URL"
RENPY_SDK_ARCHIVE_URL_ENV: Final = "RENPY_SDK_ARCHIVE_URL"
RENPY_SDK_BASE_URL_DEFAULT: Final = "https://www.renpy.org/dl"
# A Ren'Py version is three dotted ASCII numbers of at most four digits each,
# without a leading zero, so each spelling names one version; a build suffix
# may follow ("8.1.2.23090503"). Every source is read with this grammar.
_COMPONENT: Final = r"(0|[1-9][0-9]{0,3})"
_TRIPLE: Final = rf"{_COMPONENT}\.{_COMPONENT}\.{_COMPONENT}"
_BUILD_SUFFIX: Final = r"(?:[._+-][A-Za-z0-9]+)*"
_VERSION_IDENTIFIER_RE: Final = re.compile(rf"{_TRIPLE}{_BUILD_SUFFIX}\Z")
_TUPLE: Final = rf"\(\s*{_COMPONENT}\s*,\s*{_COMPONENT}\s*,\s*{_COMPONENT}(?![0-9])"


def _is_stable(version: str) -> bool:
    """Whether ``version`` is the ``stable`` selector (or no selector)."""
    return version == "stable" or not version


def _resolve_version(version: str) -> str:
    if _is_stable(version):
        return os.environ.get(RENPY_SDK_STABLE_ENV, DEFAULT_RENPY_VERSION)
    return version


def _validate_version_identifier(version: str) -> str:
    if (
        not _VERSION_IDENTIFIER_RE.fullmatch(version)
        or ".." in version
        or "/" in version
        or "\\" in version
    ):
        raise ValueError(f"Invalid Ren'Py version identifier: {version!r}")
    return version


def _cache_dir() -> Path:
    cache_root = Path(os.environ.get(RENPY_SDK_CACHE_ENV, Path.home() / ".cache" / "renforge" / "sdks"))
    return cache_root.expanduser()


def _cache_version_dir(version: str) -> Path:
    return _cache_dir() / version


def _managed_cache_child(path: Path) -> Path:
    cache_root = _cache_dir().resolve(strict=False)
    candidate = path.expanduser().absolute()
    try:
        parent = candidate.parent.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Invalid managed cache path: {path}") from exc
    if parent != cache_root or candidate.name in {"", ".", ".."}:
        raise ValueError(f"Managed cache path is not a direct cache child: {path}")
    return cache_root / candidate.name


def _unique_paths(candidates: Iterable[Path]) -> list[Path]:
    seen: list[Path] = []
    for path in candidates:
        try:
            normalized = path.expanduser().resolve(strict=False)
        except (OSError, RuntimeError):
            continue
        if normalized not in seen:
            seen.append(normalized)
    return seen


def _versioned_candidates(base: Path, version: str) -> list[Path]:
    return [
        base,
        base / version,
        base / f"renpy-{version}",
        base / f"renpy-{version}-sdk",
    ]


def _project_candidate_roots(project_root: Path, version: str) -> list[Path]:
    project = project_root.expanduser().resolve()
    bases = [
        project,
        project / "renpy",
        project / "renpy-sdk",
        project / ".renpy",
        project / ".renforge" / "sdk",
    ]
    candidates = _unique_paths(
        candidate
        for base in bases
        for candidate in _versioned_candidates(base, version)
    )
    return [
        candidate
        for candidate in candidates
        if candidate.is_relative_to(project)
    ]


def _explicit_candidate_roots(version: str) -> list[Path]:
    env_root = os.environ.get(RENPY_SDK_ENV)
    if not env_root:
        return []
    root = Path(env_root)
    return _unique_paths(
        [
            *_versioned_candidates(root, version),
            *_versioned_candidates(root / "renpy", version),
        ]
    )


def _find_entrypoint(path: Path) -> Path:
    # Prefer the platform launcher scripts: they bootstrap Ren'Py's *bundled*
    # Python (which ships every dependency). `renpy.py` run with an arbitrary
    # system Python fails on missing deps, so it is only a last resort.
    # Native launchers are platform-specific; a PE file is not runnable on
    # POSIX even when its executable permission bit is set.
    scripts = ("renpy.exe",) if os.name == "nt" else ("renpy.sh",)
    options = [
        *(path / script for script in scripts),
        path / "renpy.py",
        *(path / "renpy-sdk" / script for script in scripts),
        path / "renpy-sdk" / "renpy.py",
        path / "lib" / "renpy" / "renpy.py",
    ]
    for option in options:
        if option.is_file():
            return option
    raise FileNotFoundError(f"No Ren'Py launcher found under SDK directory '{path}'.")


def _is_sdk_root(path: Path) -> bool:
    try:
        _find_entrypoint(path)
    except FileNotFoundError:
        return False
    return True


def _version_tuple(version: str) -> tuple[int, int, int] | None:
    match = re.match(rf"{_TRIPLE}(?![0-9])", version)
    if match is None:
        return None
    return tuple(int(component) for component in match.groups())


# renpy/__init__.py is about 20 KiB; anything far larger is not a version record.
_VERSION_FILE_MAX_BYTES: Final = 256 * 1024


def _folder_inside(root: Path, *parts: str) -> Path | None:
    """The real folder ``root/parts`` names, or None when it leaves ``root`` or cannot be resolved.

    A game folder is untrusted, as in the project scans: a folder link that
    stays inside ``root`` is followed, one that leads out is not.
    """
    try:
        real_root = Path(root).resolve(strict=True)
        folder = real_root.joinpath(*parts).resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    return folder if resolved_inside(folder, real_root) else None


def _engine_folder(root: Path, parts: tuple[str, ...], follow_links: bool) -> Path | None:
    """The folder ``root/parts``: as named in an SDK (``follow_links``), else per :func:`_folder_inside`."""
    return Path(root).joinpath(*parts) if follow_links else _folder_inside(root, *parts)


def _open_regular_followed(path: Path) -> tuple[int, os.stat_result]:
    """Open *path*, following links, without blocking; refuse anything but a regular file."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    opened = os.fstat(fd)
    if not stat.S_ISREG(opened.st_mode):
        os.close(fd)
        raise OSError(errno.EINVAL, "not a regular file", str(path))
    return fd, opened


def _read_version_file(root: Path, *parts: str, follow_links: bool = False) -> str:
    """Text of the small regular file ``root/parts`` that records an engine version, or "".

    In a project (the default), the folders on the way may be links that stay
    inside ``root`` (:func:`_folder_inside`), and the file itself is opened
    with :func:`~renforge.util.files.open_regular_at_nofollow`, so a link, a
    FIFO or a device there is never opened. In an SDK (``follow_links``), the
    code RenForge is about to run, links are followed; a
    FIFO or device is still refused without blocking. Anything refused, a
    file over the cap, or one that is not UTF-8 reads as "".
    """
    folder = _engine_folder(root, parts[:-1], follow_links)
    if folder is None:
        return ""
    try:
        if follow_links:
            fd, opened = _open_regular_followed(folder / parts[-1])
        else:
            fd, opened = open_regular_at_nofollow(folder, parts[-1])
    except (OSError, ValueError):
        return ""
    try:
        with os.fdopen(fd, "rb") as handle:
            if opened.st_size > _VERSION_FILE_MAX_BYTES:
                return ""
            data = handle.read(_VERSION_FILE_MAX_BYTES + 1)
    except OSError:
        return ""
    if len(data) > _VERSION_FILE_MAX_BYTES:
        return ""
    try:
        return data.decode("utf-8-sig")
    except UnicodeError:
        return ""


def _folder_names(root: Path, name: str, follow_links: bool) -> list[str] | None:
    """Names in the folder ``root/name``, or None when there is none to list.

    In a project the folder is reached as :func:`_folder_inside` allows and
    listed without following links, so one that links out counts as absent.
    """
    folder = _engine_folder(root, (name,), follow_links)
    if folder is None:
        return None
    try:
        return os.listdir(folder) if follow_links else list_directory_nofollow(folder)
    except (OSError, ValueError):
        return None


def dual_build_runs_python3(root: Path, *, follow_links: bool = False) -> bool:
    """Whether a build carrying both a 7.x and an 8.0 engine at ``root`` starts the 8.0 one.

    With a ``lib/``, only a Python 3 runtime there (``lib/py3-*`` or
    ``lib/python3*``) starts it: 7.5's ``lib/py2-*``, or 7.4's
    ``lib/linux-x86_64`` beside ``lib/python2.7``, start the Python 2 engine
    its scripts are written for. Without one (a macOS bundle keeps the
    runtimes apart from ``renpy/``; a partial copy), the compiled engine
    decides: Python 2 builds ship ``renpy/*.pyo`` and no ``__pycache__``,
    Python 3 builds ``renpy/__pycache__/``. With no such evidence it is the
    8.0 engine, so a genuine 8.0 game is never refused. In a project, both
    folders follow the link rule of :func:`_folder_names`.
    """
    runtimes = _folder_names(root, "lib", follow_links)
    if runtimes is not None:
        return any(name.startswith(("py3-", "python3")) for name in runtimes)
    names = _folder_names(root, "renpy", follow_links) or []
    return "__pycache__" in names or not any(name.endswith(".pyo") for name in names)


def _sdk_internal_version(root: Path, *, follow_links: bool = False) -> str | None:
    """Report the engine triple from an SDK or a distributed game.

    Releases from 8.1 onward write ``version = '8.1.2.23090503'`` in
    ``renpy/vc_version.py``. Ren'Py 8.0 writes only a numeric ``vc_version``
    there and keeps the triple in ``renpy/__init__.py``, once for the Python 2
    line and once for Python 3 (7.4 builds carry an 8.0.0 line too); which
    one runs is :func:`dual_build_runs_python3`. ``follow_links`` reads an
    SDK root as :func:`_read_version_file` describes; a game is read without.
    """
    text = _read_version_file(root, "renpy", "vc_version.py", follow_links=follow_links)
    # Only spaces and tabs after ``^``: ``\s`` would run over newlines, and a
    # file of blank lines would take quadratic time.
    match = re.search(
        rf"(?m)^[ \t]*version\s*=\s*[uU]?(['\"])(?P<version>{_TRIPLE}{_BUILD_SUFFIX})\1",
        text,
    )
    if match is not None:
        return match.group("version")
    init_text = _read_version_file(root, "renpy", "__init__.py", follow_links=follow_links)
    tuples: list[tuple[tuple[int, int, int], str | None]] = []
    # The whole tuple up to its ``)``; 8.0 names its build ``vc_version``.
    for found in re.finditer(
        rf"version_tuple\s*=\s*{_TUPLE}(?:\s*,\s*(?:([0-9]{{1,12}})|vc_version))?\s*\)",
        init_text,
    ):
        triple = tuple(int(found.group(index)) for index in range(1, 4))
        tuples.append((triple, found.group(4)))
    if not tuples:
        return None
    pick = max if dual_build_runs_python3(root, follow_links=follow_links) else min
    triple, build = pick(tuples, key=lambda item: item[0])
    version = ".".join(str(part) for part in triple)
    if build is not None:
        version = f"{version}.{build}"
    return version


def _compatible_sdk_version(installed: str, required: str, *, same_minor: bool = False) -> bool:
    """Same major, and an installed version that is the same or newer.

    With ``same_minor`` the minor must match too, with the same or a newer
    patch: Ren'Py rejects scripts across a minor boundary (an 8.1 game does
    not parse on 8.5), while a later patch of the same minor still loads them.
    That stricter rule applies only to a version a game records for itself.
    The build suffix after the triple is ignored.
    """
    installed_tuple = _version_tuple(installed)
    required_tuple = _version_tuple(required)
    if installed_tuple is None or required_tuple is None:
        return False
    if installed_tuple[0] != required_tuple[0]:
        return False
    if same_minor:
        return installed_tuple[1] == required_tuple[1] and installed_tuple[2] >= required_tuple[2]
    return installed_tuple >= required_tuple


PROJECT_FILE: Final = "renforge.json"


MINIMUM_RUNTIME_MAJOR: Final = 8


class InvalidPinError(ValueError):
    """A ``renpy_version`` pin outside the version grammar; names the file and the value."""

    def __init__(self, value: object):
        self.source = PROJECT_FILE
        self.value = value
        super().__init__(f"{PROJECT_FILE} renpy_version must be a version such as 8.3.7, got '{_describe(value)}'")


def _describe(value: object) -> str:
    """A short, safe rendering of a bad version value for an error: a string with
    control and non-ASCII characters escaped (``\\x1b``), cut to 80 characters;
    anything else by its type alone (a nested value is never repr'd)."""
    if not isinstance(value, str):
        return f"<{type(value).__name__}>"
    escaped = value.encode("unicode_escape").decode("ascii")
    return escaped if len(escaped) <= 80 else escaped[:77] + "..."


def _declared_project_version(root: Path) -> tuple[int, int, int] | None:
    """``renpy_version`` from the project's ``renforge.json``, if any.

    Ren'Py never reads this file, so pinning a source project here changes
    nothing about how the game runs. A missing or unparseable file, or one
    without the key, pins nothing; a ``renpy_version`` that is not an
    ``X.Y.Z`` string raises ``ValueError`` rather than being ignored.
    """
    try:
        payload = json.loads(_read_version_file(root, PROJECT_FILE))
    except (ValueError, RecursionError):
        # RecursionError: a deeply nested file is unparseable too.
        return None
    if not isinstance(payload, dict) or "renpy_version" not in payload:
        return None
    version = payload["renpy_version"]
    triple = _version_tuple(version) if isinstance(version, str) and re.fullmatch(_TRIPLE, version) else None
    if triple is None:
        raise InvalidPinError(version)
    return triple


def bundled_engine_version(project_root: Path) -> str | None:
    """Return the ``X.Y.Z`` engine a game was made for, or None.

    In order: ``renpy_version`` in the project's ``renforge.json`` (an explicit
    pin for source projects); the shipped engine's ``renpy/vc_version.py``
    (``8.1.2.23090503`` becomes ``8.1.2``); then ``game/script_version.txt``
    (``(8, 5, 2)``), which Ren'Py writes into builds. Adding a
    ``script_version.txt`` to a source project is not a neutral pin: Ren'Py
    turns developer mode off when it exists. A project with none of these keeps
    the stable SDK.
    """
    root = Path(project_root)
    triple = _declared_project_version(root) or _version_tuple(_sdk_internal_version(root) or "")
    if triple is None:
        declared = _read_version_file(root, "game", "script_version.txt")
        match = re.fullmatch(rf"\s*{_TUPLE}\s*\)\s*", declared)
        if match is None:
            return None
        triple = tuple(int(part) for part in match.groups())
    return f"{triple[0]}.{triple[1]}.{triple[2]}"


@dataclass(frozen=True)
class EngineRecord:
    """The engine a project records for itself (:func:`bundled_engine_version`), or None.

    Read once per operation, by :func:`require_supported_runtime`, and handed
    to :func:`get_or_install_sdk`, so the floor check and the SDK selection
    judge the same record.
    """

    version: str | None


def _requested_version(
    version: str, project_root: Path | None, engine: EngineRecord | None = None
) -> tuple[str, bool]:
    """The selector to resolve, and whether it is the engine the game records.

    ``stable`` (or no selector) with a project that records its engine means
    that engine; anything else is the caller's own choice and is kept.
    ``engine`` is the record already read for this operation, if any.
    """
    if project_root is not None and _is_stable(version):
        recorded = engine.version if engine is not None else bundled_engine_version(project_root)
        if recorded is not None:
            return recorded, True
    return version, False


def require_supported_runtime(version: str = "stable", *, project_root: Path) -> EngineRecord:
    """Reject legacy game/SDK engines before runtime launch has side effects.

    Raises :class:`~renforge.launch_env.LaunchError` with
    ``UNSUPPORTED_RENPY_VERSION`` when the game's own engine or the SDK that
    ``version`` selects for it is older than 8.0, and ``INVALID_RENPY_VERSION``
    for a malformed ``version`` or ``renforge.json`` pin. Nothing is
    downloaded, written or launched. Returns the engine record it judged, for
    :func:`get_or_install_sdk`.
    """
    def invalid(exc: Exception, source: str, value: object) -> LaunchError:
        return LaunchError(
            "INVALID_RENPY_VERSION",
            str(exc),
            phase="checking_runtime_compatibility",
            suggested_fix="Pass version='stable' or a version such as 8.3.7, and check renforge.json's renpy_version.",
            details={"version": _describe(version), "source": source, "value": _describe(value)},
        )

    try:
        engine = EngineRecord(bundled_engine_version(project_root))
    except InvalidPinError as exc:
        raise invalid(exc, exc.source, exc.value) from exc
    requested = _requested_version(version, project_root, engine)[0]
    resolved = _resolve_version(requested)
    try:
        selected = _validate_version_identifier(resolved)
    except (ValueError, TypeError) as exc:
        # A recorded engine is always valid here, so the bad value is the
        # caller's selector or the configured stable version.
        source = RENPY_SDK_STABLE_ENV if _is_stable(requested) else "version"
        raise invalid(exc, source, resolved) from exc
    bundled = engine.version
    for source, candidate in (("bundled_engine", bundled), ("selected_sdk", selected)):
        if candidate is not None and int(candidate.split(".", 1)[0]) < MINIMUM_RUNTIME_MAJOR:
            raise LaunchError(
                "UNSUPPORTED_RENPY_VERSION",
                f"Ren'Py {candidate} is incompatible with RenForge runtime control; Ren'Py 8.0 or newer is required.",
                phase="checking_runtime_compatibility",
                suggested_fix="Use a game build targeting Ren'Py 8.x or newer.",
                details={"source": source, "detected_version": bundled,
                         "selected_version": selected, "minimum_version": "8.0.0"},
            )
    return engine


def _validated_sdk_version(root: Path, required_version: str, *, same_minor: bool = False) -> str | None:
    """The installed version of the SDK at ``root``, or None if it is unusable or incompatible.

    ``same_minor`` applies the game-engine rule of :func:`_compatible_sdk_version`.
    """
    try:
        launcher = _find_entrypoint(root)
        real_root = root.resolve(strict=True)
        real_launcher = launcher.resolve(strict=True)
    except (FileNotFoundError, OSError, RuntimeError):
        return None
    if not real_launcher.is_file() or not os.access(real_launcher, os.R_OK):
        return None
    if not real_launcher.is_relative_to(real_root):
        return None
    if real_launcher.suffix != ".py" and os.name != "nt" and not os.access(real_launcher, os.X_OK):
        return None
    # An SDK is code RenForge runs: its own links (a stow or Nix layout) are followed.
    installed_version = _sdk_internal_version(real_root, follow_links=True)
    if installed_version is None or not _compatible_sdk_version(
        installed_version, required_version, same_minor=same_minor
    ):
        return None
    return installed_version


def _first_valid_sdk(candidates: Iterable[Path], version: str, *, same_minor: bool = False) -> Path | None:
    """The first candidate SDK root compatible with ``version``, resolved, or None."""
    for candidate in candidates:
        if _validated_sdk_version(candidate, version, same_minor=same_minor) is not None:
            return candidate.resolve()
    return None


def _cache_candidates(version: str, *, same_minor: bool = False) -> list[Path]:
    """Cached SDK roots to try for ``version``: its own cache slot, then compatible ones, oldest first."""
    cache_root = _cache_dir()
    exact = _cache_version_dir(version)
    resolved_cache_root = cache_root.resolve(strict=False)
    compatible: list[tuple[tuple[int, int, int], Path]] = []
    try:
        children = list(cache_root.iterdir())
    except OSError:
        children = []
    for child in children:
        if child.name.startswith(".") or _version_tuple(child.name) is None:
            continue
        try:
            resolved_child = child.resolve(strict=False)
            admissible = resolved_child.is_relative_to(resolved_cache_root)
            is_directory = child.is_dir()
        except (OSError, RuntimeError):
            continue
        if not admissible or not is_directory or child == exact:
            continue
        installed = _validated_sdk_version(child, version, same_minor=same_minor)
        installed_tuple = _version_tuple(installed or "")
        if installed_tuple is not None:
            compatible.append((installed_tuple, child))
    compatible.sort(key=lambda item: item[0])
    candidates = [path for _, path in compatible]
    try:
        if exact.resolve(strict=False).is_relative_to(resolved_cache_root):
            candidates.insert(0, exact)
    except (OSError, RuntimeError):
        pass
    return candidates


def _directory_entry_exists(path: Path) -> bool:
    try:
        expected_name = os.path.normcase(path.name)
        return any(
            os.path.normcase(entry.name) == expected_name
            for entry in path.parent.iterdir()
        )
    except OSError:
        try:
            path.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        return True


@contextmanager
def _sdk_install_lock(version: str) -> Iterable[None]:
    lock_path = _cache_dir() / f".{version.replace(os.sep, '_')}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock_file:
        if os.name == "nt":
            import msvcrt

            lock_file.seek(0)
            if lock_file.read(1) == b"":
                lock_file.write(b"\0")
                lock_file.flush()
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _archive_base_url() -> str:
    return os.environ.get(RENPY_SDK_BASE_URL_ENV, RENPY_SDK_BASE_URL_DEFAULT)


def _archive_url(version: str) -> str:
    override = os.environ.get(RENPY_SDK_ARCHIVE_URL_ENV)
    if override:
        return override
    return f"{_archive_base_url().rstrip('/')}/{version}/renpy-{version}-sdk.tar.bz2"


def _safe_member_path(root: Path, name: str) -> Path:
    if Path(name).is_absolute():
        raise ValueError(f"Archive entry has absolute path: {name}")
    destination = (root / name).resolve()
    root_path = root.resolve()
    if os.path.commonpath([str(destination), str(root_path)]) != str(root_path):
        raise ValueError(f"Archive path traversal attempt detected: {name}")
    return destination


def _extract_tar_archive(archive_path: Path, destination: Path) -> None:
    with tarfile.open(archive_path, "r:*") as archive:
        for member in archive.getmembers():
            _safe_member_path(destination, member.name)
        for member in archive.getmembers():
            if member.isdir():
                continue
            target = _safe_member_path(destination, member.name)
            target.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(member)
            if source is None:
                continue
            with source:
                with target.open("wb") as destination_file:
                    shutil.copyfileobj(source, destination_file)
            # Preserve the executable bit so launchers (renpy.sh) stay runnable.
            if member.mode & 0o111:
                os.chmod(target, target.stat().st_mode | 0o111)


def _extract_zip_archive(archive_path: Path, destination: Path) -> None:
    with zipfile.ZipFile(archive_path) as archive:
        for member in archive.namelist():
            _safe_member_path(destination, member)
        for member in archive.infolist():
            if member.is_dir():
                continue
            target = _safe_member_path(destination, member.filename)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, target.open("wb") as destination_file:
                shutil.copyfileobj(source, destination_file)
            # Preserve the executable bit encoded in the zip's unix attributes.
            unix_mode = member.external_attr >> 16
            if unix_mode & 0o111:
                os.chmod(target, target.stat().st_mode | 0o111)


def _extract_archive(archive_path: Path, destination: Path) -> None:
    if tarfile.is_tarfile(archive_path):
        _extract_tar_archive(archive_path, destination)
        return
    if zipfile.is_zipfile(archive_path):
        _extract_zip_archive(archive_path, destination)
        return
    raise ValueError(f"Unsupported archive format: {archive_path}")


def _find_sdk_root(directory: Path) -> Path:
    for current, _, __ in os.walk(directory):
        candidate = Path(current)
        if _is_sdk_root(candidate):
            return candidate
    raise FileNotFoundError(f"No SDK launcher found inside archive extraction directory '{directory}'.")


def _download_archive(url: str, destination: Path) -> Path:
    destination.mkdir(parents=True, exist_ok=True)
    fd, archive_file = tempfile.mkstemp(prefix="renpy-sdk-", suffix=".archive", dir=destination)
    # Close the mkstemp handle right away: on Windows an open handle blocks
    # both re-opening for write and the unlink in the error path.
    os.close(fd)
    archive_path = Path(archive_file)
    try:
        with urllib.request.urlopen(url) as response:
            with archive_path.open("wb") as target:
                shutil.copyfileobj(response, target)
    except (HTTPError, URLError, OSError):
        archive_path.unlink(missing_ok=True)
        raise
    return archive_path


@dataclass(frozen=True)
class RenpySdk:
    """Represents a discovered Ren'Py SDK directory."""

    version: str
    root: Path

    def __post_init__(self) -> None:
        object.__setattr__(self, "root", self.root.expanduser().resolve())
        if not self.root.exists():
            raise FileNotFoundError(f"SDK root does not exist: {self.root}")
        if not self.root.is_dir():
            raise NotADirectoryError(f"SDK root is not a directory: {self.root}")

    @property
    def launcher(self) -> Path:
        return _find_entrypoint(self.root)

    @property
    def launcher_command(self) -> list[str]:
        if self.launcher.suffix == ".py":
            return [sys.executable, str(self.launcher)]
        return [str(self.launcher)]

    def command(self, *args: str) -> list[str]:
        return [*self.launcher_command, *args]

    def launch_command(self, project_root: Path, *args: str) -> list[str]:
        # Ren'Py CLI form is: <launcher> <basedir> <command> [args].
        # The project base directory must come first.
        return self.command(str(project_root), *args)


def get_or_install_sdk(
    version: str = "stable",
    *,
    project_root: Path | None = None,
    project_sdks: bool = True,
    engine: EngineRecord | None = None,
) -> RenpySdk:
    """
    Discover or prepare a Ren'Py SDK directory.

    With ``stable`` and a project that records its engine (see
    :func:`bundled_engine_version`), that engine is the requested version, and
    a project-local or cached SDK must have the same minor. Otherwise any SDK
    of the same major that is the same or newer qualifies. An
    ``RENPY_SDK_HOME`` SDK is the user's explicit choice and is always judged
    by that major-version rule, even for a game that records another minor,
    and for such a game it comes before an SDK the project ships.
    ``project_sdks=False`` skips SDKs found inside the project (for callers
    that must not run code the project ships). ``engine`` is the record
    :func:`require_supported_runtime` returned for this operation; without it
    the project's files are read here.

    Discovery never rewrites files under the chosen SDK root. Graph inspection
    injects an isolated dump adapter into the ``compile --json-dump``
    subprocess instead of patching ``renpy/dump.py``.
    """
    requested, from_game = _requested_version(version, project_root, engine)
    resolved_version = _validate_version_identifier(_resolve_version(requested))
    explicit_root = _first_valid_sdk(
        _explicit_candidate_roots(resolved_version),
        resolved_version,
    )
    # For a game that records its engine, the user's RENPY_SDK_HOME comes
    # before an SDK the project ships; otherwise the project's SDK comes first.
    if from_game and explicit_root is not None:
        return RenpySdk(version=resolved_version, root=explicit_root)
    if project_root is not None and project_sdks:
        local_root = _first_valid_sdk(
            _project_candidate_roots(project_root, resolved_version),
            resolved_version,
            same_minor=from_game,
        )
        if local_root is not None:
            return RenpySdk(version=resolved_version, root=local_root)

    if explicit_root is not None:
        return RenpySdk(version=resolved_version, root=explicit_root)

    cached_root = _first_valid_sdk(
        _cache_candidates(resolved_version, same_minor=from_game), resolved_version, same_minor=from_game
    )
    if cached_root is not None:
        return RenpySdk(version=resolved_version, root=cached_root)

    with _sdk_install_lock(resolved_version):
        cached_root = _first_valid_sdk(
            _cache_candidates(resolved_version, same_minor=from_game), resolved_version, same_minor=from_game
        )
        if cached_root is not None:
            return RenpySdk(version=resolved_version, root=cached_root)

        cache_root = _managed_cache_child(_cache_version_dir(resolved_version))
        cache_root.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix=f".{cache_root.name}.install-",
            dir=cache_root.parent,
        ) as scratch:
            scratch_dir = Path(scratch)
            try:
                archive_path = _download_archive(_archive_url(resolved_version), scratch_dir)
            # Network failures only, while connecting or reading the body
            # (HTTPError is a URLError; a TLS error or a cut-off response can
            # come mid-body): a full or read-only scratch disk is not a
            # release renpy.org lacks.
            except (URLError, ConnectionError, TimeoutError, ssl.SSLError, http.client.HTTPException) as exc:
                if not from_game:
                    raise
                raise ValueError(
                    f"Could not download Ren'Py {resolved_version}, the engine this game records ({exc}). "
                    f"Pin another release of that minor in {PROJECT_FILE} (renpy_version), pass an explicit "
                    "version, or set RENPY_SDK_HOME."
                ) from exc
            extraction_root = scratch_dir / "extracted"
            extraction_root.mkdir(parents=True, exist_ok=True)
            _extract_archive(archive_path, extraction_root)
            discovered_root = _find_sdk_root(extraction_root)
            # For a game's recorded engine, a download of another minor (a
            # mirror's substitute) must not fill that version's cache slot.
            if _validated_sdk_version(discovered_root, resolved_version, same_minor=from_game) is None:
                raise ValueError(
                    f"Downloaded Ren'Py SDK is invalid or incompatible with {resolved_version}."
                )

            quarantine = _managed_cache_child(
                cache_root.with_name(
                    f".{cache_root.name}.corrupt-{os.getpid()}-{uuid.uuid4().hex}"
                )
            )
            quarantined = False
            if _directory_entry_exists(cache_root):
                os.replace(cache_root, quarantine)
                quarantined = True
            try:
                os.replace(discovered_root, cache_root)
            except BaseException:
                if quarantined and not _directory_entry_exists(cache_root):
                    os.replace(quarantine, cache_root)
                raise
            else:
                if quarantined:
                    shutil.rmtree(quarantine, ignore_errors=True)

    return RenpySdk(version=resolved_version, root=cache_root)


def resolve_supported_sdk(
    version: str = "stable",
    *,
    project_root: Path,
    project_sdks: bool = True,
) -> RenpySdk:
    """The SDK to run the project at ``project_root`` on, after the runtime check.

    :func:`require_supported_runtime` first, so a refused game or a malformed
    selector raises its :class:`~renforge.launch_env.LaunchError` before any
    download; then :func:`get_or_install_sdk` on the engine record that check
    read. ``project_sdks`` is passed through.
    """
    engine = require_supported_runtime(version, project_root=project_root)
    return get_or_install_sdk(version, project_root=project_root, project_sdks=project_sdks, engine=engine)
