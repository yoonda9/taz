"""RUN_AS and as_user, only where the daemon advertises it."""

from __future__ import annotations

from pathlib import Path

import pytest
from taz.c3 import TazClient, TazError
from taz.v1 import common_pb2

from .conftest import RemoteTarget

LINUX_ACCOUNT = "nobody"


@pytest.fixture
def run_as_advertised(client: TazClient) -> None:
    if common_pb2.OPCODE_RUN_AS not in client.capabilities().operations:
        pytest.skip("the daemon does not advertise RUN_AS (it is not privileged)")


def _passwd_uid(client: TazClient, tmp_path: Path, name: str) -> str | None:
    """The uid of `name` in the target's own /etc/passwd, if it has one."""
    local = tmp_path / "passwd"
    client.file.get("/etc/passwd", str(local))
    for line in local.read_text().splitlines():
        fields = line.split(":")
        if len(fields) > 3 and fields[0] == name:
            return fields[2]
    return None


def test_linux_named_account_runs_under_its_uid(
    client: TazClient,
    remote: RemoteTarget,
    run_as_advertised: None,
    tmp_path: Path,
) -> None:
    if remote.is_windows:
        pytest.skip("this row is the POSIX identity (uid plus primary gid)")
    uid = _passwd_uid(client, tmp_path, LINUX_ACCOUNT)
    if uid is None:
        pytest.skip(f"the target has no {LINUX_ACCOUNT!r} account")
    result = client.command.exec(
        remote.exe("taz_test_echo"), args=["whoami"], as_user=LINUX_ACCOUNT
    )
    assert result.stdout.decode().strip() == uid


def test_unknown_user_is_refused(
    client: TazClient, remote: RemoteTarget, run_as_advertised: None
) -> None:
    with pytest.raises(TazError) as exc:
        client.command.exec(
            remote.exe("taz_test_echo"),
            args=["whoami"],
            as_user="taz-no-such-user-zz",
        )
    assert exc.value.code in (
        common_pb2.ERROR_CODE_NOT_FOUND,
        common_pb2.ERROR_CODE_NOT_SUPPORTED,
    )
    client.ping()


def test_windows_named_account(
    client: TazClient,
    remote: RemoteTarget,
    run_as_advertised: None,
    request: pytest.FixtureRequest,
) -> None:
    if not remote.is_windows:
        pytest.skip("named accounts are a Windows case here")
    account = request.config.getoption("--remote-run-as")
    if not account:
        pytest.skip("no account given: pass --remote-run-as USER")
    if not remote.at_least(6, 1):
        with pytest.raises(TazError) as exc:
            client.command.exec(
                remote.exe("taz_test_echo"), args=["whoami"], as_user=account
            )
        assert exc.value.code == common_pb2.ERROR_CODE_NOT_SUPPORTED
        return
    result = client.command.exec(
        remote.exe("taz_test_echo"), args=["whoami"], as_user=account
    )
    assert (
        result.stdout.decode().strip().casefold() == account.split("\\")[-1].casefold()
    )
