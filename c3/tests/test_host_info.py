"""Wire compatibility of HostInfo with a schema that predates it, both ways."""

from __future__ import annotations

from typing import Any

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from taz.v1 import common_pb2, daemon_control_pb2


def _old_schema() -> tuple[type[Any], type[Any]]:
    """CapabilityPayload and VersionResponse as they were without HostInfo.

    Built from the current descriptor minus HostInfo and the host_info fields,
    in a pool of its own, so they stand in for an older peer's generated code.
    """
    pool = descriptor_pool.DescriptorPool()
    pool.AddSerializedFile(common_pb2.DESCRIPTOR.serialized_pb)
    file = descriptor_pb2.FileDescriptorProto.FromString(
        daemon_control_pb2.DESCRIPTOR.serialized_pb
    )
    messages = [m for m in file.message_type if m.name != "HostInfo"]
    for message in messages:
        fields = [f for f in message.field if f.name != "host_info"]
        del message.field[:]
        message.field.extend(fields)
    del file.message_type[:]
    file.message_type.extend(messages)
    pool.Add(file)
    capability, version = (
        message_factory.GetMessageClass(pool.FindMessageTypeByName(f"taz.v1.{name}"))
        for name in ("CapabilityPayload", "VersionResponse")
    )
    return capability, version


_OldCapability, _OldVersion = _old_schema()

_HOST_INFO = daemon_control_pb2.HostInfo(
    os_family="windows",
    os_version="10.0.26100",
    os_servicepack="Service Pack 3",
    machine_arch="amd64",
    process_arch="386",
    wow64=True,
    min_os_floor="5.0",
)


def _new_capability() -> daemon_control_pb2.CapabilityPayload:
    return daemon_control_pb2.CapabilityPayload(
        protocol_major=1,
        protocol_minor=1,
        operations=[common_pb2.OPCODE_PING, common_pb2.OPCODE_VERSION],
        max_payload_sizes=[common_pb2.UInt32Pair(key=1, value=4096)],
        compression=["NONE"],
        host_info=_HOST_INFO,
    )


def _new_version() -> daemon_control_pb2.VersionResponse:
    return daemon_control_pb2.VersionResponse(
        version="0.1.0",
        build="abc1234",
        platform="windows/386",
        host_info=_HOST_INFO,
    )


def test_old_schema_has_only_the_original_fields() -> None:
    assert [f.number for f in _OldCapability.DESCRIPTOR.fields] == [1, 2, 3, 4, 5]
    assert [f.number for f in _OldVersion.DESCRIPTOR.fields] == [1, 2, 3]


def test_old_client_reads_a_new_capability() -> None:
    new = _new_capability()

    old = _OldCapability.FromString(new.SerializeToString())

    assert old.protocol_major == new.protocol_major
    assert old.protocol_minor == new.protocol_minor
    assert list(old.operations) == list(new.operations)
    assert [(p.key, p.value) for p in old.max_payload_sizes] == [(1, 4096)]
    assert list(old.compression) == list(new.compression)
    # The unknown field is carried along, not dropped.
    carried = old.SerializeToString()
    assert daemon_control_pb2.CapabilityPayload.FromString(carried) == new


def test_old_client_reads_a_new_version_response() -> None:
    new = _new_version()

    old = _OldVersion.FromString(new.SerializeToString())

    assert (old.version, old.build, old.platform) == (
        new.version,
        new.build,
        new.platform,
    )
    carried = old.SerializeToString()
    assert daemon_control_pb2.VersionResponse.FromString(carried) == new


def test_new_client_reads_an_old_daemons_capability() -> None:
    raw = _OldCapability(
        protocol_major=1,
        protocol_minor=0,
        operations=[common_pb2.OPCODE_VERSION],
        compression=["NONE"],
    ).SerializeToString()

    new = daemon_control_pb2.CapabilityPayload.FromString(raw)

    assert new.protocol_minor == 0
    assert list(new.operations) == [common_pb2.OPCODE_VERSION]
    assert not new.HasField("host_info")
    assert new.host_info.os_version == ""


def test_new_client_reads_an_old_daemons_version_response() -> None:
    raw = _OldVersion(
        version="0.1.0", build="abc1234", platform="linux/amd64"
    ).SerializeToString()

    new = daemon_control_pb2.VersionResponse.FromString(raw)

    assert new.platform == "linux/amd64"
    assert not new.HasField("host_info")
    assert new.host_info.os_version == ""
