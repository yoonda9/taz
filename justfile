# TAZ task runner.
#
# Bootstrap on a fresh clone:   mise install && just setup
# Everyday:                     just build | just test | just lint | just fmt
#
# mise owns tool versions (mise.toml); this file owns every task. prek hooks
# and CI call these same recipes, so a red CI job reproduces locally with the
# command shown in its log. Anything needing globbing or per-OS branching is
# in tools/dev.py so recipe bodies read the same under bash and PowerShell.

set windows-shell := ["powershell.exe", "-NoLogo", "-NoProfile", "-Command"]

preset := if os() == "windows" { "windows-debug" } else { "linux-debug" }
release := if os() == "windows" { "windows-release" } else { "linux-musl-release" }
windows_release := if os() == "windows" { "windows-release" } else { "mingw-x86_64-release" }
dev := "uv run python tools/dev.py"
win := "uv run python tools/win.py"

# List recipes
[private]
default:
    @just --list --unsorted

# --- setup ------------------------------------------------------------------

# One-time setup after `mise install`: Python env, submodules, Conan profiles, hooks
setup:
    uv sync --group dev
    git submodule update --init --recursive
    {{ dev }} conan-profiles
    prek install --hook-type pre-push

# Report missing tools (system compiler, cppcheck, unpinned mise/uv tools)
doctor:
    {{ dev }} doctor

# --- protobuf ---------------------------------------------------------------

# Regenerate protobuf code: Python -> c3/src/taz/v1, C -> daemon/generated
proto:
    {{ dev }} proto

# Fail if `just proto` would change the checked-in generated code
proto-check:
    {{ dev }} proto --check

# --- daemon build -----------------------------------------------------------

# Fetch (or verify the cache of) the pinned Bootlin musl toolchain for ARCH
# (default x86_64, used by linux-musl-release); a no-op once it is cached
[unix]
musl-toolchain arch="x86_64":
    {{ dev }} musl-toolchain {{ arch }}

# Fetch (or verify the cache of) the pinned llvm-mingw toolchain that cross-builds the
# mingw-* presets; prints its directory, a no-op once it is cached. Flags: --print
# (no progress output), --print-key (the CI cache key, no fetch)
[unix]
mingw-toolchain *flags:
    {{ dev }} mingw-toolchain {{ flags }}

# Fail unless THIRD_PARTY_NOTICES carries the pinned llvm-mingw's mingw-w64
# runtime notice verbatim
[unix]
notices-check:
    {{ dev }} notices-check

# Develop the libuv patch series: `import` (default) rebuilds the scratch git tree in
# out/libuv-patches/ from the recipe; `export` writes its commits back to the recipe;
# `check` proves the series is neutral with the TAZ macros undefined
libuv-patches mode="import" *flags:
    {{ dev }} libuv-patches {{ mode }} {{ flags }}

# Build the recipe's libuv series (variant: stock|legacy|forced) and run its own
# suite one test at a time; compiler and runner output goes to
# out/libuv-test/<variant>/*.log, stdout gets a summary.
# Flags: --build-only, --baseline PATH, --jobs N, --preset MINGW_PRESET
# (cross-builds the runner on Linux into daemon/build/<preset>/libuv-test/<variant>/,
# with libuv's asserts on and a .taz-source stamp; on Windows runs that prebuilt
# runner, logging to out/libuv-test/<preset>/<variant>/)
libuv-test variant="stock" *flags:
    {{ dev }} libuv-test {{ variant }} {{ flags }}

# Check a built libuv static lib for post-XP imports. On Windows the argument is a
# variant (stock|legacy|forced), after `just win libuv-test <variant> --build-only`:
# `just win libuv-imports legacy`. On Linux it is a mingw preset, after `just build`.
libuv-imports variant="stock":
    {{ dev }} libuv-imports {{ variant }}

# Install the preset's Conan dependencies (the first half of `configure`)
deps preset=preset:
    {{ dev }} deps {{ preset }}

# Re-resolve daemon/conan.lock to the newest Conan recipe revisions (a manual bump)
lock-deps preset=preset:
    {{ dev }} lock-deps {{ preset }}

# Configure the daemon: `conan install` with the preset's host profiles, then
# `cmake --preset`. On Windows the MSVC environment is loaded first if needed.
configure preset=preset:
    {{ dev }} configure {{ preset }}

# Build the daemon and its unit tests; a successful build records the commit
# it was built from, and whether daemon/ or tools/dev.py differed from it, in
# daemon/build/<preset>/.taz-source
build preset=preset: (configure preset)
    {{ dev }} build {{ preset }}

# Remove daemon build directories
clean:
    {{ dev }} clean

# Build preset, then judge every import of its binary (ordinal and delay-load
# ones too) against the export table of each of its floor OSes. A mingw preset
# on Linux, which is also scanned for keyed-event names; windows-release on
# Windows (dumpbin, plus its stamp and libuv's native names).
verify-imports preset=windows_release: (build preset)
    {{ dev }} verify-imports {{ preset }}

# Fetch the floor OSes' export tables and mingw-w64's import definitions (pinned
# sha256) into the cache, so the tests that read them run instead of skipping
export-tables:
    {{ dev }} export-tables

# Build preset, then prove its binary is fully static: no dynamic deps
# (readelf on Linux, dumpbin on Windows), no NSS calls in daemon sources, and
# (Linux) runs from a FROM-scratch image. `just verify-static linux-release`
# fails by design: that preset still links glibc dynamically.
verify-static preset=release: (build preset)
    {{ dev }} verify-static {{ preset }}

# Build preset, then copy its binary, a matching .sha256, LICENSE and
# THIRD_PARTY_NOTICES into out/release/<artifact> (wiping any stale copy).
# Fails on a non-release preset.
release-bundle preset=release: (build preset)
    {{ dev }} release-bundle {{ preset }}

# Check the sha256 digest already shipped in out/release/<artifact> matches
# the binary and the shipped LICENSE/THIRD_PARTY_NOTICES match the repo's —
# catches a stale or truncated copy before it's uploaded as a CI artifact.
# Does NOT depend on `release-bundle`: CI runs that as its own prior step, and
# re-bundling here would just re-verify a fresh copy instead of the one that
# step actually produced. Run `just release-bundle preset` first.
verify-release-bundle preset=release:
    {{ dev }} verify-release-bundle {{ preset }}

# --- tests ------------------------------------------------------------------

# Run a tazd.exe cross-built elsewhere (copied by `just win --with-build`) with --version
# and check it names this checkout's version and commit; no build dependency
smoke-prebuilt preset:
    {{ dev }} smoke-prebuilt {{ preset }}

# Windows: run every suite against a mingw preset's tree cross-built on Linux (the
# VM after `just win --with-build`, and CI's windows runner); no build dependency.
# Every stage runs under a time limit, then it fails if any stage did.
# Flags: --libuv stock,legacy,forced (default legacy,forced), --timeout S (the SYSTEM lane)
test-prebuilt preset *flags:
    {{ dev }} test-prebuilt {{ preset }} {{ flags }}

# Run C unit tests (GoogleTest via ctest). Goes through dev.py so MSVC ASan
# builds find the sanitizer runtime DLL in the MSVC bin directory.
test-c preset=preset: (_test-c-guard preset) (build preset)
    {{ dev }} ctest --test-dir daemon/build/{{ preset }} --output-on-failure

# Refuses a cross-build's tests before `test-c` builds it
[private]
_test-c-guard preset:
    {{ dev }} test-c-guard {{ preset }}

# Run Python unit + integration tests (extra args go to pytest)
test-py *args:
    uv run pytest {{ args }}

# Run tests/remote against a tazd already listening at HOST:PORT. Extra args go
# to pytest verbatim, so a Windows path keeps its backslashes (--remote-tmp DIR,
# --remote-helpers DIR, --remote-restart, ...); see docs/remote-testing.md.
[positional-arguments]
test-remote target *args:
    uv run pytest tests/remote --remote "$@"

# Start the given tazd on loopback with a free port and run tests/remote against
# it, with a local temp dir and the helpers of the binary's own build tree.
test-remote-local tazd *args:
    {{ dev }} test-remote-local {{ tazd }} {{ args }}

# Build preset, then run tests/remote against its tazd alone in a FROM scratch
# docker container (loopback only). A missing docker fails under CI=1.
test-remote-container preset=release *args: (build preset)
    {{ dev }} test-remote-container {{ preset }} {{ args }}

# Run all tests
test: test-c test-py

# Run the C unit tests under every sanitizer this OS supports
[unix]
test-sanitizers: (test-c "linux-asan") (test-c "linux-tsan")

# Run the C unit tests under MSVC AddressSanitizer (no TSan/UBSan on MSVC)
[windows]
test-sanitizers: (test-c "windows-asan")

# Run the C unit tests under Valgrind memcheck (plain debug build, not ASan)
test-valgrind preset=preset: (build preset)
    {{ dev }} valgrind --build-dir daemon/build/{{ preset }}

# Run the marked Valgrind integration subset (pytest)
[unix]
test-py-valgrind preset=preset: (build preset)
    {{ dev }} valgrind-py --daemon daemon/build/{{ preset }}/tazd

# Run the RUN_AS and Windows service integration rows with pytest as SYSTEM
# (creates the taz-runas test account; extra args go to pytest)
[windows]
test-py-system *args: _remove-leftover-service (build preset)
    {{ dev }} test-py-system {{ args }}

# Removes a tazd service an aborted run left from this checkout, before a build
# or a copy has to replace the binary it runs
[windows]
[private]
_remove-leftover-service:
    {{ dev }} remove-leftover-service

# Run each libFuzzer harness from its seed corpus for [seconds] seconds
[unix]
fuzz seconds="60": (build "linux-fuzz")
    {{ dev }} fuzz --build-dir daemon/build/linux-fuzz --seconds {{ seconds }}

# Build with the compiler's static analyzer (GCC -fanalyzer); findings are errors
[unix]
analyze: (build "linux-analyze")

# Build with MSVC /analyze; findings are errors
[windows]
analyze: (build "windows-analyze")

# Coverage: gcov-instrumented C tests + pytest-cov, reports under out/coverage
[unix]
coverage: (test-c "linux-coverage")
    {{ dev }} coverage --build-dir daemon/build/linux-coverage
    uv run pytest --cov=taz --cov-report=term --cov-report=html:out/coverage/python --cov-report=xml:out/coverage/python.xml

# --- formatting -------------------------------------------------------------

# Format everything
fmt: fmt-c fmt-py fmt-proto fmt-cmake fmt-docs

# Verify formatting without changing files
fmt-check: fmt-check-c fmt-check-py fmt-check-proto fmt-check-cmake fmt-check-docs

fmt-c:
    {{ dev }} clang-format

fmt-check-c:
    {{ dev }} clang-format --check

fmt-py:
    uv run ruff format

fmt-check-py:
    uv run ruff format --check

fmt-proto:
    buf format -w rpc

fmt-check-proto:
    buf format -d --exit-code rpc

fmt-cmake:
    {{ dev }} cmake-format

fmt-check-cmake:
    {{ dev }} cmake-format --check

fmt-docs:
    prettier --write .

fmt-check-docs:
    prettier --check .

# --- linting ----------------------------------------------------------------

# Run every linter, formatter check and the generated-code freshness check
# (exactly what CI and the pre-push hook run)
lint: fmt-check lint-c lint-formats lint-py lint-proto proto-check docs-check

# clang-tidy + cppcheck over daemon/src and daemon/include
lint-c preset=preset: (configure preset)
    {{ dev }} clang-tidy --build-dir daemon/build/{{ preset }}
    {{ dev }} cppcheck

# docs/targets.md matches the release artifacts, PE stamps and import floors;
# relative links in the README and docs/ resolve
docs-check:
    {{ dev }} docs-check

# every printf conversion in the daemon is one the conformance test checks
lint-formats:
    {{ dev }} check-formats

# ruff + mypy --strict
lint-py:
    uv run ruff check
    uv run mypy

# buf lint, then buf breaking against main (skipped when main has no schemas yet)
lint-proto:
    buf lint rpc
    {{ dev }} proto-breaking

# --- Windows VM -------------------------------------------------------------
# A disposable linked clone of the TAZ Windows template on Proxmox (settings
# in .env; see tools/win.py). `just win test` reproduces CI's Windows job.

# Clone (if needed) and start the Windows VM, then wait for SSH
win-up:
    {{ win }} up

# Windows VM: up|ssh|reset|down, or RECIPE [ARGS] to push HEAD and run it there
win *args:
    {{ win }} {{ args }}

# Open a shell on the Windows VM
win-ssh:
    {{ win }} ssh

# Destroy the Windows VM and clone a fresh one
win-reset:
    {{ win }} reset

# Destroy the Windows VM
win-down:
    {{ win }} down

# Rebuild the Windows templates from ISO (`all`, ~1.5 h) or only the TAZ layer (`layer`)
[unix]
win-rebuild what="all":
    uv run python tools/winbuild.py {{ what }}
