"""Unit tests for tools/dev.py's release tooling: the musl toolchain fetch,
the musl Conan home, verify-static and release-bundle.

`tools/` is not a package (no `__init__.py`), so the module is loaded
directly from its file path.
"""

from __future__ import annotations

import hashlib
import http.client
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
from collections.abc import Callable, Sequence
from pathlib import Path, PurePath, PureWindowsPath
from types import ModuleType
from typing import Any

import pytest
import yaml

_SPEC = importlib.util.spec_from_file_location(
    "dev", Path(__file__).resolve().parent.parent / "tools" / "dev.py"
)
assert _SPEC is not None and _SPEC.loader is not None
dev: ModuleType = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(dev)


def _no_network(*_args: Any, **_kwargs: Any) -> None:
    raise AssertionError("no network access expected")


@pytest.fixture(autouse=True)
def _hermetic_cache(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every test gets its own empty cache root and no network but file://.

    A regression that reaches a real fetch (a stub that no longer matches the
    name it replaces) then fails the test instead of downloading a toolchain
    into the developer's or a CI runner's cache.
    """
    monkeypatch.setenv("TAZ_CACHE_DIR", str(tmp_path_factory.mktemp("cache")))
    real_urlopen = dev.urllib.request.urlopen

    def file_only(url: Any, *args: Any, **kwargs: Any) -> Any:
        target = url if isinstance(url, str) else url.full_url
        if not target.startswith("file:"):
            raise AssertionError(f"no network access expected: {target}")
        return real_urlopen(url, *args, **kwargs)

    monkeypatch.setattr(dev.urllib.request, "urlopen", file_only)


# --- cache root precedence ---------------------------------------------------


def test_cache_root_prefers_taz_cache_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit = tmp_path / "explicit"
    monkeypatch.setenv("TAZ_CACHE_DIR", str(explicit))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert dev.cache_root() == explicit
    assert explicit.is_dir()


def test_cache_root_falls_back_to_xdg_cache_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TAZ_CACHE_DIR", raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert dev.cache_root() == tmp_path / "xdg" / "taz"


def test_cache_root_falls_back_to_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TAZ_CACHE_DIR", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setattr(dev.Path, "home", lambda: tmp_path)
    assert dev.cache_root() == tmp_path / ".cache" / "taz"


# --- valid install present -> no network -------------------------------------


def _x86_64_toolchain() -> Any:
    return dev.MUSL_TOOLCHAINS[dev.DEFAULT_MUSL_ARCH]


def _patch_x86_64_toolchain(monkeypatch: pytest.MonkeyPatch, **changes: str) -> Any:
    """Replace the x86_64 table entry with one carrying `changes` applied."""
    patched = _x86_64_toolchain()._replace(**changes)
    monkeypatch.setitem(dev.MUSL_TOOLCHAINS, dev.DEFAULT_MUSL_ARCH, patched)
    return patched


def test_ensure_musl_toolchain_fast_path_needs_no_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    toolchain = _x86_64_toolchain()
    directory = tmp_path / "toolchain"
    (directory / "bin").mkdir(parents=True)
    (directory / toolchain.probe).write_text("#!/bin/sh\n")
    (directory / ".taz-sha256").write_text(toolchain.sha256)

    monkeypatch.setattr(dev, "toolchain_dir", lambda toolchain: directory)
    monkeypatch.setattr(dev.urllib.request, "urlopen", _no_network)

    assert dev.ensure_musl_toolchain() == directory


def test_ensure_musl_toolchain_stale_stamp_is_not_valid(tmp_path: Path) -> None:
    toolchain = _x86_64_toolchain()
    directory = tmp_path / "toolchain"
    (directory / "bin").mkdir(parents=True)
    (directory / toolchain.probe).write_text("#!/bin/sh\n")
    (directory / ".taz-sha256").write_text("stale")

    assert dev._musl_toolchain_valid(directory) is False


# --- download ----------------------------------------------------------------


def _make_tarball(path: Path, payload: bytes) -> None:
    with tarfile.open(path, "w:xz") as tar:
        info = tarfile.TarInfo("README")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))


def test_download_musl_toolchain_hash_mismatch_installs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tarball = tmp_path / "src" / "fake.tar.xz"
    tarball.parent.mkdir()
    _make_tarball(tarball, b"not the real toolchain")

    wrong_sha = "0" * 64
    _patch_x86_64_toolchain(
        monkeypatch, url=tarball.resolve().as_uri(), sha256=wrong_sha
    )

    directory = tmp_path / "install" / "toolchain"

    with pytest.raises(SystemExit) as exc_info:
        dev._download_musl_toolchain(directory)

    message = str(exc_info.value)
    assert wrong_sha in message
    assert hashlib.sha256(tarball.read_bytes()).hexdigest() in message
    assert not directory.exists()
    assert list(directory.parent.iterdir()) == []


def _make_toolchain_tarball(path: Path, toolchain: Any) -> bytes:
    """A tarball shaped like Bootlin's: one top-level directory holding
    bin/<prefix>-gcc and relocate-sdk.sh. Returns its bytes."""
    top = toolchain.name
    with tarfile.open(path, "w:xz") as tar:
        names = (f"{top}/{toolchain.probe}", f"{top}/relocate-sdk.sh")
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = 0
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(b""))
    return path.read_bytes()


def test_download_musl_toolchain_installs_relocates_and_stamps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tarball = tmp_path / "src" / "toolchain.tar.xz"
    tarball.parent.mkdir()
    data = _make_toolchain_tarball(tarball, _x86_64_toolchain())
    toolchain = _patch_x86_64_toolchain(
        monkeypatch,
        url=tarball.resolve().as_uri(),
        sha256=hashlib.sha256(data).hexdigest(),
    )
    relocations: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        relocations.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(dev.subprocess, "run", fake_run)
    directory = tmp_path / "install" / toolchain.name

    dev._download_musl_toolchain(directory, quiet=True)

    assert dev._musl_toolchain_valid(directory)
    # The single top-level directory is flattened into `directory`, and the
    # SDK is told its final location before it is moved there.
    assert (directory / "relocate-sdk.sh").is_file()
    assert len(relocations) == 1
    assert Path(relocations[0][0]).name == "relocate-sdk.sh"
    assert relocations[0][1:] == [str(directory)]
    # Nothing else is left next to it: no .part file, no temp directory.
    assert list(directory.parent.iterdir()) == [directory]


def test_download_musl_toolchain_keeps_a_concurrently_installed_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tarball = tmp_path / "src" / "toolchain.tar.xz"
    tarball.parent.mkdir()
    data = _make_toolchain_tarball(tarball, _x86_64_toolchain())
    toolchain = _patch_x86_64_toolchain(
        monkeypatch,
        url=tarball.resolve().as_uri(),
        sha256=hashlib.sha256(data).hexdigest(),
    )
    monkeypatch.setattr(
        dev.subprocess,
        "run",
        lambda cmd, **_kwargs: subprocess.CompletedProcess(
            cmd, 0, stdout="", stderr=""
        ),
    )
    directory = tmp_path / "install" / toolchain.name
    (directory / "bin").mkdir(parents=True)
    (directory / toolchain.probe).write_text("")
    (directory / ".taz-sha256").write_text(toolchain.sha256)
    marker = directory / "in-use"
    marker.write_text("")

    dev._download_musl_toolchain(directory, quiet=True)

    assert marker.exists()
    assert list(directory.parent.iterdir()) == [directory]


# --- --print-key format ------------------------------------------------------


def test_musl_toolchain_print_key_format(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_sha = "ab" * 32
    _patch_x86_64_toolchain(monkeypatch, sha256=fake_sha)
    monkeypatch.setattr(dev.urllib.request, "urlopen", _no_network)

    dev.cmd_musl_toolchain(print_only=False, print_key=True)

    assert capsys.readouterr().out.strip() == f"musl-toolchain-{fake_sha}"


# --- mingw toolchain ---------------------------------------------------------


def _patch_mingw_toolchain(monkeypatch: pytest.MonkeyPatch, **changes: str) -> Any:
    patched = dev.MINGW_TOOLCHAIN._replace(**changes)
    monkeypatch.setattr(dev, "MINGW_TOOLCHAIN", patched)
    return patched


def test_mingw_toolchain_pin_is_the_operators_release() -> None:
    toolchain = dev.MINGW_TOOLCHAIN
    assert toolchain.name == "llvm-mingw-20261020-msvcrt-ubuntu-22.04-x86_64"
    assert toolchain.url == (
        "https://github.com/mstorsjo/llvm-mingw/releases/download/20261020/"
        f"{toolchain.name}.tar.xz"
    )
    assert toolchain.sha256 == (
        "ceb8c5acc6f76e143f9c714772d2fa677027802561ce68c396e8dc990a80f0b6"
    )
    assert toolchain.probe == "bin/x86_64-w64-mingw32-clang"


def test_musl_toolchain_probes_are_the_gcc_executables() -> None:
    assert dev.MUSL_TOOLCHAINS["i686"].probe == "bin/i686-linux-gcc"
    assert dev.MUSL_TOOLCHAINS["aarch64"].probe == "bin/aarch64-linux-gcc"


def test_ensure_mingw_toolchain_fast_path_needs_no_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAZ_CACHE_DIR", str(tmp_path))
    toolchain = dev.MINGW_TOOLCHAIN
    directory = tmp_path / "toolchains" / toolchain.name
    (directory / "bin").mkdir(parents=True)
    (directory / toolchain.probe).write_text("")
    (directory / ".taz-sha256").write_text(toolchain.sha256)
    monkeypatch.setattr(dev.urllib.request, "urlopen", _no_network)
    monkeypatch.setattr(dev, "mingw_host_error", lambda: None)

    assert dev.mingw_toolchain_dir() == directory
    assert dev.ensure_mingw_toolchain() == directory


@pytest.mark.parametrize(
    ("is_windows", "platform_name", "machine", "ok"),
    [
        (False, "linux", "x86_64", True),
        (True, "win32", "AMD64", False),
        (False, "linux", "aarch64", False),
        (False, "darwin", "x86_64", False),
    ],
)
def test_mingw_host_error_allows_x86_64_linux_only(
    monkeypatch: pytest.MonkeyPatch,
    is_windows: bool,
    platform_name: str,
    machine: str,
    ok: bool,
) -> None:
    monkeypatch.setattr(dev, "IS_WINDOWS", is_windows)
    monkeypatch.setattr(dev.sys, "platform", platform_name)
    monkeypatch.setattr(dev.platform, "machine", lambda: machine)
    assert (dev.mingw_host_error() is None) is ok


def test_ensure_mingw_toolchain_refuses_before_fetching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dev, "mingw_host_error", lambda: "error: not here")

    def no_fetch(*_a: Any, **_k: Any) -> None:
        raise AssertionError("no fetch expected")

    monkeypatch.setattr(dev, "ensure_toolchain", no_fetch)
    with pytest.raises(SystemExit, match="not here"):
        dev.ensure_mingw_toolchain()


def test_mingw_toolchain_stale_stamp_is_not_valid(tmp_path: Path) -> None:
    toolchain = dev.MINGW_TOOLCHAIN
    (tmp_path / "bin").mkdir()
    (tmp_path / toolchain.probe).write_text("")
    (tmp_path / ".taz-sha256").write_text("stale")
    assert dev._toolchain_valid(tmp_path, toolchain) is False


def test_toolchain_without_its_probe_is_not_valid(tmp_path: Path) -> None:
    toolchain = dev.MINGW_TOOLCHAIN
    (tmp_path / "bin").mkdir()
    (tmp_path / ".taz-sha256").write_text(toolchain.sha256)
    assert dev._toolchain_valid(tmp_path, toolchain) is False
    (tmp_path / toolchain.probe).write_text("")
    assert dev._toolchain_valid(tmp_path, toolchain) is True


def test_download_mingw_toolchain_hash_mismatch_installs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tarball = tmp_path / "src" / "fake.tar.xz"
    tarball.parent.mkdir()
    _make_tarball(tarball, b"not the real toolchain")
    wrong_sha = "0" * 64
    toolchain = _patch_mingw_toolchain(
        monkeypatch, url=tarball.resolve().as_uri(), sha256=wrong_sha
    )
    directory = tmp_path / "install" / toolchain.name

    with pytest.raises(SystemExit, match=wrong_sha):
        dev._download_toolchain(directory, toolchain)

    assert list(directory.parent.iterdir()) == []


def test_download_mingw_toolchain_installs_and_stamps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tarball = tmp_path / "src" / "toolchain.tar.xz"
    tarball.parent.mkdir()
    # llvm-mingw ships no relocate-sdk.sh: one top-level directory, bin/ inside.
    with tarfile.open(tarball, "w:xz") as tar:
        info = tarfile.TarInfo(
            f"{dev.MINGW_TOOLCHAIN.name}/{dev.MINGW_TOOLCHAIN.probe}"
        )
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(b""))
    toolchain = _patch_mingw_toolchain(
        monkeypatch,
        url=tarball.resolve().as_uri(),
        sha256=hashlib.sha256(tarball.read_bytes()).hexdigest(),
    )
    directory = tmp_path / "install" / toolchain.name

    dev._download_toolchain(directory, toolchain, quiet=True)

    assert dev._toolchain_valid(directory, toolchain)
    assert (directory / toolchain.probe).is_file()
    assert list(directory.parent.iterdir()) == [directory]


def _symlink_tarball(path: Path, link_name: str, target: str) -> None:
    """A toolchain tarball like llvm-mingw's: the probe is a relative symlink
    to clang-target-wrapper.sh, plus one more symlink `link_name`."""
    top = dev.MINGW_TOOLCHAIN.name
    with tarfile.open(path, "w:xz") as tar:
        wrapper = tarfile.TarInfo(f"{top}/bin/clang-target-wrapper.sh")
        wrapper.mode = 0o755
        tar.addfile(wrapper, io.BytesIO(b""))
        for name, linkname in (
            (dev.MINGW_TOOLCHAIN.probe, "clang-target-wrapper.sh"),
            (link_name, target),
        ):
            link = tarfile.TarInfo(f"{top}/{name}")
            link.type = tarfile.SYMTYPE
            link.linkname = linkname
            tar.addfile(link)


def test_download_toolchain_keeps_an_in_tree_symlink_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tarball = tmp_path / "src" / "toolchain.tar.xz"
    tarball.parent.mkdir()
    _symlink_tarball(tarball, "bin/clang", "clang-target-wrapper.sh")
    toolchain = _patch_mingw_toolchain(
        monkeypatch,
        url=tarball.resolve().as_uri(),
        sha256=hashlib.sha256(tarball.read_bytes()).hexdigest(),
    )
    directory = tmp_path / "install" / toolchain.name

    dev._download_toolchain(directory, toolchain, quiet=True)

    # A symlink, or a copy where the host cannot make symlinks (Windows).
    assert (directory / toolchain.probe).exists()
    assert dev._toolchain_valid(directory, toolchain)


def test_download_toolchain_refuses_a_symlink_out_of_the_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tarball = tmp_path / "src" / "toolchain.tar.xz"
    tarball.parent.mkdir()
    _symlink_tarball(tarball, "bin/escape", "../../../../outside")
    toolchain = _patch_mingw_toolchain(
        monkeypatch,
        url=tarball.resolve().as_uri(),
        sha256=hashlib.sha256(tarball.read_bytes()).hexdigest(),
    )
    directory = tmp_path / "install" / toolchain.name

    with pytest.raises(tarfile.FilterError):
        dev._download_toolchain(directory, toolchain, quiet=True)

    assert list(directory.parent.iterdir()) == []


def test_mingw_toolchain_print_key_format(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_sha = "cd" * 32
    _patch_mingw_toolchain(monkeypatch, sha256=fake_sha)
    monkeypatch.setattr(dev.urllib.request, "urlopen", _no_network)

    dev.cmd_mingw_toolchain(print_only=False, print_key=True)

    assert capsys.readouterr().out.strip() == f"mingw-toolchain-{fake_sha}"


# --- host profile chains unchanged except for musl ---------------------------


def test_host_profiles_for_existing_presets_unchanged() -> None:
    profiles_dir = dev.PROFILES_DIR
    assert dev.host_profiles_for("linux-release") == [
        "default",
        str(profiles_dir / "linux-static"),
    ]
    assert dev.host_profiles_for("linux-debug") == [
        "default",
        str(profiles_dir / "linux-static"),
    ]
    assert dev.host_profiles_for("linux-clang-debug") == [
        "clang",
        str(profiles_dir / "linux-static"),
        str(profiles_dir / "linux-clang"),
    ]
    assert dev.host_profiles_for("linux-fuzz") == [
        "clang",
        str(profiles_dir / "linux-static"),
        str(profiles_dir / "linux-clang"),
    ]
    assert dev.host_profiles_for("windows-debug") == [
        "default",
        str(profiles_dir / "windows-static"),
    ]
    assert dev.host_profiles_for("windows-release") == [
        "default",
        str(profiles_dir / "windows-static"),
    ]


def test_host_profiles_for_legacy_presets_compose_after_windows_static() -> None:
    profiles_dir = dev.PROFILES_DIR
    assert dev.host_profiles_for("windows-legacy-debug") == [
        "default",
        str(profiles_dir / "windows-static"),
        str(profiles_dir / "windows-legacy"),
    ]
    assert dev.host_profiles_for("windows-forced-legacy-debug") == [
        "default",
        str(profiles_dir / "windows-static"),
        str(profiles_dir / "windows-forced-legacy"),
    ]


def _profile_options(name: str) -> list[str]:
    lines = (dev.PROFILES_DIR / name).read_text().splitlines()
    options: list[str] = []
    in_options = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("["):
            in_options = stripped == "[options]"
        elif in_options and stripped and not stripped.startswith("#"):
            options.append(stripped)
    return options


def test_legacy_profiles_set_the_libuv_options() -> None:
    assert _profile_options("windows-legacy") == ["libuv/*:legacy_fallbacks=True"]
    assert _profile_options("windows-forced-legacy") == [
        "libuv/*:legacy_fallbacks=True",
        "libuv/*:force_legacy=True",
    ]
    assert "libuv/*:legacy_fallbacks=False" in _profile_options("windows-static")


def test_cmake_presets_list_the_legacy_presets_in_every_section() -> None:
    presets = json.loads((dev.PROFILES_DIR.parent / "CMakePresets.json").read_text())
    for section in ("configurePresets", "buildPresets", "testPresets"):
        names = {p["name"] for p in presets[section]}
        assert {"windows-legacy-debug", "windows-forced-legacy-debug"} <= names
    configure = {p["name"]: p for p in presets["configurePresets"]}
    for name in ("windows-legacy-debug", "windows-forced-legacy-debug"):
        assert configure[name]["inherits"] == "windows-base"
    assert configure["windows-legacy-debug"]["cacheVariables"] == {
        "CMAKE_BUILD_TYPE": "Debug"
    }
    # Only the forced preset forces tazd's own fallbacks, besides libuv's.
    assert configure["windows-forced-legacy-debug"]["cacheVariables"] == {
        "CMAKE_BUILD_TYPE": "Debug",
        "TAZ_DAEMON_FORCED_FALLBACKS": "ON",
    }
    forcing = [
        p["name"]
        for p in presets["configurePresets"]
        if "TAZ_DAEMON_FORCED_FALLBACKS" in p.get("cacheVariables", {})
    ]
    assert forcing == ["windows-forced-legacy-debug"]


def test_host_profiles_for_musl_is_a_standalone_complete_profile() -> None:
    assert dev.host_profiles_for("linux-musl-release") == [
        str(dev.PROFILES_DIR / "linux-musl")
    ]


def test_host_profiles_for_musl_i686_and_aarch64_pick_their_own_profile() -> None:
    assert dev.host_profiles_for("linux-musl-i686-release") == [
        str(dev.PROFILES_DIR / "linux-musl-i686")
    ]
    assert dev.host_profiles_for("linux-musl-aarch64-release") == [
        str(dev.PROFILES_DIR / "linux-musl-aarch64")
    ]


def test_is_musl_preset() -> None:
    assert dev.is_musl_preset("linux-musl-release") is True
    assert dev.is_musl_preset("linux-musl-i686-release") is True
    assert dev.is_musl_preset("linux-musl-aarch64-release") is True
    assert dev.is_musl_preset("linux-release") is False
    assert dev.is_musl_preset("linux-debug") is False


def test_musl_arch_for_preset_defaults_to_x86_64() -> None:
    assert dev.musl_arch_for_preset("linux-musl-release") == "x86_64"


def test_musl_arch_for_preset_resolves_i686_and_aarch64() -> None:
    assert dev.musl_arch_for_preset("linux-musl-i686-release") == "i686"
    assert dev.musl_arch_for_preset("linux-musl-aarch64-release") == "aarch64"


# --- conan_env: musl gets its own Conan home ---------------------------------


def test_conan_env_identity_for_non_musl_preset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SOME_MARKER", "1")
    assert dev.conan_env("linux-release") == dict(os.environ)


def test_conan_env_sets_own_conan_home_and_toolchain_for_musl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    toolchain = tmp_path / "toolchains" / "x"
    monkeypatch.setattr(dev, "cache_root", lambda: tmp_path)
    monkeypatch.setattr(dev, "musl_toolchain_dir", lambda arch=None: toolchain)

    env = dev.conan_env("linux-musl-release")

    assert env["CONAN_HOME"] == str(tmp_path / "conan-musl")
    assert env["TAZ_MUSL_TOOLCHAIN"] == str(toolchain)


def test_conan_env_gives_i686_and_aarch64_their_own_conan_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dev, "cache_root", lambda: tmp_path)
    monkeypatch.setattr(dev, "musl_toolchain_dir", lambda arch: tmp_path / arch)

    i686_env = dev.conan_env("linux-musl-i686-release")
    aarch64_env = dev.conan_env("linux-musl-aarch64-release")

    assert i686_env["CONAN_HOME"] == str(tmp_path / "conan-musl-i686")
    assert i686_env["TAZ_MUSL_TOOLCHAIN"] == str(tmp_path / "i686")
    assert aarch64_env["CONAN_HOME"] == str(tmp_path / "conan-musl-aarch64")
    assert aarch64_env["TAZ_MUSL_TOOLCHAIN"] == str(tmp_path / "aarch64")


# --- mingw presets: profiles, presets, routing --------------------------------


MINGW_PRESETS = ("mingw-i686-release", "mingw-x86_64-release")


def _profile_section(name: str, section: str) -> dict[str, str]:
    values: dict[str, str] = {}
    active = False
    for line in (dev.PROFILES_DIR / name).read_text().splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            active = stripped == f"[{section}]"
        elif active and "=" in stripped and not stripped.startswith("#"):
            key, _, value = stripped.partition("=")
            values[key] = value
    return values


@pytest.mark.parametrize(
    ("name", "arch", "minor_os"),
    [("mingw-i686", "x86", "0"), ("mingw-x86_64", "x86_64", "2")],
)
def test_mingw_profile_settings_options_and_conf(
    name: str, arch: str, minor_os: str
) -> None:
    settings = _profile_section(name, "settings")
    assert settings == {
        "os": "Windows",
        "arch": arch,
        "compiler": "clang",
        "compiler.version": "23",
        "compiler.libcxx": "libc++",
        "compiler.cppstd": "17",
    }
    assert _profile_options(name) == [
        "*:shared=False",
        "libuv/*:legacy_fallbacks=True",
    ]
    conf = _profile_section(name, "conf")
    assert conf["tools.cmake.cmaketoolchain:generator"] == "Ninja"
    assert conf["tools.cmake.cmaketoolchain:system_name"] == "Windows"
    triple = "i686" if arch == "x86" else "x86_64"
    root = "{{ os.getenv('TAZ_MINGW_TOOLCHAIN') }}"
    assert json.loads(conf["tools.build:compiler_executables"]) == {
        "c": f"{root}/bin/{triple}-w64-mingw32-clang",
        "cpp": f"{root}/bin/{triple}-w64-mingw32-clang++",
        "rc": f"{root}/bin/{triple}-w64-mingw32-windres",
    }
    exelinkflags = json.loads(conf["tools.build:exelinkflags"])
    assert exelinkflags[0] == "-static"
    stamps = (
        f"-Wl,--major-os-version=5,--minor-os-version={minor_os},"
        f"--major-subsystem-version=5,--minor-subsystem-version={minor_os}"
    )
    assert stamps in exelinkflags
    assert not any("municode" in flag or "flto" in flag for flag in exelinkflags)


@pytest.mark.parametrize("name", ["mingw-i686", "mingw-x86_64"])
def test_mingw_profile_time_bits_is_cflags_only(name: str) -> None:
    conf = _profile_section(name, "conf")
    cflags = json.loads(conf["tools.build:cflags"])
    cxxflags = json.loads(conf["tools.build:cxxflags"])
    assert "-D_TIME_BITS=64" in cflags
    assert "-D_TIME_BITS=64" not in cxxflags
    assert "-D__USE_MINGW_ANSI_STDIO=1" in cflags
    assert "-D__USE_MINGW_ANSI_STDIO=1" in cxxflags


@pytest.mark.parametrize(
    ("name", "march"),
    [("mingw-i686", "-march=pentium4"), ("mingw-x86_64", "-march=x86-64")],
)
def test_mingw_profile_pins_the_cpu_baseline(name: str, march: str) -> None:
    conf = _profile_section(name, "conf")
    for key in ("tools.build:cflags", "tools.build:cxxflags"):
        flags = json.loads(conf[key])
        assert flags[:2] == [march, "-mtune=generic"]


@pytest.mark.parametrize("name", ["mingw-i686", "mingw-x86_64"])
def test_mingw_profile_puts_flags_and_compilers_in_the_package_id(
    name: str,
) -> None:
    conf = _profile_section(name, "conf")
    in_id = set(json.loads(conf["tools.info.package_id:confs"]))
    flag_confs = {k for k in conf if k.startswith("tools.build:")}
    assert flag_confs <= in_id
    assert "tools.build:compiler_executables" in in_id


def test_mingw_presets_are_configure_and_build_only() -> None:
    data = json.loads((dev.ROOT / "daemon" / "CMakePresets.json").read_text())
    configure = {p["name"]: p for p in data["configurePresets"]}
    build = {p["name"]: p for p in data["buildPresets"]}
    test_names = {p["name"] for p in data.get("testPresets", [])}
    assert configure["mingw-base"]["hidden"] is True
    assert configure["mingw-base"]["inherits"] == "base"
    assert configure["mingw-base"]["condition"] == {
        "type": "equals",
        "lhs": "${hostSystemName}",
        "rhs": "Linux",
    }
    assert (
        configure["mingw-base"]["cacheVariables"][
            "CMAKE_GTEST_DISCOVER_TESTS_DISCOVERY_MODE"
        ]
        == "PRE_TEST"
    )
    for preset in MINGW_PRESETS:
        assert configure[preset]["inherits"] == "mingw-base"
        variables = configure[preset]["cacheVariables"]
        assert variables["CMAKE_BUILD_TYPE"] == "Release"
        # A linker-flags cache variable would replace Conan's -static.
        assert "CMAKE_EXE_LINKER_FLAGS" not in variables
        assert build[preset]["configurePreset"] == preset
        assert preset not in test_names


def test_is_mingw_preset_and_arch() -> None:
    assert dev.is_mingw_preset("mingw-i686-release") is True
    assert dev.is_mingw_preset("mingw-x86_64-release") is True
    assert dev.is_mingw_preset("windows-release") is False
    assert dev.is_mingw_preset("linux-musl-release") is False
    # Exact names only: no debug variant, no other arch, nothing longer.
    assert dev.is_mingw_preset("mingw-i686-debug") is False
    assert dev.is_mingw_preset("mingw-aarch64-release") is False
    assert dev.is_mingw_preset("mingw-i686-release-lto") is False
    assert dev.mingw_arch_for_preset("mingw-i686-release") == "i686"
    assert dev.mingw_arch_for_preset("mingw-x86_64-release") == "x86_64"


def test_host_profiles_for_mingw_is_a_standalone_complete_profile() -> None:
    assert dev.host_profiles_for("mingw-i686-release") == [
        str(dev.PROFILES_DIR / "mingw-i686")
    ]
    assert dev.host_profiles_for("mingw-x86_64-release") == [
        str(dev.PROFILES_DIR / "mingw-x86_64")
    ]


def test_conan_env_gives_each_mingw_arch_its_own_home_and_toolchain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dev, "cache_root", lambda: tmp_path)
    monkeypatch.setattr(dev, "mingw_toolchain_dir", lambda: tmp_path / "mingw")

    for arch in ("i686", "x86_64"):
        env = dev.conan_env(f"mingw-{arch}-release")
        assert env["CONAN_HOME"] == str(tmp_path / f"conan-mingw-{arch}")
        assert env["TAZ_MINGW_TOOLCHAIN"] == str(tmp_path / "mingw")


def test_daemon_binary_is_an_exe_for_mingw_on_any_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dev, "IS_WINDOWS", False)
    assert dev.daemon_binary("mingw-i686-release").name == "tazd.exe"
    assert dev.daemon_binary("linux-musl-release").name == "tazd"


def test_deps_fetches_the_mingw_toolchain_and_uses_its_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _record_conan_calls(tmp_path, monkeypatch)
    fetched: list[bool] = []
    homes: list[str] = []
    monkeypatch.setattr(dev, "cache_root", lambda: tmp_path)
    monkeypatch.setattr(dev, "mingw_toolchain_dir", lambda: tmp_path / "tc")
    monkeypatch.setattr(
        dev, "ensure_mingw_toolchain", lambda **_kw: fetched.append(True)
    )
    monkeypatch.setattr(
        dev, "ensure_conan_home", lambda env: homes.append(env["CONAN_HOME"])
    )

    dev.cmd_deps("mingw-x86_64-release")

    assert fetched == [True]
    assert homes == [str(tmp_path / "conan-mingw-x86_64")]
    export_env = calls[0][1]
    assert export_env is not None
    assert export_env["CONAN_HOME"] == str(tmp_path / "conan-mingw-x86_64")


def test_lock_deps_fetches_the_mingw_toolchain_and_uses_its_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _record_conan_calls(tmp_path, monkeypatch)
    fetched: list[bool] = []
    homes: list[str] = []
    monkeypatch.setattr(dev, "cache_root", lambda: tmp_path)
    monkeypatch.setattr(dev, "mingw_toolchain_dir", lambda: tmp_path / "tc")
    monkeypatch.setattr(
        dev, "ensure_mingw_toolchain", lambda **_kw: fetched.append(True)
    )
    monkeypatch.setattr(
        dev, "ensure_conan_home", lambda env: homes.append(env["CONAN_HOME"])
    )

    dev.cmd_lock_deps("mingw-i686-release")

    home = str(tmp_path / "conan-mingw-i686")
    assert fetched == [True]
    assert homes == [home]
    assert [c[0][1] for c in calls] == ["export", "lock"]
    assert all(env is not None and env["CONAN_HOME"] == home for _, env in calls)
    assert str(dev.PROFILES_DIR / "mingw-i686") in calls[1][0]


# --- configure: a changed Conan toolchain starts the CMake cache over --------


_STAMP = ".taz-conan-toolchain.sha256"


def _configure_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toolchain: str
) -> tuple[Path, list[list[str]]]:
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    build = tmp_path / "daemon" / "build" / "mingw-i686-release"
    (build / "conan").mkdir(parents=True)
    (build / "conan" / "conan_toolchain.cmake").write_text(toolchain)
    monkeypatch.setattr(dev, "cmd_deps", lambda _preset: None)
    monkeypatch.setattr(dev, "tool", lambda name: name)
    monkeypatch.setattr(dev, "build_source", lambda: "abc clean")
    runs: list[list[str]] = []

    def fake_run(cmd: Sequence[Any], **_k: Any) -> int:
        runs.append([str(c) for c in cmd])
        (build / "CMakeCache.txt").write_text("")  # as cmake would
        return 0

    monkeypatch.setattr(dev, "run", fake_run)
    return build, runs


def _digest(build: Path) -> str:
    toolchain = (build / "conan" / "conan_toolchain.cmake").read_bytes()
    return hashlib.sha256(toolchain).hexdigest()


def test_configure_first_time_is_not_fresh_and_stamps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build, runs = _configure_tree(tmp_path, monkeypatch, "set(A 1)\n")
    dev.cmd_configure("mingw-i686-release")
    assert "--fresh" not in runs[0]
    assert runs[0][-2:] == ["--preset", "mingw-i686-release"]
    assert (build / _STAMP).read_text().strip() == _digest(build)
    # Nothing is built yet, so nothing vouches for the tree's binaries.
    assert not (build / dev.BUILD_SOURCE_FILE).exists()


def test_configure_drops_the_last_builds_commit_stamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build, _runs = _configure_tree(tmp_path, monkeypatch, "set(A 1)\n")
    (build / dev.BUILD_SOURCE_FILE).write_text("old clean\n")
    dev.cmd_configure("mingw-i686-release")
    assert not (build / dev.BUILD_SOURCE_FILE).exists()


def _build_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    fails: bool = False,
    sources: Sequence[str] = ("abc clean",),
) -> tuple[Path, list[str]]:
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    build = tmp_path / "daemon" / "build" / "mingw-i686-release"
    build.mkdir(parents=True)
    (build / dev.BUILD_SOURCE_FILE).write_text("old clean\n")
    events: list[str] = []
    monkeypatch.setattr(dev, "tool", lambda name: name)
    monkeypatch.setattr(dev, "ensure_msvc_env", lambda: True)

    reads = iter(sources)
    last = sources[-1]

    def source(paths: Sequence[str] = dev.BUILD_SOURCE_PATHS) -> str:
        events.append("source")
        return next(reads, last)

    def fake_run(cmd: Sequence[Any], **_k: Any) -> int:
        events.append(" ".join(str(c) for c in cmd))
        # The old stamp is gone while the build runs.
        assert not (build / dev.BUILD_SOURCE_FILE).exists()
        if fails:
            sys.exit(2)
        return 0

    monkeypatch.setattr(dev, "build_source", source)
    monkeypatch.setattr(dev, "run", fake_run)
    return build, events


def test_build_records_the_source_it_read_before_building(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build, events = _build_tree(tmp_path, monkeypatch)
    dev.main(["build", "mingw-i686-release"])
    assert events == ["source", f"cmake --build {build}", "source"]
    assert (build / dev.BUILD_SOURCE_FILE).read_text() == "abc clean\n"


@pytest.mark.parametrize(
    "after",
    [
        "abc dirty",  # a file saved during the build: compiled in or not
        "def clean",  # a commit made during the build
        "def dirty",
    ],
)
def test_a_build_the_sources_changed_under_is_dirty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: str
) -> None:
    build, _events = _build_tree(tmp_path, monkeypatch, sources=("abc clean", after))
    dev.cmd_build("mingw-i686-release")
    assert (build / dev.BUILD_SOURCE_FILE).read_text() == "abc dirty\n"


def test_source_after_build_keeps_an_unknown_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dev, "build_source", lambda: "abc clean")
    assert dev.source_after_build("unknown") == "unknown"
    assert dev.source_after_build("abc clean") == "abc clean"


def test_a_failed_build_leaves_no_commit_stamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build, _events = _build_tree(tmp_path, monkeypatch, fails=True)
    with pytest.raises(SystemExit):
        dev.cmd_build("mingw-i686-release")
    assert not (build / dev.BUILD_SOURCE_FILE).exists()


def test_run_bounded_passes_on_the_commands_status() -> None:
    dev.run_bounded([sys.executable, "-c", "pass"], timeout=60)
    with pytest.raises(SystemExit) as exc:
        dev.run_bounded([sys.executable, "-c", "raise SystemExit(3)"], timeout=60)
    assert exc.value.code == 3


def test_run_bounded_kills_the_whole_tree_past_its_limit(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(60)\n"
    )
    start = time.monotonic()
    with pytest.raises(SystemExit, match="still ran after 3s; killed it"):
        dev.run_bounded([sys.executable, "-c", script], timeout=3)
    assert time.monotonic() - start < 30
    grandchild = int(pid_file.read_text())
    gone = not dev.psutil.pid_exists(grandchild)
    assert gone or dev.psutil.Process(grandchild).status() == dev.psutil.STATUS_ZOMBIE


def test_run_bounded_kills_what_the_run_left_under_strays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    killed: list[Path] = []
    monkeypatch.setattr(dev, "kill_running_under", killed.append)
    with pytest.raises(SystemExit, match="still ran after 1s"):
        dev.run_bounded(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            timeout=1,
            strays=tmp_path,
        )
    assert killed == [tmp_path]


def test_run_bounded_kills_the_run_on_an_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    killed: list[int] = []
    real_kill_tree = dev.kill_tree

    def kill_tree(pid: int) -> None:
        killed.append(pid)
        real_kill_tree(pid)

    real_wait = subprocess.Popen.wait
    waits: list[float | None] = []

    def interrupted(self: subprocess.Popen[bytes], timeout: float | None = None) -> int:
        waits.append(timeout)
        if len(waits) == 1:
            raise KeyboardInterrupt
        return real_wait(self, timeout)  # the wait after the kill

    monkeypatch.setattr(dev, "kill_tree", kill_tree)
    monkeypatch.setattr(subprocess.Popen, "wait", interrupted)
    with pytest.raises(KeyboardInterrupt):
        dev.run_bounded(
            [sys.executable, "-c", "import time; time.sleep(60)"], timeout=60
        )
    (pid,) = killed
    gone = not dev.psutil.pid_exists(pid)
    assert gone or dev.psutil.Process(pid).status() == dev.psutil.STATUS_ZOMBIE


def test_kill_tree_kills_the_rest_when_one_cannot_be_killed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    killed: list[str] = []

    class Proc:
        def __init__(self, name: str, denied: bool = False) -> None:
            self.name, self.denied = name, denied

        def children(self, recursive: bool) -> list[Proc]:
            return [Proc("child", denied=True), Proc("grandchild")]

        def kill(self) -> None:
            if self.denied:
                raise dev.psutil.AccessDenied(1)
            killed.append(self.name)

    monkeypatch.setattr(dev.psutil, "Process", lambda _pid: Proc("parent"))
    monkeypatch.setattr(dev.psutil, "wait_procs", lambda *_a, **_k: ([], []))
    dev.kill_tree(1)
    # The parent first, so that it starts no more.
    assert killed == ["parent", "grandchild"]


def test_kill_running_under_kills_only_what_runs_from_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = tmp_path / "tree"
    killed: list[int] = []

    class Proc:
        def __init__(self, pid: int, exe: str | None) -> None:
            self.pid, self.info = pid, {"exe": exe}

        def kill(self) -> None:
            if self.pid == 13:
                raise dev.psutil.NoSuchProcess(13)  # exited meanwhile
            killed.append(self.pid)

    procs = [
        Proc(11, str(tree / "tazd.exe")),
        Proc(12, str(tree / "tests" / "taz_test_sleeper.exe")),
        Proc(13, str(tree / "tests" / "taz_tests.exe")),
        Proc(14, str(tmp_path / "tree-other" / "tazd.exe")),  # a sibling, not under
        Proc(15, None),  # exe unreadable (access denied)
        Proc(os.getpid(), str(tree / "python.exe")),
    ]
    monkeypatch.setattr(dev.psutil, "process_iter", lambda _attrs: iter(procs))
    monkeypatch.setattr(dev.psutil, "wait_procs", lambda *_a, **_k: ([], []))
    assert dev.kill_running_under(tree) == [11, 12, 13]
    assert killed == [11, 12]


def test_justfile_build_goes_through_dev_build() -> None:
    planned = _just_dry_run("build", "linux-debug").splitlines()
    assert planned[-1].endswith("dev.py build linux-debug")


def test_configure_reuses_the_cache_while_the_toolchain_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _build, runs = _configure_tree(tmp_path, monkeypatch, "set(A 1)\n")
    dev.cmd_configure("mingw-i686-release")
    dev.cmd_configure("mingw-i686-release")
    assert "--fresh" not in runs[1]


def test_configure_is_fresh_when_the_toolchain_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build, runs = _configure_tree(tmp_path, monkeypatch, "set(A 1)\n")
    dev.cmd_configure("mingw-i686-release")
    (build / "conan" / "conan_toolchain.cmake").write_text("set(A 2)\n")
    dev.cmd_configure("mingw-i686-release")
    assert runs[1][-1] == "--fresh"
    assert (build / _STAMP).read_text().strip() == _digest(build)


def test_configure_takes_a_tree_without_a_stamp_as_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A tree configured before the stamp existed (e.g. the Windows VM
    # template's warm tree) is not started over: that would rebuild it.
    build, runs = _configure_tree(tmp_path, monkeypatch, "set(A 1)\n")
    (build / "CMakeCache.txt").write_text("")
    dev.cmd_configure("mingw-i686-release")
    assert "--fresh" not in runs[0]
    assert (build / _STAMP).read_text().strip() == _digest(build)


@pytest.mark.parametrize("first", [True, False])
def test_configure_retries_fresh_after_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: bool
) -> None:
    build, runs = _configure_tree(tmp_path, monkeypatch, "set(A 1)\n")
    good_run = dev.run
    if not first:
        dev.cmd_configure("mingw-i686-release")  # stamped with A=1

    def fail(cmd: Sequence[Any], **_k: Any) -> None:
        runs.append([str(c) for c in cmd])
        (build / "CMakeCache.txt").write_text("")  # cmake leaves a cache
        sys.exit(1)

    # A failed configure of a changed toolchain (A=2), then a revert to A=1:
    # the cache may hold A=2's flags, so the next configure must be fresh.
    (build / "conan" / "conan_toolchain.cmake").write_text("set(A 2)\n")
    monkeypatch.setattr(dev, "run", fail)
    with pytest.raises(SystemExit):
        dev.cmd_configure("mingw-i686-release")
    assert (build / _STAMP).read_text().strip() == "pending"
    if first:  # nothing configured yet, so nothing recorded
        assert not (build / dev.BUILD_SOURCE_FILE).exists()

    (build / "conan" / "conan_toolchain.cmake").write_text("set(A 1)\n")
    monkeypatch.setattr(dev, "run", good_run)
    dev.cmd_configure("mingw-i686-release")
    assert runs[-1][-1] == "--fresh"
    assert (build / _STAMP).read_text().strip() == _digest(build)


def _git(repo: Path, *args: str) -> str:
    git = shutil.which("git")
    assert git is not None, "git must be on PATH to run this test"
    return subprocess.run(
        [git, "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_build_source_names_head_and_whether_daemon_is_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    assert dev.build_source() == "unknown"  # not a git checkout

    (tmp_path / "daemon").mkdir()
    (tmp_path / "daemon" / "main.c").write_text("int main(void) { return 0; }\n")
    (tmp_path / "README").write_text("x\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "x")
    head = _git(tmp_path, "rev-parse", "HEAD")
    assert dev.build_source() == f"{head} clean"

    (tmp_path / "README").write_text("y\n")  # outside the stamp's paths
    assert dev.build_source() == f"{head} clean"
    assert dev.build_source(("daemon", "README")) == f"{head} dirty"
    (tmp_path / "daemon" / "main.c").write_text("int main(void) { return 1; }\n")
    assert dev.build_source() == f"{head} dirty"
    _git(tmp_path, "commit", "-q", "-am", "y")
    head = _git(tmp_path, "rev-parse", "HEAD")
    assert dev.build_source() == f"{head} clean"
    # The toolchain pin and the runners' flags live in tools/dev.py.
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "dev.py").write_text("x = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "z")
    head = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "tools" / "dev.py").write_text("x = 2\n")
    assert dev.build_source() == f"{head} dirty"


# --- export-in-deps: the libuv recipe is exported before install/lock --------


LIBUV_LOCKED = "libuv/1.51.0-taz.1#" + "a" * 32


def _record_conan_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, exported: str = LIBUV_LOCKED
) -> list[tuple[list[str], dict[str, str] | None]]:
    """Record conan invocations; `conan export` reports `exported`, and the
    lockfile pins LIBUV_LOCKED."""
    calls: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_run(
        cmd: list[Any], *, env: dict[str, str] | None = None, **_kwargs: Any
    ) -> int:
        calls.append(([str(c) for c in cmd], env))
        return 0

    def fake_subprocess_run(
        cmd: list[Any], *, env: dict[str, str] | None = None, **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        calls.append(([str(c) for c in cmd], env))
        stdout = json.dumps({"reference": exported})
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout)

    lock = tmp_path / "conan.lock"
    lock.write_text(
        json.dumps({"requires": [f"{LIBUV_LOCKED}%1792722675.0", "gtest/1.17.0#b"]})
    )
    monkeypatch.setattr(dev, "CONAN_LOCKFILE", lock)
    monkeypatch.setattr(dev, "tool", lambda name: name)
    monkeypatch.setattr(dev, "ensure_msvc_env", lambda: None)
    monkeypatch.setattr(dev, "run", fake_run)
    monkeypatch.setattr(dev.subprocess, "run", fake_subprocess_run)
    monkeypatch.delenv(dev.CI_CONAN_PRESET_VAR, raising=False)
    return calls


def test_deps_exports_libuv_recipe_before_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _record_conan_calls(tmp_path, monkeypatch)

    dev.cmd_deps("linux-debug")

    verbs = [c[0][1] for c in calls]
    assert verbs == ["export", "install"]
    assert calls[0][0][2] == str(dev.LIBUV_RECIPE_DIR)
    assert calls[0][1] == calls[1][1]  # same CONAN_HOME as the install


def test_deps_refuses_a_lock_pinning_another_libuv_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    edited = "libuv/1.51.0-taz.1#" + "b" * 32
    calls = _record_conan_calls(tmp_path, monkeypatch, exported=edited)

    with pytest.raises(SystemExit, match="just lock-deps") as excinfo:
        dev.cmd_deps("linux-debug")

    assert edited in str(excinfo.value)
    assert LIBUV_LOCKED in str(excinfo.value)
    assert [c[0][1] for c in calls] == ["export"]  # never reaches install


def test_deps_accepts_a_lock_without_the_recipe_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _record_conan_calls(
        tmp_path, monkeypatch, exported="libuv/1.52.0-taz.1#" + "c" * 32
    )

    dev.cmd_deps("linux-debug")

    assert [c[0][1] for c in calls] == ["export", "install"]


def test_lock_deps_exports_libuv_recipe_before_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A stale lock is what lock-deps is for: no revision check.
    calls = _record_conan_calls(
        tmp_path, monkeypatch, exported="libuv/1.51.0-taz.1#" + "b" * 32
    )

    dev.cmd_lock_deps("linux-debug")

    assert [c[0][1] for c in calls] == ["export", "lock"]
    assert calls[0][0][2] == str(dev.LIBUV_RECIPE_DIR)


def test_deps_exports_into_the_musl_conan_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _record_conan_calls(tmp_path, monkeypatch)
    monkeypatch.setattr(dev, "cache_root", lambda: tmp_path)
    monkeypatch.setattr(dev, "musl_toolchain_dir", lambda arch=None: tmp_path / "tc")
    monkeypatch.setattr(dev, "ensure_musl_toolchain", lambda arch=None: None)
    monkeypatch.setattr(dev, "ensure_conan_home", lambda env: None)

    dev.cmd_deps("linux-musl-release")

    export_env = calls[0][1]
    assert calls[0][0][1] == "export"
    assert export_env is not None
    assert export_env["CONAN_HOME"] == str(tmp_path / "conan-musl")


# --- conan-cache-key ---------------------------------------------------------


def test_conan_cache_key_digest_includes_musl_sha_only_for_musl_preset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_profile = json.dumps(
        {
            "host": {
                "settings": {
                    "os": "Linux",
                    "compiler": "gcc",
                    "compiler.version": "15",
                    "build_type": "Release",
                }
            }
        }
    )

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "detect" in cmd:
            # What `conan profile detect` prints on a fresh Conan home.
            stdout = "[settings]\narch=x86_64\nos=Linux\n"
        elif "--version" in cmd:
            stdout = "2.x.y\n"
        else:
            stdout = fake_profile
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(dev, "tool", lambda name: name)
    monkeypatch.setattr(dev.subprocess, "run", fake_run)
    # A fresh musl Conan home (as on every CI runner): no default profile, so
    # each musl key also runs `conan profile detect`.
    monkeypatch.setattr(dev, "cache_root", lambda: tmp_path)

    def key_for(preset: str) -> str:
        dev.cmd_conan_cache_key(preset)
        out = capsys.readouterr().out
        # CI writes this stdout into $GITHUB_OUTPUT: exactly one line.
        assert out.count("\n") == 1, out
        return out.strip()

    glibc_key = key_for("linux-release")
    _patch_x86_64_toolchain(monkeypatch, sha256="a" * 64)
    musl_key_a = key_for("linux-musl-release")
    _patch_x86_64_toolchain(monkeypatch, sha256="b" * 64)
    musl_key_b = key_for("linux-musl-release")

    for key in (glibc_key, musl_key_a, musl_key_b):
        assert key.startswith("conan-Linux-gcc-15-Release-")
    assert musl_key_a != musl_key_b
    assert glibc_key != musl_key_a


def test_conan_cache_key_covers_the_mingw_toolchain_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = json.dumps(
        {
            "host": {
                "settings": {
                    "os": "Windows",
                    "compiler": "clang",
                    "compiler.version": "23",
                    "build_type": "Release",
                }
            }
        }
    )

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        stdout = "2.x.y\n" if "--version" in cmd else profile
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(dev, "tool", lambda name: name)
    monkeypatch.setattr(dev.subprocess, "run", fake_run)
    monkeypatch.setattr(dev, "cache_root", lambda: tmp_path)
    homes: list[str] = []
    monkeypatch.setattr(
        dev, "ensure_conan_home", lambda env: homes.append(env["CONAN_HOME"])
    )
    monkeypatch.setattr(dev, "mingw_toolchain_dir", lambda: tmp_path / "tc")

    def key_for(preset: str) -> str:
        dev.cmd_conan_cache_key(preset)
        return capsys.readouterr().out.strip()

    key_a = key_for("mingw-i686-release")
    monkeypatch.setattr(
        dev, "MINGW_TOOLCHAIN", dev.MINGW_TOOLCHAIN._replace(sha256="f" * 64)
    )
    key_b = key_for("mingw-i686-release")

    assert key_a != key_b
    # The key's profile is resolved in the preset's own home, which needs a
    # detected `default` build profile there first.
    assert homes == [str(tmp_path / "conan-mingw-i686")] * 2


def test_conan_cache_key_changes_with_libuv_recipe_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = json.dumps(
        {
            "host": {
                "settings": {
                    "os": "Linux",
                    "compiler": "gcc",
                    "compiler.version": "15",
                    "build_type": "Release",
                }
            }
        }
    )

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        stdout = "2.x.y\n" if "--version" in cmd else profile
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    recipe = tmp_path / "libuv"
    (recipe / "patches").mkdir(parents=True)
    (recipe / "conanfile.py").write_text("a")
    monkeypatch.setattr(dev, "tool", lambda name: name)
    monkeypatch.setattr(dev.subprocess, "run", fake_run)
    monkeypatch.setattr(dev, "LIBUV_RECIPE_DIR", recipe)

    def key() -> str:
        dev.cmd_conan_cache_key("linux-release")
        return capsys.readouterr().out.strip()

    base = key()
    assert key() == base
    (recipe / "patches" / "0001-x.patch").write_text("p")
    with_patch = key()
    assert with_patch != base
    (recipe / "patches" / "0001-x.patch").write_text("q")
    assert key() != with_patch
    stable = key()
    (recipe / "__pycache__").mkdir()
    (recipe / "__pycache__" / "conanfile.cpython-313.pyc").write_bytes(b"\0")
    (recipe / "stray.pyc").write_bytes(b"\0")
    assert key() == stable
    # Path and contents are hashed apart: moving bytes between them counts.
    (recipe / "ab").write_text("c")
    moved_from = key()
    (recipe / "ab").unlink()
    (recipe / "a").write_text("bc")
    assert key() != moved_from


# --- verify-static -----------------------------------------------------------


def test_daemon_binary_name_matches_platform() -> None:
    expected = "tazd.exe" if dev.IS_WINDOWS else "tazd"
    assert dev.daemon_binary("linux-musl-release").name == expected


def test_nss_calls_flags_known_identifiers_and_ignores_taz_helpers(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    include = tmp_path / "include"
    src.mkdir()
    include.mkdir()
    example = src / "example.c"
    example.write_text(
        "// reads /etc/passwd via getpwnam, but this line is only a comment\n"
        "void f(void) {\n"
        "    struct passwd *p = getpwnam(name);\n"
        "    uv_os_homedir (buf, &len);\n"
        "    taz_passwd_lookup_by_name(name);\n"
        "}\n"
    )

    hits = dev.nss_calls((src, include))

    assert hits == [f"{example}:3", f"{example}:4"]


def test_nss_calls_ignores_calls_written_inside_comments(tmp_path: Path) -> None:
    src = tmp_path / "src"
    include = tmp_path / "include"
    src.mkdir()
    include.mkdir()
    example = src / "example.c"
    example.write_text(
        "// must never call getaddrinfo(...) here\n"
        "/* getpwnam(name) is also off limits\n"
        "   so is uv_getaddrinfo(loop, &req, cb, node, service, hints) */\n"
        "void f(void) {\n"
        "    int x = 1; /* inline initgroups(name, gid) */ int y = 2;\n"
        "    (void)x;\n"
        "    (void)y;\n"
        "}\n"
    )

    hits = dev.nss_calls((src, include))

    assert hits == []


def test_nss_calls_ignores_calls_written_inside_string_literals(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    include = tmp_path / "include"
    src.mkdir()
    include.mkdir()
    example = src / "example.c"
    example.write_text(
        'const char *msg = "getaddrinfo(host, port) fails";\n'
        'const char *quip = "a \\" quote then getpwnam(name)";\n'
        "void f(void) {\n"
        "    (void)msg;\n"
        "    (void)quip;\n"
        "}\n"
    )

    hits = dev.nss_calls((src, include))

    assert hits == []


def test_nss_calls_catches_uses_a_line_based_scan_would_miss(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    example = src / "example.c"
    example.write_text(
        "#if 0\n"
        "it's disabled\n"  # a stray quote must not swallow the code below
        "#endif\n"
        "void f(void) {\n"
        "    getaddrinfo\n"
        "        (node, service, &hints, &res);\n"
        "    lookup_fn fn = &getpwnam;\n"
        "    getnameinfo(sa, len, host, hostlen, NULL, 0, 0);\n"
        "    getgroups(0, NULL);\n"  # a plain syscall, not NSS
        "}\n"
        "/* \u2190 \u2010 non-cp1252 UTF-8 in a comment */\n",
        encoding="utf-8",
    )

    hits = dev.nss_calls((src,))

    assert hits == [f"{example}:5", f"{example}:7", f"{example}:8"]


_READELF_HEADERS_DYNAMIC = """
Program Headers:
  Type           Offset             VirtAddr           PhysAddr
  PHDR           0x0000000000000040 0x0000000000400040 0x0000000000400040
  INTERP         0x0000000000000238 0x0000000000400238 0x0000000000400238
      [Requesting program interpreter: /lib64/ld-linux-x86-64.so.2]
  LOAD           0x0000000000000000 0x0000000000400000 0x0000000000400000
"""

_READELF_HEADERS_STATIC = """
Program Headers:
  Type           Offset   VirtAddr   PhysAddr
  LOAD           0x000000 0x00400000 0x00400000
  NOTE           0x000238 0x00400238 0x00400238
"""

_READELF_DYNAMIC_SECTION = """
Dynamic section at offset 0xe00 contains 20 entries:
  Tag        Type                         Name/Value
 0x0000000000000001 (NEEDED)             Shared library: [libc.so.6]
 0x000000000000000c (INIT)               0x401000
"""

_READELF_NO_DYNAMIC_SECTION = "\nThere is no dynamic section in this file.\n"


def test_elf_has_interp() -> None:
    assert dev.elf_has_interp(_READELF_HEADERS_DYNAMIC) is True
    assert dev.elf_has_interp(_READELF_HEADERS_STATIC) is False


def test_elf_needed() -> None:
    assert dev.elf_needed(_READELF_DYNAMIC_SECTION) == ["libc.so.6"]
    assert dev.elf_needed(_READELF_NO_DYNAMIC_SECTION) == []


def _fake_readelf(
    headers: str, dynamic: str
) -> Callable[..., subprocess.CompletedProcess[str]]:
    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        stdout = headers if "-lW" in cmd else dynamic
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    return fake_run


def _patch_verify_static(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, headers: str, dynamic: str
) -> list[Path]:
    """Point cmd_verify_static's Linux path at a fake binary and readelf;
    returns the list the smoke run (stubbed) appends its binary to."""
    binary = tmp_path / "tazd"
    binary.write_bytes(b"\x7fELF")
    clean_src = tmp_path / "clean-src"
    clean_src.mkdir()
    smoked: list[Path] = []
    monkeypatch.setattr(dev, "IS_WINDOWS", False)
    monkeypatch.setattr(dev, "daemon_binary", lambda _preset: binary)
    monkeypatch.setattr(dev, "DAEMON_C_DIRS", (clean_src,))
    monkeypatch.setattr(dev, "tool", lambda name: name)
    monkeypatch.setattr(dev.subprocess, "run", _fake_readelf(headers, dynamic))
    monkeypatch.setattr(dev, "_verify_static_smoke", smoked.append)
    return smoked


def test_cmd_verify_static_rejects_a_binary_with_an_interpreter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    smoked = _patch_verify_static(
        tmp_path, monkeypatch, _READELF_HEADERS_DYNAMIC, _READELF_DYNAMIC_SECTION
    )

    with pytest.raises(SystemExit, match="INTERP"):
        dev.cmd_verify_static("linux-musl-release")
    assert smoked == []


def test_cmd_verify_static_rejects_needed_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    smoked = _patch_verify_static(
        tmp_path, monkeypatch, _READELF_HEADERS_STATIC, _READELF_DYNAMIC_SECTION
    )

    with pytest.raises(SystemExit, match=r"libc\.so\.6"):
        dev.cmd_verify_static("linux-musl-release")
    assert smoked == []


def test_cmd_verify_static_rejects_nss_calls_in_daemon_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_verify_static(
        tmp_path, monkeypatch, _READELF_HEADERS_STATIC, _READELF_NO_DYNAMIC_SECTION
    )
    src = tmp_path / "nss-src"
    src.mkdir()
    (src / "user.c").write_text("void f(void) { getpwnam(name); }\n")
    monkeypatch.setattr(dev, "DAEMON_C_DIRS", (src,))

    with pytest.raises(SystemExit, match=r"user\.c:1"):
        dev.cmd_verify_static("linux-musl-release")


def test_cmd_verify_static_passes_a_static_binary_on_to_the_smoke_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    smoked = _patch_verify_static(
        tmp_path, monkeypatch, _READELF_HEADERS_STATIC, _READELF_NO_DYNAMIC_SECTION
    )

    dev.cmd_verify_static("linux-musl-release")

    assert smoked == [tmp_path / "tazd"]
    assert "static link verified" in capsys.readouterr().out


def test_cmd_verify_static_no_smoke_runs_readelf_but_skips_the_smoke_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The aarch64 lane cross-builds on x86_64 and can't execute the binary, so
    # --no-smoke keeps the (cross-arch) readelf checks but skips the run smoke.
    smoked = _patch_verify_static(
        tmp_path, monkeypatch, _READELF_HEADERS_STATIC, _READELF_NO_DYNAMIC_SECTION
    )

    dev.cmd_verify_static("linux-musl-release", smoke=False)

    assert smoked == []
    assert "static link verified" in capsys.readouterr().out


def test_verify_static_smoke_missing_docker_warns_locally_fails_in_ci(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    binary = tmp_path / "tazd"
    binary.write_bytes(b"\x7fELF")
    monkeypatch.setattr(dev.shutil, "which", lambda _name: None)

    monkeypatch.setattr(dev, "IN_CI", False)
    dev._verify_static_smoke(binary)
    assert "skipping" in capsys.readouterr().out

    monkeypatch.setattr(dev, "IN_CI", True)
    with pytest.raises(SystemExit):
        dev._verify_static_smoke(binary)


# --- release-bundle ----------------------------------------------------------


def test_release_artifacts_cover_the_new_musl_arches() -> None:
    assert dev.RELEASE_ARTIFACTS["linux-musl-i686-release"] == "taz-linux-i686"
    assert dev.RELEASE_ARTIFACTS["linux-musl-aarch64-release"] == "taz-linux-aarch64"


def test_release_artifacts_cover_the_mingw_presets() -> None:
    assert dev.RELEASE_ARTIFACTS["mingw-i686-release"] == "taz-windows-x86"
    assert dev.RELEASE_ARTIFACTS["mingw-x86_64-release"] == "taz-windows-x64-legacy"


@pytest.mark.parametrize(
    ("preset", "artifact"),
    [
        ("mingw-i686-release", "taz-windows-x86"),
        ("mingw-x86_64-release", "taz-windows-x64-legacy"),
    ],
)
@pytest.mark.parametrize("on_windows", [False, True])
def test_release_bundle_of_a_mingw_preset_ships_tazd_exe_from_any_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preset: str,
    artifact: str,
    on_windows: bool,
) -> None:
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    monkeypatch.setattr(dev, "IS_WINDOWS", on_windows)
    binary_dir = tmp_path / "daemon" / "build" / preset
    binary_dir.mkdir(parents=True)
    (binary_dir / "tazd.exe").write_bytes(b"MZ fake cross build")
    (tmp_path / "LICENSE").write_text("licence text\n")
    (tmp_path / "THIRD_PARTY_NOTICES").write_text("notices text\n")

    dev.cmd_release_bundle(preset)
    dev.cmd_verify_release_bundle(preset)

    shipped = tmp_path / "out" / "release" / artifact / "tazd.exe"
    assert shipped.read_bytes() == b"MZ fake cross build"


def test_release_bundle_rejects_non_release_preset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dev, "ROOT", tmp_path)

    with pytest.raises(SystemExit, match="not a release preset"):
        dev.cmd_release_bundle("linux-debug")


def test_release_bundle_writes_binary_sha256_license_and_notices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    monkeypatch.setattr(dev, "IS_WINDOWS", False)
    binary_dir = tmp_path / "daemon" / "build" / "linux-musl-release"
    binary_dir.mkdir(parents=True)
    binary = binary_dir / "tazd"
    binary.write_bytes(b"\x7fELF fake static binary")
    (tmp_path / "LICENSE").write_text("licence text\n")
    (tmp_path / "THIRD_PARTY_NOTICES").write_text("notices text\n")

    out_dir = tmp_path / "out" / "release" / "taz-linux-x64"
    out_dir.mkdir(parents=True)
    stale = out_dir / "stale.txt"
    stale.write_text("leftover from a previous bundle\n")

    dev.cmd_release_bundle("linux-musl-release")

    assert not stale.exists()
    assert (out_dir / "tazd").read_bytes() == binary.read_bytes()
    assert (out_dir / "LICENSE").read_text() == "licence text\n"
    assert (out_dir / "THIRD_PARTY_NOTICES").read_text() == "notices text\n"

    expected_digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    sha_line = f"{expected_digest}  tazd\n".encode()
    assert (out_dir / "tazd.sha256").read_bytes() == sha_line

    sha256sum = shutil.which("sha256sum")
    if sha256sum is not None:
        subprocess.run(
            [sha256sum, "-c", "tazd.sha256"],
            cwd=out_dir,
            check=True,
            capture_output=True,
        )


def test_release_bundle_names_windows_artifacts_tazd_exe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    monkeypatch.setattr(dev, "IS_WINDOWS", True)
    binary_dir = tmp_path / "daemon" / "build" / "windows-release"
    binary_dir.mkdir(parents=True)
    binary = binary_dir / "tazd.exe"
    binary.write_bytes(b"MZ fake static binary")
    (tmp_path / "LICENSE").write_text("licence text\n")
    (tmp_path / "THIRD_PARTY_NOTICES").write_text("notices text\n")

    dev.cmd_release_bundle("windows-release")

    out_dir = tmp_path / "out" / "release" / "taz-windows-x64"
    assert (out_dir / "tazd.exe").read_bytes() == binary.read_bytes()

    expected_digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    # LF even when written on Windows: coreutils 8.x `sha256sum -c` rejects CRLF.
    sha_line = f"{expected_digest}  tazd.exe\n".encode()
    assert (out_dir / "tazd.exe.sha256").read_bytes() == sha_line


# --- verify-release-bundle ---------------------------------------------------


def _bundle_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Build a real linux-musl-release bundle via cmd_release_bundle, so the
    verify tests exercise the exact artifact CI would upload."""
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    monkeypatch.setattr(dev, "IS_WINDOWS", False)
    binary_dir = tmp_path / "daemon" / "build" / "linux-musl-release"
    binary_dir.mkdir(parents=True)
    (binary_dir / "tazd").write_bytes(b"\x7fELF fake static binary")
    (tmp_path / "LICENSE").write_text("licence text\n")
    (tmp_path / "THIRD_PARTY_NOTICES").write_text("notices text\n")

    dev.cmd_release_bundle("linux-musl-release")
    return tmp_path / "out" / "release" / "taz-linux-x64"


def test_verify_release_bundle_rejects_non_release_preset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dev, "ROOT", tmp_path)

    with pytest.raises(SystemExit, match="not a release preset"):
        dev.cmd_verify_release_bundle("linux-debug")


def test_verify_release_bundle_passes_on_a_freshly_written_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _bundle_fixture(tmp_path, monkeypatch)

    dev.cmd_verify_release_bundle("linux-musl-release")

    assert "verified" in capsys.readouterr().out


def test_verify_release_bundle_fails_on_missing_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = _bundle_fixture(tmp_path, monkeypatch)
    (out_dir / "tazd.sha256").unlink()

    with pytest.raises(SystemExit, match="sha256"):
        dev.cmd_verify_release_bundle("linux-musl-release")


def test_verify_release_bundle_fails_on_digest_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = _bundle_fixture(tmp_path, monkeypatch)
    # Simulate a binary that was rebuilt after the digest was written.
    (out_dir / "tazd").write_bytes(b"\x7fELF a different binary entirely")

    with pytest.raises(SystemExit, match="does not match"):
        dev.cmd_verify_release_bundle("linux-musl-release")


def test_verify_release_bundle_fails_on_stale_notices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = _bundle_fixture(tmp_path, monkeypatch)
    # Simulate THIRD_PARTY_NOTICES changing in the repo after the bundle shipped.
    (tmp_path / "THIRD_PARTY_NOTICES").write_text("updated notices text\n")

    with pytest.raises(SystemExit, match="THIRD_PARTY_NOTICES"):
        dev.cmd_verify_release_bundle("linux-musl-release")
    assert out_dir.exists()


def test_verify_release_bundle_fails_on_missing_license(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = _bundle_fixture(tmp_path, monkeypatch)
    (out_dir / "LICENSE").unlink()

    with pytest.raises(SystemExit, match="LICENSE"):
        dev.cmd_verify_release_bundle("linux-musl-release")


def test_justfile_verify_release_bundle_does_not_rebundle() -> None:
    """CI runs `just release-bundle` then `just verify-release-bundle` as two
    separate steps so verify checks the artifact the first step produced. If
    the `verify-release-bundle` recipe itself depends on `release-bundle`, it
    silently re-bundles (and re-configures/re-builds) before checking,
    tautologically verifying its own fresh copy instead of the one CI already
    uploaded from the prior step -- defeating the point of a separate check."""
    just = shutil.which("just")
    assert just is not None, "just must be on PATH to run this test"
    result = subprocess.run(
        [just, "--dry-run", "verify-release-bundle", "linux-musl-release"],
        cwd=dev.ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    # `just --dry-run` prints the commands it would run to stderr, not stdout.
    planned = result.stderr

    assert "configure" not in planned
    assert "cmake --build" not in planned
    assert " release-bundle " not in f" {planned} "


# --- THIRD_PARTY_NOTICES covers every musl toolchain -------------------------


def test_third_party_notices_mentions_every_musl_toolchain() -> None:
    notices = (dev.ROOT / "THIRD_PARTY_NOTICES").read_text()
    for toolchain in dev.MUSL_TOOLCHAINS.values():
        assert toolchain.name in notices, (
            f"{toolchain.name} missing from THIRD_PARTY_NOTICES"
        )


def test_third_party_notices_header_scopes_each_runtime() -> None:
    notices = (dev.ROOT / "THIRD_PARTY_NOTICES").read_text(encoding="utf-8")
    header = " ".join(notices.split("\n=====", 2)[1].split())
    # The title underline is the first split; the header text follows it.
    assert (
        "The musl section applies only to the Linux binaries (`taz-linux-x64`, "
        "`taz-linux-i686`, `taz-linux-aarch64`)" in header
    )
    assert "`taz-windows-x64` links the MSVC CRT" in header
    assert (
        "`taz-windows-x86` and `taz-windows-x64-legacy` link the mingw-w64 runtime"
        in header
    )
    assert "compiler-rt's builtins" in header
    assert "Apache-2.0 WITH LLVM-exception" in header
    assert "-- COPYRIGHT (Linux binaries only)\n" in notices


def test_third_party_notices_names_the_pinned_llvm_mingw() -> None:
    notices = (dev.ROOT / "THIRD_PARTY_NOTICES").read_text(encoding="utf-8")
    assert dev.MINGW_TOOLCHAIN.name in notices


# --- notices-check -----------------------------------------------------------

# Trailing blanks and a non-ASCII byte, as the toolchain's own file has.
RUNTIME_NOTICE = (
    "MinGW-w64 runtime licensing\n"
    "========================\n"
    "Copyright (c) 2002 Someone \n"
    " \t \n"
    "Copyright \u00a9 2005 Someone else\n"
).encode()


def _notices_with(
    section_body: bytes,
    *,
    title: str | None = None,
    toolchain: str = "toolchain",
    last: bool = False,
) -> bytes:
    """THIRD_PARTY_NOTICES with the mingw-w64 section holding the line that
    names `toolchain`, then `section_body`; another section follows unless
    `last`."""
    rule = b"=" * 78 + b"\n"
    heading = (title or dev.MINGW_NOTICE_TITLE).encode() + b"\n"
    notices: bytes = (
        b"header\n\n"
        + rule
        + heading
        + rule
        + dev.mingw_notice_section(toolchain, section_body)
    )
    return notices if last else notices + b"\n\n" + rule + b"musl\n" + rule


def _fake_notice_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    notices: bytes,
    *,
    i686: bytes = RUNTIME_NOTICE,
    x86_64: bytes = RUNTIME_NOTICE,
) -> None:
    toolchain = tmp_path / "toolchain"
    for arch, data in (("i686", i686), ("x86_64", x86_64)):
        directory = toolchain / f"{arch}-w64-mingw32" / "share" / "mingw32"
        directory.mkdir(parents=True)
        (directory / "COPYING.MinGW-w64-runtime.txt").write_bytes(data)
    (tmp_path / "THIRD_PARTY_NOTICES").write_bytes(notices)
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    monkeypatch.setattr(dev, "ensure_mingw_toolchain", lambda **_: toolchain)


@pytest.mark.parametrize("last", [False, True])
def test_notices_check_passes_on_a_verbatim_section(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    last: bool,
) -> None:
    _fake_notice_tree(tmp_path, monkeypatch, _notices_with(RUNTIME_NOTICE, last=last))
    dev.cmd_notices_check()
    assert "matches" in capsys.readouterr().out


def test_notices_check_fails_without_the_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The text alone, under another title, is not the scoped section.
    notices = _notices_with(RUNTIME_NOTICE, title="something else")
    _fake_notice_tree(tmp_path, monkeypatch, notices)
    with pytest.raises(SystemExit, match="no section titled"):
        dev.cmd_notices_check()


# The section's first four lines name the toolchain, so the notice's line N
# is the section's line N + 4.
@pytest.mark.parametrize(
    ("old", "new", "line"),
    [
        (b"Someone else", b"Someone Else", 9),
        # A whitespace-trimming editor or hook.
        (b"Someone \n", b"Someone\n", 7),
    ],
)
def test_notices_check_fails_on_an_altered_byte_and_names_the_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    old: bytes,
    new: bytes,
    line: int,
) -> None:
    altered = RUNTIME_NOTICE.replace(old, new)
    assert altered != RUNTIME_NOTICE
    _fake_notice_tree(tmp_path, monkeypatch, _notices_with(altered))
    with pytest.raises(SystemExit, match=f"section line {line} is "):
        dev.cmd_notices_check()


@pytest.mark.parametrize("last", [False, True])
@pytest.mark.parametrize(
    "upstream",
    [
        # A toolchain bump whose notice lost its last or its first line: the
        # longer text still shipped must fail, not pass as containing it.
        RUNTIME_NOTICE.rsplit(b"\n", 2)[0] + b"\n",
        RUNTIME_NOTICE.split(b"\n", 1)[1],
    ],
)
def test_notices_check_fails_when_the_upstream_notice_shrinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upstream: bytes, last: bool
) -> None:
    notices = _notices_with(RUNTIME_NOTICE, last=last)
    _fake_notice_tree(tmp_path, monkeypatch, notices, i686=upstream, x86_64=upstream)
    with pytest.raises(SystemExit, match=r"section (line|extra text)"):
        dev.cmd_notices_check()


@pytest.mark.parametrize(
    "notices",
    [
        _notices_with(RUNTIME_NOTICE + b"\nAn added paragraph.\n"),
        _notices_with(RUNTIME_NOTICE + b"\nAn added paragraph.\n", last=True),
        _notices_with(b"Before the notice.\n" + RUNTIME_NOTICE),
    ],
)
def test_notices_check_fails_on_text_added_to_the_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, notices: bytes
) -> None:
    _fake_notice_tree(tmp_path, monkeypatch, notices)
    with pytest.raises(SystemExit, match="mingw-w64 section of THIRD_PARTY_NOTICES"):
        dev.cmd_notices_check()


def test_notices_check_fails_on_another_toolchains_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notices = _notices_with(RUNTIME_NOTICE, toolchain="llvm-mingw-20250101")
    _fake_notice_tree(tmp_path, monkeypatch, notices)
    with pytest.raises(SystemExit, match=r"section line 3 is .\(llvm-mingw-20250101"):
        dev.cmd_notices_check()


def test_notices_check_does_not_look_past_its_own_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notices = _notices_with(b"gone\n") + RUNTIME_NOTICE
    _fake_notice_tree(tmp_path, monkeypatch, notices)
    with pytest.raises(SystemExit, match="mingw-w64 section of THIRD_PARTY_NOTICES"):
        dev.cmd_notices_check()


def test_first_difference_compares_lines_as_bytes() -> None:
    # Both bytes are invalid UTF-8, so decoded they would look the same.
    why = dev._first_difference(b"a\n b\xff\n", b"a\n b\xfe\n")
    assert why.startswith("line 2 is ")
    assert "\\xfe" in why
    assert "\\xff" in why
    assert dev._first_difference(b"a\n", b"a\nb\n") == "extra text after line 1: 'b\\n'"
    assert (
        dev._first_difference(b"a\nb\n", b"a\n") == "line 2 is missing: expected 'b\\n'"
    )


def test_notices_check_fails_when_the_two_arches_ship_different_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_notice_tree(
        tmp_path,
        monkeypatch,
        _notices_with(RUNTIME_NOTICE),
        i686=RUNTIME_NOTICE + b"i686 only\n",
    )
    with pytest.raises(SystemExit, match="i686 and x86_64"):
        dev.cmd_notices_check()


def test_notices_check_is_a_subcommand(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[bool] = []
    monkeypatch.setattr(dev, "cmd_notices_check", lambda: calls.append(True))
    dev.main(["notices-check"])
    assert calls == [True]


# --- test-py-system (SYSTEM lane) --------------------------------------------


def test_random_password_has_every_class_and_never_repeats() -> None:
    passwords = {dev.random_password() for _ in range(50)}
    assert len(passwords) == 50
    for password in passwords:
        assert len(password) == 24
        assert any(c.islower() for c in password)
        assert any(c.isupper() for c in password)
        assert any(c.isdigit() for c in password)
        assert any(not c.isalnum() for c in password)


def test_system_lane_user_flags_repairs_and_keeps_the_account_type() -> None:
    normal_account = 0x0200
    wanted = 0x0001 | 0x0040 | 0x10000  # script, can't change, never expires
    assert dev.system_lane_user_flags(0) == wanted
    broken = normal_account | 0x0002 | 0x0010 | 0x800000  # disabled, locked, expired
    assert dev.system_lane_user_flags(broken) == normal_account | wanted
    healthy = normal_account | wanted
    assert dev.system_lane_user_flags(healthy) == healthy


class _FakeAccounts:
    """Fakes the NetUser* wrappers and run() for _ensure_system_lane_user."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, get: tuple[int, int | None]
    ) -> None:
        self.get = get
        self.added: list[tuple[str, str]] = []
        self.set: list[tuple[str, int, int]] = []
        self.commands: list[list[str]] = []
        self.add_status = 0
        monkeypatch.setattr(dev, "_net_user_flags", lambda _name: self.get)
        monkeypatch.setattr(dev, "_net_user_add", self._add)
        monkeypatch.setattr(dev, "_net_user_set_dword", self._set)
        monkeypatch.setattr(dev, "run", self._run)

    def _add(self, name: str, password: str) -> tuple[int, int]:
        self.added.append((name, password))
        return self.add_status, 0

    def _set(self, name: str, level: int, value: int) -> int:
        self.set.append((name, level, value))
        return 0

    def _run(self, cmd: Sequence[str | Path], **_kwargs: Any) -> int:
        self.commands.append([str(c) for c in cmd])
        return 0


def test_ensure_system_lane_user_creates_a_missing_account_in_process(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _FakeAccounts(monkeypatch, (2221, None))  # NERR_UserNotFound

    dev._ensure_system_lane_user()

    [(name, password)] = fake.added
    assert name == "taz-runas"
    assert len(password) == 24
    assert fake.set == [("taz-runas", 1017, 0xFFFFFFFF)]  # never expires
    [join] = fake.commands
    assert "Add-LocalGroupMember -SID S-1-5-32-545 -Member taz-runas" in join[-1]
    assert "MemberExists" in join[-1]
    assert not any(password in arg for cmd in fake.commands for arg in cmd)
    printed = capsys.readouterr()
    assert password not in printed.out + printed.err


def test_ensure_system_lane_user_repairs_a_disabled_locked_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flags = 0x0200 | 0x0002 | 0x0010
    fake = _FakeAccounts(monkeypatch, (0, flags))

    dev._ensure_system_lane_user()

    assert fake.added == []
    assert fake.set == [
        ("taz-runas", 1008, dev.system_lane_user_flags(flags)),
        ("taz-runas", 1017, 0xFFFFFFFF),
    ]
    assert len(fake.commands) == 1  # the Users join runs every time


def test_ensure_system_lane_user_leaves_a_healthy_account_flags_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAccounts(monkeypatch, (0, dev.system_lane_user_flags(0x0200)))

    dev._ensure_system_lane_user()

    assert fake.added == []
    assert fake.set == [("taz-runas", 1017, 0xFFFFFFFF)]


def test_ensure_system_lane_user_reports_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAccounts(monkeypatch, (2221, None))
    fake.add_status = 2245
    with pytest.raises(SystemExit, match=r"NetUserAdd returned 2245 \(parm_err 0\)"):
        dev._ensure_system_lane_user()

    _FakeAccounts(monkeypatch, (5, None))
    with pytest.raises(SystemExit, match="NetUserGetInfo returned 5"):
        dev._ensure_system_lane_user()


@pytest.mark.parametrize(
    "wrapper", ["_net_user_add", "_net_user_flags", "_net_user_set_dword"]
)
def test_netapi_wrappers_refuse_off_windows(
    monkeypatch: pytest.MonkeyPatch, wrapper: str
) -> None:
    monkeypatch.setattr(dev.sys, "platform", "linux")
    args: dict[str, tuple[Any, ...]] = {
        "_net_user_add": ("taz-runas", "x"),
        "_net_user_flags": ("taz-runas",),
        "_net_user_set_dword": ("taz-runas", 1017, 0),
    }
    with pytest.raises(OSError, match="Windows-only"):
        getattr(dev, wrapper)(*args[wrapper])


def test_batch_quote_doubles_percent_and_refuses_quotes() -> None:
    assert dev.batch_quote(r"C:\R&D\%x%\a b") == r'"C:\R&D\%%x%%\a b"'
    for bad in ('C:\\a"b', "a\nb", "a\rb"):
        with pytest.raises(ValueError, match="batch-file line"):
            dev.batch_quote(bad)


def test_system_lane_wrapper_quotes_every_path_and_writes_exit_last() -> None:
    text = dev.system_lane_wrapper(
        python=PureWindowsPath(r"C:\R&D\taz\.venv\Scripts\python.exe"),
        launcher=PureWindowsPath(r"C:\R&D\%x%\launch.py"),
        out_dir=PureWindowsPath(r"C:\R&D\%x%"),
    )
    assert text.endswith("\r\n")
    lines = text.split("\r\n")
    assert lines[0] == "@echo off"
    assert lines[1] == (
        r'"C:\R&D\taz\.venv\Scripts\python.exe" -u -B "C:\R&D\%%x%%\launch.py"'
        r' > "C:\R&D\%%x%%\log.txt" 2>&1'
    )
    assert lines[2] == r'echo %ERRORLEVEL% > "C:\R&D\%%x%%\exit.txt"'
    with pytest.raises(ValueError, match="batch-file line"):
        dev.system_lane_wrapper(
            python=PureWindowsPath("C:/py/python.exe"),
            launcher=PureWindowsPath('C:/a"b/launch.py'),
            out_dir=PureWindowsPath("C:/out"),
        )


def test_system_lane_path_problem() -> None:
    assert dev.system_lane_path_problem(PureWindowsPath(r"C:\taz\out\run.cmd")) is None
    assert dev.system_lane_path_problem(PureWindowsPath(r"C:\a b\run.cmd")) == (
        "contains ' '"
    )
    problem = dev.system_lane_path_problem(PureWindowsPath(r"C:\R&D\%x%\run.cmd"))
    assert problem == "contains '%' '&'"


def test_system_lane_launcher_runs_its_command_verbatim(tmp_path: Path) -> None:
    root = tmp_path / "R&D %x% root"
    root.mkdir()
    pid_file = tmp_path / "pid.txt"
    command = [
        "-c",
        "import json, os, sys; "
        "print(json.dumps([os.getcwd(), os.environ['TAZ_X'], sys.argv[1:]])); "
        "sys.exit(3)",
        "-k",
        "a and not b",
        "%x%",
        'quo"te',
    ]
    launcher = tmp_path / "launch.py"
    launcher.write_text(
        dev.system_lane_launcher(
            root=root, pid_file=pid_file, env={"TAZ_X": "1"}, command=command
        )
    )

    result = subprocess.run(
        [sys.executable, str(launcher)], capture_output=True, text=True, check=False
    )

    assert result.returncode == 3, result.stderr
    cwd, taz_x, argv = json.loads(result.stdout)
    assert Path(cwd) == root
    assert taz_x == "1"
    assert argv == ["-k", "a and not b", "%x%", 'quo"te']
    assert dev.read_lane_pid(pid_file) is not None


def test_system_lane_pytest_command_and_env() -> None:
    out = PureWindowsPath(r"C:\taz\out\test-py-system")
    command = dev.system_lane_pytest_command(out, ["-k", "run as"])
    assert command[:5] == ["-m", "pytest", "-m", "system", "-rA"]
    assert rf"--junit-xml={out}\junit.xml" in command
    assert command[-3:] == ["tests\\test_integration.py", "-k", "run as"]
    daemon = PureWindowsPath(r"C:\taz\daemon\build\windows-debug\tazd.exe")
    env = dev.system_lane_env(daemon=daemon, out_dir=out, ci=False)
    assert env["TAZ_DAEMON"] == str(daemon)
    assert env["TAZ_TEST_USER"] == "taz-runas"
    assert env["TEMP"] == env["TMP"] == rf"{out}\tmp"
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert "CI" not in env
    assert dev.system_lane_env(daemon=daemon, out_dir=out, ci=True)["CI"] == "1"


@pytest.mark.parametrize(
    ("argv", "daemon", "timeout", "rest"),
    [
        (["-s"], None, 900, ["-s"]),
        ([], None, 900, []),
        (["--daemon", "x.exe", "--timeout=5", "-k", "a"], "x.exe", 5, ["-k", "a"]),
        (["--timeout", "7", "--", "--daemon"], None, 7, ["--daemon"]),
        (["-k", "x", "--daemon", "y"], None, 900, ["-k", "x", "--daemon", "y"]),
        (["tests", "-s"], None, 900, ["tests", "-s"]),
    ],
)
def test_split_system_lane_args(
    argv: list[str], daemon: str | None, timeout: int, rest: list[str]
) -> None:
    assert dev.split_system_lane_args(argv) == (
        None if daemon is None else Path(daemon),
        timeout,
        rest,
    )


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--daemon"], "--daemon needs a value"),
        (["--timeout", "soon"], "whole number of seconds"),
    ],
)
def test_split_system_lane_args_rejects(argv: list[str], message: str) -> None:
    with pytest.raises(SystemExit, match=message):
        dev.split_system_lane_args(argv)


def test_main_passes_a_leading_pytest_flag_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Path | None, int, list[str]]] = []
    monkeypatch.setattr(dev, "cmd_test_py_system", lambda *args: calls.append(args))
    dev.main(["test-py-system", "-s", "-k", "run as"])
    assert calls == [(None, 900, ["-s", "-k", "run as"])]


def test_is_lane_process_rejects_a_reused_pid() -> None:
    image = r"C:\Python\python.exe"
    assert dev.is_lane_process(image, created=100.0, pid_written=100.5)
    assert dev.is_lane_process(image.upper(), created=100.0, pid_written=100.5)
    assert not dev.is_lane_process(image, created=200.0, pid_written=100.5)
    assert not dev.is_lane_process(r"C:\x\notepad.exe", 100.0, 100.5)


def test_log_follower_relays_chunks_and_joins_split_sequences(tmp_path: Path) -> None:
    log = tmp_path / "log.txt"
    out = io.StringIO()
    follower = dev.LogFollower(log, out)
    follower.pump()  # not created yet
    assert out.getvalue() == ""
    data = "one\r\ntwo é\r\nthree".encode()
    split = data.index(b"\xa9")  # inside "é", and the next \r\n is split too
    log.write_bytes(data[:split])
    follower.pump()
    with log.open("ab") as f:
        f.write(data[split : split + 2])
    follower.pump()
    with log.open("ab") as f:
        f.write(data[split + 2 :])
    follower.pump(final=True)
    assert out.getvalue() == "one\ntwo é\nthree"


def test_read_lane_exit_retries_until_it_parses(tmp_path: Path) -> None:
    f = tmp_path / "exit.txt"
    f.write_text("")
    with pytest.raises(SystemExit):
        dev.read_lane_exit(f, wait=0.3)
    f.write_text("3 \r\n")
    assert dev.read_lane_exit(f) == 3


def test_read_lane_pid(tmp_path: Path) -> None:
    f = tmp_path / "pid.txt"
    assert dev.read_lane_pid(f) is None
    f.write_text("")
    assert dev.read_lane_pid(f) is None
    f.write_text("4242")
    assert dev.read_lane_pid(f) == 4242


class _LaneClock:
    """Drives _wait_for_lane without real time: each sleep advances it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 0.0
        monkeypatch.setattr(dev.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(dev.time, "sleep", self._sleep)

    def _sleep(self, seconds: float) -> None:
        self.now += seconds


def test_wait_for_lane_gives_up_on_a_task_that_never_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _LaneClock(monkeypatch)
    follower = dev.LogFollower(tmp_path / "log.txt", io.StringIO())
    with pytest.raises(SystemExit, match="did not start"):
        dev._wait_for_lane(follower, tmp_path / "pid.txt", tmp_path / "exit.txt", 900)


def test_wait_for_lane_gives_up_on_a_launcher_that_died(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _LaneClock(monkeypatch)
    (tmp_path / "pid.txt").write_text("4242")
    monkeypatch.setattr(dev, "_process_query", lambda _pid: (False, None))
    follower = dev.LogFollower(tmp_path / "log.txt", io.StringIO())
    with pytest.raises(SystemExit, match="exited without an exit code"):
        dev._wait_for_lane(follower, tmp_path / "pid.txt", tmp_path / "exit.txt", 900)


def test_wait_for_lane_times_out_and_relays_the_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _LaneClock(monkeypatch)
    (tmp_path / "pid.txt").write_text("4242")
    (tmp_path / "log.txt").write_text("collected 12 items\n")
    monkeypatch.setattr(dev, "_process_query", lambda _pid: (True, None))
    out = io.StringIO()
    follower = dev.LogFollower(tmp_path / "log.txt", out)
    with pytest.raises(SystemExit, match="timed out after 30s"):
        dev._wait_for_lane(follower, tmp_path / "pid.txt", tmp_path / "exit.txt", 30)
    assert out.getvalue() == "collected 12 items\n"


def test_wait_for_lane_returns_once_exit_txt_exists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock = _LaneClock(monkeypatch)
    exit_file = tmp_path / "exit.txt"

    def query(_pid: int) -> tuple[bool, None]:
        if clock.now >= 5:
            exit_file.write_text("0\r\n")
        return True, None

    (tmp_path / "pid.txt").write_text("4242")
    monkeypatch.setattr(dev, "_process_query", query)
    follower = dev.LogFollower(tmp_path / "log.txt", io.StringIO())
    dev._wait_for_lane(follower, tmp_path / "pid.txt", exit_file, 900)
    assert clock.now < 10


def test_kill_lane_tree_kills_only_the_launcher(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pid_file = tmp_path / "pid.txt"
    pid_file.write_text("4242")
    written = pid_file.stat().st_mtime
    killed: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        killed.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(dev.subprocess, "run", fake_run)
    identities: dict[str, tuple[bool, tuple[str, float] | None]] = {
        "gone": (False, None),
        "unreadable": (True, None),
        "reused": (True, (r"C:\py\python.exe", written + 60)),
        "other image": (True, (r"C:\x\notepad.exe", written - 5)),
        "launcher": (True, (r"C:\py\python.exe", written - 5)),
    }
    for identity in identities.values():
        monkeypatch.setattr(dev, "_process_query", lambda _pid, i=identity: i)
        dev._kill_lane_tree(pid_file)
    assert killed == [["taskkill", "/F", "/T", "/PID", "4242"]]

    dev._kill_lane_tree(tmp_path / "missing.txt")  # no pid file: nothing to do
    assert len(killed) == 1


JUNIT_NO_SKIPS = (
    "<testsuites><testsuite>"
    '<testcase classname="a.B" name="t1"/>'
    "</testsuite></testsuites>"
)
JUNIT_TWO_SKIPS = (
    "<testsuites>"
    "<testsuite>"
    '<testcase classname="a.B" name="t1"><skipped message="x"/></testcase>'
    "</testsuite>"
    "<testsuite><testsuite>"
    '<testcase classname="a.C" name="t2"><skipped/></testcase>'
    '<testcase classname="a.C" name="t3"/>'
    "</testsuite></testsuite>"
    "</testsuites>"
)


def test_skipped_rows() -> None:
    assert dev.skipped_rows(JUNIT_NO_SKIPS) == []
    assert dev.skipped_rows(JUNIT_TWO_SKIPS) == ["a.B::t1", "a.C::t2"]
    assert dev.skipped_rows(
        "<testsuite><testcase name='x'><skipped/></testcase></testsuite>"
    ) == ["::x"]


LANE_ROOT = PureWindowsPath(r"C:\taz")


@pytest.mark.parametrize(
    ("binary_path", "inside"),
    [
        (r'"C:\taz\daemon\build\tazd.exe" --service --port 1', True),
        (r'"C:\taz\a b\tazd.exe" --service', True),
        (r"C:\taz\daemon\tazd.exe --service", True),
        (r'"c:\TAZ\Daemon\tazd.exe"', True),
        (r'"D:\taz\daemon\tazd.exe"', False),
        (r'"C:\taz-scratch\tazd.exe" --service', False),
        (r'"C:\taz\..\Program Files\TAZ\tazd.exe"', False),
        (r'"C:\Program Files\TAZ\tazd.exe" --log C:\taz\log', False),
        ("", False),
    ],
)
def test_service_binary_in_checkout(binary_path: str, inside: bool) -> None:
    assert dev.service_binary_in_checkout(binary_path, LANE_ROOT) is inside


class _FakeSc:
    """sc.exe over one ``tazd`` service that stops and goes when asked."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        binary_path: str | None,
        *,
        stuck: bool = False,
    ) -> None:
        self.binary_path = binary_path
        self.stuck = stuck
        self.state = 4
        self.calls: list[str] = []
        monkeypatch.setattr(dev, "_sc", self)
        monkeypatch.setattr(dev, "SYSTEM_LANE_SERVICE_WAIT", 0.05)

    def __call__(self, *args: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(args[0])
        code, out = 0, ""
        if self.binary_path is None:
            code = 1060
        elif args[0] == "qc":
            out = (
                "        TYPE               : 10  WIN32_OWN_PROCESS\n"
                f"        BINARY_PATH_NAME   : {self.binary_path}\n"
            )
        elif args[0] == "query":
            out = f"        STATE              : {self.state}  WHATEVER\n"
        elif args[0] == "stop" and not self.stuck:
            self.state = 1
        elif args[0] == "delete" and not self.stuck:
            self.binary_path = None
        return subprocess.CompletedProcess(args, code, out, "")


def test_no_leftover_service_is_silent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sc = _FakeSc(monkeypatch, None)
    dev.remove_leftover_service(LANE_ROOT)
    assert sc.calls == ["qc"]
    assert capsys.readouterr().out == ""


def test_leftover_service_from_the_checkout_is_stopped_and_deleted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = r'"C:\taz\daemon\build\tazd.exe" --service --port 1'
    sc = _FakeSc(monkeypatch, path)
    dev.remove_leftover_service(LANE_ROOT)
    assert [c for c in sc.calls if c in ("stop", "delete")] == ["stop", "delete"]
    assert sc.binary_path is None
    assert capsys.readouterr().out == f"removed the leftover tazd service: {path}\n"


def test_service_from_elsewhere_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = r'"C:\Program Files\TAZ\tazd.exe" --service --port 1'
    sc = _FakeSc(monkeypatch, path)
    dev.remove_leftover_service(LANE_ROOT)
    assert sc.calls == ["qc"]
    out = capsys.readouterr().out
    assert path in out
    assert out.count("\n") == 1


def test_leftover_service_that_stays_fails_the_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _FakeSc(monkeypatch, r'"C:\taz\tazd.exe" --service', stuck=True)
    with pytest.raises(SystemExit, match="still exists"):
        dev.remove_leftover_service(LANE_ROOT)


@pytest.mark.parametrize(("windows", "removed"), [(True, [dev.ROOT]), (False, [])])
def test_remove_leftover_service_command(
    monkeypatch: pytest.MonkeyPatch, windows: bool, removed: list[Path]
) -> None:
    calls: list[PurePath] = []
    monkeypatch.setattr(dev, "IS_WINDOWS", windows)
    monkeypatch.setattr(dev, "remove_leftover_service", calls.append)
    dev.main(["remove-leftover-service"])
    assert calls == removed


def test_justfile_removes_the_leftover_service_before_the_system_lane_builds() -> None:
    # A running service holds the tazd.exe the build has to relink. The recipe
    # is Windows-only, so just cannot plan it here.
    text = (dev.ROOT / "justfile").read_text(encoding="utf-8")
    assert re.search(
        r"^test-py-system \*args: _remove-leftover-service \(build preset\)$",
        text,
        re.MULTILINE,
    )
    assert re.search(
        r"^_remove-leftover-service:\n +\{\{ dev \}\} remove-leftover-service$",
        text,
        re.MULTILINE,
    )


@pytest.mark.skipif(os.name == "nt", reason="asserts the off-Windows refusal")
def test_test_py_system_refuses_off_windows(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        dev.cmd_test_py_system(None, 1, [])
    assert raised.value.code == 2
    assert "Windows-only" in capsys.readouterr().err


# --- fuzz ---------------------------------------------------------------------


def test_fuzz_final_coverage_reads_the_last_status_line() -> None:
    output = (
        "#26\tINITED cov: 141 ft: 387 corp: 15/130b exec/s: 0 rss: 34Mb\n"
        "#1003031\tDONE   cov: 250 ft: 1442 corp: 301/31Kb exec/s: 47763\n"
    )
    assert dev.fuzz_final_coverage(output) == 250
    assert dev.fuzz_final_coverage("INFO: Seed: 1\n") is None


def test_an_uninstrumented_fuzz_run_is_below_the_minimum() -> None:
    blind = "#43000000\tDONE   cov: 2 ft: 2 corp: 1/1b exec/s: 700000\n"
    coverage = dev.fuzz_final_coverage(blind)
    assert coverage is not None
    assert coverage < dev.FUZZ_MIN_COVERAGE


# --- libuv-patches -----------------------------------------------------------

REAL_LIBUV_RECIPE = (
    Path(__file__).resolve().parent.parent / "daemon" / "recipes" / "libuv"
)


class LibuvLab:
    """A fake libuv tarball, a copy of the real recipe dir and a scratch tree."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.cache = tmp_path / "cache"
        self.recipe = tmp_path / "recipe"
        self.tree_root = tmp_path / "out" / "libuv-patches"
        self.tree = self.tree_root / "libuv-1.51.0"
        shutil.copytree(
            REAL_LIBUV_RECIPE, self.recipe, ignore=shutil.ignore_patterns("__pycache__")
        )
        # The lab imports a fake tarball, so the real series cannot apply: start empty.
        for patch in (self.recipe / "patches").glob("*.patch"):
            patch.unlink()
        (self.recipe / "conandata.yml").write_text(
            dev.render_libuv_conandata(
                (self.recipe / "conandata.yml").read_text(), "1.51.0-taz.1", []
            ),
            newline="\n",
        )
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w:gz") as tar:
            for name, data in (
                ("libuv-1.51.0/README.md", b"libuv\n"),
                ("libuv-1.51.0/src/unix/core.c", b"int main(void) { return 0; }\n"),
            ):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        self.tarball = payload.getvalue()
        self.sha256 = hashlib.sha256(self.tarball).hexdigest()
        conandata = self.recipe / "conandata.yml"
        conandata.write_text(
            conandata.read_text().replace(
                "27e55cf7083913bfb6826ca78cde9de7647cded648d35f24163f2d31bb9f51cd",
                self.sha256,
            ),
            newline="\n",
        )
        monkeypatch.setattr(dev, "cache_root", lambda: self.cache)
        monkeypatch.setattr(dev, "LIBUV_RECIPE_DIR", self.recipe)
        monkeypatch.setattr(dev, "LIBUV_PATCH_TREE", self.tree_root)
        monkeypatch.setattr(dev, "LIBUV_CHECK_TREE", tmp_path / "out" / "libuv-check")
        monkeypatch.setattr(dev.urllib.request, "urlopen", _no_network)

    def seed_cache(self) -> None:
        directory = self.cache / "libuv"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{self.sha256}.tar.gz").write_bytes(self.tarball)

    def git(self, *args: str) -> str:
        return subprocess.run(
            [dev.tool("git"), *args],
            cwd=self.tree,
            env=dev.libuv_git_env(),
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    def commit_change(self, subject: str = "unix: tweak core") -> None:
        (self.tree / "src" / "unix" / "core.c").write_text(
            "int main(void) { return 1; }\n", newline="\n"
        )
        self.git("commit", "-q", "-a", "-m", subject)

    def patches(self) -> list[str]:
        return sorted(p.name for p in (self.recipe / "patches").glob("*.patch"))

    def recipe_bytes(self) -> dict[str, bytes]:
        return {
            p.relative_to(self.recipe).as_posix(): p.read_bytes()
            for p in sorted(self.recipe.rglob("*"))
            if p.is_file()
        }

    def restore_recipe(self, snapshot: dict[str, bytes]) -> None:
        """Put the recipe dir back to `snapshot`, as a checkout of it would."""
        for path in [p for p in self.recipe.rglob("*") if p.is_file()]:
            if path.relative_to(self.recipe).as_posix() not in snapshot:
                path.unlink()
        for name, data in snapshot.items():
            (self.recipe / name).write_bytes(data)

    def break_first_patch(self) -> None:
        """Change the first patch's context so `git am` can no longer apply it."""
        (patch,) = (self.recipe / "patches").glob("0001-*.patch")
        patch.write_bytes(
            patch.read_bytes().replace(b"-int main(void) { return 0; }", b"-int x;")
        )


@pytest.fixture
def libuv_lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LibuvLab:
    lab = LibuvLab(tmp_path, monkeypatch)
    lab.seed_cache()
    return lab


def test_libuv_patches_import_builds_pristine_tree(libuv_lab: LibuvLab) -> None:
    dev.cmd_libuv_patches("import", force=False)
    assert libuv_lab.git("rev-parse", "pristine") == libuv_lab.git("rev-parse", "HEAD")
    assert libuv_lab.git("status", "--porcelain") == ""
    assert len(libuv_lab.git("log", "--oneline").splitlines()) == 1
    assert (libuv_lab.tree / "src" / "unix" / "core.c").is_file()
    assert not (libuv_lab.tree / "libuv-1.51.0").exists()


def test_libuv_patches_import_unpacks_without_mkdtemp(
    libuv_lab: LibuvLab, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On Windows mkdtemp's owner-only ACL (with OWNER RIGHTS) would follow the
    # renamed tree, and libuv's ACL tests could not restore their fixture.
    def refuse(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("the tarball was unpacked through tempfile.mkdtemp")

    monkeypatch.setattr(dev.tempfile, "mkdtemp", refuse)
    dev.cmd_libuv_patches("import", force=False)
    assert (libuv_lab.tree / "src" / "unix" / "core.c").is_file()
    assert not list(libuv_lab.tree_root.glob("extract.*"))


def test_libuv_patches_import_rejects_checksum_mismatch(
    libuv_lab: LibuvLab, monkeypatch: pytest.MonkeyPatch
) -> None:
    (libuv_lab.cache / "libuv" / f"{libuv_lab.sha256}.tar.gz").unlink()
    served = b"not the tarball"

    class Response(io.BytesIO):
        def __enter__(self) -> Response:
            return self

    monkeypatch.setattr(
        dev.urllib.request, "urlopen", lambda *_a, **_k: Response(served)
    )
    with pytest.raises(SystemExit) as excinfo:
        dev.cmd_libuv_patches("import", force=False)
    message = str(excinfo.value)
    assert libuv_lab.sha256 in message
    assert hashlib.sha256(served).hexdigest() in message
    assert not libuv_lab.tree.exists()
    assert not list((libuv_lab.cache / "libuv").glob("*.tar.gz"))


def test_libuv_patches_import_refuses_dirty_tree_unless_forced(
    libuv_lab: LibuvLab,
) -> None:
    dev.cmd_libuv_patches("import", force=False)
    (libuv_lab.tree / "scratch.txt").write_text("wip")
    with pytest.raises(SystemExit, match="--force"):
        dev.cmd_libuv_patches("import", force=False)
    assert (libuv_lab.tree / "scratch.txt").exists()
    dev.cmd_libuv_patches("import", force=True)
    assert not (libuv_lab.tree / "scratch.txt").exists()
    assert libuv_lab.git("status", "--porcelain") == ""


def test_libuv_patches_import_refuses_unexported_commits(libuv_lab: LibuvLab) -> None:
    dev.cmd_libuv_patches("import", force=False)
    libuv_lab.commit_change()
    with pytest.raises(SystemExit, match="export"):
        dev.cmd_libuv_patches("import", force=False)
    dev.cmd_libuv_patches("export", force=False)
    dev.cmd_libuv_patches("import", force=False)


def test_libuv_patches_round_trips_a_one_commit_series(libuv_lab: LibuvLab) -> None:
    dev.cmd_libuv_patches("import", force=False)
    libuv_lab.commit_change()
    dev.cmd_libuv_patches("export", force=False)

    assert libuv_lab.patches() == ["0001-unix-tweak-core.patch"]
    conandata = (libuv_lab.recipe / "conandata.yml").read_text()
    assert conandata.endswith(
        "patches:\n"
        "  1.51.0-taz.1:\n"
        "    - patch_file: patches/0001-unix-tweak-core.patch\n"
        '      patch_description: "unix: tweak core"\n'
        "      patch_type: portability\n"
    )
    assert conandata.startswith("sources:\n")
    assert libuv_lab.sha256 in conandata
    first = libuv_lab.recipe_bytes()

    dev.cmd_libuv_patches("import", force=True)
    assert len(libuv_lab.git("log", "--oneline").splitlines()) == 2
    assert libuv_lab.git("rev-parse", "pristine") != libuv_lab.git("rev-parse", "HEAD")
    dev.cmd_libuv_patches("export", force=False)
    assert libuv_lab.recipe_bytes() == first


def test_libuv_patches_export_drops_stale_patches_and_keeps_gitkeep(
    libuv_lab: LibuvLab,
) -> None:
    dev.cmd_libuv_patches("import", force=False)
    (libuv_lab.recipe / "patches" / "0009-stale.patch").write_text("stale")
    dev.cmd_libuv_patches("export", force=False)
    assert libuv_lab.patches() == []
    assert (libuv_lab.recipe / "patches" / ".gitkeep").exists()


def test_libuv_patches_empty_series_round_trips_byte_for_byte(
    libuv_lab: LibuvLab,
) -> None:
    before = libuv_lab.recipe_bytes()
    dev.cmd_libuv_patches("import", force=False)
    dev.cmd_libuv_patches("export", force=False)
    assert libuv_lab.recipe_bytes() == before


def test_libuv_conandata_emitter_reproduces_the_checked_in_file() -> None:
    text = (REAL_LIBUV_RECIPE / "conandata.yml").read_text()
    entries = yaml.safe_load(text)["patches"]["1.51.0-taz.1"]
    patches = [(e["patch_file"], e["patch_description"]) for e in entries]
    assert dev.render_libuv_conandata(text, "1.51.0-taz.1", patches) == text


def test_libuv_patches_export_needs_an_imported_tree(libuv_lab: LibuvLab) -> None:
    with pytest.raises(SystemExit, match="import"):
        dev.cmd_libuv_patches("export", force=False)


def test_libuv_patches_failed_import_cannot_export_an_empty_series(
    libuv_lab: LibuvLab,
) -> None:
    dev.cmd_libuv_patches("import", force=False)
    libuv_lab.commit_change()
    dev.cmd_libuv_patches("export", force=False)
    libuv_lab.break_first_patch()
    broken = libuv_lab.recipe_bytes()

    with pytest.raises(SystemExit, match=r"then `just libuv-patches export`"):
        dev.cmd_libuv_patches("import", force=True)
    assert (libuv_lab.tree / ".git" / "rebase-apply").exists()  # left to resolve
    with pytest.raises(SystemExit, match="in progress"):
        dev.cmd_libuv_patches("export", force=False)
    with pytest.raises(SystemExit, match="in progress"):
        dev.cmd_libuv_patches("import", force=False)
    assert libuv_lab.recipe_bytes() == broken

    # Resolve it by re-making the change by hand, as after a libuv bump.
    (libuv_lab.tree / "src" / "unix" / "core.c").write_text(
        "int main(void) { return 1; }\n", newline="\n"
    )
    libuv_lab.git("add", "src/unix/core.c")
    libuv_lab.git("am", "--continue")
    dev.cmd_libuv_patches("export", force=False)
    assert libuv_lab.patches() == ["0001-unix-tweak-core.patch"]
    assert (
        b"-int x;"
        not in (
            libuv_lab.recipe / "patches" / "0001-unix-tweak-core.patch"
        ).read_bytes()
    )


def test_libuv_patches_export_refuses_a_series_changed_since_import(
    libuv_lab: LibuvLab,
) -> None:
    empty = libuv_lab.recipe_bytes()
    dev.cmd_libuv_patches("import", force=False)
    libuv_lab.commit_change()
    dev.cmd_libuv_patches("export", force=False)
    one_patch = libuv_lab.recipe_bytes()
    dev.cmd_libuv_patches("import", force=False)
    libuv_lab.restore_recipe(empty)  # e.g. a checkout of an older branch

    # Each message points at a way out, not at the other command.
    with pytest.raises(SystemExit, match=r"`just libuv-patches --force`"):
        dev.cmd_libuv_patches("export", force=False)
    assert libuv_lab.recipe_bytes() == empty
    dev.cmd_libuv_patches("export", force=True)
    assert libuv_lab.recipe_bytes() == one_patch


def test_libuv_patches_aborted_import_cannot_export_an_empty_series(
    libuv_lab: LibuvLab,
) -> None:
    dev.cmd_libuv_patches("import", force=False)
    libuv_lab.commit_change()
    dev.cmd_libuv_patches("export", force=False)
    libuv_lab.break_first_patch()
    broken = libuv_lab.recipe_bytes()
    with pytest.raises(SystemExit):
        dev.cmd_libuv_patches("import", force=True)
    libuv_lab.git("am", "--abort")  # the way out git's own hint offers

    with pytest.raises(SystemExit, match="delete every patch"):
        dev.cmd_libuv_patches("export", force=False)
    assert libuv_lab.recipe_bytes() == broken
    dev.cmd_libuv_patches("export", force=True)  # dropping it on purpose
    assert libuv_lab.patches() == []


def test_libuv_patches_export_refuses_a_tree_without_a_stamp(
    libuv_lab: LibuvLab,
) -> None:
    dev.cmd_libuv_patches("import", force=False)
    (libuv_lab.tree / ".git" / dev.LIBUV_SERIES_STAMP).unlink()  # an older import
    before = libuv_lab.recipe_bytes()
    with pytest.raises(SystemExit, match="--force"):
        dev.cmd_libuv_patches("export", force=False)
    assert libuv_lab.recipe_bytes() == before


def test_libuv_patches_import_names_a_listed_patch_that_is_missing(
    libuv_lab: LibuvLab,
) -> None:
    dev.cmd_libuv_patches("import", force=False)
    libuv_lab.commit_change()
    dev.cmd_libuv_patches("export", force=False)
    (libuv_lab.recipe / "patches" / "0001-unix-tweak-core.patch").unlink()
    with pytest.raises(SystemExit, match=r"0001-unix-tweak-core\.patch"):
        dev.cmd_libuv_patches("import", force=True)
    assert (libuv_lab.tree / ".git").exists()  # the old tree is kept


def _commit_merge(lab: LibuvLab) -> None:
    lab.git("checkout", "-q", "-b", "side")
    lab.commit_change()
    lab.git("checkout", "-q", "-")
    lab.git("merge", "-q", "--no-ff", "-m", "merge side", "side")


def _commit_new_file(lab: LibuvLab, name: str, data: bytes) -> None:
    (lab.tree / name).write_bytes(data)
    lab.git("add", name)
    lab.git("commit", "-q", "-m", f"add {name}")


def _commit_mode_change(lab: LibuvLab) -> None:
    core = lab.tree / "src" / "unix" / "core.c"
    core.chmod(0o755)  # a no-op on Windows, where git ignores file modes
    lab.git("update-index", "--chmod=+x", "src/unix/core.c")
    lab.git("commit", "-q", "-m", "make core.c executable")


@pytest.mark.parametrize(
    ("make_commit", "error"),
    [
        (
            lambda lab: lab.git("commit", "-q", "--allow-empty", "-m", "No"),
            "changes nothing",
        ),
        (_commit_merge, "merge"),
        (lambda lab: _commit_new_file(lab, "blob.bin", b"\0\1\2"), "binary"),
        (lambda lab: _commit_new_file(lab, "empty.c", b""), "without changing"),
        (_commit_mode_change, "without changing"),
    ],
    ids=["empty", "merge", "binary", "empty-file", "mode-only"],
)
def test_libuv_patches_export_refuses_unappliable_commits_untouched(
    libuv_lab: LibuvLab, make_commit: Callable[[LibuvLab], object], error: str
) -> None:
    dev.cmd_libuv_patches("import", force=False)
    before = libuv_lab.recipe_bytes()
    make_commit(libuv_lab)
    with pytest.raises(SystemExit, match=error):
        dev.cmd_libuv_patches("export", force=False)
    assert libuv_lab.recipe_bytes() == before


def test_libuv_conandata_quotes_descriptions_yaml_would_retype() -> None:
    subjects = ["No", "null", "1.2", "yes", "unix: tweak core", "win: add fallback"]
    text = dev.render_libuv_conandata(
        "sources: {}\npatches:\n",
        "1.51.0-taz.1",
        [(f"patches/{i:04}-x.patch", s) for i, s in enumerate(subjects)],
    )
    loaded = yaml.safe_load(text)["patches"]["1.51.0-taz.1"]
    assert [entry["patch_description"] for entry in loaded] == subjects
    assert "patch_description: No\n" not in text


# --- libuv neutrality check: resolve_taz_guards + `libuv-patches check` ----------


def test_resolve_taz_guards_drops_the_true_branch_and_keeps_the_else() -> None:
    text = "a\n#if TAZ_LEGACY_FALLBACKS\nnew\n#else\nold\n#endif\nb\n"
    assert dev.resolve_taz_guards(text) == "a\nold\nb\n"


@pytest.mark.parametrize(
    "opener",
    [
        "#if TAZ_LEGACY_FALLBACKS",
        "#ifdef TAZ_LEGACY_FALLBACKS",
        "#if defined(TAZ_LEGACY_FALLBACKS)",
        "  #  if defined( TAZ_LEGACY_FALLBACKS )  /* why */",
        "#ifdef TAZ_LEGACY_FALLBACKS // why",
    ],
)
def test_resolve_taz_guards_accepts_every_guard_form(opener: str) -> None:
    text = f"{opener}\nnew\n#endif /* TAZ_LEGACY_FALLBACKS */\nx\n"
    assert dev.resolve_taz_guards(text) == "x\n"


def test_resolve_taz_guards_counts_other_conditionals_for_nesting() -> None:
    text = (
        "#ifdef TAZ_LEGACY_FALLBACKS\n"
        "#if FOO\n"
        "#else\n"
        "#endif\n"
        "new\n"
        "#else\n"
        "#if BAR\n"
        "old\n"
        "#else\n"
        "older\n"
        "#endif\n"
        "#endif\n"
    )
    assert dev.resolve_taz_guards(text) == "#if BAR\nold\n#else\nolder\n#endif\n"


def test_resolve_taz_guards_nests_force_legacy_in_legacy_fallbacks() -> None:
    text = (
        "#if TAZ_LEGACY_FALLBACKS\n"
        "fallback\n"
        "#if TAZ_FORCE_LEGACY\n"
        "forced\n"
        "#endif\n"
        "#else\n"
        "upstream\n"
        "#endif\n"
    )
    assert dev.resolve_taz_guards(text) == "upstream\n"


def test_resolve_taz_guards_is_the_identity_without_the_macros() -> None:
    text = "#if A\r\nx\r\n#elif B\r\ny\r\n#else\r\nz\r\n#endif\r\n\x0c\nno newline"
    assert dev.resolve_taz_guards(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "#ifndef TAZ_LEGACY_FALLBACKS\nx\n#endif\n",
        "#if !defined(TAZ_LEGACY_FALLBACKS)\nx\n#endif\n",
        "#if TAZ_LEGACY_FALLBACKS\nx\n#elif FOO\ny\n#endif\n",
        "#if TAZ_LEGACY_FALLBACKS && FOO\nx\n#endif\n",
        "#define TAZ_LEGACY_FALLBACKS 1\n",
        "int x; /* TAZ_FORCE_LEGACY */\n",
        'const char *s = "TAZ_LEGACY_FALLBACKS";\n',
        "#if TAZ_LEGACY_FALLBACKS\nx\n",
        "#if TAZ_FORCE_LEGACY\nx\n#endif\n",
        "#if TAZ_LEGACY_FALLBACKS\n#else\n#if TAZ_FORCE_LEGACY\n#endif\n#endif\n",
        "#endif\n",
        "#if TAZ_LEGACY_FALLBACKS\n#if TAZ_LEGACY_FALLBACKS\n#endif\n#endif\n",
        # a second comment cannot hide a condition between the two
        "#if TAZ_LEGACY_FALLBACKS /* a */ || 1 /* b */\nx\n#endif\n",
        # a guard inside a block comment is no guard to the compiler
        "/* c\n#if TAZ_LEGACY_FALLBACKS\n*/\nevil();\n/*\n#endif\n*/\n",
        # nor is one on a line a backslash joins to a // comment
        "// a \\\n#if TAZ_LEGACY_FALLBACKS\nevil();\n// b \\\n#endif\n",
    ],
)
def test_resolve_taz_guards_rejects_everything_else(text: str) -> None:
    with pytest.raises(ValueError, match=r"line \d+"):
        dev.resolve_taz_guards(text)


@pytest.mark.parametrize(
    "text",
    [
        "/*\n#endif\n#if X\n*/\nx\n",
        "// one \\\n#endif\nx\n",
        "#define M(a) \\\n  a\n#if X\n#endif\n",
    ],
)
def test_resolve_taz_guards_ignores_directives_the_compiler_does_not_see(
    text: str,
) -> None:
    assert dev.resolve_taz_guards(text) == text


def test_resolve_taz_guards_skips_comment_markers_in_literals() -> None:
    text = (
        'const char* s = "/*";\n'
        "char c = '\"';\n"
        "#if TAZ_LEGACY_FALLBACKS\n"
        "new\n"
        "#endif\n"
        "end */\n"
    )
    assert (
        dev.resolve_taz_guards(text)
        == 'const char* s = "/*";\nchar c = \'"\';\nend */\n'
    )


def _commit_files(lab: LibuvLab, files: dict[str, str], subject: str = "s") -> None:
    for name, content in files.items():
        path = lab.tree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, newline="\n")
    lab.git("add", "--all")
    lab.git("commit", "-q", "-m", subject)


def _export_files(lab: LibuvLab, files: dict[str, str]) -> None:
    """Commit `files` in the scratch tree and export them as the series."""
    _commit_files(lab, files)
    dev.cmd_libuv_patches("export", force=False)


GUARDED_CORE = (
    "#if TAZ_LEGACY_FALLBACKS\n"
    "int main(void) { return 2; }\n"
    "#else\n"
    "int main(void) { return 0; }\n"
    "#endif\n"
)


def test_libuv_patches_check_passes_on_an_empty_series(
    libuv_lab: LibuvLab, capsys: pytest.CaptureFixture[str]
) -> None:
    dev.cmd_libuv_patches("check", force=False)
    out = capsys.readouterr().out
    assert "0 patches, 0 files" in out
    assert "0 guard regions" in out


def test_libuv_patches_check_passes_a_guarded_region(
    libuv_lab: LibuvLab, capsys: pytest.CaptureFixture[str]
) -> None:
    dev.cmd_libuv_patches("import", force=False)
    _export_files(libuv_lab, {"src/unix/core.c": GUARDED_CORE})
    capsys.readouterr()
    dev.cmd_libuv_patches("check", force=False)
    out = capsys.readouterr().out
    assert "1 patches, 1 files" in out
    assert "1 guard regions" in out


def test_libuv_patches_check_applies_the_recipe_series_not_the_scratch_tree(
    libuv_lab: LibuvLab, capsys: pytest.CaptureFixture[str]
) -> None:
    dev.cmd_libuv_patches("import", force=False)
    _export_files(libuv_lab, {"src/unix/core.c": GUARDED_CORE})
    # A reset scratch tree, then an unexported unguarded edit: neither counts.
    libuv_lab.git("reset", "-q", "--hard", dev.LIBUV_PRISTINE_TAG)
    libuv_lab.commit_change()
    capsys.readouterr()
    dev.cmd_libuv_patches("check", force=False)
    assert "1 patches, 1 files" in capsys.readouterr().out


def test_libuv_patches_check_names_the_edited_upstream_line(
    libuv_lab: LibuvLab,
) -> None:
    dev.cmd_libuv_patches("import", force=False)
    libuv_lab.commit_change()
    dev.cmd_libuv_patches("export", force=False)
    with pytest.raises(SystemExit, match=r"src/unix/core\.c.*line 1"):
        dev.cmd_libuv_patches("check", force=False)


def test_libuv_patches_check_rejects_a_new_file(libuv_lab: LibuvLab) -> None:
    dev.cmd_libuv_patches("import", force=False)
    _export_files(libuv_lab, {"src/win/new.c": "int x;\n"})
    with pytest.raises(SystemExit, match=r"src/win/new\.c"):
        dev.cmd_libuv_patches("check", force=False)


def test_libuv_patches_check_reports_a_bad_guard_with_the_file(
    libuv_lab: LibuvLab,
) -> None:
    dev.cmd_libuv_patches("import", force=False)
    _export_files(libuv_lab, {"src/unix/core.c": "#ifndef TAZ_FORCE_LEGACY\n#endif\n"})
    with pytest.raises(SystemExit, match=r"src/unix/core\.c: line 1"):
        dev.cmd_libuv_patches("check", force=False)


# ---------------------------------------------------------------------------
# just libuv-test
# ---------------------------------------------------------------------------
TAP_SAMPLE = """\
ok 1 - platform_output
not ok 2 - tcp_open
    # stderr noise
ok 3 - udp_send # SKIP no network
ok 4 - loop_alive
"""


def test_libuv_test_variants_come_from_the_recipe() -> None:
    assert dev.libuv_test_variants() == {
        "stock": {},
        "legacy": {"TAZ_LEGACY_FALLBACKS": "1", "PSAPI_VERSION": "1"},
        "forced": {
            "TAZ_LEGACY_FALLBACKS": "1",
            "PSAPI_VERSION": "1",
            "TAZ_FORCE_LEGACY": "1",
        },
    }


def test_libuv_test_variants_follow_an_edited_recipe(libuv_lab: LibuvLab) -> None:
    conanfile = libuv_lab.recipe / "conanfile.py"
    text = conanfile.read_text()
    assert text.count('"PSAPI_VERSION": "1",') == 1
    conanfile.write_text(text.replace('"PSAPI_VERSION": "1",', ""))
    assert dev.libuv_test_variants()["legacy"] == {"TAZ_LEGACY_FALLBACKS": "1"}


def test_libuv_test_variants_need_the_recipe_literal(libuv_lab: LibuvLab) -> None:
    conanfile = libuv_lab.recipe / "conanfile.py"
    conanfile.write_text(conanfile.read_text().replace("TAZ_DEFINES", "OTHER"))
    with pytest.raises(SystemExit, match="TAZ_DEFINES"):
        dev.libuv_test_variants()


def test_parse_libuv_tap_reads_pass_fail_and_skip() -> None:
    assert dev.parse_libuv_tap(TAP_SAMPLE) == {
        "platform_output": "pass",
        "tcp_open": "fail",
        "udp_send": "skip",
        "loop_alive": "pass",
    }


@pytest.mark.parametrize(
    ("status", "output", "result"),
    [
        (0, "ok 1 - t\n", "pass"),
        (7, "ok 1 - t # SKIP why\n", "skip"),
        (1, "not ok 1 - t\n", "fail"),
        # the exit status and the TAP line must agree
        (0xC0000005, "ok 1 - t\n", "fail"),
        (0, "ok 1 - t # SKIP why\n", "fail"),
        (7, "ok 1 - t\n", "fail"),
        # no TAP line for this test: a crash or a timeout
        (0, "", "fail"),
        (-1, "ok 1 - other\n# timed out\n", "fail"),
    ],
)
def test_libuv_test_result_needs_tap_and_status_to_agree(
    status: int, output: str, result: str
) -> None:
    assert dev.libuv_test_result("t", status, output) == result


def test_libuv_test_verdict_accepts_listed_failures_only() -> None:
    results = {"a": "fail", "b": "fail", "c": "pass"}
    assert dev.libuv_test_verdict(results, frozenset({"a"})) == (["b"], [])
    assert dev.libuv_test_verdict(results, frozenset({"a", "b"})) == ([], [])


def test_libuv_test_verdict_fails_a_flake_the_baseline_did_not_have() -> None:
    results = {"a": "flaky", "b": "flaky"}
    assert dev.libuv_test_verdict(results, frozenset()) == (["a", "b"], [])
    baseline = {"a": "flaky", "b": "pass"}
    assert dev.libuv_test_verdict(results, frozenset(), baseline) == (["b"], ["b"])
    assert dev.libuv_test_verdict(results, frozenset({"b"}), baseline) == ([], [])


def test_libuv_test_verdict_lists_regressions_against_the_baseline() -> None:
    results = {"a": "fail", "b": "fail", "c": "pass", "d": "skip"}
    baseline = {"a": "pass", "b": "fail", "c": "pass", "d": "pass", "e": "pass"}
    assert dev.libuv_test_verdict(results, frozenset(), baseline) == (
        ["a", "b", "d", "e"],
        ["a", "d", "e"],
    )
    assert dev.libuv_test_verdict(results, frozenset({"a", "d"}), baseline) == (
        ["b", "e"],
        ["e"],
    )


def test_libuv_test_extras_lists_what_the_baseline_lacks() -> None:
    results = {"a": "pass", "z_taz": "pass", "m_taz": "skip"}
    assert dev.libuv_test_extras(results, {"a": "pass"}) == ["m_taz", "z_taz"]
    assert dev.libuv_test_extras(results, dict(results)) == []


def test_libuv_test_extras_is_empty_without_a_baseline() -> None:
    assert dev.libuv_test_extras({"a": "pass"}, None) == []


def test_libuv_test_verdict_fails_an_extra_without_calling_it_a_regression() -> None:
    results = {"a": "pass", "extra": "fail"}
    assert dev.libuv_test_verdict(results, frozenset(), {"a": "pass"}) == (
        ["extra"],
        [],
    )
    assert dev.libuv_test_verdict(
        {"a": "pass", "extra": "pass"}, frozenset(), {"a": "pass"}
    ) == (
        [],
        [],
    )


class LibuvTestRun:
    """Stands in for the logged subprocess runners and records each command.

    `outcomes` maps a test name to the results of its successive runs
    ("pass", "fail", "skip", or "crash": exit 0xC0000005 after an ok line);
    a test with no entry passes. `reaps` records, for each sweep for leftover
    processes, the test it followed ([] for none), and `leaks` maps a test name
    to the pids its sweep reports.
    """

    def __init__(self, names: Sequence[str] = ("loop_alive", "tcp_open")) -> None:
        self.names = list(names)
        self.outcomes: dict[str, list[str]] = {}
        self.commands: list[list[str]] = []
        self.cwds: list[Path] = []
        self.fail_phase: str | None = None
        self.list_status = 0
        self.reaps: list[list[str]] = []
        self.leaks: dict[str, list[int]] = {}

    def phase(self, log: Path, cmd: Sequence[str | Path], cwd: Path) -> int:
        self.commands.append([str(c) for c in cmd])
        log.touch()
        return 1 if log.stem == self.fail_phase else 0

    def capture(
        self, log: Path, cmd: Sequence[str | Path], cwd: Path
    ) -> tuple[int, str]:
        words = [str(c) for c in cmd]
        self.commands.append(words)
        self.cwds.append(cwd)
        log.touch()
        if words[1:] == ["--list"]:
            listing = "".join(f"{n}\n" for n in self.names)
            return self.list_status, listing.replace(
                "tcp_open\n", "tcp_open (helpers: x)\n"
            )
        (name,) = words[1:]
        queue = self.outcomes.get(name, [])
        outcome = queue.pop(0) if queue else "pass"
        return {
            "pass": (0, f"ok 1 - {name}\n"),
            "skip": (7, f"ok 1 - {name} # SKIP\n"),
            "fail": (1, f"not ok 1 - {name}\n"),
            "crash": (0xC0000005, f"ok 1 - {name}\n"),
        }[outcome]

    def reap(self, runner: Path) -> list[int]:
        after = self.commands[-1][1:] if self.commands else []
        self.reaps.append(after)
        return self.leaks.pop(after[0], []) if after else []

    def runs_of(self, name: str) -> int:
        return sum(c[1:] == [name] for c in self.commands)


@pytest.fixture
def libuv_test_run(
    libuv_lab: LibuvLab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> LibuvTestRun:
    monkeypatch.setattr(dev, "LIBUV_TEST_TREE", tmp_path / "out" / "libuv-test")
    monkeypatch.setattr(dev, "LIBUV_TEST_ACCEPTED", {})
    run = LibuvTestRun()
    monkeypatch.setattr(dev, "_libuv_test_log", run.phase)
    monkeypatch.setattr(dev, "_libuv_test_capture", run.capture)
    monkeypatch.setattr(dev, "_libuv_test_reap", run.reap)
    return run


def _libuv_test(variant: str = "stock", **kwargs: Any) -> None:
    options: dict[str, Any] = {"build_only": False, "baseline": None, "jobs": None}
    dev.cmd_libuv_test(variant, **{**options, **kwargs})


def _configure_command(run: LibuvTestRun) -> list[str]:
    return next(c for c in run.commands if "-S" in c)


def _results(tmp_path: Path, variant: str = "stock") -> dict[str, str]:
    path = tmp_path / "out" / "libuv-test" / variant / "results.json"
    results: dict[str, str] = json.loads(path.read_text())
    return results


@pytest.mark.parametrize(
    ("variant", "defines"),
    [
        ("stock", None),
        ("legacy", "-DTAZ_LEGACY_FALLBACKS=1 -DPSAPI_VERSION=1"),
        (
            "forced",
            "-DTAZ_LEGACY_FALLBACKS=1 -DPSAPI_VERSION=1 -DTAZ_FORCE_LEGACY=1",
        ),
    ],
)
def test_libuv_test_configure_carries_the_variant_defines(
    libuv_test_run: LibuvTestRun, variant: str, defines: str | None
) -> None:
    _libuv_test(variant, build_only=True)
    configure = _configure_command(libuv_test_run)
    flags = [w for w in configure if w.startswith("-DCMAKE_C_FLAGS_INIT=")]
    assert flags == ([] if defines is None else [f"-DCMAKE_C_FLAGS_INIT={defines}"])
    assert "-DLIBUV_BUILD_TESTS=ON" in configure
    assert "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON" in configure


def test_libuv_test_unpacks_the_series_into_the_variant_directory(
    libuv_test_run: LibuvTestRun, tmp_path: Path
) -> None:
    _libuv_test("legacy", build_only=True, jobs=3)
    variant_dir = tmp_path / "out" / "libuv-test" / "legacy"
    assert (variant_dir / "src" / "README.md").is_file()
    assert (variant_dir / "configure.log").is_file()
    assert (variant_dir / "build.log").is_file()
    build = next(c for c in libuv_test_run.commands if "--build" in c)
    assert build[-2:] == ["--parallel", "3"]
    assert not any(Path(c[0]).stem == "uv_run_tests_a" for c in libuv_test_run.commands)


def _git_tree(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    env = dev.libuv_git_env()
    git = dev.tool("git")
    subprocess.run([git, "init", "-q", str(path)], check=True, env=env)
    (path / "tracked.c").write_text("x")
    subprocess.run([git, "-C", str(path), "add", "tracked.c"], check=True, env=env)
    subprocess.run(
        [git, "-C", str(path), "commit", "-q", "-m", "c"], check=True, env=env
    )


def test_libuv_test_clean_restores_the_applied_tree(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _git_tree(src)
    (src / "tracked.c").write_text("edited")
    leftover = src / "test_file"
    leftover.write_text("x")
    leftover.chmod(0o444)
    (src / "sub" / "empty").mkdir(parents=True)
    (src / "sub" / "nested").write_text("x")
    dev._libuv_test_clean(src)
    assert sorted(p.name for p in src.iterdir() if p.name != ".git") == ["tracked.c"]
    assert (src / "tracked.c").read_text() == "x"


def test_libuv_test_clean_removes_an_empty_directory(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _git_tree(src)
    (src / "fixture_dir").mkdir()
    dev._libuv_test_clean(src)
    assert not (src / "fixture_dir").exists()


def test_libuv_test_clean_refuses_a_tree_without_its_own_git(tmp_path: Path) -> None:
    outer = tmp_path / "outer"
    _git_tree(outer)
    (outer / "tracked.c").write_text("uncommitted")
    src = outer / "src"
    src.mkdir()
    with pytest.raises(SystemExit, match="not the unpacked libuv tree"):
        dev._libuv_test_clean(src)
    assert (outer / "tracked.c").read_text() == "uncommitted"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX directory modes")
def test_libuv_test_clean_leaves_what_a_link_points_to_alone(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _git_tree(src)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("x")
    outside.chmod(0o555)
    (src / "link").symlink_to(outside)
    stuck = src / "stuck"
    stuck.mkdir()
    (stuck / "file").write_text("x")
    stuck.chmod(0o555)  # git clean alone cannot empty it
    try:
        dev._libuv_test_clean(src)
        assert not (src / "link").exists() and not stuck.exists()
        assert (outside / "keep").is_file()
        assert outside.stat().st_mode & 0o777 == 0o555
    finally:
        outside.chmod(0o755)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX directory modes")
@pytest.mark.parametrize("windows", [True, False])
def test_libuv_test_clean_resets_the_acls_on_windows_before_its_last_try(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, windows: bool
) -> None:
    # A test killed between its `icacls /deny` and its reset leaves a file only
    # an ACL reset frees; a read-only directory stands in for it here.
    src = tmp_path / "src"
    _git_tree(src)
    stuck = src / "stuck"
    stuck.mkdir()
    (stuck / "file").write_text("x")
    stuck.chmod(0o555)
    monkeypatch.setattr(dev, "IS_WINDOWS", windows)
    real_run = subprocess.run
    icacls: list[list[str]] = []

    def run(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        if cmd[0] == "icacls":
            icacls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(dev.subprocess, "run", run)
    try:
        dev._libuv_test_clean(src)
    finally:
        if stuck.exists():
            stuck.chmod(0o755)
    assert not stuck.exists()
    expected = [["icacls", str(src), "/reset", "/T", "/C", "/Q"]] if windows else []
    assert icacls == expected

    # A tree the first `git clean` empties never gets that far.
    (src / "fixture").write_text("x")
    dev._libuv_test_clean(src)
    assert icacls == expected


@pytest.mark.parametrize("phase", ["configure", "build"])
def test_libuv_test_names_the_log_of_a_failed_phase(
    libuv_test_run: LibuvTestRun, phase: str
) -> None:
    libuv_test_run.fail_phase = phase
    with pytest.raises(SystemExit, match=rf"{phase}\.log"):
        _libuv_test()


def test_libuv_test_runs_each_listed_test_alone_from_the_source_tree(
    libuv_test_run: LibuvTestRun,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cleaned: list[Path] = []
    monkeypatch.setattr(dev, "_libuv_test_clean", cleaned.append)
    libuv_test_run.names = ["loop_alive", "tcp_open", "udp_send"]
    libuv_test_run.outcomes = {"udp_send": ["skip"]}
    _libuv_test()
    src = tmp_path / "out" / "libuv-test" / "stock" / "src"
    runs = [
        c[1:] for c in libuv_test_run.commands if Path(c[0]).stem == "uv_run_tests_a"
    ]
    assert runs == [["--list"], ["loop_alive"], ["tcp_open"], ["udp_send"]]
    assert set(libuv_test_run.cwds) == {src}
    assert cleaned == [src] * 4  # before each test and once at the end
    assert _results(tmp_path) == {
        "loop_alive": "pass",
        "tcp_open": "pass",
        "udp_send": "skip",
    }
    out = capsys.readouterr().out
    assert (
        "libuv-test stock: 2 passed, 0 failed, 0 flaky, 1 skipped (0 accepted)" in out
    )
    assert "regressions vs baseline: none" in out


def test_libuv_test_fails_a_flake_without_a_baseline(
    libuv_test_run: LibuvTestRun, tmp_path: Path
) -> None:
    libuv_test_run.outcomes = {"tcp_open": ["fail", "pass"]}
    with pytest.raises(SystemExit, match="failing tests: tcp_open"):
        _libuv_test()
    assert libuv_test_run.runs_of("tcp_open") == 2
    assert _results(tmp_path)["tcp_open"] == "flaky"


def test_libuv_test_tolerates_a_flake_the_baseline_shares(
    libuv_test_run: LibuvTestRun, tmp_path: Path
) -> None:
    baseline = tmp_path / "stock.json"
    baseline.write_text(json.dumps({"loop_alive": "pass", "tcp_open": "flaky"}))
    libuv_test_run.outcomes = {"tcp_open": ["fail", "pass"]}
    _libuv_test("legacy", baseline=baseline)


def test_libuv_test_exits_nonzero_on_a_confirmed_failure(
    libuv_test_run: LibuvTestRun,
) -> None:
    libuv_test_run.outcomes = {"tcp_open": ["fail", "fail"]}
    with pytest.raises(SystemExit, match="failing tests: tcp_open"):
        _libuv_test()


def test_libuv_test_fails_a_crash_after_an_ok_line(
    libuv_test_run: LibuvTestRun,
) -> None:
    libuv_test_run.outcomes = {"tcp_open": ["crash", "crash"]}
    with pytest.raises(SystemExit, match="failing tests: tcp_open"):
        _libuv_test()


@pytest.mark.parametrize("variant", ["stock", "*"])
def test_libuv_test_tolerates_an_accepted_failure(
    libuv_test_run: LibuvTestRun,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    variant: str,
) -> None:
    key = (dev.platform.system(), "native", variant)
    accepted = {key: frozenset({"tcp_open", "gone"})}
    monkeypatch.setattr(dev, "LIBUV_TEST_ACCEPTED", accepted)
    libuv_test_run.outcomes = {"tcp_open": ["fail", "fail"]}
    _libuv_test()
    assert "1 failed, 0 flaky, 0 skipped (1 accepted)" in capsys.readouterr().out


def test_libuv_test_reports_an_accepted_test_that_passed(
    libuv_test_run: LibuvTestRun,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    accepted = {(dev.platform.system(), "native", "stock"): frozenset({"tcp_open"})}
    monkeypatch.setattr(dev, "LIBUV_TEST_ACCEPTED", accepted)
    _libuv_test()
    assert "accepted but passed: tcp_open" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("outcome", "names"),
    [
        (["fail", "fail"], ["loop_alive", "tcp_open"]),
        (["skip"], ["loop_alive", "tcp_open"]),
        (["pass"], ["loop_alive"]),  # tcp_open missing from this build
    ],
)
def test_libuv_test_flags_a_regression_against_the_baseline(
    libuv_test_run: LibuvTestRun,
    tmp_path: Path,
    outcome: list[str],
    names: list[str],
) -> None:
    baseline = tmp_path / "stock.json"
    baseline.write_text(json.dumps({"loop_alive": "pass", "tcp_open": "pass"}))
    libuv_test_run.names = names
    libuv_test_run.outcomes = {"tcp_open": outcome}
    with pytest.raises(SystemExit, match="failing tests: tcp_open"):
        _libuv_test("legacy", baseline=baseline)


def test_libuv_test_reports_the_tests_the_baseline_lacks(
    libuv_test_run: LibuvTestRun,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    baseline = tmp_path / "stock.json"
    baseline.write_text(json.dumps({"loop_alive": "pass"}))
    _libuv_test("legacy", baseline=baseline)
    out = capsys.readouterr().out
    assert "regressions vs baseline: none; not in baseline: 1 (tcp_open);" in out


def test_libuv_test_says_when_the_baseline_lacks_nothing(
    libuv_test_run: LibuvTestRun,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    baseline = tmp_path / "stock.json"
    baseline.write_text(json.dumps({"loop_alive": "pass", "tcp_open": "pass"}))
    _libuv_test("legacy", baseline=baseline)
    assert "not in baseline: none;" in capsys.readouterr().out


def test_libuv_test_summary_is_unchanged_without_a_baseline(
    libuv_test_run: LibuvTestRun, capsys: pytest.CaptureFixture[str]
) -> None:
    _libuv_test()
    assert "not in baseline" not in capsys.readouterr().out


def test_libuv_test_needs_an_existing_baseline(
    libuv_test_run: LibuvTestRun, tmp_path: Path
) -> None:
    with pytest.raises(SystemExit, match=r"baseline.*missing\.json"):
        _libuv_test("legacy", baseline=tmp_path / "missing.json")
    assert libuv_test_run.commands == []


@pytest.mark.parametrize(("status", "names"), [(1, ["loop_alive"]), (0, [])])
def test_libuv_test_fails_when_the_runner_lists_nothing(
    libuv_test_run: LibuvTestRun, status: int, names: list[str]
) -> None:
    libuv_test_run.list_status = status
    libuv_test_run.names = names
    with pytest.raises(SystemExit, match="--list"):
        _libuv_test()


def test_libuv_test_capture_logs_and_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "run.log"
    status, output = dev._libuv_test_capture(
        log, [sys.executable, "-c", "print('ok 1 - t')"], tmp_path
    )
    assert (status, output.strip()) == (0, "ok 1 - t")
    monkeypatch.setattr(dev, "LIBUV_TEST_RUN_TIMEOUT", 0.5)
    status, output = dev._libuv_test_capture(
        log, [sys.executable, "-c", "import time; time.sleep(5)"], tmp_path
    )
    assert status == -1 and "timed out" in output
    assert log.read_text().count("$ ") == 2
    assert not list(tmp_path.glob("capture.*"))


def test_libuv_test_reaps_before_the_run_and_after_every_test(
    libuv_test_run: LibuvTestRun,
) -> None:
    libuv_test_run.leaks = {"tcp_open": [4242]}
    _libuv_test()
    assert libuv_test_run.reaps == [[], ["loop_alive"], ["tcp_open"]]
    log = dev.LIBUV_TEST_TREE / "stock" / "run.log"
    assert "# killed what tcp_open left running: [4242]" in log.read_text()


@pytest.mark.skipif(sys.platform == "win32", reason="runs a copy of a POSIX binary")
def test_libuv_test_reap_kills_only_the_runner_binary(tmp_path: Path) -> None:
    sleep = shutil.which("sleep")
    assert sleep is not None
    runner = tmp_path / "uv_run_tests_a"
    shutil.copy2(sleep, runner)
    leaked = subprocess.Popen([runner, "60"])
    other = subprocess.Popen([sleep, "60"])
    try:
        assert dev._libuv_test_reap(runner) == [leaked.pid]
        leaked.wait(timeout=10)
        assert other.poll() is None
        assert dev._libuv_test_reap(runner) == []
    finally:
        for proc in (leaked, other):
            proc.kill()
            proc.wait()


# --- libuv-imports -----------------------------------------------------------

LIBUV_DUMP = """\
Dump of file out\\libuv-test\\stock\\build\\libuv.lib

Archive member name at 8E: uv-util.obj/

COFF SYMBOL TABLE
000 00000000 SECT1  notype ()    External     | uv_uptime
001 00000000 UNDEF  notype       External     | __imp_GetTickCount64
002 00000000 UNDEF  notype       External     | SystemFunction036
003 00000000 UNDEF  notype ()    External     | _Foo@8
004 00000000 UNDEF  notype       External     | __imp__AcquireSRWLockExclusive@4
005 00000000 ABS    notype       Static       | @comp.id
"""


def _undef_rows(*symbols: str) -> str:
    return "".join(
        f"00{i} 00000000 UNDEF  notype       External     | {symbol}\n"
        for i, symbol in enumerate(symbols)
    )


def _coff_lib(machine: int, *, linker_members: bool = True) -> bytes:
    """A static lib laid out like lib.exe's: the `/` and `//` members, then one
    object whose COFF header starts with `machine`."""

    def member(name: bytes, body: bytes) -> bytes:
        header = name.ljust(16) + b" " * 32 + str(len(body)).encode().ljust(10)
        return header + b"`\n" + body + b"\n" * (len(body) % 2)

    special = member(b"/", b"\0" * 5) + member(b"//", b"x.obj\0")
    obj = member(b"/0", machine.to_bytes(2, "little") + b"\0" * 18)
    return b"!<arch>\n" + (special if linker_members else b"") + obj


def test_libuv_lib_undefined_returns_bare_import_names() -> None:
    assert dev.libuv_lib_undefined(LIBUV_DUMP, "i686") == {
        "GetTickCount64",
        "SystemFunction036",
        "Foo",
        "AcquireSRWLockExclusive",
    }


def test_libuv_lib_undefined_excludes_defined_symbols() -> None:
    assert "uv_uptime" not in dev.libuv_lib_undefined(LIBUV_DUMP, "i686")


@pytest.mark.parametrize(
    ("arch", "symbols"),
    [
        (
            "i686",
            ("__imp___snwprintf_s", "__imp__CloseHandle@4", "_memcpy"),
        ),
        ("x86_64", ("__imp__snwprintf_s", "__imp_CloseHandle", "memcpy")),
    ],
)
def test_libuv_lib_undefined_strips_only_the_arch_decoration(
    arch: str, symbols: tuple[str, ...]
) -> None:
    assert dev.libuv_lib_undefined(_undef_rows(*symbols), arch) == {
        "_snwprintf_s",
        "CloseHandle",
        "memcpy",
    }


@pytest.mark.parametrize(
    ("arch", "symbol"),
    [
        ("i686", "__imp____stdio_common_vsnwprintf_s"),
        ("x86_64", "__imp___stdio_common_vsnwprintf_s"),
    ],
)
def test_libuv_lib_undefined_names_the_call_the_ucrt_headers_inline(
    arch: str, symbol: str
) -> None:
    # MSVC defines _snwprintf_s in the object that calls it; only the UCRT
    # function behind it is left undefined.
    assert "_snwprintf_s" in dev.libuv_lib_undefined(_undef_rows(symbol), arch)


@pytest.mark.parametrize(("machine", "arch"), [(0x14C, "i686"), (0x8664, "x86_64")])
@pytest.mark.parametrize("linker_members", [True, False])
def test_libuv_lib_machine_reads_the_first_object(
    machine: int, arch: str, linker_members: bool
) -> None:
    lib = _coff_lib(machine, linker_members=linker_members)
    assert dev.libuv_lib_machine(lib) == arch


def test_libuv_lib_machine_skips_an_import_header_member() -> None:
    # Machine 0 starts a short import record, which names no object code.
    lib = _coff_lib(0, linker_members=False) + _coff_lib(0x8664)[8:]
    assert dev.libuv_lib_machine(lib) == "x86_64"


@pytest.mark.parametrize(
    ("data", "why"),
    [
        (_coff_lib(0xAA64), "machine 0xaa64"),
        (b"!<arch>\n", "no object member"),
        (b"MZ not an archive", "not a static lib"),
    ],
)
def test_libuv_lib_machine_rejects_what_it_cannot_judge(data: bytes, why: str) -> None:
    with pytest.raises(SystemExit, match=why):
        dev.libuv_lib_machine(data)


ALWAYS = set(dev.LIBUV_ALWAYS_IMPORTED)
SYNC_NAMES = set(dev.LIBUV_LEGACY_SYNC_NAMES)


def test_judge_libuv_imports_stock_needs_the_modern_imports() -> None:
    stock = ALWAYS | dev.LIBUV_STOCK_MUST_IMPORT
    assert dev.judge_libuv_imports("stock", stock, named=SYNC_NAMES) == []
    assert dev.judge_libuv_imports(
        "stock", ALWAYS | {"GetTickCount64"}, named=SYNC_NAMES
    ) == [
        "stock lib does not import AcquireSRWLockExclusive",
        "stock lib does not import GetQueuedCompletionStatusEx",
        "stock lib does not import InitOnceExecuteOnce",
        "stock lib does not import InitializeConditionVariable",
        "stock lib does not import _snwprintf_s",
    ]


@pytest.mark.parametrize("variant", ["legacy", "forced"])
def test_judge_libuv_imports_legacy_rejects_inventory_imports(variant: str) -> None:
    assert dev.judge_libuv_imports(variant, ALWAYS | {"Foo", "memcpy"}) == []
    assert dev.judge_libuv_imports(variant, ALWAYS | {"GetTickCount64"}) == [
        f"{variant} lib still imports GetTickCount64"
    ]


@pytest.mark.parametrize("variant", ["stock", "legacy", "forced"])
def test_judge_libuv_imports_refuses_a_dump_with_nothing_to_judge(
    variant: str,
) -> None:
    for undefined in (set(), {"CloseHandle"}, dev.libuv_lib_undefined("", "x86_64")):
        (error,) = dev.judge_libuv_imports(variant, undefined)
        assert "CreateFileW" in error and "not a libuv static lib" in error


def test_legacy_import_names_cover_the_inventory() -> None:
    assert {
        "K32GetProcessMemoryInfo",
        "K32GetModuleBaseNameW",
        "InitOnceExecuteOnce",
    } <= dev.LIBUV_LEGACY_IMPORTS
    assert dev.LIBUV_STOCK_MUST_IMPORT <= dev.LIBUV_LEGACY_IMPORTS


def test_snwprintf_s_is_a_stock_import_the_legacy_libs_drop() -> None:
    # XP's msvcrt.dll does not export it.
    assert "_snwprintf_s" in dev.LIBUV_STOCK_MUST_IMPORT
    assert dev.judge_libuv_imports("legacy", ALWAYS | {"_snwprintf_s"}) == [
        "legacy lib still imports _snwprintf_s"
    ]


@pytest.mark.parametrize(
    "name",
    [
        "GetNativeSystemInfo",
        "GetProcessId",
        "MiniDumpWriteDump",
        "SymGetOptions",
        "SymSetOptions",
        "GetAdaptersAddresses",
    ],
)
def test_judge_libuv_imports_legacy_rejects_what_windows_2000_lacks(
    name: str,
) -> None:
    assert dev.judge_libuv_imports("legacy", ALWAYS | {name}) == [
        f"legacy lib still imports {name}"
    ]


def test_libuv_lib_names_finds_names_embedded_in_bytes() -> None:
    data = b"\x00InitializeSRWLock\x00junk\x00WakeConditionVariable\x00"
    assert dev.libuv_lib_names(data, dev.LIBUV_LEGACY_SYNC_NAMES) == {
        "InitializeSRWLock",
        "WakeConditionVariable",
    }


def test_libuv_lib_names_is_empty_without_a_hit() -> None:
    assert dev.libuv_lib_names(b"GetProcAddress", dev.LIBUV_LEGACY_SYNC_NAMES) == set()


def test_libuv_lib_names_counts_a_name_inside_a_longer_one() -> None:
    assert dev.libuv_lib_names(b"InitializeSRWLockX", {"InitializeSRWLock"}) == {
        "InitializeSRWLock"
    }
    assert dev.libuv_lib_names(
        b"\x00TryAcquireSRWLockShared\x00", dev.LIBUV_LEGACY_SYNC_NAMES
    ) == {"TryAcquireSRWLockShared", "AcquireSRWLockShared"}


def test_legacy_sync_names_are_twelve_legacy_imports() -> None:
    assert len(dev.LIBUV_LEGACY_SYNC_NAMES) == 12
    assert dev.LIBUV_LEGACY_SYNC_NAMES <= dev.LIBUV_LEGACY_IMPORTS


def test_judge_libuv_imports_legacy_rejects_a_sync_name_in_the_bytes() -> None:
    assert dev.judge_libuv_imports(
        "legacy", ALWAYS, named={"WakeConditionVariable"}
    ) == ["legacy lib still names WakeConditionVariable"]
    assert dev.judge_libuv_imports("forced", ALWAYS, named=set()) == []


def test_judge_libuv_imports_stock_needs_every_sync_name_in_the_bytes() -> None:
    stock = ALWAYS | dev.LIBUV_STOCK_MUST_IMPORT
    assert dev.judge_libuv_imports("stock", stock, named=SYNC_NAMES) == []
    assert dev.judge_libuv_imports(
        "stock", stock, named=SYNC_NAMES - {"WakeConditionVariable"}
    ) == ["byte scan finds no WakeConditionVariable in the stock lib"]
    (first, *rest) = dev.judge_libuv_imports("stock", stock)
    assert len(rest) == len(SYNC_NAMES) - 1
    assert first == "byte scan finds no AcquireSRWLockExclusive in the stock lib"


def test_judge_libuv_imports_stock_needs_the_sync_imports() -> None:
    assert {"InitializeConditionVariable", "InitOnceExecuteOnce"} <= (
        dev.LIBUV_STOCK_MUST_IMPORT
    )
    lacking = ALWAYS | (dev.LIBUV_STOCK_MUST_IMPORT - {"InitOnceExecuteOnce"})
    assert dev.judge_libuv_imports("stock", lacking, named=SYNC_NAMES) == [
        "stock lib does not import InitOnceExecuteOnce"
    ]


def test_libuv_imports_reports_sync_names_found_in_a_legacy_lib(
    monkeypatch: pytest.MonkeyPatch,
    libuv_lib_on_windows: Callable[[str], Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    lib = libuv_lib_on_windows("legacy")
    lib.write_bytes(_coff_lib(0x8664) + b"\x00WakeConditionVariable\x00")
    _fake_dumpbin(
        monkeypatch,
        "".join(
            f"00{i} 00000000 UNDEF  notype       External     | __imp_{name}\n"
            for i, name in enumerate(sorted(ALWAYS))
        ),
    )
    with pytest.raises(
        SystemExit, match="legacy lib still names WakeConditionVariable"
    ):
        dev.cmd_libuv_imports("legacy")
    assert "sync names present: ['WakeConditionVariable']" in capsys.readouterr().out


def test_libuv_imports_stock_lists_the_sync_names_it_imports(
    monkeypatch: pytest.MonkeyPatch,
    libuv_lib_on_windows: Callable[[str], Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    lib = libuv_lib_on_windows("stock")
    lib.write_bytes(
        _coff_lib(0x8664)
        + b"\x00".join(n.encode() for n in sorted(dev.LIBUV_LEGACY_SYNC_NAMES))
    )
    _fake_dumpbin(
        monkeypatch,
        "".join(
            f"00{i} 00000000 UNDEF  notype       External     | __imp_{name}\n"
            for i, name in enumerate(sorted(dev.LIBUV_STOCK_MUST_IMPORT | ALWAYS))
        ),
    )
    dev.cmd_libuv_imports("stock")
    out = capsys.readouterr().out
    assert f"sync names present: {sorted(dev.LIBUV_LEGACY_SYNC_NAMES)}" in out
    assert "libuv-imports stock: pass" in out


def test_libuv_imports_fails_a_stock_lib_the_scan_finds_no_sync_names_in(
    monkeypatch: pytest.MonkeyPatch,
    libuv_lib_on_windows: Callable[[str], Path],
) -> None:
    lib = libuv_lib_on_windows("stock")
    lib.write_bytes(_coff_lib(0x8664) + b"\x00junk\x00")
    _fake_dumpbin(
        monkeypatch,
        "".join(
            f"00{i} 00000000 UNDEF  notype       External     | __imp_{name}\n"
            for i, name in enumerate(sorted(dev.LIBUV_STOCK_MUST_IMPORT | ALWAYS))
        ),
    )
    with pytest.raises(SystemExit, match="byte scan finds no AcquireSRWLockExclusive"):
        dev.cmd_libuv_imports("stock")


def test_libuv_imports_refuses_to_run_off_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dev, "IS_WINDOWS", False)
    with pytest.raises(SystemExit, match="runs on Windows"):
        dev.cmd_libuv_imports("stock")


def test_libuv_imports_needs_the_built_lib(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(dev, "IS_WINDOWS", True)
    monkeypatch.setattr(dev, "LIBUV_TEST_TREE", tmp_path)
    with pytest.raises(SystemExit, match=r"libuv-test legacy --build-only"):
        dev.cmd_libuv_imports("legacy")


@pytest.fixture
def libuv_lib_on_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Callable[[str], Path]:
    """Pretend to be Windows with one built libuv.lib per variant under tmp_path."""

    def make(variant: str) -> Path:
        lib = tmp_path / variant / "build" / "libuv.lib"
        lib.parent.mkdir(parents=True, exist_ok=True)
        lib.write_bytes(_coff_lib(0x8664))
        return lib

    monkeypatch.setattr(dev, "IS_WINDOWS", True)
    monkeypatch.setattr(dev, "LIBUV_TEST_TREE", tmp_path)
    monkeypatch.setattr(dev, "ensure_msvc_env", lambda: None)
    monkeypatch.setattr(dev, "tool", lambda name: name)
    return make


def _fake_dumpbin(monkeypatch: pytest.MonkeyPatch, dump: str) -> list[list[str]]:
    commands: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=dump, stderr="")

    monkeypatch.setattr(dev.subprocess, "run", fake_run)
    return commands


def test_libuv_imports_passes_a_stock_lib_with_the_modern_imports(
    monkeypatch: pytest.MonkeyPatch,
    libuv_lib_on_windows: Callable[[str], Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    lib = libuv_lib_on_windows("stock")
    lib.write_bytes(_coff_lib(0x8664) + "\0".join(sorted(SYNC_NAMES)).encode())
    dump = "".join(
        f"00{i} 00000000 UNDEF  notype       External     | __imp_{name}\n"
        for i, name in enumerate(sorted(dev.LIBUV_STOCK_MUST_IMPORT | ALWAYS))
    )
    commands = _fake_dumpbin(monkeypatch, dump)
    dev.cmd_libuv_imports("stock")
    assert commands == [["dumpbin", "/symbols", str(lib)]]
    assert "libuv-imports stock: pass" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("machine", "symbol"),
    [(0x14C, "__imp___snwprintf_s"), (0x8664, "__imp__snwprintf_s")],
)
def test_libuv_imports_decodes_names_by_the_libs_machine(
    monkeypatch: pytest.MonkeyPatch,
    libuv_lib_on_windows: Callable[[str], Path],
    machine: int,
    symbol: str,
) -> None:
    libuv_lib_on_windows("legacy").write_bytes(_coff_lib(machine))
    prefix = "__imp__" if machine == 0x14C else "__imp_"
    always = (f"{prefix}{name}" for name in sorted(ALWAYS))
    _fake_dumpbin(monkeypatch, _undef_rows(*always, symbol))
    with pytest.raises(SystemExit, match="legacy lib still imports _snwprintf_s"):
        dev.cmd_libuv_imports("legacy")


def test_libuv_imports_fails_a_legacy_lib_that_still_imports_post_xp(
    monkeypatch: pytest.MonkeyPatch,
    libuv_lib_on_windows: Callable[[str], Path],
) -> None:
    libuv_lib_on_windows("legacy")
    _fake_dumpbin(
        monkeypatch,
        "".join(
            f"00{i} 00000000 UNDEF  notype       External     | __imp_{name}\n"
            for i, name in enumerate(sorted(ALWAYS | {"GetTickCount64"}))
        ),
    )
    with pytest.raises(SystemExit, match="legacy lib still imports GetTickCount64"):
        dev.cmd_libuv_imports("legacy")


# --- mingw PE checks (verify-static, libuv-imports, test-c) -----------------
# Trimmed from the real `llvm-readobj --file-headers --coff-imports
# --coff-load-config` output of the built tazd.exe.
_READOBJ_I686 = """\
File: daemon/build/mingw-i686-release/tazd.exe
ImageFileHeader {
  Machine: IMAGE_FILE_MACHINE_I386 (0x14C)
  Characteristics [ (0x102)
    IMAGE_FILE_32BIT_MACHINE (0x100)
    IMAGE_FILE_EXECUTABLE_IMAGE (0x2)
  ]
}
ImageOptionalHeader {
  Magic: 0x10B
  MajorOperatingSystemVersion: 5
  MinorOperatingSystemVersion: 0
  MajorSubsystemVersion: 5
  MinorSubsystemVersion: 0
  Characteristics [ (0x8140)
    IMAGE_DLL_CHARACTERISTICS_DYNAMIC_BASE (0x40)
  ]
}
Import {
  Name: KERNEL32.dll
  ImportLookupTableRVA: 0x4DEF8
  Symbol: CloseHandle (0)
}
Import {
  Name: msvcrt.dll
  Symbol: _snwprintf (0)
}
Import {
  Name: PSAPI.DLL
  Symbol: GetProcessMemoryInfo (0)
}
LoadConfig [
  Size: 0xBC
  TimeDateStamp: 1970-01-01 00:00:00 (0x0)
]
"""


def _readobj(
    machine: str = "I386",
    os_ver: tuple[str, str] = ("5", "0"),
    subsystem_ver: tuple[str, str] | None = None,
    extra_dll: str = "",
    flags: str | None = None,
) -> str:
    sub = subsystem_ver or os_ver
    text = _READOBJ_I686.replace(
        "IMAGE_FILE_MACHINE_I386", f"IMAGE_FILE_MACHINE_{machine}"
    )
    for kind, (major, minor) in (("OperatingSystem", os_ver), ("Subsystem", sub)):
        text = text.replace(
            f"Major{kind}Version: 5", f"Major{kind}Version: {major}"
        ).replace(f"Minor{kind}Version: 0", f"Minor{kind}Version: {minor}")
    if flags is None:
        flags = "0x8160" if machine == "AMD64" else "0x8140"
    text = text.replace("[ (0x8140)", f"[ ({flags})")
    if extra_dll:
        text += f"Import {{\n  Name: {extra_dll}\n}}\n"
    return text


def test_pe_header_fields_reads_the_optional_header_and_load_config() -> None:
    assert dev.pe_header_fields(_READOBJ_I686) == {
        "Machine": "IMAGE_FILE_MACHINE_I386",
        "MajorOperatingSystemVersion": "5",
        "MinorOperatingSystemVersion": "0",
        "MajorSubsystemVersion": "5",
        "MinorSubsystemVersion": "0",
        "DllCharacteristics": "0x8140",
        "LoadConfigSize": "0xBC",
    }


def test_pe_imported_dlls_lowercases_regular_and_delay_imports() -> None:
    text = _READOBJ_I686 + "DelayImport {\n  Name: SHELL32.dll\n}\n"
    assert dev.pe_imported_dlls(text) == {
        "kernel32.dll",
        "msvcrt.dll",
        "psapi.dll",
        "shell32.dll",
    }


def _judge(text: str, arch: str = "i686") -> list[str]:
    errors: list[str] = dev.judge_pe(
        dev.pe_header_fields(text),
        dev.pe_imported_dlls(text),
        arch,
    )
    return errors


def test_judge_pe_passes_the_expected_i686_exe() -> None:
    assert _judge(_readobj()) == []


def test_judge_pe_rejects_wrong_machine_stamp_and_runtime_dll() -> None:
    errors = " ".join(
        _judge(_readobj(machine="AMD64", os_ver=("6", "0"), extra_dll="libc++.dll"))
    )
    assert "IMAGE_FILE_MACHINE_AMD64" in errors
    assert "OperatingSystem version is 6.0" in errors
    assert "libc++.dll" in errors


@pytest.mark.parametrize(
    ("os_ver", "subsystem_ver", "wrong"),
    [
        (("5", "0"), ("6", "0"), "Subsystem version is 6.0"),  # what XP checks
        (("5", "0"), ("5", "1"), "Subsystem version is 5.1"),  # minor only
        (("5", "2"), ("5", "0"), "OperatingSystem version is 5.2"),
    ],
)
def test_judge_pe_checks_each_version_field(
    os_ver: tuple[str, str], subsystem_ver: tuple[str, str], wrong: str
) -> None:
    errors = _judge(_readobj(os_ver=os_ver, subsystem_ver=subsystem_ver))
    assert errors == [f"{wrong}, expected 5.0"]


def test_judge_pe_wants_5_2_for_x86_64() -> None:
    text = _readobj(machine="AMD64", os_ver=("5", "2"))
    assert _judge(text, "x86_64") == []
    assert _judge(text, "i686")  # 5.2 is wrong for i686


@pytest.mark.parametrize("flags", ["0x8040", "0x8160"])
def test_judge_pe_wants_the_exact_i686_dllcharacteristics(flags: str) -> None:
    assert _judge(_readobj(flags=flags)) == [
        f"DllCharacteristics is {flags}, expected 0x8140"
    ]


def test_judge_pe_wants_0x8160_on_x86_64() -> None:
    text = _readobj(machine="AMD64", os_ver=("5", "2"), flags="0x8140")
    assert _judge(text, "x86_64") == ["DllCharacteristics is 0x8140, expected 0x8160"]


def test_judge_pe_fails_without_the_dllcharacteristics_field() -> None:
    text = _readobj().replace("  Characteristics [ (0x8140)\n", "")
    assert _judge(text) == ["DllCharacteristics is None, expected 0x8140"]


def test_judge_pe_fails_when_the_import_table_was_not_read() -> None:
    # Header fields but no Import blocks: an empty DLL set must not pass.
    headers_only = _READOBJ_I686.split("Import {", 1)[0]
    errors = _judge(headers_only)
    assert errors == ["no import of kernel32.dll, msvcrt.dll: import table not read"]


def _fake_tool_run(
    text: str, calls: list[list[str]] | None = None
) -> Callable[..., subprocess.CompletedProcess[str]]:
    def fake(cmd: Sequence[str], **_: object) -> subprocess.CompletedProcess[str]:
        if calls is not None:
            calls.append([str(c) for c in cmd])
        return subprocess.CompletedProcess(cmd, 0, stdout=text, stderr="")

    return fake


def _patch_mingw_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> list[list[str]]:
    binary = tmp_path / "tazd.exe"
    binary.write_bytes(b"MZ")
    monkeypatch.setattr(dev, "IS_WINDOWS", False)
    monkeypatch.setattr(dev, "daemon_binary", lambda _preset: binary)
    monkeypatch.setattr(dev, "nss_calls", lambda _dirs: [])
    monkeypatch.setattr(dev, "ensure_mingw_toolchain", lambda **_: tmp_path / "tc")
    calls: list[list[str]] = []
    monkeypatch.setattr(dev.subprocess, "run", _fake_tool_run(text, calls))
    return calls


def test_cmd_verify_static_checks_the_pe_for_a_mingw_preset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _patch_mingw_verify(tmp_path, monkeypatch, _readobj())
    dev.cmd_verify_static("mingw-i686-release")
    out = capsys.readouterr().out
    assert "stamp: os 5.0 subsystem 5.0 machine IMAGE_FILE_MACHINE_I386" in out
    assert "static link verified" in out
    assert "dllcharacteristics: 0x8140" in out
    assert "post-XP imports" not in out
    # The parsers only see what these options print: without --coff-imports
    # the DLL set would be empty.
    (cmd,) = calls
    assert cmd[0] == str(tmp_path / "tc" / "bin" / "llvm-readobj")
    assert {"--file-headers", "--coff-imports", "--coff-load-config"} <= set(cmd)
    assert cmd[-1] == str(tmp_path / "tazd.exe")


def test_cmd_verify_static_judges_x86_64_as_x86_64(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_mingw_verify(tmp_path, monkeypatch, _readobj())  # an i686 exe
    with pytest.raises(SystemExit, match="expected IMAGE_FILE_MACHINE_AMD64"):
        dev.cmd_verify_static("mingw-x86_64-release")


def test_cmd_verify_static_rejects_a_6_0_stamp_for_a_mingw_preset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_mingw_verify(tmp_path, monkeypatch, _readobj(os_ver=("6", "0")))
    with pytest.raises(SystemExit, match=r"OperatingSystem version is 6\.0"):
        dev.cmd_verify_static("mingw-i686-release")


# `llvm-nm -u` of a libuv.a: a member header, then `U` rows. mingw-w64 declares
# psapi's functions without dllimport, so they are plain references.
_NM_I686 = """\

uv-common.c.obj:
         U __imp__CloseHandle@4
         U __imp___snwprintf_s
         U _GetProcessMemoryInfo@12
         U _memcpy
         U _uv__free
"""
_NM_X86_64 = """\

uv-common.c.obj:
                 U __imp_CloseHandle
                 U __imp__snwprintf_s
                 U GetProcessMemoryInfo
                 U memcpy
"""


def test_libuv_nm_imports_counts_every_undefined_symbol() -> None:
    assert dev.libuv_nm_imports(_NM_I686, "i686") == {
        "CloseHandle",
        "_snwprintf_s",
        "GetProcessMemoryInfo",
        "memcpy",
        "uv__free",
    }
    assert dev.libuv_nm_imports(_NM_X86_64, "x86_64") == {
        "CloseHandle",
        "_snwprintf_s",
        "GetProcessMemoryInfo",
        "memcpy",
    }


def _fake_libuv_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preset: str = "mingw-i686-release"
) -> Path:
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    conan = tmp_path / "daemon" / "build" / preset / "conan"
    conan.mkdir(parents=True)
    pkg = tmp_path / "pkg"
    (pkg / "lib").mkdir(parents=True)
    (conan / "libuv-release-x86-data.cmake").write_text(
        f'set(libuv_PACKAGE_FOLDER_RELEASE "{pkg}")\n'
    )
    return pkg / "lib" / "libuv.a"


def test_libuv_a_for_preset_reads_the_package_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = _fake_libuv_data(tmp_path, monkeypatch)
    lib.write_bytes(b"!<arch>")
    assert dev.libuv_a_for_preset("mingw-i686-release") == lib


def test_libuv_a_for_preset_names_the_missing_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    with pytest.raises(SystemExit, match="just deps mingw-i686-release"):
        dev.libuv_a_for_preset("mingw-i686-release")


@pytest.mark.parametrize(
    ("preset", "nm", "direct_call"),
    [
        (
            "mingw-i686-release",
            "  U __imp__CloseHandle@4\n  U __imp__CreateFileW@28\n",
            "  U _K32GetProcessMemoryInfo@12\n",
        ),
        (
            "mingw-x86_64-release",
            "  U __imp_CloseHandle\n  U __imp_CreateFileW\n",
            "  U K32GetProcessMemoryInfo\n",
        ),
    ],
)
def test_libuv_imports_judges_a_mingw_preset_as_legacy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    preset: str,
    nm: str,
    direct_call: str,
) -> None:
    lib = _fake_libuv_data(tmp_path, monkeypatch, preset)
    lib.write_bytes(b"!<arch>")
    monkeypatch.setattr(dev, "mingw_host_error", lambda: None)
    monkeypatch.setattr(dev, "ensure_mingw_toolchain", lambda **_: tmp_path / "tc")
    calls: list[list[str]] = []
    monkeypatch.setattr(dev.subprocess, "run", _fake_tool_run(nm, calls))
    dev.cmd_libuv_imports(preset)
    assert "inventory imports present: none" in capsys.readouterr().out
    assert calls == [[str(tmp_path / "tc" / "bin" / "llvm-nm"), "-u", str(lib)]]

    # A post-XP function called directly, not through an __imp_ slot (how
    # mingw-w64's psapi.h declares it), must fail the check too.
    monkeypatch.setattr(dev.subprocess, "run", _fake_tool_run(nm + direct_call))
    with pytest.raises(SystemExit, match="still imports K32GetProcessMemoryInfo"):
        dev.cmd_libuv_imports(preset)


def test_libuv_imports_refuses_a_mingw_preset_where_llvm_mingw_cannot_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dev, "mingw_host_error", lambda: "error: x86_64 Linux only")
    with pytest.raises(SystemExit, match="x86_64 Linux only"):
        dev.cmd_libuv_imports("mingw-i686-release")


def test_libuv_imports_rejects_an_unknown_name_on_linux(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dev, "IS_WINDOWS", False)
    with pytest.raises(SystemExit, match="runs on Windows"):
        dev.cmd_libuv_imports("nonsense")


def test_libuv_imports_rejects_an_unknown_variant_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dev, "IS_WINDOWS", True)
    with pytest.raises(SystemExit, match="unknown variant 'nonsense'"):
        dev.cmd_libuv_imports("nonsense")


def test_ctest_refuses_a_mingw_preset_on_linux(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dev, "IS_WINDOWS", False)
    ran: list[object] = []
    monkeypatch.setattr(dev, "run", ran.append)
    for args in (
        ["--test-dir", "daemon/build/mingw-x86_64-release", "--output-on-failure"],
        ["--test-dir=daemon/build/mingw-i686-release"],
    ):
        with pytest.raises(SystemExit, match="Windows cross-build") as exc:
            dev.cmd_passthrough("ctest", args)
        assert "test-prebuilt" in str(exc.value)
    assert ran == []


def test_ctest_still_runs_for_other_presets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dev, "IS_WINDOWS", False)
    monkeypatch.setattr(dev, "tool", lambda name: name)
    ran: list[Sequence[str]] = []
    monkeypatch.setattr(dev, "run", ran.append)
    dev.cmd_passthrough("ctest", ["--test-dir", "daemon/build/linux-debug"])
    assert ran == [["ctest", "--test-dir", "daemon/build/linux-debug"]]


# --- smoke-prebuilt ----------------------------------------------------------


def test_project_version_reads_the_real_cmakelists() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+", dev.project_version())


def test_smoke_prebuilt_verdict() -> None:
    v = dev.smoke_prebuilt_verdict
    assert v("tazd 0.1.0 (06c7be2)\n", "0.1.0", "06c7be2") is None
    assert v("tazd 0.1.0 (06c7be2)", "0.1.0", "06c7be2a") is None  # head longer
    assert v("tazd 0.1.0 (06c7be2a)", "0.1.0", "06c7be2") is None  # binary longer
    assert "checkout is at" in (v("tazd 0.1.0 (1234567)", "0.1.0", "06c7be2") or "")
    assert "!=" in (v("tazd 0.2.0 (06c7be2)", "0.1.0", "06c7be2") or "")
    assert "unexpected" in (v("garbage", "0.1.0", "06c7be2") or "")
    assert "unexpected" in (v("", "0.1.0", "06c7be2") or "")
    # Trailing text after the hash is not a version line.
    assert "unexpected" in (v("tazd 0.1.0 (06c7be2) x", "0.1.0", "06c7be2") or "")
    # too short to trust a prefix match
    assert v("tazd 0.1.0 (06c)", "0.1.0", "06c7be2") is not None
    # A forced-fallbacks build adds a second line: never a prebuilt to pass.
    forced = "tazd 0.1.0 (06c7be2)\nlegacy fallbacks: forced\n"
    assert "unexpected" in (v(forced, "0.1.0", "06c7be2") or "")


def _fake_exe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stdout: str, code: int = 0
) -> list[list[str]]:
    exe = tmp_path / "tazd.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(dev, "IS_WINDOWS", True)
    monkeypatch.setattr(dev, "daemon_binary", lambda _p: exe)
    monkeypatch.setattr(dev, "project_version", lambda: "0.1.0")
    monkeypatch.setattr(dev, "git_short_head", lambda: "06c7be2")
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, code, stdout, "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def test_cmd_smoke_prebuilt_pass(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls = _fake_exe(monkeypatch, tmp_path, "tazd 0.1.0 (06c7be2)\n")
    dev.cmd_smoke_prebuilt("mingw-i686-release")
    out = capsys.readouterr().out
    assert "tazd 0.1.0 (06c7be2)" in out
    assert "smoke-prebuilt mingw-i686-release: pass" in out
    assert calls == [[str(tmp_path / "tazd.exe"), "--version"]]


def test_cmd_smoke_prebuilt_stale_hash_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _fake_exe(monkeypatch, tmp_path, "tazd 0.1.0 (aaaaaaa)\n")
    with pytest.raises(SystemExit, match="rebuild"):
        dev.cmd_smoke_prebuilt("mingw-i686-release")


def test_cmd_smoke_prebuilt_nonzero_exit_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _fake_exe(monkeypatch, tmp_path, "", code=3)
    with pytest.raises(SystemExit, match="exited 3"):
        dev.cmd_smoke_prebuilt("mingw-i686-release")


def test_cmd_smoke_prebuilt_missing_binary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(dev, "IS_WINDOWS", True)
    monkeypatch.setattr(dev, "daemon_binary", lambda _p: tmp_path / "nope.exe")
    with pytest.raises(SystemExit, match="not found"):
        dev.cmd_smoke_prebuilt("mingw-i686-release")


def test_cmd_smoke_prebuilt_refuses_to_run_off_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _fake_exe(monkeypatch, tmp_path, "tazd 0.1.0 (06c7be2)\n")
    monkeypatch.setattr(dev, "IS_WINDOWS", False)
    with pytest.raises(SystemExit, match="just win --with-build mingw-i686-release"):
        dev.cmd_smoke_prebuilt("mingw-i686-release")
    assert calls == []


# --- the new subcommands reach their functions --------------------------------


def test_main_dispatches_the_mingw_subcommands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, Any]] = []
    monkeypatch.setattr(
        dev, "cmd_mingw_toolchain", lambda **kw: seen.append(("toolchain", kw))
    )
    monkeypatch.setattr(dev, "cmd_smoke_prebuilt", lambda p: seen.append(("smoke", p)))
    monkeypatch.setattr(dev, "cmd_libuv_imports", lambda v: seen.append(("nm", v)))

    dev.main(["mingw-toolchain", "--print-key"])
    dev.main(["mingw-toolchain", "--print"])
    dev.main(["smoke-prebuilt", "mingw-x86_64-release"])
    # No argparse choices: a mingw preset is a valid libuv-imports argument.
    dev.main(["libuv-imports", "mingw-i686-release"])

    assert seen == [
        ("toolchain", {"print_only": False, "print_key": True}),
        ("toolchain", {"print_only": True, "print_key": False}),
        ("smoke", "mingw-x86_64-release"),
        ("nm", "mingw-i686-release"),
    ]


def _just_dry_run(*args: str) -> str:
    just = shutil.which("just")
    assert just is not None, "just must be on PATH to run this test"
    result = subprocess.run(
        [just, "--dry-run", *args],
        cwd=dev.ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stderr  # `just --dry-run` prints the commands to stderr


def test_justfile_test_c_goes_through_dev_py_ctest() -> None:
    # The mingw refusal lives in dev.py's ctest passthrough; a recipe calling
    # ctest directly would skip it.
    planned = _just_dry_run("test-c", "mingw-i686-release").splitlines()
    assert any(
        "dev.py ctest --test-dir daemon/build/mingw-i686-release" in line
        for line in planned
    )


@pytest.mark.skipif(sys.platform == "win32", reason="the recipe is [unix]")
def test_justfile_mingw_toolchain_passes_its_flags() -> None:
    planned = _just_dry_run("mingw-toolchain", "--print-key")
    assert "dev.py mingw-toolchain --print-key" in planned


def test_justfile_smoke_prebuilt_has_no_build_dependency() -> None:
    planned = _just_dry_run("smoke-prebuilt", "mingw-i686-release").strip()
    assert planned.endswith("dev.py smoke-prebuilt mingw-i686-release")
    assert "configure" not in planned and "conan" not in planned


# --- check-formats (the printf conversion lint) ------------------------------

_COVERAGE_C = r"""
static void check_narrow(const char *format, int written, const char *got,
                         const char *expected);
static void check(void)
{
    n = snprintf(got, sizeof(got), "%d %s %08lX %zu", 1, "a", 2UL, n);
    check_narrow("%d %s %08lX %zu", n, got, "1 a 00000002 7");
    n = swprintf(got, BUF_CHARS, L"%lu %ls", 1UL, L"b");
    check_wide("%lu %ls", n, got, L"1 b");
    (void)fprintf(stderr, "diagnostic %x\n", 1U);
}
"""


def _format_problems(
    tmp_path: Path, source: str, header: str = "", coverage: str = _COVERAGE_C
) -> list[str]:
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.c").write_text(source, encoding="utf-8")
    if header:
        (src / "a.h").write_text(header, encoding="utf-8")
    conformance = tmp_path / "format_conformance.c"
    conformance.write_text(coverage, encoding="utf-8")
    problems: list[str] = dev.format_problems([src], conformance)
    return problems


@pytest.mark.parametrize(
    ("fmt", "keys"),
    [
        ("plain", []),
        ("100%% %d", ["d"]),
        ("%-+ #012.5lld|%llu", ["lld", "llu"]),
        ("%*d %.*s %-*.*zu", ["d", "s", "zu"]),
        ("%.64s%04o%08lX", ["s", "o", "lX"]),
        ("%hhu %hd %jd %td %Lf", ["hhu", "hd", "jd", "td", "Lf"]),
        ("%I64d %I32u %Iu %ws", ["I64d", "I32u", "Iu", "ws"]),
    ],
)
def test_format_conversions_are_keyed_on_length_and_conversion(
    fmt: str, keys: list[str]
) -> None:
    assert [c.key for c in dev.printf_conversions(fmt)] == keys


def test_format_lint_passes_covered_conversions(tmp_path: Path) -> None:
    source = r"""
    void f(void) {
        (void)snprintf(b, sizeof(b), "%s=%d %%", k, v);
        (void)swprintf(w, 8, L"%ls\\%lu", d, u);
        (void)fprintf(stderr, "%5.1s\n", s);
    }
    """
    assert _format_problems(tmp_path, source) == []


def test_format_lint_names_the_file_line_and_uncovered_conversion(
    tmp_path: Path,
) -> None:
    source = 'void f(void)\n{\n    snprintf(b, n, "%d %-4jd", 1, j);\n}\n'
    (problem,) = _format_problems(tmp_path, source)
    assert problem.startswith(f"{tmp_path / 'src' / 'a.c'}:3: %-4jd not covered by ")
    assert problem.endswith("format_conformance.c")


@pytest.mark.parametrize(
    "call",
    [
        'printf("%x", v)',
        'fprintf(f, "%x", v)',
        'sprintf(b, "%x", v)',
        'snprintf(b, n, "%x", v)',
        'vsnprintf(b, n, "%x", ap)',
        'swprintf(b, n, L"%x", v)',
        'vsprintf(b, "%x", ap)',
        'vfwprintf(f, L"%x", ap)',
        'taz_log(TAZ_LOG_INFO, "%x", v)',
    ],
)
def test_format_lint_reads_the_format_argument_of_every_printf_function(
    tmp_path: Path, call: str
) -> None:
    (problem,) = _format_problems(tmp_path, f"void f(void) {{ {call}; }}\n")
    assert "%x not covered" in problem


def test_format_lint_counts_narrow_and_wide_coverage_separately(
    tmp_path: Path,
) -> None:
    source = 'void f(void) {\n snprintf(b, n, "%ls", w);\n'
    source += ' swprintf(w, n, L"%d", 1);\n}\n'
    problems = _format_problems(tmp_path, source)
    assert [p.split(": ", 1)[1].split(" not ")[0] for p in problems] == ["%ls", "%d"]


def test_format_lint_takes_coverage_only_from_snprintf_and_swprintf(
    tmp_path: Path,
) -> None:
    # %x appears in the coverage file's fprintf diagnostic, which checks nothing.
    (problem,) = _format_problems(tmp_path, 'void f(void) { printf("%x", 1); }')
    assert "%x not covered" in problem


@pytest.mark.parametrize("fmt", ["%1$d", "%*1$d", "%.*2$s"])
def test_format_lint_rejects_positional_arguments(tmp_path: Path, fmt: str) -> None:
    (problem,) = _format_problems(tmp_path, f'void f(void) {{ printf("{fmt}", 1); }}')
    assert "positional" in problem and fmt in problem


@pytest.mark.parametrize("fmt", ["%s", "%c", "%-8s", "%.*s"])
def test_format_lint_rejects_a_bare_s_or_c_in_a_wide_format(
    tmp_path: Path, fmt: str
) -> None:
    source = f'void f(void) {{ swprintf(w, n, L"{fmt}", x); }}'
    (problem,) = _format_problems(tmp_path, source)
    assert fmt in problem and "wide format" in problem


@pytest.mark.parametrize("fmt", ["50%", "% ", "%y"])
def test_format_lint_rejects_a_malformed_conversion(tmp_path: Path, fmt: str) -> None:
    (problem,) = _format_problems(tmp_path, f'void f(void) {{ printf("{fmt}"); }}')
    assert "malformed" in problem


def test_format_lint_joins_adjacent_literals_and_reports_their_line(
    tmp_path: Path,
) -> None:
    source = 'void f(void) {\n printf("%d "\n        "%l"\n        "d %x", 1);\n}\n'
    problems = _format_problems(tmp_path, source)
    assert [p.split("a.c:")[1].split(" not ")[0] for p in problems] == [
        "3: %ld",
        "4: %x",
    ]


def test_format_lint_ignores_comments_and_other_strings(tmp_path: Path) -> None:
    source = r"""
    // printf("%x", 1);
    /* snprintf(b, n, "%x", 1); */
    const char *s = "printf(\"%x\")";
    const char q = '"';
    void f(void) { snprintf(b, n, "%s", "%x"); puts("%x"); }
    """
    assert _format_problems(tmp_path, source) == []


@pytest.mark.parametrize(
    "call", ["printf(fmt)", "snprintf(b, n, ok ? a : b, 1)", 'printf("%" PRIu64, v)']
)
def test_format_lint_rejects_a_format_it_cannot_read(tmp_path: Path, call: str) -> None:
    (problem,) = _format_problems(tmp_path, f"void f(void) {{ {call}; }}")
    assert "not a string literal" in problem


def test_format_lint_allows_a_v_function_to_forward_its_format(tmp_path: Path) -> None:
    source = (
        "void f(int level, TAZ_LOG_FORMAT_STRING const char *fmt, ...)\n"
        "{ vsnprintf(b, sizeof(b), fmt, args); }"
    )
    assert _format_problems(tmp_path, source) == []


@pytest.mark.parametrize(
    "source",
    [
        # A wrapper the lint does not know: its callers' formats go unchecked.
        "void die(const char *fmt, ...) { vfprintf(stderr, fmt, args); }",
        # Annotated, but what it forwards is not that parameter.
        "void f(TAZ_LOG_FORMAT_STRING const char *fmt, ...)"
        " { vsnprintf(b, n, other, args); }",
        # Outside any function body.
        "int x = vsnprintf(b, n, fmt, args);",
    ],
)
def test_format_lint_rejects_a_v_function_forwarding_an_unchecked_format(
    tmp_path: Path, source: str
) -> None:
    (problem,) = _format_problems(tmp_path, source)
    assert "forwards a format that is not its function's" in problem


@pytest.mark.parametrize(
    "call",
    [
        '_snprintf(b, n, "%d", 1)',
        '_snwprintf(w, n, L"%d", 1)',
        '_snwprintf_s(w, n, _TRUNCATE, L"%d", 1)',
        'sprintf_s(b, n, "%d", 1)',
        'swprintf_s(w, n, L"%s", s)',
        'wsprintfW(w, L"%d", 1)',
        'asprintf(&b, "%d", 1)',
        "_vscprintf(fmt, a)",
        'StringCchVPrintfW(w, n, L"%d", a)',
        'StringCbPrintf(b, n, TEXT("%d"), 1)',
        '_snprintf_l(b, 10, "%zu", loc, x)',
        'fprintf_s(stderr, "%zu", x)',
        'wsprintf(b, L"%zu", x)',
        '_stprintf(b, TEXT("%d"), 1)',
        '__mingw_snprintf(b, n, "%d", 1)',
    ],
)
def test_format_lint_refuses_printf_functions_it_does_not_check(
    tmp_path: Path, call: str
) -> None:
    (problem,) = _format_problems(tmp_path, f"void f(void) {{ {call}; }}")
    assert f"{call.split('(')[0]} is not checked here" in problem


@pytest.mark.parametrize("call", ['sscanf(s, "%zu", &n)', 'swscanf(w, L"%lld", &n)'])
def test_format_lint_refuses_scanf(tmp_path: Path, call: str) -> None:
    (problem,) = _format_problems(tmp_path, f"void f(void) {{ {call}; }}")
    assert problem.endswith(
        f"{call.split('(')[0]} is not checked here (parse without scanf)"
    )


def test_format_lint_lets_the_log_macro_name_printf(tmp_path: Path) -> None:
    header = "#define TAZ_LOG_PRINTF(a, b)\nvoid f(void) TAZ_LOG_PRINTF(1, 2);\n"
    assert _format_problems(tmp_path, "void g(void) {}\n", header) == []


def test_format_lint_refuses_a_printf_name_used_other_than_in_a_call(
    tmp_path: Path,
) -> None:
    source = '#define SNP snprintf\nvoid f(void) { SNP(b, n, "%jd", j); }\n'
    (problem,) = _format_problems(tmp_path, source)
    assert problem.endswith(
        "a.c:1: snprintf used other than in a call hides its calls' formats"
    )


def test_format_lint_lets_the_format_attribute_name_printf(tmp_path: Path) -> None:
    header = (
        "#define TAZ_LOG_PRINTF(a, b) __attribute__((format(printf, a, b)))\n"
        "#define OTHER(a, b) __attribute__((__format__(printf, a, b)))\n"
    )
    assert _format_problems(tmp_path, "void f(void) {}\n", header) == []


@pytest.mark.parametrize("literal", [r"\x25jd", r"\045jd", r"\45jd", r"\u0025jd"])
def test_format_lint_reads_escapes_as_the_characters_they_are(
    tmp_path: Path, literal: str
) -> None:
    (problem,) = _format_problems(
        tmp_path, f'void f(void) {{ printf("{literal}", 1); }}'
    )
    assert "%jd not covered" in problem


def test_format_lint_rejects_the_thousands_flag(tmp_path: Path) -> None:
    (problem,) = _format_problems(tmp_path, 'void f(void) { printf("%\'d", 1); }')
    assert "the ' flag in %'d" in problem


def test_format_lint_takes_a_concatenation_with_any_wide_piece_as_wide(
    tmp_path: Path,
) -> None:
    source = 'void f(void) { swprintf(w, n, "x" L"%s", s); }'
    (problem,) = _format_problems(tmp_path, source)
    assert "%s in a wide format" in problem


@pytest.mark.parametrize(
    ("coverage", "why"),
    [
        # Output never compared.
        ('void c(void) { n = snprintf(g, s, "%jd", j); }', "not followed by"),
        # Compared with another format's check.
        (
            'void c(void) { n = snprintf(g, s, "%jd", j);'
            ' check_narrow("%d", n, g, "1"); }',
            "not followed by",
        ),
        # A wide call checked as narrow.
        (
            'void c(void) { n = swprintf(g, s, L"%jd", j);'
            ' check_narrow("%jd", n, g, "1"); }',
            "not followed by",
        ),
    ],
)
def test_format_lint_counts_only_checked_conformance_calls(
    tmp_path: Path, coverage: str, why: str
) -> None:
    source = 'void f(void) { printf("%jd", j); }'
    problems = _format_problems(tmp_path, source, coverage=coverage)
    assert any(why in p and "format_conformance.c" in p for p in problems)
    assert any("a.c:1: %jd not covered" in p for p in problems)


_CHECKED_JD = 'n = snprintf(g, s, "%jd", j); check_narrow("%jd", n, g, "1");'


@pytest.mark.parametrize(
    "coverage",
    [
        f"#if 0\nvoid c(void) {{ {_CHECKED_JD} }}\n#endif\n",
        f"#if (0)\nvoid c(void) {{ {_CHECKED_JD} }}\n#endif\n",
        f"void c(void) {{\n#ifdef NEVER_DEFINED\n{_CHECKED_JD}\n#endif\n}}\n",
        f"void c(void) {{\n#ifndef _WIN32\n{_CHECKED_JD}\n#endif\n}}\n",
        f"void c(void) {{\n#if 1\n#elif 0\n{_CHECKED_JD}\n#endif\n}}\n",
        f"void c(void) {{ if (0) {{ {_CHECKED_JD} }} }}",
        f"void c(void) {{ while (x) {{ {_CHECKED_JD} }} }}",
        f"void c(void) {{ {{ {_CHECKED_JD} }} }}",
        # The call runs, but its check may not.
        'void c(void) { n = snprintf(g, s, "%jd", j);'
        ' if (0) check_narrow("%jd", n, g, "1"); }',
        'void c(void) { if (0) n = snprintf(g, s, "%jd", j);'
        ' check_narrow("%jd", n, g, "1"); }',
        'void c(void) { for (i = 0; i < 0; i++) n = snprintf(g, s, "%jd", j);'
        ' check_narrow("%jd", n, g, "1"); }',
        f"{_CHECKED_JD}",  # outside any function
        # printf stops at the NUL.
        'void c(void) { n = snprintf(g, s, "%d\\0%jd", 1, j);'
        ' check_narrow("%d\\0%jd", n, g, "1"); }',
    ],
)
def test_format_lint_counts_no_conformance_call_that_might_not_run(
    tmp_path: Path, coverage: str
) -> None:
    source = 'void f(void) { printf("%jd", j); }'
    problems = _format_problems(tmp_path, source, coverage=coverage)
    assert any("a.c:1: %jd not covered" in p for p in problems)


@pytest.mark.parametrize(
    "coverage",
    [
        f"void c(void) {{ {_CHECKED_JD} }}",
        # A conditional elsewhere in the body changes nothing.
        f"void c(void) {{\n#if X\nint y;\n#endif\n{_CHECKED_JD}\n}}\n",
        f"void c(void) {{ if (x) y(); {_CHECKED_JD} }}",
        f"void c(void) {{ (void)0; {_CHECKED_JD} }}",
        f"#define M(a) \\\n  (a)\nvoid c(void) {{ {_CHECKED_JD} }}",
    ],
)
def test_format_lint_counts_a_conformance_call_that_always_runs(
    tmp_path: Path, coverage: str
) -> None:
    source = 'void f(void) { printf("%jd", j); }'
    assert _format_problems(tmp_path, source, coverage=coverage) == []


def test_format_lint_reads_a_format_only_up_to_its_nul(tmp_path: Path) -> None:
    source = 'void f(void) { printf("%d\\0%jd", 1, j); }'
    coverage = (
        'void c(void) { n = snprintf(g, s, "%d", 1); check_narrow("%d", n, g, "1"); }'
    )
    assert _format_problems(tmp_path, source, coverage=coverage) == []


def test_format_lint_counts_a_checked_conformance_call(tmp_path: Path) -> None:
    coverage = (
        'void c(void) { n = swprintf(g, s, L"%jd", j); check_wide("%jd", n, g, L"1"); }'
    )
    source = 'void f(void) { swprintf(w, n, L"%jd", j); }'
    assert _format_problems(tmp_path, source, coverage=coverage) == []


def test_format_lint_follows_functions_annotated_as_taking_a_format(
    tmp_path: Path,
) -> None:
    header = (
        "void report(int code, TAZ_LOG_FORMAT_STRING const char *fmt,\n"
        "            ...) TAZ_LOG_PRINTF(2, 3);\n"
    )
    source = (
        "void report(int code, TAZ_LOG_FORMAT_STRING const char *fmt, ...) {}\n"
        'void f(void) { report(1, "%x", 2); }\n'
    )
    (problem,) = _format_problems(tmp_path, source, header)
    assert "a.c:2: %x not covered" in problem


def test_format_lint_passes_on_the_daemon_sources(
    capsys: pytest.CaptureFixture[str],
) -> None:
    dev.main(["check-formats"])
    assert "check-formats: pass" in capsys.readouterr().out


def test_cmd_check_formats_exits_nonzero_listing_every_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(dev, "format_problems", lambda *_: ["a.c:1: x", "b.c:2: y"])
    with pytest.raises(SystemExit) as exit_info:
        dev.cmd_check_formats()
    assert exit_info.value.code not in (0, None)
    assert "a.c:1: x\nb.c:2: y\n" in capsys.readouterr().out


def test_just_lint_runs_the_format_lint() -> None:
    planned = _just_dry_run("lint")
    assert "dev.py check-formats" in planned


# libuv-test --preset: the mingw runners, cross-built on Linux, run on Windows.


@pytest.fixture
def mingw_cross(
    libuv_test_run: LibuvTestRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> LibuvTestRun:
    """A Linux x86_64 host whose two mingw presets have been built."""
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    monkeypatch.setattr(dev, "IS_WINDOWS", False)
    monkeypatch.setattr(dev, "mingw_host_error", lambda: None)
    monkeypatch.setattr(dev, "ensure_msvc_env", lambda: pytest.fail("MSVC env"))
    monkeypatch.setattr(dev, "build_source", lambda: f"{_HEAD} clean")
    for arch in dev.MINGW_ARCHES:
        conan = tmp_path / "daemon" / "build" / f"mingw-{arch}-release" / "conan"
        conan.mkdir(parents=True)
        (conan / "conan_toolchain.cmake").write_text("# toolchain\n")
        (conan.parent / dev.BUILD_SOURCE_FILE).write_text(f"{_HEAD} clean\n")
    return libuv_test_run


@pytest.mark.parametrize("preset", ["mingw-i686-release", "mingw-x86_64-release"])
@pytest.mark.parametrize(
    ("variant", "defines"),
    [
        ("stock", None),
        ("legacy", "-DTAZ_LEGACY_FALLBACKS=1 -DPSAPI_VERSION=1"),
        (
            "forced",
            "-DTAZ_LEGACY_FALLBACKS=1 -DPSAPI_VERSION=1 -DTAZ_FORCE_LEGACY=1",
        ),
    ],
)
def test_libuv_test_mingw_configure_uses_the_preset_toolchain_and_defines(
    mingw_cross: LibuvTestRun,
    tmp_path: Path,
    preset: str,
    variant: str,
    defines: str | None,
) -> None:
    _libuv_test(variant, preset=preset, build_only=True)
    build_dir = tmp_path / "daemon" / "build" / preset
    toolchain = build_dir / "conan" / "conan_toolchain.cmake"
    configure = _configure_command(mingw_cross)
    assert f"-DCMAKE_TOOLCHAIN_FILE={toolchain}" in configure
    assert "-DCMAKE_BUILD_TYPE=Release" in configure
    # Release without -DNDEBUG: libuv's own asserts stay on.
    (release,) = [w for w in configure if w.startswith("-DCMAKE_C_FLAGS_RELEASE=")]
    assert release == "-DCMAKE_C_FLAGS_RELEASE=-O3"
    assert "-DBUILD_TESTING=ON" in configure
    assert "-DLIBUV_BUILD_TESTS=ON" in configure
    flags = [w for w in configure if w.startswith("-DCMAKE_C_FLAGS_INIT=")]
    # clang rejects an upstream test source that MSVC only warns about
    expected = "-Wno-error=incompatible-pointer-types"
    if defines is not None:
        expected += f" {defines}"
    assert flags == [f"-DCMAKE_C_FLAGS_INIT={expected}"]
    assert (build_dir / "libuv-test" / variant / "src" / "README.md").is_file()
    assert (build_dir / "libuv-test" / variant / "configure.log").is_file()


def test_libuv_test_mingw_stamps_the_runner_after_its_build(
    mingw_cross: LibuvTestRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _libuv_test("legacy", preset="mingw-i686-release", build_only=True)
    build = tmp_path / "daemon/build/mingw-i686-release/libuv-test/legacy/build"
    assert (build / ".taz-source").read_text() == f"{_HEAD} clean\n"


def test_libuv_test_mingw_stamps_a_runner_the_sources_changed_under_dirty(
    mingw_cross: LibuvTestRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = iter([f"{_HEAD} clean", f"{_HEAD} clean", f"{_HEAD} dirty"])
    monkeypatch.setattr(dev, "build_source", lambda: next(reads))
    _libuv_test("legacy", preset="mingw-i686-release", build_only=True)
    build = tmp_path / "daemon/build/mingw-i686-release/libuv-test/legacy/build"
    assert (build / ".taz-source").read_text() == f"{_HEAD} dirty\n"


@pytest.mark.parametrize("tree", [None, "0000000 clean", "{head} dirty"])
def test_libuv_test_mingw_needs_a_build_of_the_current_sources(
    mingw_cross: LibuvTestRun, tmp_path: Path, tree: str | None
) -> None:
    # The runner is compiled with the tree's toolchain file, which only
    # `just build` of these sources brings up to date.
    stamp = tmp_path / "daemon/build/mingw-i686-release" / dev.BUILD_SOURCE_FILE
    if tree is None:
        stamp.unlink()
    else:
        stamp.write_text(tree.format(head=_HEAD) + "\n")
    with pytest.raises(SystemExit, match="is not a build of the current sources"):
        _libuv_test("legacy", preset="mingw-i686-release", build_only=True)
    assert mingw_cross.commands == []


def test_libuv_test_mingw_leaves_no_stamp_after_a_failed_build(
    mingw_cross: LibuvTestRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(variant_dir: Path, phase: str, *_a: Any) -> None:
        if phase == "build":
            sys.exit(f"error: libuv-test: {phase} failed")

    monkeypatch.setattr(dev, "_libuv_test_phase", fail)
    build = tmp_path / "daemon/build/mingw-i686-release/libuv-test/legacy/build"
    # A runner an earlier build left, stamped HEAD clean.
    build.mkdir(parents=True)
    (build / "uv_run_tests_a.exe").write_bytes(b"MZ")
    (build / ".taz-source").write_text(f"{_HEAD} clean\n")
    with pytest.raises(SystemExit):
        _libuv_test("legacy", preset="mingw-i686-release", build_only=True)
    assert not (build / ".taz-source").exists()
    assert not (build / "uv_run_tests_a.exe").exists()


def test_libuv_test_mingw_on_linux_builds_the_runner_and_runs_nothing(
    mingw_cross: LibuvTestRun, capsys: pytest.CaptureFixture[str]
) -> None:
    _libuv_test("legacy", preset="mingw-i686-release", jobs=3)
    build = next(c for c in mingw_cross.commands if "--build" in c)
    assert build[1:] == [
        "--build",
        "build",
        "--target",
        "uv_run_tests_a",
        "--parallel",
        "3",
    ]
    assert len(mingw_cross.commands) == 2  # configure and build
    assert "test-prebuilt mingw-i686-release" in capsys.readouterr().out


def test_libuv_test_mingw_needs_the_preset_built_first(
    mingw_cross: LibuvTestRun, tmp_path: Path
) -> None:
    conan = tmp_path / "daemon" / "build" / "mingw-i686-release" / "conan"
    (conan / "conan_toolchain.cmake").unlink()
    with pytest.raises(SystemExit, match="just build mingw-i686-release"):
        _libuv_test(preset="mingw-i686-release")
    assert mingw_cross.commands == []


def test_libuv_test_mingw_refuses_a_baseline_on_linux(
    mingw_cross: LibuvTestRun, tmp_path: Path
) -> None:
    baseline = tmp_path / "results.json"
    baseline.write_text("{}")
    with pytest.raises(SystemExit, match="test-prebuilt mingw-i686-release"):
        _libuv_test(preset="mingw-i686-release", baseline=baseline)
    assert mingw_cross.commands == []


def test_libuv_test_mingw_refuses_a_host_without_the_toolchain(
    mingw_cross: LibuvTestRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dev, "mingw_host_error", lambda: "error: wrong host")
    with pytest.raises(SystemExit, match="wrong host"):
        _libuv_test(preset="mingw-i686-release")
    assert mingw_cross.commands == []


def test_libuv_test_preset_must_be_a_mingw_one(mingw_cross: LibuvTestRun) -> None:
    with pytest.raises(SystemExit, match="mingw-i686-release"):
        _libuv_test(preset="windows-debug")
    assert mingw_cross.commands == []


@pytest.fixture
def mingw_prebuilt(
    libuv_test_run: LibuvTestRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str, str], Path]:
    """A Windows host; the returned function puts a copied runner in place."""
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    monkeypatch.setattr(dev, "IS_WINDOWS", True)
    monkeypatch.setattr(dev, "ensure_msvc_env", lambda: pytest.fail("MSVC env"))
    monkeypatch.setattr(dev, "git_head", lambda: _HEAD)

    def copy(preset: str, variant: str) -> Path:
        build = tmp_path / "daemon" / "build" / preset / "libuv-test" / variant
        runner = build / "build" / "uv_run_tests_a.exe"
        runner.parent.mkdir(parents=True, exist_ok=True)
        runner.write_bytes(b"MZ")
        (runner.parent / dev.BUILD_SOURCE_FILE).write_text(f"{_HEAD} clean\n")
        return runner

    return copy


@pytest.mark.parametrize(
    ("stamp", "why"),
    [
        (None, "does not record the commit"),
        ("0000000 clean", "was built at 0000000, HEAD is"),
        ("{head} dirty", "built with uncommitted changes"),
    ],
)
def test_libuv_test_prebuilt_refuses_a_runner_that_is_not_heads(
    libuv_test_run: LibuvTestRun,
    mingw_prebuilt: Callable[[str, str], Path],
    stamp: str | None,
    why: str,
) -> None:
    # One an earlier copy left on this host would be judged against HEAD's series.
    runner = mingw_prebuilt("mingw-i686-release", "forced")
    if stamp is None:
        (runner.parent / dev.BUILD_SOURCE_FILE).unlink()
    else:
        (runner.parent / dev.BUILD_SOURCE_FILE).write_text(
            stamp.format(head=_HEAD) + "\n"
        )
    with pytest.raises(SystemExit, match=why):
        _libuv_test("forced", preset="mingw-i686-release")
    assert libuv_test_run.commands == []


def test_libuv_test_prebuilt_runs_the_copied_runner_without_building(
    libuv_test_run: LibuvTestRun,
    mingw_prebuilt: Callable[[str, str], Path],
    tmp_path: Path,
) -> None:
    runner = mingw_prebuilt("mingw-i686-release", "legacy")
    _libuv_test("legacy", preset="mingw-i686-release")
    variant_dir = tmp_path / "out" / "libuv-test" / "mingw-i686-release" / "legacy"
    assert libuv_test_run.commands == [
        [str(runner), "--list"],
        [str(runner), "loop_alive"],
        [str(runner), "tcp_open"],
    ]
    assert set(libuv_test_run.cwds) == {variant_dir / "src"}
    assert (variant_dir / "src" / "README.md").is_file()
    results = json.loads((variant_dir / "results.json").read_text())
    assert results == {"loop_alive": "pass", "tcp_open": "pass"}
    assert runner.read_bytes() == b"MZ"


def test_libuv_test_prebuilt_judges_against_the_baseline(
    libuv_test_run: LibuvTestRun,
    mingw_prebuilt: Callable[[str, str], Path],
    tmp_path: Path,
) -> None:
    mingw_prebuilt("mingw-i686-release", "legacy")
    baseline = tmp_path / "stock.json"
    baseline.write_text(json.dumps({"loop_alive": "pass", "tcp_open": "pass"}))
    libuv_test_run.outcomes = {"tcp_open": ["skip"]}
    with pytest.raises(SystemExit, match="failing tests: tcp_open"):
        _libuv_test("legacy", preset="mingw-i686-release", baseline=baseline)


def test_libuv_test_prebuilt_needs_the_copied_runner(
    libuv_test_run: LibuvTestRun, mingw_prebuilt: Callable[[str, str], Path]
) -> None:
    mingw_prebuilt("mingw-i686-release", "stock")
    with pytest.raises(SystemExit, match="just win --with-build mingw-i686-release"):
        _libuv_test("legacy", preset="mingw-i686-release")
    assert libuv_test_run.commands == []


def test_libuv_test_prebuilt_cannot_build(
    libuv_test_run: LibuvTestRun, mingw_prebuilt: Callable[[str, str], Path]
) -> None:
    mingw_prebuilt("mingw-i686-release", "stock")
    with pytest.raises(SystemExit, match="cross-built on Linux"):
        _libuv_test(preset="mingw-i686-release", build_only=True)
    assert libuv_test_run.commands == []


@pytest.mark.parametrize(
    ("listed", "run_preset", "tolerated"),
    [
        ("mingw-i686", "mingw-i686-release", True),
        ("mingw-i686", "mingw-x86_64-release", False),
        ("mingw-i686", None, False),
        ("native", "mingw-i686-release", False),
    ],
)
@pytest.mark.parametrize("variant_key", ["stock", "*"])
def test_libuv_test_accepted_keys_cannot_hide_another_toolchains_failure(
    libuv_test_run: LibuvTestRun,
    mingw_prebuilt: Callable[[str, str], Path],
    monkeypatch: pytest.MonkeyPatch,
    listed: str,
    run_preset: str | None,
    tolerated: bool,
    variant_key: str,
) -> None:
    key = (dev.platform.system(), listed, variant_key)
    monkeypatch.setattr(dev, "LIBUV_TEST_ACCEPTED", {key: frozenset({"tcp_open"})})
    if run_preset is None:
        monkeypatch.setattr(dev, "ensure_msvc_env", lambda: None)
    else:
        mingw_prebuilt(run_preset, "stock")
    libuv_test_run.outcomes = {"tcp_open": ["fail", "fail"]}
    if tolerated:
        _libuv_test(preset=run_preset)
    else:
        with pytest.raises(SystemExit, match="failing tests: tcp_open"):
            _libuv_test(preset=run_preset)


@pytest.mark.parametrize(
    ("extra", "preset"),
    [([], None), (["--preset", "mingw-i686-release"], "mingw-i686-release")],
)
def test_libuv_test_command_line_passes_the_preset(
    monkeypatch: pytest.MonkeyPatch, extra: list[str], preset: str | None
) -> None:
    seen: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        dev,
        "cmd_libuv_test",
        lambda variant, **kwargs: seen.append((variant, kwargs["preset"])),
    )
    dev.main(["libuv-test", "legacy", *extra])
    assert seen == [("legacy", preset)]


# --- the cross-built tree (win --with-build, test-prebuilt) -------------------

_PREBUILT = "mingw-i686-release"
_HEAD = "06c7be2" + "0" * 33
_TEST_SET = (
    "tazd.exe",
    ".taz-source",
    "tests/taz_tests.exe",
    "tests/taz_test_sleeper.exe",
    "tests/taz_test_grandchild.exe",
    "tests/taz_test_treeparent.exe",
    "tests/taz_test_exiter.exe",
    "tests/taz_test_echo.exe",
    "tests/taz_test_format.exe",
    "libuv-test/stock/build/uv_run_tests_a.exe",
    "libuv-test/stock/build/uv_run_tests_a_no_ext",
    "libuv-test/stock/build/.taz-source",
    "libuv-test/legacy/build/uv_run_tests_a.exe",
    "libuv-test/legacy/build/uv_run_tests_a_no_ext",
    "libuv-test/legacy/build/.taz-source",
    "libuv-test/forced/build/uv_run_tests_a.exe",
    "libuv-test/forced/build/uv_run_tests_a_no_ext",
    "libuv-test/forced/build/.taz-source",
)
_STAMPS = [n for n in _TEST_SET if n.endswith(".taz-source")]


@pytest.fixture
def prebuilt_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """HEAD's clean cross-built tree with the whole test set, under tmp_path."""
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    monkeypatch.setattr(dev, "git_head", lambda: _HEAD)
    tree = tmp_path / "daemon" / "build" / _PREBUILT
    for name in _TEST_SET:
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_bytes(b"MZ")
    for stamp in _STAMPS:
        (tree / stamp).write_text(f"{_HEAD} clean\n")
    return tree


def test_the_build_tree_files_are_the_whole_test_set() -> None:
    assert sorted(dev.build_tree_files()) == sorted(_TEST_SET)


@pytest.mark.parametrize("name", [n for n in _TEST_SET if n not in _STAMPS])
def test_build_tree_problem_names_a_missing_file(
    prebuilt_tree: Path, name: str
) -> None:
    (prebuilt_tree / name).unlink()
    assert dev.missing_build_files(_PREBUILT) == [name]
    why = dev.build_tree_problem(_PREBUILT)
    assert f"{name} missing from daemon/build/{_PREBUILT}" in why
    # The hint names what builds that file: `just build` makes no libuv runner.
    if name.startswith("libuv-test/"):
        variant = name.split("/")[1]
        assert f"`just libuv-test {variant} --preset {_PREBUILT}`" in why
    else:
        assert f"`just build {_PREBUILT}`" in why


def test_build_tree_problem_needs_only_the_asked_libuv_runners(
    prebuilt_tree: Path,
) -> None:
    for variant in ("stock", "forced"):
        (prebuilt_tree / f"libuv-test/{variant}/build/uv_run_tests_a.exe").unlink()
    assert dev.build_tree_problem(_PREBUILT, ["legacy"]) is None
    assert "libuv-test/stock" in dev.build_tree_problem(_PREBUILT)


@pytest.mark.parametrize(
    ("stamp", "message"),
    [
        (None, "does not record the commit"),
        (f"{_HEAD} dirty", "built with uncommitted changes under daemon/"),
        ("deadbeef clean", "was built at deadbeef, HEAD is"),
    ],
)
@pytest.mark.parametrize("which", _STAMPS)
def test_build_tree_problem_refuses_another_build(
    prebuilt_tree: Path, stamp: str | None, message: str, which: str
) -> None:
    if stamp is None:
        (prebuilt_tree / which).unlink()
    else:
        (prebuilt_tree / which).write_text(stamp + "\n")
    why = dev.build_tree_problem(_PREBUILT)
    assert message in why
    if which == ".taz-source":
        assert why.startswith(f"daemon/build/{_PREBUILT} ")
        assert why.endswith(f"`just build {_PREBUILT}`")
    else:
        # A runner is not rebuilt by `just build`: its own stamp names what is.
        variant = which.split("/")[1]
        assert why.startswith(f"the libuv {variant} runner in daemon/build/")
        assert why.endswith(f"`just libuv-test {variant} --preset {_PREBUILT}`")


def test_build_tree_problem_ignores_the_stamps_of_runners_not_asked_for(
    prebuilt_tree: Path,
) -> None:
    (prebuilt_tree / "libuv-test/stock/build/.taz-source").write_text("x clean\n")
    assert dev.build_tree_problem(_PREBUILT, ["legacy"]) is None
    assert dev.build_tree_problem(_PREBUILT, []) is None


@pytest.mark.parametrize(
    ("args", "variants"),
    [
        ([], ()),
        (["smoke-prebuilt", _PREBUILT], ()),
        (["test-prebuilt", _PREBUILT], ("legacy", "forced")),
        (["test-prebuilt", _PREBUILT, "--libuv", "stock,forced"], ("stock", "forced")),
        (
            [
                "test-prebuilt",
                _PREBUILT,
                "--libuv",
                "stock",
                "legacy",
                "--timeout",
                "9",
            ],
            ("stock", "legacy"),
        ),
        (["test-prebuilt", _PREBUILT, "--libuv=forced"], ("forced",)),
        # libuv-test runs a copied runner only with --preset.
        (["libuv-test", "forced", "--preset", _PREBUILT], ("forced",)),
        (["libuv-test", "--preset", _PREBUILT, "stock"], ("stock",)),
        (["libuv-test", "--jobs", "4", "legacy", f"--preset={_PREBUILT}"], ("legacy",)),
        (["libuv-test", "forced"], ()),
        (["libuv-test", "nope", "--preset", _PREBUILT], ()),
        (["libuv-test", "--preset"], ()),
        (["test-c", _PREBUILT], ()),
    ],
)
def test_with_build_libuv_takes_the_runners_the_recipe_runs(
    args: list[str], variants: tuple[str, ...]
) -> None:
    assert dev.with_build_libuv(args) == variants


def test_with_build_libuv_refuses_an_unknown_variant() -> None:
    with pytest.raises(SystemExit, match="--libuv takes"):
        dev.with_build_libuv(["test-prebuilt", _PREBUILT, "--libuv", "nope"])


# --- test-prebuilt ------------------------------------------------------------


class _Stages:
    """Stands in for every stage of test-prebuilt and records the calls."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[Any, ...]] = []
        # stage name -> what that stage raises
        self.raises: dict[str, BaseException] = {}
        # stage name -> the time limit it ran under
        self.timeouts: dict[str, float] = {}
        # stage name -> where a timed-out run's leftovers are looked for
        self.strays: dict[str, Path | None] = {}
        monkeypatch.setattr(dev, "IS_WINDOWS", True)
        monkeypatch.setattr(dev, "run", self.run)
        monkeypatch.setattr(dev, "run_bounded", self.run_bounded)
        monkeypatch.setattr(dev, "cmd_test_py_system", self.system)
        monkeypatch.setattr(dev, "cmd_libuv_test", self.libuv)

    def _record(self, stage: str, *call: Any) -> None:
        self.calls.append((stage, *call))
        if stage in self.raises:
            raise self.raises[stage]

    def run(self, cmd: Sequence[str | Path], *, cwd: Path | None = None) -> int:
        pytest.fail(f"a stage ran without a time limit: {cmd}")

    def run_bounded(
        self,
        cmd: Sequence[str | Path],
        *,
        timeout: float,
        cwd: Path | None = None,
        strays: Path | None = None,
    ) -> None:
        words = [str(c) for c in cmd]
        stage = "test-py" if "pytest" in words else Path(words[0]).stem
        self.timeouts[stage] = timeout
        self.strays[stage] = strays
        self._record(stage, words, cwd)

    def system(self, daemon: Path, timeout: int, pytest_args: list[str]) -> None:
        self._record("test-py-system", daemon, timeout, pytest_args)
        raise SystemExit(0)  # the real one always exits, also on success

    def libuv(self, variant: str, **kwargs: Any) -> None:
        self._record(f"libuv {variant}", kwargs)

    @property
    def order(self) -> list[str]:
        return [str(c[0]) for c in self.calls]


_ALL_STAGES = [
    "taz_tests",
    "taz_test_format",
    "test-py",
    "test-py-system",
    "libuv stock",
    "libuv legacy",
    "libuv forced",
]


def test_test_prebuilt_runs_every_suite_against_the_trees_binaries(
    prebuilt_tree: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stages = _Stages(monkeypatch)
    dev.cmd_test_prebuilt(_PREBUILT, libuv=["stock", "legacy", "forced"], timeout=420)

    assert stages.order == _ALL_STAGES
    tests = prebuilt_tree / "tests"
    daemon = prebuilt_tree / "tazd.exe"
    # The C tests run from their own directory, as ctest runs them.
    assert stages.calls[0][1:] == ([str(tests / "taz_tests.exe")], tests)
    assert stages.calls[1][1:] == ([str(tests / "taz_test_format.exe")], tests)
    assert stages.calls[2][1] == [
        sys.executable,
        "-m",
        "pytest",
        f"--daemon={daemon}",
    ]
    assert stages.calls[3][1:] == (daemon, 420, [])
    limits = dev.PREBUILT_STAGE_TIMEOUTS
    assert stages.timeouts == {
        "taz_tests": limits["taz_tests"],
        "taz_test_format": limits["format"],
        "test-py": limits["test-py"],
    }
    # A timed-out stage's orphans (tazd, the test helpers) run from the tree.
    assert stages.strays == dict.fromkeys(stages.timeouts, prebuilt_tree)
    baseline = dev.LIBUV_TEST_TREE / _PREBUILT / "stock" / "results.json"
    assert [c[1] for c in stages.calls[4:]] == [
        {"build_only": False, "baseline": b, "jobs": None, "preset": _PREBUILT}
        for b in (None, baseline, baseline)
    ]
    out = capsys.readouterr().out
    for name in ("taz_tests", "format", "test-py", "test-py-system", "libuv forced"):
        assert re.search(
            rf"^test-prebuilt {_PREBUILT}: {name} pass \(\d+s\)$", out, re.M
        )
    assert f"test-prebuilt {_PREBUILT}: all 7 stages passed" in out


@pytest.mark.parametrize("variants", [["legacy"], ["legacy", "stock"]])
def test_test_prebuilt_judges_against_stock_only_when_stock_ran_before(
    prebuilt_tree: Path, monkeypatch: pytest.MonkeyPatch, variants: list[str]
) -> None:
    stages = _Stages(monkeypatch)
    dev.cmd_test_prebuilt(_PREBUILT, libuv=variants, timeout=900)
    assert [c[1]["baseline"] for c in stages.calls[4:]] == [None] * len(variants)


@pytest.mark.parametrize(
    "error",
    [SystemExit(1), SystemExit("error: failing tests: x"), OSError("cannot start")],
)
@pytest.mark.parametrize(
    ("stage", "label"),
    [
        ("taz_tests", "taz_tests"),
        ("test-py-system", "test-py-system"),
        ("libuv stock", "libuv stock"),
    ],
)
def test_test_prebuilt_runs_the_rest_after_a_failure_and_then_fails(
    prebuilt_tree: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stage: str,
    label: str,
    error: BaseException,
) -> None:
    stages = _Stages(monkeypatch)
    if stage == "test-py-system":

        def system(*_a: Any) -> None:
            stages.calls.append((stage,))
            raise error

        monkeypatch.setattr(dev, "cmd_test_py_system", system)
    else:
        stages.raises[stage] = error
    with pytest.raises(SystemExit) as exc:
        dev.cmd_test_prebuilt(
            _PREBUILT, libuv=["stock", "legacy", "forced"], timeout=900
        )
    assert str(exc.value) == (
        f"error: test-prebuilt {_PREBUILT}: 1 of 7 stages failed: {label}"
    )
    assert stages.order == _ALL_STAGES
    captured = capsys.readouterr()
    assert f"test-prebuilt {_PREBUILT}: {label} FAIL (" in captured.out
    if isinstance(error.args[0], str):
        assert error.args[0] in captured.err  # the reason is not swallowed


def test_test_prebuilt_does_not_swallow_an_interrupt(
    prebuilt_tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stages = _Stages(monkeypatch)
    stages.raises["taz_tests"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        dev.cmd_test_prebuilt(_PREBUILT, libuv=["legacy"], timeout=900)
    assert stages.order == ["taz_tests"]


@pytest.mark.parametrize(
    ("break_it", "message"),
    [
        ("stale", "was built at deadbeef, HEAD is"),
        ("no-helper", "tests/taz_test_sleeper.exe missing"),
        ("no-runner", "libuv-test/legacy/build/uv_run_tests_a.exe missing"),
    ],
)
def test_test_prebuilt_refuses_before_any_stage(
    prebuilt_tree: Path,
    monkeypatch: pytest.MonkeyPatch,
    break_it: str,
    message: str,
) -> None:
    if break_it == "stale":
        (prebuilt_tree / ".taz-source").write_text("deadbeef clean\n")
    elif break_it == "no-helper":
        (prebuilt_tree / "tests/taz_test_sleeper.exe").unlink()
    else:
        (prebuilt_tree / "libuv-test/legacy/build/uv_run_tests_a.exe").unlink()
    stages = _Stages(monkeypatch)
    with pytest.raises(SystemExit, match=re.escape(message)):
        dev.cmd_test_prebuilt(_PREBUILT, libuv=["legacy"], timeout=900)
    assert stages.calls == []


def test_test_prebuilt_fails_clearly_off_windows(
    prebuilt_tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stages = _Stages(monkeypatch)
    monkeypatch.setattr(dev, "IS_WINDOWS", False)
    command = f"just win --with-build {_PREBUILT} test-prebuilt {_PREBUILT}"
    with pytest.raises(SystemExit, match=re.escape(command)):
        dev.cmd_test_prebuilt(_PREBUILT, libuv=["legacy"], timeout=900)
    assert stages.calls == []


def test_test_prebuilt_takes_only_a_mingw_preset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stages = _Stages(monkeypatch)
    with pytest.raises(SystemExit, match="takes a mingw preset"):
        dev.cmd_test_prebuilt("windows-release", libuv=["legacy"], timeout=900)
    assert stages.calls == []


@pytest.mark.parametrize(
    ("flags", "libuv", "timeout"),
    [
        ([], ["legacy", "forced"], 900),
        (
            ["--libuv", "stock,legacy,forced", "--timeout", "420"],
            ["stock", "legacy", "forced"],
            420,
        ),
        # `just` on Windows hands the flags to PowerShell, which splits an
        # unquoted a,b,c into three arguments.
        (["--libuv", "stock", "legacy", "forced"], ["stock", "legacy", "forced"], 900),
    ],
)
def test_main_dispatches_test_prebuilt(
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
    libuv: list[str],
    timeout: int,
) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(dev, "cmd_test_prebuilt", lambda p, **kw: seen.append((p, kw)))
    dev.main(["test-prebuilt", _PREBUILT, *flags])
    assert seen == [(_PREBUILT, {"libuv": libuv, "timeout": timeout})]


@pytest.mark.parametrize("value", ["legacy,nonsense", ","])
def test_main_rejects_an_unknown_libuv_variant(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setattr(
        dev, "cmd_test_prebuilt", lambda *_a, **_k: pytest.fail("must not run")
    )
    with pytest.raises(SystemExit, match="--libuv takes"):
        dev.main(["test-prebuilt", _PREBUILT, "--libuv", value])


def test_justfile_test_prebuilt_has_no_build_dependency() -> None:
    planned = _just_dry_run(
        "test-prebuilt", _PREBUILT, "--libuv", "stock,legacy"
    ).strip()
    assert planned.endswith(f"dev.py test-prebuilt {_PREBUILT} --libuv stock,legacy")
    assert len(planned.splitlines()) == 1


# --- test-c refuses a cross-build before building it --------------------------


@pytest.mark.parametrize("preset", ["mingw-i686-release", "mingw-x86_64-release"])
def test_test_c_guard_refuses_a_mingw_preset_off_windows(
    monkeypatch: pytest.MonkeyPatch, preset: str
) -> None:
    monkeypatch.setattr(dev, "IS_WINDOWS", False)
    command = f"just win --with-build {preset} test-prebuilt {preset}"
    with pytest.raises(SystemExit, match=re.escape(command)) as exc:
        dev.main(["test-c-guard", preset])
    assert "Windows cross-build" in str(exc.value)


@pytest.mark.parametrize(
    ("windows", "preset"),
    [(False, "linux-debug"), (False, "linux-musl-release"), (True, "windows-debug")],
)
def test_test_c_guard_lets_native_presets_through(
    monkeypatch: pytest.MonkeyPatch, windows: bool, preset: str
) -> None:
    monkeypatch.setattr(dev, "IS_WINDOWS", windows)
    dev.main(["test-c-guard", preset])


def test_justfile_test_c_runs_the_guard_before_anything_builds() -> None:
    planned = _just_dry_run("test-c", "mingw-i686-release").splitlines()
    assert planned[0].endswith("dev.py test-c-guard mingw-i686-release")
    assert any("dev.py configure mingw-i686-release" in line for line in planned[1:])


@pytest.mark.parametrize("arch", ["i686", "x86_64"])
def test_mingw_forced_accepts_what_the_msvc_forced_run_accepts(arch: str) -> None:
    # Both runners keep libuv's asserts on, so udp_open's assert(0) fails
    # both; a mingw-only entry would be a new finding.
    msvc = dev.LIBUV_TEST_ACCEPTED[("Windows", "native", "forced")]
    mingw = dev.LIBUV_TEST_ACCEPTED[("Windows", f"mingw-{arch}", "forced")]
    assert mingw == msvc
    assert "udp_open" in mingw


# --- ci.yml: the mingw build -> test pair --------------------------------------

_MINGW_PRESETS = ["mingw-i686-release", "mingw-x86_64-release"]


def _ci_job(name: str) -> dict[str, Any]:
    workflow = yaml.safe_load(
        (dev.ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    job: dict[str, Any] = workflow["jobs"][name]
    return job


def _uploads(job: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        step["with"]["name"]: step
        for step in job["steps"]
        if step.get("uses", "").startswith("actions/upload-artifact@")
    }


@pytest.mark.parametrize("name", ["windows-legacy-build", "windows-legacy-test"])
def test_ci_mingw_jobs_cover_both_presets_under_their_release_names(name: str) -> None:
    entries = _ci_job(name)["strategy"]["matrix"]["include"]
    assert {e["preset"]: e["artifact"] for e in entries} == {
        p: dev.RELEASE_ARTIFACTS[p] for p in _MINGW_PRESETS
    }
    for entry in entries:
        assert entry["preset"] == f"mingw-{entry['arch']}-release"


_BUILT = "${{ !cancelled() && steps.build.outcome == 'success' }}"


def _runs(job: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The job's `run:` steps by their command."""
    return {step["run"]: step for step in job["steps"] if "run" in step}


def test_ci_mingw_build_uploads_exactly_what_test_prebuilt_requires() -> None:
    upload = _uploads(_ci_job("windows-legacy-build"))["${{ matrix.artifact }}-build"]
    root = "daemon/build/${{ matrix.preset }}/"
    paths = [line.strip() for line in upload["with"]["path"].splitlines()]
    assert sorted(filter(None, paths)) == sorted(
        root + f
        for f in (
            *dev.build_tree_files(dev.TEST_PREBUILT_LIBUV_DEFAULT),
            "LICENSE",
            "THIRD_PARTY_NOTICES",
        )
    )
    # .taz-source is a dot-file, which the action drops by default.
    assert upload["with"]["include-hidden-files"] is True
    assert upload["with"]["if-no-files-found"] == "error"
    assert dev.TEST_PREBUILT_LIBUV_DEFAULT == ("legacy", "forced")
    # Both runners must have been built, or the test job finds a gap.
    assert upload["if"] == (
        "${{ !cancelled() && steps.libuv-runner.outcome == 'success'"
        " && steps.libuv-runner-forced.outcome == 'success' }}"
    )


def test_ci_mingw_build_checks_every_binary_before_handing_it_on() -> None:
    build = _ci_job("windows-legacy-build")
    runs = _runs(build)
    steps = {step["id"]: step for step in build["steps"] if "id" in step}
    assert steps["build"]["run"] == "just build ${{ matrix.preset }}"
    for check in (
        "just verify-static ${{ matrix.preset }}",
        "just verify-imports ${{ matrix.preset }}",
        "just libuv-imports ${{ matrix.preset }}",
    ):
        assert runs[check]["if"] == _BUILT
    assert runs["just notices-check"]["if"] == (
        "${{ !cancelled() && steps.deps.outcome == 'success' }}"
    )
    assert steps["libuv-runner"]["run"] == (
        "just libuv-test legacy --preset ${{ matrix.preset }}"
    )
    assert steps["libuv-runner"]["if"] == _BUILT
    assert steps["libuv-runner-forced"]["run"] == (
        "just libuv-test forced --preset ${{ matrix.preset }}"
    )
    assert steps["libuv-runner-forced"]["if"] == _BUILT
    copy = runs["cp LICENSE THIRD_PARTY_NOTICES daemon/build/${{ matrix.preset }}/"]
    assert copy["if"] == _BUILT


def test_ci_mingw_staging_binary_ships_with_its_notices() -> None:
    upload = _uploads(_ci_job("windows-legacy-build"))["${{ matrix.artifact }}-staging"]
    root = "daemon/build/${{ matrix.preset }}/"
    paths = sorted(filter(None, map(str.strip, upload["with"]["path"].splitlines())))
    assert paths == sorted(
        root + f for f in ("tazd.exe", "LICENSE", "THIRD_PARTY_NOTICES")
    )
    assert upload["if"] == _BUILT


def test_ci_mingw_release_bundle_waits_for_every_suite() -> None:
    build, test = _ci_job("windows-legacy-build"), _ci_job("windows-legacy-test")
    # The build job has run nothing yet, so it must not publish a release name.
    assert "${{ matrix.artifact }}" not in _uploads(build)
    assert test["needs"] == "windows-legacy-build"
    steps = {step["id"]: step for step in test["steps"] if "id" in step}
    assert steps["tests"]["run"] == (
        "just test-prebuilt ${{ matrix.preset }} --libuv legacy,forced --timeout 420"
    )
    assert "if" not in steps["tests"]
    # Exactly: `always() || ...` or a missing `success` would publish a binary
    # whose suites failed.
    assert steps["release-bundle"]["if"] == (
        "${{ !cancelled() && steps.tests.outcome == 'success' }}"
    )
    # Through dev.py: the recipe would build, and this runner has no toolchain.
    assert steps["release-bundle"]["run"] == (
        "uv run python tools/dev.py release-bundle ${{ matrix.preset }}"
    )
    assert steps["release-verify-bundle"]["if"] == (
        "${{ !cancelled() && steps.release-bundle.outcome == 'success' }}"
    )
    assert steps["release-verify-bundle"]["run"] == (
        "just verify-release-bundle ${{ matrix.preset }}"
    )
    upload = _uploads(test)["${{ matrix.artifact }}"]
    assert upload["if"] == (
        "${{ !cancelled() && steps.release-verify-bundle.outcome == 'success' }}"
    )
    assert upload["with"]["path"] == "out/release/${{ matrix.artifact }}"


def test_ci_linux_gcc_checks_the_libuv_patches_are_guard_only() -> None:
    steps = [
        s
        for s in _ci_job("linux")["steps"]
        if s.get("run") == "just libuv-patches check"
    ]
    assert len(steps) == 1
    # Its own step, on the entry that runs the main checks, and it must still
    # run after an earlier check went red.
    assert steps[0]["if"] == (
        "${{ !cancelled() && steps.deps.outcome == 'success'"
        " && contains(matrix.checks, 'main') }}"
    )


def test_ci_linux_gcc_fetches_the_export_tables_before_its_tests() -> None:
    steps = _ci_job("linux")["steps"]
    runs = [s.get("run") for s in steps]
    fetch = runs.index("just export-tables")
    assert runs.count("just export-tables") == 1
    assert runs.index("just build") < fetch < runs.index("just test")
    # A failed fetch must not skip the tests, which wait only for the build.
    assert (
        steps[fetch]["if"] == "${{ !cancelled() && contains(matrix.checks, 'main') }}"
    )
    assert "export-tables" not in steps[runs.index("just test")]["if"]


def test_ci_windows_release_bundle_waits_for_verify_imports() -> None:
    steps = {s["id"]: s for s in _ci_job("windows")["steps"] if "id" in s}
    imports = steps["release-verify-imports"]
    assert imports["run"] == "just verify-imports windows-release"
    assert "contains(matrix.checks, 'release')" in imports["if"]
    assert "continue-on-error" not in imports
    assert "steps.release-verify.outcome == 'success'" in steps["release-bundle"]["if"]
    assert (
        "steps.release-verify-imports.outcome == 'success'"
        in steps["release-bundle"]["if"]
    )


def test_ci_linux_release_bundle_waits_for_the_container_run() -> None:
    steps = {s["id"]: s for s in _ci_job("linux")["steps"] if "id" in s}
    remote = steps["release-test-remote"]
    assert remote["run"] == "just test-remote-container ${{ matrix.conan-preset }}"
    assert "contains(matrix.checks, 'release')" in remote["if"]
    assert "continue-on-error" not in remote
    assert (
        "steps.release-test-remote.outcome == 'success'"
        in (steps["release-bundle"]["if"])
    )


def test_ci_windows_release_bundle_waits_for_the_local_remote_run() -> None:
    steps = {s["id"]: s for s in _ci_job("windows")["steps"] if "id" in s}
    remote = steps["release-test-remote"]
    assert remote["run"] == (
        "just test-remote-local daemon/build/windows-release/tazd.exe"
    )
    assert "contains(matrix.checks, 'release')" in remote["if"]
    assert "continue-on-error" not in remote
    assert (
        "steps.release-test-remote.outcome == 'success'"
        in (steps["release-bundle"]["if"])
    )


def test_ci_aarch64_has_no_remote_step() -> None:
    # Recorded in decisions.md: the job cross-builds on x86_64, no docker run
    # of the foreign binary is possible there, and the native arm job already
    # runs the same Python suite against it.
    runs = [s.get("run", "") for s in _ci_job("linux-arm-test")["steps"]]
    assert not [r for r in runs if "test-remote" in r]


_FORCED = "windows-forced-legacy-debug"
_FORCED_TAZD = f"daemon/build/{_FORCED}/tazd.exe"


def test_ci_windows_forced_entry_runs_every_suite_against_the_forced_build() -> None:
    job = _ci_job("windows")
    entries = {e["conan-preset"]: e for e in job["strategy"]["matrix"]["include"]}
    forced = entries[_FORCED]
    assert forced["checks"] == ["forced"]
    assert forced["mise-tools"] == "uv just prek cmake ninja"
    assert forced["timeout"] == 40
    # The timeout is an expression; no other entry sets one, so they keep 20.
    assert job["timeout-minutes"] == "${{ matrix.timeout || 20 }}"
    assert [n for n, e in entries.items() if "timeout" in e] == [_FORCED]
    # Nothing but the forced entry lists the forced check.
    assert [e["conan-preset"] for e in entries.values() if "forced" in e["checks"]] == [
        _FORCED
    ]

    ours = [s for s in job["steps"] if "forced" in str(s.get("if", "")) and "run" in s]
    assert [s["run"] for s in ours] == [
        f"just build {_FORCED}",
        f"just test-c {_FORCED}",
        f"just test-py --daemon {_FORCED_TAZD}",
        f"just preset={_FORCED} test-py-system --daemon {_FORCED_TAZD} --timeout 420",
        "just libuv-test forced",
    ]
    gate = "contains(matrix.checks, 'forced')"
    for step in ours:
        assert step["if"].startswith("${{ !cancelled() && steps.")
        assert step["if"].endswith(f" && {gate} }}}}")
    build = ours[0]
    assert build["id"] == "forced-build"
    assert "steps.deps.outcome == 'success'" in build["if"]
    # The suites that run the built binary wait for its build; libuv-test
    # builds its own tree.
    for step in ours[1:4]:
        assert "steps.forced-build.outcome == 'success'" in step["if"]
    assert "steps.deps.outcome == 'success'" in ours[4]["if"]
    assert ours[4]["id"] == "forced-libuv"
    # Its per-test logs are uploaded when it fails.
    upload = _uploads(job)["windows-forced-libuv-test-logs"]
    assert (
        upload["if"] == "${{ !cancelled() && steps.forced-libuv.outcome == 'failure' }}"
    )
    assert upload["with"]["path"].split() == [
        "out/libuv-test/forced/*.log",
        "out/libuv-test/forced/results.json",
    ]
    # Required means an ordinary job.
    assert "continue-on-error" not in job
    assert not [s for s in job["steps"] if "continue-on-error" in s]


def test_ci_windows_release_bundle_ignores_the_forced_steps() -> None:
    steps = {s["id"]: s for s in _ci_job("windows")["steps"] if "id" in s}
    assert "forced" not in steps["release-bundle"]["if"]


def test_ci_aarch64_runs_the_unit_tests_even_when_the_format_check_fails() -> None:
    step = next(
        s
        for s in _ci_job("linux-arm-test")["steps"]
        if s.get("name") == "C unit tests (native aarch64)"
    )
    script = step["run"]
    assert '(cd "$d" && ./taz_test_format) || status=1' in script
    assert '(cd "$d" && ./taz_tests) || status=1' in script
    assert script.rstrip().endswith('exit "$status"')


# --- export tables (import-floor allowlist) -------------------------------------

_TABLE_TEXT = """\
[KERNEL32.dll]
1=AcquireSRWLockExclusive
2=CloseHandle
5

[msvcrt.dll]
10=_snwprintf
"""


def _point_table_at(monkeypatch: pytest.MonkeyPatch, table: Any, source: Path) -> None:
    monkeypatch.setattr(dev, "export_table_url", lambda _t: source.resolve().as_uri())
    assert table  # the pin under test is passed to ensure_export_table


def test_export_table_pins() -> None:
    assert dev.YY_THUNKS_COMMIT == "34cef89dbe0609cc9e15f61c22f3e1981a6db279"
    assert {k: [f.label for f in v] for k, v in dev.IMPORT_FLOORS.items()} == {
        "mingw-i686-release": [
            "Windows 2000 SP4 x86 (derived from mingw-w64 d3ebccee)",
            "Windows XP SP3 x86 (YY-Thunks 5.1.2600)",
        ],
        "mingw-x86_64-release": ["Windows Server 2003 / XP x64 (YY-Thunks 5.2.3790)"],
        "windows-release": ["Windows Vista x64 (YY-Thunks 6.0.6000)"],
    }
    tables = _yy_floors()
    assert [(t.file, t.sha256) for t in tables] == [
        (
            "x86/5.1.2600.txt",
            "3b050a47046c6a0ee8b48222f8c4bff842739dbcf02c61f195f4a451e1691d6f",
        ),
        (
            "x64/5.2.3790.txt",
            "72c1f42e6fcaa13a6d847390229e38bd1625a94a597fd9f95bf8ba39dbbf378d",
        ),
        (
            "x64/6.0.6000.txt",
            "51e5671218318ed14fcbc0593254a104596c86b64a57397634ffc6a7bfd9796f",
        ),
    ]
    for table in tables:
        url = dev.export_table_url(table)
        assert url == (
            "https://raw.githubusercontent.com/Chuyu-Team/YY-Thunks/"
            f"{dev.YY_THUNKS_COMMIT}/src/YY.Depends.Analyzer/Config/{table.file}"
        )
    derived = dev.IMPORT_FLOORS["mingw-i686-release"][0]
    assert derived.release == "2000sp4"
    assert derived.checked is dev.CHECKED_2000_EXPORTS


def _yy_floors() -> list[Any]:
    """Every dumped table any preset is judged by."""
    return [
        floor
        for floors in dev.IMPORT_FLOORS.values()
        for floor in floors
        if isinstance(floor, dev.ExportTable)
    ]


def test_export_table_path_honours_cache_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAZ_CACHE_DIR", str(tmp_path))
    table = dev.EXPORTS_XP_SP3_X86
    assert dev.export_table_path(table) == (
        tmp_path / "export-tables" / "x86-5.1.2600.txt"
    )


def test_ensure_export_table_reuses_a_valid_cached_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAZ_CACHE_DIR", str(tmp_path))
    data = _TABLE_TEXT.encode()
    table = dev.ExportTable("x86/t.txt", hashlib.sha256(data).hexdigest(), "t")
    cached = dev.export_table_path(table)
    cached.parent.mkdir(parents=True)
    cached.write_bytes(data)
    monkeypatch.setattr(dev.urllib.request, "urlopen", _no_network)
    assert dev.ensure_export_table(table) == cached


def test_ensure_export_table_fetches_and_refetches_a_corrupt_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAZ_CACHE_DIR", str(tmp_path / "cache"))
    source = tmp_path / "src.txt"
    source.write_bytes(_TABLE_TEXT.encode())
    table = dev.ExportTable(
        "x64/t.txt", hashlib.sha256(source.read_bytes()).hexdigest(), "t"
    )
    _point_table_at(monkeypatch, table, source)
    cached = dev.export_table_path(table)
    cached.parent.mkdir(parents=True)
    cached.write_text("corrupt")
    assert dev.ensure_export_table(table) == cached
    assert cached.read_bytes() == source.read_bytes()
    assert [p.name for p in cached.parent.iterdir()] == ["x64-t.txt"]


def test_ensure_export_table_refuses_a_corrupt_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAZ_CACHE_DIR", str(tmp_path / "cache"))
    source = tmp_path / "src.txt"
    source.write_text("tampered")
    wrong = "0" * 64
    table = dev.ExportTable("x64/t.txt", wrong, "t")
    _point_table_at(monkeypatch, table, source)
    with pytest.raises(SystemExit, match=wrong):
        dev.ensure_export_table(table)
    assert list(dev.export_table_path(table).parent.iterdir()) == []


def test_ensure_export_table_retries_once_then_names_the_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TAZ_CACHE_DIR", str(tmp_path / "cache"))
    table = dev.ExportTable("x64/t.txt", "0" * 64, "t")
    _point_table_at(monkeypatch, table, tmp_path / "missing.txt")
    sleeps: list[float] = []
    monkeypatch.setattr(dev.time, "sleep", sleeps.append)
    with pytest.raises(
        SystemExit, match=r"^error: cannot download file:.*missing\.txt"
    ):
        dev.ensure_export_table(table)
    assert sleeps == [5]
    assert "retrying in 5 s" in capsys.readouterr().err
    assert list(dev.export_table_path(table).parent.iterdir()) == []


@pytest.mark.parametrize(
    "failure",
    [urllib.error.URLError("503"), http.client.IncompleteRead(b"partial")],
)
def test_ensure_export_table_keeps_a_download_that_succeeds_on_the_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    monkeypatch.setenv("TAZ_CACHE_DIR", str(tmp_path / "cache"))
    source = tmp_path / "src.txt"
    source.write_bytes(_TABLE_TEXT.encode())
    table = dev.ExportTable(
        "x64/t.txt", hashlib.sha256(source.read_bytes()).hexdigest(), "t"
    )
    _point_table_at(monkeypatch, table, source)
    real = dev.urllib.request.urlopen
    calls: list[str] = []

    def flaky(url: str, timeout: float) -> Any:
        calls.append(url)
        if len(calls) == 1:
            raise failure
        return real(url, timeout=timeout)

    monkeypatch.setattr(dev.urllib.request, "urlopen", flaky)
    monkeypatch.setattr(dev.time, "sleep", lambda _s: None)
    cached = dev.ensure_export_table(table, quiet=True)
    assert len(calls) == 2
    assert cached.read_bytes() == source.read_bytes()
    assert [p.name for p in cached.parent.iterdir()] == ["x64-t.txt"]


def test_cmd_export_tables_fetches_every_floor(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fetched: list[str] = []

    def fake(table: Any, *, quiet: bool = False) -> Path:
        assert quiet
        fetched.append(table.file)
        return Path("/cache") / str(table.file)

    monkeypatch.setattr(dev, "ensure_export_table", fake)
    monkeypatch.setattr(dev, "ensure_def_file", fake)
    dev.cmd_export_tables()
    assert fetched == [
        *(t.file for t in _yy_floors()),
        "lib32/kernel32.def",
        "lib32/advapi32.def",
        "lib-common/msvcrt.def.in",
    ]
    out = capsys.readouterr().out
    assert out.count("YY-Thunks") == 3
    assert out.count("mingw-w64 d3ebccee") == 3


# --- mingw-w64 import definitions ------------------------------------------------


def test_def_file_pins() -> None:
    assert dev.MINGW_W64_COMMIT == "d3ebccee8801867aaeb0fe8c0e813945392718e1"
    assert {d.dll: (d.file, d.sha256) for d in dev.DEF_FILES} == {
        "kernel32.dll": (
            "lib32/kernel32.def",
            "9274474f72c98c7db4df4cd626da664a563d8938e7c4aeb95f1be05a5147dd07",
        ),
        "advapi32.dll": (
            "lib32/advapi32.def",
            "cf27ab189dce83daa66d3917401aff11b41945addbbee49487c3521e2134a44f",
        ),
        "msvcrt.dll": (
            "lib-common/msvcrt.def.in",
            "9c6391f2d44300354e8de4b5d6f6c0b182c1ef5e3fee198a51b3881e476ed649",
        ),
    }
    for def_file in dev.DEF_FILES:
        assert dev.def_file_url(def_file) == (
            "https://raw.githubusercontent.com/mingw-w64/mingw-w64/"
            f"{dev.MINGW_W64_COMMIT}/mingw-w64-crt/{def_file.file}"
        )


def _local_def_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data: bytes, sha256: str
) -> Any:
    """A DefFile whose URL is a local file holding `data`, pinned to `sha256`."""
    monkeypatch.setenv("TAZ_CACHE_DIR", str(tmp_path / "cache"))
    source = tmp_path / "src.def"
    source.write_bytes(data)
    monkeypatch.setattr(dev, "def_file_url", lambda _d: source.resolve().as_uri())
    return dev.DefFile("t.dll", "lib32/t.def", sha256)


def test_ensure_def_file_fetches_over_a_corrupt_cache_then_reuses_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = b"EXPORTS\n"
    def_file = _local_def_file(
        tmp_path, monkeypatch, data, hashlib.sha256(data).hexdigest()
    )
    cached = dev.def_file_path(def_file)
    assert cached == tmp_path / "cache" / "export-tables" / "mingw-w64-lib32-t.def"
    cached.parent.mkdir(parents=True)
    cached.write_text("corrupt")
    assert dev.ensure_def_file(def_file) == cached
    assert cached.read_bytes() == data
    monkeypatch.setattr(dev.urllib.request, "urlopen", _no_network)
    assert dev.ensure_def_file(def_file) == cached


def test_ensure_def_file_refuses_a_corrupt_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def_file = _local_def_file(tmp_path, monkeypatch, b"tampered", "0" * 64)
    with pytest.raises(SystemExit, match=r"lib32/t\.def checksum mismatch"):
        dev.ensure_def_file(def_file)
    assert list(dev.def_file_path(def_file).parent.iterdir()) == []


def test_ensure_def_file_retries_once_then_names_the_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def_file = _local_def_file(tmp_path, monkeypatch, b"", "0" * 64)
    (tmp_path / "src.def").unlink()
    sleeps: list[float] = []
    monkeypatch.setattr(dev.time, "sleep", sleeps.append)
    with pytest.raises(SystemExit, match=r"^error: cannot download file:.*src\.def"):
        dev.ensure_def_file(def_file)
    assert sleeps == [5]


def test_parse_def_maps_each_header_to_its_exported_names() -> None:
    text = """\
LIBRARY "KERNEL32.dll"
EXPORTS

; a plain comment
; This is list of symbols available in all Windows versions
; continued on a second line
Beep@8
FlsAlloc ; removed in some Windows
InterlockedExchange@8 DATA ; FIXME
@InterlockedPushListSList@16 ; really fastcall
; Insert16hInWin32s@4
Hidden@8 @1000 NONAME
;; This is end of the list ;;
; This is list of symbols added in Windows 2000
GetLongPathNameW@12
"""
    assert dev.parse_def(text, "kernel32.def") == {
        "; This is list of symbols available in all Windows versions": [
            "Beep",
            "FlsAlloc",
            "InterlockedExchange",
            "InterlockedPushListSList",
        ],
        "; This is list of symbols added in Windows 2000": ["GetLongPathNameW"],
    }


def test_parse_def_takes_the_i386_view_of_msvcrt() -> None:
    text = """\
LIBRARY "msvcrt.dll"
EXPORTS
#include "func.def.in"
#ifdef __i386__
; List of I386 C++ mangled symbols which matches the first version
??0bad_cast@@QAE@ABV0@@Z ; has WINAPI (@4)
??_7bad_cast@@6B@ DATA
#endif
#ifdef __x86_64__
; These symbols were added in a section of another architecture
??0bad_cast@@QEAA@AEBV0@@Z
#endif
#if defined(__arm__) || defined(__aarch64__)
__arm_only
#endif
#ifndef __i386__
__not_i386
#endif
#define WITH_ATOLL_ALIAS
; These symbols were added in Windows XP
; There are no new symbols in any Windows 10 system version
_crt_atexit == atexit
__msvcrt_exit DATA == exit
F_I386(_freefls@4 == __freefls@4)
_ctime32 F_I386(== ctime)
F_NON_X64(__p__daylight F_NON_I386(== __daylight))
F_X86_ANY(_x86)
F_NON_ARM64(_non_arm64)
F_NON_I386(_b1); a comment right after the entry
F_X64(_b2)
F_ARM32(_b3)
F_ARM_ANY(_b4)
F_ARM_NATIVE(_b5)
atan2 F_X86_NATIVE(DATA)
_fpreset F_LD80(DATA)
#include "crt-aliases.def.in"
"""
    assert dev.parse_def(text, "msvcrt.def.in") == {
        "; List of I386 C++ mangled symbols which matches the first version": [
            "??0bad_cast@@QAE@ABV0@@Z",
            "??_7bad_cast@@6B@",
        ],
        "; These symbols were added in Windows XP": [
            "atexit",
            "exit",
            "__freefls",
            "ctime",
            "__p__daylight",
            "_x86",
            "_non_arm64",
            "atan2",
            "_fpreset",
        ],
    }


@pytest.mark.parametrize(
    "line",
    [
        "F_NEW_ARCH(foo)",
        "F_I386(foo",
        "foo bar",
        "foo = bar",
        "#else",
        "#if __SIZEOF_LONG__ == 4",
        "#endif",
        # Only the architecture blocks may be tested.
        "#ifdef WITH_ATOLL_ALIAS",
        "#ifndef FIXED_SIZE_SYMBOLS",
        "#if defined(__i386__) || defined(WITH_TZ_ALIASES)",
    ],
)
def test_parse_def_refuses_what_it_cannot_read(line: str) -> None:
    with pytest.raises(SystemExit, match=r"^error: t\.def line 2: cannot parse"):
        dev.parse_def(f"EXPORTS\n{line}\n", "t.def")


@pytest.mark.parametrize(
    "comment",
    [
        # A reworded header: one word more than the pattern knows.
        "; This is the list of symbols added in Windows XP",
        ";; This is end of the list ;;",
    ],
)
def test_parse_def_refuses_names_after_a_comment_that_is_not_a_header(
    comment: str,
) -> None:
    text = (
        "; This is list of symbols available in all Windows versions\n"
        f"Beep@8\n\n{comment}\nGetNativeSystemInfo@4\n"
    )
    with pytest.raises(
        SystemExit,
        match=r"^error: t\.def line 5: 'GetNativeSystemInfo@4' follows a comment",
    ):
        dev.parse_def(text, "t.def")


def test_parse_def_keeps_a_section_across_comments_inside_it() -> None:
    header = "; These symbols were added in Windows ME and Windows 2000"
    text = f"""\
{header}
#ifdef __i386__
; void *__cdecl operator new[](unsigned int)
??_U@YAPAXI@Z
#endif
; Removed@4 ; removed in Windows XP
Kept@4
"""
    assert dev.parse_def(text, "t.def") == {header: ["??_U@YAPAXI@Z", "Kept"]}


def test_parse_def_refuses_an_unterminated_block() -> None:
    with pytest.raises(SystemExit, match=r"^error: t\.def: unterminated #if"):
        dev.parse_def("#ifdef __i386__\nfoo\n", "t.def")


def _cached_defs() -> dict[Any, dict[str, list[str]]]:
    """The pinned definition files, parsed; skips unless all are cached."""
    parsed = {}
    for def_file in dev.DEF_FILES:
        path = _REAL_EXPORT_TABLES / dev.def_file_path(def_file).name
        if (
            not path.is_file()
            or hashlib.sha256(path.read_bytes()).hexdigest() != def_file.sha256
        ):
            pytest.skip(f"{def_file.file} is not cached; run `just export-tables`")
        parsed[def_file] = dev.parse_def(path.read_text(), def_file.file)
    return parsed


def test_parse_def_reads_the_pinned_files() -> None:
    parsed = {d.dll: sections for d, sections in _cached_defs().items()}
    assert {dll: len(sections) for dll, sections in parsed.items()} == {
        "kernel32.dll": 68,
        "advapi32.dll": 39,
        "msvcrt.dll": 14,
    }
    names = {
        dll: {n for section in sections.values() for n in section}
        for dll, sections in parsed.items()
    }
    assert {"GetSystemInfo", "CreateToolhelp32Snapshot"} <= names["kernel32.dll"]
    assert {"atexit", "exit", "__freefls"} <= names["msvcrt.dll"]
    assert not {"_crt_atexit", "__msvcrt_exit"} & names["msvcrt.dll"]
    for dll, found in names.items():
        assert not [n for n in found if not re.fullmatch(r"[A-Za-z_?$][\w?$@]*", n)], (
            dll
        )


# --- the derived NT floor tables -----------------------------------------------

_SIX_DLLS = (
    "ole32.dll",
    "psapi.dll",
    "secur32.dll",
    "user32.dll",
    "userenv.dll",
    "ws2_32.dll",
)


def test_every_header_of_the_pinned_files_is_classified() -> None:
    for def_file, sections in _cached_defs().items():
        releases = dev.DEF_HEADER_RELEASES[def_file.file]
        assert set(releases) == set(sections), def_file.file
        assert set(releases.values()) <= set(dev.NT_RELEASES)


def test_derive_export_table_refuses_an_unknown_header() -> None:
    def_file = dev.DEF_FILES[0]
    header = "; This is list of symbols added in Windows 12"
    sections = dev.parse_def(f"{header}\nNewThing@0\n", def_file.file)
    with pytest.raises(SystemExit, match=r"kernel32\.def: unclassified.*Windows 12"):
        dev.derive_export_table({def_file: sections}, "2000sp4", {})


def test_derive_export_table_refuses_a_classified_header_it_does_not_find(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def_file = dev.DefFile("t.dll", "lib32/t.def", "0" * 64)
    old, new = "; This is list of old", "; This is list of new"
    monkeypatch.setitem(
        dev.DEF_HEADER_RELEASES, def_file.file, {old: "2000", new: "xp"}
    )
    parsed = {def_file: dev.parse_def(f"{old}\nOld@0\n", def_file.file)}
    with pytest.raises(
        SystemExit, match=r"t\.def: classified version header not found: .*new"
    ):
        dev.derive_export_table(parsed, "2000sp4", {})


def test_derive_export_table_takes_the_earliest_header_of_a_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def_file = dev.DefFile("t.dll", "lib32/t.def", "0" * 64)
    old, new = "; This is list of old", "; This is list of new"
    monkeypatch.setitem(
        dev.DEF_HEADER_RELEASES, def_file.file, {old: "2000", new: "xp"}
    )
    text = f"{new}\nBoth@0\nLate@0\n{old}\nBoth@0\n"
    parsed = {def_file: dev.parse_def(text, def_file.file)}
    table = dev.derive_export_table(parsed, "2000sp4", {})
    assert dev.table_has_name(table, "t.dll", "Both")
    assert not dev.table_has_name(table, "t.dll", "Late")
    assert dev.table_has_name(
        dev.derive_export_table(parsed, "xp", {}), "t.dll", "Late"
    )


def test_derived_2000_table_spot_checks() -> None:
    table = dev.derive_export_table(_cached_defs(), "2000sp4", {})
    assert set(table) == {"kernel32.dll", "advapi32.dll", "msvcrt.dll"}
    for dll, name in [
        ("kernel32.dll", "CreateToolhelp32Snapshot"),
        ("kernel32.dll", "GetSystemInfo"),
        ("kernel32.dll", "GetLongPathNameW"),
        ("advapi32.dll", "CreateProcessAsUserW"),
        ("advapi32.dll", "ConvertStringSidToSidW"),
        ("advapi32.dll", "CreateProcessWithLogonW"),
        ("msvcrt.dll", "exit"),
    ]:
        assert dev.table_has_name(table, dll, name), name
    for dll, name in [
        # One name from each XP-era header of each file: classified too early,
        # any of them would let an XP-only import pass the 2000 floor.
        ("kernel32.dll", "GetNativeSystemInfo"),
        ("kernel32.dll", "AttachConsole"),
        ("kernel32.dll", "GetGeoInfoW"),
        ("kernel32.dll", "GetProcessId"),
        ("kernel32.dll", "GetDllDirectoryW"),
        ("kernel32.dll", "EncodePointer"),
        ("kernel32.dll", "GetLogicalProcessorInformation"),
        ("kernel32.dll", "GetProcessDEPPolicy"),
        ("advapi32.dll", "SystemFunction036"),
        ("advapi32.dll", "RegDisablePredefinedCacheEx"),
        ("msvcrt.dll", "_snwprintf_s"),
        ("msvcrt.dll", "_Wcsftime"),
        ("msvcrt.dll", "_aligned_malloc_dbg"),
        # Listed only under the header for XP's own msvcrt.dll.
        ("msvcrt.dll", "_wtof"),
        ("msvcrt.dll", "_resetstkoflw"),
    ]:
        assert not dev.table_has_name(table, dll, name), name


def test_checked_lists_cover_the_recorded_imports_of_the_unannotated_dlls() -> None:
    assert tuple(sorted(dev.CHECKED_2000_EXPORTS)) == _SIX_DLLS
    recorded = {
        (i.dll, i.name)
        for i in _recorded_imports("taz-windows-x86")
        if i.dll in _SIX_DLLS
    }
    checked = {
        (dll, name) for dll, names in dev.CHECKED_2000_EXPORTS.items() for name in names
    }
    assert checked == recorded
    assert all(
        evidence
        for names in dev.CHECKED_2000_EXPORTS.values()
        for evidence in names.values()
    )


@pytest.mark.parametrize(
    ("dll", "name"),
    [
        ("ws2_32.dll", "WSAPoll"),
        ("psapi.dll", "GetProcessImageFileNameW"),
    ],
)
def test_derived_table_fails_a_name_not_on_its_checked_list(
    dll: str, name: str
) -> None:
    table = dev.derive_export_table({}, "2000sp4", dev.CHECKED_2000_EXPORTS)
    listed = dev.PEImport("ws2_32.dll", "WSAStartup", None)
    planted = dev.PEImport(dll, name, None)
    assert dev.judge_imports([listed, planted], table, "2000") == [
        f"{dll}!{name} is not exported by 2000"
    ]


def test_xp_sp3_view_of_the_classification_agrees_with_the_real_dump() -> None:
    """Every name mingw-w64 lists that the derived XP SP3 view lacks must be
    absent from a real XP SP3 export dump: a contradiction means a header is
    classified too late."""
    parsed = _cached_defs()
    dump = _cached_table(dev.EXPORTS_XP_SP3_X86)
    view = dev.derive_export_table(parsed, "xpsp3", {})
    for def_file, sections in parsed.items():
        dll = def_file.dll
        listed = {name for names in sections.values() for name in names}
        lacked = listed - set(view[dll].values())
        real = {name for name in dump[dll].values() if name is not None}
        assert sorted(lacked & real) == [], dll
        print(f"undocumented: {dll} {len(real - listed)} names")


def test_parse_export_table_reads_names_and_bare_ordinals() -> None:
    tables = dev.parse_export_table(_TABLE_TEXT)
    assert tables == {
        "kernel32.dll": {1: "AcquireSRWLockExclusive", 2: "CloseHandle", 5: None},
        "msvcrt.dll": {10: "_snwprintf"},
    }
    assert dev.table_has_name(tables, "KERNEL32.DLL", "CloseHandle")
    assert not dev.table_has_name(tables, "kernel32.dll", "closehandle")
    assert not dev.table_has_name(tables, "ws2_32.dll", "bind")


@pytest.mark.parametrize(
    "text",
    [
        "[kernel32.dll]\nfoo\n",
        "[kernel32.dll]\n1 = x\n",
        "1=orphan\n[kernel32.dll]\n",
        "[msvcrt.dll]\n1=a\n",
    ],
)
def test_parse_export_table_refuses_what_it_cannot_read(text: str) -> None:
    with pytest.raises(SystemExit, match="export table"):
        dev.parse_export_table(text)


# --- PE import readers and the import-floor checker -----------------------------

_READOBJ_IMPORTS = """\
Import {
  Name: KERNEL32.dll
  ImportLookupTableRVA: 0x4DEF8
  Symbol: CloseHandle (0)
}
Import {
  Name: WS2_32.dll
  Symbol: WSAIoctl (59)
  Symbol:  (23)
  Symbol: WSASend (78)
  Symbol:  (111)
}
DelayImport {
  Name: SHELL32.dll
  Attributes: 0x1
  Import {
    Symbol: ShellExecuteA (0)
    Address: 0x140001000
  }
  Import {
    Symbol:  (5)
    Address: 0x140001008
  }
}
"""

# `dumpbin /imports` of the MSVC tazd.exe (trimmed), then of a one-file program
# linked with /DELAYLOAD, both recorded on the Windows VM.
_DUMPBIN_IMPORTS = """\
Dump of file C:\\taz\\daemon\\build\\windows-release\\tazd.exe

File Type: EXECUTABLE IMAGE

  Section contains the following imports:

    KERNEL32.dll
             14004E000 Import Address Table
             140061030 Import Name Table
                     0 time date stamp
                     0 Index of first forwarder reference

                          F1 CloseHandle
                         196 GetLastError

    WS2_32.dll
             14004E6A8 Import Address Table
             1400616D8 Import Name Table
                     0 time date stamp
                     0 Index of first forwarder reference

                          3B WSAIoctl
                             Ordinal    23
                             Ordinal   111
                          4E WSASend

  Section contains the following delay load imports:

    SHELL32.dll
              00000001 Characteristics
      000000014001AB00 Address of HMODULE
      000000014001AAF0 Import Address Table
      00000001400192E0 Import Name Table
      0000000140019300 Bound Import Name Table
      0000000000000000 Unload Import Name Table
                     0 time date stamp

                                    00000001400010AA   1AC ShellExecuteA

  Summary

        2000 .data
        1000 .fptable
"""

_FLOOR_TABLE = """\
[KERNEL32.dll]
1=CloseHandle
2=GetLastError
[ws2_32.dll]
23=WSAStartup
111=WSAIoctl
112=WSASend
[SHELL32.dll]
5=ShellExecuteA
"""


def test_pe_imports_readobj_reads_names_ordinals_and_delay_loads() -> None:
    imports = dev.pe_imports_readobj(_READOBJ_IMPORTS)
    assert imports == [
        dev.PEImport("kernel32.dll", "CloseHandle", None, False),
        dev.PEImport("ws2_32.dll", "WSAIoctl", None, False),
        dev.PEImport("ws2_32.dll", None, 23, False),
        dev.PEImport("ws2_32.dll", "WSASend", None, False),
        dev.PEImport("ws2_32.dll", None, 111, False),
        dev.PEImport("shell32.dll", "ShellExecuteA", None, True),
        dev.PEImport("shell32.dll", None, 5, True),
    ]


def test_pe_imports_dumpbin_reads_names_ordinals_and_delay_loads() -> None:
    imports = dev.pe_imports_dumpbin(_DUMPBIN_IMPORTS)
    assert imports == [
        dev.PEImport("kernel32.dll", "CloseHandle", None, False),
        dev.PEImport("kernel32.dll", "GetLastError", None, False),
        dev.PEImport("ws2_32.dll", "WSAIoctl", None, False),
        dev.PEImport("ws2_32.dll", None, 23, False),
        dev.PEImport("ws2_32.dll", None, 111, False),
        dev.PEImport("ws2_32.dll", "WSASend", None, False),
        dev.PEImport("shell32.dll", "ShellExecuteA", None, True),
    ]


# The delay-load section of a one-file MSVC x64 program calling htons, ntohs
# (ws2_32.lib imports both by ordinal) and ShellExecuteA, linked with
# /DELAYLOAD:ws2_32.dll /DELAYLOAD:shell32.dll: `dumpbin /imports` on the
# Windows VM, then the pinned llvm-readobj on the same exe.
_DUMPBIN_DELAY_ORDINALS = """\
  Section contains the following delay load imports:

    WS2_32.dll
              00000001 Characteristics
      000000014001AB20 Address of HMODULE
      000000014001AB00 Import Address Table
      0000000140019318 Import Name Table
      0000000140019340 Bound Import Name Table
      0000000000000000 Unload Import Name Table
                     0 time date stamp

                                    00000001400010F0       Ordinal    15
                                    00000001400010E4       Ordinal     9

    SHELL32.dll
              00000001 Characteristics
      000000014001AB28 Address of HMODULE
      000000014001AAF0 Import Address Table
      0000000140019308 Import Name Table
      0000000140019358 Bound Import Name Table
      0000000000000000 Unload Import Name Table
                     0 time date stamp

                                    0000000140001175   1AC ShellExecuteA

  Summary
"""

_READOBJ_DELAY_ORDINALS = """\
DelayImport {
  Name: WS2_32.dll
  Attributes: 0x1
  ModuleHandle: 0x1AB20
  ImportAddressTable: 0x1AB00
  ImportNameTable: 0x19318
  BoundDelayImportTable: 0x19340
  UnloadDelayImportTable: 0x0
  Import {
    Symbol:  (15)
    Address: 0x1400010F0
  }
  Import {
    Symbol:  (9)
    Address: 0x1400010E4
  }
}
DelayImport {
  Name: SHELL32.dll
  Attributes: 0x1
  ModuleHandle: 0x1AB28
  ImportAddressTable: 0x1AAF0
  ImportNameTable: 0x19308
  BoundDelayImportTable: 0x19358
  UnloadDelayImportTable: 0x0
  Import {
    Symbol: ShellExecuteA (428)
    Address: 0x140001175
  }
}
"""


def test_both_readers_read_recorded_delay_load_ordinals_alike() -> None:
    expected = [
        dev.PEImport("ws2_32.dll", None, 15, True),
        dev.PEImport("ws2_32.dll", None, 9, True),
        dev.PEImport("shell32.dll", "ShellExecuteA", None, True),
    ]
    assert dev.pe_imports_dumpbin(_DUMPBIN_DELAY_ORDINALS) == expected
    assert dev.pe_imports_readobj(_READOBJ_DELAY_ORDINALS) == expected


@pytest.mark.parametrize(
    ("text", "line"),
    [
        # a Symbol line without its (hint) or (ordinal)
        ("Import {\n  Name: KERNEL32.dll\n  Symbol: CloseHandle\n}\n", 3),
        # a block whose DLL line the reader does not know
        (
            "DelayImport {\n  DllName: SHELL32.dll\n  Import {\n"
            "    Symbol: ShellExecuteA (0)\n  }\n}\n",
            4,
        ),
    ],
)
def test_pe_imports_readobj_refuses_a_symbol_it_cannot_place(
    text: str, line: int
) -> None:
    with pytest.raises(SystemExit, match=f"llvm-readobj --coff-imports line {line}:"):
        dev.pe_imports_readobj(text)


def test_pe_imports_dumpbin_refuses_a_row_it_cannot_read() -> None:
    text = _DUMPBIN_IMPORTS.replace(
        "                          4E WSASend", "   garbage   "
    )
    with pytest.raises(SystemExit, match="cannot parse"):
        dev.pe_imports_dumpbin(text)


def test_pe_imports_readers_read_nothing_from_foreign_text() -> None:
    assert dev.pe_imports_readobj("File: x\n") == []
    assert dev.pe_imports_dumpbin("File Type: EXECUTABLE IMAGE\n") == []


def _floor() -> Any:
    return dev.parse_export_table(_FLOOR_TABLE)


def test_judge_imports_passes_what_the_floor_exports() -> None:
    imports = dev.pe_imports_readobj(_READOBJ_IMPORTS)
    assert dev.judge_imports(imports, _floor(), "floor") == []


def test_judge_imports_fails_a_post_floor_name() -> None:
    imports = [dev.PEImport("kernel32.dll", "InitializeConditionVariable", None)]
    assert dev.judge_imports(imports, _floor(), "Windows XP SP3 x86") == [
        "kernel32.dll!InitializeConditionVariable is not exported by Windows XP SP3 x86"
    ]


def test_judge_imports_compares_dll_names_without_case() -> None:
    imports = [dev.PEImport("kernel32.dll", "CloseHandle", None)]
    assert (
        dev.judge_imports(
            imports,
            dev.parse_export_table(
                _FLOOR_TABLE.upper().replace("CLOSEHANDLE", "CloseHandle")
            ),
            "f",
        )
        == []
    )


def test_judge_imports_fails_an_ordinal_the_table_lacks_and_names_one_it_has() -> None:
    bad = dev.PEImport("ws2_32.dll", None, 999)
    good = dev.PEImport("ws2_32.dll", None, 23)
    assert dev.judge_imports([good, bad], _floor(), "floor") == [
        "ws2_32.dll!#999 is not an ordinal of floor"
    ]
    assert dev.import_text(good, _floor()) == "ws2_32.dll!#23 (WSAStartup)"


def test_judge_imports_fails_a_delay_load_import_the_floor_lacks() -> None:
    imports = [dev.PEImport("shell32.dll", "ShellExecuteExW", None, True)]
    assert dev.judge_imports(imports, _floor(), "floor") == [
        "delay-load shell32.dll!ShellExecuteExW is not exported by floor"
    ]


def test_judge_imports_fails_a_dll_with_no_table() -> None:
    imports = [dev.PEImport("bcrypt.dll", "BCryptGenRandom", None)]
    (error,) = dev.judge_imports(imports, _floor(), "floor")
    assert "bcrypt.dll!BCryptGenRandom" in error and "no export table" in error


def test_judge_imports_fails_an_empty_list() -> None:
    (error,) = dev.judge_imports([], _floor(), "floor")
    assert "import table not read" in error


def test_import_summary_counts_ordinals_and_delay_loads() -> None:
    imports = dev.pe_imports_readobj(_READOBJ_IMPORTS)
    assert dev.import_summary(imports) == (
        "7 imports from 3 DLLs (3 by ordinal, 2 delay-load)"
    )


_IMPORT_SETS = {
    "taz-windows-x86": "mingw-i686-release",
    "taz-windows-x64-legacy": "mingw-x86_64-release",
    "taz-windows-x64": "windows-release",
}


def _recorded_imports(artifact: str) -> list[Any]:
    path = Path(__file__).resolve().parent / "data" / "imports" / f"{artifact}.txt"
    imports = []
    for line in path.read_text().splitlines():
        dll, _, what = line.partition("!")
        if what.startswith("#"):
            imports.append(dev.PEImport(dll, None, int(what[1:])))
        else:
            imports.append(dev.PEImport(dll, what, None))
    return imports


# The autouse fixture gives each test an empty cache; the real tables are read
# from the cache root as it was when the module loaded, never downloaded here
# (`just export-tables` fetches them; CI's Linux GCC entry does).
_REAL_EXPORT_TABLES = dev.cache_root() / "export-tables"


def _cached_floor(floor: Any) -> Any:
    """The floor's table from the real cache; skips unless it is all there."""
    if isinstance(floor, dev.ExportTable):
        return _cached_table(floor)
    return dev.derive_export_table(_cached_defs(), floor.release, floor.checked)


def _judge_floor(imports: list[Any], floor: Any) -> list[str]:
    return list(
        dev.judge_imports(
            imports,
            _cached_floor(floor),
            floor.label,
            has_ordinals=isinstance(floor, dev.ExportTable),
        )
    )


def _cached_table(table: Any) -> Any:
    path = _REAL_EXPORT_TABLES / table.file.replace("/", "-")
    if (
        not path.is_file()
        or hashlib.sha256(path.read_bytes()).hexdigest() != table.sha256
    ):
        pytest.skip(f"{table.file} is not cached; run `just export-tables`")
    return dev.parse_export_table(path.read_text())


@pytest.mark.parametrize(
    ("artifact", "floor"),
    [
        pytest.param(artifact, floor, id=f"{artifact}-{floor.label}")
        for artifact, preset in sorted(_IMPORT_SETS.items())
        for floor in dev.IMPORT_FLOORS[preset]
    ],
)
def test_recorded_release_imports_pass_their_floor(artifact: str, floor: Any) -> None:
    assert _judge_floor(_recorded_imports(artifact), floor) == []


@pytest.mark.parametrize("artifact", ["taz-windows-x86", "taz-windows-x64-legacy"])
def test_recorded_legacy_imports_fail_on_a_planted_vista_function(
    artifact: str,
) -> None:
    planted = [
        *_recorded_imports(artifact),
        dev.PEImport("kernel32.dll", "InitializeConditionVariable", None),
    ]
    for floor in dev.IMPORT_FLOORS[_IMPORT_SETS[artifact]]:
        assert _judge_floor(planted, floor) == [
            f"kernel32.dll!InitializeConditionVariable is not exported by {floor.label}"
        ]


def _imports_before_2000_fallbacks() -> list[Any]:
    """`llvm-readobj --coff-imports` of the i686 tazd.exe as it was before the
    run-time lookups that let it load on Windows 2000."""
    path = (
        Path(__file__).resolve().parent
        / "data"
        / "imports"
        / "taz-windows-x86-before-2000-fallbacks.txt"
    )
    return list(dev.pe_imports_readobj(path.read_text()))


def test_2000_floor_fails_the_imports_before_the_fallbacks() -> None:
    derived, xp = dev.IMPORT_FLOORS["mingw-i686-release"]
    imports = _imports_before_2000_fallbacks()
    label = derived.label
    assert _judge_floor(imports, derived) == [
        f"dbghelp.dll!{name}: no export table for dbghelp.dll in {label}"
        for name in ("MiniDumpWriteDump", "SymGetOptions", "SymSetOptions")
    ] + [
        "iphlpapi.dll!GetAdaptersAddresses: no export table for iphlpapi.dll "
        f"in {label}",
        f"kernel32.dll!GetNativeSystemInfo is not exported by {label}",
        f"kernel32.dll!GetProcessId is not exported by {label}",
    ]
    assert _judge_floor(imports, xp) == []


def test_judge_imports_refuses_an_ordinal_against_a_table_without_ordinals() -> None:
    imports = [dev.PEImport("kernel32.dll", None, 1)]
    table = {"kernel32.dll": {1: "CloseHandle"}}
    assert dev.judge_imports(imports, table, "derived", has_ordinals=False) == [
        "kernel32.dll!#1: ordinal imports cannot be judged against derived"
    ]


@pytest.mark.parametrize("name", ["_snwprintf_s", "_Wcsftime"])
def test_xp_table_lacks_msvcrt_functions_added_later(name: str) -> None:
    tables = _cached_floor(dev.EXPORTS_XP_SP3_X86)
    imports = [dev.PEImport("msvcrt.dll", name, None)]
    (error,) = dev.judge_imports(imports, tables, "XP")
    assert error == f"msvcrt.dll!{name} is not exported by XP"


# --- keyed events ----------------------------------------------------------------


@pytest.mark.parametrize("encoding", ["ascii", "utf-16-le"])
@pytest.mark.parametrize(
    "name",
    [
        "NtCreateKeyedEvent",
        "NtOpenKeyedEvent",
        "NtReleaseKeyedEvent",
        "NtWaitForKeyedEvent",
        "ZwCreateKeyedEvent",
        "ZwOpenKeyedEvent",
        "ZwReleaseKeyedEvent",
        "ZwWaitForKeyedEvent",
    ],
)
def test_keyed_event_names_finds_each_name_in_both_encodings(
    name: str, encoding: str
) -> None:
    data = b"MZ\0" + name.encode(encoding) + b"\0\0"
    assert dev.keyed_event_names(data) == [name]


def test_keyed_event_names_finds_nothing_in_a_clean_binary() -> None:
    assert dev.keyed_event_names(b"MZ\0CreateEventW\0NtClose\0") == []


def _patch_verify_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, readobj_text: str
) -> None:
    binary = tmp_path / "tazd.exe"
    binary.write_bytes(b"MZ")
    table = tmp_path / "floor.txt"
    table.write_text(_FLOOR_TABLE)
    monkeypatch.setattr(dev, "daemon_binary", lambda _preset: binary)
    monkeypatch.setattr(dev, "ensure_mingw_toolchain", lambda **_: tmp_path / "tc")
    monkeypatch.setattr(
        dev, "load_floor", lambda _f: dev.parse_export_table(table.read_text())
    )
    monkeypatch.setattr(dev.subprocess, "run", _fake_tool_run(readobj_text))


def test_cmd_verify_imports_passes_and_reports_counts_and_ordinals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_verify_imports(tmp_path, monkeypatch, _READOBJ_IMPORTS)
    dev.cmd_verify_imports("mingw-x86_64-release")
    out = capsys.readouterr().out
    assert "7 imports from 3 DLLs (3 by ordinal, 2 delay-load)" in out
    assert "kernel32.dll 1, shell32.dll 2, ws2_32.dll 4" in out
    assert "ws2_32.dll!#23 (WSAStartup)" in out
    assert f"import floor: {dev.EXPORTS_2003_X64.label}: pass" in out
    assert "keyed-event names: none: pass" in out


def test_cmd_verify_imports_names_dll_function_and_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = _READOBJ_IMPORTS.replace("CloseHandle", "InitializeConditionVariable")
    _patch_verify_imports(tmp_path, monkeypatch, text)
    with pytest.raises(SystemExit) as excinfo:
        dev.cmd_verify_imports("mingw-i686-release")
    message = str(excinfo.value)
    # Both floors are judged before the run fails.
    for floor in dev.IMPORT_FLOORS["mingw-i686-release"]:
        assert (
            f"kernel32.dll!InitializeConditionVariable is not exported by {floor.label}"
        ) in message


_PLAIN_IMPORTS = """\
Import {
  Name: KERNEL32.dll
  Symbol: CloseHandle (0)
}
"""


@pytest.mark.parametrize("preset", ["mingw-i686-release", "mingw-x86_64-release"])
def test_cmd_verify_imports_reports_every_floor_and_the_keyed_event_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    preset: str,
) -> None:
    _patch_verify_imports(tmp_path, monkeypatch, _PLAIN_IMPORTS)
    dev.cmd_verify_imports(preset)
    out = capsys.readouterr().out
    for floor in dev.IMPORT_FLOORS[preset]:
        assert f"import floor: {floor.label}: pass" in out
    assert "keyed-event names: none: pass" in out
    dev.daemon_binary(preset).write_bytes(b"MZ\0NtWaitForKeyedEvent\0")
    with pytest.raises(SystemExit, match=r"tazd\.exe names NtWaitForKeyedEvent"):
        dev.cmd_verify_imports(preset)


def test_cmd_verify_imports_fails_when_nothing_was_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_verify_imports(tmp_path, monkeypatch, "File: tazd.exe\n")
    with pytest.raises(SystemExit, match="import table not read"):
        dev.cmd_verify_imports("mingw-x86_64-release")


@pytest.mark.parametrize("preset", ["linux-release", "windows-debug", "release"])
def test_cmd_verify_imports_refuses_other_presets(preset: str) -> None:
    with pytest.raises(SystemExit, match=r"mingw-i686-release.*windows-release"):
        dev.cmd_verify_imports(preset)


def test_cmd_verify_imports_refuses_windows_release_off_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dev, "IS_WINDOWS", False)
    with pytest.raises(SystemExit, match="Windows only"):
        dev.cmd_verify_imports("windows-release")


def test_verify_static_no_longer_judges_individual_imports() -> None:
    assert not hasattr(dev, "tazd_post_xp_import")
    assert not hasattr(dev, "TAZD_LEGACY_IMPORTS")


_DUMPBIN_HEADERS = """\
OPTIONAL HEADER VALUES
             20B magic # (PE32+)
           14.51 linker version
           4C600 size of code
          4D5600 size of initialized data
               0 size of uninitialized data
           327F0 entry point (00000001400327F0)
            1000 base of code
       140000000 image base (0000000140000000 to 0000000140526FFF)
            1000 section alignment
             200 file alignment
           10.00 operating system version
            0.00 image version
           10.00 subsystem version
               0 Win32 version
          527000 size of image
             400 size of headers
               0 checksum
               3 subsystem (Windows CUI)
            8160
"""


def test_pe_stamp_dumpbin_reads_the_os_and_subsystem_version() -> None:
    assert dev.pe_stamp_dumpbin(_DUMPBIN_HEADERS) == ("10", "0")
    assert dev.pe_stamp_dumpbin("File Type: EXECUTABLE IMAGE\n") is None


def test_pe_stamp_dumpbin_keeps_a_two_digit_minor() -> None:
    text = _DUMPBIN_HEADERS.replace("10.00 operating", "5.02 operating").replace(
        "10.00 subsystem", "5.02 subsystem"
    )
    assert dev.pe_stamp_dumpbin(text) == ("5", "2")


def test_pe_stamp_dumpbin_refuses_differing_versions() -> None:
    text = _DUMPBIN_HEADERS.replace("10.00 subsystem", "5.02 subsystem")
    with pytest.raises(SystemExit, match="differ"):
        dev.pe_stamp_dumpbin(text)


def test_judge_msvc_stamp() -> None:
    assert dev.judge_msvc_stamp(("10", "0")) == []
    assert dev.judge_msvc_stamp(("6", "0")) == [
        "OS/subsystem version is 6.0, expected 10.0"
    ]
    assert dev.judge_msvc_stamp(("5", "2")) == [
        "OS/subsystem version is 5.2, expected 10.0"
    ]
    assert "not read" in dev.judge_msvc_stamp(None)[0]


def test_native_imports_pass_the_recorded_msvc_set() -> None:
    assert len(dev.LIBUV_NATIVE_IMPORTS) == 18
    assert dev.judge_native_imports(_recorded_imports("taz-windows-x64")) == []


def test_native_imports_name_the_stock_page_size_lookup_when_missing() -> None:
    imports = [
        i
        for i in _recorded_imports("taz-windows-x64")
        if i.name != "GetNativeSystemInfo"
    ]
    errors = dev.judge_native_imports(imports)
    assert len(errors) == 1
    assert errors[0].startswith("kernel32.dll!GetNativeSystemInfo is not")
    assert "page size" in errors[0]


def test_native_imports_name_a_missing_import_and_its_reason() -> None:
    imports = [
        i
        for i in _recorded_imports("taz-windows-x64")
        if i.name != "InitializeConditionVariable"
    ]
    errors = dev.judge_native_imports(imports)
    assert len(errors) == 1
    assert errors[0].startswith("kernel32.dll!InitializeConditionVariable is not")
    assert "condition variable" in errors[0]
    assert "legacy fallback leaked" in errors[0]


def test_native_imports_fail_on_a_legacy_build_import_set() -> None:
    # The mingw legacy build looks these up at run time instead of importing.
    errors = dev.judge_native_imports(_recorded_imports("taz-windows-x64-legacy"))
    assert len(errors) >= 10


def test_native_imports_are_a_subset_of_the_legacy_deny_list() -> None:
    assert {n for _d, n in dev.LIBUV_NATIVE_IMPORTS} <= dev.LIBUV_LEGACY_IMPORTS


def test_windows_release_floor_is_vista_x64() -> None:
    assert dev.IMPORT_FLOORS["windows-release"] == (dev.EXPORTS_VISTA_X64,)


def test_cmd_verify_imports_windows_release_checks_stamp_and_native_imports(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _cached_floor(dev.EXPORTS_VISTA_X64)
    cached = _REAL_EXPORT_TABLES / dev.EXPORTS_VISTA_X64.file.replace("/", "-")
    monkeypatch.setattr(dev, "IS_WINDOWS", True)
    monkeypatch.setattr(dev, "ensure_export_table", lambda *_a, **_k: cached)
    monkeypatch.setattr(dev, "daemon_binary", lambda _p: Path("tazd.exe"))
    monkeypatch.setattr(
        dev, "_read_imports", lambda _p: _recorded_imports("taz-windows-x64")
    )
    headers = {"text": _DUMPBIN_HEADERS}
    monkeypatch.setattr(dev, "_dumpbin", lambda _b, _o: headers["text"])
    dev.cmd_verify_imports("windows-release")
    assert "PE stamp 10.0: pass" in capsys.readouterr().out
    headers["text"] = _DUMPBIN_HEADERS.replace("10.00", "5.02")
    with pytest.raises(SystemExit, match=r"is 5\.2, expected 10\.0"):
        dev.cmd_verify_imports("windows-release")
    headers["text"] = _DUMPBIN_HEADERS
    monkeypatch.setattr(
        dev,
        "_read_imports",
        lambda _p: [
            i
            for i in _recorded_imports("taz-windows-x64")
            if i.name != "WakeConditionVariable"
        ],
    )
    with pytest.raises(SystemExit, match="WakeConditionVariable is not imported"):
        dev.cmd_verify_imports("windows-release")


_REAL_TOOLCHAIN = dev.mingw_toolchain_dir()


@pytest.mark.skipif(
    not (_REAL_TOOLCHAIN / "bin" / "llvm-readobj").is_file() or sys.platform != "linux",
    reason="the pinned llvm-mingw toolchain is not installed",
)
@pytest.mark.parametrize("planted", [True, False])
def test_verify_imports_judges_a_real_cross_built_exe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    planted: bool,
) -> None:
    preset = "mingw-x86_64-release"
    table = dev.EXPORTS_2003_X64
    cached = _REAL_EXPORT_TABLES / table.file.replace("/", "-")
    if not cached.is_file():
        pytest.skip(f"{table.file} is not cached; run `just export-tables`")
    call = "InitializeConditionVariable(&cv);" if planted else ""
    source = tmp_path / "planted.c"
    source.write_text(
        "#include <windows.h>\n"
        "int main(void) { CONDITION_VARIABLE cv; " + call + " return 0; }\n"
    )
    exe = tmp_path / "planted.exe"
    subprocess.run(
        [
            str(_REAL_TOOLCHAIN / "bin" / "x86_64-w64-mingw32-clang"),
            "-D_WIN32_WINNT=0x0600",
            str(source),
            "-o",
            str(exe),
        ],
        check=True,
    )
    monkeypatch.setattr(dev, "daemon_binary", lambda _preset: exe)
    monkeypatch.setattr(dev, "ensure_mingw_toolchain", lambda **_: _REAL_TOOLCHAIN)
    monkeypatch.setattr(dev, "ensure_export_table", lambda *_a, **_k: cached)
    if planted:
        with pytest.raises(
            SystemExit, match=r"kernel32\.dll!InitializeConditionVariable is not"
        ):
            dev.cmd_verify_imports(preset)
    else:
        dev.cmd_verify_imports(preset)
        assert "pass" in capsys.readouterr().out


@pytest.mark.skipif(
    not (_REAL_TOOLCHAIN / "bin" / "llvm-readobj").is_file() or sys.platform != "linux",
    reason="the pinned llvm-mingw toolchain is not installed",
)
@pytest.mark.parametrize("planted", [True, False])
def test_verify_imports_scans_a_real_cross_built_exe_for_keyed_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    planted: bool,
) -> None:
    preset = "mingw-i686-release"
    tables = {f.label: _cached_floor(f) for f in dev.IMPORT_FLOORS[preset]}
    name = "NtWaitForKeyedEvent" if planted else "NtWaitForSingleObject"
    source = tmp_path / "keyed.c"
    source.write_text(
        f'#include <stdio.h>\nint main(void) {{ puts("{name}"); return 0; }}\n'
    )
    exe = tmp_path / "keyed.exe"
    subprocess.run(
        [
            str(_REAL_TOOLCHAIN / "bin" / "i686-w64-mingw32-clang"),
            str(source),
            "-o",
            str(exe),
        ],
        check=True,
    )
    monkeypatch.setattr(dev, "daemon_binary", lambda _preset: exe)
    monkeypatch.setattr(dev, "ensure_mingw_toolchain", lambda **_: _REAL_TOOLCHAIN)
    # The toolchain's own start-up code is not what is judged here.
    monkeypatch.setattr(dev, "judge_imports", lambda *_a, **_k: [])
    monkeypatch.setattr(dev, "load_floor", lambda f: tables[f.label])
    if planted:
        with pytest.raises(SystemExit, match=r"keyed\.exe names NtWaitForKeyedEvent"):
            dev.cmd_verify_imports(preset)
    else:
        dev.cmd_verify_imports(preset)
        assert "keyed-event names: none: pass" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# remote suite recipes
# ---------------------------------------------------------------------------
def test_remote_pytest_cmd_carries_every_option(tmp_path: Path) -> None:
    cmd = dev.remote_pytest_cmd(
        "127.0.0.1:99", tmp="/scratch", helpers=tmp_path, extra=["-q", "-k", "x"]
    )
    assert cmd[1:4] == ["-m", "pytest", "tests/remote"]
    assert cmd[4:10] == [
        "--remote",
        "127.0.0.1:99",
        "--remote-tmp",
        "/scratch",
        "--remote-helpers",
        str(tmp_path),
    ]
    assert cmd[10:] == ["-q", "-k", "x"]


def test_remote_container_image_is_the_daemon_and_two_id_files() -> None:
    text = dev.remote_container_dockerfile("tazd")
    assert text.startswith("FROM scratch\n")
    assert "COPY tazd /tazd\n" in text
    assert "COPY passwd group /etc/\n" in text
    assert "RUN" not in text
    assert '"--host", "0.0.0.0"' in text


def test_remote_container_run_is_loopback_only_root_with_exec_tmpfs() -> None:
    cmd = dev.remote_container_run_cmd("docker", "img", "ctr")
    assert cmd[:3] == ["docker", "run", "-d"]
    assert "--init" in cmd
    assert cmd[cmd.index("--user") + 1] == "0"
    assert ":rw,exec," in cmd[cmd.index("--tmpfs") + 1]
    publish = cmd[cmd.index("-p") + 1]
    assert publish == f"127.0.0.1::{dev.REMOTE_CONTAINER_PORT}"
    assert cmd[-1] == "img"


@pytest.mark.parametrize(
    ("text", "port"),
    [("127.0.0.1:32770\n", 32770), ("0.0.0.0:1\n[::1]:4242\n", 4242)],
)
def test_parse_docker_port(text: str, port: int) -> None:
    assert dev.parse_docker_port(text) == port


def test_parse_docker_port_refuses_a_non_loopback_mapping() -> None:
    with pytest.raises(ValueError, match="loopback"):
        dev.parse_docker_port("0.0.0.0:32770\n")


def _stub_container_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[list[list[str]], list[list[str]]]:
    binary = tmp_path / "daemon" / "build" / "p" / "tazd"
    (binary.parent / "tests").mkdir(parents=True)
    binary.write_bytes(b"x")
    monkeypatch.setattr(dev, "daemon_binary", lambda _preset: binary)
    monkeypatch.setattr(dev.shutil, "which", lambda _name: "docker")
    monkeypatch.setattr(dev, "wait_for_container_listening", lambda *_a, **_k: None)
    ran: list[list[str]] = []
    subs: list[list[str]] = []

    def fake_run(cmd: Sequence[str | Path], **_kw: Any) -> int:
        ran.append([str(c) for c in cmd])
        return 0

    def fake_subprocess(cmd: Sequence[str], **_kw: Any) -> Any:
        subs.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="127.0.0.1:4321\n")

    monkeypatch.setattr(dev, "run", fake_run)
    monkeypatch.setattr(dev.subprocess, "run", fake_subprocess)
    return ran, subs


def test_container_recipe_runs_the_suite_and_always_removes_both(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ran, subs = _stub_container_env(monkeypatch, tmp_path)
    dev.cmd_test_remote_container("p", ["-q"])
    suite = next(c for c in ran if "tests/remote" in c)
    assert suite[suite.index("--remote") + 1] == "127.0.0.1:4321"
    assert suite[suite.index("--remote-tmp") + 1] == dev.REMOTE_CONTAINER_TMP
    assert suite[-1] == "-q"
    assert next(c for c in subs if "rm" in c)[:3] == ["docker", "rm", "-f"]
    assert any(c[:3] == ["docker", "rmi", "-f"] for c in subs)


def test_container_recipe_cleans_up_when_the_suite_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, subs = _stub_container_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        dev,
        "run",
        lambda cmd, **_kw: 3 if "tests/remote" in " ".join(map(str, cmd)) else 0,
    )
    with pytest.raises(SystemExit) as exc:
        dev.cmd_test_remote_container("p", [])
    assert exc.value.code == 3
    assert any(c[:3] == ["docker", "rm", "-f"] for c in subs)
    assert any(c[:3] == ["docker", "rmi", "-f"] for c in subs)


@pytest.mark.parametrize(("ci", "fails"), [(True, True), (False, False)])
def test_container_recipe_without_docker(
    monkeypatch: pytest.MonkeyPatch, ci: bool, fails: bool
) -> None:
    monkeypatch.setattr(dev.shutil, "which", lambda _name: None)
    monkeypatch.setattr(dev, "IN_CI", ci)
    if fails:
        with pytest.raises(SystemExit, match="docker not found"):
            dev.cmd_test_remote_container("p", [])
    else:
        dev.cmd_test_remote_container("p", [])


def test_container_wait_reads_the_daemons_listening_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outputs = iter(["", "", "LISTENING port=5555\n"])
    calls: list[list[str]] = []

    def fake_run(cmd: Sequence[str], **_kw: Any) -> Any:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout=next(outputs), stderr="")

    monkeypatch.setattr(dev.subprocess, "run", fake_run)
    monkeypatch.setattr(dev.time, "sleep", lambda _s: None)
    dev.wait_for_container_listening("docker", "c1", timeout=5)
    assert calls == [["docker", "logs", "c1"]] * 3


def test_container_wait_gives_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        dev.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
    )
    monkeypatch.setattr(dev.time, "sleep", lambda _s: None)
    with pytest.raises(SystemExit, match="never printed LISTENING"):
        dev.wait_for_container_listening("docker", "c1", timeout=0)


def test_local_recipe_refuses_restart_on_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "tazd").write_bytes(b"x")
    (tmp_path / "tests").mkdir()
    monkeypatch.setattr(dev.sys, "platform", "win32")
    with pytest.raises(SystemExit, match="successor"):
        dev.cmd_test_remote_local(tmp_path / "tazd", ["--remote-restart"])


def test_local_recipe_needs_a_daemon_and_its_helpers(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="not found"):
        dev.cmd_test_remote_local(tmp_path / "tazd", [])
    (tmp_path / "tazd").write_bytes(b"x")
    with pytest.raises(SystemExit, match="helper directory"):
        dev.cmd_test_remote_local(tmp_path / "tazd", [])


def test_local_recipe_starts_on_loopback_and_stops_the_daemon(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    daemon = tmp_path / "tazd"
    daemon.write_bytes(b"x")
    (tmp_path / "tests").mkdir()
    started: list[list[str]] = []
    killed: list[int] = []

    class FakeProc:
        pid = 77
        stdout = io.BytesIO(b"LISTENING port=4545\n")

        def __init__(self, argv: list[str], **_kw: Any) -> None:
            started.append(argv)

        def wait(self) -> int:
            return 0

    ran: list[list[str]] = []
    monkeypatch.setattr(dev.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(dev, "kill_tree", killed.append)

    def fake_run(cmd: Sequence[str | Path], **_kw: Any) -> int:
        ran.append([str(c) for c in cmd])
        return 0

    swept: list[Path] = []

    def fake_sweep(directory: Path) -> list[int]:
        swept.append(directory)
        return []

    monkeypatch.setattr(dev, "run", fake_run)
    monkeypatch.setattr(dev, "kill_running_under", fake_sweep)
    dev.cmd_test_remote_local(daemon, ["-q"])
    assert started[0][1:] == ["--host", "127.0.0.1", "--port", "0"]
    tmp = ran[0][ran[0].index("--remote-tmp") + 1]
    assert ran[0][ran[0].index("--remote") + 1] == "127.0.0.1:4545"
    assert killed == [77]
    # Orphaned helpers under the scratch root go too, before it is removed.
    assert swept == [Path(tmp)]


def test_local_recipe_exits_with_the_suites_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    daemon = tmp_path / "tazd"
    daemon.write_bytes(b"x")
    (tmp_path / "tests").mkdir()

    class FakeProc:
        pid = 78
        stdout = io.BytesIO(b"LISTENING port=4546\n")

        def __init__(self, argv: list[str], **_kw: Any) -> None:
            pass

        def wait(self) -> int:
            return 0

    monkeypatch.setattr(dev.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(dev, "kill_tree", lambda _pid: None)
    monkeypatch.setattr(dev, "kill_running_under", lambda _d: [])
    monkeypatch.setattr(dev, "run", lambda _cmd, **_kw: 5)
    with pytest.raises(SystemExit) as exc:
        dev.cmd_test_remote_local(daemon, [])
    assert exc.value.code == 5


def test_justfile_remote_recipes_exist() -> None:
    text = (Path(__file__).resolve().parent.parent / "justfile").read_text()
    # Positional arguments keep a Windows path's backslashes away from sh.
    assert re.search(
        r"^\[positional-arguments\]\ntest-remote target \*args:\n"
        r'    uv run pytest tests/remote --remote "\$@"$',
        text,
        re.M,
    )
    assert re.search(r"^test-remote-local tazd \*args:", text, re.M)
    assert re.search(
        r"^test-remote-container preset=release \*args: \(build", text, re.M
    )


# --- docs-check --------------------------------------------------------------


def _real_targets() -> str:
    text: str = (dev.ROOT / dev.TARGETS_DOC).read_text(encoding="utf-8")
    return text


def _ci_artifacts() -> set[str]:
    workflow = yaml.safe_load(
        (dev.ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    names: set[str] = dev.ci_release_artifacts(workflow)
    return names


def _check_targets(text: str) -> list[str]:
    errors: list[str] = dev.check_targets_doc(
        text, dev.RELEASE_ARTIFACTS, _ci_artifacts()
    )
    return errors


def test_ci_release_artifacts_are_the_release_table() -> None:
    assert _ci_artifacts() == set(dev.RELEASE_ARTIFACTS.values())


def test_docs_check_passes_on_the_real_tree(capsys: pytest.CaptureFixture[str]) -> None:
    dev.cmd_docs_check()
    assert "pass" in capsys.readouterr().out


def test_docs_check_flags_a_missing_artifact_row() -> None:
    lines = [
        ln
        for ln in _real_targets().splitlines()
        if not ln.startswith("| `taz-linux-i686`")
    ]
    errors = _check_targets("\n".join(lines))
    assert any("no row for taz-linux-i686" in e for e in errors)


def test_docs_check_flags_an_extra_artifact_row() -> None:
    text = _real_targets()
    row = next(ln for ln in text.splitlines() if ln.startswith("| `taz-linux-i686`"))
    text = text.replace(
        row, row + "\n" + row.replace("taz-linux-i686", "taz-linux-riscv")
    )
    errors = _check_targets(text)
    assert any("taz-linux-riscv is no release artifact" in e for e in errors)
    assert any("row taz-linux-riscv is no artifact" in e for e in errors)


def test_docs_check_flags_a_wrong_stamp() -> None:
    row = next(
        ln
        for ln in _real_targets().splitlines()
        if ln.startswith("| `taz-windows-x86`")
    )
    errors = _check_targets(_real_targets().replace(row, row.replace("5.0", "5.1")))
    assert any(
        "taz-windows-x86 has PE stamp 5.0, the table says 5.1" in e for e in errors
    )


def test_docs_check_flags_a_wrong_floor_label() -> None:
    errors = _check_targets(
        _real_targets().replace("YY-Thunks 6.0.6000", "YY-Thunks 6.1.7601")
    )
    assert any("taz-windows-x64 import floors" in e for e in errors)


def test_docs_check_flags_a_matrix_column_that_is_no_artifact() -> None:
    text = _real_targets()
    header = next(ln for ln in text.splitlines() if ln.startswith("| OS "))
    errors = _check_targets(
        text.replace(header, header.replace("`taz-linux-x64`", "`taz-linux-x65`"))
    )
    assert any("matrix has no column for taz-linux-x64" in e for e in errors)
    assert any("matrix column taz-linux-x65 is no artifact" in e for e in errors)


def test_docs_check_flags_a_missing_marker() -> None:
    errors = _check_targets(_real_targets().replace(dev.DOCS_MATRIX_MARKER, ""))
    assert any("no <!-- docs-check:matrix -->" in e for e in errors)


def test_docs_check_flags_a_ci_upload_the_build_tables_lack() -> None:
    errors: list[str] = dev.check_targets_doc(
        _real_targets(), dev.RELEASE_ARTIFACTS, _ci_artifacts() | {"taz-linux-riscv"}
    )
    assert any("ci.yml" in e for e in errors)


@pytest.mark.parametrize(
    ("heading", "slug"),
    [
        ("2. Two words `x`", "2-two-words-x"),
        ("COMMAND_EXEC", "command_exec"),
        ("`taz_test_echo` helper", "taz_test_echo-helper"),
        ("_Emphasis_ and **bold**", "emphasis-and-bold"),
        ("`__init__` runs", "__init__-runs"),
        ("caf\u00e9_bar", "caf\u00e9_bar"),
    ],
)
def test_github_slug_keeps_underscores_inside_words(heading: str, slug: str) -> None:
    assert dev.github_slug(heading) == slug


def test_docs_check_links(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("# Top\n\n## 2. Two words `x`\n")
    readme = tmp_path / "README.md"
    readme.write_text(
        "[ok](docs/a.md) [anchor](docs/a.md#2-two-words-x) [web](https://x.test/y)\n"
        "[bad file](docs/missing.md)\n"
        "[bad anchor](docs/a.md#nope)\n"
        "`[in code](nowhere.md)`\n"
        "```\n[fenced](nowhere.md)\n```\n"
    )
    errors = dev.check_doc_links(tmp_path, [readme])
    assert errors == [
        "README.md:2: link 'docs/missing.md': no such file",
        "README.md:3: link 'docs/a.md#nope': a.md has no heading #nope",
    ]
