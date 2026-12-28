# AGENTS.md

## Project

Test Agent Zero (TAZ) is a remote test daemon for running tests on remote
hosts. Daemon binary `tazd`, client CLI `taz`, Python import `taz`, PyPI
distribution `test-agent-zero`, identifier prefix `TAZ_`/`taz_`. Protocol-first:
the wire spec and protobuf schemas (`rpc/`) are the contract; the C daemon
(`daemon/`) and Python client (`c3/`) are reference implementations.

## Layout

| Path                  | What                                                                                    |
| --------------------- | --------------------------------------------------------------------------------------- |
| `THIRD_PARTY_NOTICES` | Licence texts shipped with the release binaries                                         |
| `docs/`               | Requirements, wire protocol, API spec, supported targets (`targets.md`), remote testing |
| `rpc/`                | Protobuf schemas (source of truth for the protocol)                                     |
| `daemon/`             | C daemon (libuv + nanopb), CMake + Conan build                                          |
| `c3/`                 | Python client package (`import taz`)                                                    |
| `conftest.py`         | pytest options shared by every test directory                                           |
| `tests/`              | Integration tests (daemon + client), dev-tool tests                                     |
| `tests/remote/`       | OS-native suite against a `tazd` on another machine                                     |
| `typings/`            | Local type stubs for untyped dependencies (mypy)                                        |
| `tools/dev.py`        | Cross-platform helpers behind `just` recipes                                            |
| `tools/win.py`        | Disposable Windows VM on Proxmox (`just win*`)                                          |
| `tools/winbuild.py`   | Rebuilds the Windows templates (`tools/winimage/`)                                      |
| `justfile`            | Every developer/CI task                                                                 |

## Build & test

Prerequisites: `mise install && just setup && just doctor`.

```sh
just build          # conan install + cmake configure + build
just test           # C unit tests (GoogleTest) + Python tests (pytest)
just lint           # all formatters, clang-tidy, cppcheck, ruff, mypy, buf
just fmt            # apply all formatters
just proto          # regenerate protobuf code after editing rpc/
just win test       # push HEAD to a Windows VM clone, run `just test` there
just verify-static  # build the release preset, prove the binary is fully static
just verify-imports # check every import of a Windows artifact against its floor OS
just release-bundle # build the release preset, write out/release/<artifact>
just --list         # everything else
```

`just win*` needs the Proxmox token and node in `.env` (see `tools/win.py`). `just
win-up` clones the TAZ Windows template (a warm `C:\taz`) into VM 9200;
`just win-reset` and `just win-down` destroy only a clone tagged `win-clone`.
`just win-rebuild` reinstalls both templates from ISO, e.g. before the
Windows eval licence expires; `just win-rebuild layer` refreshes only the
TAZ layer.

## Key conventions

- **`just` is the single entry point.** Every task is a recipe. CI and the
  pre-push hook run the same recipes, so a red CI job reproduces locally.
- **Protobuf is checked in.** Python stubs go to `c3/src/taz/v1/`, C (nanopb)
  to `daemon/generated/`. Run `just proto` after editing `rpc/`; CI fails if
  the generated code is stale (`just proto-check`).
- **Daemon is pure C11.** GoogleTest (C++) is used only for unit tests.
  C++ is enabled in CMake only when `TAZ_BUILD_TESTS=ON`.
- **nanopb is a git submodule** at `daemon/third_party/nanopb`, pinned to the
  same release as the generator used by `just proto`.
- **Conan manages C dependencies** (libuv, gtest). Profiles live in
  `daemon/profiles/`; CMake presets in `daemon/CMakePresets.json`.
- **libuv comes from the in-repo recipe `daemon/recipes/libuv`**
  (`libuv/1.51.0-taz.1`): a copy of the conan-center recipe plus a patch
  series (guard-only, see the legacy bullets below). Its `legacy_fallbacks`
  option is pinned off (`libuv/*:legacy_fallbacks=False`) in every shipping
  host profile, so current targets build upstream libuv; only the two legacy
  presets below turn it on. `just deps` and `just lock-deps` export the recipe into
  the active Conan home first (every home, the Windows VM and CI included), and
  `tools/dev.py conan-cache-key` hashes the recipe directory, so a patch edit starts
  fresh CI caches.
- **Bumping libuv:** edit the `sources` url/sha256 in
  `daemon/recipes/libuv/conandata.yml` and the version in that file,
  `daemon/recipes/libuv/conanfile.py` and `daemon/conanfile.py`. Run
  `just libuv-patches` to re-apply the series onto the new tarball, fix any
  conflicts and `just libuv-patches export`, then `just lock-deps`. Restore any
  unrelated lock lines (`--update` can also bump gtest/cmake), and update the
  libuv version in `THIRD_PARTY_NOTICES`.
- **Working on the libuv patch series:** `just libuv-patches` unpacks the
  sha256-verified tarball into a scratch git tree (`out/libuv-patches/`),
  commits it pristine and `git am`s the series; commit your changes there, then
  `just libuv-patches export` runs `git format-patch` back into
  `daemon/recipes/libuv/patches/` and rewrites the patch list in
  `conandata.yml`. A patch that no longer applies leaves its `git am` in
  progress in the scratch tree to resolve there, and `export` waits until it
  is finished; `export` also refuses to overwrite a series that changed since
  the import (`export --force` overrides). `--force` on import discards
  unexported commits in the scratch tree. Then run `just lock-deps`: every
  series change is a new recipe revision, and `just deps` refuses a lock that
  pins another one.
- **Legacy XP patches are guard-only:** each change sits in
  `#if TAZ_LEGACY_FALLBACKS` (`TAZ_FORCE_LEGACY` nested inside), with the
  upstream lines verbatim in the `#else` branch. A function the target lacks is
  looked up at run time, and a DLL only one path needs (dbghelp, for the
  SIGQUIT dump) is loaded from system32 on first use.
  `just libuv-patches check` applies the recipe's series to a fresh tree
  (`out/libuv-check/`), undefines both macros and fails unless the result is
  byte-identical to the `pristine` tag, so the off-build stays upstream libuv.
- **`just libuv-test [stock|legacy|forced]`:** builds the recipe's series with
  the recipe's own definitions (`TAZ_DEFINES` in its `conanfile.py`) and runs
  libuv's `uv_run_tests_a` one test at a time, each from a clean tree, so a
  test that dies cannot fail the ones after it. Logs and `results.json` go to
  `out/libuv-test/<variant>/`. A test fails the run if it fails twice, fails
  once and then passes (flaky), or crashes; tests in `LIBUV_TEST_ACCEPTED`
  (`tools/dev.py`, with reasons) are exempt. With `--baseline
out/libuv-test/stock/results.json`, a flake the baseline shares is
  tolerated, and a test the baseline passed must not be skipped or missing.
  Tests only the patched trees have (`taz_*`, under the legacy guard) are
  reported as `not in baseline`; they fail the run only if they fail.
  On Windows run `just win libuv-test` with the same variant (commit first:
  `just win` pushes HEAD). With `--preset <mingw preset>`, Linux cross-builds
  the runner like that preset's libuv but with libuv's asserts on (as in the
  MSVC runner's Debug build), stamps it with the commit like `just build`
  (which must have built the preset from the same sources first, for its
  toolchain file), and `test-prebuilt` (or `libuv-test --preset` there) runs
  it on Windows, only if its stamp names HEAD. The MSVC and mingw forced runs
  accept the same list.
- **`just libuv-imports <variant>`** (Windows, after `just win libuv-test` with
  `--build-only`): reads libuv's static lib with `dumpbin`. The legacy and
  forced libs must import none of the post-XP functions, or the ones Windows 2000
  lacks, in `LIBUV_LEGACY_IMPORTS` (`_snwprintf_s` included), which the patches look up at
  runtime or replace at compile time; stock must still import the native ones.
  The legacy and forced libs must also name none of the 12 SRW-lock, condition-variable and
  InitOnce functions (`LIBUV_LEGACY_SYNC_NAMES`) in their bytes, since the
  compile-time fallbacks replace them, and the stock lib must name all 12,
  which shows the byte scan works. On Linux, `just libuv-imports <mingw
preset>` judges that preset's Conan-built `libuv.a` the same way as a legacy
  lib, from `llvm-nm -u` (every undefined symbol, not only `__imp_` ones).
- **Legacy presets:** `windows-legacy-debug` (`legacy_fallbacks=True`) and
  `windows-forced-legacy-debug` (also `force_legacy=True`) compose a partial
  profile after `windows-static`, so the pin flips for libuv only. The forced
  preset also forces tazd's own fallbacks (CMake `TAZ_DAEMON_FORCED_FALLBACKS`:
  it reports XP and every post-XP lookup is missing); `tazd --version` says so,
  and the Python suite adjusts its expectations from that line.
- **`mingw-i686-release` / `mingw-x86_64-release`** are cross-built from Linux
  with the pinned llvm-mingw (clang + lld, msvcrt), `legacy_fallbacks=True`
  and each its own Conan home (`conan-mingw-<arch>`), on x86_64 Linux only.
  Their package ids include the profile's flags and compiler paths, and `just
configure` starts a tree's CMake cache over when Conan's generated toolchain
  changes, so a profile edit reaches an existing build. Linux can't run them
  (`just test-c` refuses before building): run `just build <preset>` and
  `just libuv-test <variant> --preset <preset>` (each of `stock`, `legacy`,
  `forced`), then `just win --with-build <preset> test-prebuilt <preset>
--libuv stock,legacy,forced`; `just win --with-build <preset> smoke-prebuilt
<preset>` only checks `tazd --version`. A successful build writes
  `.taz-source` (`<sha> clean|dirty`) into the tree, and each runner its own;
  `--with-build` copies only the runners the recipe uses, and only if every
  stamp names HEAD with `daemon/` and `tools/dev.py` committed (a build the
  sources changed under is stamped dirty).
- **`linux-musl-release` is isolated from every other Linux preset**: a
  complete host profile (`daemon/profiles/linux-musl`, not composed after
  `default`) pointed at the Bootlin musl toolchain, and its own Conan home
  (`tools/dev.py`'s `conan_env`) so its from-source packages never collide
  with the glibc ones in `~/.conan2`. Both live under `TAZ_CACHE_DIR`
  (default `~/.cache/taz`, never the repo or `/tmp`); `just musl-toolchain`
  fetches and verifies the toolchain, and `just deps` does so on demand;
  `just mingw-toolchain` does the same for llvm-mingw.
- **Python tooling:** uv for env/deps, ruff for lint+format, mypy --strict.

## Linting & formatting

| Language      | Formatter                       | Linter                                      |
| ------------- | ------------------------------- | ------------------------------------------- |
| C             | clang-format (`just fmt-c`)     | clang-tidy + cppcheck (`just lint-c`)       |
| C++ (tests)   | clang-format                    | clang-tidy                                  |
| Python        | ruff format (`just fmt-py`)     | ruff check + mypy (`just lint-py`)          |
| Protobuf      | buf format (`just fmt-proto`)   | buf lint + buf breaking (`just lint-proto`) |
| CMake         | cmake-format (`just fmt-cmake`) | —                                           |
| Markdown/YAML | prettier (`just fmt-docs`)      | —                                           |

## Testing matrix

- `just test-c` — GoogleTest via ctest
- `just test-prebuilt <preset>` — Windows only, no build: a cross-built mingw
  tree's C tests, format conformance test, pytest, SYSTEM lane and libuv suite
  (`--libuv stock,legacy,forced`, default `legacy,forced`; `--timeout` for the
  SYSTEM lane; the other stages have fixed limits, `PREBUILT_STAGE_TIMEOUTS`)
- `just lint-formats` — part of `just lint`: every printf conversion in the
  daemon must be one `daemon/tests/format_conformance.c` checks, and the
  daemon calls no Microsoft-only or other unchecked printf function
- `just test-remote HOST:PORT --remote-tmp DIR --remote-helpers DIR` — the
  remote suite (`tests/remote/`) against a `tazd` on another machine; not
  collected without `--remote`. `just test-remote-local TAZD` runs it against
  that binary on 127.0.0.1 (the Windows release CI step); `just
test-remote-container [preset]` (Linux, docker) runs it against the preset's
  `tazd` alone in a `FROM scratch` container (the Linux release CI steps; a
  missing docker fails under `CI=1`). See `docs/remote-testing.md`. Never
  start a daemon on a non-loopback address on the Linux host.
- `just docs-check` — part of `just lint`: `docs/targets.md`'s artifact table
  and matrix must match `RELEASE_ARTIFACTS`, the release uploads of `ci.yml`,
  the PE stamps and `IMPORT_FLOORS`' labels, and every relative link (and
  heading anchor) in `README.md` and `docs/*.md` must resolve. A new release
  artifact, a stamp change or a floor-table pin bump therefore edits
  `targets.md` too.
- A new helper under `daemon/tests/` joins `tools/dev.py`
  `_BUILD_TREE_TEST_EXES`, both aarch64 lists and the mingw test-set upload in
  `ci.yml`, `tests/test_dev_tools.py` and `tests/test_win_tools.py`, and, if
  the remote suite uploads it, `HELPERS` in `tests/remote/conftest.py`.
- `just test-py` — pytest (extra args forwarded); `--daemon PATH` for a binary
  inside the repo, `--daemon=PATH` or `TAZ_DAEMON=PATH` for one elsewhere
- `just test-sanitizers` — ASan+UBSan, TSan (Linux); ASan (Windows)
- `just test-valgrind` — Valgrind memcheck
- `just test-py-valgrind` — the marked Valgrind integration subset (Linux only)
- `just test-py-system` — Windows only: the RUN_AS and Windows service
  integration rows (`-m system`) with pytest running as SYSTEM through a
  one-shot scheduled task; creates (or repairs) the local account `taz-runas`
  (random password, never stored) and leaves it in place; a privileged row that
  skips fails the lane under `CI=1`. The service rows install, drive and remove
  a real `tazd` service on 127.0.0.1. Before it builds, the lane (like `just
win --with-build` before it copies) removes a leftover `tazd` service that
  runs a binary of this checkout; other builds do not, so a running leftover
  fails their link. A `tazd` service from anywhere else is left alone, and the
  service rows fail naming its path.
  Extra arguments go to pytest; a stuck or abandoned run's process tree is
  killed. `just preset=windows-release test-py-system --daemon
daemon/build/windows-release/tazd.exe` runs it against the static binary
- `just analyze` — compiler static analyzer (GCC -fanalyzer / MSVC /analyze)
- `just coverage` — gcov + pytest-cov, reports under `out/coverage/`
- `just test-c linux-musl-release` — the C unit tests built against musl
  (Bootlin toolchain, own Conan home); `just test-py --daemon
daemon/build/linux-musl-release/tazd` runs the Python suite against the
  static binary
- `just verify-static [preset]` — builds the preset (default: the musl
  release on Linux, `windows-release` on Windows) and proves its binary is
  fully static: no `INTERP`/`NEEDED` (readelf) or unexpected DLLs (dumpbin),
  no NSS calls in daemon sources, and on Linux a `FROM scratch` docker smoke
  run of `tazd --version`. Fails by design on a glibc preset such as
  `linux-release`. On a mingw preset it reads the PE with the toolchain's
  `llvm-readobj` instead: machine type, OS/subsystem stamp (5.0 i686, 5.2
  x86_64), a system-DLL-only import set and DllCharacteristics exactly
  `0x8140` (i686) or `0x8160` (x86_64); no docker smoke. Which functions the
  binary may import is `verify-imports`' judgement, not this recipe's.
- `just verify-imports [preset]` — judges every import of a Windows release
  artifact (ordinal and delay-load ones included) against the export table of
  its floor OS, an allowlist: a DLL, name or ordinal the floor does not export
  fails, naming the DLL, the function and the table. Floors:
  `mingw-i686-release` both Windows 2000 SP4 x86 and Windows XP SP3 x86,
  `mingw-x86_64-release` Server 2003 / XP x64, `windows-release` Vista x64. On
  a mingw preset it also searches the whole `tazd.exe`, ASCII and UTF-16LE, for
  the four ntdll keyed-event names, and any one fails it. Linux takes the mingw
  presets (`llvm-readobj`, default `mingw-x86_64-release`); Windows takes
  `windows-release` (`dumpbin`), where it also checks the PE stamp is 10.0 and
  that the stock build still imports the 18 libuv functions in
  `LIBUV_NATIVE_IMPORTS` (a fallback leaking into the `legacy_fallbacks=off`
  build fails it). It prints each artifact's import count. The tables are
  YY-Thunks' export dumps (MIT), fetched into `TAZ_CACHE_DIR` on first use (or
  by `just export-tables`, which the tests that read them need) and checked
  against the pinned sha256, never vendored. Windows 2000 SP4 has no dump, so
  its table is derived from mingw-w64's `kernel32.def`, `advapi32.def` and
  `msvcrt.def.in` (i386 view), pinned and fetched the same way: each version
  header is classified in `DEF_HEADER_RELEASES`, and an unclassified one fails.
  psapi, secur32, userenv, user32, ole32 and ws2_32, which mingw-w64 does not
  annotate, have checked lists (`CHECKED_2000_EXPORTS`); any other DLL has no
  2000 table, so importing from it fails. The table is the whole judgement: a
  name the floor really exports passes, so the x86_64 build may import
  `GetCurrentProcessorNumber`, `ReOpenFile`, `RegGetValueA/W` and
  `NeedCurrentDirectoryForExePathA/W` (all on 2003 x64) and
  `SystemFunction036`, which the i686 build may not import (XP has it, 2000
  does not); `just libuv-imports` still keeps libuv's libs to
  `LIBUV_LEGACY_IMPORTS`.
- `just libuv-patches check` — also a CI step (the Linux GCC job): the guard-only
  proof described above.

## CI

GitHub Actions (`.github/workflows/ci.yml`). One job per toolchain: Linux GCC
(build, test, lint, ASan, TSan, Valgrind, static analysis, coverage), Linux
Clang, Linux release (musl static `tazd`), Windows MSVC (build, test, lint),
Windows ASan + static analysis, and Windows release (static `tazd.exe`).
The Windows MSVC job also runs `just test-py-system`, the RUN_AS and Windows
service rows as SYSTEM (CI sets `CI=1`, so a privileged row that skips fails it).
Every check is a `just` recipe and runs even when an earlier one fails, unless
it needs the build or dependency step that failed. The Conan package cache is
restored only on an exact key match
(`tools/dev.py conan-cache-key`); the musl entry caches its own Conan home
(`~/.cache/taz/conan-musl/p`) and the Bootlin toolchain
(`~/.cache/taz/toolchains`, keyed on `musl-toolchain --print-key`) separately
from the glibc presets' `~/.conan2/p` (the job sets `TAZ_CACHE_DIR` to match).
Each release entry builds its preset, runs the full test suite against the
static binary (on Windows, the SYSTEM lane too) and `just verify-static`; only
if all of them pass does `just release-bundle` run and its result get uploaded
as a workflow artifact
(`taz-linux-x64` / `taz-windows-x64`) on every push — no GitHub Release is
created.
Before the bundle, the Linux musl x64 and i686 release entries also run `just
test-remote-container <preset>` (`release-test-remote`), and the Windows
release entry `just test-remote-local daemon/build/windows-release/tazd.exe`;
`release-bundle` waits for these steps too. The aarch64 job has none: it
cross-builds on x86_64, where the foreign binary cannot run in a container,
and the native arm job already runs the Python suite against it. `just lint`
(so `docs-check`) runs in the Linux GCC and Windows MSVC jobs.
The mingw builds are a pair per arch: `windows-legacy-build` (Linux; also
`just notices-check`, `just verify-imports <preset>`) hands its test set,
the legacy and the forced libuv runner, to `windows-legacy-test`
(`windows-2025`, `just test-prebuilt --libuv legacy,forced`), which uploads
`taz-windows-x86` / `taz-windows-x64-legacy` only if every suite passed.
The `windows` matrix has a fourth entry, `windows-forced-legacy-debug`
(`checks: [forced]`, a 40-minute job timeout through `matrix.timeout`): `test-c`,
`test-py` and the SYSTEM lane against that build, and `just libuv-test forced`
(libuv's own suite with its fallbacks forced, MSVC runner). The Windows release
entry runs `just verify-imports windows-release` after `verify-static`, and the
bundle waits for it; the Linux GCC job runs `just libuv-patches check` and
fetches the export tables (`just export-tables`) before `just test`.
All of these are ordinary steps: none is `continue-on-error` or skippable on a
push.

## Pinned versions

Every version is exact and bumped by hand (no update bot). Where each lives:

| What                          | Where                                                         | Bump                                     |
| ----------------------------- | ------------------------------------------------------------- | ---------------------------------------- |
| CLI tools (uv, cppcheck…)     | `mise.toml`                                                   | edit the version                         |
| mise itself (CI)              | `ci.yml` `MISE_VERSION`                                       | edit the version                         |
| Python                        | `.python-version`                                             | edit the version                         |
| Python packages (incl. conan) | `uv.lock`                                                     | `uv lock --upgrade-package NAME`         |
| Build backend for `c3`        | `[tool.uv] build-constraint-dependencies` in `pyproject.toml` | edit, then `uv lock`                     |
| C dependencies (not libuv)    | `daemon/conanfile.py` + `daemon/conan.lock`                   | edit versions, then `just lock-deps`     |
| libuv                         | `daemon/recipes/libuv`                                        | see Conan section, then `just lock-deps` |
| GitHub Actions                | `ci.yml` `uses:` commit SHA + `# vX.Y.Z`                      | replace both                             |
| cppcheck on Windows           | `ci.yml` `CPPCHECK_VERSION` + `CPPCHECK_SHA256`               | same version as `mise.toml`              |
| nanopb                        | submodule commit                                              | check out a tag in it, then `just proto` |
| musl toolchain (Bootlin)      | `tools/dev.py` `MUSL_TOOLCHAINS[<arch>]` `name` + `sha256`    | edit each arch's row (see below)         |
| llvm-mingw toolchain          | `tools/dev.py` `MINGW_TOOLCHAIN` release + `sha256`           | edit both (see below)                    |
| Floor-OS export tables        | `tools/dev.py` `YY_THUNKS_COMMIT` + each `EXPORTS_*` sha256   | edit the commit and the three digests    |
| Windows 2000 floor's sources  | `tools/dev.py` `MINGW_W64_COMMIT` + each `DEF_FILES` sha256   | edit both, then classify any new header  |

A musl toolchain bump also updates `compiler.version` in all three
`daemon/profiles/linux-musl{,-i686,-aarch64}` profiles and the musl section of
`THIRD_PARTY_NOTICES`. An llvm-mingw bump also updates `compiler.version` in
both `daemon/profiles/mingw-*` profiles (the LLVM major), the Conan version
if it rejects that compiler version, and the mingw-w64 section of
`THIRD_PARTY_NOTICES` (the toolchain's name and its
`COPYING.MinGW-w64-runtime.txt`; `just notices-check` compares them exactly).

Not pinned by the repo: runner images and their apt packages (Ubuntu 24.04,
Windows Server 2025; compilers, clang, valgrind on Linux), the dependencies
of the pre-commit hook repos, cppcheck's conda-forge dependencies (resolved
when mise installs it), and each developer's mise. Also not pinned: docker
(used only by `just verify-static`'s smoke run) and the host's
`binutils`/`readelf`; the musl toolchain's own binutils is pinned through its
tarball hash.

## Do not

- Add dependency-license CI checks (declined by project owner).
- Write "step #" or roadmap commentary in source code comments; those belong
  in `docs/` or in local, untracked planning notes.
