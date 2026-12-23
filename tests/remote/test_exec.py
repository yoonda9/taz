"""COMMAND_EXEC, DETACH, TASK_STATUS and TASK_CANCEL on the target."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from taz.c3 import TazClient, TazError
from taz.c3.task import TaskState
from taz.v1 import common_pb2

from .conftest import RemoteTarget

WAIT = 15.0


def _echo(remote: RemoteTarget) -> str:
    return remote.exe("taz_test_echo")


def _norm(remote: RemoteTarget, path: str) -> str:
    """Compare paths by the target's own rules only."""
    text = path.rstrip("\r\n")
    if remote.is_windows:
        return text.replace("/", "\\").rstrip("\\").casefold()
    return text.rstrip("/")


def _until(what: str, probe: Callable[[], bool], timeout: float = WAIT) -> None:
    deadline = time.monotonic() + timeout
    while not probe():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.1)


def _gone(client: TazClient, pid: int) -> bool:
    try:
        client.process.info(pid)
    except TazError as exc:
        return exc.code == common_pb2.ERROR_CODE_NOT_FOUND
    return False


def _settled(client: TazClient, task_id: int) -> TaskState:
    state = client.task.status(task_id).state
    deadline = time.monotonic() + WAIT
    while state == TaskState.RUNNING:
        assert time.monotonic() < deadline, "task never left RUNNING"
        time.sleep(0.1)
        state = client.task.status(task_id).state
    return state


@pytest.fixture
def restore_output_cap(client: TazClient, remote: RemoteTarget) -> Iterator[None]:
    before = client.config_get(keys=["exec.max_output_bytes"])
    try:
        yield
    finally:
        with TazClient(remote.host, remote.port, timeout=30.0) as fresh:
            result = fresh.config_update(before)
        assert not result.rejected, f"config not restored: {list(result.rejected)}"


def test_exit_status(client: TazClient, remote: RemoteTarget) -> None:
    result = client.command.exec(_echo(remote), args=["exit", "3"])
    assert result.exit_code == 3
    assert result.stdout == b""
    assert not result.timed_out


def test_exit_zero(client: TazClient, remote: RemoteTarget) -> None:
    assert client.command.exec(remote.exe("taz_test_exiter"), ["0"]).exit_code == 0
    assert client.command.exec(remote.exe("taz_test_exiter"), ["7"]).exit_code == 7


def test_argv_round_trip(client: TazClient, remote: RemoteTarget) -> None:
    args = ["with space", 'say "hi"', "plain"]
    result = client.command.exec(_echo(remote), args=["args", *args])
    assert result.stdout.decode().splitlines() == args


def test_stdout_and_stderr_are_separate(
    client: TazClient, remote: RemoteTarget
) -> None:
    result = client.command.exec(_echo(remote), args=["out", "to-out", "err", "to-err"])
    assert result.stdout == b"to-out\n"
    assert result.stderr == b"to-err\n"
    assert result.exit_code == 0


def test_stdin_is_empty(client: TazClient, remote: RemoteTarget) -> None:
    result = client.command.exec(_echo(remote), args=["stdin"], timeout_ms=20000)
    assert result.stdout == b""
    assert not result.timed_out


def test_env_is_merged(client: TazClient, remote: RemoteTarget) -> None:
    echo = _echo(remote)
    set_ = client.command.exec(
        echo, args=["env", "TAZ_REMOTE_X"], env={"TAZ_REMOTE_X": "v 1"}
    )
    assert set_.stdout == b"TAZ_REMOTE_X=v 1\n"
    unset = client.command.exec(echo, args=["env", "TAZ_REMOTE_X"])
    assert unset.stdout == b"TAZ_REMOTE_X=<unset>\n"


def test_working_dir(client: TazClient, remote: RemoteTarget) -> None:
    result = client.command.exec(
        _echo(remote), args=["cwd"], working_dir=remote.scratch
    )
    assert _norm(remote, result.stdout.decode()) == _norm(remote, remote.scratch)


def test_working_dir_with_space(client: TazClient, remote: RemoteTarget) -> None:
    spaced = remote.path("cwd with space")
    client.directory.make(spaced)
    try:
        result = client.command.exec(_echo(remote), args=["cwd"], working_dir=spaced)
        assert _norm(remote, result.stdout.decode()) == _norm(remote, spaced)
    finally:
        client.directory.remove(spaced, recursive=True)


def test_large_output(client: TazClient, remote: RemoteTarget) -> None:
    result = client.command.exec(_echo(remote), args=["bytes", "200000"])
    assert result.stdout == b"x" * 200000
    assert not result.truncated


def test_output_cap_truncates(
    client: TazClient, remote: RemoteTarget, restore_output_cap: None
) -> None:
    client.config_update({"exec.max_output_bytes": "1000"})
    result = client.command.exec(_echo(remote), args=["bytes", "100000"])
    assert result.truncated
    assert len(result.stdout) + len(result.stderr) <= 1000


def test_timeout_kills_the_child(client: TazClient, remote: RemoteTarget) -> None:
    started = time.monotonic()
    result = client.command.exec(remote.exe("taz_test_sleeper"), timeout_ms=1500)
    assert result.timed_out
    assert result.exit_code != 0
    assert time.monotonic() - started < 30


def test_missing_program(client: TazClient, remote: RemoteTarget) -> None:
    with pytest.raises(TazError) as exc:
        client.command.exec(remote.path("no-such-program"))
    assert exc.value.code == common_pb2.ERROR_CODE_NOT_FOUND
    client.ping()


def test_detach_status_and_cancel(client: TazClient, remote: RemoteTarget) -> None:
    task = client.task.detach(client.command.exec, remote.exe("taz_test_sleeper"))
    assert task.pid > 0
    assert client.task.status(task.task_id).state == TaskState.RUNNING
    assert client.process.info(task.pid).pid == task.pid
    assert client.task.cancel(task.task_id) is True
    assert _settled(client, task.task_id) == TaskState.CANCELLED
    _until("the cancelled process to go", lambda: _gone(client, task.pid))


def test_detached_task_completes(client: TazClient, remote: RemoteTarget) -> None:
    task = client.task.detach(client.command.exec, _echo(remote), args=["out", "done"])
    assert _settled(client, task.task_id) == TaskState.COMPLETED
    status = client.task.status(task.task_id)
    assert status.result is not None
    assert status.result.exit_code == 0
    assert status.result.stdout == b"done\n"


def test_detached_nonzero_exit_fails(client: TazClient, remote: RemoteTarget) -> None:
    task = client.task.detach(client.command.exec, _echo(remote), args=["exit", "4"])
    assert _settled(client, task.task_id) == TaskState.FAILED
    status = client.task.status(task.task_id)
    assert status.result is not None
    assert status.result.exit_code == 4


def test_unknown_task(client: TazClient) -> None:
    with pytest.raises(TazError) as exc:
        client.task.status(0x7FFFFFF0)
    assert exc.value.code == common_pb2.ERROR_CODE_NOT_FOUND
    with pytest.raises(TazError) as exc:
        client.task.cancel(0x7FFFFFF0)
    assert exc.value.code == common_pb2.ERROR_CODE_NOT_FOUND


def test_cancel_kills_the_whole_tree(
    client: TazClient, remote: RemoteTarget, tmp_path: Path
) -> None:
    pid_file = remote.path("tree.pid")
    task = client.task.detach(
        client.command.exec,
        remote.exe("taz_test_treeparent"),
        args=[remote.exe("taz_test_sleeper"), pid_file],
    )
    local = tmp_path / "tree.pid"
    grandchild = 0

    def have_pid() -> bool:
        nonlocal grandchild
        try:
            client.file.get(pid_file, str(local))
        except TazError:
            return False
        # treeparent ends the line, so a partly written file is not taken.
        raw = local.read_text()
        text = raw.strip()
        grandchild = int(text) if raw.endswith("\n") and text.isdigit() else 0
        return grandchild > 0

    _until("the grandchild's pid file", have_pid)
    assert client.process.info(grandchild).pid == grandchild
    assert client.task.cancel(task.task_id) is True
    assert _settled(client, task.task_id) == TaskState.CANCELLED
    _until(
        "the tree to die", lambda: _gone(client, grandchild) and _gone(client, task.pid)
    )
