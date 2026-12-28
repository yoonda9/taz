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
# The tools/dev.py that win.py imported its build-tree check from.
dev: ModuleType = sys.modules["dev"]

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
    # The build-tree check is dev.py's, so it reads that module's globals.
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    monkeypatch.setattr(dev, "git_head", lambda: HEAD)
    return tmp_path


def _make_tree(
    root: Path,
    preset: str = PRESET,
    source: str = f"{HEAD} clean",
    libuv: Sequence[str] = dev.LIBUV_TEST_VARIANT_NAMES,
) -> Path:
    """A cross-built tree with the runners of `libuv`, every stamp `source`."""
    d = root / "daemon" / "build" / preset
    for f in dev.build_tree_files(libuv):
        (d / f).parent.mkdir(parents=True, exist_ok=True)
        if f.endswith(dev.BUILD_SOURCE_FILE):
            (d / f).write_text(source + "\n")
        else:
            (d / f).write_bytes(b"MZ")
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
            (d / dev.BUILD_SOURCE_FILE).unlink()

    def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("no VM call expected")

    monkeypatch.setattr(win, "cmd_up", boom)
    monkeypatch.setattr(win, "push_head", boom)
    assert win.cmd_run(_cfg(tmp_path), ["smoke-prebuilt", PRESET], PRESET) == 1
    assert message in capsys.readouterr().err


def test_build_tree_problem_accepts_heads_clean_build(build_root: Path) -> None:
    _make_tree(build_root)
    assert win.build_tree_problem(PRESET) is None


def test_put_build_tree_creates_each_directory_then_scps_its_files(
    build_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tree = _make_tree(build_root)
    events: list[tuple[str, Any]] = []

    def fake_ssh(_cfg: Any, ip: str, command: str, **_k: Any) -> str:
        assert ip == "10.0.0.7"
        events.append(("ssh", command))
        return ""

    def fake_run(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        events.append(("scp", cmd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(win, "ssh", fake_ssh)
    monkeypatch.setattr(subprocess, "run", fake_run)
    cfg = _cfg(tmp_path)
    assert (
        win.put_build_tree(cfg, "10.0.0.7", PRESET, ["stock", "legacy", "forced"]) == 0
    )

    groups = {
        "": ["tazd.exe", ".taz-source"],
        "tests/": [
            f"tests/{name}.exe"
            for name in (
                "taz_tests",
                "taz_test_sleeper",
                "taz_test_grandchild",
                "taz_test_treeparent",
                "taz_test_exiter",
                "taz_test_echo",
                "taz_test_format",
            )
        ],
        **{
            f"libuv-test/{v}/build/": [
                f"libuv-test/{v}/build/uv_run_tests_a.exe",
                f"libuv-test/{v}/build/uv_run_tests_a_no_ext",
                f"libuv-test/{v}/build/.taz-source",
            ]
            for v in ("stock", "legacy", "forced")
        },
    }
    # Each directory is made before the files that go into it are copied.
    assert [kind for kind, _ in events] == ["ssh", "scp"] * len(groups)
    options = win.ssh_options(cfg)
    for (sub, files), (_, mkdir), (_, scp) in zip(
        groups.items(), events[::2], events[1::2], strict=True
    ):
        remote = f"C:/taz/daemon/build/{PRESET}/{sub}"
        assert (
            f"New-Item -ItemType Directory -Force -Path '{remote.rstrip('/')}'" in mkdir
        )
        assert scp[0] == "scp"
        assert scp[1 : 1 + len(options)] == options
        # Never a password prompt that hangs the run.
        assert "BatchMode=yes" in scp
        sources = scp[scp.index("BatchMode=yes") + 1 : -1]
        assert sources == [str(tree / f) for f in files]
        assert scp[-1] == f"user@10.0.0.7:{remote}"


def test_put_build_tree_returns_scps_exit_code(
    build_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _make_tree(build_root)
    monkeypatch.setattr(win, "ssh", lambda *_a, **_k: "")
    runs: list[list[str]] = []

    def fail(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        runs.append(cmd)
        return subprocess.CompletedProcess(cmd, 7)

    monkeypatch.setattr(subprocess, "run", fail)
    assert win.put_build_tree(_cfg(tmp_path), "10.0.0.7", PRESET, ["legacy"]) == 7
    # The first failed copy ends it.
    assert len(runs) == 1


def test_put_build_tree_stops_when_the_directory_cannot_be_made(
    build_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _make_tree(build_root)
    monkeypatch.setattr(win, "ssh", lambda *_a, **_k: None)

    def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("scp must not run")

    monkeypatch.setattr(subprocess, "run", boom)
    assert win.put_build_tree(_cfg(tmp_path), "10.0.0.7", PRESET, ["legacy"]) == 1


def test_put_build_tree_copies_only_the_runners_asked_for(
    build_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _make_tree(build_root, libuv=["legacy"])
    copied: list[str] = []
    monkeypatch.setattr(win, "ssh", lambda *_a, **_k: "")

    def fake_run(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        copied.extend(cmd[cmd.index("BatchMode=yes") + 1 : -1])
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert win.put_build_tree(_cfg(tmp_path), "10.0.0.7", PRESET, ()) == 0
    assert not any("libuv-test" in f for f in copied)
    copied.clear()
    assert win.put_build_tree(_cfg(tmp_path), "10.0.0.7", PRESET, ["legacy"]) == 0
    assert {Path(f).parent.parent.name for f in copied if "libuv-test" in f} == {
        "legacy"
    }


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
    monkeypatch.setattr(win, "remove_vm_leftover_service", step("remove"))
    puts: list[Any] = []

    def put(*args: Any) -> int:
        order.append("put")
        puts.append(args[3])
        return 0

    monkeypatch.setattr(win, "put_build_tree", put)

    def fake_run(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        order.append("recipe")
        assert "just 'smoke-prebuilt' 'mingw-i686-release'" in cmd[-1]
        assert win.REMOTE_ENV["TAZ_DAEMON"] in cmd[-1]
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert win.cmd_run(_cfg(tmp_path), ["smoke-prebuilt", PRESET], PRESET) == 0
    assert order == ["push", "remove", "put", "recipe"]
    # smoke-prebuilt runs only tazd: no libuv runner is copied.
    assert puts == [()]


@pytest.mark.parametrize(
    ("args", "libuv"),
    [
        (["smoke-prebuilt", PRESET], ()),
        (["test-prebuilt", PRESET], ("legacy", "forced")),
        (
            ["test-prebuilt", PRESET, "--libuv", "stock,legacy,forced"],
            ("stock", "legacy", "forced"),
        ),
    ],
)
def test_cmd_run_needs_only_the_runners_its_recipe_runs(
    build_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    args: list[str],
    libuv: tuple[str, ...],
) -> None:
    # Right after `just build`: no runner built yet, unless the recipe needs it.
    _make_tree(build_root, libuv=libuv)
    monkeypatch.setattr(win, "cmd_up", lambda _c: "10.0.0.7")
    monkeypatch.setattr(win, "push_head", lambda *_a: 0)
    puts: list[Any] = []

    def put(*args: Any) -> int:
        puts.append(args[3])
        return 0

    monkeypatch.setattr(win, "put_build_tree", put)
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, **_k: subprocess.CompletedProcess(cmd, 0)
    )
    assert win.cmd_run(_cfg(tmp_path), args, PRESET) == 0
    assert puts == [libuv]


def test_cmd_run_refuses_a_stale_runner_the_recipe_needs(
    build_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    tree = _make_tree(build_root, libuv=["legacy", "forced"])
    (tree / "libuv-test/legacy/build/.taz-source").write_text("deadbeef clean\n")
    monkeypatch.setattr(win, "cmd_up", lambda _c: pytest.fail("no VM call expected"))
    args = ["test-prebuilt", PRESET]
    assert win.cmd_run(_cfg(tmp_path), args, PRESET) == 1
    assert "the libuv legacy runner in daemon/build/" in capsys.readouterr().err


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
    monkeypatch.setattr(win, "remove_vm_leftover_service", lambda *_a: 0)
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


@pytest.mark.parametrize(("answer", "code"), [("", 0), (None, 1)])
def test_remove_vm_leftover_service_runs_the_recipe_in_the_checkout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    answer: str | None,
    code: int,
) -> None:
    commands: list[str] = []

    def fake_ssh(_cfg: Any, _ip: str, command: str, **_k: Any) -> str | None:
        commands.append(command)
        return answer

    monkeypatch.setattr(win, "ssh", fake_ssh)
    assert win.remove_vm_leftover_service(_cfg(tmp_path), "10.0.0.7") == code
    [command] = commands
    assert command.startswith(f"Set-Location {win.REMOTE_REPO}; ")
    assert "just _remove-leftover-service" in command


def test_cmd_run_does_not_copy_over_a_service_it_could_not_check(
    build_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _make_tree(build_root)
    monkeypatch.setattr(win, "cmd_up", lambda _c: "10.0.0.7")
    monkeypatch.setattr(win, "push_head", lambda *_a: 0)
    monkeypatch.setattr(win, "remove_vm_leftover_service", lambda *_a: 1)

    def boom(*_a: Any, **_k: Any) -> int:
        raise AssertionError("no copy, no recipe")

    monkeypatch.setattr(win, "put_build_tree", boom)
    monkeypatch.setattr(subprocess, "run", boom)
    assert win.cmd_run(_cfg(tmp_path), ["smoke-prebuilt", PRESET], PRESET) == 1
