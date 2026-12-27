"""Session setup for the remote suite.

Everything here talks to the target through the protocol only. Expectations
come from what the target reports (its platform and OS version), never from
the machine running pytest.
"""

from __future__ import annotations

import contextlib
import re
import secrets
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import NoReturn

import pytest
from taz.c3 import TazClient, TazError
from taz.v1 import common_pb2, daemon_control_pb2

from ._target import linux_machine_arch, parse_remote_target, windows_machine_arch

HELPERS = (
    "taz_test_echo",
    "taz_test_sleeper",
    "taz_test_exiter",
    "taz_test_treeparent",
)
CONNECT_TIMEOUT = 30.0
# How long a helper the suite stopped may take to exit before it counts as left
# running: a kill or a disconnect's cleanup is not instant on a slow target.
LEFTOVER_GRACE = 15.0

_WIN_VER = re.compile(r"\[Version (\d+)\.(\d+)\.(\d+)", re.IGNORECASE)
_NUM = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")


@dataclass(frozen=True)
class RemoteTarget:
    host: str
    port: int
    version: str
    build: str
    platform: str
    os: str
    os_version: tuple[int, int, int]
    os_text: str
    protocol_minor: int
    # None from a daemon older than protocol 1.1.
    host_info: daemon_control_pb2.HostInfo | None
    # The hardware arch as the target itself reports it; None if it cannot.
    machine: str | None
    scratch: str
    sep: str
    helpers: dict[str, str] = field(default_factory=dict)

    @property
    def is_windows(self) -> bool:
        return self.os == "windows"

    def path(self, *parts: str) -> str:
        return self.sep.join((self.scratch, *parts))

    def exe(self, name: str) -> str:
        """The remote path of an uploaded helper."""
        return self.helpers[name]

    def at_least(self, major: int, minor: int, build: int = 0) -> bool:
        return self.os_version >= (major, minor, build)


@dataclass(frozen=True)
class _Probe:
    version: str
    build: str
    platform: str
    os_version: tuple[int, int, int]
    os_text: str
    protocol_minor: int
    host_info: daemon_control_pb2.HostInfo | None
    machine: str | None


_probes: dict[str, _Probe] = {}


def _usage(message: str) -> NoReturn:
    """Stop the whole run with one message, not one error per row."""
    pytest.exit(message, returncode=pytest.ExitCode.USAGE_ERROR)


def _target_of(config: pytest.Config) -> tuple[str, int]:
    spec = config.getoption("--remote")
    if not spec:
        _usage("tests/remote needs --remote HOST:PORT")
    try:
        return parse_remote_target(spec)
    except ValueError as exc:
        _usage(f"--remote: {exc}")


def _check_options(config: pytest.Config) -> tuple[str, Path]:
    tmp = config.getoption("--remote-tmp")
    helper_dir = config.getoption("--remote-helpers")
    if not tmp or not helper_dir:
        _usage("--remote needs --remote-tmp and --remote-helpers")
    local = Path(helper_dir)
    if not local.is_dir():
        _usage(f"--remote-helpers {helper_dir}: no such directory")
    for name in HELPERS:
        _find_helper(local, name)
    return tmp, local


def _probe(config: pytest.Config) -> _Probe:
    spec = config.getoption("--remote")
    if spec not in _probes:
        host, port = _target_of(config)
        try:
            with TazClient(host, port, timeout=CONNECT_TIMEOUT) as client:
                client.ping()
                cap = client.capabilities()
                info = client.version()
                is_windows = info.platform.startswith("windows/")
                os_version, os_text = _probe_os(client, is_windows)
                machine = _probe_machine(client, is_windows)
        except (OSError, TazError, RuntimeError) as exc:
            _usage(f"cannot use the tazd at {spec}: {exc}")
        _probes[spec] = _Probe(
            version=info.version,
            build=info.build,
            platform=info.platform,
            os_version=os_version,
            os_text=os_text,
            protocol_minor=cap.protocol_minor,
            host_info=info.host_info if info.HasField("host_info") else None,
            machine=machine,
        )
    return _probes[spec]


def pytest_report_header(config: pytest.Config) -> str | None:
    spec = config.getoption("--remote")
    if not spec:
        return None
    _check_options(config)
    probe = _probe(config)
    return (
        f"remote tazd {spec}: tazd {probe.version}, {probe.platform}, {probe.os_text}"
    )


def _probe_os(client: TazClient, is_windows: bool) -> tuple[tuple[int, int, int], str]:
    if is_windows:
        result = client.command.exec("cmd", args=["/c", "ver"], timeout_ms=30000)
        text = result.stdout.decode("utf-8", "replace").strip()
        m = _WIN_VER.search(text)
        if m is None:
            m2 = _NUM.search(text)
            if m2 is None:
                raise RuntimeError(f"cannot parse `ver` output: {text!r}")
            return (int(m2[1]), int(m2[2]), int(m2[3] or 0)), text
        return (int(m[1]), int(m[2]), int(m[3])), text
    with tempfile.TemporaryDirectory(prefix="taz-remote-probe-") as tmp:
        dst = Path(tmp) / "osrelease"
        client.file.get("/proc/sys/kernel/osrelease", str(dst))
        text = dst.read_text().strip()
    m3 = _NUM.search(text)
    if m3 is None:
        raise RuntimeError(f"cannot parse osrelease: {text!r}")
    return (int(m3[1]), int(m3[2]), int(m3[3] or 0)), text


def _probe_machine(client: TazClient, is_windows: bool) -> str | None:
    if is_windows:
        result = client.command.exec(
            "cmd",
            args=["/c", "echo %PROCESSOR_ARCHITEW6432%;%PROCESSOR_ARCHITECTURE%"],
            timeout_ms=30000,
        )
        return windows_machine_arch(result.stdout.decode("utf-8", "replace"))
    with tempfile.TemporaryDirectory(prefix="taz-remote-probe-") as tmp:
        dst = Path(tmp) / "arch"
        try:
            client.file.get("/proc/sys/kernel/arch", str(dst))
        except TazError as exc:
            if exc.code != common_pb2.ERROR_CODE_NOT_FOUND:
                raise
            return None  # a kernel before 6.1
        return linux_machine_arch(dst.read_text())


def _find_helper(directory: Path, name: str) -> Path:
    for candidate in (directory / name, directory / f"{name}.exe"):
        if candidate.is_file():
            return candidate
    _usage(f"--remote-helpers {directory}: no {name}[.exe]")


def _leftovers(client: TazClient, target: RemoteTarget) -> list[int]:
    found: list[int] = []
    for name in HELPERS:
        remote = target.helpers[name]
        base = remote.rsplit(target.sep, 1)[-1]
        key = base if target.is_windows else base[:15]
        for proc in client.process.list(filter=key):
            try:
                cmdline = client.process.info(proc.pid).command_line
            except TazError as exc:
                if exc.code == common_pb2.ERROR_CODE_NOT_FOUND:
                    continue  # exited between the list and the lookup
                found.append(proc.pid)
                continue
            if not cmdline or target.scratch in cmdline:
                found.append(proc.pid)
    return found


def _settled_leftovers(client: TazClient, target: RemoteTarget) -> list[int]:
    """The helpers still running once LEFTOVER_GRACE has passed."""
    deadline = time.monotonic() + LEFTOVER_GRACE
    left = _leftovers(client, target)
    while left and time.monotonic() < deadline:
        time.sleep(0.5)
        left = _leftovers(client, target)
    return left


def _stop(client: TazClient, pids: list[int]) -> None:
    """Kill each pid and wait for it to go: Windows refuses to delete a
    running program, so the scratch directory cannot go before them."""
    for pid in pids:
        with contextlib.suppress(TazError):
            client.process.kill(pid)
    deadline = time.monotonic() + LEFTOVER_GRACE
    for pid in pids:
        while time.monotonic() < deadline:
            try:
                client.process.info(pid)
            except TazError:
                break
            time.sleep(0.2)


@pytest.fixture(scope="session")
def remote(request: pytest.FixtureRequest) -> Iterator[RemoteTarget]:
    config = request.config
    tmp, local_helpers = _check_options(config)
    host, port = _target_of(config)
    probe = _probe(config)
    os_name = probe.platform.split("/", 1)[0]
    is_windows = os_name == "windows"

    with TazClient(host, port, timeout=CONNECT_TIMEOUT) as client:
        client.ping()
        sep = "\\" if is_windows else "/"
        scratch = sep.join((tmp.rstrip("/\\"), f"taz-remote-{secrets.token_hex(4)}"))
        client.directory.make(scratch)
        helpers: dict[str, str] = {}
        try:
            for name in HELPERS:
                src = _find_helper(local_helpers, name)
                dst = sep.join((scratch, name + (".exe" if is_windows else "")))
                client.file.put(str(src), dst, permissions=0o755)
                if not is_windows:
                    client.file.chmod(dst, 0o755)
                helpers[name] = dst
        except BaseException:
            client.directory.remove(scratch, recursive=True)
            raise
        target = RemoteTarget(
            host=host,
            port=port,
            version=probe.version,
            build=probe.build,
            platform=probe.platform,
            os=os_name,
            os_version=probe.os_version,
            os_text=probe.os_text,
            protocol_minor=probe.protocol_minor,
            host_info=probe.host_info,
            machine=probe.machine,
            scratch=scratch,
            sep=sep,
            helpers=helpers,
        )
        problems: list[str] = []
        try:
            yield target
        finally:
            # A fresh connection: the RESTART row drops the session's one.
            with TazClient(host, port, timeout=CONNECT_TIMEOUT) as last:
                left = _settled_leftovers(last, target)
                if left:
                    problems.append(
                        f"processes left running from {scratch}: pids {sorted(left)}"
                        " (killed)"
                    )
                    _stop(last, left)
                try:
                    last.directory.remove(scratch, recursive=True)
                except TazError as exc:
                    problems.append(f"cannot remove {scratch}: {exc}")
                last.ping()
        if problems:
            pytest.fail("; ".join(problems), pytrace=False)


@pytest.fixture
def client(remote: RemoteTarget) -> Iterator[TazClient]:
    with TazClient(remote.host, remote.port, timeout=CONNECT_TIMEOUT) as c:
        yield c


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Run the RESTART rows last, and only on request."""
    restart = [i for i in items if i.path.name == "test_zz_restart.py"]
    if not restart:
        return
    if not config.getoption("--remote-restart"):
        config.hook.pytest_deselected(items=restart)
        items[:] = [i for i in items if i not in restart]
        return
    items[:] = [i for i in items if i not in restart] + restart
