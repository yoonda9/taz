"""FileNamespace: the FILE_CREATE/DELETE/STAT/CHMOD/PUT client API (``client.file``)."""

from __future__ import annotations

import enum
import hashlib
import os
import tempfile
from dataclasses import dataclass
from typing import TYPE_CHECKING

import google_crc32c

from taz.c3.errors import TazChecksumError, TazError, TazProtocolError
from taz.c3.protocol.frame import DEFAULT_MAX_PAYLOAD, Frame
from taz.c3.settings import Keepalive
from taz.v1 import common_pb2, file_pb2

if TYPE_CHECKING:
    # Avoid a client.py <-> file.py import cycle: TazClient constructs a
    # FileNamespace, so file.py can only see TazClient's type, not its
    # runtime module.
    from taz.c3.client import TazClient

_REQUEST_LIMIT = DEFAULT_MAX_PAYLOAD[common_pb2.FRAME_TYPE_REQUEST]
# The first protocol minor whose daemon honours FilePutRequest.want_sha256.
_SHA256_PROTOCOL_MINOR = 2
_SHA256_SIZE = 32


def _raise_if_error(frame: Frame) -> None:
    if frame.type != common_pb2.FRAME_TYPE_ERROR:
        return
    info = common_pb2.ErrorInfo()
    info.ParseFromString(frame.payload)
    raise TazError(info.code, info.message, info.detail)


class Kind(enum.IntEnum):
    """Filesystem entry kind, mirroring ``taz.v1.common_pb2.Kind``."""

    UNSPECIFIED = common_pb2.KIND_UNSPECIFIED
    FILE = common_pb2.KIND_FILE
    DIR = common_pb2.KIND_DIR
    SYMLINK = common_pb2.KIND_SYMLINK
    OTHER = common_pb2.KIND_OTHER

    @classmethod
    def _missing_(cls, value: object) -> Kind:
        # proto3 enums are open: a newer daemon may send a kind this client
        # lacks, which should degrade to OTHER rather than raise.
        return cls.OTHER


@dataclass(frozen=True, slots=True)
class FileTransfer:
    """Result of a ``file.put``/``file.get`` chunked transfer.

    ``sha256`` is set only by ``file.put(..., sha256=True)``; it is always
    None from ``file.get``.
    """

    size: int
    checksum: bytes
    sha256: bytes | None = None


@dataclass(frozen=True, slots=True)
class FileStat:
    """Result of a ``FILE_STAT`` call."""

    size: int
    permissions: int
    owner: str
    modified: int
    created: int
    kind: Kind
    link_target: str


class FileNamespace:
    """Namespace for file metadata operations, exposed as ``client.file``."""

    def __init__(self, client: TazClient) -> None:
        self._client = client

    def create(
        self,
        path: str,
        content: bytes = b"",
        permissions: int = 0,
        keepalive: Keepalive | None = None,
    ) -> None:
        """Create ``path`` with optional inline ``content``.

        ``content`` must fit in a single REQUEST frame; larger payloads raise
        ``ValueError`` locally (no round trip) and point callers at
        ``file.put`` for chunked transfer. ``permissions`` of 0 falls back to
        the daemon's default (``0644``).
        """
        req = file_pb2.FileCreateRequest(
            path=path, content=content, permissions=permissions
        )
        payload = req.SerializeToString()
        if len(payload) > _REQUEST_LIMIT:
            raise ValueError(
                f"content of {len(content)} bytes exceeds the REQUEST "
                f"payload limit ({_REQUEST_LIMIT}); use file.put"
            )
        self._client._call(
            common_pb2.OPCODE_FILE_CREATE,
            payload,
            file_pb2.FileCreateResponse,
            keepalive,
        )

    def delete(self, path: str, keepalive: Keepalive | None = None) -> None:
        """Delete the file at ``path``. Never follows or removes symlinks' targets."""
        req = file_pb2.FileDeleteRequest(path=path)
        self._client._call(
            common_pb2.OPCODE_FILE_DELETE,
            req.SerializeToString(),
            file_pb2.FileDeleteResponse,
            keepalive,
        )

    def stat(self, path: str, keepalive: Keepalive | None = None) -> FileStat:
        """Return metadata about ``path`` (never follows a symlink at ``path``)."""
        req = file_pb2.FileStatRequest(path=path)
        resp = self._client._call(
            common_pb2.OPCODE_FILE_STAT,
            req.SerializeToString(),
            file_pb2.FileStatResponse,
            keepalive,
        )
        return FileStat(
            size=resp.size,
            permissions=resp.permissions,
            owner=resp.owner,
            modified=resp.modified,
            created=resp.created,
            kind=Kind(resp.kind),
            link_target=resp.link_target,
        )

    def chmod(
        self,
        path: str,
        permissions: int,
        keepalive: Keepalive | None = None,
    ) -> None:
        """Change ``path``'s POSIX mode bits to ``permissions``."""
        req = file_pb2.FileChmodRequest(path=path, permissions=permissions)
        self._client._call(
            common_pb2.OPCODE_FILE_CHMOD,
            req.SerializeToString(),
            file_pb2.FileChmodResponse,
            keepalive,
        )

    def put(
        self,
        local_path: str,
        remote_path: str,
        overwrite: bool = False,
        permissions: int = 0o644,
        keepalive: Keepalive | None = None,
        sha256: bool = False,
    ) -> FileTransfer:
        """Upload ``local_path`` to ``remote_path`` in FILE_CHUNK-sized pieces.

        Chunk size is the daemon's advertised FILE_CHUNK limit, read once for
        this call (not a hard-coded size); if the daemon advertises 0, raises
        ``TazError(NOT_SUPPORTED)`` before sending anything. Raises
        ``TazChecksumError`` if the daemon's reported checksum does not match
        the data as sent.

        With ``sha256=True`` the daemon also returns the SHA-256 of the bytes
        it wrote, which is compared with the data as sent and returned in
        ``FileTransfer.sha256``. It guards against corruption, not tampering.
        A daemon older than protocol minor 2 raises
        ``TazError(NOT_SUPPORTED)`` before anything is sent.
        """
        client = self._client
        kv = keepalive if keepalive is not None else client._keepalive
        chunk_limit = client._conn.limits[common_pb2.FRAME_TYPE_FILE_CHUNK]
        if chunk_limit == 0:
            raise TazError(
                common_pb2.ERROR_CODE_NOT_SUPPORTED,
                "daemon accepts no FILE_CHUNK payload",
            )
        minor = client._conn.capabilities.protocol_minor
        if sha256 and minor < _SHA256_PROTOCOL_MINOR:
            raise TazError(
                common_pb2.ERROR_CODE_NOT_SUPPORTED,
                f"daemon speaks protocol minor {minor}; SHA-256 of a FILE_PUT"
                f" needs {_SHA256_PROTOCOL_MINOR}",
            )
        size = os.stat(local_path).st_size

        req = file_pb2.FilePutRequest(
            dest=remote_path,
            size=size,
            permissions=permissions,
            overwrite=overwrite,
            want_sha256=sha256,
        )
        stream_id = client._conn.send_request(
            common_pb2.OPCODE_FILE_PUT, req.SerializeToString()
        )

        frame = client._dispatcher.recv_response(
            stream_id, kv, expected_opcode=common_pb2.OPCODE_FILE_PUT, discrete=False
        )
        _raise_if_error(frame)
        ack_resp = file_pb2.FilePutResponse()
        ack_resp.ParseFromString(frame.payload)
        if ack_resp.WhichOneof("phase") != "ack" or not ack_resp.ack.ready:
            raise TazProtocolError("FILE_PUT: expected Ack{ready=true}")

        crc = 0
        hasher = hashlib.sha256() if sha256 else None
        sent = 0
        try:
            with open(local_path, "rb") as f:
                while True:
                    data = f.read(chunk_limit)
                    sent += len(data)
                    last = sent >= size
                    if len(data) < chunk_limit and not last:
                        # A short read below the requested chunk size is
                        # real EOF, not a scheduling artifact - regular
                        # files only return less than requested at EOF. If
                        # that happens before our pre-transfer os.stat()
                        # size is reached, the file shrank underneath us;
                        # looping again would just resend empty chunks
                        # forever since `sent` can never reach `size`.
                        raise OSError(
                            f"local file shrank during upload: read {sent}"
                            f" of {size} declared bytes"
                        )
                    crc = google_crc32c.extend(crc, data)
                    if hasher is not None:
                        hasher.update(data)
                    client._conn.send_file_chunk(stream_id, data, last=last)
                    if last:
                        break
        except OSError:
            if client._dispatcher._cancel_advertised():
                client._cancel(stream_id, kv, discrete=False)
            raise

        frame = client._dispatcher.recv_response(
            stream_id, kv, expected_opcode=common_pb2.OPCODE_FILE_PUT, discrete=False
        )
        _raise_if_error(frame)
        confirm_resp = file_pb2.FilePutResponse()
        confirm_resp.ParseFromString(frame.payload)
        if confirm_resp.WhichOneof("phase") != "confirm":
            raise TazProtocolError("FILE_PUT: expected Confirmation")
        if confirm_resp.confirm.bytes_written != size:
            raise TazProtocolError(
                f"FILE_PUT: daemon wrote {confirm_resp.confirm.bytes_written}"
                f" bytes, announced {size}"
            )
        checksum = crc.to_bytes(4, "little")
        if confirm_resp.confirm.checksum != checksum:
            raise TazChecksumError(checksum, confirm_resp.confirm.checksum)
        if hasher is None:
            return FileTransfer(size=size, checksum=checksum)
        digest = hasher.digest()
        reported = confirm_resp.confirm.sha256
        if len(reported) != _SHA256_SIZE:
            raise TazProtocolError(
                f"FILE_PUT: expected a {_SHA256_SIZE}-byte SHA-256, got"
                f" {len(reported)} bytes"
            )
        if reported != digest:
            raise TazChecksumError(digest, reported)
        return FileTransfer(size=size, checksum=checksum, sha256=digest)

    def get(
        self,
        remote_path: str,
        local_path: str,
        keepalive: Keepalive | None = None,
    ) -> FileTransfer:
        """Download ``remote_path`` to ``local_path`` from FILE_CHUNK frames.

        Writes into a temp file next to ``local_path`` and only renames it
        into place once the daemon-declared size and CRC32C checksum match
        the bytes actually received; raises ``TazChecksumError`` otherwise
        and leaves no temp file behind.
        """
        client = self._client
        kv = keepalive if keepalive is not None else client._keepalive

        req = file_pb2.FileGetRequest(src=remote_path)
        stream_id = client._conn.send_request(
            common_pb2.OPCODE_FILE_GET, req.SerializeToString()
        )

        frame = client._dispatcher.recv_response(
            stream_id, kv, expected_opcode=common_pb2.OPCODE_FILE_GET, discrete=False
        )
        _raise_if_error(frame)
        meta = file_pb2.FileGetResponse()
        meta.ParseFromString(frame.payload)

        local_dir = os.path.dirname(local_path) or "."
        local_name = os.path.basename(local_path)
        # Stays open across the whole receive loop below, closed explicitly
        # on both the success and exception paths - not a `with`-scoped use.
        tmp = tempfile.NamedTemporaryFile(  # noqa: SIM115
            dir=local_dir, prefix=f"{local_name}.taz-", suffix=".tmp", delete=False
        )
        tmp_path = tmp.name

        crc = 0
        received = 0
        try:
            while True:
                frame = client._dispatcher.recv_response(
                    stream_id,
                    kv,
                    expected_opcode=common_pb2.OPCODE_FILE_GET,
                    discrete=False,
                )
                if frame.type == common_pb2.FRAME_TYPE_FILE_CHUNK:
                    data = frame.payload
                    try:
                        tmp.write(data)
                    except OSError:
                        if client._dispatcher._cancel_advertised():
                            client._cancel(stream_id, kv, discrete=False)
                        raise
                    crc = google_crc32c.extend(crc, data)
                    received += len(data)
                    if not frame.flags & common_pb2.FRAME_FLAG_CONTINUATION:
                        break
                elif frame.type == common_pb2.FRAME_TYPE_ERROR:
                    _raise_if_error(frame)
                else:
                    raise TazProtocolError(
                        f"FILE_GET: unexpected frame type {frame.type} mid-transfer"
                    )
        except BaseException:
            tmp.close()
            os.unlink(tmp_path)
            raise
        tmp.close()

        checksum = crc.to_bytes(4, "little")
        if received != meta.size or checksum != meta.checksum:
            os.unlink(tmp_path)
            raise TazChecksumError(meta.checksum, checksum)

        os.replace(tmp_path, local_path)
        return FileTransfer(size=meta.size, checksum=checksum)
