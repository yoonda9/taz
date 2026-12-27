"""Wire compatibility of FILE_PUT's SHA-256 fields with an older schema."""

from __future__ import annotations

from typing import Any

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from taz.v1 import common_pb2, file_pb2

_NEW_FIELDS = ("want_sha256", "sha256")


def _strip(message: descriptor_pb2.DescriptorProto) -> None:
    fields = [f for f in message.field if f.name not in _NEW_FIELDS]
    del message.field[:]
    message.field.extend(fields)
    for nested in message.nested_type:
        _strip(nested)


def _old_schema() -> tuple[type[Any], type[Any]]:
    """FilePutRequest and FilePutResponse as they were without SHA-256.

    Built from the current descriptor minus the two fields, in a pool of its
    own, so they stand in for an older peer's generated code.
    """
    pool = descriptor_pool.DescriptorPool()
    pool.AddSerializedFile(common_pb2.DESCRIPTOR.serialized_pb)
    file = descriptor_pb2.FileDescriptorProto.FromString(
        file_pb2.DESCRIPTOR.serialized_pb
    )
    for message in file.message_type:
        _strip(message)
    pool.Add(file)
    request, response = (
        message_factory.GetMessageClass(pool.FindMessageTypeByName(f"taz.v1.{name}"))
        for name in ("FilePutRequest", "FilePutResponse")
    )
    return request, response


_OldRequest, _OldResponse = _old_schema()


def _new_request() -> file_pb2.FilePutRequest:
    return file_pb2.FilePutRequest(
        dest="/remote/dest",
        size=4,
        permissions=0o644,
        overwrite=True,
        want_sha256=True,
    )


def _new_confirmation() -> file_pb2.FilePutResponse:
    return file_pb2.FilePutResponse(
        confirm=file_pb2.FilePutResponse.Confirmation(
            bytes_written=4, checksum=b"crc!", sha256=b"\xab" * 32
        )
    )


def test_old_schema_has_only_the_original_fields() -> None:
    confirmation = _OldResponse.DESCRIPTOR.nested_types_by_name["Confirmation"]
    assert [f.number for f in _OldRequest.DESCRIPTOR.fields] == [1, 2, 3, 4]
    assert [f.number for f in confirmation.fields] == [1, 2]


def test_old_daemon_reads_a_new_request() -> None:
    new = _new_request()

    old = _OldRequest.FromString(new.SerializeToString())

    assert (old.dest, old.size, old.permissions, old.overwrite) == (
        new.dest,
        new.size,
        new.permissions,
        new.overwrite,
    )
    # The unknown field is carried along, not dropped.
    assert file_pb2.FilePutRequest.FromString(old.SerializeToString()) == new


def test_old_client_reads_a_new_confirmation() -> None:
    new = _new_confirmation()

    old = _OldResponse.FromString(new.SerializeToString())

    assert old.confirm.bytes_written == new.confirm.bytes_written
    assert old.confirm.checksum == new.confirm.checksum
    assert len(new.confirm.sha256) == 32
    assert file_pb2.FilePutResponse.FromString(old.SerializeToString()) == new


def test_new_client_reads_an_old_daemons_confirmation() -> None:
    old = _OldResponse()
    old.confirm.bytes_written = 4
    old.confirm.checksum = b"crc!"

    new = file_pb2.FilePutResponse.FromString(old.SerializeToString())

    assert new.WhichOneof("phase") == "confirm"
    assert new.confirm.checksum == b"crc!"
    assert new.confirm.sha256 == b""


def test_new_daemons_schema_reads_an_old_request() -> None:
    raw = _OldRequest(dest="/remote/dest", size=4).SerializeToString()

    new = file_pb2.FilePutRequest.FromString(raw)

    assert new.dest == "/remote/dest"
    assert new.want_sha256 is False
