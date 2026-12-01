"""Unit tests for tools/win.py's `--with-build` path (no VM, no network).

`tools/` is not a package, so the module is loaded from its file path.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "win", Path(__file__).resolve().parent.parent / "tools" / "win.py"
)
assert _SPEC is not None and _SPEC.loader is not None
win: ModuleType = importlib.util.module_from_spec(_SPEC)
sys.modules["win"] = win  # @dataclass looks its module up here
_SPEC.loader.exec_module(win)

PRESET = "mingw-i686-release"


def _cfg(tmp_path: Path) -> Any:
    return win.Config(
        api="https://pve/api2/json",
        auth="PVEAPIToken=x",
        node="n",
        pool="taz",
        template=9101,
        vmid=9200,
        memory=8192,
        key=tmp_path / "key",
        user="user",
        known_hosts=tmp_path / "known_hosts",
    )


HEAD = "06c7be2" + "0" * 33


@pytest.fixture
def build_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(win, "ROOT", tmp_path)
    monkeypatch.setattr(win, "git_head", lambda: HEAD)
    return tmp_path


def _make_tree(root: Path, preset: str = PRESET, source: str = f"{HEAD} clean") -> Path:
    d = root / "daemon" / "build" / preset
    d.mkdir(parents=True)
    for f in win.BUILD_TREE_FILES:
        (d / f).write_bytes(b"MZ")
    (d / win.BUILD_SOURCE_FILE).write_text(source + "\n")
    return d


def test_main_parses_with_build_and_keeps_recipe_args(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[Sequence[str], str | None]] = []

    def fake_run(_cfg: Any, args: Sequence[str], with_build: str | None = None) -> int:
        calls.append((list(args), with_build))
        return 0

    monkeypatch.setattr(win, "load_config", lambda: _cfg(tmp_path))
    monkeypatch.setattr(win, "cmd_run", fake_run)
    for argv in (
        ["--with-build", PRESET, "smoke-prebuilt", PRESET],
        [f"--with-build={PRESET}", "smoke-prebuilt", PRESET],
        ["--with-build", PRESET, "run", "up"],
        ["test", "--flag"],
        ["run", "test"],
    ):
        with pytest.raises(SystemExit) as exc:
            win.main(argv)
        assert exc.value.code == 0
    assert calls == [
        (["smoke-prebuilt", PRESET], PRESET),
        (["smoke-prebuilt", PRESET], PRESET),
        (["up"], PRESET),
        (["test", "--flag"], None),
        (["test"], None),
    ]


def _no_vm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test on any step that would reach Proxmox or the VM."""

    def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("no VM call expected")

    for name in ("load_config", "cmd_run", "cmd_up", "cmd_down", "cmd_ssh"):
        monkeypatch.setattr(win, name, boom)


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--with-build", PRESET], "usage"),
        (["--with-build", PRESET, "run"], "usage"),
        (["--with-build", PRESET, "up"], "goes with a recipe, not `up`"),
        (["--with-build", PRESET, "down"], "goes with a recipe, not `down`"),
        (["smoke-prebuilt", PRESET, "--with-build", PRESET], "goes first"),
        (["run", "test", "--with-build", PRESET], "goes first"),
        (["test", f"--with-build={PRESET}"], "goes first"),
    ],
)
def test_main_rejects_a_misplaced_with_build(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], message: str
) -> None:
    _no_vm(monkeypatch)
    with pytest.raises(SystemExit, match=message):
        win.main(argv)


def test_main_with_build_help_runs_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_vm(monkeypatch)
    win.main(["--with-build", PRESET, "-h"])
    assert "--with-build PRESET" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("tree", "message"),
    [
        (None, f"no daemon/build/{PRESET}: --with-build takes the preset"),
        ("no-exe", f"tazd.exe missing from daemon/build/{PRESET}"),
        ("no-source", "does not record the commit"),
        (f"{HEAD} dirty", "built with uncommitted changes under daemon/"),
        ("1234567" + "0" * 33 + " clean", "was built at 123456700000, HEAD is"),
    ],
)
def test_cmd_run_refuses_a_tree_that_is_not_heads_build(
    build_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    tree: str | None,
    message: str,
) -> None:
    if tree is not None:
        d = _make_tree(build_root, source=tree)
        if tree == "no-exe":
            (d / "tazd.exe").unlink()
        if tree == "no-source":
            (d / win.BUILD_SOURCE_FILE).unlink()

    def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("no VM call expected")

    monkeypatch.setattr(win, "cmd_up", boom)
    monkeypatch.setattr(win, "push_head", boom)
    assert win.cmd_run(_cfg(tmp_path), ["smoke-prebuilt", PRESET], PRESET) == 1
    assert message in capsys.readouterr().err


def test_build_tree_problem_accepts_heads_clean_build(build_root: Path) -> None:
    _make_tree(build_root)
    assert win.build_tree_problem(PRESET) is None


def test_put_build_tree_creates_the_directory_then_scps(
    build_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tree = _make_tree(build_root)
    ssh_calls: list[str] = []
    runs: list[list[str]] = []

    def fake_ssh(_cfg: Any, ip: str, command: str, **_k: Any) -> str:
        ssh_calls.append(f"{ip}: {command}")
        return ""

    def fake_run(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        runs.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(win, "ssh", fake_ssh)
    monkeypatch.setattr(subprocess, "run", fake_run)
    cfg = _cfg(tmp_path)
    assert win.put_build_tree(cfg, "10.0.0.7", PRESET) == 0
    assert len(ssh_calls) == 1
    assert "10.0.0.7" in ssh_calls[0]
    assert (
        f"New-Item -ItemType Directory -Force -Path 'C:/taz/daemon/build/{PRESET}'"
        in (ssh_calls[0])
    )
    (scp,) = runs
    assert scp[0] == "scp"
    assert win.ssh_options(cfg) == scp[1 : 1 + len(win.ssh_options(cfg))]
    # Never a password prompt that hangs the run.
    assert "BatchMode=yes" in scp
    assert str(tree / "tazd.exe") in scp
    assert scp[-1] == f"user@10.0.0.7:C:/taz/daemon/build/{PRESET}/"


def test_put_build_tree_returns_scps_exit_code(
    build_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _make_tree(build_root)
    monkeypatch.setattr(win, "ssh", lambda *_a, **_k: "")
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, **_k: subprocess.CompletedProcess(cmd, 7)
    )
    assert win.put_build_tree(_cfg(tmp_path), "10.0.0.7", PRESET) == 7


def test_put_build_tree_stops_when_the_directory_cannot_be_made(
    build_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _make_tree(build_root)
    monkeypatch.setattr(win, "ssh", lambda *_a, **_k: None)

    def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("scp must not run")

    monkeypatch.setattr(subprocess, "run", boom)
    assert win.put_build_tree(_cfg(tmp_path), "10.0.0.7", PRESET) == 1


def test_cmd_run_copies_after_the_push_and_before_the_recipe(
    build_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _make_tree(build_root)
    order: list[str] = []
    monkeypatch.setattr(win, "cmd_up", lambda _c: "10.0.0.7")

    def step(name: str) -> Callable[..., int]:
        def run(*_a: Any) -> int:
            order.append(name)
            return 0

        return run

    monkeypatch.setattr(win, "push_head", step("push"))
    monkeypatch.setattr(win, "put_build_tree", step("put"))

    def fake_run(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        order.append("recipe")
        assert "just 'smoke-prebuilt' 'mingw-i686-release'" in cmd[-1]
        assert win.REMOTE_ENV["TAZ_DAEMON"] in cmd[-1]
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert win.cmd_run(_cfg(tmp_path), ["smoke-prebuilt", PRESET], PRESET) == 0
    assert order == ["push", "put", "recipe"]


@pytest.mark.parametrize(("push_code", "put_code"), [(5, 0), (0, 6)])
def test_cmd_run_stops_at_a_failed_push_or_copy(
    build_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    push_code: int,
    put_code: int,
) -> None:
    _make_tree(build_root)
    order: list[str] = []
    monkeypatch.setattr(win, "cmd_up", lambda _c: "10.0.0.7")

    def push(*_a: Any) -> int:
        order.append("push")
        return push_code

    def put(*_a: Any) -> int:
        order.append("put")
        return put_code

    def recipe(*_a: Any, **_k: Any) -> None:
        raise AssertionError("the recipe must not run against a stale tree")

    monkeypatch.setattr(win, "push_head", push)
    monkeypatch.setattr(win, "put_build_tree", put)
    monkeypatch.setattr(subprocess, "run", recipe)
    code = win.cmd_run(_cfg(tmp_path), ["smoke-prebuilt", PRESET], PRESET)
    assert code == (push_code or put_code)
    assert order == (["push"] if push_code else ["push", "put"])


def test_cmd_run_without_with_build_never_copies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(win, "cmd_up", lambda _c: "10.0.0.7")
    monkeypatch.setattr(win, "push_head", lambda *_a: 0)

    def boom(*_a: Any, **_k: Any) -> int:
        raise AssertionError("no copy expected")

    monkeypatch.setattr(win, "put_build_tree", boom)
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, **_k: subprocess.CompletedProcess(cmd, 0)
    )
    assert win.cmd_run(_cfg(tmp_path), ["test"]) == 0
