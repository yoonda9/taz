"""PROCESS_LIST, PROCESS_INFO, PROCESS_KILL and PROCESS_MONITOR."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Iterator

import pytest
from taz.c3 import TazClient, TazError
from taz.v1 import common_pb2

from .conftest import RemoteTarget

WAIT = 20.0
# Linux truncates a process name to 15 characters; this prefix fits.
SLEEPER_KEY = "taz_test_sleep"


@pytest.fixture
def sleeper(client: TazClient, remote: RemoteTarget) -> Iterator[int]:
    """A running sleeper, started detached; it is killed again afterwards."""
    task = client.task.detach(client.command.exec, remote.exe("taz_test_sleeper"))
    try:
        yield task.pid
    finally:
        with contextlib.suppress(TazError):
            client.task.cancel(task.task_id)


def _wait_gone(client: TazClient, pid: int) -> None:
    deadline = time.monotonic() + WAIT
    while True:
        try:
            client.process.info(pid)
        except TazError as exc:
            assert exc.code == common_pb2.ERROR_CODE_NOT_FOUND
            return
        assert time.monotonic() < deadline, f"pid {pid} is still there"
        time.sleep(0.1)


def test_list_contains_the_sleeper(client: TazClient, sleeper: int) -> None:
    pids = {p.pid for p in client.process.list(filter=SLEEPER_KEY)}
    assert sleeper in pids


def test_list_filter_is_a_substring_match(client: TazClient, sleeper: int) -> None:
    assert client.process.list(filter="no-such-process-name-zz") == []
    everything = {p.pid for p in client.process.list()}
    assert sleeper in everything


def test_info_describes_the_sleeper(
    client: TazClient, remote: RemoteTarget, sleeper: int
) -> None:
    info = client.process.info(sleeper)
    assert info.pid == sleeper
    assert info.name.startswith(SLEEPER_KEY)
    assert info.start_time > 0
    if remote.is_windows and not remote.at_least(6, 3):
        # The daemon reads it with NtQueryInformationProcess class 60
        # (ProcessCommandLineInformation), which 8.1 introduced.
        assert info.command_line == ""
    else:
        assert remote.scratch in info.command_line


def test_info_on_a_process_the_daemon_did_not_start(
    client: TazClient, remote: RemoteTarget
) -> None:
    """System on Windows, pid 1 on Linux. On older Windows this is the
    reduced-access OpenProcess path: data or PERMISSION_DENIED, never INTERNAL."""
    if remote.is_windows:
        system = [
            p.pid for p in client.process.list(filter="System") if p.name == "System"
        ]
        if not system:
            pytest.skip("the target lists no process named System")
        pid = system[0]
    else:
        pid = 1
    try:
        info = client.process.info(pid)
    except TazError as exc:
        assert exc.code == common_pb2.ERROR_CODE_PERMISSION_DENIED, exc
    else:
        assert info.pid == pid


def test_info_unknown_pid(client: TazClient) -> None:
    with pytest.raises(TazError) as exc:
        client.process.info(0x7FFFFFF0)
    assert exc.value.code == common_pb2.ERROR_CODE_NOT_FOUND


def test_kill_removes_the_process(client: TazClient, sleeper: int) -> None:
    assert client.process.kill(sleeper) is True
    _wait_gone(client, sleeper)


def test_kill_unknown_pid(client: TazClient) -> None:
    with pytest.raises(TazError) as exc:
        client.process.kill(0x7FFFFFF0)
    assert exc.value.code == common_pb2.ERROR_CODE_NOT_FOUND


def test_monitor_reports_live_then_exit(client: TazClient, sleeper: int) -> None:
    stream = client.process.monitor(sleeper, 200, max_wait=WAIT)
    first = next(stream)
    assert first.info.pid == sleeper
    assert not first.exited
    assert client.process.kill(sleeper) is True
    deadline = time.monotonic() + WAIT
    last = first
    while not stream.ended:
        assert time.monotonic() < deadline, "monitor never reported the exit"
        last = next(stream)
    assert last.exited
    assert last.reason == "exited"


def test_monitor_unknown_pid(client: TazClient) -> None:
    stream = client.process.monitor(0x7FFFFFF0, 200, max_wait=WAIT)
    with pytest.raises(TazError) as exc:
        next(stream)
    assert exc.value.code == common_pb2.ERROR_CODE_NOT_FOUND
