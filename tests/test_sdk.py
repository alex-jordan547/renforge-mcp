import inspect
import io
import os
import shutil
import tarfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest

from renforge import sdk


def _write_fake_sdk_archive(path: Path, version: str) -> Path:
    source_root = path / "staging"
    fake_sdk_root = source_root / f"renpy-{version}-sdk"
    renpy_package = fake_sdk_root / "renpy"
    renpy_package.mkdir(parents=True)
    (fake_sdk_root / "renpy.py").write_text("print('renpy')")
    (renpy_package / "vc_version.py").write_text(f"version = {version!r}\n")

    archive_path = path / "renpy-sdk.tar.bz2"
    with tarfile.open(archive_path, "w:bz2") as archive:
        archive.add(fake_sdk_root, arcname=fake_sdk_root.name)
    return archive_path


def _write_fake_sdk(root: Path, version: str, *, shell_launcher: bool = False) -> Path:
    (root / "renpy").mkdir(parents=True)
    (root / "renpy" / "vc_version.py").write_text(f"version = {version!r}\n")
    launcher = root / ("renpy.sh" if shell_launcher else "renpy.py")
    launcher.write_text("#!/bin/sh\n" if shell_launcher else "print('renpy')\n")
    if shell_launcher:
        launcher.chmod(0o755)
    return root


def _write_traversal_archive(path: Path) -> Path:
    archive_path = path / "renpy-sdk-traversal.tar.bz2"
    with tarfile.open(archive_path, "w:bz2") as archive:
        payload = b"hacked"
        member = tarfile.TarInfo(name="../pwn.txt")
        member.size = len(payload)
        archive.addfile(member, io.BytesIO(payload))
    return archive_path


def test_get_or_install_sdk_downloads_and_install_sdk_from_local_file_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    version = f"8.3.7-{uuid.uuid4().hex}"
    cache_dir = tmp_path / "cache"
    archive_path = _write_fake_sdk_archive(tmp_path, version)

    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_dir))
    monkeypatch.setenv(sdk.RENPY_SDK_ARCHIVE_URL_ENV, archive_path.as_uri())
    monkeypatch.setenv(sdk.RENPY_SDK_BASE_URL_ENV, "https://example.invalid")
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)
    monkeypatch.delenv(sdk.RENPY_SDK_STABLE_ENV, raising=False)

    discovered = sdk.get_or_install_sdk(version)

    assert discovered.version == version
    assert discovered.root == cache_dir / version
    assert discovered.launcher == discovered.root / "renpy.py"


def test_get_or_install_sdk_rejects_path_traversal_in_archive(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    archive_path = _write_traversal_archive(tmp_path)

    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_dir))
    monkeypatch.setenv(sdk.RENPY_SDK_ARCHIVE_URL_ENV, archive_path.as_uri())
    monkeypatch.setenv(sdk.RENPY_SDK_BASE_URL_ENV, "https://example.invalid")

    with pytest.raises(ValueError, match="path traversal"):
        sdk.get_or_install_sdk(f"8.3.7-{uuid.uuid4().hex}")


def test_get_or_install_sdk_rejects_version_path_traversal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "cache"
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "marker.txt"
    marker.write_text("preserve")
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_dir))

    with pytest.raises(ValueError, match="Invalid Ren'Py version identifier"):
        sdk.get_or_install_sdk("8.5.3/../../outside")

    assert marker.read_text() == "preserve"
    assert list(outside.iterdir()) == [marker]


def test_project_local_compatible_sdk_has_priority_without_download(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    local_sdk = _write_fake_sdk(project / "renpy-sdk", "8.5.4.26010101")
    cache_sdk = _write_fake_sdk(tmp_path / "cache" / "8.5.3", "8.5.3.26010101")
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_sdk.parent))
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)
    monkeypatch.setattr(
        sdk,
        "_download_archive",
        lambda *_args, **_kwargs: pytest.fail("download must not be attempted"),
    )

    discovered = sdk.get_or_install_sdk("8.5.3", project_root=project)

    assert discovered.root == local_sdk


def test_project_local_sdk_dump_py_is_never_rewritten(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    local_sdk = _write_fake_sdk(project / "renpy-sdk", "8.5.3")
    dump = local_sdk / "renpy" / "dump.py"
    original = "unpatched dump.py\n"
    dump.write_text(original)
    dump.chmod(0o444)
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)

    discovered = sdk.get_or_install_sdk("8.5.3", project_root=project)

    assert discovered.root == local_sdk
    assert dump.read_text() == original


def test_explicit_sdk_dump_py_is_never_rewritten(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    explicit_sdk = _write_fake_sdk(tmp_path / "explicit-sdk", "8.5.3")
    dump = explicit_sdk / "renpy" / "dump.py"
    original = "unpatched dump.py\n"
    dump.write_text(original)
    dump.chmod(0o444)
    monkeypatch.setenv(sdk.RENPY_SDK_ENV, str(explicit_sdk))
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(tmp_path / "cache"))

    discovered = sdk.get_or_install_sdk("8.5.3")

    assert discovered.root == explicit_sdk
    assert dump.read_text() == original


def test_get_or_install_sdk_has_no_sdk_source_patch_flag() -> None:
    assert "patch_json_dump" not in inspect.signature(sdk.get_or_install_sdk).parameters
    assert not hasattr(sdk, "_patch_sdk_json_dump")


def test_renpy_8_0_version_tuple_identifies_the_python3_line(tmp_path: Path) -> None:
    root = tmp_path / "sdk"
    (root / "renpy").mkdir(parents=True)
    (root / "renpy" / "vc_version.py").write_text("vc_version = 22090809\n")
    (root / "renpy" / "__init__.py").write_text(
        "if PY2:\n"
        "    version_tuple = (7, 5, 3, vc_version)\n"
        "else:\n"
        "    version_tuple = (8, 0, 3, vc_version)\n",
        encoding="utf-8",
    )
    (root / "renpy.py").write_text("print('renpy')\n")

    assert sdk._sdk_internal_version(root) == "8.0.3"
    assert sdk._validated_sdk_version(root, "8.0.3") == "8.0.3"
    assert sdk._validated_sdk_version(root, "8.1.0") is None
    assert sdk.bundled_engine_version(root) == "8.0.3"


def _write_8_0_game(root: Path, version_tuple: str) -> None:
    """A game whose 8.0 engine carries ``version_tuple``, with an 8.1.0 script_version.txt to fall back to."""
    (root / "renpy").mkdir()
    (root / "renpy" / "vc_version.py").write_text("vc_version = 22090809\n", encoding="utf-8")
    (root / "renpy" / "__init__.py").write_text(f"version_tuple = {version_tuple}\n", encoding="utf-8")
    (root / "game").mkdir()
    (root / "game" / "script_version.txt").write_text("(8, 1, 0)\n", encoding="utf-8")


@pytest.mark.parametrize("version_tuple,internal", [
    ("(8, 0, 3)", "8.0.3"),
    ("(8, 0, 3, 22090809)", "8.0.3.22090809"),
    ("(8, 0, 3, vc_version)", "8.0.3"),
])
def test_a_complete_version_tuple_is_the_engine(tmp_path: Path, version_tuple: str, internal: str) -> None:
    _write_8_0_game(tmp_path, version_tuple)
    assert sdk._sdk_internal_version(tmp_path) == internal
    assert sdk.bundled_engine_version(tmp_path) == "8.0.3"


@pytest.mark.parametrize("version_tuple", [
    "(8, 0, 3oops)", "(8, 0, 3", "(8, 0, 3, 22090809", "(8, 0, 3, 22090809oops)", "(8, 0, 3, vc_version",
])
def test_a_malformed_version_tuple_records_nothing(tmp_path: Path, version_tuple: str) -> None:
    _write_8_0_game(tmp_path, version_tuple)
    assert sdk._sdk_internal_version(tmp_path) is None
    assert sdk.bundled_engine_version(tmp_path) == "8.1.0"


def test_a_version_file_of_blank_lines_is_read_in_linear_time(tmp_path: Path) -> None:
    """Quadratic matching takes over a minute at this size, linear matching milliseconds."""
    (tmp_path / "renpy").mkdir()
    (tmp_path / "renpy" / "vc_version.py").write_bytes(b"\n" * sdk._VERSION_FILE_MAX_BYTES)
    started = time.monotonic()
    assert sdk._sdk_internal_version(tmp_path) is None
    assert time.monotonic() - started < 10


def test_a_dual_build_with_only_python2_runtimes_is_its_python2_engine(tmp_path: Path) -> None:
    """A dual 7.5.3/8.0.3 build with lib/py2-* only; its scripts are Python 2."""
    root = tmp_path / "game"
    (root / "renpy").mkdir(parents=True)
    (root / "renpy" / "vc_version.py").write_text("vc_version = 22090809\n")
    (root / "renpy" / "__init__.py").write_text(
        "if PY2:\n    version_tuple = (7, 5, 3, vc_version)\nelse:\n    version_tuple = (8, 0, 3, vc_version)\n",
        encoding="utf-8",
    )
    for runtime in ("py2-linux-x86_64", "py2-windows-x86_64", "python2.7"):
        (root / "lib" / runtime).mkdir(parents=True)
    assert sdk._sdk_internal_version(root).startswith("7.5.3")
    (root / "lib" / "py3-linux-x86_64").mkdir()
    assert sdk._sdk_internal_version(root).startswith("8.0.3")


def test_a_7_4_build_with_an_8_0_line_and_no_python3_runtime_is_7_4(tmp_path: Path) -> None:
    """7.4 builds carry an (8, 0, 0) line beside their own; lib/ holds no py2-* or py3-* folder."""
    from renforge.launch_env import LaunchError

    root = tmp_path / "game"
    (root / "renpy").mkdir(parents=True)
    (root / "renpy" / "vc_version.py").write_text("vc_version = 21102801\n")
    (root / "renpy" / "__init__.py").write_text(
        "if PY2:\n    version_tuple = (7, 4, 10, vc_version)\nelse:\n    version_tuple = (8, 0, 0, vc_version)\n",
        encoding="utf-8",
    )
    (root / "game").mkdir()
    for runtime in ("linux-x86_64", "python2.7"):
        (root / "lib" / runtime).mkdir(parents=True)

    assert sdk._sdk_internal_version(root).startswith("7.4.10")
    with pytest.raises(LaunchError) as excinfo:
        sdk.require_supported_runtime("stable", project_root=root)
    assert excinfo.value.code == "UNSUPPORTED_RENPY_VERSION"
    assert excinfo.value.details["detected_version"].startswith("7.4.10")

    (root / "lib" / "python3.9").mkdir()
    assert sdk._sdk_internal_version(root).startswith("8.0.0")


def test_a_python2_build_records_its_version_as_a_unicode_literal(tmp_path: Path) -> None:
    """A Python 2 build records `version = u'7.7.3.24061702'`."""
    root = tmp_path / "game"
    (root / "renpy").mkdir(parents=True)
    (root / "renpy" / "vc_version.py").write_text("branch = u'fix'\nversion = u'7.7.3.24061702'\n")
    assert sdk._sdk_internal_version(root) == "7.7.3.24061702"


def test_newer_same_minor_patch_satisfies_older_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache_sdk = _write_fake_sdk(tmp_path / "cache" / "8.1.2", "8.1.2.23090503")
    _write_fake_sdk(tmp_path / "cache" / "8.5.3", "8.5.3.26010101")
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_sdk.parent))
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)
    monkeypatch.setattr(
        sdk,
        "_download_archive",
        lambda *_args, **_kwargs: pytest.fail("download must not be attempted"),
    )

    discovered = sdk.get_or_install_sdk("8.1.0")

    assert discovered.root == cache_sdk


def test_older_same_minor_patch_does_not_satisfy_newer_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "cache"
    _write_fake_sdk(cache_dir / "8.1.0", "8.1.0.22010101")
    archive_path = _write_fake_sdk_archive(tmp_path, "8.1.2")
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_dir))
    monkeypatch.setenv(sdk.RENPY_SDK_ARCHIVE_URL_ENV, archive_path.as_uri())
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)

    discovered = sdk.get_or_install_sdk("8.1.2")

    assert discovered.root == cache_dir / "8.1.2"
    assert (discovered.root / "renpy" / "vc_version.py").read_text() == "version = '8.1.2'\n"


def test_an_explicit_version_keeps_the_major_version_rule(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An explicit selector is the caller's choice: a newer minor of the same major still serves it."""
    cache_dir = tmp_path / "cache"
    newer_minor = _write_fake_sdk(cache_dir / "8.5.3", "8.5.3.26051504")
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_dir))
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)
    monkeypatch.setattr(sdk, "_download_archive", lambda *_a, **_k: pytest.fail("download must not be attempted"))

    assert sdk.get_or_install_sdk("8.1.2").root == newer_minor


def test_a_project_without_a_version_record_keeps_the_major_version_rule(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    local = _write_fake_sdk(project / "renpy-sdk", "8.6.0.26100101")
    cache_dir = tmp_path / "cache"
    cached_newer = _write_fake_sdk(cache_dir / "8.6.0", "8.6.0.26100101")
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_dir))
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)
    monkeypatch.setenv(sdk.RENPY_SDK_STABLE_ENV, "8.5.3")
    monkeypatch.setattr(sdk, "_download_archive", lambda *_a, **_k: pytest.fail("download must not be attempted"))

    assert sdk.get_or_install_sdk("stable", project_root=project).root == local.resolve()
    # Without project SDKs, a newer cached minor serves a project that records nothing.
    assert sdk.get_or_install_sdk("stable", project_root=project, project_sdks=False).root == cached_newer


def test_without_project_sdks_the_game_engine_still_picks_the_minor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    (project / "renforge.json").write_text('{"renpy_version": "8.1.2"}', encoding="utf-8")
    _write_fake_sdk(project / "renpy-sdk", "8.1.2.23090503")  # project-controlled: never used here
    cache_dir = tmp_path / "cache"
    cached = _write_fake_sdk(cache_dir / "8.1.3", "8.1.3.23091801")
    _write_fake_sdk(cache_dir / "8.5.3", "8.5.3.26051504")
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_dir))
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)

    assert sdk.get_or_install_sdk("stable", project_root=project, project_sdks=False).root == cached


def test_a_malformed_renforge_json_pin_is_refused_not_ignored(tmp_path: Path) -> None:
    from renforge.launch_env import LaunchError

    (tmp_path / "game").mkdir()
    for bad in ('"8.5"', "8.5", '"8.5.3.1"', '"latest"'):
        (tmp_path / "renforge.json").write_text('{"renpy_version": %s}' % bad, encoding="utf-8")
        with pytest.raises(ValueError, match="renpy_version"):
            sdk.bundled_engine_version(tmp_path)
        with pytest.raises(LaunchError) as excinfo:
            sdk.require_supported_runtime("stable", project_root=tmp_path)
        assert excinfo.value.code == "INVALID_RENPY_VERSION"
        assert excinfo.value.details["version"] == "stable"
        assert excinfo.value.details["source"] == "renforge.json"
        assert excinfo.value.details["value"] == (bad.strip('"') if bad.startswith('"') else "<float>")


def test_an_invalid_selector_names_where_the_bad_value_came_from(monkeypatch, tmp_path: Path) -> None:
    from renforge.launch_env import LaunchError

    (tmp_path / "game").mkdir()
    with pytest.raises(LaunchError) as excinfo:
        sdk.require_supported_runtime("8.5", project_root=tmp_path)
    assert excinfo.value.details == {"version": "8.5", "source": "version", "value": "8.5"}
    monkeypatch.setenv(sdk.RENPY_SDK_STABLE_ENV, "latest")
    with pytest.raises(LaunchError) as excinfo:
        sdk.require_supported_runtime("stable", project_root=tmp_path)
    assert excinfo.value.details == {"version": "stable", "source": sdk.RENPY_SDK_STABLE_ENV, "value": "latest"}


def test_a_version_file_that_is_a_folder_is_ignored(tmp_path: Path) -> None:
    (tmp_path / "game").mkdir()
    (tmp_path / "renforge.json").mkdir()
    (tmp_path / "game" / "script_version.txt").write_text("(8, 1, 0)\n", encoding="utf-8")
    assert sdk.bundled_engine_version(tmp_path) == "8.1.0"


def test_stable_follows_bundled_engine_within_its_minor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A game that records its minor gets a cached newer patch of it, else a download, never another minor."""
    project = tmp_path / "project"
    (project / "renpy").mkdir(parents=True)
    (project / "renpy" / "vc_version.py").write_text("version = '8.1.2.23090503'\n")
    (project / "game").mkdir()
    cache_dir = tmp_path / "cache"
    newer_patch = _write_fake_sdk(cache_dir / "8.1.3", "8.1.3.23091801")
    newer_minor = _write_fake_sdk(cache_dir / "8.5.3", "8.5.3.26051504")
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_dir))
    monkeypatch.setenv(sdk.RENPY_SDK_STABLE_ENV, "8.5.3")
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)
    download = sdk._download_archive
    monkeypatch.setattr(sdk, "_download_archive", lambda *_a, **_k: pytest.fail("download must not be attempted"))

    assert sdk.bundled_engine_version(project) == "8.1.2"
    assert sdk.get_or_install_sdk("stable", project_root=project).root == newer_patch

    # Without that patch cached, the recorded release is downloaded; the newer minor is never used.
    shutil.rmtree(newer_patch)
    monkeypatch.setattr(sdk, "_download_archive", download)
    monkeypatch.setenv(sdk.RENPY_SDK_ARCHIVE_URL_ENV, _write_fake_sdk_archive(tmp_path, "8.1.2").as_uri())
    assert sdk.get_or_install_sdk("stable", project_root=project).root == cache_dir / "8.1.2"
    assert newer_minor.exists()


def test_stable_without_bundled_engine_stays_on_configured_stable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    cache_sdk = _write_fake_sdk(tmp_path / "cache" / "8.5.3", "8.5.3.26051504")
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_sdk.parent))
    monkeypatch.setenv(sdk.RENPY_SDK_STABLE_ENV, "8.5.3")
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)
    monkeypatch.setattr(
        sdk,
        "_download_archive",
        lambda *_args, **_kwargs: pytest.fail("download must not be attempted"),
    )

    discovered = sdk.get_or_install_sdk("stable", project_root=project)

    assert discovered.root == cache_sdk


def test_incompatible_project_sdk_falls_back_to_compatible_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    local_sdk = _write_fake_sdk(project / "renpy-sdk", "8.4.9")
    cache_sdk = _write_fake_sdk(tmp_path / "cache" / "8.5.4", "8.5.4.26010101")
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_sdk.parent))
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)
    monkeypatch.setattr(
        sdk,
        "_download_archive",
        lambda *_args, **_kwargs: pytest.fail("download must not be attempted"),
    )

    discovered = sdk.get_or_install_sdk("8.5.3", project_root=project)

    assert discovered.root == cache_sdk
    assert local_sdk.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher selection")
def test_windows_native_launcher_is_rejected_on_posix_even_when_executable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    local_sdk = _write_fake_sdk(project / "renpy-sdk", "8.5.3")
    (local_sdk / "renpy.py").unlink()
    native_launcher = local_sdk / "renpy.exe"
    native_launcher.write_text("native")
    native_launcher.chmod(0o755)
    cache_sdk = _write_fake_sdk(tmp_path / "cache" / "8.5.3", "8.5.3")
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_sdk.parent))
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)

    discovered = sdk.get_or_install_sdk("8.5.3", project_root=project)

    assert discovered.root == cache_sdk


def test_project_sdk_symlink_outside_project_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    outside = _write_fake_sdk(tmp_path / "outside-sdk", "8.5.3")
    (project / "renpy-sdk").symlink_to(outside, target_is_directory=True)
    cache_sdk = _write_fake_sdk(tmp_path / "cache" / "8.5.3", "8.5.3")
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_sdk.parent))
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)

    discovered = sdk.get_or_install_sdk("8.5.3", project_root=project)

    assert discovered.root == cache_sdk


def test_cache_sdk_symlink_outside_cache_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    version = "8.5.3"
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    outside = _write_fake_sdk(tmp_path / "outside-sdk", version)
    (cache_dir / version).symlink_to(outside, target_is_directory=True)
    archive_path = _write_fake_sdk_archive(tmp_path, version)
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_dir))
    monkeypatch.setenv(sdk.RENPY_SDK_ARCHIVE_URL_ENV, archive_path.as_uri())
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)

    discovered = sdk.get_or_install_sdk(version)

    assert discovered.root == cache_dir / version
    assert discovered.root.resolve() != outside.resolve()
    assert outside.exists()


def test_corrupt_cache_is_replaced_atomically(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    version = "8.5.3"
    cache_dir = tmp_path / "cache"
    corrupt_root = cache_dir / version
    corrupt_root.mkdir(parents=True)
    (corrupt_root / "partial.txt").write_text("corrupt")
    archive_path = _write_fake_sdk_archive(tmp_path, version)
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_dir))
    monkeypatch.setenv(sdk.RENPY_SDK_ARCHIVE_URL_ENV, archive_path.as_uri())
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)

    discovered = sdk.get_or_install_sdk(version)

    assert discovered.root == corrupt_root
    assert discovered.launcher == corrupt_root / "renpy.py"
    assert not (corrupt_root / "partial.txt").exists()
    assert list(cache_dir.glob(f".{version}.corrupt-*")) == []
    assert (cache_dir / f".{version}.lock").exists()


def test_hidden_temporary_cache_sdk_is_never_selected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    version = "8.5.3"
    cache_dir = tmp_path / "cache"
    hidden_sdk = _write_fake_sdk(
        cache_dir / ".8.5.4.install-concurrent",
        "8.5.4",
    )
    archive_path = _write_fake_sdk_archive(tmp_path, version)
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_dir))
    monkeypatch.setenv(sdk.RENPY_SDK_ARCHIVE_URL_ENV, archive_path.as_uri())
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)

    discovered = sdk.get_or_install_sdk(version)

    assert discovered.root == cache_dir / version
    assert discovered.root != hidden_sdk
    assert hidden_sdk.exists()


def test_corrupt_target_is_quarantined_when_exists_reports_false(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    version = "8.5.3"
    cache_dir = tmp_path / "cache"
    corrupt_root = cache_dir / version
    corrupt_root.mkdir(parents=True)
    corrupt_marker = corrupt_root / "partial.txt"
    corrupt_marker.write_text("corrupt")
    archive_path = _write_fake_sdk_archive(tmp_path, version)
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_dir))
    monkeypatch.setenv(sdk.RENPY_SDK_ARCHIVE_URL_ENV, archive_path.as_uri())
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)
    original_exists = Path.exists

    def access_denied_exists(path: Path) -> bool:
        if path == corrupt_root and original_exists(corrupt_marker):
            return False
        return original_exists(path)

    monkeypatch.setattr(Path, "exists", access_denied_exists)

    discovered = sdk.get_or_install_sdk(version)

    assert discovered.root == corrupt_root
    assert not corrupt_marker.exists()
    assert discovered.launcher == corrupt_root / "renpy.py"


def test_sdk_install_rechecks_cache_after_acquiring_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    version = "8.5.3"
    cache_dir = tmp_path / "cache"
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_dir))
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)
    original_lock = sdk._sdk_install_lock

    @contextmanager
    def populate_while_waiting(requested_version: str):
        with original_lock(requested_version):
            _write_fake_sdk(cache_dir / requested_version, requested_version)
            yield

    monkeypatch.setattr(sdk, "_sdk_install_lock", populate_while_waiting)
    monkeypatch.setattr(
        sdk,
        "_download_archive",
        lambda *_args, **_kwargs: pytest.fail("download must not be attempted"),
    )

    discovered = sdk.get_or_install_sdk(version)

    assert discovered.root == cache_dir / version


def test_default_renpy_version_tracks_current_stable() -> None:
    assert sdk.DEFAULT_RENPY_VERSION == "8.5.3"


def test_script_version_declares_the_engine_for_a_source_project(tmp_path: Path) -> None:
    (tmp_path / "game").mkdir()
    assert sdk.bundled_engine_version(tmp_path) is None
    (tmp_path / "game" / "script_version.txt").write_text("(8, 5, 3)\n", encoding="utf-8")
    assert sdk.bundled_engine_version(tmp_path) == "8.5.3"
    for incomplete in ("not a version", "(8, 5, 3oops)", "(8, 5, 3", "(8, 5, 3) and more"):
        (tmp_path / "game" / "script_version.txt").write_text(incomplete, encoding="utf-8")
        assert sdk.bundled_engine_version(tmp_path) is None, incomplete
    (tmp_path / "game" / "script_version.txt").write_text("not a version", encoding="utf-8")
    assert sdk.bundled_engine_version(tmp_path) is None


def test_bundled_engine_wins_over_script_version(tmp_path: Path) -> None:
    (tmp_path / "game").mkdir()
    (tmp_path / "game" / "script_version.txt").write_text("(8, 5, 3)\n", encoding="utf-8")
    (tmp_path / "renpy").mkdir()
    (tmp_path / "renpy" / "vc_version.py").write_text("version = '8.1.2.23090503'\n", encoding="utf-8")
    assert sdk.bundled_engine_version(tmp_path) == "8.1.2"


def test_renforge_json_pin_wins_and_leaves_ren_py_files_alone(tmp_path: Path) -> None:
    (tmp_path / "game").mkdir()
    (tmp_path / "game" / "script_version.txt").write_text("(8, 1, 0)\n", encoding="utf-8")
    (tmp_path / "renforge.json").write_text('{"renpy_version": "8.5.3"}', encoding="utf-8")
    assert sdk.bundled_engine_version(tmp_path) == "8.5.3"
    (tmp_path / "renforge.json").write_text("not json", encoding="utf-8")
    assert sdk.bundled_engine_version(tmp_path) == "8.1.0"


def test_demo_game_pins_its_engine_without_script_version() -> None:
    demo = Path(__file__).resolve().parents[1] / "examples" / "demo_game"
    # script_version.txt would switch Ren'Py's developer mode off.
    assert not (demo / "game" / "script_version.txt").exists()
    assert sdk.bundled_engine_version(demo) == "8.5.3"


def _without_blocking(call, fifo: Path, seconds: float = 10.0):
    """``call()``'s result, or a test failure (not a hung run) when it blocks on *fifo*."""
    outcome: dict[str, object] = {}
    worker = threading.Thread(target=lambda: outcome.update(value=call()), daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        # Give the blocked open a writer so the thread ends, then fail.
        try:
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass
        pytest.fail(f"reading the version file {fifo.name} blocked")
    return outcome["value"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
def test_a_fifo_or_oversized_version_file_is_ignored_without_blocking(tmp_path: Path) -> None:
    (tmp_path / "game").mkdir()
    fifo = tmp_path / "renforge.json"
    os.mkfifo(fifo)  # opening it for reading would block
    (tmp_path / "game" / "script_version.txt").write_text("(8, 1, 0)\n", encoding="utf-8")
    assert _without_blocking(lambda: sdk.bundled_engine_version(tmp_path), fifo) == "8.1.0"

    (tmp_path / "renpy").mkdir()
    huge = "version = '8.4.1'\n" + "#" * (sdk._VERSION_FILE_MAX_BYTES + 1)
    (tmp_path / "renpy" / "vc_version.py").write_text(huge, encoding="utf-8")
    assert sdk.bundled_engine_version(tmp_path) == "8.1.0"


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        pytest.skip("symlinks are not available")


def test_a_version_file_that_is_a_link_is_ignored(tmp_path: Path) -> None:
    """A game folder is untrusted: a link at a version file is never read, wherever it points."""
    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    (project / "renpy").mkdir()
    outside_pin = tmp_path / "pin.json"
    outside_pin.write_text('{"renpy_version": "8.2.3"}', encoding="utf-8")
    outside_engine = tmp_path / "vc_version.py"
    outside_engine.write_text("version = '8.3.1'\n", encoding="utf-8")
    inside = project / "game" / "real_version.txt"
    inside.write_text("(8, 4, 0)\n", encoding="utf-8")
    _symlink(project / "renforge.json", outside_pin)
    _symlink(project / "renpy" / "vc_version.py", outside_engine)
    # Even a link to a file inside the project is not a version record.
    _symlink(project / "game" / "script_version.txt", inside)

    assert sdk.bundled_engine_version(project) is None


def test_a_linked_project_root_and_an_engine_folder_inside_it_are_read(tmp_path: Path) -> None:
    real = tmp_path / "real"
    (real / "game").mkdir(parents=True)
    (real / "engine").mkdir()
    (real / "engine" / "vc_version.py").write_text("version = '8.3.1'\n", encoding="utf-8")
    project = tmp_path / "project"
    _symlink(project, real)
    _symlink(real / "renpy", real / "engine")
    assert sdk.bundled_engine_version(project) == "8.3.1"

    # A renpy/ folder that leads out of the project is not followed.
    (real / "renpy").unlink()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "vc_version.py").write_text("version = '8.2.0'\n", encoding="utf-8")
    _symlink(real / "renpy", outside)
    assert sdk.bundled_engine_version(project) is None


def test_a_linked_lib_is_not_listed(tmp_path: Path) -> None:
    """lib/ picks a dual build's engine; a linked lib/ counts as no lib/ at all."""
    project = tmp_path / "project"
    (project / "renpy").mkdir(parents=True)
    (project / "renpy" / "__init__.py").write_text(
        "if PY2:\n    version_tuple = (7, 5, 3, vc_version)\nelse:\n    version_tuple = (8, 0, 3, vc_version)\n",
        encoding="utf-8",
    )
    without_lib = sdk._sdk_internal_version(project)
    runtimes = tmp_path / "runtimes"
    (runtimes / "py2-linux-x86_64").mkdir(parents=True)
    _symlink(project / "lib", runtimes)
    assert sdk._sdk_internal_version(project) == without_lib


def test_the_story_map_signature_never_lists_a_linked_lib(tmp_path: Path) -> None:
    from renforge.ui import graph

    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    outside = tmp_path / "outside"
    (outside / "py3-linux-x86_64").mkdir(parents=True)
    _symlink(project / "lib", outside)
    assert "py3-linux-x86_64" not in repr(graph._story_map_signature(project))


def test_a_version_file_that_is_not_utf8_is_ignored(tmp_path: Path) -> None:
    (tmp_path / "game").mkdir()
    (tmp_path / "renforge.json").write_bytes(b'{"renpy_version": "8.2.3"}\xff')
    assert sdk.bundled_engine_version(tmp_path) is None


def test_a_download_of_another_minor_is_not_published_under_the_recorded_version(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A mirror that serves 8.5.3 for a game recording 8.1.2 must not fill the 8.1.2 cache slot."""
    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    (project / "renforge.json").write_text('{"renpy_version": "8.1.2"}', encoding="utf-8")
    cache_dir = tmp_path / "cache"
    archive_path = _write_fake_sdk_archive(tmp_path, "8.5.3")
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cache_dir))
    monkeypatch.setenv(sdk.RENPY_SDK_ARCHIVE_URL_ENV, archive_path.as_uri())
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)

    with pytest.raises(ValueError, match="incompatible"):
        sdk.get_or_install_sdk("stable", project_root=project)
    assert not (cache_dir / "8.1.2").exists()


def test_renpy_sdk_home_wins_whatever_the_game_records(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """RENPY_SDK_HOME is the user's explicit choice: the same-minor rule never overrides it, and it is used
    even when the project ships an SDK of the recorded minor."""
    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    (project / "renforge.json").write_text('{"renpy_version": "8.1.2"}', encoding="utf-8")
    local = _write_fake_sdk(project / "renpy-sdk", "8.1.2.23090503")
    home_sdk = _write_fake_sdk(tmp_path / "my-sdk", "8.5.3.26051504")
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.setattr(sdk, "_download_archive", lambda *_a, **_k: pytest.fail("download must not be attempted"))
    monkeypatch.setenv(sdk.RENPY_SDK_STABLE_ENV, "8.5.3")

    monkeypatch.setenv(sdk.RENPY_SDK_ENV, str(home_sdk))
    # With no project at all, and for a game that records another minor.
    assert sdk.get_or_install_sdk("stable").root == home_sdk
    assert sdk.get_or_install_sdk("stable", project_root=project).root == home_sdk
    # Without a compatible override, the project's own SDK of the recorded minor is still found.
    monkeypatch.setenv(sdk.RENPY_SDK_ENV, str(_write_fake_sdk(tmp_path / "old-sdk", "7.4.11.2266")))
    assert sdk.get_or_install_sdk("stable", project_root=project).root == local.resolve()
    monkeypatch.delenv(sdk.RENPY_SDK_ENV)
    assert sdk.get_or_install_sdk("stable", project_root=project).root == local.resolve()


def _pre_8_project(root: Path) -> Path:
    """A shipped Ren'Py 7 game: its engine records 7.4.11."""
    (root / "game").mkdir(parents=True)
    (root / "game" / "script.rpy").write_text('label start:\n    "Hello."\n    return\n', encoding="utf-8")
    (root / "renpy").mkdir()
    (root / "renpy" / "vc_version.py").write_text("version = '7.4.11.2266'\n", encoding="utf-8")
    return root


@pytest.mark.parametrize("command", ["lint", "translation_stats", "generate_translations", "export_dialogue",
                                     "web_build", "distribute"])
def test_one_shot_commands_refuse_a_pre_8_game_before_resolving_an_sdk(
    monkeypatch, tmp_path: Path, command: str
) -> None:
    """As for a launch: nothing is downloaded and Ren'Py never runs on a game older than 8.0."""
    from renforge import lint
    from renforge.tools import project_ops

    project = _pre_8_project(tmp_path / "game7")
    for module in (sdk, project_ops):
        monkeypatch.setattr(module, "get_or_install_sdk",
                            lambda *_a, **_k: pytest.fail("must not resolve an SDK below 8.0"))
    calls = {
        "lint": lambda: lint.run_lint(project),
        "translation_stats": lambda: project_ops.translation_stats(str(project), "french"),
        "generate_translations": lambda: project_ops.generate_translations(str(project), "french"),
        "export_dialogue": lambda: project_ops.export_dialogue(str(project)),
        "web_build": lambda: project_ops.web_build(str(project)),
        "distribute": lambda: project_ops.distribute(str(project)),
    }

    result = calls[command]()

    assert result["ok"] is False
    assert result["code"] == "UNSUPPORTED_RENPY_VERSION"
    assert result["details"]["detected_version"].startswith("7.4.11")


def test_the_story_map_of_a_pre_8_game_skips_the_native_dump(monkeypatch, tmp_path: Path) -> None:
    """The map is built from the scan alone; no SDK is resolved or run for a game older than 8.0."""
    from renforge.ui import graph

    project = _pre_8_project(tmp_path / "game7")
    monkeypatch.setattr(sdk, "get_or_install_sdk", lambda *_a, **_k: pytest.fail("must not resolve an SDK"))
    monkeypatch.setattr(graph, "run_native_dump", lambda *_a, **_k: pytest.fail("must not run Ren'Py"))

    story_map = graph.build_story_map(str(project))

    assert story_map["ok"] is True
    assert [node["label"] for node in story_map["nodes"]] == ["start"]


def test_a_corrected_pin_rebuilds_a_story_map_cached_without_the_dump(monkeypatch, tmp_path: Path) -> None:
    """A refused engine caches the scan-only map; fixing renforge.json must retry the dump, not reuse it."""
    from renforge.ui import graph

    project = _pre_8_project(tmp_path / "pinned")
    monkeypatch.setattr(graph, "_STORY_MAP_CACHE", {})
    resolved: list[Path] = []

    def resolve(*_args, **kwargs):
        resolved.append(kwargs["project_root"])
        raise RuntimeError("no SDK in this test")

    monkeypatch.setattr(sdk, "get_or_install_sdk", resolve)
    assert graph.build_story_map(str(project))["ok"] is True
    assert graph.build_story_map(str(project))["ok"] is True
    assert resolved == []  # refused, then served from the cache

    (project / "renforge.json").write_text('{"renpy_version": "8.5.3"}', encoding="utf-8")
    assert graph.build_story_map(str(project))["ok"] is True
    assert len(resolved) == 1


def test_a_runtime_added_to_a_dual_build_rebuilds_a_story_map_cached_without_the_dump(
    monkeypatch, tmp_path: Path
) -> None:
    """lib/ picks a dual build's engine: adding a Python 3 runtime turns 7.4 into 8.0, so the cache must retry."""
    from renforge.ui import graph

    project = tmp_path / "dual"
    (project / "game").mkdir(parents=True)
    (project / "game" / "script.rpy").write_text('label start:\n    return\n', encoding="utf-8")
    (project / "renpy").mkdir()
    (project / "renpy" / "__init__.py").write_text(
        "if PY2:\n    version_tuple = (7, 4, 11, 2266)\nelse:\n    version_tuple = (8, 0, 3, 22090809)\n",
        encoding="utf-8")
    (project / "lib" / "python2.7").mkdir(parents=True)
    (project / "lib" / "linux-x86_64").mkdir()
    monkeypatch.setattr(graph, "_STORY_MAP_CACHE", {})
    resolved: list[Path] = []

    def resolve(*_args, **kwargs):
        resolved.append(kwargs["project_root"])
        raise RuntimeError("no SDK in this test")

    monkeypatch.setattr(sdk, "get_or_install_sdk", resolve)
    assert graph.build_story_map(str(project))["ok"] is True
    assert graph.build_story_map(str(project))["ok"] is True
    assert resolved == []  # 7.4 is refused, then served from the cache

    (project / "lib" / "python3.9").mkdir()
    assert graph.build_story_map(str(project))["ok"] is True
    assert len(resolved) == 1


@pytest.mark.parametrize(
    "payload",
    ["[" * 100_000, '{"a": ' * 50_000, '{"renpy_version": ' + "[" * 900 + "]" * 900 + "}"],
    ids=["deep-list", "deep-object", "nested-pin"],
)
def test_a_hostile_renforge_json_never_escapes_as_a_raw_exception(monkeypatch, tmp_path: Path, payload: str) -> None:
    """Deep nesting is unparseable (it pins nothing) or a malformed pin; launch, lint, translations,
    validate and the story map answer with a result, never a RecursionError."""
    from renforge import lint
    from renforge.launch_env import LaunchError
    from renforge.tools import live, project_ops, validate
    from renforge.ui import graph

    (tmp_path / "game").mkdir()
    (tmp_path / "game" / "script.rpy").write_text("label start:\n    return\n", encoding="utf-8")
    (tmp_path / "renforge.json").write_text(payload, encoding="utf-8")

    class ReachedSdk(Exception):
        """Selection got past the version check; validate lets SDK errors through as it always has."""

    def no_sdk(*_args, **_kwargs):
        raise ReachedSdk

    for module in (sdk, live, project_ops):
        monkeypatch.setattr(module, "get_or_install_sdk", no_sdk)
    monkeypatch.setattr(graph, "_STORY_MAP_CACHE", {})

    try:
        recorded = sdk.bundled_engine_version(tmp_path)
    except ValueError:
        with pytest.raises(LaunchError) as excinfo:
            sdk.require_supported_runtime("stable", project_root=tmp_path)
        assert excinfo.value.code == "INVALID_RENPY_VERSION"
    else:
        assert recorded is None
    for call in (
        lambda: live.launch_game(str(tmp_path)),
        lambda: lint.run_lint(tmp_path),
        lambda: project_ops.translation_stats(str(tmp_path), "french"),
        lambda: validate.validate_project(str(tmp_path)),
        lambda: graph.build_story_map(str(tmp_path)),
    ):
        try:
            result = call()
        except ReachedSdk:
            continue
        assert isinstance(result, dict)
        assert "RecursionError" not in repr(result)


_LAX_VERSIONS = ["８.3.7", "08.3.7", "8.03.7", " 8.3.7 ", "8.3.7\n", "8.12345.0", "8.3", "8.3.7.1"]


@pytest.mark.parametrize("bad", _LAX_VERSIONS)
def test_a_pin_or_selector_outside_the_strict_grammar_is_invalid(tmp_path: Path, bad: str) -> None:
    """ASCII digits, three dotted components of at most four digits, no leading zeros."""
    import json

    from renforge.launch_env import LaunchError

    (tmp_path / "game").mkdir()
    (tmp_path / "renforge.json").write_text(json.dumps({"renpy_version": bad}), encoding="utf-8")
    with pytest.raises(ValueError):
        sdk.bundled_engine_version(tmp_path)
    (tmp_path / "renforge.json").unlink()
    if bad != "8.3.7.1":  # an explicit selector may carry a build suffix
        with pytest.raises(LaunchError) as excinfo:
            sdk.require_supported_runtime(bad, project_root=tmp_path)
        assert excinfo.value.code == "INVALID_RENPY_VERSION"


@pytest.mark.parametrize(
    ("vc_line", "script_version"),
    [("version = '٨.1.2'", "(８, 1, 0)"), ("version = '08.1.2'", "(08, 1, 0)"),
     ("version = '8.123456.2'", "(8, 99999999, 0)")],
)
def test_engine_files_outside_the_strict_grammar_record_nothing(tmp_path: Path, vc_line: str, script_version: str) -> None:
    (tmp_path / "game").mkdir()
    (tmp_path / "renpy").mkdir()
    (tmp_path / "renpy" / "vc_version.py").write_text(vc_line + "\n", encoding="utf-8")
    (tmp_path / "game" / "script_version.txt").write_text(script_version + "\n", encoding="utf-8")
    assert sdk.bundled_engine_version(tmp_path) is None


def test_the_engine_record_is_read_once_and_the_floor_check_and_selection_agree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    (project / "renforge.json").write_text('{"renpy_version": "8.1.2"}', encoding="utf-8")
    cached = _write_fake_sdk(tmp_path / "cache" / "8.1.2", "8.1.2.23090503")
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(cached.parent))
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)
    monkeypatch.setattr(sdk, "_download_archive", lambda *_a, **_k: pytest.fail("download must not be attempted"))
    reads: list[Path] = []
    real = sdk.bundled_engine_version
    monkeypatch.setattr(sdk, "bundled_engine_version", lambda root: reads.append(root) or real(root))

    engine = sdk.require_supported_runtime("stable", project_root=project)
    # Rewritten after the floor check: the selection still uses what was checked.
    (project / "renforge.json").write_text('{"renpy_version": "7.4.11"}', encoding="utf-8")
    assert sdk.get_or_install_sdk("stable", project_root=project, engine=engine).root == cached
    assert len(reads) == 1


@pytest.mark.parametrize("entry", ["launch", "autopilot", "lint", "translation_stats", "validate", "story_map"])
def test_every_entry_point_selects_the_sdk_from_the_record_it_checked(monkeypatch, tmp_path: Path, entry: str) -> None:
    from renforge import lint
    from renforge.tools import live, project_ops, validate
    from renforge.ui import graph

    (tmp_path / "game").mkdir()
    (tmp_path / "game" / "script.rpy").write_text("label start:\n    return\n", encoding="utf-8")
    (tmp_path / "renforge.json").write_text('{"renpy_version": "8.1.2"}', encoding="utf-8")
    seen: list[object] = []

    class Stop(Exception):
        pass

    def capture(*_args, **kwargs):
        seen.append(kwargs.get("engine"))
        raise Stop

    for module in (sdk, live, project_ops):
        monkeypatch.setattr(module, "get_or_install_sdk", capture)
    monkeypatch.setattr(graph, "_STORY_MAP_CACHE", {})
    calls = {
        "launch": lambda: live.launch_game(str(tmp_path)),
        "autopilot": lambda: live.run_autopilot(str(tmp_path)),
        "lint": lambda: lint.run_lint(tmp_path),
        "translation_stats": lambda: project_ops.translation_stats(str(tmp_path), "french"),
        "validate": lambda: validate.validate_project(str(tmp_path)),
        "story_map": lambda: graph.build_story_map(str(tmp_path)),
    }
    try:
        calls[entry]()
    except Stop:
        pass
    assert [getattr(engine, "version", None) for engine in seen] == ["8.1.2"]


def _dual_build_without_lib(root: Path) -> Path:
    (root / "game").mkdir(parents=True)
    (root / "renpy").mkdir()
    (root / "renpy" / "vc_version.py").write_text("vc_version = 22090809\n", encoding="utf-8")
    (root / "renpy" / "__init__.py").write_text(
        "if PY2:\n    version_tuple = (7, 5, 3, vc_version)\nelse:\n    version_tuple = (8, 0, 3, vc_version)\n",
        encoding="utf-8",
    )
    return root


def test_a_dual_build_without_lib_is_read_from_its_compiled_engine(tmp_path: Path) -> None:
    """Without lib/ (a macOS bundle's autorun folder, a partial copy), the compiled engine
    files tell the lines apart: Python 2 builds ship renpy/*.pyo, Python 3 builds
    renpy/__pycache__/."""
    from renforge.launch_env import LaunchError

    python2 = _dual_build_without_lib(tmp_path / "python2")
    (python2 / "renpy" / "__init__.pyo").write_bytes(b"\x03\xf3\r\n")
    assert sdk.bundled_engine_version(python2) == "7.5.3"
    with pytest.raises(LaunchError) as excinfo:
        sdk.require_supported_runtime("stable", project_root=python2)
    assert excinfo.value.code == "UNSUPPORTED_RENPY_VERSION"

    python3 = _dual_build_without_lib(tmp_path / "python3")
    (python3 / "renpy" / "__pycache__").mkdir()
    (python3 / "renpy" / "__pycache__" / "__init__.cpython-39.pyc").write_bytes(b"a\r\r\n")
    assert sdk.bundled_engine_version(python3) == "8.0.3"

    # No evidence either way: never refuse what may be a genuine 8.0 game.
    assert sdk.bundled_engine_version(_dual_build_without_lib(tmp_path / "bare")) == "8.0.3"


def test_a_local_disk_error_is_not_reported_as_a_failed_download(monkeypatch, tmp_path: Path) -> None:
    import errno

    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    (project / "renforge.json").write_text('{"renpy_version": "8.1.2"}', encoding="utf-8")
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)

    def disk_full(_url, _destination):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(sdk, "_download_archive", disk_full)
    with pytest.raises(OSError) as excinfo:
        sdk.get_or_install_sdk("stable", project_root=project)
    assert excinfo.value.errno == errno.ENOSPC
    assert not isinstance(excinfo.value, ValueError)


def test_a_replaced_engine_file_with_the_same_size_and_time_rebuilds_the_story_map(tmp_path: Path) -> None:
    """The engine files are keyed by identity too, as game scripts are."""
    from renforge.ui import graph

    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    pin = project / "renforge.json"
    pin.write_text('{"renpy_version": "8.1.0"}', encoding="utf-8")
    before = graph._story_map_signature(project)
    stats = pin.stat()
    replacement = project / "replacement.json"
    replacement.write_text('{"renpy_version": "8.2.0"}', encoding="utf-8")
    os.utime(replacement, ns=(stats.st_atime_ns, stats.st_mtime_ns))
    keep = project / "old.json"
    os.replace(pin, keep)  # keep the old inode alive so it cannot be reused
    os.replace(replacement, pin)
    assert graph._story_map_signature(project) != before


def test_the_story_map_signature_keeps_only_the_runtime_decision_from_lib(tmp_path: Path) -> None:
    from renforge.ui import graph

    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    for index in range(300):
        (project / "lib" / f"runtime-{index:03}").mkdir(parents=True)
    signature = graph._story_map_signature(project)
    assert "runtime-" not in repr(signature)
    (project / "lib" / "py3-linux-x86_64").mkdir()
    assert graph._story_map_signature(project) != signature


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher selection")
def test_an_sdk_root_laid_out_with_links_is_still_recognised(monkeypatch, tmp_path: Path) -> None:
    """An SDK is code RenForge runs anyway: stow or Nix-style links in it are followed, as before;
    only project folders get the no-follow rule."""
    package = tmp_path / "pkg"
    (package / "renpy").mkdir(parents=True)
    (package / "renpy" / "vc_version.py").write_text("version = '8.3.7.25031702'\n", encoding="utf-8")

    def sdk_root(name: str) -> Path:
        root = tmp_path / name
        root.mkdir()
        (root / "renpy.sh").write_text("#!/bin/sh\n")
        (root / "renpy.sh").chmod(0o755)
        return root

    linked_folder = sdk_root("stow")
    _symlink(linked_folder / "renpy", package / "renpy")
    linked_file = sdk_root("leaf")
    (linked_file / "renpy").mkdir()
    _symlink(linked_file / "renpy" / "vc_version.py", package / "renpy" / "vc_version.py")
    linked_inside = sdk_root("leaf-inside")
    (linked_inside / "renpy").mkdir()
    (linked_inside / "v.py").write_text("version = '8.3.7.25031702'\n", encoding="utf-8")
    (linked_inside / "renpy" / "vc_version.py").symlink_to("../v.py")
    for root in (linked_folder, linked_file, linked_inside):
        assert sdk._validated_sdk_version(root, "8.3.7") == "8.3.7.25031702", root.name

    monkeypatch.setenv(sdk.RENPY_SDK_ENV, str(linked_folder))
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.setattr(sdk, "_download_archive", lambda *_a, **_k: pytest.fail("download must not be attempted"))
    assert sdk.get_or_install_sdk("8.3.7").root == linked_folder.resolve()


def test_error_details_never_echo_control_characters(tmp_path: Path) -> None:
    import json

    from renforge.launch_env import LaunchError

    (tmp_path / "game").mkdir()
    hostile = "8.3\u001b[2J\n" + "x" * 200
    (tmp_path / "renforge.json").write_text(json.dumps({"renpy_version": hostile}), encoding="utf-8")
    with pytest.raises(LaunchError) as excinfo:
        sdk.require_supported_runtime("stable", project_root=tmp_path)
    assert excinfo.value.details["value"].startswith("8.3\\x1b[2J\\n")
    (tmp_path / "renforge.json").unlink()
    with pytest.raises(LaunchError) as excinfo:
        sdk.require_supported_runtime("8.5\r\u0007", project_root=tmp_path)
    for key in ("version", "value"):
        text = excinfo.value.details[key]
        assert len(text) <= 80
        assert not any(ord(char) < 32 or ord(char) == 127 for char in text), (key, text)
    assert not any(ord(char) < 32 for char in excinfo.value.message)


@pytest.mark.parametrize("error", ["not_served", "unreachable", "incomplete", "ssl"])
def test_a_failed_download_of_the_recorded_engine_says_how_to_choose_another(
    monkeypatch, tmp_path: Path, error: str
) -> None:
    """Connecting or reading the body, any network failure names the release and the ways to pick another."""
    import http.client
    import ssl
    from urllib.error import HTTPError, URLError

    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    (project / "renforge.json").write_text('{"renpy_version": "8.1.2"}', encoding="utf-8")
    monkeypatch.setenv(sdk.RENPY_SDK_CACHE_ENV, str(tmp_path / "cache"))
    monkeypatch.delenv(sdk.RENPY_SDK_ENV, raising=False)
    failures = {
        "not_served": lambda url: HTTPError(url, 404, "Not Found", None, None),
        "unreachable": lambda _url: URLError("Name or service not known"),
        "incomplete": lambda _url: http.client.IncompleteRead(b"partial", 100),
        "ssl": lambda _url: ssl.SSLError("decryption failed or bad record mac"),
    }

    def broken(url, _destination):
        raise failures[error](url)

    monkeypatch.setattr(sdk, "_download_archive", broken)
    with pytest.raises(ValueError, match=r"Could not download Ren'Py 8\.1\.2.*renforge\.json"):
        sdk.get_or_install_sdk("stable", project_root=project)
