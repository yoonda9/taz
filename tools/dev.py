#!/usr/bin/env python3
"""Cross-platform helpers behind the `just` recipes.

Anything that would otherwise need shell globbing, per-OS branching, or more
than one line lives here so the justfile stays a flat list of commands that
read identically on Linux, macOS and Windows.

Subcommands:
    conan-profiles       create the detected Conan base profiles (default, clang)
    musl-toolchain [--print] [--print-key] [ARCH]   fetch/verify the pinned
                         Bootlin musl toolchain for ARCH (default x86_64)
    mingw-toolchain [--print] [--print-key]   fetch/verify the pinned llvm-mingw
                         toolchain (cross-builds the mingw-* Windows presets)
    libuv-patches [import|export|check] [--force]   rebuild a scratch git tree of
                         libuv from daemon/recipes/libuv (import), write its commits
                         back as the recipe's patch series (export), or prove the
                         recipe's series, freshly applied, equals upstream with the
                         TAZ macros off (check)
    libuv-test VARIANT [--build-only] [--baseline results.json] [--jobs N]
               [--preset MINGW_PRESET]
                         build the recipe's libuv series (stock|legacy|forced) and
                         run uv_run_tests_a test by test; logs go to out/libuv-test/;
                         with --baseline, tests the baseline lacks are reported.
                         With --preset, Linux cross-builds the runner under
                         daemon/build/PRESET/libuv-test/ and Windows runs that
                         prebuilt runner (logs in out/libuv-test/PRESET/)
    libuv-imports VARIANT   dumpbin the built libuv.lib (Windows) and fail on post-XP
                         or post-2000 imports (legacy/forced) or a missing
                         modern import (stock);
                         also fails if legacy/forced still names a sync primitive
                         or the scan finds one missing from stock
    deps PRESET          conan install (preset's profiles, daemon/conan.lock)
    lock-deps PRESET     re-resolve daemon/conan.lock to the newest Conan revisions
    configure PRESET     deps + cmake --preset
    build PRESET         cmake --build, then record the commit in .taz-source
    conan-cache-key PRESET   CI cache key for the Conan packages a preset needs
    conan-cache-trim [PRESET]   drop what a restored CI package cache never uses
    test-prebuilt PRESET [--libuv stock,legacy,forced] [--timeout S]
                         Windows: run every suite against a mingw preset's tree
                         cross-built at HEAD on Linux (C tests, format check,
                         pytest, the SYSTEM lane, libuv's runners); all run,
                         then it fails if any did
    test-c-guard PRESET  refuse `just test-c` for a cross-build before it builds
    cmake ARGS...        run cmake; on Windows, load the MSVC environment first
    ctest ARGS...        run ctest; same MSVC environment handling
    proto [--check]      regenerate Python + C protobuf code (or verify no diff)
    clang-format [--check]
    clang-tidy --build-dir DIR
    cppcheck
    check-formats        fail on a printf conversion in the daemon's sources that
                         daemon/tests/format_conformance.c does not check, on a
                         positional argument and on a bare %s/%c in a wide format
    cmake-format [--check]
    proto-breaking       buf breaking against main (skips if main has no schemas)
    valgrind --build-dir DIR   run the C unit tests under Valgrind memcheck
    valgrind-py --daemon PATH   run the marked Valgrind integration subset (pytest)
    test-py-system [--daemon PATH] [--timeout S] [PYTEST ARGS...]   Windows: run the
                         RUN_AS and Windows service rows with pytest as SYSTEM
                         (one-shot scheduled task)
    remove-leftover-service   Windows: delete a tazd service that runs a binary of
                         this checkout
    test-remote-local TAZD [PYTEST ARGS...]   run tests/remote against TAZD started
                         on loopback, with its build tree's helpers
    test-remote-container [PRESET] [PYTEST ARGS...]   run tests/remote against the
                         preset's tazd alone in a FROM scratch docker container
    coverage --build-dir DIR   gcovr report for a coverage-instrumented build
    doctor               report tools mise cannot provide / missing pinned tools
    clean                remove daemon build directories
    verify-imports PRESET judge every import of a release artifact against the
                          export table of each of its floor OSes (mingw
                          presets, also scanned for keyed-event names; and
                          windows-release on Windows)
    export-tables        fetch and verify those floors' export tables, and
                         mingw-w64's import definitions, into the cache
    verify-static PRESET check a preset's already-built daemon binary is
                         fully static (ELF/dumpbin checks, NSS source guard,
                         and on Linux a FROM-scratch docker smoke run)
    notices-check        fail unless THIRD_PARTY_NOTICES carries the pinned
                         llvm-mingw's runtime notice verbatim
    docs-check           fail unless docs/targets.md matches the release
                         artifacts, stamps and import floors, and every
                         relative link in README.md and docs/*.md resolves
    release-bundle PRESET   copy a release preset's binary, sha256 file,
                         LICENSE and THIRD_PARTY_NOTICES into out/release/
    verify-release-bundle PRESET   check an already-bundled release artifact's
                         sha256 digest, LICENSE and THIRD_PARTY_NOTICES match
                         the binary and the repo (catches a stale/corrupt copy
                         before it ships)
"""

from __future__ import annotations

import argparse
import ast
import codecs
import contextlib
import ctypes
import hashlib
import http.client
import io
import json
import ntpath
import os
import platform
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tomllib
import traceback
import urllib.request
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from functools import partial
from pathlib import Path, PurePath, PureWindowsPath
from typing import IO, Any, NamedTuple, NoReturn, TextIO

import psutil
import yaml

ROOT = Path(__file__).resolve().parent.parent
RPC_DIR = ROOT / "rpc"
PROTO_PACKAGE_DIR = Path("taz") / "v1"
PY_OUT = ROOT / "c3" / "src"
C_OUT = ROOT / "daemon" / "generated"
NANOPB_GENERATOR = (
    ROOT / "daemon" / "third_party" / "nanopb" / "generator" / "nanopb_generator.py"
)
DAEMON_C_DIRS = (ROOT / "daemon" / "src", ROOT / "daemon" / "include")
# Fuzz harnesses use the libFuzzer API (LLVMFuzzerTestOneInput), which has a
# fixed external-linkage name that cannot conform to the project naming rules.
# They are formatted with clang-format but excluded from clang-tidy.
DAEMON_FUZZ_DIRS = (ROOT / "daemon" / "fuzz",)
DAEMON_CXX_DIRS = (ROOT / "daemon" / "tests",)
FORMAT_CONFORMANCE_TEST = ROOT / "daemon" / "tests" / "format_conformance.c"
CMAKE_FILES = (
    ROOT / "daemon" / "CMakeLists.txt",
    ROOT / "daemon" / "tests" / "CMakeLists.txt",
    ROOT / "daemon" / "fuzz" / "CMakeLists.txt",
)
GENERATED_PATHS = (PY_OUT / PROTO_PACKAGE_DIR, C_OUT)

IS_WINDOWS = platform.system() == "Windows"
IN_CI = bool(os.environ.get("CI"))


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def run(
    cmd: Sequence[str | Path],
    *,
    cwd: Path = ROOT,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> int:
    printable = " ".join(str(c) for c in cmd)
    print(f"$ {printable}", flush=True)
    result = subprocess.run([str(c) for c in cmd], cwd=cwd, check=False, env=env)
    if check and result.returncode != 0:
        sys.exit(result.returncode)
    return result.returncode


def kill_tree(pid: int) -> None:
    """Kill a process and every descendant it still has, the process first so
    that it starts no more. A descendant whose parent already exited is not
    found from it (Windows does not reparent): see kill_running_under."""
    try:
        parent = psutil.Process(pid)
        procs = [parent, *parent.children(recursive=True)]
    except psutil.Error:
        return
    for proc in procs:
        with contextlib.suppress(psutil.Error):
            proc.kill()
    psutil.wait_procs(procs, timeout=10)


def kill_running_under(directory: Path) -> list[int]:
    """Kill every process whose executable lies under `directory` and return
    the pids: what a killed run started there and left without a parent."""
    root = os.path.normcase(str(directory.resolve())) + os.sep
    found: list[psutil.Process] = []
    for proc in psutil.process_iter(["exe"]):
        with contextlib.suppress(psutil.Error):
            exe = proc.info["exe"]
            if (
                proc.pid != os.getpid()
                and exe
                and os.path.normcase(exe).startswith(root)
            ):
                found.append(proc)
    for proc in found:
        with contextlib.suppress(psutil.Error):
            proc.kill()
    psutil.wait_procs(found, timeout=10)
    return [proc.pid for proc in found]


def run_bounded(
    cmd: Sequence[str | Path],
    *,
    timeout: float,
    cwd: Path = ROOT,
    strays: Path | None = None,
) -> None:
    """run() with a time limit: past it, kill the command's process tree, and
    whatever still runs from under `strays`, then exit with an error. Exits
    with the command's status if it failed."""
    printable = " ".join(str(c) for c in cmd)
    print(f"$ {printable}", flush=True)
    proc = subprocess.Popen([str(c) for c in cmd], cwd=cwd)

    def kill() -> None:
        kill_tree(proc.pid)
        proc.wait()
        if strays is not None:
            kill_running_under(strays)

    try:
        status = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill()
        sys.exit(
            f"error: {Path(str(cmd[0])).name} still ran after {timeout:.0f}s; "
            "killed it and its child processes"
        )
    except BaseException:
        # Ctrl-C (or any error here) must not leave the run behind.
        kill()
        raise
    if status != 0:
        sys.exit(status)


def files_under(dirs: Iterable[Path], suffixes: tuple[str, ...]) -> list[Path]:
    found: list[Path] = []
    for directory in dirs:
        if directory.is_dir():
            found.extend(
                p for p in sorted(directory.rglob("*")) if p.suffix in suffixes
            )
    return found


def proto_files() -> list[Path]:
    return sorted((RPC_DIR / PROTO_PACKAGE_DIR).glob("*.proto"))


def relative_protos() -> list[str]:
    return [str(p.relative_to(RPC_DIR).as_posix()) for p in proto_files()]


def tool(name: str) -> str:
    """Resolve a tool from PATH, failing with a hint if it is missing."""
    path = shutil.which(name)
    if path is None:
        sys.exit(
            f"error: '{name}' not found on PATH. Run `mise install` / `just setup`, "
            "or see `just doctor`."
        )
    return path


# ---------------------------------------------------------------------------
# musl toolchains (Bootlin, for linux-musl-release and friends)
# ---------------------------------------------------------------------------
# Pinned exactly like cppcheck on Windows (mise.toml's conda:cppcheck version,
# ci.yml's CPPCHECK_VERSION/CPPCHECK_SHA256): one place in the repo holds the
# URL and hash (see AGENTS.md's "Pinned versions" table), and this module
# downloads, verifies and caches it. Never re-host the tarball: Bootlin's
# server is its only source, and mirroring a GPL toolchain would make this
# repo a distributor of it.
class Toolchain(NamedTuple):
    name: str
    url: str
    sha256: str
    probe: str  # path relative to the tree of an executable proving it is usable


def _bootlin_toolchain(
    bootlin_arch: str, name: str, sha256: str, bin_prefix: str
) -> Toolchain:
    return Toolchain(
        name=name,
        url=(
            "https://toolchains.bootlin.com/downloads/releases/toolchains/"
            f"{bootlin_arch}/tarballs/{name}.tar.xz"
        ),
        sha256=sha256,
        probe=f"bin/{bin_prefix}-gcc",
    )


# Keyed by the arch name `just`/dev.py subcommands take (not Bootlin's own
# per-arch URL segment, which is passed separately above).
MUSL_TOOLCHAINS: dict[str, Toolchain] = {
    "x86_64": _bootlin_toolchain(
        "x86-64",
        "x86-64--musl--stable-2026.08-1",
        "78d3a4683d6ac47b5ee73bd5bce210b55eb93dff1b137c61298af97eb0d2b5a6",
        "x86_64-linux",
    ),
    "i686": _bootlin_toolchain(
        "x86-i686",
        "x86-i686--musl--stable-2026.08-1",
        "72f5e80c6d5b47eac20d63634b56d49600600230bbb33c621f83250a9d6b3cb4",
        "i686-linux",
    ),
    "aarch64": _bootlin_toolchain(
        "aarch64",
        "aarch64--musl--stable-2026.08-1",
        "b388c480a48e8e9f9b99e3d14e69219c4d61e5a2424a82faecb88a015b781a60",
        "aarch64-linux",
    ),
}
DEFAULT_MUSL_ARCH = "x86_64"


def cache_root() -> Path:
    """Root for caches that must live outside the repo and outside /tmp.

    /tmp on some hosts (including CI) is a tmpfs with a per-user quota far
    smaller than a toolchain or a from-source Conan cache. CI sets
    TAZ_CACHE_DIR to the `~/...` path its cache steps save, so both agree.
    """
    env = os.environ.get("TAZ_CACHE_DIR")
    if env:
        root = Path(env).expanduser()
    else:
        xdg = os.environ.get("XDG_CACHE_HOME")
        root = Path(xdg) / "taz" if xdg else Path.home() / ".cache" / "taz"
    root.mkdir(parents=True, exist_ok=True)
    return root


def toolchain_dir(toolchain: Toolchain) -> Path:
    return cache_root() / "toolchains" / toolchain.name


def _toolchain_stamp(directory: Path) -> Path:
    return directory / ".taz-sha256"


def _toolchain_valid(directory: Path, toolchain: Toolchain) -> bool:
    stamp = _toolchain_stamp(directory)
    return (
        stamp.is_file()
        and stamp.read_text().strip() == toolchain.sha256
        and (directory / toolchain.probe).exists()
    )


def _download_toolchain(
    directory: Path, toolchain: Toolchain, *, quiet: bool = False
) -> None:
    """Download, verify and unpack the pinned toolchain into `directory`.

    Streams to a `.part` file of its own next to it (never under /tmp),
    verifies the sha256 before extracting, extracts into a sibling temp dir
    with `filter="data"` (no symlinks escaping the tree), points a Buildroot
    `relocate-sdk.sh` (if the tarball carries one) at `directory`, then
    renames the tree into place and stamps it. A concurrent fetch that
    finished first is kept as it is.
    """
    root = directory.parent
    root.mkdir(parents=True, exist_ok=True)
    fd, part_name = tempfile.mkstemp(
        dir=root, prefix=f"{toolchain.name}.", suffix=".tar.xz.part"
    )
    part = Path(part_name)
    tmp: Path | None = None
    try:
        if not quiet:
            print(f"downloading {toolchain.url}")
        digest = hashlib.sha256()
        # toolchain.url comes from the pinned table above, never user input.
        # The timeout bounds each socket operation: a stalled server fails the
        # fetch instead of hanging until the CI job's own timeout.
        with (
            os.fdopen(fd, "wb") as out,
            urllib.request.urlopen(toolchain.url, timeout=60) as response,  # noqa: S310
        ):
            while chunk := response.read(1024 * 1024):
                out.write(chunk)
                digest.update(chunk)
        actual = digest.hexdigest()
        if actual != toolchain.sha256:
            sys.exit(
                f"error: {toolchain.name} checksum mismatch: "
                f"expected {toolchain.sha256}, got {actual}. Nothing installed."
            )
        tmp = Path(tempfile.mkdtemp(dir=root, prefix=f"{toolchain.name}."))
        if not quiet:
            print(f"extracting to {directory}")
        with tarfile.open(part) as tar:
            tar.extractall(tmp, filter="data")
        entries = list(tmp.iterdir())
        extracted = entries[0] if len(entries) == 1 and entries[0].is_dir() else tmp
        relocate = extracted / "relocate-sdk.sh"
        if relocate.exists():
            # Rewrites the build-time prefix in the SDK's text files to the
            # final location (its "set location without moving" mode).
            result = subprocess.run(
                [str(relocate), str(directory)],
                cwd=extracted,
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode != 0:
                sys.exit(
                    f"error: {relocate.name} failed (exit {result.returncode}): "
                    f"{result.stdout}{result.stderr}"
                )
        if _toolchain_valid(directory, toolchain):
            return
        if directory.exists():
            shutil.rmtree(directory)
        extracted.rename(directory)
        _toolchain_stamp(directory).write_text(toolchain.sha256 + "\n")
    finally:
        part.unlink(missing_ok=True)
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)


def ensure_toolchain(toolchain: Toolchain, *, quiet: bool = False) -> Path:
    """Return the pinned toolchain's directory, fetching it if necessary."""
    directory = toolchain_dir(toolchain)
    if _toolchain_valid(directory, toolchain):
        return directory
    _download_toolchain(directory, toolchain, quiet=quiet)
    if not _toolchain_valid(directory, toolchain):
        sys.exit(
            f"error: {directory} invalid after fetch "
            f"(missing {toolchain.probe} or a matching stamp)"
        )
    return directory


def musl_toolchain_dir(arch: str = DEFAULT_MUSL_ARCH) -> Path:
    return toolchain_dir(MUSL_TOOLCHAINS[arch])


def _musl_toolchain_valid(directory: Path, arch: str = DEFAULT_MUSL_ARCH) -> bool:
    return _toolchain_valid(directory, MUSL_TOOLCHAINS[arch])


def _download_musl_toolchain(
    directory: Path, arch: str = DEFAULT_MUSL_ARCH, *, quiet: bool = False
) -> None:
    _download_toolchain(directory, MUSL_TOOLCHAINS[arch], quiet=quiet)


def ensure_musl_toolchain(
    arch: str = DEFAULT_MUSL_ARCH, *, quiet: bool = False
) -> Path:
    return ensure_toolchain(MUSL_TOOLCHAINS[arch], quiet=quiet)


def cmd_musl_toolchain(
    *, arch: str = DEFAULT_MUSL_ARCH, print_only: bool, print_key: bool
) -> None:
    if print_key:
        print(f"musl-toolchain-{MUSL_TOOLCHAINS[arch].sha256}")
        return
    print(ensure_musl_toolchain(arch, quiet=print_only))


def _llvm_mingw_toolchain(release: str, sha256: str) -> Toolchain:
    name = f"llvm-mingw-{release}-msvcrt-ubuntu-22.04-x86_64"
    return Toolchain(
        name=name,
        url=(
            "https://github.com/mstorsjo/llvm-mingw/releases/download/"
            f"{release}/{name}.tar.xz"
        ),
        sha256=sha256,
        probe="bin/x86_64-w64-mingw32-clang",
    )


# llvm-mingw (clang + lld, msvcrt flavour): one x86_64-hosted tarball cross
# builds both the i686 and the x86_64 Windows targets. Pinned like the musl
# toolchains; never re-hosted (GitHub's release is its only source). A bump
# edits the release and the sha256 here.
MINGW_TOOLCHAIN = _llvm_mingw_toolchain(
    "20261020", "ceb8c5acc6f76e143f9c714772d2fa677027802561ce68c396e8dc990a80f0b6"
)


def mingw_toolchain_dir() -> Path:
    return toolchain_dir(MINGW_TOOLCHAIN)


def mingw_host_error() -> str | None:
    """Why this host cannot use the pinned llvm-mingw, or None when it can.

    The tarball is an x86_64 Linux build, so on Windows or another
    architecture a fetch would download it only to fail inside Conan.
    """
    if IS_WINDOWS or sys.platform != "linux" or platform.machine() != "x86_64":
        return (
            "error: the mingw-* presets cross-build on x86_64 Linux only (the "
            "pinned llvm-mingw is an x86_64 Linux build). Build them there; "
            "`just win --with-build PRESET smoke-prebuilt PRESET` then runs the "
            "result on the Windows VM."
        )
    return None


def ensure_mingw_toolchain(*, quiet: bool = False) -> Path:
    if why := mingw_host_error():
        sys.exit(why)
    return ensure_toolchain(MINGW_TOOLCHAIN, quiet=quiet)


def cmd_mingw_toolchain(*, print_only: bool, print_key: bool) -> None:
    if print_key:
        print(f"mingw-toolchain-{MINGW_TOOLCHAIN.sha256}")
        return
    print(ensure_mingw_toolchain(quiet=print_only))


# Export tables of the floor operating systems, the allowlist `verify-imports`
# judges every import against. Source: Chuyu-Team/YY-Thunks (MIT licence),
# src/YY.Depends.Analyzer/Config/<arch>/<version>.txt: one dump of a real
# Windows install's DLL exports per file. Pinned by commit and by each file's
# sha256, fetched on demand into the cache and never vendored (the repository
# stays MPL-2.0 only). A bump edits the commit and the three digests here.
YY_THUNKS_COMMIT = "34cef89dbe0609cc9e15f61c22f3e1981a6db279"


class ExportTable(NamedTuple):
    file: str  # path under Config/, e.g. "x86/5.1.2600.txt"
    sha256: str
    label: str  # names the OS in error messages


EXPORTS_XP_SP3_X86 = ExportTable(
    "x86/5.1.2600.txt",
    "3b050a47046c6a0ee8b48222f8c4bff842739dbcf02c61f195f4a451e1691d6f",
    "Windows XP SP3 x86 (YY-Thunks 5.1.2600)",
)
EXPORTS_2003_X64 = ExportTable(
    "x64/5.2.3790.txt",
    "72c1f42e6fcaa13a6d847390229e38bd1625a94a597fd9f95bf8ba39dbbf378d",
    "Windows Server 2003 / XP x64 (YY-Thunks 5.2.3790)",
)
EXPORTS_VISTA_X64 = ExportTable(
    "x64/6.0.6000.txt",
    "51e5671218318ed14fcbc0593254a104596c86b64a57397634ffc6a7bfd9796f",
    "Windows Vista x64 (YY-Thunks 6.0.6000)",
)

# DLL name (lowercase) -> ordinal -> exported name (None: exported by ordinal only).
ExportMap = dict[str, dict[int, str | None]]


def export_table_url(table: ExportTable) -> str:
    return (
        "https://raw.githubusercontent.com/Chuyu-Team/YY-Thunks/"
        f"{YY_THUNKS_COMMIT}/src/YY.Depends.Analyzer/Config/{table.file}"
    )


def export_table_path(table: ExportTable) -> Path:
    return cache_root() / "export-tables" / table.file.replace("/", "-")


def ensure_export_table(table: ExportTable, *, quiet: bool = False) -> Path:
    """The cached table file, fetched and checked against its pin as needed."""
    return _ensure_pinned(
        export_table_url(table),
        table.sha256,
        export_table_path(table),
        f"export table {table.file}",
        quiet=quiet,
    )


def _ensure_pinned(
    url: str, sha256: str, path: Path, what: str, *, quiet: bool
) -> Path:
    """Return the cached file, fetching it first when it is absent or its
    sha256 differs from the pin. A bad download is refused, never kept."""
    if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == sha256:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, part_name = tempfile.mkstemp(
        dir=path.parent, prefix=f"{path.name}.", suffix=".part"
    )
    part = Path(part_name)
    os.close(fd)
    try:
        if not quiet:
            print(f"downloading {url}")
        try:
            actual = _fetch_to(url, part)
        except (OSError, http.client.HTTPException) as exc:
            # One retry: CI fetches the tables on every run, uncached.
            print(f"download failed ({exc}); retrying in 5 s", file=sys.stderr)
            time.sleep(5)
            try:
                actual = _fetch_to(url, part)
            except (OSError, http.client.HTTPException) as again:
                sys.exit(f"error: cannot download {url}: {again}")
        if actual != sha256:
            sys.exit(
                f"error: {what} checksum mismatch: "
                f"expected {sha256}, got {actual}. Nothing installed."
            )
        part.replace(path)
    finally:
        part.unlink(missing_ok=True)
    return path


def _fetch_to(url: str, dest: Path) -> str:
    """Write `url` (built from a pinned commit, never from user input) to
    `dest` and return its sha256."""
    digest = hashlib.sha256()
    with (
        dest.open("wb") as out,
        urllib.request.urlopen(url, timeout=60) as response,  # noqa: S310
    ):
        while chunk := response.read(1024 * 1024):
            out.write(chunk)
            digest.update(chunk)
    return digest.hexdigest()


# Version-annotated import definitions of mingw-w64: each section's comment
# header says which Windows releases export the names under it, so they document
# the floors no export dump exists for. Source: mingw-w64/mingw-w64,
# mingw-w64-crt/. Its COPYING puts the software under the Zope Public License
# 2.1 "with exception of certain parts that are prominently marked" otherwise;
# these files carry no marking. Pinned by commit and by each file's sha256,
# fetched on demand into the cache and never vendored. A bump edits the commit
# and the three digests here.
MINGW_W64_COMMIT = "d3ebccee8801867aaeb0fe8c0e813945392718e1"


class DefFile(NamedTuple):
    dll: str  # lowercased
    file: str  # path under mingw-w64-crt/
    sha256: str


DEF_FILES: tuple[DefFile, ...] = (
    DefFile(
        "kernel32.dll",
        "lib32/kernel32.def",
        "9274474f72c98c7db4df4cd626da664a563d8938e7c4aeb95f1be05a5147dd07",
    ),
    DefFile(
        "advapi32.dll",
        "lib32/advapi32.def",
        "cf27ab189dce83daa66d3917401aff11b41945addbbee49487c3521e2134a44f",
    ),
    DefFile(
        "msvcrt.dll",
        "lib-common/msvcrt.def.in",
        "9c6391f2d44300354e8de4b5d6f6c0b182c1ef5e3fee198a51b3881e476ed649",
    ),
)


def def_file_url(def_file: DefFile) -> str:
    return (
        "https://raw.githubusercontent.com/mingw-w64/mingw-w64/"
        f"{MINGW_W64_COMMIT}/mingw-w64-crt/{def_file.file}"
    )


def def_file_path(def_file: DefFile) -> Path:
    name = f"mingw-w64-{def_file.file.replace('/', '-')}"
    return cache_root() / "export-tables" / name


def ensure_def_file(def_file: DefFile, *, quiet: bool = False) -> Path:
    """The cached definition file, fetched and checked against its pin as needed."""
    return _ensure_pinned(
        def_file_url(def_file),
        def_file.sha256,
        def_file_path(def_file),
        f"definition file {def_file.file}",
        quiet=quiet,
    )


def cmd_export_tables() -> None:
    """Fetch and verify every file the import floors are judged by."""
    for floors in IMPORT_FLOORS.values():
        for table in floors:
            if isinstance(table, ExportTable):
                print(f"{table.label}: {ensure_export_table(table, quiet=True)}")
    for def_file in DEF_FILES:
        path = ensure_def_file(def_file, quiet=True)
        print(f"mingw-w64 {MINGW_W64_COMMIT[:8]} {def_file.file}: {path}")


# A comment that opens a section of names with their availability.
_DEF_HEADER_RE = re.compile(
    r"; (This is list of |These symbols were added in "
    r"|List of I386 C\+\+ mangled symbols)"
)
# mingw-w64-crt/def-include/func.def.in: F_name(x) is x on the architectures it
# names and nothing elsewhere. True: x survives an i386 build.
_DEF_MACROS_I386: dict[str, bool] = {
    "F32": True,
    "F64": False,
    "F_I386": True,
    "F_X64": False,
    "F_ARM32": False,
    "F_ARM64": False,
    "F_X86_ANY": True,
    "F_X86_NATIVE": True,
    "F_ARM_ANY": False,
    "F_ARM_NATIVE": False,
    "F_NON_I386": False,
    "F_NON_X64": True,
    "F_NON_ARM32": True,
    "F_NON_ARM64": True,
    "F_LD64": False,
    "F_LD80": True,
}
_DEF_MACRO_RE = re.compile(r"\b(F\w+)\(([^()]*)\)")
# The only macros an #ifdef, #ifndef or #if defined() may test: the files'
# architecture blocks. Anything else could be a macro the file defines itself.
_DEF_ARCH_MACROS: frozenset[str] = frozenset(
    {"__i386__", "__x86_64__", "__arm__", "__aarch64__", "__arm64ec__"}
)
# `name` or `name == exported`, with DATA on either side of the rename; or an
# ordinal-only entry.
_DEF_ENTRY_RE = re.compile(
    r"(?P<name>[\w?$@]+)(?: DATA)?(?: == (?P<export>[\w?$@]+))?"
    r"(?: DATA)?(?P<noname> @\d+ NONAME)?"
)


def parse_def(text: str, file: str) -> dict[str, list[str]]:
    """The i386 view of a mingw-w64 `.def` or `.def.in` file: each version
    header (its first comment line) mapped to the names the DLL exports under
    it. Names before any header are under "". Any other comment that opens a
    paragraph ends the section above it, and a name after it fails the parse:
    a header worded in a way `_DEF_HEADER_RE` misses must not pass its names off
    as the previous section's. A comment right after a directive or a name does
    not open a paragraph (msvcrt has demangled C++ comments in those places), so
    a new, unrecognised header there is still missed; a known header reworded
    anywhere fails `derive_export_table`, which needs every classified header.
    A line or directive this cannot read fails too."""
    sections: dict[str, list[str]] = {}
    header: str | None = ""
    active: list[bool] = []  # one entry per open #if block
    # The line opens a paragraph: the first line, or one after a blank line.
    opens = True

    def fail(number: int, raw: str) -> NoReturn:
        sys.exit(f"error: {file} line {number}: cannot parse {raw!r}")

    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        paragraph, opens = opens, not line
        if line.startswith("#"):
            words = line.split()
            tested = re.findall(r"defined\((\w+)\)", line)
            if words[0] in ("#ifdef", "#ifndef") and len(words) == 2:
                if words[1] not in _DEF_ARCH_MACROS:
                    fail(number, raw)
                active.append((words[1] == "__i386__") == (words[0] == "#ifdef"))
            elif re.fullmatch(r"#if defined\(\w+\)( \|\| defined\(\w+\))*", line):
                if not set(tested) <= _DEF_ARCH_MACROS:
                    fail(number, raw)
                active.append("__i386__" in tested)
            elif words[0] == "#endif" and active:
                active.pop()
            elif words[0] not in ("#define", "#include"):
                fail(number, raw)
            continue
        if not all(active):
            continue
        if line.startswith(";"):
            if _DEF_HEADER_RE.match(line):
                header = line
                sections.setdefault(header, [])
            elif paragraph:
                header = None
            continue
        line = line.split(";")[0].strip()
        if not line or line == "EXPORTS" or line.startswith("LIBRARY "):
            continue
        expanded = 1
        while expanded:
            unknown = [
                m for m, _ in _DEF_MACRO_RE.findall(line) if m not in _DEF_MACROS_I386
            ]
            if unknown:
                fail(number, raw)
            line, expanded = _DEF_MACRO_RE.subn(
                lambda m: m.group(2) if _DEF_MACROS_I386[m.group(1)] else "", line
            )
        line = " ".join(line.split())
        if not line:
            continue
        match = _DEF_ENTRY_RE.fullmatch(line)
        if match is None:
            fail(number, raw)
        if match["noname"]:
            continue
        if header is None:
            sys.exit(
                f"error: {file} line {number}: {line!r} follows a comment that "
                "is not a version header this parser knows"
            )
        name = match["export"] or match["name"]
        # Stdcall "name@N" and fastcall "@name@N" are both exported as "name".
        decorated = re.fullmatch(r"@?(.+?)@\d+", name)
        sections.setdefault(header, []).append(decorated[1] if decorated else name)
    if active:
        sys.exit(f"error: {file}: unterminated #if")
    return sections


# NT releases, oldest first; "never" marks a section whose names no release from
# the floors onward has (Win32s only, Win9x only, or NT 3.1 only).
NT_RELEASES: tuple[str, ...] = (
    "nt3.1",
    "nt3.5",
    "nt3.51",
    "nt4.0",
    "nt4.0sp2",
    "nt4.0sp3",
    "nt4.0sp4",
    "2000",
    "2000sp2",
    "2000sp3",
    "2000sp4",
    "xp",
    "xpsp1",
    "xpsp2",
    "xpsp3",
    "2003",
    "2003sp1",
    "2003sp2",
    "vista",
    "vistasp1",
    "vistasp2",
    "7",
    "7sp1",
    "8",
    "8.1",
    "10",
    "11",
    "never",
)

# Every version header of the pinned definition files (its first comment line)
# -> the first NT release that exports the section's names, decided from the
# header's Windows NT clause. A header missing here fails the table build, so a
# pin bump makes someone classify it. A name under several headers is on a floor
# if any of them puts it there (the earliest wins). "2000 SP4 and XP SP2" and
# "XP SP3 and Vista" name branches that are not one line of releases: they are
# right for the 2000 SP4 and XP SP3 views derived here, not for XP SP1 or 2003.
DEF_HEADER_RELEASES: dict[str, dict[str, str]] = {
    "lib32/kernel32.def": {
        (
            "; This is list of symbols available in all Windows versions (Win32s since "
            "Win32s 1.1; Win9x since Windows 95; WinNT since Windows NT 3.1)"
        ): "nt3.1",
        (
            "; This is list of symbols available only in Win32s (not available in "
            "Win9x and WinNT)"
        ): "never",
        (
            "; This is list of symbols available in all Win32s and Win9x versions and "
            "since Windows 2000"
        ): "2000",
        (
            "; This is list of symbols added in Win32s 1.15, available in all Win9x "
            "versions and since Windows NT 3.5"
        ): "nt3.5",
        (
            "; This is list of symbols added in Win32s 1.15 and available only in "
            "Win32s (not available in Win9x and WinNT)"
        ): "never",
        (
            "; This is list of symbols added in Win32s 1.20, available in all Win9x "
            "versions and since Windows NT 3.1"
        ): "nt3.1",
        (
            "; This is list of symbols added in Win32s 1.20, available since Windows "
            "NT 3.1, but not available in Win9x"
        ): "nt3.1",
        (
            "; This is list of symbols added in Win32s 1.20, available in all Win9x "
            "versions and since Windows NT 3.5"
        ): "nt3.5",
        (
            "; This is list of symbols added in Win32s 1.20, available since Windows "
            "NT 3.5, but not available in Win9x"
        ): "nt3.5",
        (
            "; This is list of symbols added in Win32s 1.25, available in all Win9x "
            "versions and since Windows NT 3.5"
        ): "nt3.5",
        (
            "; This is list of symbols added in Win32s 1.25, available in all Win9x "
            "versions and since Windows NT 3.51"
        ): "nt3.51",
        (
            "; This is list of symbols added in Win32s 1.25, available since Windows "
            "NT 3.1, but not available in Win9x"
        ): "nt3.1",
        (
            "; This is list of symbols added in Win32s 1.25, available since Windows "
            "2000, but not available in Win9x"
        ): "2000",
        (
            "; This is list of symbols added in Win32s 1.25 and available only in "
            "Win32s (not available in Win9x and WinNT)"
        ): "never",
        (
            "; This is list of symbols added in Win32s 1.30, available in all Win9x "
            "versions and since Windows NT 3.5"
        ): "nt3.5",
        (
            "; This is list of symbols added in Win32s 1.30, available in all Win9x "
            "versions and since Windows NT 3.51"
        ): "nt3.51",
        (
            "; This is list of symbols added in Win32s 1.30, available since Windows "
            "98 and since Windows NT 3.51"
        ): "nt3.51",
        (
            "; This is list of symbols added in Win32s 1.30, available since Windows "
            "NT 3.51, but not available in Win9x"
        ): "nt3.51",
        (
            "; This is list of symbols available only in Windows NT 3.1, not available "
            "in Win32s and Win9x"
        ): "never",
        (
            "; This is list of symbols added in Windows NT 3.51 SP3 and Windows 98, "
            "but not available in Win32s"
        ): "nt3.51",
        (
            "; This is list of symbols added in Windows NT 4.0 and available also in "
            "all Win9x versions, but not available in Win32s"
        ): "nt4.0",
        (
            "; This is list of symbols added in Windows NT 4.0 and Windows 95 OSR2, "
            "but not available in Win32s"
        ): "nt4.0",
        (
            "; This is list of symbols added in Windows NT 4.0 and Windows 98, but not "
            "available in Win32s"
        ): "nt4.0",
        (
            "; This is list of symbols added in Windows NT 4.0, but not available in "
            "Win9x and Win32s"
        ): "nt4.0",
        (
            "; This is list of symbols added in Windows NT 4.0 SP2 and Windows 98, but "
            "not available in Win32s"
        ): "nt4.0sp2",
        (
            "; This is list of symbols added in Windows NT 4.0 SP3 and Windows 98, but "
            "not available in Win32s"
        ): "nt4.0sp3",
        (
            "; This is list of symbols added in Windows NT 4.0 SP4, but not available "
            "in Win32s and Win9x"
        ): "nt4.0sp4",
        (
            "; This is list of symbols available in all Win9x versions and also since "
            "Windows 2000, but not available in Win32s"
        ): "2000",
        (
            "; This is list of symbols available in all Win9x versions and also since "
            "Windows XP, but not available in Win32s"
        ): "xp",
        (
            "; This is list of symbols available in all Win9x versions and also since "
            "Windows Vista, but not available in Win32s"
        ): "vista",
        (
            "; This is list of ordinal-only symbols available in all Win9x versions, "
            "but not available in Win32s and WinNT"
        ): "never",
        (
            "; This is list of symbols available in all Win9x versions, but not "
            "available in Win32s and WinNT"
        ): "never",
        (
            "; This is list of ordinal-only symbols added in Windows 98, but not "
            "available in Win32s and WinNT"
        ): "never",
        (
            "; This is list of symbols added in Windows 98, but not available in "
            "Win32s and WinNT"
        ): "never",
        (
            "; This is list of symbols added in Windows 98 and also since Windows "
            "2000, but not available in Win32s"
        ): "2000",
        (
            "; This is list of ordinal-only symbols added in Windows ME, but not "
            "available in Win32s and WinNT"
        ): "never",
        (
            "; This is list of symbols added in Windows ME and also since Windows "
            "2000, but not available in Win32s"
        ): "2000",
        (
            "; This is list of symbols added in Windows ME and also since Windows XP, "
            "but not available in Win32s"
        ): "xp",
        "; This is list of symbols added in Windows 2000": "2000",
        "; This is list of symbols added in Windows 2000 SP3": "2000sp3",
        "; This is list of symbols added in Windows 2000 SP4": "2000sp4",
        "; This is list of symbols added in Windows XP": "xp",
        "; This is list of symbols added in Windows XP SP1": "xpsp1",
        (
            "; This is list of symbols added in Windows XP SP2 and Windows Server 2003 "
            "SP1 (not available in Server 2003 without SP1)"
        ): "xpsp2",
        "; This is list of symbols added in Windows XP SP3": "xpsp3",
        (
            "; This is list of symbols added in Windows XP SP3 and Windows Vista SP1 "
            "(not available in any version of Windows Server 2003, not available in "
            "Windows Vista without SP1)"
        ): "xpsp3",
        "; This is list of symbols added in Windows Server 2003": "2003",
        (
            "; This is list of symbols added in Windows Server 2003 SP1 and Windows XP "
            "x64 SP1 (WoW64 version)"
        ): "2003sp1",
        (
            "; This is list of symbols added in Windows Server 2003 SP2 and Windows XP "
            "x64 SP2 (WoW64 version)"
        ): "2003sp2",
        "; This is list of symbols added in Windows Vista": "vista",
        "; This is list of symbols added in Windows Vista SP1": "vistasp1",
        "; This is list of symbols added in Windows Vista SP2": "vistasp2",
        "; This is list of symbols added in Windows 7": "7",
        "; This is list of symbols added in Windows 7 SP1": "7sp1",
        "; This is list of symbols added in Windows 8": "8",
        "; This is list of symbols added in Windows 8.1": "8.1",
        "; This is list of symbols added in Windows 10 (Threshold / 1507)": "10",
        (
            "; This is list of symbols added in Windows 10 November Update (Threshold "
            "2 / 1511)"
        ): "10",
        (
            "; This is list of symbols added in Windows 10 Anniversary Update "
            "(Redstone / 1607)"
        ): "10",
        (
            "; This is list of symbols added in Windows 10 Creators Update (Redstone 2 "
            "/ 1703)"
        ): "10",
        (
            "; This is list of symbols added in Windows 10 Fall Creators Update "
            "(Redstone 3 / 1709)"
        ): "10",
        (
            "; This is list of symbols added in Windows 10 October 2018 Update "
            "(Redstone 5 / 1809)"
        ): "10",
        (
            "; This is list of symbols added in Windows 10 May 2020 Update (20H1 / "
            "2004)"
        ): "10",
        "; This is list of symbols added in Windows 10 May 2021 Update (21H1)": "10",
        (
            "; This is list of symbols added in Windows 11 (Sun Valley / 21H2) (WoW64 "
            "version)"
        ): "11",
        (
            "; This is list of symbols added in Windows 11 2022 Update (Sun Valley 2 / "
            "22H2) (WoW64 version)"
        ): "11",
        (
            "; This is list of symbols added in Windows 11 2024 Update (Hudson Valley "
            "/ 24H2) (WoW64 version)"
        ): "11",
        (
            "; This is list of symbols added in Windows 11 2025 Update (Hudson Valley "
            "2 / 25H2) (WoW64 version)"
        ): "11",
    },
    "lib32/advapi32.def": {
        (
            "; This is list of symbols available in all Windows versions (Win32s since "
            "Win32s 1.1;"
        ): "nt3.1",
        (
            "; This is list of symbols added in Win32s 1.20 and available in all Win9x "
            "and WinNT versions"
        ): "nt3.1",
        (
            "; This is list of symbols added in Win32s 1.20 and available in all WinNT "
            "versions, but not in Win9x"
        ): "nt3.1",
        (
            "; This is list of symbols added in Win32s 1.20, available in all Win9x "
            "versions and since Windows NT 3.5"
        ): "nt3.5",
        (
            "; This is list of symbols added in Win32s 1.20, available since Windows "
            "NT 3.5, but not available in Win9x"
        ): "nt3.5",
        (
            "; This is list of symbols added in Win32s 1.25, available in all Win9x "
            "versions and since Windows NT 3.51"
        ): "nt3.51",
        (
            "; This is list of symbols added in Win32s 1.25, available since Windows "
            "NT 3.51, but not available in Win9x"
        ): "nt3.51",
        (
            "; This is list of symbols added in Win32s 1.30, available in all Win9x "
            "versions and since Windows NT 3.51"
        ): "nt3.51",
        (
            "; This is list of symbols added in Win32s 1.30, available since Windows "
            "NT 3.51, but not available in Win9x"
        ): "nt3.51",
        (
            "; This is list of symbols available in all Win9x versions, but not "
            "available in Win32s and WinNT"
        ): "never",
        (
            "; This is list of symbols added in Windows 95 OSR2 and also since Windows "
            "NT 4.0, but not available in Win32s"
        ): "nt4.0",
        (
            "; This is list of symbols added in Windows 98 and also since Windows NT "
            "4.0, but not available in Win32s"
        ): "nt4.0",
        (
            "; This is list of symbols added in Windows 98 and also since Windows NT "
            "4.0 SP4, but not available in Win32s"
        ): "nt4.0sp4",
        (
            "; This is list of symbols added in Windows 98 and also since Windows "
            "2000, but not available in Win32s"
        ): "2000",
        (
            "; This is list of symbols added in Windows ME, but not available in "
            "Win32s and WinNT"
        ): "never",
        (
            "; This is list of symbols (not mentioned in previous sections) added in "
            "Windows NT 4.0, but not available in Win32s and Win9x"
        ): "nt4.0",
        (
            "; This is list of symbols (not mentioned in previous sections) added in "
            "Windows NT 4.0 SP4, but not available in Win32s and Win9x"
        ): "nt4.0sp4",
        "; This is list of symbols added in Windows 2000": "2000",
        "; This is list of symbols added in Windows 2000 SP2": "2000sp2",
        "; This is list of symbols added in Windows 2000 SP3": "2000sp3",
        (
            "; This is list of symbols added in Windows 2000 SP4 and Windows XP SP2 "
            "(not available in Windows XP and Windows XP SP1)"
        ): "2000sp4",
        "; This is list of symbols added in Windows XP": "xp",
        "; This is list of symbols added in Windows XP SP1": "xpsp1",
        (
            "; This is list of symbols added in Windows XP SP3 and Windows Vista (not "
            "available in any version of Windows Server 2003)"
        ): "xpsp3",
        "; This is list of symbols added in Windows Server 2003": "2003",
        (
            "; This is list of symbols added in Windows Server 2003 SP1 and Windows XP "
            "x64 SP1 (WoW64 version)"
        ): "2003sp1",
        "; This is list of symbols added in Windows Vista": "vista",
        "; This is list of symbols added in Windows 7": "7",
        "; This is list of ordinal-only symbols added in Windows 7": "7",
        "; This is list of symbols added in Windows 8": "8",
        "; This is list of symbols added in Windows 10 (Threshold / 1507)": "10",
        (
            "; This is list of symbols added in Windows 10 November Update (Threshold "
            "2 / 1511)"
        ): "10",
        (
            "; This is list of symbols added in Windows 10 Anniversary Update "
            "(Redstone / 1607)"
        ): "10",
        (
            "; This is list of symbols added in Windows 10 Creators Update (Redstone 2 "
            "/ 1703)"
        ): "10",
        (
            "; This is list of symbols added in Windows 10 Fall Creators Update "
            "(Redstone 3 / 1709)"
        ): "10",
        (
            "; This is list of symbols added in Windows 10 2022 Update (22H2) and "
            "Windows 11 2022 Update (Sun Valley 2 / 22H2) (WoW64 version) (not "
            "available in Windows 11 (Sun Valley / 21H2))"
        ): "10",
        (
            "; This is list of symbols added in Windows 11 (Sun Valley / 21H2) (WoW64 "
            "version)"
        ): "11",
        (
            "; This is list of symbols added in Windows 11 2024 Update (Hudson Valley "
            "/ 24H2) (WoW64 version)"
        ): "11",
        (
            "; This is list of symbols added in Windows 11 2025 Update (Hudson Valley "
            "2 / 25H2) (WoW64 version)"
        ): "11",
    },
    "lib-common/msvcrt.def.in": {
        (
            "; List of I386 C++ mangled symbols which matches the first I386 version "
            "of msvcrt.dll (Microsoft Visual C++ 4.2)"
        ): "nt4.0",
        (
            "; This is list of symbols available in the original Microsoft Visual C++ "
            "4.2 version of msvcrt.dll"
        ): "nt4.0",
        (
            "; These symbols were added in Microsoft Visual C++ 5.0 SP1 and Windows 98 "
            "First Edition OS system versions of msvcrt.dll"
        ): "2000",
        (
            "; These symbols were added in Microsoft Visual C++ 6.0 and Windows 98 "
            "Second Edition OS system versions of msvcrt.dll"
        ): "2000",
        (
            "; These symbols were added in Windows ME and Windows 2000 OS system "
            "versions of msvcrt.dll"
        ): "2000",
        (
            "; These symbols were added in Windows 2000 SP4 OS system version of "
            "msvcrt.dll"
        ): "2000sp4",
        (
            "; These symbols were added in Windows XP OS system version of msvcrt.dll"
        ): "xp",
        (
            "; These symbols were added in Windows Server 2003 OS system version of "
            "msvcrt.dll"
        ): "2003",
        (
            "; These symbols were added in Windows Server 2003 SP1 and Windows XP x64 "
            "OS system version of msvcrt.dll"
        ): "2003sp1",
        (
            "; These symbols were added in Windows Vista OS system version of "
            "msvcrt.dll"
        ): "vista",
        "; These symbols were added in Windows 8 OS system version of msvcrt.dll": "8",
        (
            "; These symbols were added in Windows 8.1 OS system version of msvcrt.dll"
        ): "8.1",
        (
            "; These symbols were added in arm64 Windows 10 but only for i386-chpe32 "
            "OS system version of msvcrt.dll"
        ): "never",
        (
            "; These symbols were added in Windows 11 21H2 OS system version of "
            "msvcrt.dll"
        ): "11",
    },
}

# psapi, secur32, userenv, user32, ole32 and ws2_32 have no annotated
# definitions, so these lists are their whole Windows 2000 SP4 tables: a name
# not listed fails until someone checks it. Each name is also declared by the
# pinned llvm-mingw headers at _WIN32_WINNT=0x0500 (NTDDI 0x05000400), which
# declare neither WSAPoll (Vista) nor GetProductInfo (Vista).
_NT31 = "Win32 API since Windows NT 3.1"
_WINSOCK1 = "Winsock 1.1 function, in every ws2_32"
_WINSOCK2 = "Winsock 2 function; ws2_32 ships since Windows NT 4.0"
_LSA = "LSA logon API of Windows NT, exported by secur32 on 2000"
_USERENV = "userenv profile API of Windows NT 4.0 and 2000"
_PSAPI = "psapi of Windows NT 4.0, in 2000's system32"


def _all(evidence: str, names: str) -> dict[str, str]:
    return dict.fromkeys(names.split(), evidence)


CHECKED_2000_EXPORTS: dict[str, dict[str, str]] = {
    "ole32.dll": _all("COM task allocator, since Windows NT 3.51", "CoTaskMemFree"),
    "psapi.dll": _all(
        _PSAPI, "GetModuleBaseNameW GetModuleFileNameExW GetProcessMemoryInfo"
    ),
    "secur32.dll": {
        **_all(
            _LSA,
            "LsaConnectUntrusted LsaDeregisterLogonProcess LsaFreeReturnBuffer "
            "LsaLogonUser LsaLookupAuthenticationPackage",
        ),
        "TranslateNameW": "directory name translation, new in Windows 2000",
    },
    "user32.dll": _all(
        _NT31,
        "DispatchMessageA GetMessageA GetSystemMetrics MapVirtualKeyW TranslateMessage",
    ),
    "userenv.dll": _all(
        _USERENV,
        "CreateEnvironmentBlock DestroyEnvironmentBlock GetUserProfileDirectoryW "
        "LoadUserProfileW UnloadUserProfile",
    ),
    "ws2_32.dll": {
        **_all(
            _WINSOCK1,
            "bind closesocket connect getpeername getsockname getsockopt htonl "
            "htons ioctlsocket listen ntohs select setsockopt shutdown socket "
            "WSAGetLastError WSASetLastError WSAStartup",
        ),
        **_all(
            _WINSOCK2,
            "WSADuplicateSocketW WSAGetOverlappedResult WSAIoctl WSARecv "
            "WSARecvFrom WSASend WSASendTo WSASocketW",
        ),
    },
}


def derive_export_table(
    parsed: dict[DefFile, dict[str, list[str]]],
    floor: str,
    checked: dict[str, dict[str, str]],
) -> ExportMap:
    """The export table of NT release `floor`: from each parsed definition file
    the names under headers of that release or older, plus the `checked` names.
    Such files carry no ordinals, so the ordinal keys only number the names."""
    last = NT_RELEASES.index(floor)
    names: dict[str, set[str]] = {dll: set(found) for dll, found in checked.items()}
    for def_file, sections in parsed.items():
        releases = DEF_HEADER_RELEASES.get(def_file.file, {})
        on_floor = names.setdefault(def_file.dll, set())
        for header, listed in sections.items():
            if header not in releases:
                sys.exit(
                    f"error: {def_file.file}: unclassified version header: {header!r}"
                )
            if NT_RELEASES.index(releases[header]) <= last:
                on_floor.update(listed)
        # A classified header the file no longer has was reworded or removed:
        # its names may now sit under another section.
        if missing := sorted(set(releases) - set(sections)):
            sys.exit(
                f"error: {def_file.file}: classified version header not found: "
                f"{missing[0]!r}"
            )
    return {
        dll: dict(enumerate(sorted(found), start=1)) for dll, found in names.items()
    }


class DerivedFloor(NamedTuple):
    """A floor with no export dump: its table is derived from mingw-w64's
    definition files and, for the DLLs they do not annotate, checked lists."""

    label: str
    release: str  # one of NT_RELEASES
    checked: dict[str, dict[str, str]]


Floor = ExportTable | DerivedFloor

DERIVED_2000_SP4_X86 = DerivedFloor(
    f"Windows 2000 SP4 x86 (derived from mingw-w64 {MINGW_W64_COMMIT[:8]})",
    "2000sp4",
    CHECKED_2000_EXPORTS,
)

# The floors each release preset's artifact must load on.
IMPORT_FLOORS: dict[str, tuple[Floor, ...]] = {
    "mingw-i686-release": (DERIVED_2000_SP4_X86, EXPORTS_XP_SP3_X86),
    "mingw-x86_64-release": (EXPORTS_2003_X64,),
    "windows-release": (EXPORTS_VISTA_X64,),
}


def load_floor(floor: Floor) -> ExportMap:
    """The floor's export table, from files fetched and checked as needed."""
    if isinstance(floor, ExportTable):
        return parse_export_table(ensure_export_table(floor).read_text())
    parsed = {d: parse_def(ensure_def_file(d).read_text(), d.file) for d in DEF_FILES}
    return derive_export_table(parsed, floor.release, floor.checked)


def parse_export_table(text: str) -> ExportMap:
    """Parse a YY-Thunks dump: `[dll]` headers, `ordinal=name` and bare `ordinal`
    lines. Any other line is a format change and fails the parse."""
    tables: ExportMap = {}
    current: dict[int, str | None] | None = None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]") and len(line) > 2:
            current = tables.setdefault(line[1:-1].lower(), {})
            continue
        match = re.fullmatch(r"(\d+)(?:=(\S+))?", line)
        if current is None or match is None:
            sys.exit(f"error: export table line {number}: cannot parse {raw!r}")
        current[int(match.group(1))] = match.group(2)
    if "kernel32.dll" not in tables:
        sys.exit("error: export table not read: no [kernel32.dll] section")
    return tables


def table_has_name(tables: ExportMap, dll: str, name: str) -> bool:
    return name in tables.get(dll.lower(), {}).values()


class PEImport(NamedTuple):
    """One import of a PE file: by name or by ordinal, regular or delay-load."""

    dll: str  # lowercased
    name: str | None
    ordinal: int | None
    delay: bool = False


_READOBJ_SYMBOL_RE = re.compile(r"^\s+Symbol:\s*([^\s(]*)\s*\((\d+)\)")


def pe_imports_readobj(text: str) -> list[PEImport]:
    """Every import in `llvm-readobj --coff-imports` output, regular and
    delay-load. A `Symbol:` with no name is an import by ordinal; the number
    in parentheses is then the ordinal (for a named one it is the hint)."""
    imports: list[PEImport] = []
    dll: str | None = None
    delay = False
    for number, line in enumerate(text.splitlines(), 1):
        if line.startswith(("Import {", "DelayImport {")):
            delay = line.startswith("Delay")
            dll = None
        elif dll is None and (m := _PE_IMPORT_NAME_RE.match(line)):
            dll = m.group(1).lower()
        elif line.lstrip().startswith("Symbol:"):
            m = _READOBJ_SYMBOL_RE.match(line)
            if dll is None or m is None:
                sys.exit(
                    f"error: llvm-readobj --coff-imports line {number}: "
                    f"cannot parse {line!r}"
                )
            name, hint = m.groups()
            if name:
                imports.append(PEImport(dll, name, None, delay))
            else:
                imports.append(PEImport(dll, None, int(hint), delay))
    return imports


_DUMPBIN_SECTION_RE = re.compile(
    r"^\s+Section contains the following (delay load )?imports:"
)
_DUMPBIN_DLL_RE = re.compile(r"^ {4}(\S+)\s*$")
_DUMPBIN_ORDINAL_RE = re.compile(r"^\s{10,}(?:[0-9A-F]{16}\s+)?Ordinal\s+(\d+)\s*$")
_DUMPBIN_NAME_RE = re.compile(r"^\s{10,}(?:[0-9A-F]{16}\s+)?[0-9A-F]+ (\S+)\s*$")


def pe_imports_dumpbin(text: str) -> list[PEImport]:
    """Every import in `dumpbin /imports` output: the regular and the delay-load
    section. Each DLL has a block of header lines (address tables, time stamp),
    a blank line, then one row per import: `<hint> <name>` or `Ordinal <n>`
    (delay-load rows lead with the thunk address)."""
    imports: list[PEImport] = []
    dll: str | None = None
    delay = False
    rows = False
    for number, line in enumerate(text.splitlines(), 1):
        if m := _DUMPBIN_SECTION_RE.match(line):
            delay, dll, rows = bool(m.group(1)), None, False
        elif line.strip() == "Summary":
            break
        elif not line.strip():
            rows = rows or dll is not None
        elif not rows and (m := _DUMPBIN_DLL_RE.match(line)):
            dll = m.group(1).lower()
        elif rows and dll is not None:
            if m := _DUMPBIN_DLL_RE.match(line):
                dll, rows = m.group(1).lower(), False
            elif m := _DUMPBIN_ORDINAL_RE.match(line):
                imports.append(PEImport(dll, None, int(m.group(1)), delay))
            elif m := _DUMPBIN_NAME_RE.match(line):
                imports.append(PEImport(dll, m.group(1), None, delay))
            else:
                sys.exit(
                    f"error: dumpbin /imports line {number}: cannot parse {line!r}"
                )
    return imports


def import_text(imp: PEImport, tables: ExportMap) -> str:
    """`dll!name`, or `dll!#n (name)` for an ordinal, as the floor table knows it."""
    if imp.name is not None:
        return f"{imp.dll}!{imp.name}"
    exported = tables.get(imp.dll, {}).get(imp.ordinal or 0)
    return f"{imp.dll}!#{imp.ordinal}" + (f" ({exported})" if exported else "")


def judge_imports(
    imports: list[PEImport],
    tables: ExportMap,
    label: str,
    *,
    has_ordinals: bool = True,
) -> list[str]:
    """Errors for every import the floor OS (`label`) does not export; empty
    when all pass. An empty list fails: the import table was not read. A derived
    table (`has_ordinals` off) only numbers its names, so an import by ordinal
    cannot be judged against it and fails."""
    if not imports:
        return ["no imports read: import table not read"]
    errors: list[str] = []
    for imp in sorted(
        set(imports), key=lambda i: (i.dll, i.name or "", i.ordinal or 0)
    ):
        # A derived table's numbers would put a wrong name beside an ordinal.
        named = tables if has_ordinals else {}
        what = ("delay-load " if imp.delay else "") + import_text(imp, named)
        if imp.dll not in tables:
            errors.append(f"{what}: no export table for {imp.dll} in {label}")
        elif imp.name is not None:
            if not table_has_name(tables, imp.dll, imp.name):
                errors.append(f"{what} is not exported by {label}")
        elif not has_ordinals:
            errors.append(f"{what}: ordinal imports cannot be judged against {label}")
        elif imp.ordinal not in tables[imp.dll]:
            errors.append(f"{what} is not an ordinal of {label}")
    return errors


def import_summary(imports: list[PEImport]) -> str:
    dlls = {i.dll for i in imports}
    ordinals = sum(i.ordinal is not None for i in imports)
    delayed = sum(i.delay for i in imports)
    return (
        f"{len(imports)} imports from {len(dlls)} DLLs "
        f"({ordinals} by ordinal, {delayed} delay-load)"
    )


# ---------------------------------------------------------------------------
# MSVC environment (Windows only)
# ---------------------------------------------------------------------------
def ensure_msvc_env(*, required: bool = True) -> bool:
    """Make cl.exe, INCLUDE and LIB available in this process on Windows.

    Ninja + MSVC needs the environment that a Developer Command Prompt sets
    up. Instead of requiring one, locate the newest Visual Studio (or Build
    Tools) with vswhere, run vcvarsall.bat in a child cmd.exe, and import the
    resulting environment. No-op when cl.exe is already on PATH or off Windows.
    """
    if not IS_WINDOWS or shutil.which("cl"):
        return True
    # Windows environment variable names are case-insensitive.
    program_files_x86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
    vswhere = (
        Path(program_files_x86)
        / "Microsoft Visual Studio"
        / "Installer"
        / "vswhere.exe"
    )
    if not vswhere.exists():
        message = (
            "Visual Studio not found (vswhere.exe missing). Install Visual Studio "
            "Build Tools with the 'Desktop development with C++' workload."
        )
        if required:
            sys.exit(f"error: {message}")
        print(f"warning: {message}")
        return False
    install_path = subprocess.run(
        [
            str(vswhere),
            "-latest",
            "-products",
            "*",
            "-requires",
            "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
            "-property",
            "installationPath",
        ],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    vcvars = Path(install_path) / "VC" / "Auxiliary" / "Build" / "vcvarsall.bat"
    if not install_path or not vcvars.exists():
        message = "no Visual Studio installation with the C++ toolset was found"
        if required:
            sys.exit(f"error: {message}")
        print(f"warning: {message}")
        return False
    arch = "arm64" if platform.machine().lower() in {"arm64", "aarch64"} else "x64"
    # Hand cmd.exe one command string: passing a list makes Python escape the
    # inner quotes (\"...\") and cmd.exe then cannot find the batch file. With
    # /s, cmd strips the outermost pair of quotes and runs what is inside.
    dump = subprocess.run(
        f'cmd.exe /s /c ""{vcvars}" {arch} >nul && set"',
        capture_output=True,
        text=True,
        check=False,
    )
    if dump.returncode != 0:
        sys.exit(f"error: vcvarsall.bat failed:\n{dump.stdout}{dump.stderr}")
    for line in dump.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep and key:
            os.environ[key] = value
    print(f"loaded MSVC environment from {install_path} ({arch})")
    return True


# ---------------------------------------------------------------------------
# Conan + CMake configure
# ---------------------------------------------------------------------------
PROFILES_DIR = ROOT / "daemon" / "profiles"
# Pins every Conan recipe revision, and the versions that recipes request as
# ranges (e.g. libuv's CMake tool); `conan install` fails on anything unlisted.
CONAN_LOCKFILE = ROOT / "daemon" / "conan.lock"
# In-repo recipe for libuv (libuv/1.51.0-taz.1); exported into the active
# CONAN_HOME before every install/lock so each home, the VM and CI resolve it.
LIBUV_RECIPE_DIR = ROOT / "daemon" / "recipes" / "libuv"
# Set by CI to the preset its Conan package cache is keyed on (see
# cmd_conan_cache_key); `deps` then refuses presets that need other packages.
CI_CONAN_PRESET_VAR = "TAZ_CI_CONAN_PRESET"


def cmd_conan_profiles() -> None:
    """Create the detected base profiles that the presets compose with.

    `default` is the user's own detected profile (never overwritten). `clang`
    is ours, detected with CC/CXX pointed at clang, and refreshed each time so
    it tracks the installed compiler; it is only created when clang exists.
    """
    conan = tool("conan")
    run([conan, "profile", "detect", "--exist-ok"])
    if not IS_WINDOWS and shutil.which("clang") and shutil.which("clang++"):
        env = {**os.environ, "CC": "clang", "CXX": "clang++"}
        print("$ CC=clang CXX=clang++ conan profile detect --name clang --force")
        subprocess.run(
            [conan, "profile", "detect", "--name", "clang", "--force"],
            cwd=ROOT,
            env=env,
            check=True,
        )


def is_musl_preset(preset: str) -> bool:
    return preset.startswith("linux-musl")


def musl_arch_for_preset(preset: str) -> str:
    """Which `MUSL_TOOLCHAINS` entry a musl preset builds against.

    `linux-musl-release` is the original target and stays unsuffixed
    (x86_64); every other arch names itself in the preset, e.g.
    `linux-musl-i686-release` / `linux-musl-aarch64-release`. Callers only
    reach this for a preset already known to be musl.
    """
    for arch in MUSL_TOOLCHAINS:
        if arch != DEFAULT_MUSL_ARCH and preset == f"linux-musl-{arch}-release":
            return arch
    return DEFAULT_MUSL_ARCH


MINGW_ARCHES = ("i686", "x86_64")


def is_mingw_preset(preset: str) -> bool:
    return preset in {f"mingw-{arch}-release" for arch in MINGW_ARCHES}


def mingw_arch_for_preset(preset: str) -> str:
    """`i686` or `x86_64`, for a preset already known to be a mingw one."""
    return preset.removeprefix("mingw-").removesuffix("-release")


def host_profiles_for(preset: str) -> list[str]:
    """Host profile chain for a preset: detected base first, then our partials."""
    if is_mingw_preset(preset):
        # Complete profile, routed ahead of the `windows-` branch below: the
        # clang cross toolchain is unknown to `default`, and the MSVC chain
        # would pick the wrong compiler.
        return [str(PROFILES_DIR / f"mingw-{mingw_arch_for_preset(preset)}")]
    if is_musl_preset(preset):
        # Complete profile: the Bootlin toolchain is unknown to `default`.
        arch = musl_arch_for_preset(preset)
        name = "linux-musl" if arch == DEFAULT_MUSL_ARCH else f"linux-musl-{arch}"
        return [str(PROFILES_DIR / name)]
    if preset.startswith("windows-"):
        chain = ["default", str(PROFILES_DIR / "windows-static")]
        # Composed after windows-static so its legacy_fallbacks=False pin flips.
        # The forced prefix is checked first; neither is a prefix of the other.
        if preset.startswith("windows-forced-legacy-"):
            chain.append(str(PROFILES_DIR / "windows-forced-legacy"))
        elif preset.startswith("windows-legacy-"):
            chain.append(str(PROFILES_DIR / "windows-legacy"))
        return chain
    if preset.startswith("linux-fuzz") or preset.startswith("linux-clang"):
        return [
            "clang",
            str(PROFILES_DIR / "linux-static"),
            str(PROFILES_DIR / "linux-clang"),
        ]
    return ["default", str(PROFILES_DIR / "linux-static")]


def conan_env(preset: str) -> dict[str, str]:
    """Environment for a Conan invocation on `preset`.

    Identity for every preset except musl and mingw, which get their own
    Conan home per arch (so their from-source packages never collide with
    the glibc ones in ~/.conan2, nor with another arch's packages — package
    ids cover neither the libc nor, by default, [conf] keys such as
    compiler_executables and the link flags) and TAZ_MUSL_TOOLCHAIN /
    TAZ_MINGW_TOOLCHAIN for the profile's jinja template to read the
    toolchain's compiler paths from.
    """
    if is_mingw_preset(preset):
        arch = mingw_arch_for_preset(preset)
        return {
            **os.environ,
            "CONAN_HOME": str(cache_root() / f"conan-mingw-{arch}"),
            "TAZ_MINGW_TOOLCHAIN": str(mingw_toolchain_dir()),
        }
    if not is_musl_preset(preset):
        return dict(os.environ)
    arch = musl_arch_for_preset(preset)
    home_name = "conan-musl" if arch == DEFAULT_MUSL_ARCH else f"conan-musl-{arch}"
    return {
        **os.environ,
        "CONAN_HOME": str(cache_root() / home_name),
        "TAZ_MUSL_TOOLCHAIN": str(musl_toolchain_dir(arch)),
    }


def ensure_conan_home(env: dict[str, str]) -> None:
    """Detect a `default` build profile in a preset's own Conan home.

    `--profile:build` defaults to `default`, resolved inside whatever
    CONAN_HOME is active; `just setup`'s `conan-profiles` only ever
    populates the main one. Its output goes to stderr: conan-cache-key's
    stdout must be the key alone (CI captures it into a step output).
    """
    profile = Path(env["CONAN_HOME"]) / "profiles" / "default"
    if profile.is_file():
        return
    cmd = [tool("conan"), "profile", "detect", "--exist-ok"]
    print(f"$ {' '.join(cmd)}", file=sys.stderr, flush=True)
    result = subprocess.run(
        cmd, cwd=ROOT, env=env, capture_output=True, text=True, check=False
    )
    sys.stderr.write(result.stdout + result.stderr)
    if result.returncode != 0:
        sys.exit(result.returncode)


def conan_profile_args(preset: str) -> list[str]:
    """Conan arguments selecting a preset's settings and host profile chain."""
    build_type = "Release" if preset.endswith("-release") else "Debug"
    args = ["-s", f"build_type={build_type}"]
    for profile in host_profiles_for(preset):
        args += ["--profile:host", profile]
    return args


def export_libuv_recipe(env: dict[str, str], *, check_lock: bool) -> None:
    """`conan export` the in-repo libuv recipe into the active CONAN_HOME.

    Idempotent and fast. With `check_lock`, fail if conan.lock pins another
    revision of the recipe's version: `conan install` would resolve that
    stale revision from a cache that still has it (so local builds silently
    use the old patch series) and fail on a fresh one, as in CI.
    """
    cmd = [tool("conan"), "export", str(LIBUV_RECIPE_DIR), "--format=json"]
    print(f"$ {' '.join(cmd)}", flush=True)
    # Conan logs to stderr; stdout carries only the JSON result.
    result = subprocess.run(
        cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True, check=False
    )
    if result.returncode != 0:
        sys.exit(result.returncode)
    if check_lock:
        check_libuv_lock(json.loads(result.stdout)["reference"])


def check_libuv_lock(reference: str) -> None:
    """Fail unless conan.lock pins `reference` (`name/version#rrev`), or pins
    no revision of that version at all."""
    pinned = reference.split("#", 1)[0]
    lock = json.loads(CONAN_LOCKFILE.read_text())
    locked = [
        entry.split("%", 1)[0]
        for entry in lock.get("requires", [])
        if entry.startswith(f"{pinned}#")
    ]
    if locked and reference not in locked:
        sys.exit(
            f"error: daemon/recipes/libuv exports as {reference}, but conan.lock "
            f"pins {locked[0]}. The recipe changed (e.g. `just libuv-patches "
            "export`): run `just lock-deps` and commit the lock."
        )


def cmd_deps(preset: str) -> None:
    ensure_msvc_env()
    env = conan_env(preset)
    if is_musl_preset(preset):
        ensure_musl_toolchain(musl_arch_for_preset(preset))
        ensure_conan_home(env)
    elif is_mingw_preset(preset):
        ensure_mingw_toolchain()
        ensure_conan_home(env)
    cached = os.environ.get(CI_CONAN_PRESET_VAR)
    if cached and conan_profile_args(preset) != conan_profile_args(cached):
        sys.exit(
            f"error: {preset} needs other Conan packages than {cached}, which this "
            "CI job's package cache is keyed on. Build it in its own matrix entry."
        )
    export_libuv_recipe(env, check_lock=True)
    output = ROOT / "daemon" / "build" / preset / "conan"
    run(
        [
            tool("conan"),
            "install",
            ROOT / "daemon",
            f"--output-folder={output}",
            f"--lockfile={CONAN_LOCKFILE}",
            "--build=missing",
            *conan_profile_args(preset),
        ],
        env=env,
    )


def cmd_lock_deps(preset: str) -> None:
    """Rewrite daemon/conan.lock with the newest revisions on the remotes.

    The recipes' requirements do not depend on the platform, so any one
    preset's profiles resolve the graph for every preset.
    """
    env = conan_env(preset)
    if is_musl_preset(preset):
        ensure_musl_toolchain(musl_arch_for_preset(preset))
        ensure_conan_home(env)
    elif is_mingw_preset(preset):
        ensure_mingw_toolchain()
        ensure_conan_home(env)
    export_libuv_recipe(env, check_lock=False)  # the lock is being rewritten
    run(
        [
            tool("conan"),
            "lock",
            "create",
            ROOT / "daemon",
            "--lockfile=",  # re-resolve instead of reading the current lock
            "--update",
            f"--lockfile-out={CONAN_LOCKFILE}",
            *conan_profile_args(preset),
        ],
        env=env,
    )


# The commit a build tree was last built from, and whether BUILD_SOURCE_PATHS
# had uncommitted changes then: `<sha> clean|dirty`, or `unknown` outside git.
# Written only once a build succeeds (a failed one leaves none), and the same
# for each cross-built libuv runner; build_tree_problem reads them to refuse a
# binary that is not HEAD's.
BUILD_SOURCE_FILE = ".taz-source"
# What a stamp vouches for: the sources, the patch series and the profiles
# live under daemon/, the toolchain pin and the runners' flags in
# tools/dev.py.
BUILD_SOURCE_PATHS = ("daemon", "tools/dev.py")
BUILD_SOURCE_SCOPE = "daemon/ or tools/dev.py"


def build_source(paths: Sequence[str] = BUILD_SOURCE_PATHS) -> str:
    """`<HEAD sha> clean|dirty`, dirty when any of `paths` differs from HEAD."""
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if head.returncode != 0:
        return "unknown"
    dirty = subprocess.run(
        ["git", "diff", "--quiet", "HEAD", "--", *paths], cwd=ROOT, check=False
    ).returncode
    return f"{head.stdout.strip()} {'dirty' if dirty else 'clean'}"


def source_after_build(before: str) -> str:
    """The stamp for a build that started at `before`: dirty if the sources
    or HEAD changed while it ran, since a file saved then may or may not
    have been compiled in."""
    if before == "unknown" or build_source() == before:
        return before
    return f"{before.split()[0]} dirty"


def cmd_configure(preset: str) -> None:
    """`just deps`, then configure the preset, starting its cache over when
    Conan's generated toolchain changed since the last configure.

    Conan hands the compilers and the profile's flags to CMake as
    `CMAKE_<LANG>_FLAGS_INIT` and the like, which seed the cache only on a
    tree's first configure: without `--fresh`, an edited profile flag (or a
    toolchain bump, or a rebuilt dependency, whose package folder the file
    names) would never reach an existing build tree. The stamp says `pending`
    until a configure of the current toolchain succeeds, so a failed one is
    retried fresh; a tree configured before stamps existed is taken as
    current.
    """
    cmd_deps(preset)
    build = ROOT / "daemon" / "build" / preset
    toolchain = build / "conan" / "conan_toolchain.cmake"
    stamp = build / ".taz-conan-toolchain.sha256"
    digest = hashlib.sha256(toolchain.read_bytes()).hexdigest()
    seen = stamp.read_text().strip() if stamp.is_file() else None
    cmd: list[str | Path] = [tool("cmake"), "-S", ROOT / "daemon", "--preset", preset]
    if seen is not None and seen != digest and (build / "CMakeCache.txt").is_file():
        cmd.append("--fresh")
    if seen != digest:
        stamp.write_text("pending\n")
    # Until `build` succeeds, the tree's binaries are not this source's.
    (build / BUILD_SOURCE_FILE).unlink(missing_ok=True)
    run(cmd)
    stamp.write_text(digest + "\n")


def cmd_build(preset: str) -> None:
    """Build a configured preset, then record what it was built from."""
    build = ROOT / "daemon" / "build" / preset
    source = build_source()
    (build / BUILD_SOURCE_FILE).unlink(missing_ok=True)
    ensure_msvc_env()
    run([tool("cmake"), "--build", build])
    (build / BUILD_SOURCE_FILE).write_text(source_after_build(source) + "\n")


# ---------------------------------------------------------------------------
# A cross-built tree (`just win --with-build`, `just test-prebuilt`)
# ---------------------------------------------------------------------------
LIBUV_TEST_VARIANT_NAMES = ("stock", "legacy", "forced")
_BUILD_TREE_TEST_EXES = (
    "taz_tests",
    "taz_test_sleeper",
    "taz_test_grandchild",
    "taz_test_treeparent",
    "taz_test_exiter",
    "taz_test_echo",
    "taz_test_format",
)


def _libuv_runner_files(variant: str) -> tuple[str, str, str]:
    """libuv's runner, the copy its spawn_no_ext test launches and the
    runner's own commit stamp. The copy has no extension (CMake's POST_BUILD
    copy), so it must travel with the .exe or that test cannot find its
    helper. `just build` never rebuilds a runner, so the tree's stamp cannot
    vouch for it."""
    build = f"libuv-test/{variant}/build"
    return (
        f"{build}/uv_run_tests_a.exe",
        f"{build}/uv_run_tests_a_no_ext",
        f"{build}/{BUILD_SOURCE_FILE}",
    )


def build_tree_files(
    libuv: Sequence[str] = LIBUV_TEST_VARIANT_NAMES,
) -> tuple[str, ...]:
    """What testing a cross-built daemon/build/PRESET takes, relative to it:
    tazd, the commit stamp, the C test binaries and libuv's runner (with its
    stamp) for each variant in `libuv`."""
    return (
        "tazd.exe",
        BUILD_SOURCE_FILE,
        *(f"tests/{name}.exe" for name in _BUILD_TREE_TEST_EXES),
        *(f for variant in libuv for f in _libuv_runner_files(variant)),
    )


# test-prebuilt's libuv variants when --libuv is not given (CI's set).
TEST_PREBUILT_LIBUV_DEFAULT = ("legacy", "forced")


def with_build_libuv(args: Sequence[str]) -> tuple[str, ...]:
    """The libuv runners `just win --with-build PRESET RECIPE ARGS...` needs:
    test-prebuilt's --libuv variants, libuv-test's variant when it runs a
    prebuilt runner (--preset), and none for any other recipe (such as
    smoke-prebuilt, which runs only tazd)."""
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    if args and args[0] == "test-prebuilt":
        parser.add_argument(
            "--libuv", nargs="+", default=list(TEST_PREBUILT_LIBUV_DEFAULT)
        )
        known, _ = parser.parse_known_args(args[1:])
        return tuple(parse_libuv_variants(known.libuv))
    if args and args[0] == "libuv-test":
        # libuv-test's own options, so that none of their values is taken
        # for the variant; a command it would refuse needs no runner.
        parser.add_argument("variant", nargs="?")
        parser.add_argument("--build-only", action="store_true")
        parser.add_argument("--baseline")
        parser.add_argument("--jobs")
        parser.add_argument("--preset")
        try:
            known, _ = parser.parse_known_args(args[1:])
        except argparse.ArgumentError:
            return ()
        if known.preset and known.variant in LIBUV_TEST_VARIANT_NAMES:
            return (known.variant,)
    return ()


def build_tree_dir(preset: str) -> Path:
    return ROOT / "daemon" / "build" / preset


def missing_build_files(
    preset: str, libuv: Sequence[str] = LIBUV_TEST_VARIANT_NAMES
) -> list[str]:
    tree = build_tree_dir(preset)
    return [f for f in build_tree_files(libuv) if not (tree / f).is_file()]


def git_head() -> str | None:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def _stamp_problem(stamp: Path, what: str, scope: str, fix: str) -> str | None:
    """Why the `<sha> clean|dirty` in `stamp` is not HEAD's, or None."""
    recorded = stamp.read_text().split() if stamp.is_file() else []
    if len(recorded) != 2:
        return f"{what} does not record the commit it was built from; run {fix}"
    sha, state = recorded
    if state != "clean":
        return (
            f"{what} was built with uncommitted changes under {scope}: commit, "
            f"then run {fix}"
        )
    if sha != (head := git_head()):
        built, now = sha[:12], (head or "unknown")[:12]
        return f"{what} was built at {built}, HEAD is {now}: run {fix}"
    return None


def build_tree_problem(
    preset: str, libuv: Sequence[str] = LIBUV_TEST_VARIANT_NAMES
) -> str | None:
    """Why daemon/build/PRESET is not a build of HEAD to test, or None.

    A successful `just build` records `<sha> clean|dirty` in BUILD_SOURCE_FILE:
    the commit and whether BUILD_SOURCE_PATHS had uncommitted changes; `just libuv-test
    VARIANT --preset PRESET` does the same for its runner. The tests (and the
    VM, which gets HEAD) come from this checkout, so a binary built from
    anything else would be checked against the wrong sources (and tazd's
    --version names HEAD all the same when it was dirty). Only the libuv
    runners of the variants in `libuv` are needed.
    """
    tree = build_tree_dir(preset)
    if not tree.is_dir():
        return (
            f"no daemon/build/{preset}: --with-build takes the preset that `just "
            "build` cross-built here, then the recipe"
        )
    build_fix = f"`just build {preset}`"
    runners = {f: v for v in libuv for f in _libuv_runner_files(v)}
    stamps = {BUILD_SOURCE_FILE} | {
        f for f in runners if f.endswith("/" + BUILD_SOURCE_FILE)
    }
    # A missing stamp gets its own message below.
    if absent := [f for f in missing_build_files(preset, libuv) if f not in stamps]:
        commands = [build_fix] if set(absent) - set(runners) else []
        commands += list(
            dict.fromkeys(
                f"`just libuv-test {runners[f]} --preset {preset}`"
                for f in absent
                if f in runners
            )
        )
        return (
            f"{', '.join(absent)} missing from daemon/build/{preset}; "
            f"run {', '.join(commands)} first"
        )
    if why := _stamp_problem(
        tree / BUILD_SOURCE_FILE,
        f"daemon/build/{preset}",
        BUILD_SOURCE_SCOPE,
        build_fix,
    ):
        return why
    for variant in libuv:
        if why := _runner_stamp_problem(preset, variant):
            return why
    return None


def _runner_stamp_problem(preset: str, variant: str) -> str | None:
    """Why the cross-built libuv `variant` runner of `preset` is not HEAD's."""
    return _stamp_problem(
        build_tree_dir(preset) / _libuv_runner_files(variant)[2],
        f"the libuv {variant} runner in daemon/build/{preset}",
        BUILD_SOURCE_SCOPE,
        f"`just libuv-test {variant} --preset {preset}`",
    )


def cmd_conan_cache_key(preset: str) -> None:
    """Print the CI cache key for the Conan packages a preset needs.

    The digest covers everything that decides those binaries: the Conan
    version, the resolved host and build profiles (so a runner image with a
    new compiler starts a fresh cache), conanfile.py and conan.lock, every
    file under daemon/recipes/libuv (each relative path with its sha256, in
    sorted order, so a patch edit starts a fresh cache), and (for musl
    and mingw presets) the pinned toolchain hash, so a toolchain bump starts a fresh
    cache too. CI restores
    exact matches only: package ids ignore [conf] such as
    compiler_executables (except where a profile lists them in
    tools.info.package_id:confs, as the mingw ones do), so a cache filled
    under other profiles can satisfy `conan install` with binaries the
    current profiles would not produce.
    """
    conan = tool("conan")
    env = conan_env(preset)
    if is_musl_preset(preset) or is_mingw_preset(preset):
        ensure_conan_home(env)
    version = subprocess.run(
        [conan, "--version"], capture_output=True, text=True, check=True, env=env
    ).stdout
    profiles = subprocess.run(
        [conan, "profile", "show", *conan_profile_args(preset), "--format=json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
        env=env,
    ).stdout
    digest = hashlib.sha256()
    parts = [
        version,
        profiles,
        (ROOT / "daemon" / "conanfile.py").read_text(),
        CONAN_LOCKFILE.read_text(),
    ]
    if is_musl_preset(preset):
        parts.append(MUSL_TOOLCHAINS[musl_arch_for_preset(preset)].sha256)
    elif is_mingw_preset(preset):
        parts.append(MINGW_TOOLCHAIN.sha256)
    for part in parts:
        digest.update(part.encode())
    # Conan imports the recipe in place, leaving a (gitignored) __pycache__
    # that a fresh CI checkout lacks; hash only the committed sources.
    recipe_files = (
        p
        for p in LIBUV_RECIPE_DIR.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
    )
    for path in sorted(recipe_files):
        relpath = path.relative_to(LIBUV_RECIPE_DIR).as_posix()
        content = hashlib.sha256(path.read_bytes()).hexdigest()
        digest.update(f"{relpath}\0{content}\n".encode())
    host = json.loads(profiles)["host"]["settings"]
    fields = ("os", "compiler", "compiler.version", "build_type")
    print("-".join(["conan", *(host[f] for f in fields), digest.hexdigest()[:16]]))


def cmd_conan_cache_trim(preset: str) -> None:
    """Shrink the Conan package cache before CI saves it.

    Build, source and download folders are never reused, and the CMake tool
    package (about 200 MB) is only needed to build libuv from source, which a
    restored cache never does. Its recipe stays so the graph still resolves
    offline.
    """
    conan = tool("conan")
    env = conan_env(preset)
    run([conan, "cache", "clean"], env=env)
    run([conan, "remove", "cmake/*:*", "--confirm"], env=env)


# ---------------------------------------------------------------------------
# libuv patch series (daemon/recipes/libuv)
# ---------------------------------------------------------------------------
# Scratch git checkout of the upstream tarball, where the series is developed
# as ordinary commits. `import` rebuilds it from the recipe, `export` writes it
# back; the recipe directory stays the only source of truth.
LIBUV_PATCH_TREE = ROOT / "out" / "libuv-patches"
LIBUV_CHECK_TREE = ROOT / "out" / "libuv-check"
LIBUV_PRISTINE_TAG = "pristine"
LIBUV_PATCH_TYPE = "portability"
# Inside the scratch tree's .git: the digest of the series it was imported
# from (so export never overwrites a series it did not start from), followed
# by " incomplete" if the import's `git am` stopped.
LIBUV_SERIES_STAMP = "taz-libuv-series"
# A description is emitted plain only if it matches this and reads back as
# the same string (not `No`, `null` or `1.2`); anything else is emitted as a
# double-quoted (JSON-compatible) YAML scalar.
_YAML_PLAIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.,/()+-]*")


class LibuvRecipe(NamedTuple):
    version: str  # the recipe version, e.g. 1.51.0-taz.1
    upstream: str  # the libuv release it patches, e.g. 1.51.0
    url: str
    sha256: str
    patches: list[str]  # patch_file entries, in series order


def read_libuv_recipe() -> LibuvRecipe:
    data = yaml.safe_load((LIBUV_RECIPE_DIR / "conandata.yml").read_text())
    (version,) = data["sources"]
    source = data["sources"][version]
    entries = data["patches"][version]
    return LibuvRecipe(
        version,
        version.split("-", 1)[0],
        source["url"],
        source["sha256"],
        [entry["patch_file"] for entry in entries],
    )


def libuv_series_digest(recipe: LibuvRecipe) -> str:
    """Digest of the recipe's patch series: its version, patch list and the
    bytes of each listed patch."""
    digest = hashlib.sha256(f"{recipe.version}\n".encode())
    for name in recipe.patches:
        path = LIBUV_RECIPE_DIR / name
        if not path.is_file():
            sys.exit(f"error: conandata.yml lists {name}, which {path} lacks.")
        content = hashlib.sha256(path.read_bytes()).hexdigest()
        digest.update(f"{name}\0{content}\n".encode())
    return digest.hexdigest()


def _yaml_scalar(text: str) -> str:
    if _YAML_PLAIN.fullmatch(text) and yaml.safe_load(text) == text:
        return text
    return json.dumps(text)


def render_libuv_conandata(
    current: str, version: str, patches: Sequence[tuple[str, str]]
) -> str:
    """Return `current` with its `patches:` list replaced by `patches`.

    `patches` holds (patch_file, description) pairs. Everything above the
    `patches:` key (the sources) is kept byte for byte. Emitted by hand
    because PyYAML indents sequences differently from prettier, which gates
    this file.
    """
    head = current[: current.index("\npatches:\n") + 1]
    lines = ["patches:"]
    if patches:
        lines.append(f"  {version}:")
        for patch_file, description in patches:
            lines += [
                f"    - patch_file: {patch_file}",
                f"      patch_description: {_yaml_scalar(description)}",
                f"      patch_type: {LIBUV_PATCH_TYPE}",
            ]
    else:
        lines.append(f"  {version}: []")
    return head + "\n".join(lines) + "\n"


def libuv_git_env() -> dict[str, str]:
    """Environment for git in the scratch tree: fixed identity and dates, no
    user or system config (hooks, signing, autocrlf), so the pristine commit
    and the exported patches are the same on every host."""
    env = dict(os.environ)
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="TAZ libuv patches",
        GIT_AUTHOR_EMAIL="libuv-patches@taz.invalid",
        GIT_AUTHOR_DATE="2000-01-01T00:00:00Z",
        GIT_COMMITTER_NAME="TAZ libuv patches",
        GIT_COMMITTER_EMAIL="libuv-patches@taz.invalid",
        GIT_COMMITTER_DATE="2000-01-01T00:00:00Z",
    )
    return env


def _libuv_git(tree: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        [
            "git",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.autocrlf=false",
            *args,
        ],
        cwd=tree,
        env=libuv_git_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if check and result.returncode != 0:
        sys.exit(
            f"error: git {' '.join(args)} failed in {tree} "
            f"(exit {result.returncode}):\n{result.stdout}{result.stderr}"
        )
    return result.stdout


def _libuv_tarball(recipe: LibuvRecipe) -> Path:
    """Return the sha256-verified upstream tarball, downloading it if needed."""
    directory = cache_root() / "libuv"
    directory.mkdir(parents=True, exist_ok=True)
    cached = directory / f"{recipe.sha256}.tar.gz"
    if (
        cached.is_file()
        and hashlib.sha256(cached.read_bytes()).hexdigest() == recipe.sha256
    ):
        return cached
    cached.unlink(missing_ok=True)
    fd, part_name = tempfile.mkstemp(dir=directory, prefix="libuv.", suffix=".part")
    part = Path(part_name)
    try:
        print(f"downloading {recipe.url}")
        digest = hashlib.sha256()
        # recipe.url comes from the checked-in conandata.yml, never user input.
        with (
            os.fdopen(fd, "wb") as out,
            urllib.request.urlopen(recipe.url, timeout=60) as response,  # noqa: S310
        ):
            while chunk := response.read(1024 * 1024):
                out.write(chunk)
                digest.update(chunk)
        if digest.hexdigest() != recipe.sha256:
            sys.exit(
                f"error: libuv {recipe.upstream} checksum mismatch: expected "
                f"{recipe.sha256}, got {digest.hexdigest()}. Nothing extracted."
            )
        part.replace(cached)
    finally:
        part.unlink(missing_ok=True)
    return cached


def _libuv_format_patches(tree: Path, out_dir: Path) -> list[Path]:
    """`git format-patch` the commits past the pristine tag into `out_dir`.

    Flags that keep the output host-independent: `--zero-commit` (no commit
    id in the From line), `--no-signature` (no git version trailer),
    `--full-index` (blob ids are not abbreviated to a repo-dependent length),
    `--no-renames` (patch_ng does not apply rename headers).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    names = _libuv_git(
        tree,
        "format-patch",
        "--zero-commit",
        "--no-signature",
        "--full-index",
        "--no-renames",
        "--no-numbered",
        "--output-directory",
        str(out_dir),
        f"{LIBUV_PRISTINE_TAG}..HEAD",
    )
    return [Path(line) for line in names.splitlines() if line]


def _libuv_unexported(tree: Path, patch_dir: Path) -> bool:
    """True if the tree holds changes that the recipe's patches do not."""
    if _libuv_git(tree, "status", "--porcelain"):
        return True
    scratch = Path(tempfile.mkdtemp(dir=cache_root(), prefix="libuv-export."))
    try:
        _libuv_format_patches(tree, scratch)
        fresh = {p.name: p.read_bytes() for p in scratch.glob("*.patch")}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    kept = {p.name: p.read_bytes() for p in patch_dir.glob("*.patch")}
    return fresh != kept


def _rmtree_writable(directory: Path) -> None:
    def clear(
        function: Callable[[str], object], path: str, _exc: BaseException
    ) -> None:
        os.chmod(
            path, 0o700
        )  # git objects are read-only; Windows refuses to delete them
        function(path)

    shutil.rmtree(directory, onexc=clear)


def _libuv_am_in_progress(tree: Path) -> bool:
    return (tree / ".git" / "rebase-apply").exists()


def _libuv_write_stamp(tree: Path, series: str, *, complete: bool) -> None:
    text = series if complete else f"{series} incomplete"
    (tree / ".git" / LIBUV_SERIES_STAMP).write_text(text + "\n", newline="\n")


def _libuv_read_stamp(tree: Path) -> tuple[str | None, bool]:
    """(series digest, whether the import applied it all) of the tree."""
    stamp = tree / ".git" / LIBUV_SERIES_STAMP
    if not stamp.is_file():
        return None, False
    series, _, state = stamp.read_text().strip().partition(" ")
    return series, state != "incomplete"


def _libuv_series_subjects(tree: Path) -> list[str]:
    """Subjects of the commits past the pristine tag, in order. Refuses a
    commit that `git format-patch` cannot turn into a patch that applies."""
    log = _libuv_git(
        tree, "log", "--reverse", "--format=%H %P%x00%s", f"{LIBUV_PRISTINE_TAG}..HEAD"
    )
    subjects: list[str] = []
    # Split on newlines only: str.splitlines() also breaks at characters
    # (U+2028, \x1c...) that a subject may contain.
    for line in filter(None, log.split("\n")):
        ids, _, subject = line.partition("\0")
        commit, *parents = ids.split()
        what = f"{commit[:12]} ({subject})"
        if len(parents) != 1:
            sys.exit(f"error: {what} is a merge; the series must be linear.")
        numstat = _libuv_git(
            tree, "diff-tree", "--no-commit-id", "--numstat", "-r", commit
        ).split("\n")
        stats = [stat.split("\t", 2) for stat in numstat if stat]
        if not stats:
            sys.exit(f"error: {what} changes nothing; drop it from the series.")
        for added, deleted, path in stats:
            if added == "-":
                sys.exit(f"error: {what} changes the binary file {path}.")
            if added == deleted == "0":
                sys.exit(
                    f"error: {what} changes {path} without changing a line (a "
                    "mode change or an empty file), which Conan's patch() "
                    "cannot apply."
                )
        subjects.append(subject)
    return subjects


def _libuv_import(recipe: LibuvRecipe, tree: Path, *, force: bool) -> None:
    patch_dir = LIBUV_RECIPE_DIR / "patches"
    series = libuv_series_digest(recipe)  # before the old tree is gone
    if tree.exists():
        if not force and _libuv_am_in_progress(tree):
            sys.exit(
                f"error: a `git am` of the series is in progress in {tree}. Finish "
                "it and run `just libuv-patches export`, or `--force` to start over."
            )
        if (
            not force
            and (tree / ".git").exists()
            and _libuv_unexported(tree, patch_dir)
        ):
            sys.exit(
                f"error: {tree} has changes that are not in {patch_dir}. Run "
                "`just libuv-patches export` to keep them or `--force` to discard them."
            )
        _rmtree_writable(tree)
    tarball = _libuv_tarball(recipe)
    tree.parent.mkdir(parents=True, exist_ok=True)
    # Not tempfile.mkdtemp: on Windows its directory gets an owner-only ACL
    # with an OWNER RIGHTS entry, which the renamed tree would keep. That
    # entry takes away the owner's implicit right to rewrite an ACL, so after
    # libuv's fs_stat_no_permission denies Everyone, its `icacls /reset`
    # fails and the fixture stays behind.
    tmp = tree.parent / f"extract.{secrets.token_hex(8)}"
    tmp.mkdir()
    try:
        with tarfile.open(tarball) as tar:
            tar.extractall(tmp, filter="data")
        entries = list(tmp.iterdir())
        if len(entries) != 1 or not entries[0].is_dir():
            sys.exit(f"error: {tarball} does not have a single top-level directory")
        entries[0].rename(tree)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    _libuv_git(tree, "init", "--quiet")
    _libuv_git(tree, "add", "--all", "--force")
    _libuv_git(
        tree,
        "commit",
        "--quiet",
        "--no-gpg-sign",
        "-m",
        f"libuv v{recipe.upstream} (pristine)",
    )
    _libuv_git(tree, "tag", LIBUV_PRISTINE_TAG)
    _libuv_write_stamp(tree, series, complete=True)
    if recipe.patches:
        files = [str(LIBUV_RECIPE_DIR / name) for name in recipe.patches]
        applied = subprocess.run(
            ["git", "-c", f"core.hooksPath={os.devnull}", "am", "--quiet", *files],
            cwd=tree,
            env=libuv_git_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        if applied.returncode != 0:
            # Left in progress: resolving a conflict (e.g. after a libuv bump)
            # is the point, and an aborted tree would export an empty series.
            _libuv_write_stamp(tree, series, complete=False)
            sys.exit(
                f"error: git am stopped:\n{applied.stdout}{applied.stderr}\n"
                f"Resolve it in {tree} (`git am --show-current-patch=diff`), "
                "`git am --continue` (or `--skip` to drop that patch), then "
                "`just libuv-patches export`."
            )
    print(f"{tree} ready ({len(recipe.patches)} patches applied)")


def _libuv_export(recipe: LibuvRecipe, tree: Path, *, force: bool) -> None:
    if not (tree / ".git").exists():
        sys.exit(
            f"error: {tree} does not exist. Run `just libuv-patches` (import) first."
        )
    if _libuv_am_in_progress(tree):
        sys.exit(
            f"error: a `git am` is in progress in {tree}. Finish it "
            "(`git am --continue` or `--skip`) before exporting."
        )
    if _libuv_git(tree, "status", "--porcelain"):
        sys.exit(
            f"error: {tree} has uncommitted changes. Commit them before exporting."
        )
    imported, complete = _libuv_read_stamp(tree)
    if not force and imported != libuv_series_digest(recipe):
        sys.exit(
            f"error: {LIBUV_RECIPE_DIR} no longer holds the series {tree} was "
            "imported from (it changed since, e.g. by a checkout or pull), so "
            "exporting would overwrite it. Re-import with `just libuv-patches "
            "--force` (drops this tree's commits) or overwrite with "
            "`just libuv-patches export --force`."
        )
    pristine = _libuv_git(tree, "rev-parse", f"{LIBUV_PRISTINE_TAG}^{{commit}}")
    if (
        not force
        and not complete
        and recipe.patches
        and _libuv_git(tree, "rev-parse", "HEAD") == pristine
    ):
        sys.exit(
            f"error: the import's `git am` stopped and {tree} holds none of the "
            "series (was it aborted?), so exporting would delete every patch. "
            "Re-import with `just libuv-patches --force`, or drop the series "
            "with `just libuv-patches export --force`."
        )
    subjects = _libuv_series_subjects(tree)
    patch_dir = LIBUV_RECIPE_DIR / "patches"
    patch_dir.mkdir(exist_ok=True)
    previous = {p.name for p in patch_dir.glob("*.patch")}
    scratch = Path(tempfile.mkdtemp(dir=cache_root(), prefix="libuv-export."))
    try:
        written = _libuv_format_patches(tree, scratch)
        entries = [
            (f"patches/{patch.name}", subject)
            for patch, subject in zip(written, subjects, strict=True)
        ]
        for stale in patch_dir.glob("*.patch"):
            stale.unlink()
        for patch in written:
            shutil.copyfile(patch, patch_dir / patch.name)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    conandata = LIBUV_RECIPE_DIR / "conandata.yml"
    conandata.write_text(
        render_libuv_conandata(conandata.read_text(), recipe.version, entries),
        newline="\n",
    )
    _libuv_write_stamp(tree, libuv_series_digest(read_libuv_recipe()), complete=True)
    removed = sorted(previous - {patch.name for patch in written})
    print(f"exported {len(entries)} patches to {patch_dir}")
    if removed:
        print(f"removed {', '.join(removed)}")


# The only macros a patch may test, and only in the forms below, so that the
# series can be proven byte-identical to upstream with both undefined.
_TAZ_MACRO = r"TAZ_(?:LEGACY_FALLBACKS|FORCE_LEGACY)"
_TAZ_MACRO_RE = re.compile(rf"\b{_TAZ_MACRO}\b")
# One trailing comment; a /* */ one may not contain "*/", so nothing can hide
# between two comments (`/* a */ || 1 /* b */`).
_TAZ_COMMENT = r"\s*(?:/\*(?:(?!\*/).)*\*/|//.*)?\s*"
_TAZ_GUARD_RE = re.compile(
    rf"\s*#\s*(?:if\s+({_TAZ_MACRO})|ifdef\s+({_TAZ_MACRO})"
    rf"|if\s+defined\s*\(\s*({_TAZ_MACRO})\s*\)){_TAZ_COMMENT}"
)
_CPP_DIRECTIVE_RE = re.compile(r"\s*#\s*(ifdef|ifndef|if|elif|else|endif)\b")
_TAZ_LEGACY = "TAZ_LEGACY_FALLBACKS"


class _GuardFrame(NamedTuple):
    macro: str | None  # the TAZ macro this frame tests, None for any other #if
    line: int
    in_true: list[bool]  # one cell: still in the (dropped) true branch?
    has_else: list[bool]


def _scan_c_line(line: str, state: str) -> str:
    """The lexical state after `line`, given the state before it: "code",
    "block" (inside a /* */ comment) or "line" (a // comment that a trailing
    backslash continues). String and character literals are skipped."""
    if state == "line":
        return "line" if line.endswith("\\") else "code"
    i, n = 0, len(line)
    while i < n:
        if state == "block":
            end = line.find("*/", i)
            if end < 0:
                return "block"
            state, i = "code", end + 2
        elif line[i] in "\"'":
            quote, i = line[i], i + 1
            while i < n and line[i] != quote:
                i += 2 if line[i] == "\\" else 1
            i += 1
        elif line.startswith("//", i):
            return "line" if line.endswith("\\") else "code"
        elif line.startswith("/*", i):
            state, i = "block", i + 2
        else:
            i += 1
    return state


def _resolve_taz_guards(text: str) -> tuple[str, int]:
    out: list[str] = []
    stack: list[_GuardFrame] = []
    regions = 0
    lexical = "code"  # where the previous line left off (see _scan_c_line)
    continued = False  # the previous line ended in a backslash
    for number, line in enumerate(re.findall(r"[^\n]*\n|[^\n]+", text), start=1):
        body = line.rstrip("\r\n")
        # The compiler sees a directive only on a line that starts in code:
        # not inside a comment, and not a backslash continuation it joins.
        starts = lexical == "code" and not continued
        guard = _TAZ_GUARD_RE.fullmatch(body) if starts else None
        directive = _CPP_DIRECTIVE_RE.match(body) if starts else None
        kind = directive.group(1) if directive else ""
        lexical = _scan_c_line(body, lexical)
        continued = body.endswith("\\")
        if guard:
            macro = next(g for g in guard.groups() if g)
            dropped = any(f.macro and f.in_true[0] for f in stack)
            if macro == _TAZ_LEGACY and any(f.macro for f in stack):
                raise ValueError(f"line {number}: {macro} guard nested in a TAZ guard")
            if macro != _TAZ_LEGACY and not any(
                f.macro == _TAZ_LEGACY and f.in_true[0] for f in stack
            ):
                raise ValueError(
                    f"line {number}: {macro} must be nested inside the true branch "
                    f"of a {_TAZ_LEGACY} guard"
                )
            if not dropped:
                regions += 1
            stack.append(_GuardFrame(macro, number, [True], [False]))
            continue
        if kind in ("if", "ifdef", "ifndef"):
            if _TAZ_MACRO_RE.search(body):
                raise ValueError(
                    f"line {number}: unsupported TAZ guard: {body.strip()}"
                )
            stack.append(_GuardFrame(None, number, [False], [False]))
        elif kind in ("elif", "else", "endif"):
            if not stack:
                raise ValueError(f"line {number}: #{kind} without #if")
            top = stack[-1]
            if kind == "elif" and (top.macro or _TAZ_MACRO_RE.search(body)):
                raise ValueError(f"line {number}: #elif of or testing a TAZ macro")
            if kind == "else":
                if top.has_else[0]:
                    raise ValueError(f"line {number}: second #else")
                top.has_else[0] = True
                if top.macro:
                    top.in_true[0] = False
                    continue
            elif kind == "endif":
                stack.pop()
                if top.macro:
                    continue
        elif _TAZ_MACRO_RE.search(body):
            raise ValueError(
                f"line {number}: TAZ macro outside a guard: {body.strip()}"
            )
        if not any(f.macro and f.in_true[0] for f in stack):
            out.append(line)
    if stack:
        raise ValueError(f"line {stack[-1].line}: unterminated #if")
    return "".join(out), regions


def resolve_taz_guards(text: str) -> str:
    """`text` with TAZ_LEGACY_FALLBACKS and TAZ_FORCE_LEGACY undefined.

    Only whole `#if X`, `#ifdef X` and `#if defined(X)` guards (optional
    `#else`) are understood; any other use of the macros raises ValueError
    naming the line.
    """
    return _resolve_taz_guards(text)[0]


def _libuv_show(tree: Path, rev: str, path: str) -> str:
    """A file at `rev` as latin-1 text (lossless for any bytes, no newline mangling)."""
    result = subprocess.run(
        ["git", "-c", "core.autocrlf=false", "show", f"{rev}:{path}"],
        cwd=tree,
        env=libuv_git_env(),
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        sys.exit(f"error: git show {rev}:{path} failed: {result.stderr.decode()}")
    return result.stdout.decode("latin-1")


def _libuv_check(tree: Path, patches: int) -> None:
    """Fail unless the series in `tree` equals upstream with the TAZ macros
    undefined."""
    if not (tree / ".git").exists():
        sys.exit(
            f"error: {tree} does not exist. Run `just libuv-patches` (import) first."
        )
    if _libuv_am_in_progress(tree):
        sys.exit(
            f"error: a `git am` is in progress in {tree}. Finish it "
            "(`git am --continue` or `--skip`) before checking."
        )
    if _libuv_git(tree, "status", "--porcelain"):
        sys.exit(f"error: {tree} has uncommitted changes. Commit them before checking.")
    entries = _libuv_git(
        tree, "diff", "--name-status", "-z", "--no-renames", LIBUV_PRISTINE_TAG, "HEAD"
    ).split("\0")[:-1]
    changed = list(zip(entries[::2], entries[1::2], strict=True))
    bad = [path for status, path in changed if status != "M"]
    if bad:
        sys.exit(
            "error: the series adds, deletes or renames files "
            f"({', '.join(bad)}); a new file cannot be guarded, so only "
            "modifications are allowed."
        )
    regions = 0
    for _, path in changed:
        try:
            resolved, found = _resolve_taz_guards(_libuv_show(tree, "HEAD", path))
        except ValueError as error:
            sys.exit(f"error: {path}: {error}")
        regions += found
        want = _libuv_show(tree, LIBUV_PRISTINE_TAG, path)
        if resolved != want:
            got_lines, want_lines = resolved.split("\n"), want.split("\n")
            first = next(
                (
                    i
                    for i, (a, b) in enumerate(zip(got_lines, want_lines, strict=False))
                    if a != b
                ),
                min(len(got_lines), len(want_lines)),
            )
            sys.exit(
                f"error: {path}: with TAZ_LEGACY_FALLBACKS and TAZ_FORCE_LEGACY "
                f"undefined it differs from upstream at line {first + 1}; upstream "
                "lines must move into an #else branch, not be edited in place."
            )
    print(
        f"neutral: {patches} patches, {len(changed)} files resolve to upstream "
        f"byte for byte ({regions} guard regions)"
    )


def cmd_libuv_patches(mode: str, *, force: bool) -> None:
    """Develop the libuv patch series in a scratch git tree (see AGENTS.md)."""
    recipe = read_libuv_recipe()
    tree = LIBUV_PATCH_TREE / f"libuv-{recipe.upstream}"
    if mode == "export":
        _libuv_export(recipe, tree, force=force)
    elif mode == "check":
        # The recipe's series applied afresh, never whatever the scratch tree
        # holds (a reset, stale or not yet exported tree would prove nothing).
        check_tree = LIBUV_CHECK_TREE / f"libuv-{recipe.upstream}"
        _libuv_import(recipe, check_tree, force=True)
        _libuv_check(check_tree, len(recipe.patches))
    else:
        _libuv_import(recipe, tree, force=force)


# ---------------------------------------------------------------------------
# libuv's own test suite (just libuv-test)
# ---------------------------------------------------------------------------
# Build the recipe's series the way the recipe does (fresh unpack + apply, the
# recipe's own preprocessor definitions) and run libuv's uv_run_tests_a. Not a
# Conan test(): the Windows variants need the VM and a log-file-only output
# policy.
#
# With --preset the suite is a mingw preset's: cross-built on Linux with that
# preset's toolchain into daemon/build/<preset>/libuv-test/<variant>/, then run
# on Windows from the copied runner, which builds nothing there.
LIBUV_TEST_TREE = ROOT / "out" / "libuv-test"
# Tests allowed to fail per (platform.system(), toolchain, variant), each with
# a one-line reason, and only after a rerun confirmed the failure. A "*" variant
# applies to every variant of that platform and toolchain. The toolchain is
# "native" for a run without --preset (the host's own compiler: MSVC on
# Windows, cc on Linux) and "mingw-<arch>" for a cross-built runner, so that
# an entry for one build cannot hide a failure of another.
#
# The forced build NULLs every pointer that has a fallback, so these run the
# degraded path on purpose; the legacy variant never gets such a list. The
# MSVC and mingw runners fail the same tests (the same patches null the same
# pointers, and both keep libuv's asserts on); fs_symlink_dir skips.
_WINDOWS_FORCED_ACCEPTED = frozenset(
    {
        # ReOpenFile is absent: uv_fs_fchmod returns ENOSYS (src/win/fs.c)
        "fs_chmod",
        "fs_fchmod_archive_readonly",
        # CreateSymbolicLinkW is absent: uv_fs_symlink returns ENOTSUP
        # (src/win/fs.c), on which fs_symlink_dir skips
        "fs_file_loop",
        "fs_fstat_st_dev",
        "fs_lutime",
        "fs_readdir_symlink",
        "fs_symlink_dir",
        # GetFinalPathNameByHandleW is absent: uv_fs_realpath returns ENOSYS
        # (src/win/fs.c); fs_symlink_junction makes its junction, then fails there
        "fs_realpath",
        "fs_symlink_junction",
        # ConvertInterfaceIndexToLuid is absent: uv_if_indextoname returns
        # ENOSYS (src/win/getaddrinfo.c)
        "ip6_addr_link_local",
        # CancelSynchronousIo is absent: the blocking read of an anonymous
        # pipe cannot be interrupted, so closing the pipe waits for its
        # writer, which the test closes only afterwards (it times out)
        "pipe_getsockname_blocking",
        # GetCurrentProcessorNumber is absent: uv_thread_getcpu returns ENOTSUP
        # (src/win/thread.c)
        "thread_affinity",
        # SetFileCompletionNotificationModes is absent: the UDP send
        # completes through the port instead of inline, the receive of
        # the same datagram completes first, and the test closes the
        # handle in both callbacks (handle.c:71, `assert(0)` on a closing
        # handle); it fails the same way with only that function missing
        "udp_open",
    }
)
LIBUV_TEST_ACCEPTED: dict[tuple[str, str, str], frozenset[str]] = {
    # The patches touch only src/win, so on Linux every variant is upstream.
    ("Linux", "native", "*"): frozenset(
        {
            # hosts without multicast loopback never deliver (timeout, alone)
            "udp_multicast_join",
            "udp_multicast_join6",
        }
    ),
    ("Windows", "native", "forced"): _WINDOWS_FORCED_ACCEPTED,
    ("Windows", "mingw-i686", "forced"): _WINDOWS_FORCED_ACCEPTED,
    ("Windows", "mingw-x86_64", "forced"): _WINDOWS_FORCED_ACCEPTED,
}
_TAP_RE = re.compile(r"^(ok|not ok) \d+ - (\S+)(.*)$", re.MULTILINE)
# A single test's own budget comes from libuv; this only stops a hung runner.
LIBUV_TEST_RUN_TIMEOUT = 600
# Extra C flags for a mingw runner. clang makes this an error by default, and
# upstream's test-tcp-rst.c passes an int* as uv_fileno's HANDLE* (in a
# callback the test never reaches on Windows). It stays a warning, as under
# MSVC; it changes no generated code.
LIBUV_CROSS_TEST_CFLAGS = ("-Wno-error=incompatible-pointer-types",)
# CMake's Release flags for clang without its -DNDEBUG (see _libuv_test_build).
LIBUV_CROSS_TEST_RELEASE_FLAGS = "-O3"
# uv_run_tests_a's exit status for a skipped test (TEST_SKIP in test/task.h).
LIBUV_TEST_SKIP_STATUS = 7


def libuv_recipe_defines() -> dict[str, dict[str, str]]:
    """The recipe's TAZ_DEFINES literal: the preprocessor definitions each
    option adds to libuv's own build."""
    recipe = LIBUV_RECIPE_DIR / "conanfile.py"
    for node in ast.parse(recipe.read_text()).body:
        if isinstance(node, ast.AnnAssign):
            targets: list[ast.expr] = [node.target]
        elif isinstance(node, ast.Assign):
            targets = node.targets
        else:
            continue
        named = any(isinstance(t, ast.Name) and t.id == "TAZ_DEFINES" for t in targets)
        if not named or node.value is None:
            continue
        defines = ast.literal_eval(node.value)
        if isinstance(defines, dict) and all(
            isinstance(option, str)
            and isinstance(values, dict)
            and all(isinstance(v, str) for v in [*values, *values.values()])
            for option, values in defines.items()
        ):
            return defines
        break
    sys.exit(f"error: {recipe} has no TAZ_DEFINES dict of str -> dict[str, str]")


def libuv_test_variants() -> dict[str, dict[str, str]]:
    """Each libuv-test variant's preprocessor definitions, from the recipe:
    stock has none, legacy is legacy_fallbacks, forced adds force_legacy."""
    defines = libuv_recipe_defines()
    legacy = dict(defines["legacy_fallbacks"])
    return {
        "stock": {},
        "legacy": legacy,
        "forced": {**legacy, **defines["force_legacy"]},
    }


def parse_libuv_tap(text: str) -> dict[str, str]:
    """TAP lines of uv_run_tests_a as {test name: "pass" | "fail" | "skip"}."""
    results: dict[str, str] = {}
    for status, name, rest in _TAP_RE.findall(text):
        if status == "not ok":
            results[name] = "fail"
        else:
            results[name] = "skip" if re.search(r"#\s*SKIP", rest, re.I) else "pass"
    return results


def libuv_test_result(name: str, status: int, output: str) -> str:
    """One `uv_run_tests_a NAME` run as "pass", "skip" or "fail". Its TAP line
    and its exit status must agree; anything else (a crash, a timeout, no
    TAP line) is a failure."""
    tap = parse_libuv_tap(output).get(name)
    if tap == "pass" and status == 0:
        return "pass"
    if tap == "skip" and status == LIBUV_TEST_SKIP_STATUS:
        return "skip"
    return "fail"


def libuv_test_verdict(
    results: dict[str, str],
    accepted: frozenset[str],
    baseline: dict[str, str] | None = None,
) -> tuple[list[str], list[str]]:
    """(failures, regressions) for one run; tests in `accepted` are exempt.

    A failure is a test that failed twice; one that failed once and passed
    on its rerun ("flaky") unless the baseline was flaky on it too; and one
    that the baseline passed but this run skipped or lacks. Regressions are
    the failures that passed in the baseline.
    """
    base = baseline or {}
    failures: list[str] = []
    for name in sorted(set(results) | set(base)):
        result = results.get(name, "missing")
        if name in accepted:
            continue
        if (
            result == "fail"
            or (result == "flaky" and base.get(name) != "flaky")
            or (result in ("skip", "missing") and base.get(name) == "pass")
        ):
            failures.append(name)
    regressions = [n for n in failures if base.get(n) == "pass"]
    return failures, regressions


def libuv_test_extras(
    results: dict[str, str], baseline: dict[str, str] | None
) -> list[str]:
    """Tests this run has that the baseline lacks (the TAZ-only ones, compiled
    in under legacy_fallbacks); reported, not judged: a failing one already
    fails in `libuv_test_verdict`."""
    if baseline is None:
        return []
    return sorted(set(results) - set(baseline))


def _libuv_test_log(log: Path, cmd: Sequence[str | Path], cwd: Path) -> int:
    """Run `cmd` appending its stdout+stderr to `log`; return the exit status."""
    with log.open("ab") as handle:
        handle.write(f"$ {' '.join(str(c) for c in cmd)}\n".encode())
        handle.flush()
        return subprocess.run(
            [str(c) for c in cmd],
            cwd=cwd,
            stdout=handle,
            stderr=subprocess.STDOUT,
            check=False,
        ).returncode


def _libuv_test_capture(
    log: Path, cmd: Sequence[str | Path], cwd: Path
) -> tuple[int, str]:
    """Run `cmd`, append its stdout+stderr to `log`, return (status, output).
    A run past LIBUV_TEST_RUN_TIMEOUT has status -1.

    The output goes to a file, not a pipe: the runner's test processes inherit
    their handles, so one that outlives the runner would hold a pipe open and
    the read would never end.
    """
    words = [str(c) for c in cmd]
    fd, name = tempfile.mkstemp(dir=log.parent, prefix="capture.", suffix=".out")
    capture = Path(name)
    with os.fdopen(fd, "wb") as handle:
        try:
            status = subprocess.run(
                words,
                cwd=cwd,
                stdout=handle,
                stderr=subprocess.STDOUT,
                check=False,
                timeout=LIBUV_TEST_RUN_TIMEOUT,
            ).returncode
        except subprocess.TimeoutExpired:
            status = -1
    output = capture.read_bytes().decode(errors="replace")
    if status == -1:
        output += "\n# timed out\n"
    with contextlib.suppress(OSError):  # a leaked test process may still hold it
        capture.unlink()
    with log.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"$ {' '.join(words)}\n{output}")
    return status, output


def _libuv_test_reap(runner: Path) -> list[int]:
    """Kill whatever still runs `runner` and return the pids. A test's helpers
    are the runner binary itself, and one left behind would keep its port and
    its files in the tree for the next test."""
    target = os.path.normcase(str(runner.resolve()))
    leftovers = [
        proc
        for proc in psutil.process_iter(["exe"])
        if proc.pid != os.getpid()
        and proc.info["exe"]
        and os.path.normcase(proc.info["exe"]) == target
    ]
    for proc in leftovers:
        with contextlib.suppress(psutil.NoSuchProcess):
            proc.kill()
    psutil.wait_procs(leftovers, timeout=10)
    return [proc.pid for proc in leftovers]


def _libuv_test_dirty(src: Path) -> str:
    return _libuv_git(
        src, "status", "--porcelain", "--ignored", "--untracked-files=all"
    )


def _libuv_test_make_writable(src: Path) -> None:
    """Let the owner delete everything under `src` (write on files, rwx on
    directories), skipping links, whose targets may lie outside it."""
    pending = [p for p in src.iterdir() if p.name != ".git"]
    while pending:
        path = pending.pop()
        if path.is_symlink() or path.is_junction():
            continue
        is_dir = path.is_dir()
        try:
            path.chmod(path.stat().st_mode | (0o700 if is_dir else 0o200))
        except OSError:
            continue
        if is_dir:
            pending.extend(path.iterdir())


def _libuv_test_clean(src: Path) -> None:
    """Return `src` to the applied series before each test. A test that dies
    half way leaves read-only files, links and directories behind, and the
    next test that opens the same fixture name then fails with EPERM. `git
    clean` removes links without following them."""
    if not (src / ".git").is_dir():
        # Without its own .git, git would act on the enclosing TAZ checkout.
        sys.exit(f"error: {src} is not the unpacked libuv tree")
    _libuv_git(src, "clean", "-ffdxq", check=False)  # also empty directories
    if not _libuv_test_dirty(src):
        return
    _libuv_git(src, "reset", "-q", "--hard", check=False)
    _libuv_git(src, "clean", "-ffdxq", check=False)
    if _libuv_test_dirty(src):
        if IS_WINDOWS:
            # A test killed between denying access to its fixture and
            # putting the ACL back (fs_stat_no_permission,
            # fs_open_readonly_acl) leaves a file nobody may change; its
            # owner may still reset the ACL to the inherited one.
            subprocess.run(
                ["icacls", str(src), "/reset", "/T", "/C", "/Q"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        _libuv_test_make_writable(src)
        _libuv_git(src, "clean", "-ffdxq", check=False)
        _libuv_git(src, "reset", "-q", "--hard", check=False)
    if left := _libuv_test_dirty(src):
        sys.exit(f"error: cannot clean {src} between tests:\n{left}")


def _libuv_test_phase(
    variant_dir: Path, name: str, cmd: Sequence[str | Path], cwd: Path
) -> None:
    log = variant_dir / f"{name}.log"
    print(f"libuv-test: {name} ...", flush=True)
    if _libuv_test_log(log, cmd, cwd) != 0:
        sys.exit(f"error: libuv-test {name} failed; see {log}")


def _libuv_test_names(runner: Path, src: Path, log: Path) -> list[str]:
    """The suite's test names, from `uv_run_tests_a --list` (one per line,
    optionally followed by its helpers in parentheses)."""
    status, output = _libuv_test_capture(log, [runner, "--list"], src)
    names = [line.split()[0] for line in output.splitlines() if line.strip()]
    if status != 0 or not names:
        sys.exit(f"error: `uv_run_tests_a --list` failed or listed nothing; see {log}")
    return names


def _libuv_test_one(runner: Path, name: str, src: Path, log: Path) -> str:
    _libuv_test_clean(src)
    status, output = _libuv_test_capture(log, [runner, name], src)
    if leaked := _libuv_test_reap(runner):
        with log.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(f"# killed what {name} left running: {leaked}\n")
    return libuv_test_result(name, status, output)


def libuv_cross_dir(preset: str, variant: str) -> Path:
    """Where a mingw preset's libuv runner is built, and copied to on Windows."""
    return ROOT / "daemon" / "build" / preset / "libuv-test" / variant


def _libuv_test_preset_problem(
    preset: str, variant: str, *, build_only: bool, baseline: Path | None
) -> str | None:
    """Why `libuv-test --preset` cannot do what was asked here, or None."""
    if not is_mingw_preset(preset):
        names = ", ".join(f"mingw-{arch}-release" for arch in MINGW_ARCHES)
        return f"error: libuv-test --preset takes a mingw preset ({names})"
    on_windows = f"`{win_test_prebuilt_command(preset)}`"
    if IS_WINDOWS:
        if build_only:
            return "error: the mingw runners are cross-built on Linux, not here"
        runner = libuv_cross_dir(preset, variant) / "build" / "uv_run_tests_a.exe"
        if not runner.is_file():
            return (
                f"error: {runner} not found; cross-build it on Linux, then copy "
                f"it with {on_windows}"
            )
        # A runner an earlier copy left here would be judged against HEAD's
        # series.
        if why := _runner_stamp_problem(preset, variant):
            return f"error: {why} on Linux, then copy it with {on_windows}"
        return None
    if why := mingw_host_error():
        return why
    if baseline is not None:
        return (
            "error: --baseline judges a run, and the mingw runner runs on "
            f"Windows: {on_windows}"
        )
    toolchain = ROOT / "daemon" / "build" / preset / "conan" / "conan_toolchain.cmake"
    if not toolchain.is_file():
        return f"error: {toolchain} not found; run `just build {preset}` first"
    # The runner is compiled with the tree's toolchain file, which only a
    # build of these sources has brought up to date (a profile edit, say).
    stamp = build_tree_dir(preset) / BUILD_SOURCE_FILE
    built = stamp.read_text().strip() if stamp.is_file() else None
    if built != build_source():
        return (
            f"error: daemon/build/{preset} is not a build of the current "
            f"sources, so its toolchain file may be stale; run `just build "
            f"{preset}` first"
        )
    return None


def _libuv_test_build(
    variant_dir: Path, variant: str, preset: str | None, jobs: int | None
) -> None:
    """Configure and build the unpacked series in `variant_dir`."""
    defines = libuv_test_variants()[variant]
    words = [] if preset is None else list(LIBUV_CROSS_TEST_CFLAGS)
    flags = " ".join([*words, *(f"-D{k}={v}" for k, v in defines.items())])
    # BUILD_TESTING is what libuv's CMake needs for LIBUV_BUILD_TESTS (which
    # also wants the default shared lib); uv_run_tests_a links the static uv_a.
    configure: list[str | Path] = [
        tool("cmake"), "-S", "src", "-B", "build", "-G", "Ninja",
        "-DBUILD_TESTING=ON", "-DLIBUV_BUILD_TESTS=ON",
        "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON",
    ]  # fmt: skip
    if preset is None:
        ensure_msvc_env()
        configure.append("-DCMAKE_BUILD_TYPE=Debug")
    else:
        # Conan renders the preset's profile (compilers, C and linker flags)
        # into this file, so libuv is compiled like the shipped one, but for
        # NDEBUG: libuv's own asserts stay on, as in the MSVC runner's Debug
        # build (they catch a misuse the release build lets pass silently).
        # The build type is not part of the file.
        conan = ROOT / "daemon" / "build" / preset / "conan"
        configure.append(f"-DCMAKE_TOOLCHAIN_FILE={conan / 'conan_toolchain.cmake'}")
        configure.append("-DCMAKE_BUILD_TYPE=Release")
        configure.append(f"-DCMAKE_C_FLAGS_RELEASE={LIBUV_CROSS_TEST_RELEASE_FLAGS}")
    if flags:
        # _INIT keeps the platform defaults (/W3 /DWIN32 ...) that a plain
        # CMAKE_C_FLAGS would replace; the toolchain file appends to it.
        configure.append(f"-DCMAKE_C_FLAGS_INIT={flags}")
    # Read before the build, as `just build` does for tazd.
    source = build_source() if preset is not None else None
    _libuv_test_phase(variant_dir, "configure", configure, variant_dir)
    build_cmd: list[str | Path] = [tool("cmake"), "--build", "build"]
    if preset is not None:
        # The rest of the tree (the shared lib and its runner) is never run.
        build_cmd += ["--target", "uv_run_tests_a"]
    if jobs:
        build_cmd += ["--parallel", str(jobs)]
    _libuv_test_phase(variant_dir, "build", build_cmd, variant_dir)
    if source is not None:
        stamp = variant_dir / "build" / BUILD_SOURCE_FILE
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(source_after_build(source) + "\n")


def cmd_libuv_test(
    variant: str,
    *,
    build_only: bool,
    baseline: Path | None,
    jobs: int | None,
    preset: str | None = None,
) -> None:
    """Build libuv with the variant's definitions and run its own test suite,
    one test at a time from a clean tree. With a mingw `preset`, only build on
    Linux, and only run (the copied runner) on Windows."""
    if preset is not None and (
        why := _libuv_test_preset_problem(
            preset, variant, build_only=build_only, baseline=baseline
        )
    ):
        sys.exit(why)
    recipe = read_libuv_recipe()
    base: dict[str, str] | None = None
    if baseline is not None:
        if not baseline.is_file():
            sys.exit(
                f"error: baseline {baseline} not found; run the stock variant first"
            )
        base = json.loads(baseline.read_text())
    prebuilt = preset is not None and IS_WINDOWS
    if preset is None:
        toolchain = "native"
        variant_dir = LIBUV_TEST_TREE / variant
        build = variant_dir / "build"
        runner = build / ("uv_run_tests_a.exe" if IS_WINDOWS else "uv_run_tests_a")
    else:
        toolchain = f"mingw-{mingw_arch_for_preset(preset)}"
        cross_dir = libuv_cross_dir(preset, variant)
        variant_dir = LIBUV_TEST_TREE / preset / variant if prebuilt else cross_dir
        build = cross_dir / "build"
        runner = build / "uv_run_tests_a.exe"
    src = variant_dir / "src"
    _libuv_test_reap(runner)  # left by an interrupted run, holding build and src
    if not prebuilt:
        shutil.rmtree(build, ignore_errors=True)
    variant_dir.mkdir(parents=True, exist_ok=True)
    for log in variant_dir.glob("*.log"):
        log.unlink()
    (variant_dir / "results.json").unlink(missing_ok=True)
    print(f"libuv-test: unpack and apply the series ({len(recipe.patches)} patches)")
    _libuv_import(recipe, src, force=True)
    if not prebuilt:
        _libuv_test_build(variant_dir, variant, preset, jobs)
        if preset is not None and not IS_WINDOWS:
            print(
                f"libuv-test {variant}: built {runner}; it runs on Windows: "
                f"`{win_test_prebuilt_command(preset)}`; "
                f"logs: {variant_dir}"
            )
            return
        if build_only:
            print(f"libuv-test {variant}: built; logs: {variant_dir}")
            return
    run_log = variant_dir / "run.log"
    # One process per test, each from a clean tree, so a test that dies
    # cannot leave fixtures that fail the ones after it. libuv's add_test runs
    # the suite from the source directory (fixtures, relative paths).
    names = _libuv_test_names(runner, src, run_log)
    print(f"libuv-test: run {len(names)} tests one by one ...", flush=True)
    results: dict[str, str] = {}
    for name in names:
        result = _libuv_test_one(runner, name, src, run_log)
        if result == "fail" and _libuv_test_one(runner, name, src, run_log) != "fail":
            result = "flaky"
        results[name] = result
    _libuv_test_clean(src)
    (variant_dir / "results.json").write_text(
        json.dumps(results, indent=2, sort_keys=True) + "\n", newline="\n"
    )
    system = platform.system()
    accepted = LIBUV_TEST_ACCEPTED.get(
        (system, toolchain, variant), frozenset()
    ) | LIBUV_TEST_ACCEPTED.get((system, toolchain, "*"), frozenset())
    failures, regressions = libuv_test_verdict(results, accepted, base)
    count = {r: sum(v == r for v in results.values()) for r in ("pass", "skip", "fail")}
    flaky = sorted(n for n, r in results.items() if r == "flaky")
    hit = sum(r in ("fail", "flaky") and n in accepted for n, r in results.items())
    note = ", ".join(regressions) if regressions else "none"
    segment = ""
    if base is not None:
        extras = libuv_test_extras(results, base)
        listed = f"{len(extras)} ({', '.join(extras)})" if extras else "none"
        segment = f"; not in baseline: {listed}"
    print(
        f"libuv-test {variant}: {count['pass']} passed, {count['fail']} failed, "
        f"{len(flaky)} flaky, {count['skip']} skipped ({hit} accepted); "
        f"regressions vs baseline: {note}{segment}; logs: {variant_dir}"
    )
    if flaky:
        print(f"flaky (failed once, passed on rerun): {', '.join(flaky)}")
    if passing := sorted(n for n in accepted if results.get(n) == "pass"):
        print(f"accepted but passed: {', '.join(passing)}")
    if failures:
        sys.exit(f"error: failing tests: {', '.join(failures)}")


# ---------------------------------------------------------------------------
# libuv static lib: post-XP and post-2000 imports (just libuv-imports)
# ---------------------------------------------------------------------------
# Every post-XP function, and every one Windows 2000 lacks, that the legacy libs
# must not import: the ones the patches look up at runtime, the sync functions
# their compile-time fallbacks replace, and the K32 names that PSAPI_VERSION=1
# maps to psapi.dll's XP-era exports.
LIBUV_LEGACY_IMPORTS: frozenset[str] = frozenset(
    {
        "GetTickCount64",
        "GetSystemTimePreciseAsFileTime",
        "GetCurrentProcessorNumber",
        "SystemFunction036",
        "RegGetValueW",
        "CompareStringOrdinal",
        "ConvertInterfaceIndexToLuid",
        "ConvertInterfaceLuidToNameW",
        "GetFinalPathNameByHandleW",
        "ReOpenFile",
        "CreateSymbolicLinkW",
        "GetFileInformationByHandleEx",
        "SetFileInformationByHandle",
        "SHGetKnownFolderPath",
        "GetNamedPipeClientProcessId",
        "GetNamedPipeServerProcessId",
        "CancelSynchronousIo",
        "NeedCurrentDirectoryForExePathW",
        "GetQueuedCompletionStatusEx",
        "CancelIoEx",
        "SetFileCompletionNotificationModes",
        "InitializeSRWLock",
        "AcquireSRWLockShared",
        "TryAcquireSRWLockShared",
        "ReleaseSRWLockShared",
        "AcquireSRWLockExclusive",
        "TryAcquireSRWLockExclusive",
        "ReleaseSRWLockExclusive",
        "InitializeConditionVariable",
        "WakeConditionVariable",
        "WakeAllConditionVariable",
        "SleepConditionVariableCS",
        "InitOnceExecuteOnce",
        "K32GetProcessMemoryInfo",
        "K32GetModuleBaseNameW",
        # msvcrt.dll: XP's does not export it.
        "_snwprintf_s",
        # Windows 2000 does not export these.
        "GetNativeSystemInfo",
        "GetProcessId",
        # Looked up in system32's dbghelp.dll and iphlpapi.dll at run time.
        "MiniDumpWriteDump",
        "SymGetOptions",
        "SymSetOptions",
        "GetAdaptersAddresses",
    }
)
# The SRW-lock, condition-variable and InitOnce functions. The legacy fallbacks
# replace them at compile time, so the legacy and forced libs must not contain
# these names at all, as an import or as a GetProcAddress string.
LIBUV_LEGACY_SYNC_NAMES: frozenset[str] = frozenset(
    {
        "InitializeSRWLock",
        "AcquireSRWLockShared",
        "TryAcquireSRWLockShared",
        "ReleaseSRWLockShared",
        "AcquireSRWLockExclusive",
        "TryAcquireSRWLockExclusive",
        "ReleaseSRWLockExclusive",
        "InitializeConditionVariable",
        "WakeConditionVariable",
        "WakeAllConditionVariable",
        "SleepConditionVariableCS",
        "InitOnceExecuteOnce",
    }
)
# What the stock lib must still import: proof that legacy_fallbacks=False is
# upstream libuv, which imports the native primitives directly.
LIBUV_STOCK_MUST_IMPORT: frozenset[str] = frozenset(
    {
        "AcquireSRWLockExclusive",
        "GetQueuedCompletionStatusEx",
        "GetTickCount64",
        "InitializeConditionVariable",
        "InitOnceExecuteOnce",
        "_snwprintf_s",
    }
)
# Imports every libuv build has; their absence means the dump is not of a
# libuv static lib (or its format changed), so nothing else can be judged.
LIBUV_ALWAYS_IMPORTED: frozenset[str] = frozenset({"CloseHandle", "CreateFileW"})
# `dumpbin /symbols` rows for undefined externals: "... UNDEF ... | name".
_UNDEF_RE = re.compile(r"^\s*\S+\s+[0-9A-Fa-f]{8}\s+UNDEF\s.*\|\s*(.+?)\s*$", re.M)


# COFF `Machine` values of the arches libuv.lib is built for.
_COFF_MACHINES = {0x014C: "i686", 0x8664: "x86_64"}


def libuv_lib_machine(data: bytes) -> str:
    """The arch (`i686` or `x86_64`) of a static lib's first COFF object.

    An archive is `!<arch>\\n` and then members, each a 60-byte header (name in
    bytes 0-16, decimal size in bytes 48-58) before a body padded to an even
    length. The linker members `/` and `//` (and `/<...>/` tables) are not
    objects; `/123` is an object whose long name lives in `//`. A body that
    starts with machine 0 is an import record or an extended header, so the
    next member is tried.
    """
    magic = b"!<arch>\n"
    if not data.startswith(magic):
        sys.exit("error: not a static lib (no archive magic)")
    offset = len(magic)
    while offset + 60 <= len(data):
        name = data[offset : offset + 16].rstrip()
        size = int(data[offset + 48 : offset + 58])
        body = data[offset + 60 : offset + 60 + size]
        offset += 60 + size + size % 2
        if name in (b"/", b"//") or name.startswith(b"/<"):
            continue
        machine = int.from_bytes(body[:2], "little")
        if machine == 0:
            continue
        if arch := _COFF_MACHINES.get(machine):
            return arch
        sys.exit(f"error: static lib object has machine {machine:#x}, not x86/x64")
    sys.exit("error: static lib has no object member to read the machine from")


# CRT calls the UCRT headers define inline, keyed by the function each one
# leaves undefined in an MSVC object. The call's own name is defined there, so
# it never shows up as undefined.
_UCRT_INLINED = {"__stdio_common_vsnwprintf_s": "_snwprintf_s"}


def libuv_lib_undefined(text: str, arch: str) -> set[str]:
    """Bare names of the undefined externals in `dumpbin /symbols` output.

    `__imp_` (the import-table slot) is stripped, then on i686 the C decoration
    (one leading `_`, a stdcall `@N`): `__imp__Foo@8` (i686) and `__imp_Foo`
    (x86_64) both come out as `Foo`. x64 names are not decorated, so a leading
    `_` there is part of the name (`_snwprintf_s`). A name in `_UCRT_INLINED`
    also counts as the call that was inlined into it.
    """
    names = {_bare_symbol(raw, arch) for raw in _UNDEF_RE.findall(text)}
    return names | {call for crt, call in _UCRT_INLINED.items() if crt in names}


def _bare_symbol(symbol: str, arch: str) -> str:
    """A COFF symbol without `__imp_` and, on i686, the C name decoration."""
    name = symbol.removeprefix("__imp_")
    if arch == "i686":
        name = re.sub(r"@\d+$", "", name.removeprefix("_"))
    return name


def libuv_lib_names(data: bytes, names: Iterable[str]) -> set[str]:
    """The names whose ASCII bytes occur anywhere in a static lib's bytes.

    This is a substring scan, so an import symbol, a GetProcAddress string and
    a debug string all count, and a longer name that contains one of `names`
    counts as that name too (TryAcquireSRWLockShared contains
    AcquireSRWLockShared). It is meant to be strict: a hit is a reason to look,
    not proof of an import.
    """
    return {name for name in names if name.encode("ascii") in data}


def judge_libuv_imports(
    variant: str, undefined: set[str], named: Iterable[str] = ()
) -> list[str]:
    """Errors for one variant's undefined names; empty when the lib passes.

    `named` holds the sync names found anywhere in the lib's bytes. stock must
    still import the modern-lane functions and name every sync function:
    upstream libuv calls them all, so if the scan misses one in stock, the
    scan is what is broken. legacy and forced must reference none of the
    post-XP inventory directly and name none of the sync functions.
    """
    if missing := sorted(LIBUV_ALWAYS_IMPORTED - undefined):
        return [f"no import of {', '.join(missing)}: not a libuv static lib's dump"]
    if variant == "stock":
        errors = [
            f"stock lib does not import {name}"
            for name in sorted(LIBUV_STOCK_MUST_IMPORT - undefined)
        ]
        errors += [
            f"byte scan finds no {name} in the stock lib"
            for name in sorted(LIBUV_LEGACY_SYNC_NAMES - set(named))
        ]
        return errors
    errors = [
        f"{variant} lib still imports {name}"
        for name in sorted(undefined & LIBUV_LEGACY_IMPORTS)
    ]
    errors += [
        f"{variant} lib still names {name}"
        for name in sorted(set(named) & LIBUV_LEGACY_SYNC_NAMES)
    ]
    return errors


def libuv_nm_imports(text: str, arch: str) -> set[str]:
    """Bare names of the undefined symbols in `llvm-nm -u` output of a mingw
    libuv.a, like `libuv_lib_undefined` for dumpbin.

    Every `U` row counts, not only the `__imp_` ones: mingw-w64 declares some
    APIs (psapi, netioapi, ntsecapi, shlobj) without dllimport, so a call to
    one is a plain `_Name@N` (i686) or `Name` (x86_64) reference. `__imp_` is
    stripped, then on i686 the C decoration (one leading `_`, a stdcall
    `@N`): `__imp__Foo@8` and `_Foo@8` (i686) and `__imp_Foo` and `Foo`
    (x86_64) all come out as `Foo`, and `__imp___snwprintf_s` (i686) and
    `__imp__snwprintf_s` (x86_64) as `_snwprintf_s`.
    """
    names: set[str] = set()
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 2 or parts[0] != "U":
            continue  # an archive member's `name.obj:` header or a blank line
        names.add(_bare_symbol(parts[1], arch))
    return names


def libuv_a_for_preset(preset: str) -> Path:
    """The Conan-built libuv.a a mingw preset links, from its generated data."""
    conan_dir = ROOT / "daemon" / "build" / preset / "conan"
    found = sorted(conan_dir.glob("libuv-release-*-data.cmake"))
    if not found:
        sys.exit(f"error: no libuv data in {conan_dir}; run `just deps {preset}` first")
    m = re.search(r'libuv_PACKAGE_FOLDER_RELEASE\s+"([^"]+)"', found[0].read_text())
    if m is None:
        sys.exit(f"error: libuv_PACKAGE_FOLDER_RELEASE not found in {found[0]}")
    lib = Path(m.group(1)) / "lib" / "libuv.a"
    if not lib.is_file():
        sys.exit(f"error: {lib} not found; run `just deps {preset}` first")
    return lib


def cmd_libuv_imports(variant: str) -> None:
    """Check a libuv static lib: dumpbin on Windows, llvm-nm for a mingw preset."""
    if is_mingw_preset(variant):
        if why := mingw_host_error():
            sys.exit(why)
        lib = libuv_a_for_preset(variant)
        nm = ensure_mingw_toolchain() / "bin" / "llvm-nm"
        dump = subprocess.run(
            [str(nm), "-u", str(lib)],
            capture_output=True,
            text=True,
            errors="replace",
            check=True,
        ).stdout
        undefined = libuv_nm_imports(dump, mingw_arch_for_preset(variant))
        kind = "legacy"
    else:
        if not IS_WINDOWS:
            sys.exit(
                "error: libuv-imports runs on Windows (just win libuv-imports ...); "
                "on Linux it takes a mingw preset"
            )
        if variant not in LIBUV_TEST_VARIANT_NAMES:
            sys.exit(
                f"error: unknown variant {variant!r} "
                f"(expected one of {list(LIBUV_TEST_VARIANT_NAMES)})"
            )
        lib = LIBUV_TEST_TREE / variant / "build" / "libuv.lib"
        if not lib.is_file():
            sys.exit(
                f"error: {lib} not found; run "
                f"`just libuv-test {variant} --build-only` first"
            )
        ensure_msvc_env()  # dumpbin ships with MSVC
        dump = subprocess.run(
            [tool("dumpbin"), "/symbols", str(lib)],
            capture_output=True,
            text=True,
            errors="replace",
            check=True,
        ).stdout
        undefined = libuv_lib_undefined(dump, libuv_lib_machine(lib.read_bytes()))
        kind = variant
    seen = sorted(undefined & LIBUV_LEGACY_IMPORTS)
    print(f"libuv-imports {variant}: inventory imports present: {seen or 'none'}")
    named = libuv_lib_names(lib.read_bytes(), LIBUV_LEGACY_SYNC_NAMES)
    print(f"libuv-imports {variant}: sync names present: {sorted(named) or 'none'}")
    errors = judge_libuv_imports(kind, undefined, named)
    if errors:
        sys.exit("error: " + "; ".join(errors))
    print(f"libuv-imports {variant}: pass ({lib})")


def _ctest_test_dir_name(args: Sequence[str]) -> str:
    """Last path component of ctest's `--test-dir` (either spelling), or ''."""
    for i, arg in enumerate(args):
        if arg == "--test-dir" and i + 1 < len(args):
            return Path(args[i + 1]).name
        if arg.startswith("--test-dir="):
            return Path(arg.split("=", 1)[1]).name
    return ""


def win_test_prebuilt_command(preset: str) -> str:
    return f"just win --with-build {preset} test-prebuilt {preset}"


def _cross_build_refusal(preset: str) -> str:
    return (
        f"error: {preset} is a Windows cross-build: its tests cannot run on "
        f"Linux. Run its suites on Windows: {win_test_prebuilt_command(preset)}"
    )


def cmd_test_c_guard(preset: str) -> None:
    """Runs before `just test-c` builds anything, so that a preset whose tests
    cannot run here is refused without spending the build."""
    if not IS_WINDOWS and is_mingw_preset(preset):
        sys.exit(_cross_build_refusal(preset))


def cmd_passthrough(program: str, args: Sequence[str]) -> None:
    """Run cmake/ctest with the MSVC environment loaded on Windows.

    ctest needs it too: MSVC's AddressSanitizer runtime is a DLL that lives in
    the MSVC bin directory, which only vcvarsall puts on PATH.
    """
    if program == "ctest" and not IS_WINDOWS:
        preset = _ctest_test_dir_name(args)
        if is_mingw_preset(preset):
            sys.exit(_cross_build_refusal(preset))
    ensure_msvc_env()
    run([tool(program), *args])


# ---------------------------------------------------------------------------
# proto
# ---------------------------------------------------------------------------
def cmd_proto(check: bool) -> None:
    protos = relative_protos()
    if not protos:
        sys.exit(f"error: no .proto files under {RPC_DIR / PROTO_PACKAGE_DIR}")

    (PY_OUT / PROTO_PACKAGE_DIR).mkdir(parents=True, exist_ok=True)
    (C_OUT / PROTO_PACKAGE_DIR).mkdir(parents=True, exist_ok=True)

    # Python: protoc from grpcio-tools, output mirrors the taz/v1 package.
    run(
        [
            sys.executable,
            "-m",
            "grpc_tools.protoc",
            f"-I{RPC_DIR}",
            f"--python_out={PY_OUT}",
            f"--pyi_out={PY_OUT}",
            *protos,
        ]
    )
    init_py = PY_OUT / PROTO_PACKAGE_DIR / "__init__.py"
    init_py.write_text(
        '"""Generated protobuf modules for TAZ protocol v1 (see rpc/)."""\n'
    )

    # C: nanopb generator from the submodule (same release as the runtime).
    if not NANOPB_GENERATOR.exists():
        sys.exit(
            f"error: {NANOPB_GENERATOR} missing. "
            "Run: git submodule update --init --recursive"
        )
    run(
        [
            sys.executable,
            NANOPB_GENERATOR,
            "--quiet",
            "--no-timestamp",
            f"-I{RPC_DIR}",
            f"-D{C_OUT}",
            *protos,
        ]
    )

    # Generators write CRLF on Windows; .gitattributes only applies on
    # checkout, so normalize here or git sees the files as modified.
    for root in GENERATED_PATHS:
        for path in root.rglob("*"):
            if path.suffix in {".py", ".pyi", ".c", ".h"}:
                data = path.read_bytes()
                if b"\r\n" in data:
                    path.write_bytes(data.replace(b"\r\n", b"\n"))

    if check:
        paths = [str(p.relative_to(ROOT)) for p in GENERATED_PATHS]
        dirty = run(
            ["git", "diff", "--quiet", "--exit-code", "--", *paths], check=False
        )
        untracked = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard", "--", *paths],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        if dirty or untracked:
            run(["git", "--no-pager", "status", "--short", "--", *paths], check=False)
            sys.exit(
                "error: generated code is out of date. Run `just proto` and commit."
            )
        print("generated code is up to date")


# ---------------------------------------------------------------------------
# C tooling
# ---------------------------------------------------------------------------
def cmd_clang_format(check: bool) -> None:
    sources = (
        files_under(DAEMON_C_DIRS, (".c", ".h"))
        + files_under(DAEMON_FUZZ_DIRS, (".c", ".h"))
        + files_under(DAEMON_CXX_DIRS, (".cpp", ".hpp", ".h"))
    )
    if not sources:
        print("clang-format: no sources")
        return
    args = ["--dry-run", "--Werror"] if check else ["-i"]
    run([tool("clang-format"), "--style=file", *args, *sources])


def cmd_clang_tidy(build_dir: Path) -> None:
    compile_db = build_dir / "compile_commands.json"
    if not compile_db.exists():
        sys.exit(f"error: {compile_db} not found. Run `just configure` first.")
    with compile_db.open() as fh:
        db_files = {Path(e["file"]) for e in json.load(fh)}
    all_sources = files_under(DAEMON_C_DIRS, (".c",)) + files_under(
        DAEMON_CXX_DIRS, (".cpp",)
    )
    # Skip files absent from the compile DB; platform-specific sources for
    # another OS (e.g. platform_win32.c on Linux) are not compiled here.
    sources = [s for s in all_sources if s in db_files]
    if not sources:
        print("clang-tidy: no sources")
        return
    clang_tidy = tool("clang-tidy")

    def one(src: Path) -> tuple[Path, int, str]:
        proc = subprocess.run(
            [clang_tidy, "-p", str(build_dir), "--quiet", str(src)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        return src, proc.returncode, proc.stdout + proc.stderr

    failed = False
    with ThreadPoolExecutor() as pool:
        for src, code, output in pool.map(one, sources):
            status = "ok" if code == 0 else "FAIL"
            print(f"clang-tidy: {src.relative_to(ROOT)} ... {status}")
            if output.strip():
                print(output)
            failed |= code != 0
    if failed:
        sys.exit(1)


def pinned_cppcheck_version() -> str:
    """The cppcheck version in mise.toml; Windows installs must match it."""
    with (ROOT / "mise.toml").open("rb") as f:
        version: str = tomllib.load(f)["tools"]["conda:cppcheck"]["version"]
    return version


def cmd_cppcheck() -> None:
    run(
        [
            tool("cppcheck"),
            "--std=c11",
            "--enable=warning,style,performance,portability",
            "--error-exitcode=1",
            "--inline-suppr",
            "--quiet",
            "--suppress=missingIncludeSystem",
            # Report only on first-party code; headers pulled in from these
            # trees are parsed for context but their findings are not ours.
            "--suppress=*:*/daemon/generated/*",
            "--suppress=*:*/daemon/third_party/*",
            f"-I{ROOT / 'daemon' / 'include'}",
            f"-I{C_OUT}",
            f"-I{ROOT / 'daemon' / 'third_party' / 'nanopb'}",
            *DAEMON_C_DIRS,
        ]
    )


def cmd_cmake_format(check: bool) -> None:
    args = ["--check"] if check else ["-i"]
    run([tool("cmake-format"), *args, *CMAKE_FILES])


def test_binary(build_dir: Path) -> Path:
    exe = build_dir / "tests" / ("taz_tests.exe" if IS_WINDOWS else "taz_tests")
    if not exe.exists():
        sys.exit(f"error: {exe} not found. Run `just build` first.")
    return exe


def cmd_valgrind(build_dir: Path) -> None:
    valgrind = shutil.which("valgrind")
    if valgrind is None:
        message = "valgrind not found on PATH (system package; see `just doctor`)"
        if IN_CI:
            sys.exit(f"error: {message}")
        print(f"warning: {message}; skipping")
        return
    if (build_dir / "CMakeCache.txt").exists() and "TAZ_SANITIZER:STRING=none" not in (
        build_dir / "CMakeCache.txt"
    ).read_text():
        sys.exit("error: run valgrind on a plain build, not a sanitizer build")
    run(
        [
            valgrind,
            "--tool=memcheck",
            "--error-exitcode=1",
            "--leak-check=full",
            "--show-leak-kinds=definite,indirect",
            "--errors-for-leak-kinds=definite,indirect",
            "--track-origins=yes",
            "--gen-suppressions=all",
            f"--suppressions={ROOT / 'daemon' / 'tests' / 'valgrind.supp'}",
            test_binary(build_dir),
        ]
    )


def cmd_valgrind_py(daemon: Path) -> None:
    valgrind = shutil.which("valgrind")
    if valgrind is None:
        message = "valgrind not found on PATH (system package; see `just doctor`)"
        if IN_CI:
            sys.exit(f"error: {message}")
        print(f"warning: {message}; skipping")
        return
    wrapper = shlex.join(
        [
            valgrind,
            "--tool=memcheck",
            "--error-exitcode=99",
            "--leak-check=full",
            "--show-leak-kinds=definite,indirect",
            "--errors-for-leak-kinds=definite,indirect",
            "--track-origins=yes",
            f"--suppressions={ROOT / 'daemon' / 'tests' / 'valgrind.supp'}",
            "--trace-children=yes",
            "--trace-children-skip=*python*",
            # A RESTART's execv starts the traced image's error count afresh,
            # so an error before the re-exec would never reach the exit code.
            "--exit-on-first-error=yes",
        ]
    )
    run(
        [tool("uv"), "run", "pytest", "-m", "valgrind", "tests/test_integration.py"],
        env={**os.environ, "TAZ_DAEMON": str(daemon), "TAZ_DAEMON_WRAPPER": wrapper},
    )


# ---------------------------------------------------------------------------
# SYSTEM test lane (Windows): pytest as SYSTEM through a one-shot scheduled task
# ---------------------------------------------------------------------------
SYSTEM_LANE_TASK = "taz-test-py-system"
SYSTEM_LANE_USER = "taz-runas"
SYSTEM_LANE_DIR = ROOT / "out" / "test-py-system"
SYSTEM_LANE_TIMEOUT = 900
# The Windows service the lane's rows install, and how long a leftover one may
# take to stop or to disappear.
SYSTEM_LANE_SERVICE = "tazd"
SYSTEM_LANE_SERVICE_WAIT = 60.0
_PASSWORD_CLASSES = (
    "abcdefghijklmnopqrstuvwxyz",
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "0123456789",
    "!#$%&()*+,-./:;<=>?@[]^_{|}~",
)


def random_password(length: int = 24) -> str:
    """A password with every character class, so any complexity policy accepts it."""
    pool = "".join(_PASSWORD_CLASSES)
    chars = [secrets.choice(c) for c in _PASSWORD_CLASSES]
    chars += [secrets.choice(pool) for _ in range(length - len(chars))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


# lmaccess.h user flags, plus the NetUser* statuses and values used here.
_USER_PRIV_USER = 1
_UF_SCRIPT = 0x0001
_UF_ACCOUNTDISABLE = 0x0002
_UF_LOCKOUT = 0x0010
_UF_PASSWD_CANT_CHANGE = 0x0040
_UF_DONT_EXPIRE_PASSWD = 0x10000
_UF_PASSWORD_EXPIRED = 0x800000
_NERR_USER_NOT_FOUND = 2221
_USER_FLAGS_LEVEL = 1008
_USER_ACCT_EXPIRES_LEVEL = 1017
_TIMEQ_FOREVER = 0xFFFFFFFF
USERS_GROUP_SID = "S-1-5-32-545"  # BUILTIN\Users


def system_lane_user_flags(flags: int) -> int:
    """The test account's flags, repaired: enabled, unlocked, and a password
    that never expires and that the account cannot change."""
    flags &= ~(_UF_ACCOUNTDISABLE | _UF_LOCKOUT | _UF_PASSWORD_EXPIRED)
    return flags | _UF_SCRIPT | _UF_PASSWD_CANT_CHANGE | _UF_DONT_EXPIRE_PASSWD


def batch_quote(value: str) -> str:
    """value as one quoted token on a batch-file line (`%` doubled)."""
    if any(c in value for c in '"\r\n'):
        raise ValueError(f"cannot carry {value!r} on a batch-file line")
    return '"' + value.replace("%", "%%") + '"'


# schtasks /TR takes the wrapper as a bare path (nested quotes do not survive
# the VM's PowerShell shell), so the path must need no quoting at all.
_TASK_PATH_UNSAFE = frozenset(' "&|<>^%!')


def system_lane_path_problem(path: PurePath) -> str | None:
    """Why path cannot be a scheduled task's /TR command, or None if it can."""
    bad = sorted(set(str(path)) & _TASK_PATH_UNSAFE)
    return f"contains {' '.join(repr(c) for c in bad)}" if bad else None


def system_lane_pytest_command(
    out_dir: PurePath, pytest_args: Sequence[str]
) -> list[str]:
    """What the launcher runs after `python`: the system rows, with junit."""
    tmp = out_dir / "tmp"
    return [
        "-m",
        "pytest",
        "-m",
        "system",
        "-rA",
        "-p",
        "no:cacheprovider",
        f"--basetemp={tmp / 'pytest'}",
        f"--junit-xml={out_dir / 'junit.xml'}",
        "tests\\test_integration.py",
        *pytest_args,
    ]


def system_lane_env(*, daemon: PurePath, out_dir: PurePath, ci: bool) -> dict[str, str]:
    """The environment the lane's pytest runs with, on top of SYSTEM's own."""
    tmp = str(out_dir / "tmp")
    env = {
        "TAZ_DAEMON": str(daemon),
        "TAZ_TEST_USER": SYSTEM_LANE_USER,
        "TEMP": tmp,
        "TMP": tmp,
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    if ci:
        env["CI"] = "1"
    return env


def system_lane_launcher(
    *,
    root: PurePath,
    pid_file: PurePath,
    env: dict[str, str],
    command: Sequence[str],
) -> str:
    """The Python script the task runs: it records its pid, so a stuck or
    abandoned run can be killed as a process tree, then runs `command` with
    its own interpreter. Values are Python literals, so no shell quoting."""
    lines = [
        "# Generated by tools/dev.py test-py-system; run as SYSTEM by its task.",
        "import os",
        "import subprocess",
        "import sys",
        "",
        f"os.chdir({str(root)!r})",
        f"os.environ.update({env!r})",
        f"with open({str(pid_file)!r}, 'w', encoding='ascii') as f:",
        "    f.write(str(os.getpid()))",
        f"sys.exit(subprocess.call([sys.executable, *{list(command)!r}]))",
    ]
    return "\n".join(lines) + "\n"


def system_lane_wrapper(
    *, python: PurePath, launcher: PurePath, out_dir: PurePath
) -> str:
    """The batch file the scheduled task runs; `exit.txt` is written last."""
    log, exit_file = out_dir / "log.txt", out_dir / "exit.txt"
    lines = [
        "@echo off",
        f"{batch_quote(str(python))} -u -B {batch_quote(str(launcher))}"
        f" > {batch_quote(str(log))} 2>&1",
        # The space keeps a one-digit code from reading as a `1>` redirect.
        f"echo %ERRORLEVEL% > {batch_quote(str(exit_file))}",
    ]
    return "\r\n".join(lines) + "\r\n"


def skipped_rows(junit_xml: str) -> list[str]:
    """Names of the test cases a junit report marks skipped (any suite nesting)."""
    root = ElementTree.fromstring(junit_xml)  # noqa: S314 - our own pytest output
    return [
        f"{case.get('classname', '')}::{case.get('name', '')}"
        for case in root.iter("testcase")
        if case.find("skipped") is not None
    ]


def is_lane_process(image: str, created: float, pid_written: float) -> bool:
    """Whether a live process is the launcher that wrote pid.txt: a python.exe
    started before pid.txt was written (a reused pid would be younger)."""
    return (
        PureWindowsPath(image).name.lower() == "python.exe"
        and created <= pid_written + 1.0
    )


def split_system_lane_args(argv: Sequence[str]) -> tuple[Path | None, int, list[str]]:
    """test-py-system's own leading options (--daemon, --timeout); everything
    from the first other argument (or after `--`) goes to pytest verbatim."""
    daemon: Path | None = None
    timeout = SYSTEM_LANE_TIMEOUT
    rest = list(argv)
    while rest:
        name, eq, value = rest[0].partition("=")
        if name not in ("--daemon", "--timeout"):
            break
        if eq:
            rest = rest[1:]
        elif len(rest) >= 2:
            value, rest = rest[1], rest[2:]
        else:
            sys.exit(f"error: {name} needs a value")
        if name == "--daemon":
            daemon = Path(value)
        elif value.isdigit():
            timeout = int(value)
        else:
            sys.exit(f"error: --timeout needs a whole number of seconds: {value!r}")
    if rest[:1] == ["--"]:
        rest = rest[1:]
    return daemon, timeout, rest


class LogFollower:
    """Relays a file another process is still writing, chunk by chunk."""

    def __init__(self, path: Path, out: TextIO) -> None:
        self.path = path
        self.out = out
        self.offset = 0
        self.decoder = io.IncrementalNewlineDecoder(
            codecs.getincrementaldecoder("utf-8")(errors="replace"), translate=True
        )

    def pump(self, *, final: bool = False) -> None:
        try:
            with self.path.open("rb") as f:
                f.seek(self.offset)
                data = f.read()
        except OSError:
            data = b""
        self.offset += len(data)
        text = self.decoder.decode(data, final=final)
        if text:
            self.out.write(text)
            self.out.flush()


# Seconds for a started task to write pid.txt, and from the launcher's exit
# to cmd writing exit.txt.
SYSTEM_LANE_START_GRACE = 20
SYSTEM_LANE_EXIT_GRACE = 10


def read_lane_exit(exit_file: Path, wait: float = 10.0) -> int:
    """exit.txt can be seen empty or locked while cmd writes it; retry briefly."""
    deadline = time.monotonic() + wait
    while True:
        try:
            return int(exit_file.read_text().strip())
        except (OSError, ValueError):
            if time.monotonic() > deadline:
                sys.exit(f"error: cannot read a SYSTEM lane exit code from {exit_file}")
            time.sleep(0.2)


def read_lane_pid(pid_file: Path) -> int | None:
    """The launcher's pid, or None until pid.txt holds a whole one."""
    try:
        return int(pid_file.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


def _schtasks(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["schtasks", *args], capture_output=True, text=True, check=False
    )


def _user_info_1() -> type[ctypes.Structure]:
    """USER_INFO_1 (lmaccess.h). Built when called: wintypes only has
    Windows' sizes on Windows."""

    class UserInfo1(ctypes.Structure):
        _fields_ = (
            ("name", wintypes.LPWSTR),
            ("password", wintypes.LPWSTR),
            ("password_age", wintypes.DWORD),
            ("priv", wintypes.DWORD),
            ("home_dir", wintypes.LPWSTR),
            ("comment", wintypes.LPWSTR),
            ("flags", wintypes.DWORD),
            ("script_path", wintypes.LPWSTR),
        )

    return UserInfo1


def _net_user_add(name: str, password: str) -> tuple[int, int]:
    """NetUserAdd at level 1: (NET_API_STATUS, parm_err), (0, 0) on success."""
    if sys.platform != "win32":
        raise OSError("NetUserAdd is Windows-only")
    flags = system_lane_user_flags(0)
    info = _user_info_1()(name, password, 0, _USER_PRIV_USER, None, None, flags, None)
    parm_err = wintypes.DWORD(0)
    status = ctypes.WinDLL("netapi32").NetUserAdd(
        None, 1, ctypes.byref(info), ctypes.byref(parm_err)
    )
    return int(status), int(parm_err.value)


def _net_user_flags(name: str) -> tuple[int, int | None]:
    """NetUserGetInfo at level 1: (NET_API_STATUS, the account's flags)."""
    if sys.platform != "win32":
        raise OSError("NetUserGetInfo is Windows-only")
    netapi32 = ctypes.WinDLL("netapi32")
    buf = ctypes.c_void_p()
    status = int(netapi32.NetUserGetInfo(None, name, 1, ctypes.byref(buf)))
    if status != 0:
        return status, None
    try:
        info = ctypes.cast(buf, ctypes.POINTER(_user_info_1())).contents
        return 0, int(info.flags)
    finally:
        netapi32.NetApiBufferFree(buf)


def _net_user_set_dword(name: str, level: int, value: int) -> int:
    """NetUserSetInfo at a one-DWORD level (flags, acct_expires): the status."""
    if sys.platform != "win32":
        raise OSError("NetUserSetInfo is Windows-only")
    data = wintypes.DWORD(value)
    parm_err = wintypes.DWORD(0)
    return int(
        ctypes.WinDLL("netapi32").NetUserSetInfo(
            None, name, level, ctypes.byref(data), ctypes.byref(parm_err)
        )
    )


_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5
_STILL_ACTIVE = 259


def _process_query(pid: int) -> tuple[bool, tuple[str, float] | None]:
    """(alive, (image path, creation time as Unix time) when readable)."""
    if sys.platform != "win32":
        raise OSError("process queries here are Windows-only")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    raw = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not raw:
        # Access denied still means a process with that pid exists.
        return ctypes.get_last_error() == _ERROR_ACCESS_DENIED, None
    handle = wintypes.HANDLE(raw)
    try:
        code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True, None
        if code.value != _STILL_ACTIVE:
            return False, None
        size = wintypes.DWORD(32768)
        image = ctypes.create_unicode_buffer(size.value)
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel32.QueryFullProcessImageNameW(
            handle, 0, image, ctypes.byref(size)
        ) or not kernel32.GetProcessTimes(handle, *map(ctypes.byref, times)):
            return True, None
        ticks = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        return True, (image.value, ticks / 10_000_000 - 11_644_473_600)
    finally:
        kernel32.CloseHandle(handle)


def _kill_lane_tree(pid_file: Path) -> None:
    """taskkill /T the launcher pid_file names, if it still runs (as SYSTEM,
    with pytest, tazd and their children under it)."""
    pid = read_lane_pid(pid_file)
    try:
        written = pid_file.stat().st_mtime
    except OSError:
        return
    if pid is None:
        return
    _, identity = _process_query(pid)
    if identity is None or not is_lane_process(*identity, written):
        return
    print(f"killing the SYSTEM lane's process tree (pid {pid})", flush=True)
    subprocess.run(
        ["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, check=False
    )


def _join_users_group() -> None:
    # `net user /add` joins Users and NetUserAdd does not. By SID, since the
    # group's name is localized; "already a member" counts as success.
    script = (
        f"Add-LocalGroupMember -SID {USERS_GROUP_SID} -Member {SYSTEM_LANE_USER}"
        " -ErrorAction SilentlyContinue -ErrorVariable failed; "
        "$failed = @($failed | Where-Object { "
        "$_.CategoryInfo.Reason -ne 'MemberExistsException' -and "
        "$_.FullyQualifiedErrorId -notlike 'MemberExists*' }); "
        "if ($failed) { $failed; exit 1 }"
    )
    run(["powershell", "-NoProfile", "-Command", script])


def _ensure_system_lane_user() -> None:
    """Create the test account if missing, else repair it, so a disabled,
    locked or expired leftover never fails the lane."""
    user = SYSTEM_LANE_USER
    status, flags = _net_user_flags(user)
    if status == _NERR_USER_NOT_FOUND:
        # Created in-process, so the password is never on a command line, a
        # pipe or a console (a password piped to `net user *` fails on a CI
        # runner), and never printed.
        print(f"creating local account {user}", flush=True)
        status, parm_err = _net_user_add(user, random_password())
        if status != 0:
            sys.exit(
                f"error: cannot create {user}: NetUserAdd returned "
                f"{status} (parm_err {parm_err})"
            )
    elif status != 0 or flags is None:
        sys.exit(f"error: cannot read {user}: NetUserGetInfo returned {status}")
    elif (repaired := system_lane_user_flags(flags)) != flags:
        print(f"repairing local account {user} (flags {flags:#x} -> {repaired:#x})")
        status = _net_user_set_dword(user, _USER_FLAGS_LEVEL, repaired)
        if status != 0:
            sys.exit(f"error: cannot repair {user}: NetUserSetInfo returned {status}")
    status = _net_user_set_dword(user, _USER_ACCT_EXPIRES_LEVEL, _TIMEQ_FOREVER)
    if status != 0:
        sys.exit(
            f"error: cannot clear {user}'s expiry: NetUserSetInfo returned {status}"
        )
    _join_users_group()


def _wait_for_lane(
    follower: LogFollower, pid_file: Path, exit_file: Path, timeout: int
) -> None:
    """Relay the log until exit.txt appears; exit with an error if the task
    never starts, its launcher dies without one, or `timeout` runs out."""
    started = time.monotonic()
    pid: int | None = None
    dead_since: float | None = None
    while not exit_file.exists():
        follower.pump()
        now = time.monotonic()
        if now - started > timeout:
            sys.exit(f"error: SYSTEM lane timed out after {timeout}s")
        if pid is None:
            pid = read_lane_pid(pid_file)
            if pid is None and now - started > SYSTEM_LANE_START_GRACE:
                sys.exit("error: SYSTEM lane task did not start (no pid.txt)")
        elif not _process_query(pid)[0]:
            if dead_since is None:
                dead_since = now
            elif now - dead_since > SYSTEM_LANE_EXIT_GRACE:
                sys.exit("error: SYSTEM lane launcher exited without an exit code")
        time.sleep(1)


def _sc(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sc.exe", *args], capture_output=True, text=True, check=False
    )


def service_binary_in_checkout(binary_path: str, root: PurePath) -> bool:
    """Whether a service's command line runs an executable under ``root``."""
    if binary_path.startswith('"'):
        exe = binary_path[1:].partition('"')[0]
    else:
        exe = binary_path.partition(" ")[0]
    if not exe:
        return False
    # Windows paths compare without regard to case; ".." is resolved first.
    return PureWindowsPath(ntpath.normpath(exe)).is_relative_to(
        PureWindowsPath(str(root))
    )


def _wait_for_service(done: Callable[[subprocess.CompletedProcess[str]], bool]) -> bool:
    """Query the lane's service until ``done`` accepts the answer."""
    deadline = time.monotonic() + SYSTEM_LANE_SERVICE_WAIT
    while not done(_sc("query", SYSTEM_LANE_SERVICE)):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def remove_leftover_service(root: PurePath) -> None:
    """Delete a ``tazd`` service an aborted run left, only if it runs a binary
    of this checkout; any other one belongs to somebody and stays."""
    # 1060: there is no such service. The number is sc.exe's buffer size.
    config = _sc("qc", SYSTEM_LANE_SERVICE, "8192")
    if config.returncode == 1060:
        return
    if config.returncode != 0:
        sys.exit(f"error: sc qc {SYSTEM_LANE_SERVICE} failed: {config.stdout.strip()}")
    match = re.search(r"BINARY_PATH_NAME\s*:\s*(.*)", config.stdout)
    binary_path = match.group(1).strip() if match else ""
    if not service_binary_in_checkout(binary_path, root):
        print(
            f"a {SYSTEM_LANE_SERVICE} service from outside this checkout is"
            f" installed and stays; its rows will fail: {binary_path}",
            flush=True,
        )
        return
    # A stop is refused when the service is not running; the state is what counts.
    _sc("stop", SYSTEM_LANE_SERVICE)
    _wait_for_service(
        lambda r: (
            r.returncode != 0 or re.search(r"STATE\s*:\s*1\b", r.stdout) is not None
        )
    )
    _sc("delete", SYSTEM_LANE_SERVICE)
    if not _wait_for_service(lambda r: r.returncode == 1060):
        sys.exit(f"error: the leftover {SYSTEM_LANE_SERVICE} service still exists")
    print(f"removed the leftover {SYSTEM_LANE_SERVICE} service: {binary_path}")


def cmd_remove_leftover_service() -> None:
    """Runs before `just test-py-system` builds: a running leftover holds the
    tazd.exe that the build has to replace."""
    if IS_WINDOWS:
        remove_leftover_service(ROOT)


def cmd_test_py_system(
    daemon: Path | None, timeout: int, pytest_args: list[str]
) -> None:
    if not IS_WINDOWS:
        print("error: test-py-system is Windows-only", file=sys.stderr)
        sys.exit(2)
    if daemon is None:
        env_daemon = os.environ.get("TAZ_DAEMON")
        daemon = Path(env_daemon) if env_daemon else daemon_binary("windows-debug")
    daemon = daemon.resolve()
    if not daemon.is_file():
        sys.exit(f"error: daemon binary not found: {daemon}")
    out_dir = SYSTEM_LANE_DIR
    wrapper, launcher = out_dir / "run.cmd", out_dir / "launch.py"
    pid_file, exit_file = out_dir / "pid.txt", out_dir / "exit.txt"
    if problem := system_lane_path_problem(wrapper):
        sys.exit(f"error: the checkout path cannot hold a task command: {problem}")

    # A crashed or interrupted earlier run can leave its task, and pytest and
    # tazd running as SYSTEM, holding files in out_dir open.
    _schtasks("/End", "/TN", SYSTEM_LANE_TASK)
    _schtasks("/Delete", "/TN", SYSTEM_LANE_TASK, "/F")
    _kill_lane_tree(pid_file)
    # A leftover service holds files open too.
    remove_leftover_service(ROOT)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    (out_dir / "tmp").mkdir(parents=True)
    _ensure_system_lane_user()
    launcher.write_text(
        system_lane_launcher(
            root=ROOT,
            pid_file=pid_file,
            env=system_lane_env(daemon=daemon, out_dir=out_dir, ci=IN_CI),
            command=system_lane_pytest_command(out_dir, pytest_args),
        ),
        encoding="utf-8",
    )
    try:
        script = system_lane_wrapper(
            python=Path(sys.executable), launcher=launcher, out_dir=out_dir
        )
    except ValueError as e:
        sys.exit(f"error: {e}")
    wrapper.write_text(script, newline="")
    follower = LogFollower(out_dir / "log.txt", sys.stdout)
    try:
        created = _schtasks(
            "/Create", "/TN", SYSTEM_LANE_TASK, "/TR", str(wrapper),
            "/SC", "ONCE", "/ST", "00:00", "/RU", "SYSTEM", "/RL", "HIGHEST", "/F",
        )  # fmt: skip
        if created.returncode != 0:
            sys.exit(f"error: schtasks /Create failed: {created.stderr.strip()}")
        started = _schtasks("/Run", "/TN", SYSTEM_LANE_TASK)
        if started.returncode != 0:
            sys.exit(f"error: schtasks /Run failed: {started.stderr.strip()}")
        print(f"SYSTEM lane running ({SYSTEM_LANE_TASK})", flush=True)
        _wait_for_lane(follower, pid_file, exit_file, timeout)
    finally:
        if not exit_file.exists():
            _kill_lane_tree(pid_file)
            _schtasks("/End", "/TN", SYSTEM_LANE_TASK)
        follower.pump(final=True)
        _schtasks("/Delete", "/TN", SYSTEM_LANE_TASK, "/F")

    exit_code = read_lane_exit(exit_file)
    junit = out_dir / "junit.xml"
    skipped = skipped_rows(junit.read_text(encoding="utf-8")) if junit.exists() else []
    if skipped:
        listing = "\n  ".join(skipped)
        print(f"skipped privileged rows:\n  {listing}")
        if IN_CI:
            sys.exit("error: privileged rows skipped under CI")
        print("warning: privileged rows skipped")
    sys.exit(exit_code)


def cmd_coverage(build_dir: Path) -> None:
    out = ROOT / "out" / "coverage" / "c"
    out.mkdir(parents=True, exist_ok=True)
    run(
        [
            tool("gcovr"),
            "--root",
            ROOT,
            "--filter",
            "daemon/src/",
            "--filter",
            "daemon/include/",
            "--exclude-unreachable-branches",
            "--print-summary",
            "--html-details",
            out / "index.html",
            "--xml",
            out / "coverage.xml",
            build_dir,
        ]
    )
    print(f"C coverage report: {out / 'index.html'}")


# ---------------------------------------------------------------------------
# proto breaking-change check
# ---------------------------------------------------------------------------
def git_ok(*args: str) -> bool:
    return (
        subprocess.run(
            ["git", *args], cwd=ROOT, capture_output=True, check=False
        ).returncode
        == 0
    )


def cmd_proto_breaking() -> None:
    against = next(
        (
            ref
            for ref in ("refs/heads/main", "refs/remotes/origin/main")
            if git_ok("rev-parse", "--verify", "--quiet", ref)
        ),
        None,
    )
    if against is None:
        print("warning: no main ref found; skipping buf breaking")
        return
    if not git_ok("cat-file", "-e", f"{against}:rpc/buf.yaml"):
        print(f"note: {against} has no rpc/buf.yaml yet; skipping buf breaking")
        return
    run(
        [
            tool("buf"),
            "breaking",
            RPC_DIR,
            "--against",
            f"{ROOT / '.git'}#ref={against},subdir=rpc",
        ]
    )


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------
def sanitizer_available(flag: str) -> bool:
    """Compile and link a trivial program with -fsanitize=<flag>."""
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "probe.c"
        src.write_text("int main(void) { return 0; }\n")
        result = subprocess.run(
            ["cc", f"-fsanitize={flag}", str(src), "-o", str(Path(tmp) / "probe")],
            capture_output=True,
            text=True,
            check=False,
        )
        return result.returncode == 0


def cmd_doctor() -> None:
    mise_tools = ["uv", "prek", "just", "cmake", "ninja", "buf", "prettier"]
    uv_tools = [
        "ruff",
        "mypy",
        "clang-format",
        "clang-tidy",
        "cmake-format",
        "gcovr",
        "conan",
    ]
    # name -> hint. Each is needed only by the recipe it names, which fails on
    # its own when the tool is missing.
    optional_tools: dict[str, str] = {}
    if IS_WINDOWS:
        ensure_msvc_env(required=False)
        # mise installs cppcheck on Linux/macOS only (see mise.toml).
        system_tools = {
            "cl": "MSVC (Visual Studio Build Tools, C++ workload)",
            "cppcheck": f"cppcheck {pinned_cppcheck_version()} "
            "(official installer from cppcheck.sourceforge.io)",
        }
    else:
        mise_tools.append("cppcheck")
        system_tools = {"cc": "C compiler (gcc or clang)"}
        optional_tools = {
            "valgrind": "valgrind (apt/dnf; for `test-valgrind`/`test-py-valgrind`)",
            "clang": "clang (apt/dnf; for `just test-c linux-clang-debug`)",
        }

    problems: list[str] = []
    warnings: list[str] = []

    def report(name: str, hint: str, *, required: bool) -> None:
        if shutil.which(name):
            print(f"  ok       {name}")
        elif required:
            print(f"  MISSING  {name}  <- {hint}")
            problems.append(name)
        else:
            print(f"  missing  {name}  <- {hint}")
            warnings.append(name)

    print("mise-managed tools (fix with `mise install`):")
    for name in mise_tools:
        report(name, "mise install", required=True)
    print("uv-managed tools (fix with `just setup`):")
    for name in uv_tools:
        report(name, "uv sync --group dev", required=True)
    print("system tools:")
    for name, hint in system_tools.items():
        report(name, hint, required=True)
    for name, hint in optional_tools.items():
        report(name, hint, required=False)

    # One cppcheck version everywhere, or `just lint` results differ by machine.
    cppcheck = shutil.which("cppcheck")
    if cppcheck:
        pinned = pinned_cppcheck_version()
        result = subprocess.run(
            [cppcheck, "--version"], capture_output=True, text=True, check=False
        )
        found = (result.stdout.split() or ["unknown"])[-1]
        print("cppcheck version (pinned in mise.toml):")
        if found == pinned:
            print(f"  ok       {found}")
        else:
            print(f"  WRONG    {found}  <- need {pinned}")
            problems.append("cppcheck version")

    if not IS_WINDOWS and shutil.which("cc"):
        print("sanitizer runtimes (for `just test-sanitizers`):")
        for flag, hint in (
            (
                "address,undefined",
                "libasan + libubsan (dnf/apt; ships with gcc on Ubuntu)",
            ),
            ("thread", "libtsan (dnf/apt; ships with gcc on Ubuntu)"),
        ):
            if sanitizer_available(flag):
                print(f"  ok       -fsanitize={flag}")
            else:
                print(f"  missing  -fsanitize={flag}  <- {hint}")
                warnings.append(flag)

    if not IS_WINDOWS:
        print(
            "musl toolchains (optional, for `just build linux-musl-release` "
            "and the i686/aarch64 musl presets):"
        )
        for arch in MUSL_TOOLCHAINS:
            toolchain_dir = musl_toolchain_dir(arch)
            if _musl_toolchain_valid(toolchain_dir, arch):
                print(f"  ok       {arch}: {toolchain_dir}")
            else:
                print(
                    f"  missing  {arch}: {toolchain_dir}"
                    f"  <- run `just musl-toolchain {arch}`"
                )
                warnings.append(f"musl-toolchain-{arch}")
        print("llvm-mingw toolchain (optional, for the mingw-* presets):")
        mingw_dir = mingw_toolchain_dir()
        if mingw_host_error():
            print("  n/a      llvm-mingw: the mingw-* presets build on x86_64 Linux")
        elif _toolchain_valid(mingw_dir, MINGW_TOOLCHAIN):
            print(f"  ok       llvm-mingw: {mingw_dir}")
        else:
            print(f"  missing  llvm-mingw: {mingw_dir}  <- run `just mingw-toolchain`")
            warnings.append("mingw-toolchain")

    submodules = [ROOT / "daemon" / "third_party" / "nanopb" / "pb.h"]
    print("submodules:")
    for path in submodules:
        if path.exists():
            print(f"  ok       {path.relative_to(ROOT)}")
        else:
            rel = path.relative_to(ROOT)
            print(f"  MISSING  {rel}  <- git submodule update --init")
            problems.append(str(path))

    if problems:
        sys.exit(f"doctor: {len(problems)} problem(s) found")
    if warnings:
        print(f"doctor: ok ({len(warnings)} optional tool(s) missing)")
    else:
        print("doctor: ok")


# ---------------------------------------------------------------------------
# fuzz
# ---------------------------------------------------------------------------
# libFuzzer's input-size limit per harness. Left to itself libFuzzer caps
# inputs at 4 KiB, which never reaches the end of the 64 KiB reassembly buffer.
FUZZ_FRAME_MAX = 12 + 64 * 1024  # header + largest payload
FUZZ_MAX_LEN = {
    "fuzz_reassembly": 2 + 2 * FUZZ_FRAME_MAX,  # read-size bytes + two frames
    "fuzz_decode": 1 + 64 * 1024,  # type byte + a REQUEST payload
}


# Fewer coverage features than this at the end of a run means the code under
# test was built without coverage instrumentation (each harness alone has a
# handful), so libFuzzer was fuzzing blind.
FUZZ_MIN_COVERAGE = 100


def fuzz_final_coverage(output: str) -> int | None:
    """The `cov:` count of libFuzzer's last status line, or None if absent."""
    found = re.findall(r"\bcov: (\d+)", output)
    return int(found[-1]) if found else None


def cmd_fuzz(build_dir: Path, seconds: int) -> None:
    """Run each libFuzzer harness for `seconds` from its checked-in seeds.

    New inputs go to a scratch corpus in the build directory: libFuzzer writes
    to the first corpus directory it is given and only reads the others, so
    the seeds in daemon/fuzz/corpus/ stay as committed. A run that ends with
    less than FUZZ_MIN_COVERAGE coverage fails as well as a crashing one.
    """
    seeds_dir = ROOT / "daemon" / "fuzz" / "corpus"
    for harness, max_len in FUZZ_MAX_LEN.items():
        binary = build_dir / "fuzz" / harness
        if not binary.exists():
            sys.exit(f"error: fuzz binary not found: {binary}")
        scratch = build_dir / "fuzz-corpus" / harness
        scratch.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(binary),
            str(scratch),
            str(seeds_dir / harness),
            f"-max_total_time={seconds}",
            f"-max_len={max_len}",
            "-error_exitcode=1",
        ]
        print(f"$ {' '.join(cmd)}", flush=True)
        # libFuzzer reports on stderr; relay it as it comes and keep a copy.
        lines: list[str] = []
        with subprocess.Popen(
            cmd, cwd=ROOT, stderr=subprocess.PIPE, text=True, errors="replace"
        ) as proc:
            if proc.stderr is None:  # always set: stderr=PIPE above
                sys.exit(f"error: no stderr pipe from {harness}")
            for line in proc.stderr:
                sys.stderr.write(line)
                lines.append(line)
        if proc.returncode != 0:
            sys.exit(f"error: {harness} reported a failure (exit {proc.returncode})")
        coverage = fuzz_final_coverage("".join(lines))
        if coverage is None or coverage < FUZZ_MIN_COVERAGE:
            sys.exit(
                f"error: {harness} ended with coverage {coverage} (want at "
                f"least {FUZZ_MIN_COVERAGE}): is the code under test built "
                "with -fsanitize=fuzzer-no-link?"
            )


# ---------------------------------------------------------------------------
# clean / verify-static
# ---------------------------------------------------------------------------
def cmd_clean() -> None:
    build_dir = ROOT / "daemon" / "build"
    if build_dir.exists():
        shutil.rmtree(build_dir)
        print(f"removed {build_dir.relative_to(ROOT)}")


def daemon_binary(preset: str) -> Path:
    name = "tazd.exe" if IS_WINDOWS or is_mingw_preset(preset) else "tazd"
    return ROOT / "daemon" / "build" / preset / name


# Source-level NSS guard: identifiers that read /etc/passwd, /etc/group or
# resolve names through the system's Name Service Switch, which a static
# binary cannot use (no dlopen of NSS modules). Any use in code counts (a
# call, split across lines or not, or taking the function's address), but
# not a symbol-table grep: libuv's core.c links getpwuid_r and friends into
# every build even though the daemon never calls them, and a symbol grep
# would flag that for nothing.
_NSS_IDENT_RE = re.compile(
    r"\b(?:getpw\w*|[se]etpwent|getgr(?:nam|gid|ent|ouplist)\w*|[se]etgrent"
    r"|initgroups|getspnam\w*|getaddrinfo|getnameinfo|gethostby\w*"
    r"|getservby\w*|getprotoby\w*|getnetby\w*|uv_os_get_passwd\w*"
    r"|uv_os_get_group|uv_os_homedir|uv_getaddrinfo|uv_getnameinfo)\b"
)


def _strip_c_comments(text: str) -> str:
    """Blank out `//` and `/* */` comments and string/char literals.

    Replaces their contents with spaces (newlines kept as-is) so line numbers
    in the caller's output still match the original file, and an identifier
    spelled inside a comment or a string literal never looks like code. A
    literal ends at an unescaped newline, as in C, so a stray quote (an
    apostrophe in `#if 0` prose) cannot hide the code after it.
    """
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in "\"'":
            quote = c
            out.append(" ")
            i += 1
            while i < n and text[i] not in (quote, "\n"):
                if text[i] == "\\" and i + 1 < n:
                    out.append(" " if text[i] != "\n" else "\n")
                    out.append(" " if text[i + 1] != "\n" else "\n")
                    i += 2
                    continue
                out.append(" ")
                i += 1
            if i < n and text[i] == quote:
                out.append(" ")
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            out.append("  ")
            i += 2
            while i < n and not (text[i] == "*" and i + 1 < n and text[i + 1] == "/"):
                out.append(" " if text[i] != "\n" else "\n")
                i += 1
            if i < n:
                out.append("  ")
                i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def nss_calls(dirs: Iterable[Path]) -> list[str]:
    """Return `path:line` for every line using an NSS-backed function."""
    hits: list[str] = []
    for path in files_under(dirs, (".c", ".h")):
        # Explicitly UTF-8: Windows' locale default (cp1252) cannot decode
        # every UTF-8 comment.
        code = _strip_c_comments(path.read_text(encoding="utf-8"))
        lines = (
            code.count("\n", 0, match.start()) + 1
            for match in _NSS_IDENT_RE.finditer(code)
        )
        hits += [f"{path}:{lineno}" for lineno in dict.fromkeys(lines)]
    return hits


# printf-family functions, by the position of their format argument. The
# daemon's own wrappers are found by their TAZ_LOG_FORMAT_STRING annotation.
_PRINTF_FORMAT_ARG = {
    "printf": 0,
    "wprintf": 0,
    "vprintf": 0,
    "vwprintf": 0,
    "fprintf": 1,
    "fwprintf": 1,
    "vfprintf": 1,
    "vfwprintf": 1,
    "sprintf": 1,
    "vsprintf": 1,
    "snprintf": 2,
    "vsnprintf": 2,
    "swprintf": 2,
    "vswprintf": 2,
    "taz_log": 1,
}
# Any other name with printf or scanf in it (or a StringCch/StringCb one) is
# refused: under mingw the Microsoft ones (_snprintf, the *_s and *_l forms,
# wsprintf, StringCchPrintf...) go to msvcrt.dll's own printf even with
# __USE_MINGW_ANSI_STDIO (only the standard names are redirected), so the
# conformance test, which calls snprintf and swprintf, vouches for none of
# them; scanf reads its conversions as that printf writes them; the rest are
# not in every C runtime the daemon targets.
_FORMATTING_NAME_RE = re.compile(r"printf|scanf|^StringC[cb]")
_FORMAT_ANNOTATION = "TAZ_LOG_FORMAT_STRING"
# The conformance test's calls, and the checks that compare each one's output
# with C99's; only a call followed by its check counts as covered.
_CONFORMANCE_CHECKS = {"snprintf": "check_narrow", "swprintf": "check_wide"}

_C_TOKEN_RE = re.compile(
    r"""(?P<comment>//[^\n]*|/\*.*?\*/)
    |(?P<string>(?:u8|\b[LuU])?"(?:\\.|[^"\\\n])*")
    |(?P<char>'(?:\\.|[^'\\\n])*')
    |(?P<word>\w+)
    |(?P<punct>[^\w\s])""",
    re.VERBOSE | re.DOTALL,
)
_CONVERSION_RE = re.compile(
    r"""%(?:%|
    (?P<position>\d+\$)?(?P<flags>[-+\ \#0']*)
    (?:\*(?P<width_position>\d+\$)?|\d+)?
    (?:\.(?:\*(?P<precision_position>\d+\$)?|\d*))?
    (?P<length>hh|h|ll|l|j|z|t|L|I64|I32|I|w)?
    (?P<conversion>[diouxXeEfFgGaAcspnCSZ])?)""",
    re.VERBOSE,
)


class CToken(NamedTuple):
    kind: str
    text: str
    line: int


class Conversion(NamedTuple):
    offset: int
    text: str
    key: str  # length modifier + conversion; empty if malformed
    positional: bool
    flags: str


class FormatCall(NamedTuple):
    name: str
    line: int
    literals: tuple[CToken, ...]  # empty if the format is not a string literal
    argument: tuple[CToken, ...]  # the format argument as written
    position: int  # index of the name among the file's tokens


def c_tokens(text: str) -> list[CToken]:
    """C source as tokens, comments dropped and string literals kept whole."""
    tokens: list[CToken] = []
    line, counted = 1, 0
    for match in _C_TOKEN_RE.finditer(text):
        line += text.count("\n", counted, match.start())
        counted = match.start()
        kind = match.lastgroup
        if kind is not None and kind != "comment":
            tokens.append(CToken(kind, match.group(), line))
    return tokens


def _call_arguments(tokens: Sequence[CToken], opening: int) -> list[list[CToken]]:
    """The arguments of the call whose `(` is tokens[opening]."""
    arguments: list[list[CToken]] = [[]]
    depth = 0
    for token in tokens[opening:]:
        if token.text in ("(", "[", "{"):
            depth += 1
            if depth == 1:
                continue
        elif token.text in (")", "]", "}"):
            depth -= 1
            if depth == 0:
                break
        elif token.text == "," and depth == 1:
            arguments.append([])
            continue
        arguments[-1].append(token)
    return arguments


def _indexed_calls(
    tokens: Sequence[CToken],
) -> Iterable[tuple[int, CToken, list[list[CToken]]]]:
    """Every `name(...)` in tokens with its index, declarations included."""
    for i, token in enumerate(tokens[:-1]):
        if token.kind == "word" and tokens[i + 1].text == "(":
            yield i, token, _call_arguments(tokens, i + 1)


def _calls(tokens: Sequence[CToken]) -> Iterable[tuple[CToken, list[list[CToken]]]]:
    """Every `name(...)` in tokens, declarations included."""
    for _, token, arguments in _indexed_calls(tokens):
        yield token, arguments


def _function_bodies(
    tokens: Sequence[CToken],
) -> list[tuple[int, int, frozenset[str]]]:
    """(first, last token index, annotated parameter names) of each function
    body: a top-level `{` right after a parameter list's `)`."""
    bodies: list[tuple[int, int, frozenset[str]]] = []
    depth, start, names = 0, -1, frozenset[str]()
    for i, token in enumerate(tokens):
        if token.text == "{":
            if depth == 0 and i > 0 and tokens[i - 1].text == ")":
                opening, nested = i - 1, 0
                while opening >= 0:
                    nested += {")": 1, "(": -1}.get(tokens[opening].text, 0)
                    if nested == 0:
                        break
                    opening -= 1
                names = frozenset(
                    argument[-1].text
                    for argument in _call_arguments(tokens, opening)
                    if argument
                    and argument[-1].kind == "word"
                    and any(t.text == _FORMAT_ANNOTATION for t in argument)
                )
                start = i
            depth += 1
        elif token.text == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                bodies.append((start, i, names))
                start = -1
    return bodies


def _forwards_annotated_format(
    call: FormatCall, bodies: Sequence[tuple[int, int, frozenset[str]]]
) -> bool:
    """True when `call` passes on the enclosing function's annotated format
    parameter, whose callers the lint checks."""
    if len(call.argument) != 1 or call.argument[0].kind != "word":
        return False
    return any(
        first < call.position < last and call.argument[0].text in names
        for first, last, names in bodies
    )


def _annotated_argument(arguments: Sequence[Sequence[CToken]]) -> int | None:
    for index, argument in enumerate(arguments):
        if any(token.text == _FORMAT_ANNOTATION for token in argument):
            return index
    return None


def format_calls(
    tokens: Sequence[CToken], functions: dict[str, int]
) -> list[FormatCall]:
    """The calls in tokens to any of functions (name -> format argument)."""
    found: list[FormatCall] = []
    for position, name, arguments in _indexed_calls(tokens):
        index = functions.get(name.text)
        # An annotated parameter list is the function's declaration.
        if index is None or _annotated_argument(arguments) is not None:
            continue
        argument = tuple(arguments[index] if index < len(arguments) else [])
        literal = bool(argument) and all(t.kind == "string" for t in argument)
        found.append(
            FormatCall(
                name.text,
                name.line,
                argument if literal else (),
                argument,
                position,
            )
        )
    return found


_C_SIMPLE_ESCAPES = {
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
}
_C_ESCAPE_RE = re.compile(
    r"\\(?:x([0-9A-Fa-f]+)|([0-7]{1,3})|u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8})|(.))",
    re.DOTALL,
)


def c_unescape(body: str) -> str:
    """A string literal's text (between the quotes) as the compiler reads it,
    so that `\\x25` counts as the `%` it is."""

    def one(match: re.Match[str]) -> str:
        hex_digits, octal, short, long, other = match.groups()
        if number := hex_digits or short or long:
            return chr(min(int(number, 16), 0x10FFFF))
        if octal:
            return chr(int(octal, 8))
        return _C_SIMPLE_ESCAPES.get(other, other)

    return _C_ESCAPE_RE.sub(one, body)


def _literal_body(literals: Sequence[CToken]) -> str:
    """Concatenated string literals as one string, escapes still written."""
    return "".join(t.text[t.text.index('"') + 1 : -1] for t in literals)


def printf_conversions(fmt: str) -> list[Conversion]:
    """The conversions in a format string; `%%` is not one."""
    found: list[Conversion] = []
    for match in _CONVERSION_RE.finditer(fmt):
        if match.group() == "%%":
            continue
        conversion = match["conversion"]
        positional = any(
            match[group]
            for group in ("position", "width_position", "precision_position")
        )
        key = (match["length"] or "") + conversion if conversion else ""
        found.append(
            Conversion(match.start(), match.group(), key, positional, match["flags"])
        )
    return found


def _call_conversions(call: FormatCall) -> Iterable[tuple[bool, int, Conversion]]:
    """(wide, source line, conversion) over a call's concatenated literals."""
    # One wide piece makes the concatenation wide.
    wide = any(token.text.startswith("L") for token in call.literals)
    fmt = ""
    starts: list[tuple[int, int]] = []
    for token in call.literals:
        starts.append((len(fmt), token.line))
        fmt += c_unescape(token.text[token.text.index('"') + 1 : -1])
    # printf stops at the first NUL: what follows is never read.
    fmt = fmt.split("\0", 1)[0]
    for conversion in printf_conversions(fmt):
        line = [line for start, line in starts if start <= conversion.offset][-1]
        yield wide, line, conversion


# A statement that starts with one of these may not run.
_C_CONTROL_KEYWORDS = frozenset(
    {
        "if",
        "else",
        "for",
        "while",
        "do",
        "switch",
        "case",
        "default",
        "return",
        "goto",
        "break",
        "continue",
    }
)


def _preprocessor_layout(tokens: Sequence[CToken]) -> tuple[list[int], set[int]]:
    """For each token, how many #if/#ifdef/#ifndef blocks enclose it; and the
    indexes of the tokens that make up directives."""
    depths: list[int] = []
    directive: set[int] = set()
    depth, directive_line = 0, -1
    for i, token in enumerate(tokens):
        if i == 0 or tokens[i - 1].line != token.line:
            continued = i > 0 and (i - 1) in directive and tokens[i - 1].text == "\\"
            directive_line = token.line if continued else -1
            if token.text == "#":
                directive_line = token.line
                word = tokens[i + 1].text if i + 1 < len(tokens) else ""
                if word in ("if", "ifdef", "ifndef"):
                    depth += 1
                elif word == "endif":
                    depth -= 1
        if token.line == directive_line:
            directive.add(i)
        depths.append(depth)
    return depths, directive


def _always_runs(
    tokens: Sequence[CToken],
    position: int,
    bodies: Sequence[tuple[int, int, frozenset[str]]],
    layout: tuple[list[int], set[int]],
) -> bool:
    """True when the call at tokens[position] runs whenever its function
    does: inside no preprocessor conditional, directly in the function's body
    (not in a nested block) and in a statement no control keyword starts."""
    depths, directive = layout
    if depths[position]:
        return False
    first = next((f for f, last, _ in bodies if f < position < last), None)
    if first is None:
        return False
    nesting = 0
    for token in tokens[first + 1 : position]:
        nesting += {"{": 1, "(": 1, "[": 1, "}": -1, ")": -1, "]": -1}.get(
            token.text, 0
        )
    if nesting:
        return False
    i, parentheses = position - 1, 0
    while i > first:
        text = tokens[i].text
        if i not in directive:
            if text in (")", "]"):
                parentheses += 1
            elif text in ("(", "["):
                parentheses -= 1
            elif parentheses == 0 and text in (";", "{", "}"):
                break
        i -= 1
    start = next(j for j in range(i + 1, position + 1) if j not in directive)
    return tokens[start].text not in _C_CONTROL_KEYWORDS


def _conformance_coverage(
    conformance: Path,
) -> tuple[set[tuple[bool, str]], list[str]]:
    """The (wide, conversion) pairs the conformance test checks, and why any
    of its calls cannot count.

    A snprintf or swprintf call counts only when the next of the test's calls
    is the check of the same format (check_narrow or check_wide), so a call
    whose output is never compared vouches for nothing. Calls and checks that
    might not run (under a preprocessor conditional, in a nested block, after
    a control keyword) are left out, as if absent: a check compiled only on
    some targets cannot vouch for the others.
    """
    tokens = c_tokens(conformance.read_text(encoding="utf-8"))
    problems: list[str] = []
    bodies = _function_bodies(tokens)
    layout = _preprocessor_layout(tokens)
    functions = {name: _PRINTF_FORMAT_ARG[name] for name in _CONFORMANCE_CHECKS}
    formats = [
        call
        for call in format_calls(tokens, functions)
        if _always_runs(tokens, call.position, bodies, layout)
    ]
    checks = {
        position: (name.text, _literal_body(arguments[0]))
        for position, name, arguments in _indexed_calls(tokens)
        if name.text in _CONFORMANCE_CHECKS.values()
        and arguments[0]
        and all(t.kind == "string" for t in arguments[0])
        and _always_runs(tokens, position, bodies, layout)
    }
    # Each format call, and the check or format call that comes next.
    order = sorted([*checks, *(call.position for call in formats)])
    covered: set[tuple[bool, str]] = set()
    for call in formats:
        later = order[order.index(call.position) + 1 :]
        check = checks.get(later[0]) if later else None
        if check == (_CONFORMANCE_CHECKS[call.name], _literal_body(call.literals)):
            covered |= {(w, c.key) for w, _, c in _call_conversions(call)}
            continue
        problems.append(
            f"{conformance}:{call.line}: this {call.name} is not followed by "
            f"{_CONFORMANCE_CHECKS[call.name]} of the same format, so it covers "
            "nothing"
        )
    return covered, problems


def format_problems(source_dirs: Iterable[Path], conformance: Path) -> list[str]:
    """`path:line: why` for every format the conformance test does not vouch for.

    The covered conversions are the ones the test checks (narrow and wide
    counted apart). A printf-family name that is not called directly (an
    alias, a function pointer) would hide its calls, so it is refused too.
    """
    covered, problems = _conformance_coverage(conformance)

    sources = {
        path: c_tokens(path.read_text(encoding="utf-8"))
        for path in files_under(source_dirs, (".c", ".h"))
    }
    functions = dict(_PRINTF_FORMAT_ARG)
    for tokens in sources.values():
        for name, arguments in _calls(tokens):
            if (index := _annotated_argument(arguments)) is not None:
                functions[name.text] = index

    for path, tokens in sources.items():
        for i, token in enumerate(tokens):
            if token.kind != "word":
                continue
            if token.text not in functions and _FORMATTING_NAME_RE.search(token.text):
                instead = (
                    "parse without scanf"
                    if "scanf" in token.text
                    else "use snprintf or swprintf"
                )
                problems.append(
                    f"{path}:{token.line}: {token.text} is not checked here ({instead})"
                )
            elif token.text in functions and (
                i + 1 == len(tokens) or tokens[i + 1].text != "("
            ):
                # format(printf, ...) names the checking style, not a function.
                if (
                    i >= 2
                    and tokens[i - 1].text == "("
                    and tokens[i - 2].text
                    in (
                        "format",
                        "__format__",
                    )
                ):
                    continue
                problems.append(
                    f"{path}:{token.line}: {token.text} used other than in a call "
                    "hides its calls' formats"
                )
        bodies = _function_bodies(tokens)
        for call in format_calls(tokens, functions):
            if not call.literals:
                # A v* function may forward the format its own annotated
                # parameter received: its callers' formats are checked.
                if call.name.startswith("v") and _forwards_annotated_format(
                    call, bodies
                ):
                    continue
                why = (
                    "forwards a format that is not its function's "
                    f"{_FORMAT_ANNOTATION} parameter (annotate it, so that its "
                    "callers are checked)"
                    if call.name.startswith("v")
                    else "is not a string literal"
                )
                problems.append(f"{path}:{call.line}: the format of {call.name} {why}")
                continue
            for wide, line, conversion in _call_conversions(call):
                if conversion.positional:
                    why = f"positional argument in {conversion.text}"
                elif not conversion.key:
                    why = f"malformed conversion {conversion.text}"
                elif "'" in conversion.flags:
                    why = f"the ' flag in {conversion.text}: msvcrt has none"
                elif wide and conversion.key in ("s", "c"):
                    why = (
                        f"{conversion.text} in a wide format: MSVC reads a wide "
                        f"argument, C99 a narrow one (write %l{conversion.key})"
                    )
                elif (wide, conversion.key) not in covered:
                    why = (
                        f"{conversion.text} not covered by "
                        "daemon/tests/format_conformance.c"
                    )
                else:
                    continue
                problems.append(f"{path}:{line}: {why}")
    return problems


def cmd_check_formats() -> None:
    problems = format_problems(DAEMON_C_DIRS, FORMAT_CONFORMANCE_TEST)
    if problems:
        print("\n".join(problems))
        sys.exit(f"error: check-formats: {len(problems)} problem(s)")
    print("check-formats: pass")


def elf_has_interp(program_headers: str) -> bool:
    """Parse `readelf -lW` output for an INTERP program header."""
    return any(line.split()[:1] == ["INTERP"] for line in program_headers.splitlines())


def elf_needed(dynamic_section: str) -> list[str]:
    """Parse `readelf -d` output for NEEDED (shared library) entries."""
    needed = []
    for line in dynamic_section.splitlines():
        if "(NEEDED)" not in line:
            continue
        match = re.search(r"\[(.*?)\]", line)
        if match:
            needed.append(match.group(1))
    return needed


def _verify_static_linux(binary: Path, *, smoke: bool = True) -> None:
    readelf = tool("readelf")
    headers = subprocess.run(
        [readelf, "-lW", str(binary)], capture_output=True, text=True, check=True
    ).stdout
    print(headers)
    if elf_has_interp(headers):
        sys.exit(f"error: {binary} has an INTERP program header (not static)")

    dynamic = subprocess.run(
        [readelf, "-d", str(binary)], capture_output=True, text=True, check=True
    ).stdout
    print(dynamic)
    needed = elf_needed(dynamic)
    if needed:
        sys.exit(f"error: {binary} has NEEDED entries: {needed}")

    # readelf (above) works cross-arch, but the smoke run executes the binary,
    # so it only runs where this host can run it. The aarch64 build lane cross-
    # compiles on x86_64 and skips the smoke (--no-smoke); its native-arm test
    # job runs the binary for real, a stronger runtime proof than `--version`.
    if smoke:
        _verify_static_smoke(binary)


def _verify_static_smoke(binary: Path) -> None:
    """Run `/tazd --version` inside a throwaway `FROM scratch` image.

    Proves the binary needs nothing from a base image: no libc, no /etc, no
    dynamic loader. A missing docker fails the check under CI and only warns
    (skipping this smoke run alone) for a local developer.
    """
    docker = shutil.which("docker")
    if docker is None:
        message = "docker not found on PATH; cannot run the FROM-scratch smoke test"
        if IN_CI:
            sys.exit(f"error: {message}")
        print(f"warning: {message}; skipping")
        return

    tag = f"taz-verify-static-{os.getpid()}"
    with tempfile.TemporaryDirectory(dir=binary.parent) as tmp:
        tmp_dir = Path(tmp)
        shutil.copy2(binary, tmp_dir / binary.name)
        (tmp_dir / "Dockerfile").write_text(f"FROM scratch\nCOPY {binary.name} /tazd\n")
        try:
            run([docker, "build", "-q", "-t", tag, str(tmp_dir)])
            result = subprocess.run(
                [docker, "run", "--rm", tag, "/tazd", "--version"],
                capture_output=True,
                text=True,
                check=False,
            )
            print(result.stdout, end="")
            if result.returncode != 0 or not result.stdout.startswith("tazd "):
                sys.exit(
                    f"error: `docker run {tag} /tazd --version` failed "
                    f"(exit {result.returncode}): {result.stdout}{result.stderr}"
                )
        finally:
            subprocess.run([docker, "rmi", "-f", tag], check=False)


# ---------------------------------------------------------------------------
# remote suite recipes (tests/remote)
# ---------------------------------------------------------------------------
REMOTE_CONTAINER_PORT = 5555
REMOTE_CONTAINER_TMP = "/scratch"
REMOTE_READY_TIMEOUT = 30.0
REMOTE_CONTAINER_USERS = (
    "root:x:0:0:root:/:/nonexistent\nnobody:x:65534:65534:nobody:/:/nonexistent\n"
)
REMOTE_CONTAINER_GROUPS = "root:x:0:\nnogroup:x:65534:\n"


def remote_pytest_cmd(
    target: str, *, tmp: str, helpers: Path, extra: Sequence[str] = ()
) -> list[str]:
    """The pytest command line for one run of tests/remote against `target`."""
    return [
        sys.executable,
        "-m",
        "pytest",
        "tests/remote",
        "--remote",
        target,
        "--remote-tmp",
        tmp,
        "--remote-helpers",
        str(helpers),
        *extra,
    ]


def remote_helpers_dir(binary: Path) -> Path:
    """The helper binaries a build tree keeps next to its tazd."""
    return binary.parent / "tests"


def remote_container_dockerfile(binary_name: str) -> str:
    """A FROM scratch image of the daemon alone: no shell, no libc, no /tmp.
    Only a two-line passwd and group, since RUN_AS resolves a uid through them
    and every real Linux target has them."""
    return (
        "FROM scratch\n"
        f"COPY {binary_name} /tazd\n"
        "COPY passwd group /etc/\n"
        f"EXPOSE {REMOTE_CONTAINER_PORT}\n"
        f'ENTRYPOINT ["/tazd", "--host", "0.0.0.0", "--port", '
        f'"{REMOTE_CONTAINER_PORT}"]\n'
    )


def remote_container_run_cmd(docker: str, tag: str, name: str) -> list[str]:
    """Detached, as root, with an init (orphans are reaped as on a real host,
    not left as zombies of PID 1), on a writable and executable tmpfs,
    published on loopback only (the daemon has no authentication)."""
    return [
        docker,
        "run",
        "-d",
        "--init",
        "--name",
        name,
        "--user",
        "0",
        "--tmpfs",
        f"{REMOTE_CONTAINER_TMP}:rw,exec,size=256m",
        "-p",
        f"127.0.0.1::{REMOTE_CONTAINER_PORT}",
        tag,
    ]


def parse_docker_port(text: str) -> int:
    """The host port from `docker port NAME PORT/tcp` output."""
    for line in text.splitlines():
        host, sep, port = line.strip().rpartition(":")
        if sep and host in {"127.0.0.1", "[::1]"} and port.isdigit():
            return int(port)
    raise ValueError(f"no loopback port mapping in {text!r}")


def wait_for_container_listening(
    docker: str, name: str, timeout: float = REMOTE_READY_TIMEOUT
) -> None:
    """Wait until the container's tazd prints LISTENING. A connect proves
    nothing: docker's proxy accepts on the published port as soon as the
    container starts, whether or not the daemon listens yet."""
    deadline = time.monotonic() + timeout
    while True:
        logs = subprocess.run(
            [docker, "logs", name], capture_output=True, text=True, check=False
        )
        if "LISTENING port=" in f"{logs.stdout}{logs.stderr}":
            return
        if time.monotonic() > deadline:
            sys.exit(
                f"error: the container's tazd never printed LISTENING "
                f"(logs: {logs.stdout!r} {logs.stderr!r})"
            )
        time.sleep(0.2)


def _first_line(stream: IO[bytes], timeout: float) -> bytes:
    """`stream`'s first line, or b"" if none arrives within `timeout`."""
    box: list[bytes] = []
    reader = threading.Thread(target=lambda: box.append(stream.readline()), daemon=True)
    reader.start()
    reader.join(timeout)
    return box[0] if box else b""


def cmd_test_remote_local(tazd: Path, extra: Sequence[str]) -> None:
    """Run the remote suite against `tazd` started on loopback here: same
    host, so it guards the target-OS expectations, not the separation."""
    tazd = tazd.resolve()
    if not tazd.is_file():
        sys.exit(f"error: daemon binary not found: {tazd}")
    helpers = remote_helpers_dir(tazd)
    if not helpers.is_dir():
        sys.exit(f"error: no helper directory next to the daemon: {helpers}")
    if sys.platform == "win32" and "--remote-restart" in extra:
        sys.exit(
            "error: --remote-restart needs a separate target on Windows: RESTART "
            "starts a successor tazd that this recipe cannot stop"
        )
    # Cleanup errors must not hide pytest's exit status.
    with tempfile.TemporaryDirectory(
        prefix="taz-remote-local-", ignore_cleanup_errors=True
    ) as tmp:
        log_path = Path(tmp) / "tazd.stderr"
        with log_path.open("wb") as log:
            proc = subprocess.Popen(
                [str(tazd), "--host", "127.0.0.1", "--port", "0"],
                stdout=subprocess.PIPE,
                stderr=log,
            )
        try:
            line = (
                _first_line(proc.stdout, REMOTE_READY_TIMEOUT)
                if proc.stdout is not None
                else b""
            )
            m = re.search(rb"LISTENING port=(\d+)", line)
            if m is None:
                sys.exit(f"error: daemon never printed LISTENING (got {line!r})")
            cmd = remote_pytest_cmd(
                f"127.0.0.1:{int(m.group(1))}", tmp=tmp, helpers=helpers, extra=extra
            )
            rc = run(cmd, check=False)
            if rc != 0:
                tail = log_path.read_bytes()[-4000:].decode("utf-8", "replace")
                print(f"--- tazd stderr (last 4000 bytes) ---\n{tail}")
                sys.exit(rc)
        finally:
            kill_tree(proc.pid)
            proc.wait()
            if proc.stdout is not None:
                proc.stdout.close()
            # A helper the daemon orphaned: Windows does not reparent it, so
            # kill_tree misses it, and it would keep the directory busy.
            kill_running_under(Path(tmp))


def cmd_test_remote_container(preset: str, extra: Sequence[str]) -> None:
    """Run the remote suite against the preset's tazd alone in a FROM scratch
    container. The helpers reach it over FILE_PUT, as on a real target."""
    docker = shutil.which("docker")
    if docker is None:
        message = "docker not found on PATH; cannot run the container remote suite"
        if IN_CI:
            sys.exit(f"error: {message}")
        print(f"warning: {message}; skipping")
        return
    binary = daemon_binary(preset)
    if not binary.is_file():
        sys.exit(f"error: daemon binary not found: {binary}")
    helpers = remote_helpers_dir(binary)
    if not helpers.is_dir():
        sys.exit(f"error: no helper directory next to the daemon: {helpers}")
    suffix = f"{os.getpid()}-{secrets.token_hex(3)}"
    tag = name = f"taz-remote-{suffix}"
    with tempfile.TemporaryDirectory(dir=binary.parent) as tmp:
        ctx = Path(tmp)
        shutil.copy2(binary, ctx / binary.name)
        (ctx / "Dockerfile").write_text(remote_container_dockerfile(binary.name))
        (ctx / "passwd").write_text(REMOTE_CONTAINER_USERS)
        (ctx / "group").write_text(REMOTE_CONTAINER_GROUPS)
        try:
            run([docker, "build", "-q", "-t", tag, str(ctx)])
            run(remote_container_run_cmd(docker, tag, name))
            shown = subprocess.run(
                [docker, "port", name, f"{REMOTE_CONTAINER_PORT}/tcp"],
                capture_output=True,
                text=True,
                check=False,
            )
            if shown.returncode != 0:
                subprocess.run([docker, "logs", "--tail", "40", name], check=False)
                sys.exit(f"error: the container has no port mapping: {shown.stderr}")
            port = parse_docker_port(shown.stdout)
            wait_for_container_listening(docker, name)
            cmd = remote_pytest_cmd(
                f"127.0.0.1:{port}",
                tmp=REMOTE_CONTAINER_TMP,
                helpers=helpers,
                extra=extra,
            )
            rc = run(cmd, check=False)
            if rc != 0:
                subprocess.run([docker, "logs", "--tail", "40", name], check=False)
                sys.exit(rc)
        finally:
            subprocess.run([docker, "rm", "-f", name], check=False)
            subprocess.run([docker, "rmi", "-f", tag], check=False)


# The system DLLs a Windows tazd.exe may import (anything else is a runtime
# dependency the target machine may not have).
WINDOWS_SYSTEM_DLLS: frozenset[str] = frozenset(
    {
        "kernel32.dll",
        "ntdll.dll",
        "advapi32.dll",
        "ws2_32.dll",
        "psapi.dll",
        "iphlpapi.dll",
        "userenv.dll",
        "secur32.dll",
        "shell32.dll",
        "dbghelp.dll",
        "ole32.dll",
        "user32.dll",
    }
)


def _verify_static_windows(binary: Path) -> None:
    ensure_msvc_env()  # dumpbin ships with MSVC
    allowed = WINDOWS_SYSTEM_DLLS
    out = subprocess.run(
        [tool("dumpbin"), "/dependents", str(binary)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    deps = {
        line.strip().lower()
        for line in out.splitlines()
        if line.strip().lower().endswith(".dll")
    }
    unexpected = deps - allowed
    print(f"dependencies: {sorted(deps)}")
    if unexpected:
        sys.exit(f"error: unexpected DLL dependencies: {sorted(unexpected)}")


# The OS/subsystem version lld stamps for each mingw arch: 5.0 is XP, 5.2 is
# XP x64 / Server 2003. lld's own default is 6.0, which XP refuses to load.
MINGW_PE_STAMP = {"i686": ("5", "0"), "x86_64": ("5", "2")}
MINGW_PE_MACHINE = {
    "i686": "IMAGE_FILE_MACHINE_I386",
    "x86_64": "IMAGE_FILE_MACHINE_AMD64",
}
_PE_VERSION_KEYS = (
    "MajorOperatingSystemVersion",
    "MinorOperatingSystemVersion",
    "MajorSubsystemVersion",
    "MinorSubsystemVersion",
)
_PE_FIELD_RE = re.compile(r"^\s+(\w+): (\S+)")
_PE_CHARACTERISTICS_RE = re.compile(r"^\s+Characteristics \[ \((0x[0-9A-Fa-f]+)\)")
_PE_IMPORT_NAME_RE = re.compile(r"^\s+Name: (\S+)")

# What lld sets for each arch: TERMINAL_SERVER_AWARE, NX_COMPAT, DYNAMIC_BASE,
# and HIGH_ENTROPY_VA on x86_64. Anything else means a link flag changed.
MINGW_PE_DLLCHARACTERISTICS = {"i686": "0x8140", "x86_64": "0x8160"}


def pe_header_fields(text: str) -> dict[str, str]:
    """Machine, OS/subsystem versions, DllCharacteristics and LoadConfig size.

    Reads `llvm-readobj --file-headers [--coff-load-config]` output. `Machine`
    is the symbolic name (IMAGE_FILE_MACHINE_I386), `DllCharacteristics` the
    optional header's `Characteristics` mask (the file header has its own),
    `LoadConfigSize` the `Size` of the `LoadConfig [` block when present.
    """
    fields: dict[str, str] = {}
    section = ""
    for line in text.splitlines():
        if line.startswith("ImageOptionalHeader"):
            section = "optional"
        elif line.startswith("LoadConfig"):
            section = "loadconfig"
        elif line and not line[0].isspace() and not line.startswith("}"):
            section = ""
        if m := _PE_CHARACTERISTICS_RE.match(line):
            if section == "optional":
                fields["DllCharacteristics"] = m.group(1)
            continue
        if not (m := _PE_FIELD_RE.match(line)):
            continue
        key, value = m.groups()
        if key == "Machine" or (key in _PE_VERSION_KEYS and section == "optional"):
            fields[key] = value
        elif key == "Size" and section == "loadconfig":
            fields["LoadConfigSize"] = value
    return fields


def pe_imported_dlls(text: str) -> set[str]:
    """Lowercased DLL names from `llvm-readobj --coff-imports` (regular + delay)."""
    dlls: set[str] = set()
    in_import = False
    for line in text.splitlines():
        if re.match(r"^(Delay)?Import \{", line):
            in_import = True
        elif in_import and (m := _PE_IMPORT_NAME_RE.match(line)):
            dlls.add(m.group(1).lower())
            in_import = False
    return dlls


# Every mingw tazd.exe imports these; their absence means the import table was
# not read (an `llvm-readobj` option or output format changed), so the DLL
# check below would pass having checked nothing.
PE_ALWAYS_IMPORTED: frozenset[str] = frozenset({"kernel32.dll", "msvcrt.dll"})


def judge_pe(fields: dict[str, str], dlls: set[str], arch: str) -> list[str]:
    """Errors for a mingw tazd.exe's header and DLL set; empty when it passes.
    Individual imports are judged by `verify-imports`."""
    errors: list[str] = []
    if missing := sorted(PE_ALWAYS_IMPORTED - dlls):
        errors.append(f"no import of {', '.join(missing)}: import table not read")
    flags, want_flags = (
        fields.get("DllCharacteristics"),
        MINGW_PE_DLLCHARACTERISTICS[arch],
    )
    if flags != want_flags:
        errors.append(f"DllCharacteristics is {flags}, expected {want_flags}")
    want_machine = MINGW_PE_MACHINE[arch]
    if fields.get("Machine") != want_machine:
        errors.append(f"machine is {fields.get('Machine')}, expected {want_machine}")
    major, minor = MINGW_PE_STAMP[arch]
    for kind in ("OperatingSystem", "Subsystem"):
        got = (fields.get(f"Major{kind}Version"), fields.get(f"Minor{kind}Version"))
        if got != (major, minor):
            errors.append(
                f"{kind} version is {got[0]}.{got[1]}, expected {major}.{minor}"
            )
    unexpected = dlls - WINDOWS_SYSTEM_DLLS - {"msvcrt.dll"}
    if unexpected:
        errors.append(f"unexpected DLL dependencies: {sorted(unexpected)}")
    return errors


def _verify_static_pe(binary: Path, arch: str) -> None:
    readobj = ensure_mingw_toolchain() / "bin" / "llvm-readobj"
    text = subprocess.run(
        [
            str(readobj),
            "--file-headers",
            "--coff-imports",
            "--coff-load-config",
            str(binary),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    fields = pe_header_fields(text)
    dlls = pe_imported_dlls(text)
    major, minor = MINGW_PE_STAMP[arch]
    print(
        f"stamp: os {fields.get('MajorOperatingSystemVersion')}."
        f"{fields.get('MinorOperatingSystemVersion')} subsystem "
        f"{fields.get('MajorSubsystemVersion')}."
        f"{fields.get('MinorSubsystemVersion')} machine {fields.get('Machine')} "
        f"(want {major}.{minor})"
    )
    print(
        f"dllcharacteristics: {fields.get('DllCharacteristics')} "
        f"(want {MINGW_PE_DLLCHARACTERISTICS[arch]}) "
        f"loadconfig size: {fields.get('LoadConfigSize')}"
    )
    print(f"dependencies: {sorted(dlls)}")
    if errors := judge_pe(fields, dlls, arch):
        sys.exit("error: " + "; ".join(errors))


def cmd_verify_static(preset: str, *, smoke: bool = True) -> None:
    binary = daemon_binary(preset)
    if not binary.exists():
        sys.exit(f"error: {binary} not found (run `just build {preset}` first)")

    # Source-level: runs on every OS, independent of how this binary links.
    hits = nss_calls(DAEMON_C_DIRS)
    if hits:
        sys.exit(
            "error: daemon sources call NSS-backed functions a static binary "
            "cannot resolve:\n  " + "\n  ".join(hits)
        )

    if is_mingw_preset(preset):
        _verify_static_pe(binary, mingw_arch_for_preset(preset))
    elif IS_WINDOWS:
        _verify_static_windows(binary)
    else:
        _verify_static_linux(binary, smoke=smoke)
    print("static link verified")


# ---------------------------------------------------------------------------
# verify-imports: every import judged against its floor OSes' export tables
# ---------------------------------------------------------------------------
def _read_imports(preset: str) -> list[PEImport]:
    binary = daemon_binary(preset)
    if not binary.exists():
        sys.exit(f"error: {binary} not found (run `just build {preset}` first)")
    if is_mingw_preset(preset):
        readobj = ensure_mingw_toolchain(quiet=True) / "bin" / "llvm-readobj"
        text = subprocess.run(
            [str(readobj), "--coff-imports", str(binary)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        return pe_imports_readobj(text)
    return pe_imports_dumpbin(_dumpbin(binary, "/imports"))


# Windows 10 / Server 2016, the floor of the MSVC toolset; daemon/CMakeLists.txt
# sets it with /SUBSYSTEM:CONSOLE,10.0 (link.exe's own default is 6.0).
MSVC_PE_STAMP = ("10", "0")
_DUMPBIN_STAMP_RE = re.compile(
    r"^\s+(\d+)\.(\d+) (operating system|subsystem) version\s*$"
)

# What libuv imports natively when it is built without legacy_fallbacks, each
# with its DLL and why. A name missing from the modern build means a fallback
# leaked into it.
LIBUV_NATIVE_IMPORTS: dict[tuple[str, str], str] = {
    ("kernel32.dll", "CancelIoEx"): "per-request I/O cancellation",
    ("kernel32.dll", "CancelSynchronousIo"): "unblocking a thread stuck in I/O",
    ("kernel32.dll", "CompareStringOrdinal"): "case-insensitive environment keys",
    ("kernel32.dll", "CreateSymbolicLinkW"): "fs symlink",
    ("kernel32.dll", "GetFileInformationByHandleEx"): "fs stat and fs readlink",
    ("kernel32.dll", "GetFinalPathNameByHandleW"): "fs realpath",
    ("kernel32.dll", "GetNamedPipeClientProcessId"): "pipe peer pid",
    ("kernel32.dll", "GetNamedPipeServerProcessId"): "pipe peer pid",
    ("kernel32.dll", "GetNativeSystemInfo"): "thread stack page size",
    ("kernel32.dll", "GetQueuedCompletionStatusEx"): "the native poller",
    ("kernel32.dll", "InitOnceExecuteOnce"): "one-time initialisation",
    ("kernel32.dll", "InitializeConditionVariable"): "condition variable",
    ("kernel32.dll", "NeedCurrentDirectoryForExePathW"): "spawn search path",
    ("kernel32.dll", "ReOpenFile"): "fs open of a directory handle",
    ("kernel32.dll", "SetFileCompletionNotificationModes"): "skip-on-success IOCP",
    ("kernel32.dll", "SleepConditionVariableCS"): "condition variable wait",
    ("advapi32.dll", "SystemFunction036"): "RtlGenRandom",
    ("kernel32.dll", "WakeConditionVariable"): "condition variable signal",
}


def pe_stamp_dumpbin(text: str) -> tuple[str, str] | None:
    """The OS and subsystem version `dumpbin /headers` prints, as (major,
    minor); None when the header has neither. Differing versions are an error."""
    found: dict[str, tuple[str, str]] = {}
    for line in text.splitlines():
        if m := _DUMPBIN_STAMP_RE.match(line):
            minor = m.group(2).lstrip("0") or "0"
            found[m.group(3)] = (m.group(1), minor)
    if not found:
        return None
    if len(found) != 2 or len(set(found.values())) != 1:
        sys.exit(f"error: dumpbin /headers: OS and subsystem versions differ: {found}")
    return next(iter(found.values()))


def judge_native_imports(imports: list[PEImport]) -> list[str]:
    have = {(i.dll, i.name) for i in imports}
    return [
        f"{dll}!{name} is not imported ({why}): "
        "a legacy fallback leaked into the modern build"
        for (dll, name), why in LIBUV_NATIVE_IMPORTS.items()
        if (dll, name) not in have
    ]


def judge_msvc_stamp(stamp: tuple[str, str] | None) -> list[str]:
    want = ".".join(MSVC_PE_STAMP)
    if stamp is None:
        return ["dumpbin /headers shows no OS/subsystem version: header not read"]
    if stamp != MSVC_PE_STAMP:
        return [f"OS/subsystem version is {'.'.join(stamp)}, expected {want}"]
    return []


def _dumpbin(binary: Path, option: str) -> str:
    ensure_msvc_env()
    out = subprocess.run(
        [tool("dumpbin"), option, str(binary)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return out.replace("\r", "")


# ntdll's keyed events, by their Nt and Zw names: absent from Windows 2000 and
# undocumented everywhere, and the synchronisation fallbacks do without them.
# They would be looked up at run time, so the whole binary is searched, not the
# import table.
KEYED_EVENT_NAMES: frozenset[str] = frozenset(
    {
        "NtCreateKeyedEvent",
        "NtOpenKeyedEvent",
        "NtReleaseKeyedEvent",
        "NtWaitForKeyedEvent",
        "ZwCreateKeyedEvent",
        "ZwOpenKeyedEvent",
        "ZwReleaseKeyedEvent",
        "ZwWaitForKeyedEvent",
    }
)


def keyed_event_names(data: bytes) -> list[str]:
    """The keyed-event names found in `data`, as ASCII or UTF-16LE."""
    return sorted(
        name
        for name in KEYED_EVENT_NAMES
        if name.encode("ascii") in data or name.encode("utf-16-le") in data
    )


def cmd_verify_imports(preset: str) -> None:
    floors = IMPORT_FLOORS.get(preset)
    if floors is None or (preset == "windows-release" and not IS_WINDOWS):
        sys.exit(
            f"error: verify-imports takes {', '.join(IMPORT_FLOORS)} "
            "(windows-release on Windows only)"
        )
    imports = _read_imports(preset)
    loaded = [(floor, load_floor(floor)) for floor in floors]
    per_dll: dict[str, int] = {}
    for imp in imports:
        per_dll[imp.dll] = per_dll.get(imp.dll, 0) + 1
    print(
        f"verify-imports {preset}: {import_summary(imports)} ("
        + ", ".join(f"{d} {n}" for d, n in sorted(per_dll.items()))
        + ")"
    )
    # Only a dumped table can say which function an ordinal is.
    dumped = next((t for f, t in loaded if isinstance(f, ExportTable)), {})
    ordinals = sorted(import_text(i, dumped) for i in imports if i.ordinal is not None)
    if ordinals:
        print(f"ordinals: {', '.join(ordinals)}")
    errors: list[str] = []
    for floor, table in loaded:
        found = judge_imports(
            imports, table, floor.label, has_ordinals=isinstance(floor, ExportTable)
        )
        if not found:
            print(f"import floor: {floor.label}: pass")
        errors += found
    if is_mingw_preset(preset):
        binary = daemon_binary(preset)
        keyed = keyed_event_names(binary.read_bytes())
        if not keyed:
            print("keyed-event names: none: pass")
        errors += [f"{binary} names {name} (keyed event)" for name in keyed]
    else:
        stamp = pe_stamp_dumpbin(_dumpbin(daemon_binary(preset), "/headers"))
        errors += judge_msvc_stamp(stamp)
        errors += judge_native_imports(imports)
    if errors:
        sys.exit("error: " + "; ".join(errors))
    if preset == "windows-release":
        print(
            f"PE stamp {'.'.join(MSVC_PE_STAMP)}: pass; "
            f"{len(LIBUV_NATIVE_IMPORTS)} native libuv imports present: pass"
        )


# ---------------------------------------------------------------------------
# notices-check: the shipped mingw-w64 notice is the pinned toolchain's
# ---------------------------------------------------------------------------
MINGW_NOTICE_FILE = "COPYING.MinGW-w64-runtime.txt"
MINGW_NOTICE_TITLE = (
    f"mingw-w64 runtime -- {MINGW_NOTICE_FILE} "
    "(taz-windows-x86 and taz-windows-x64-legacy only)"
)
# The line above and below each section title in THIRD_PARTY_NOTICES.
NOTICE_RULE = b"=" * 78 + b"\n"


def mingw_notice_section(toolchain_name: str, text: bytes) -> bytes:
    """The body THIRD_PARTY_NOTICES' mingw-w64 section must have exactly:
    the line naming the pinned toolchain, then its runtime notice."""
    preamble = (
        "\nReproduced verbatim from the pinned llvm-mingw toolchain\n"
        f"({toolchain_name}):\n\n"
    )
    return preamble.encode() + text


def _first_difference(want: bytes, have: bytes) -> str:
    """Where `have` first departs from `want` (which differ), line by line;
    the lines are compared as bytes and shown decoded."""
    want_lines = want.splitlines(keepends=True)
    have_lines = have.splitlines(keepends=True)

    def show(line: bytes) -> str:
        return repr(line.decode(errors="backslashreplace"))

    for number, line in enumerate(want_lines, 1):
        if number > len(have_lines):
            return f"line {number} is missing: expected {show(line)}"
        if have_lines[number - 1] != line:
            got = show(have_lines[number - 1])
            return f"line {number} is {got}, expected {show(line)}"
    extra = have_lines[len(want_lines)]
    return f"extra text after line {len(want_lines)}: {show(extra)}"


def cmd_notices_check() -> None:
    """Fail unless THIRD_PARTY_NOTICES' mingw-w64 section is exactly the line
    naming the pinned toolchain, then that toolchain's runtime notice.

    Compared as bytes: the licence text ships verbatim, trailing blanks
    included. Exactly, so that a notice that loses text upstream is caught
    too.
    """
    toolchain = ensure_mingw_toolchain(quiet=True)
    texts = {
        arch: (
            toolchain / f"{arch}-w64-mingw32" / "share" / "mingw32" / MINGW_NOTICE_FILE
        ).read_bytes()
        for arch in MINGW_ARCHES
    }
    if len(set(texts.values())) != 1:
        sys.exit(
            f"error: the i686 and x86_64 copies of {MINGW_NOTICE_FILE} differ in "
            f"{toolchain}; THIRD_PARTY_NOTICES needs a section for each"
        )
    expected = mingw_notice_section(toolchain.name, texts[MINGW_ARCHES[0]])

    notices = (ROOT / "THIRD_PARTY_NOTICES").read_bytes()
    heading = NOTICE_RULE + MINGW_NOTICE_TITLE.encode() + b"\n" + NOTICE_RULE
    _, found, rest = notices.partition(heading)
    if not found:
        sys.exit(
            f"error: THIRD_PARTY_NOTICES has no section titled {MINGW_NOTICE_TITLE!r}"
        )
    section, following, _ = rest.partition(NOTICE_RULE)
    # A section further down is set off by two blank lines.
    if following:
        expected += b"\n\n"
    if section != expected:
        sys.exit(
            "error: the mingw-w64 section of THIRD_PARTY_NOTICES is not the "
            f"pinned {toolchain.name}'s {MINGW_NOTICE_FILE} (after the line "
            f"naming the toolchain): section {_first_difference(expected, section)}"
        )
    print(f"THIRD_PARTY_NOTICES matches {toolchain.name}'s {MINGW_NOTICE_FILE}")


# ---------------------------------------------------------------------------
# docs-check: the support pages say what the build tables say
# ---------------------------------------------------------------------------
TARGETS_DOC = Path("docs") / "targets.md"
DOCS_ARTIFACTS_MARKER = "<!-- docs-check:artifacts -->"
DOCS_MATRIX_MARKER = "<!-- docs-check:matrix -->"
# Uploads that are not release artifacts end in one of these.
NON_RELEASE_UPLOAD_SUFFIXES = ("-debug", "-tests", "-build", "-staging", "-logs")
ARTIFACT_NAME_RE = re.compile(r"\btaz-(?:linux|windows)-[a-z0-9]+(?:-[a-z0-9]+)*\b")
ARTIFACT_TABLE_HEADER = [
    "Artifact",
    "Preset",
    "Toolchain",
    "Arch",
    "Floor",
    "PE stamp",
    "Import floors",
]


def ci_release_artifacts(workflow: dict[str, Any]) -> set[str]:
    """The release artifact names ci.yml uploads: every upload-artifact name,
    `${{ matrix.KEY }}` expanded over the job's matrix entries, minus the
    debug, build, staging, test-set and log uploads."""
    names: set[str] = set()
    for job in (workflow.get("jobs") or {}).values():
        matrix = (job.get("strategy") or {}).get("matrix") or {}
        entries = matrix.get("include") or [{}]
        for step in job.get("steps", []):
            if not str(step.get("uses", "")).startswith("actions/upload-artifact@"):
                continue
            template = str((step.get("with") or {}).get("name", ""))
            for entry in entries:

                def expand(match: re.Match[str], entry: dict[str, Any] = entry) -> str:
                    return str(entry.get(match.group(1), match.group(0)))

                name = re.sub(r"\$\{\{\s*matrix\.([\w-]+)\s*\}\}", expand, template)
                if ARTIFACT_NAME_RE.fullmatch(name) and not name.endswith(
                    NON_RELEASE_UPLOAD_SUFFIXES
                ):
                    names.add(name)
    return names


def github_slug(heading: str) -> str:
    """The anchor GitHub gives a heading."""
    parts = re.split(r"(`[^`]*`)", heading.strip().lower())
    for i, part in enumerate(parts):
        if len(part) >= 2 and part[0] == part[-1] == "`":
            parts[i] = part[1:-1]  # code keeps every character
        else:
            # Emphasis markers vanish when rendered; an underscore inside a
            # word stays.
            part = part.replace("*", "")
            parts[i] = re.sub(r"(?<![^\W_])_+|_+(?![^\W_])", "", part)
    text = "".join(parts)
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def _markdown_prose(text: str, strip_code: bool = True) -> list[tuple[int, str]]:
    """(line number, line) of `text` outside fenced blocks, inline code removed
    unless `strip_code` is off."""
    lines: list[tuple[int, str]] = []
    fenced = False
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if not fenced:
            lines.append((number, re.sub(r"`[^`]*`", "", line) if strip_code else line))
    return lines


def _heading_anchors(text: str) -> set[str]:
    anchors: set[str] = set()
    seen: dict[str, int] = {}
    for _, line in _markdown_prose(text, strip_code=False):
        match = re.match(r"#{1,6}\s+(.*?)\s*#*\s*$", line)
        if match:
            slug = github_slug(match.group(1))
            count = seen.get(slug, 0)
            seen[slug] = count + 1
            anchors.add(slug if count == 0 else f"{slug}-{count}")
    return anchors


def check_doc_links(root: Path, files: Sequence[Path]) -> list[str]:
    """Errors for every relative link in `files` that names no file, or no
    heading of a markdown file. External links are not fetched."""
    errors: list[str] = []
    for path in files:
        rel = path.relative_to(root).as_posix()
        for number, line in _markdown_prose(path.read_text(encoding="utf-8")):
            for target in re.findall(r"\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)", line):
                if re.match(r"[a-z][a-z0-9+.-]*:", target, re.IGNORECASE):
                    continue
                name, _, anchor = target.partition("#")
                dest = path.parent / name if name else path
                if not dest.exists():
                    errors.append(f"{rel}:{number}: link {target!r}: no such file")
                elif anchor and dest.suffix == ".md":
                    anchors = _heading_anchors(dest.read_text(encoding="utf-8"))
                    if anchor not in anchors:
                        errors.append(
                            f"{rel}:{number}: link {target!r}: "
                            f"{dest.name} has no heading #{anchor}"
                        )
    return errors


def _marked_table(lines: list[str], marker: str) -> tuple[int, list[list[str]]] | None:
    """The first markdown table after `marker`: its first line number
    (1-based) and rows (header first, separator row dropped), cells stripped."""
    for index, line in enumerate(lines):
        if line.strip() != marker:
            continue
        start = index + 1
        while start < len(lines) and not lines[start].lstrip().startswith("|"):
            start += 1
        rows: list[list[str]] = []
        row = start
        while row < len(lines) and lines[row].lstrip().startswith("|"):
            cells = [c.strip() for c in lines[row].strip().strip("|").split("|")]
            if not all(re.fullmatch(r":?-+:?", c) for c in cells):
                rows.append(cells)
            row += 1
        return start + 1, rows
    return None


def check_targets_doc(
    text: str, artifacts: dict[str, str], ci_artifacts: set[str]
) -> list[str]:
    """Errors for docs/targets.md against the build's tables: `artifacts`
    maps preset to artifact name (RELEASE_ARTIFACTS), `ci_artifacts` is what
    ci.yml uploads. The artifact table needs a row per artifact with the PE
    stamp and import-floor labels the build tables give; the matrix has one
    column per artifact; no other artifact is named anywhere."""
    where = TARGETS_DOC.as_posix()
    errors: list[str] = []
    lines = text.splitlines()
    names = set(artifacts.values())
    if names != ci_artifacts:
        errors.append(
            f"{where}: RELEASE_ARTIFACTS {sorted(names)} and the release "
            f"uploads of ci.yml {sorted(ci_artifacts)} differ"
        )

    table = _marked_table(lines, DOCS_ARTIFACTS_MARKER)
    if table is None:
        errors.append(f"{where}: no {DOCS_ARTIFACTS_MARKER} marker")
    else:
        first, rows = table
        if not rows or rows[0] != ARTIFACT_TABLE_HEADER:
            errors.append(
                f"{where}:{first}: artifact table header is "
                f"{rows[0] if rows else []}, expected {ARTIFACT_TABLE_HEADER}"
            )
        by_name: dict[str, tuple[int, list[str]]] = {}
        for offset, row in enumerate(rows[1:], 2):
            at = first + offset  # the separator row sits between header and data
            name = row[0].strip("`")
            if name in by_name:
                errors.append(f"{where}:{at}: {name} appears twice")
            by_name[name] = (at, row)
        for name in sorted(names - by_name.keys()):
            errors.append(f"{where}:{first}: artifact table has no row for {name}")
        for name in sorted(by_name.keys() - names):
            errors.append(
                f"{where}:{by_name[name][0]}: artifact table row {name} is no artifact"
            )
        for preset, name in artifacts.items():
            if name not in by_name:
                continue
            at, row = by_name[name]
            if len(row) != len(ARTIFACT_TABLE_HEADER):
                errors.append(f"{where}:{at}: {name} row has {len(row)} cells")
                continue
            if row[1].strip("`") != preset:
                errors.append(
                    f"{where}:{at}: {name} is built by {preset}, "
                    f"the table says {row[1]}"
                )
            if preset in IMPORT_FLOORS:
                if preset.startswith("mingw-"):
                    arch = "i686" if "i686" in preset else "x86_64"
                    stamp = ".".join(MINGW_PE_STAMP[arch])
                else:
                    stamp = ".".join(MSVC_PE_STAMP)
                labels = [f.label for f in IMPORT_FLOORS[preset]]
            else:
                stamp, labels = "n/a", ["n/a"]
            if row[5] != stamp:
                errors.append(
                    f"{where}:{at}: {name} has PE stamp {stamp}, "
                    f"the table says {row[5]}"
                )
            have = [c.strip() for c in re.split(r"<br\s*/?>", row[6])]
            if have != labels:
                errors.append(
                    f"{where}:{at}: {name} import floors are {labels}, "
                    f"the table says {have}"
                )

    matrix = _marked_table(lines, DOCS_MATRIX_MARKER)
    if matrix is None:
        errors.append(f"{where}: no {DOCS_MATRIX_MARKER} marker")
    else:
        first, rows = matrix
        columns = [c.strip("`") for c in rows[0][1:]] if rows else []
        for name in sorted(names - set(columns)):
            errors.append(f"{where}:{first}: matrix has no column for {name}")
        for name in columns:
            if name not in names:
                errors.append(f"{where}:{first}: matrix column {name} is no artifact")
        for offset, row in enumerate(rows[1:], 2):
            if len(row) != len(columns) + 1:
                errors.append(
                    f"{where}:{first + offset}: matrix row {row[0]!r} has "
                    f"{len(row) - 1} cells for {len(columns)} artifacts"
                )

    for number, line in enumerate(lines, 1):
        for name in ARTIFACT_NAME_RE.findall(line):
            if name not in names:
                errors.append(f"{where}:{number}: {name} is no release artifact")
    return errors


def cmd_docs_check() -> None:
    """Fail unless docs/targets.md matches the build tables and every relative
    link in README.md and docs/*.md resolves."""
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    errors = check_targets_doc(
        (ROOT / TARGETS_DOC).read_text(encoding="utf-8"),
        RELEASE_ARTIFACTS,
        ci_release_artifacts(workflow),
    )
    files = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
    errors += check_doc_links(ROOT, files)
    if errors:
        sys.exit("error: docs-check:\n  " + "\n  ".join(errors))
    print(
        f"docs-check: {TARGETS_DOC.as_posix()} and the links of {len(files)} files pass"
    )


# ---------------------------------------------------------------------------
# release-bundle
# ---------------------------------------------------------------------------
RELEASE_ARTIFACTS = {
    "linux-musl-release": "taz-linux-x64",
    "linux-musl-i686-release": "taz-linux-i686",
    "linux-musl-aarch64-release": "taz-linux-aarch64",
    "windows-release": "taz-windows-x64",
    "mingw-i686-release": "taz-windows-x86",
    "mingw-x86_64-release": "taz-windows-x64-legacy",
}


def cmd_release_bundle(preset: str) -> None:
    artifact = RELEASE_ARTIFACTS.get(preset)
    if artifact is None:
        sys.exit(
            f"error: {preset} is not a release preset "
            f"(expected one of {sorted(RELEASE_ARTIFACTS)})"
        )

    binary = daemon_binary(preset)
    if not binary.exists():
        sys.exit(f"error: {binary} not found (run `just build {preset}` first)")

    out_dir = ROOT / "out" / "release" / artifact
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)

    shutil.copy2(binary, out_dir / binary.name)
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    # Bytes, not text: on Windows text mode would write CRLF, which older
    # `sha256sum -c` (coreutils 8.x) rejects.
    (out_dir / f"{binary.name}.sha256").write_bytes(
        f"{digest}  {binary.name}\n".encode()
    )
    shutil.copy2(ROOT / "LICENSE", out_dir / "LICENSE")
    shutil.copy2(ROOT / "THIRD_PARTY_NOTICES", out_dir / "THIRD_PARTY_NOTICES")
    print(f"wrote {out_dir.relative_to(ROOT)}")


def cmd_verify_release_bundle(preset: str) -> None:
    artifact = RELEASE_ARTIFACTS.get(preset)
    if artifact is None:
        sys.exit(
            f"error: {preset} is not a release preset "
            f"(expected one of {sorted(RELEASE_ARTIFACTS)})"
        )

    out_dir = ROOT / "out" / "release" / artifact
    binary_name = daemon_binary(preset).name
    binary = out_dir / binary_name
    if not binary.exists():
        sys.exit(
            f"error: {binary} not found (run `just release-bundle {preset}` first)"
        )

    sha256_file = out_dir / f"{binary_name}.sha256"
    if not sha256_file.exists():
        sys.exit(f"error: {sha256_file} missing from shipped artifact")
    expected_line = (
        f"{hashlib.sha256(binary.read_bytes()).hexdigest()}  {binary_name}\n"
    )
    if sha256_file.read_bytes().decode() != expected_line:
        sys.exit(
            f"error: {sha256_file} does not match {binary} (corrupt or stale digest)"
        )

    for name in ("LICENSE", "THIRD_PARTY_NOTICES"):
        shipped = out_dir / name
        if not shipped.exists():
            sys.exit(f"error: {shipped} missing from shipped artifact")
        if shipped.read_bytes() != (ROOT / name).read_bytes():
            sys.exit(f"error: {shipped} does not match the repo's {name} (stale copy)")

    print(f"verified {out_dir.relative_to(ROOT)}")


# ---------------------------------------------------------------------------
# smoke-prebuilt: run a cross-built tazd.exe where it can run (Windows)
# ---------------------------------------------------------------------------
def project_version() -> str:
    """The daemon's version, as `project(... VERSION x.y.z ...)` declares it."""
    text = (ROOT / "daemon" / "CMakeLists.txt").read_text(encoding="utf-8")
    m = re.search(r"\bproject\s*\([^)]*?\bVERSION\s+(\d+(?:\.\d+)+)", text, re.S)
    if m is None:
        sys.exit("error: no project(... VERSION ...) in daemon/CMakeLists.txt")
    return m.group(1)


def git_short_head() -> str:
    result = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        sys.exit("error: git rev-parse --short HEAD failed")
    return result.stdout.strip()


def smoke_prebuilt_verdict(output: str, version: str, head: str) -> str | None:
    """None when `output` is `tazd <version> (<head>)`, else why it is not.

    A forced-fallbacks build prints a second line and fails here: it reports
    Windows XP on every host, so it is never a binary to ship.

    The hash compares by prefix (both at least 7 characters) because
    `--short` lengthens on ambiguity; a different hash is a stale binary.
    """
    m = re.fullmatch(r"tazd (\S+) \(([0-9a-f]+)\)", output.strip())
    if m is None:
        return f"unexpected --version output: {output.strip()!r}"
    if m.group(1) != version:
        return f"version {m.group(1)} != {version}"
    built = m.group(2)
    if min(len(built), len(head)) < 7 or not (
        built.startswith(head) or head.startswith(built)
    ):
        return f"binary built at {built}, checkout is at {head} (rebuild the preset)"
    return None


def cmd_smoke_prebuilt(preset: str) -> None:
    if not IS_WINDOWS:
        sys.exit(
            "error: smoke-prebuilt runs a Windows tazd.exe; from here: "
            f"just win --with-build {preset} smoke-prebuilt {preset}"
        )
    binary = daemon_binary(preset)
    if not binary.exists():
        sys.exit(f"error: {binary} not found (copy it with `just win --with-build`)")
    try:
        result = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        sys.exit(f"error: {binary} --version did not finish in 30 s")
    output = result.stdout.strip()
    print(output)
    if result.returncode != 0:
        sys.exit(f"error: {binary} --version exited {result.returncode}")
    if why := smoke_prebuilt_verdict(output, project_version(), git_short_head()):
        sys.exit(f"error: {why}")
    print(f"smoke-prebuilt {preset}: pass")


def _stage_passed(action: Callable[[], object]) -> bool:
    """Run one stage of test-prebuilt, turning its exit into a verdict (the
    SYSTEM lane exits even when it passes) after printing why it failed."""
    try:
        action()
    except SystemExit as e:
        if e.code in (None, 0):
            return True
        reason = e.code if isinstance(e.code, str) else f"error: exit {e.code}"
        print(reason, file=sys.stderr, flush=True)
        return False
    except Exception:
        traceback.print_exc()
        return False
    return True


# Time limits of test-prebuilt's stages that have none of their own (the
# SYSTEM lane takes --timeout, and each libuv test run has its own): several
# times what they take on the VM (15 s, under 1 s, 205 s), so that a hang
# still leaves the later stages their time within CI's 35-minute job.
PREBUILT_STAGE_TIMEOUTS = {"taz_tests": 300, "format": 60, "test-py": 900}


def cmd_test_prebuilt(preset: str, *, libuv: Sequence[str], timeout: int) -> None:
    """Run every suite against a mingw preset's tree that Linux cross-built at
    HEAD: nothing is built here. Each stage runs whatever the ones before it
    did, so that one run reports them all."""
    if not is_mingw_preset(preset):
        names = ", ".join(f"mingw-{arch}-release" for arch in MINGW_ARCHES)
        sys.exit(f"error: test-prebuilt takes a mingw preset ({names})")
    if not IS_WINDOWS:
        sys.exit(
            "error: test-prebuilt runs Windows binaries; from here: "
            f"{win_test_prebuilt_command(preset)}"
        )
    if why := build_tree_problem(preset, libuv):
        sys.exit(f"error: {why}")
    tree = build_tree_dir(preset)
    tests = tree / "tests"
    daemon = daemon_binary(preset)
    limits = PREBUILT_STAGE_TIMEOUTS
    stages: list[tuple[str, Callable[[], object]]] = [
        # From their own directory, as ctest runs them.
        (
            "taz_tests",
            lambda: run_bounded(
                [tests / "taz_tests.exe"],
                cwd=tests,
                timeout=limits["taz_tests"],
                strays=tree,
            ),
        ),
        (
            "format",
            lambda: run_bounded(
                [tests / "taz_test_format.exe"],
                cwd=tests,
                timeout=limits["format"],
                strays=tree,
            ),
        ),
        (
            "test-py",
            lambda: run_bounded(
                [sys.executable, "-m", "pytest", f"--daemon={daemon}"],
                timeout=limits["test-py"],
                strays=tree,
            ),
        ),
        ("test-py-system", lambda: cmd_test_py_system(daemon, timeout, [])),
    ]
    stock_results = LIBUV_TEST_TREE / preset / "stock" / "results.json"
    for i, variant in enumerate(libuv):
        # Stock is the arch's baseline, once it has run in this call.
        baseline = stock_results if "stock" in libuv[:i] else None
        stages.append(
            (
                f"libuv {variant}",
                partial(
                    cmd_libuv_test,
                    variant,
                    build_only=False,
                    baseline=baseline,
                    jobs=None,
                    preset=preset,
                ),
            )
        )
    failed: list[str] = []
    summary: list[str] = []
    for name, action in stages:
        print(f"test-prebuilt {preset}: {name} ...", flush=True)
        start = time.monotonic()
        passed = _stage_passed(action)
        if not passed:
            failed.append(name)
        verdict = "pass" if passed else "FAIL"
        seconds = time.monotonic() - start
        summary.append(f"test-prebuilt {preset}: {name} {verdict} ({seconds:.0f}s)")
        print(summary[-1], flush=True)
    # The verdicts again, together, below the suites' own output.
    print("\n".join(["", *summary]), flush=True)
    if failed:
        sys.exit(
            f"error: test-prebuilt {preset}: {len(failed)} of {len(stages)} stages "
            f"failed: {', '.join(failed)}"
        )
    print(f"test-prebuilt {preset}: all {len(stages)} stages passed")


def parse_libuv_variants(values: Sequence[str]) -> list[str]:
    """`--libuv`'s variants, comma- or space-separated, in the order given."""
    names = [name for value in values for name in value.split(",") if name]
    if not names or set(names) - set(LIBUV_TEST_VARIANT_NAMES):
        sys.exit(
            f"error: --libuv takes {', '.join(LIBUV_TEST_VARIANT_NAMES)} "
            f"(comma-separated), not {' '.join(values)!r}"
        )
    return list(dict.fromkeys(names))


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="dev.py", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("cmake", help="run cmake ARGS... (handled before argparse)")
    sub.add_parser("ctest", help="run ctest ARGS... (handled before argparse)")
    sub.add_parser("conan-profiles")
    p = sub.add_parser("musl-toolchain")
    p.add_argument("--print", dest="print_only", action="store_true")
    p.add_argument("--print-key", dest="print_key", action="store_true")
    p.add_argument(
        "arch", nargs="?", default=DEFAULT_MUSL_ARCH, choices=sorted(MUSL_TOOLCHAINS)
    )
    p = sub.add_parser("mingw-toolchain")
    p.add_argument("--print", dest="print_only", action="store_true")
    p.add_argument("--print-key", dest="print_key", action="store_true")
    p = sub.add_parser("libuv-patches")
    p.add_argument(
        "mode", nargs="?", default="import", choices=["import", "export", "check"]
    )
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("libuv-test")
    p.add_argument("variant", choices=LIBUV_TEST_VARIANT_NAMES)
    p.add_argument("--build-only", action="store_true")
    p.add_argument("--baseline", type=Path)
    p.add_argument("--jobs", type=int)
    p.add_argument("--preset")
    p = sub.add_parser("libuv-imports")
    p.add_argument("variant")
    p = sub.add_parser("deps")
    p.add_argument("preset")
    p = sub.add_parser("lock-deps")
    p.add_argument("preset")
    p = sub.add_parser("configure")
    p.add_argument("preset")
    p = sub.add_parser("build")
    p.add_argument("preset")
    p = sub.add_parser("conan-cache-key")
    p.add_argument("preset")
    p = sub.add_parser("conan-cache-trim")
    p.add_argument("preset", nargs="?", default="linux-debug")
    p = sub.add_parser("proto")
    p.add_argument("--check", action="store_true")
    p = sub.add_parser("clang-format")
    p.add_argument("--check", action="store_true")
    p = sub.add_parser("clang-tidy")
    p.add_argument("--build-dir", type=Path, required=True)
    sub.add_parser("cppcheck")
    sub.add_parser("check-formats")
    sub.add_parser("notices-check")
    sub.add_parser("docs-check")
    p = sub.add_parser("cmake-format")
    p.add_argument("--check", action="store_true")
    sub.add_parser("proto-breaking")
    p = sub.add_parser("valgrind")
    p.add_argument("--build-dir", type=Path, required=True)
    p = sub.add_parser("valgrind-py")
    p.add_argument("--daemon", type=Path, required=True)
    sub.add_parser(
        "test-py-system", help="run the SYSTEM lane (handled before argparse)"
    )
    p = sub.add_parser("coverage")
    p.add_argument("--build-dir", type=Path, required=True)
    p = sub.add_parser("fuzz")
    p.add_argument("--build-dir", type=Path, required=True)
    p.add_argument("--seconds", type=int, default=60)
    sub.add_parser("doctor")
    sub.add_parser("clean")
    p = sub.add_parser("verify-imports")
    p.add_argument("preset")
    sub.add_parser("export-tables")
    p = sub.add_parser("verify-static")
    p.add_argument("preset")
    p.add_argument(
        "--no-smoke",
        action="store_true",
        help="skip the FROM-scratch run smoke test (which executes the binary); "
        "readelf static checks still run. For cross-built binaries this host "
        "cannot execute, e.g. aarch64 on x86_64.",
    )
    sub.add_parser(
        "test-remote-local", help="run tests/remote against a local loopback tazd"
    )
    sub.add_parser(
        "test-remote-container", help="run tests/remote against a FROM scratch tazd"
    )
    p = sub.add_parser("smoke-prebuilt")
    p.add_argument("preset")
    p = sub.add_parser("test-prebuilt")
    p.add_argument("preset")
    p.add_argument("--libuv", nargs="+", default=list(TEST_PREBUILT_LIBUV_DEFAULT))
    p.add_argument("--timeout", type=int, default=SYSTEM_LANE_TIMEOUT)
    sub.add_parser("remove-leftover-service")
    p = sub.add_parser("test-c-guard")
    p.add_argument("preset")
    p = sub.add_parser("release-bundle")
    p.add_argument("preset")
    p = sub.add_parser("verify-release-bundle")
    p.add_argument("preset")

    raw = list(sys.argv[1:] if argv is None else argv)
    # `cmake` forwards everything verbatim; argparse's REMAINDER would swallow
    # leading options such as `-S`, so dispatch it before parsing.
    if raw and raw[0] in {"cmake", "ctest"}:
        cmd_passthrough(raw[0], raw[1:])
        return
    # Likewise test-py-system, whose pytest arguments may start with a flag.
    if raw and raw[0] == "test-py-system":
        cmd_test_py_system(*split_system_lane_args(raw[1:]))
        return

    # test-remote-local / test-remote-container end in pytest arguments, which
    # may start with a flag.
    if raw and raw[0] == "test-remote-local":
        if len(raw) < 2:
            sys.exit("usage: test-remote-local TAZD [PYTEST ARGS...]")
        cmd_test_remote_local(Path(raw[1]), raw[2:])
        return
    if raw and raw[0] == "test-remote-container":
        rest = raw[1:]
        preset = (
            rest.pop(0)
            if rest and not rest[0].startswith("-")
            else "linux-musl-release"
        )
        cmd_test_remote_container(preset, rest)
        return

    args = parser.parse_args(raw)
    match args.command:
        case "conan-profiles":
            cmd_conan_profiles()
        case "musl-toolchain":
            cmd_musl_toolchain(
                arch=args.arch, print_only=args.print_only, print_key=args.print_key
            )
        case "mingw-toolchain":
            cmd_mingw_toolchain(print_only=args.print_only, print_key=args.print_key)
        case "libuv-patches":
            cmd_libuv_patches(args.mode, force=args.force)
        case "libuv-test":
            cmd_libuv_test(
                args.variant,
                build_only=args.build_only,
                baseline=args.baseline,
                jobs=args.jobs,
                preset=args.preset,
            )
        case "libuv-imports":
            cmd_libuv_imports(args.variant)
        case "deps":
            cmd_deps(args.preset)
        case "lock-deps":
            cmd_lock_deps(args.preset)
        case "configure":
            cmd_configure(args.preset)
        case "build":
            cmd_build(args.preset)
        case "conan-cache-key":
            cmd_conan_cache_key(args.preset)
        case "conan-cache-trim":
            cmd_conan_cache_trim(args.preset)
        case "proto":
            cmd_proto(args.check)
        case "clang-format":
            cmd_clang_format(args.check)
        case "clang-tidy":
            cmd_clang_tidy(args.build_dir.resolve())
        case "cppcheck":
            cmd_cppcheck()
        case "check-formats":
            cmd_check_formats()
        case "notices-check":
            cmd_notices_check()
        case "docs-check":
            cmd_docs_check()
        case "cmake-format":
            cmd_cmake_format(args.check)
        case "proto-breaking":
            cmd_proto_breaking()
        case "valgrind":
            cmd_valgrind(args.build_dir.resolve())
        case "valgrind-py":
            cmd_valgrind_py(args.daemon.resolve())
        case "coverage":
            cmd_coverage(args.build_dir.resolve())
        case "fuzz":
            cmd_fuzz(args.build_dir.resolve(), args.seconds)
        case "doctor":
            cmd_doctor()
        case "clean":
            cmd_clean()
        case "verify-imports":
            cmd_verify_imports(args.preset)
        case "export-tables":
            cmd_export_tables()
        case "verify-static":
            cmd_verify_static(args.preset, smoke=not args.no_smoke)
        case "test-prebuilt":
            cmd_test_prebuilt(
                args.preset,
                libuv=parse_libuv_variants(args.libuv),
                timeout=args.timeout,
            )
        case "remove-leftover-service":
            cmd_remove_leftover_service()
        case "test-c-guard":
            cmd_test_c_guard(args.preset)
        case "smoke-prebuilt":
            cmd_smoke_prebuilt(args.preset)
        case "release-bundle":
            cmd_release_bundle(args.preset)
        case "verify-release-bundle":
            cmd_verify_release_bundle(args.preset)


if __name__ == "__main__":
    main()
