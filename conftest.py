"""Command-line options shared by every test directory.

pytest only registers options from conftest.py files it loads before parsing
the command line, picked from the command-line paths (or testpaths): this
rootdir one for any path inside the repo, tests/conftest.py only for paths
under tests/. Registered in tests/conftest.py, `pytest --daemon PATH` failed:
PATH was taken for a test path, which hid --daemon.

The remote suite's options (--remote and friends) live here for the same
reason, and tests/remote is not collected at all unless --remote is given, so
the other lanes' collection counts do not change.

A daemon binary outside the repo still leads pytest away from it, so pass
that one as --daemon=PATH or TAZ_DAEMON=PATH instead.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

_REMOTE_DIR = Path(__file__).resolve().parent / "tests" / "remote"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--daemon",
        action="store",
        default=os.environ.get("TAZ_DAEMON"),
        help="Path to a tazd binary (or set TAZ_DAEMON).",
    )
    parser.addoption(
        "--remote",
        action="store",
        default=None,
        metavar="HOST:PORT",
        help="Run tests/remote against the tazd listening at HOST:PORT "
        "(IPv6 as [addr]:port).",
    )
    parser.addoption(
        "--remote-tmp",
        action="store",
        default=None,
        metavar="DIR",
        help="A directory on the target that the daemon can write.",
    )
    parser.addoption(
        "--remote-helpers",
        action="store",
        default=None,
        metavar="LOCAL_DIR",
        help="Local directory holding the target's helper binaries.",
    )
    parser.addoption(
        "--remote-restart",
        action="store_true",
        default=False,
        help="Also run the RESTART row (last).",
    )
    parser.addoption(
        "--remote-run-as",
        action="store",
        default=None,
        metavar="USER",
        help="A named account on a Windows target, for the RUN_AS row.",
    )


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    if config.getoption("--remote"):
        return None
    path = collection_path.resolve()
    if path == _REMOTE_DIR or _REMOTE_DIR in path.parents:
        return True
    return None
