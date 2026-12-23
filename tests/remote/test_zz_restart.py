"""RESTART, last, and only with --remote-restart."""

from __future__ import annotations

import time

from taz.c3 import TazClient, TazError

from .conftest import RemoteTarget

RECONNECT_WITHIN = 30.0


def test_restart_comes_back_on_the_same_port(remote: RemoteTarget) -> None:
    with TazClient(remote.host, remote.port, timeout=30.0) as client:
        client.restart(0)
    deadline = time.monotonic() + RECONNECT_WITHIN
    last: Exception | None = None
    while time.monotonic() < deadline:
        time.sleep(0.5)
        try:
            with TazClient(remote.host, remote.port, timeout=10.0) as again:
                info = again.version()
        except (TazError, OSError) as exc:
            last = exc
            continue
        assert info.version == remote.version
        assert info.platform == remote.platform
        return
    raise AssertionError(f"daemon did not come back: {last!r}")
