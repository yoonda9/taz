"""The --remote HOST:PORT parser used by tests/remote."""

from __future__ import annotations

import pytest

from tests.remote._target import (
    linux_machine_arch,
    parse_remote_target,
    windows_machine_arch,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("127.0.0.1:5555", ("127.0.0.1", 5555)),
        ("host.example:1", ("host.example", 1)),
        ("[::1]:5555", ("::1", 5555)),
        ("[fe80::1]:65535", ("fe80::1", 65535)),
    ],
)
def test_parse_remote_target(text: str, expected: tuple[str, int]) -> None:
    assert parse_remote_target(text) == expected


@pytest.mark.parametrize(
    "text",
    ["", "host", "host:", ":80", "host:0", "host:70000", "::1:80", "[::1]", "[::1]80"],
)
def test_parse_remote_target_rejects(text: str) -> None:
    with pytest.raises(ValueError, match="expected"):
        parse_remote_target(text)


@pytest.mark.parametrize(
    ("machine", "expected"),
    [
        ("x86_64", "amd64"),
        ("i386", "386"),
        ("i486", "386"),
        ("i586", "386"),
        ("i686", "386"),
        ("aarch64", "arm64"),
        ("arm64", "arm64"),
        ("armv7l", "unknown"),
        ("i786", "unknown"),
    ],
)
def test_linux_machine_arch(machine: str, expected: str) -> None:
    assert linux_machine_arch(f"{machine}\n") == expected


@pytest.mark.parametrize(
    ("echoed", "expected"),
    [
        # A 64-bit cmd leaves the WOW64 variable unexpanded.
        ("%PROCESSOR_ARCHITEW6432%;AMD64\r\n", "amd64"),
        ("%PROCESSOR_ARCHITEW6432%;x86\r\n", "386"),
        ("%PROCESSOR_ARCHITEW6432%;ARM64\r\n", "arm64"),
        # A 32-bit cmd under WOW64: the first part names the hardware.
        ("AMD64;x86\r\n", "amd64"),
        ("%PROCESSOR_ARCHITEW6432%;IA64\r\n", "unknown"),
    ],
)
def test_windows_machine_arch(echoed: str, expected: str) -> None:
    assert windows_machine_arch(echoed) == expected
