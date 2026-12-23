"""The --remote HOST:PORT parser used by tests/remote."""

from __future__ import annotations

import pytest

from tests.remote._target import parse_remote_target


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
