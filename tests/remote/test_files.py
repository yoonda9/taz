"""FILE_* and DIR_* against the target's own filesystem."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest
from taz.c3 import TazClient, TazError
from taz.c3.file import Kind
from taz.v1 import common_pb2

from .conftest import RemoteTarget

MIB = 1 << 20


@pytest.fixture
def work(client: TazClient, remote: RemoteTarget) -> str:
    """A fresh directory on the target for one test."""
    path = remote.path(f"w-{os.urandom(4).hex()}")
    client.directory.make(path)
    return path


def _sub(remote: RemoteTarget, base: str, name: str) -> str:
    return remote.sep.join((base, name))


def _round_trip(
    client: TazClient, remote: RemoteTarget, work: str, tmp_path: Path, data: bytes
) -> None:
    src = tmp_path / "src.bin"
    src.write_bytes(data)
    dst = _sub(remote, work, "blob")
    client.file.put(str(src), dst)
    assert client.file.stat(dst).size == len(data)
    back = tmp_path / "back.bin"
    client.file.get(dst, str(back))
    assert hashlib.sha256(back.read_bytes()).digest() == hashlib.sha256(data).digest()


def test_put_get_empty(
    client: TazClient, remote: RemoteTarget, work: str, tmp_path: Path
) -> None:
    _round_trip(client, remote, work, tmp_path, b"")


def test_put_get_small(
    client: TazClient, remote: RemoteTarget, work: str, tmp_path: Path
) -> None:
    _round_trip(client, remote, work, tmp_path, bytes(range(256)) * 4)


def test_put_get_multi_mebibyte(
    client: TazClient, remote: RemoteTarget, work: str, tmp_path: Path
) -> None:
    _round_trip(client, remote, work, tmp_path, os.urandom(3 * MIB + 17))


def test_put_sha256(
    client: TazClient, remote: RemoteTarget, work: str, tmp_path: Path
) -> None:
    if remote.protocol_minor < 2:
        pytest.skip("the target predates protocol 1.2")
    data = os.urandom(MIB + 17)
    src = tmp_path / "src.bin"
    src.write_bytes(data)
    dst = _sub(remote, work, "blob")
    result = client.file.put(str(src), dst, sha256=True)
    assert result.sha256 == hashlib.sha256(data).digest()
    back = tmp_path / "back.bin"
    client.file.get(dst, str(back))
    assert hashlib.sha256(back.read_bytes()).digest() == result.sha256


def test_put_existing_without_overwrite(
    client: TazClient, remote: RemoteTarget, work: str, tmp_path: Path
) -> None:
    src = tmp_path / "f"
    src.write_bytes(b"one")
    dst = _sub(remote, work, "f")
    client.file.put(str(src), dst)
    with pytest.raises(TazError) as exc:
        client.file.put(str(src), dst)
    assert exc.value.code == common_pb2.ERROR_CODE_ALREADY_EXISTS


def test_put_overwrite_replaces(
    client: TazClient, remote: RemoteTarget, work: str, tmp_path: Path
) -> None:
    src = tmp_path / "f"
    dst = _sub(remote, work, "f")
    src.write_bytes(b"first, longer")
    client.file.put(str(src), dst)
    src.write_bytes(b"2nd")
    client.file.put(str(src), dst, overwrite=True)
    assert client.file.stat(dst).size == 3


def test_get_missing_is_not_found(
    client: TazClient, remote: RemoteTarget, work: str, tmp_path: Path
) -> None:
    with pytest.raises(TazError) as exc:
        client.file.get(_sub(remote, work, "nope"), str(tmp_path / "x"))
    assert exc.value.code == common_pb2.ERROR_CODE_NOT_FOUND
    assert not (tmp_path / "x").exists()


def test_create_with_content_and_stat(
    client: TazClient, remote: RemoteTarget, work: str
) -> None:
    path = _sub(remote, work, "c.txt")
    client.file.create(path, content=b"hello")
    st = client.file.stat(path)
    assert st.size == 5
    assert st.kind == Kind.FILE


def test_create_existing_is_already_exists(
    client: TazClient, remote: RemoteTarget, work: str
) -> None:
    path = _sub(remote, work, "c.txt")
    client.file.create(path)
    with pytest.raises(TazError) as exc:
        client.file.create(path)
    assert exc.value.code == common_pb2.ERROR_CODE_ALREADY_EXISTS


def test_stat_directory_kind(client: TazClient, work: str) -> None:
    assert client.file.stat(work).kind == Kind.DIR


def test_chmod(client: TazClient, remote: RemoteTarget, work: str) -> None:
    if remote.is_windows:
        pytest.skip("FILE_CHMOD's mode bits have no meaning on Windows")
    path = _sub(remote, work, "m")
    client.file.create(path)
    client.file.chmod(path, 0o600)
    assert client.file.stat(path).permissions & 0o777 == 0o600


def test_path_with_space_and_non_ascii(
    client: TazClient, remote: RemoteTarget, work: str, tmp_path: Path
) -> None:
    """Old targets put TEMP under "Documents and Settings", and the UTF-8 to
    UTF-16 path conversion is what differs between Windows releases."""
    name = "dir with space \u00e9\u4e2d"
    directory = _sub(remote, work, name)
    client.directory.make(directory)
    assert name in {e.name for e in client.directory.list(work)}
    src = tmp_path / "src.bin"
    src.write_bytes(b"spaced")
    dst = _sub(remote, directory, "f \u00e9.txt")
    client.file.put(str(src), dst)
    assert client.file.stat(dst).size == 6
    assert "f \u00e9.txt" in {e.name for e in client.directory.list(directory)}
    back = tmp_path / "back.bin"
    client.file.get(dst, str(back))
    assert back.read_bytes() == b"spaced"
    client.directory.remove(directory, recursive=True)
    assert name not in {e.name for e in client.directory.list(work)}


def test_delete_then_not_found(
    client: TazClient, remote: RemoteTarget, work: str
) -> None:
    path = _sub(remote, work, "d")
    client.file.create(path)
    client.file.delete(path)
    with pytest.raises(TazError) as exc:
        client.file.stat(path)
    assert exc.value.code == common_pb2.ERROR_CODE_NOT_FOUND


def test_delete_missing_is_not_found(
    client: TazClient, remote: RemoteTarget, work: str
) -> None:
    with pytest.raises(TazError) as exc:
        client.file.delete(_sub(remote, work, "nope"))
    assert exc.value.code == common_pb2.ERROR_CODE_NOT_FOUND


def test_dir_make_parents(client: TazClient, remote: RemoteTarget, work: str) -> None:
    deep = remote.sep.join((work, "a", "b", "c"))
    client.directory.make(deep, parents=True)
    assert client.file.stat(deep).kind == Kind.DIR


def test_dir_make_existing_is_already_exists(client: TazClient, work: str) -> None:
    with pytest.raises(TazError) as exc:
        client.directory.make(work)
    assert exc.value.code == common_pb2.ERROR_CODE_ALREADY_EXISTS


def test_dir_list_shows_entries(
    client: TazClient, remote: RemoteTarget, work: str
) -> None:
    client.file.create(_sub(remote, work, "f.txt"), content=b"abc")
    client.directory.make(_sub(remote, work, "sub"))
    entries = {e.name: e for e in client.directory.list(work)}
    assert set(entries) == {"f.txt", "sub"}
    assert entries["f.txt"].kind == Kind.FILE
    assert entries["f.txt"].size == 3
    assert entries["sub"].kind == Kind.DIR


def test_dir_list_hidden(client: TazClient, remote: RemoteTarget, work: str) -> None:
    client.file.create(_sub(remote, work, ".hid"))
    client.file.create(_sub(remote, work, "vis"))
    assert {e.name for e in client.directory.list(work)} == {"vis"}
    shown = {e.name for e in client.directory.list(work, include_hidden=True)}
    assert shown == {"vis", ".hid"}


def test_dir_list_missing_is_not_found(
    client: TazClient, remote: RemoteTarget, work: str
) -> None:
    with pytest.raises(TazError) as exc:
        client.directory.list(_sub(remote, work, "nope"))
    assert exc.value.code == common_pb2.ERROR_CODE_NOT_FOUND


def test_dir_remove_empty(client: TazClient, remote: RemoteTarget, work: str) -> None:
    client.directory.remove(work)
    with pytest.raises(TazError) as exc:
        client.file.stat(work)
    assert exc.value.code == common_pb2.ERROR_CODE_NOT_FOUND


def test_dir_remove_non_empty_needs_recursive(
    client: TazClient, remote: RemoteTarget, work: str
) -> None:
    client.file.create(_sub(remote, work, "child"))
    with pytest.raises(TazError):
        client.directory.remove(work)
    assert client.file.stat(work).kind == Kind.DIR
    client.directory.remove(work, recursive=True)
    with pytest.raises(TazError) as exc:
        client.file.stat(work)
    assert exc.value.code == common_pb2.ERROR_CODE_NOT_FOUND


def test_dir_remove_missing_is_not_found(
    client: TazClient, remote: RemoteTarget, work: str
) -> None:
    with pytest.raises(TazError) as exc:
        client.directory.remove(_sub(remote, work, "nope"))
    assert exc.value.code == common_pb2.ERROR_CODE_NOT_FOUND
