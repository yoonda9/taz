"""PING, VERSION, CAPABILITY, configuration, LOG and TIMEOUT_SET."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from taz.c3 import TazClient, TazError
from taz.v1 import common_pb2

from .conftest import RemoteTarget

ARCHES = {"386", "amd64", "arm64"}
FAMILIES = {
    "PING": common_pb2.OPCODE_PING,
    "VERSION": common_pb2.OPCODE_VERSION,
    "CONFIGURATION_GET": common_pb2.OPCODE_CONFIGURATION_GET,
    "CONFIGURATION_UPDATE": common_pb2.OPCODE_CONFIGURATION_UPDATE,
    "COMMAND_EXEC": common_pb2.OPCODE_COMMAND_EXEC,
    "FILE_PUT": common_pb2.OPCODE_FILE_PUT,
    "FILE_GET": common_pb2.OPCODE_FILE_GET,
    "FILE_CREATE": common_pb2.OPCODE_FILE_CREATE,
    "FILE_DELETE": common_pb2.OPCODE_FILE_DELETE,
    "FILE_STAT": common_pb2.OPCODE_FILE_STAT,
    "FILE_CHMOD": common_pb2.OPCODE_FILE_CHMOD,
    "DIR_MAKE": common_pb2.OPCODE_DIR_MAKE,
    "DIR_LIST": common_pb2.OPCODE_DIR_LIST,
    "DIR_REMOVE": common_pb2.OPCODE_DIR_REMOVE,
    "PROCESS_LIST": common_pb2.OPCODE_PROCESS_LIST,
    "PROCESS_INFO": common_pb2.OPCODE_PROCESS_INFO,
    "PROCESS_KILL": common_pb2.OPCODE_PROCESS_KILL,
    "PROCESS_MONITOR": common_pb2.OPCODE_PROCESS_MONITOR,
    "LOG": common_pb2.OPCODE_LOG,
    "TIMEOUT_SET": common_pb2.OPCODE_TIMEOUT_SET,
}


@pytest.fixture
def restore_config(client: TazClient, remote: RemoteTarget) -> Iterator[None]:
    """Put the daemon-wide configuration back after the test."""
    before = client.config_get()
    try:
        yield
    finally:
        with TazClient(remote.host, remote.port, timeout=30.0) as fresh:
            result = fresh.config_update(before)
        # Config is daemon-wide: a failed restore would leak into later rows.
        assert not result.rejected, f"config not restored: {list(result.rejected)}"


def test_ping(client: TazClient, remote: RemoteTarget) -> None:
    client.ping()
    assert remote.platform.startswith(remote.os + "/")


def test_version_reports_os_and_arch(client: TazClient, remote: RemoteTarget) -> None:
    info = client.version()
    assert info.version == remote.version
    os_name, _, arch = info.platform.partition("/")
    assert os_name == remote.os
    assert arch in ARCHES


@pytest.mark.parametrize("family", sorted(FAMILIES))
def test_capability_advertises(client: TazClient, family: str) -> None:
    assert FAMILIES[family] in set(client.capabilities().operations)


def test_config_get_has_every_key(client: TazClient) -> None:
    cfg = client.config_get()
    assert {"log.level", "compression", "exec.max_output_bytes"} <= set(cfg)


@pytest.mark.usefixtures("restore_config")
def test_config_update_log_level(client: TazClient) -> None:
    result = client.config_update({"log.level": "DEBUG"})
    assert "log.level" in result.applied
    assert not result.rejected
    assert client.config_get(keys=["log.level"]) == {"log.level": "DEBUG"}


def test_config_update_unknown_key_is_rejected(client: TazClient) -> None:
    result = client.config_update({"no.such.key": "x"})
    assert not result.applied
    assert [r.key for r in result.rejected] == ["no.such.key"]


@pytest.mark.usefixtures("restore_config")
def test_config_update_bad_value_is_rejected(client: TazClient) -> None:
    before = client.config_get(keys=["log.level"])
    result = client.config_update({"log.level": "TRACE"})
    assert not result.applied
    assert client.config_get(keys=["log.level"]) == before


@pytest.mark.usefixtures("restore_config")
def test_config_max_output_bytes_round_trip(client: TazClient) -> None:
    result = client.config_update({"exec.max_output_bytes": "4096"})
    assert "exec.max_output_bytes" in result.applied
    assert client.config_get(keys=["exec.max_output_bytes"]) == {
        "exec.max_output_bytes": "4096"
    }


def test_config_get_unknown_key_is_omitted(client: TazClient) -> None:
    assert client.config_get(keys=["no.such.key"]) == {}


def test_log_has_entries_after_an_exec(client: TazClient, remote: RemoteTarget) -> None:
    result = client.command.exec(remote.exe("taz_test_echo"), args=["exit", "0"])
    assert result.exit_code == 0
    entries = client.log(lines=50)
    assert entries
    for entry in entries:
        assert entry.timestamp > 0
        assert entry.level
        assert entry.message


def test_log_level_filter(client: TazClient) -> None:
    entries = client.log(lines=0, level="ERROR")
    assert all(e.level == "ERROR" for e in entries)


def test_log_bad_level_is_invalid_request(client: TazClient) -> None:
    with pytest.raises(TazError) as exc:
        client.log(level="LOUD")
    assert exc.value.code == common_pb2.ERROR_CODE_INVALID_REQUEST


def test_timeout_set_returns_previous(client: TazClient) -> None:
    previous = client.timeout(5000)
    try:
        assert client.timeout(previous) == 5000
    finally:
        client.timeout(0)


def test_stat_missing_path_is_not_found(
    client: TazClient, remote: RemoteTarget
) -> None:
    with pytest.raises(TazError) as exc:
        client.file.stat(remote.path("missing"))
    assert exc.value.code == common_pb2.ERROR_CODE_NOT_FOUND


def test_create_empty_path_is_invalid_request(client: TazClient) -> None:
    with pytest.raises(TazError) as exc:
        client.file.create("")
    assert exc.value.code == common_pb2.ERROR_CODE_INVALID_REQUEST
