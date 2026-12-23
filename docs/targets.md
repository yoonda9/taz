# Supported targets

What each release artifact is built to run on, and what has been verified on a
real operating system. `just docs-check` keeps the artifact table and the
matrix below in step with the build (`tools/dev.py`, `ci.yml`).

## Artifacts

<!-- docs-check:artifacts -->

| Artifact                 | Preset                       | Toolchain                | Arch    | Floor                        | PE stamp | Import floors                                                                                     |
| ------------------------ | ---------------------------- | ------------------------ | ------- | ---------------------------- | -------- | ------------------------------------------------------------------------------------------------- |
| `taz-linux-x64`          | `linux-musl-release`         | Bootlin musl GCC, static | x86_64  | Linux kernel 3.10            | n/a      | n/a                                                                                               |
| `taz-linux-i686`         | `linux-musl-i686-release`    | Bootlin musl GCC, static | i686    | Linux kernel 3.10            | n/a      | n/a                                                                                               |
| `taz-linux-aarch64`      | `linux-musl-aarch64-release` | Bootlin musl GCC, static | aarch64 | Linux kernel 3.10            | n/a      | n/a                                                                                               |
| `taz-windows-x64`        | `windows-release`            | MSVC 14.51, static UCRT  | x86_64  | Windows 10 / Server 2016     | 10.0     | Windows Vista x64 (YY-Thunks 6.0.6000)                                                            |
| `taz-windows-x86`        | `mingw-i686-release`         | llvm-mingw, msvcrt       | i686    | Windows 2000 SP4             | 5.0      | Windows 2000 SP4 x86 (derived from mingw-w64 d3ebccee)<br>Windows XP SP3 x86 (YY-Thunks 5.1.2600) |
| `taz-windows-x64-legacy` | `mingw-x86_64-release`       | llvm-mingw, msvcrt       | x86_64  | Windows XP x64 / Server 2003 | 5.2      | Windows Server 2003 / XP x64 (YY-Thunks 5.2.3790)                                                 |

<!-- /docs-check:artifacts -->

The Linux floor is libuv's, and it is assumed: libuv 1.51.0's
`SUPPORTED_PLATFORMS.md` gives kernel 3.10 for glibc builds but only
"musl >= 1.0" for musl ones. The musl builds are compiled against the Bootlin
sysroot's 5.10 kernel headers, and none has run on a kernel older than Ubuntu
24.04's.

## Support by operating system

Each cell gives the support level (full, best effort, out, or n/a for the
wrong architecture), then what has been verified. "Static gates + forced
lane" means the artifact's imports pass its floor table and its fallback
paths ran, forced, on a modern host; "untested" means nothing specific to
that release has run. The only real operating
systems anything has run on are Windows Server 2025 (the CI runner and the
test VM; `taz-windows-x86` under WOW64), Ubuntu 24.04 x86_64 and
`ubuntu-24.04-arm`. Every other cell rests on the static gates and the
forced-fallback lane, which prove the fallback code compiles and runs, not
that it is right on the real kernel, or is untested.

<!-- docs-check:matrix -->

| OS                               | `taz-linux-x64`                  | `taz-linux-i686`                                | `taz-linux-aarch64`                    | `taz-windows-x64`                                      | `taz-windows-x86`                                                      | `taz-windows-x64-legacy`                                   |
| -------------------------------- | -------------------------------- | ----------------------------------------------- | -------------------------------------- | ------------------------------------------------------ | ---------------------------------------------------------------------- | ---------------------------------------------------------- |
| Windows 2000 SP4                 | n/a                              | n/a                                             | n/a                                    | n/a                                                    | best effort; static gates + forced lane; boot pending (TAZ-40)         | n/a                                                        |
| Windows XP RTM–SP2 x86           | n/a                              | n/a                                             | n/a                                    | n/a                                                    | best effort; untested                                                  | n/a                                                        |
| Windows XP SP3 x86               | n/a                              | n/a                                             | n/a                                    | n/a                                                    | full; static gates + forced lane; boot pending (TAZ-37)                | n/a                                                        |
| Windows XP x64 / Server 2003 SP2 | n/a                              | n/a                                             | n/a                                    | out                                                    | full; static gates + forced lane; boot pending (TAZ-38)                | full; static gates + forced lane; boot pending (TAZ-38)    |
| Windows Vista / Server 2008      | n/a                              | n/a                                             | n/a                                    | out                                                    | full; static gates + forced lane; no boot planned                      | full; static gates + forced lane; no boot planned          |
| Windows 7 / Server 2008 R2       | n/a                              | n/a                                             | n/a                                    | out                                                    | full; static gates + forced lane; boot pending (TAZ-39)                | full; static gates + forced lane; boot pending (TAZ-39)    |
| Windows 8 / Server 2012          | n/a                              | n/a                                             | n/a                                    | out                                                    | full; static gates + forced lane; no boot planned                      | full; static gates + forced lane; no boot planned          |
| Windows 8.1 / Server 2012 R2     | n/a                              | n/a                                             | n/a                                    | out                                                    | full; static gates + forced lane; 2012 R2 smoke pending                | full; static gates + forced lane; 2012 R2 smoke pending    |
| Windows 10 / Server 2016–2022    | n/a                              | n/a                                             | n/a                                    | full; untested                                         | full; untested                                                         | full; untested                                             |
| Windows 11 / Server 2025         | n/a                              | n/a                                             | n/a                                    | full; real OS (VM) on Server 2025, Windows 11 untested | full; real OS (CI, VM) on Server 2025 under WOW64, Windows 11 untested | full; real OS (CI, VM) on Server 2025, Windows 11 untested |
| Windows Server Core x64          | n/a                              | n/a                                             | n/a                                    | full; untested                                         | full; untested                                                         | full; untested                                             |
| Windows on ARM64 (emulation)     | n/a                              | n/a                                             | n/a                                    | best effort; untested                                  | best effort; untested                                                  | best effort; untested                                      |
| Linux x86_64, kernel 3.10+       | full; real OS (CI, Ubuntu 24.04) | full; real OS (CI, Ubuntu 24.04, x86_64 kernel) | n/a                                    | n/a                                                    | n/a                                                                    | n/a                                                        |
| Linux i686, kernel 3.10+         | n/a                              | full; untested on a native i686 kernel          | n/a                                    | n/a                                                    | n/a                                                                    | n/a                                                        |
| Linux aarch64, kernel 3.10+      | n/a                              | n/a                                             | full; real OS (CI, `ubuntu-24.04-arm`) | n/a                                                    | n/a                                                                    | n/a                                                        |

<!-- /docs-check:matrix -->

## Verification record

Dates are UTC; the commit is the last one that changed code the run used.

| What                                                          | Where                                                 | Date       | Commit    |
| ------------------------------------------------------------- | ----------------------------------------------------- | ---------- | --------- |
| Full CI on all six artifacts (before the 10.0 stamp)          | GitHub: Ubuntu 24.04, `ubuntu-24.04-arm`, Server 2025 | 2026-12-22 | `641c8c5` |
| `taz-windows-x86` and `taz-windows-x64-legacy`, every suite   | Server 2025 VM (`test-prebuilt`)                      | 2026-12-23 | `8554850` |
| `taz-windows-x64` at stamp 10.0, every suite and SYSTEM lane  | Server 2025 VM                                        | 2026-12-23 | `8554850` |
| Remote suite against all three Windows artifacts over the net | Server 2025 VM, from Linux                            | 2026-12-23 | `8554850` |
| Remote suite in a `FROM scratch` container (musl x64, i686)   | Linux host with docker                                | 2026-12-23 | `8554850` |

The remote runs' header lines, which name the daemon's platform and OS, are in
[Remote testing](remote-testing.md#worked-example).

## Which artifact to use

- **32-bit Windows** (2000 SP4 through 10): `taz-windows-x86`. On 64-bit
  Windows it also runs under WOW64.
- **Windows XP x64 and Server 2003 up to 8.1 and Server 2012 R2:**
  `taz-windows-x64-legacy`.
- **Windows 10 / Server 2016 and later:** `taz-windows-x64`. The legacy x64
  build runs there too, so use it where one binary has to cover old and new
  hosts.
- **Linux:** the artifact for the machine's architecture. All three are
  static musl builds with no libc dependency.

### Why `taz-windows-x64` floors at Windows 10

Its imports are Vista-clean (`verify-imports` judges them against the Vista
x64 table), but the toolset that builds it no longer targets anything older
than Windows 10: Microsoft's
["What's new for MSVC"](https://learn.microsoft.com/en-us/cpp/overview/what-s-new-for-msvc)
says Build Tools 14.50 and later no longer target Windows 7, 8 or 8.1 or
their Server versions, and CI builds with 14.51. The binary is therefore
stamped 10.0 (OS and subsystem version). An older Windows is expected to
refuse to load it instead of failing later, though no pre-10 host has tried
yet. Windows 8.1, 8, 7 and Vista, Server 2012 R2 down to 2008, and 2003 and
XP x64 are served by `taz-windows-x64-legacy`, not by this artifact.

## Known limits

- **RUN_AS before Windows 7 is SYSTEM-only.** Named accounts are refused
  there. On Windows 7 and later, local accounts are tested (the SYSTEM lane on
  Server 2025). Domain accounts are implemented (S4U) but untested: no lane
  has a domain controller.
- **RUN_AS on Linux** sets the uid and the primary gid only, not
  supplementary groups.
- **Pipes before Windows Vista:** `uv_pipe_open` on an inherited synchronous
  handle cannot be closed while a read is blocked, since the OS has no
  `CancelSynchronousIo`. libuv before v1.21 had the same limit; tazd only
  creates overlapped pipes. `pipe_getsockname_blocking` stays on the forced
  libuv list for it.
- **PROCESS_INFO's command line is empty before Windows 8.1.**
- **gtest needs Windows 7.** The C unit tests built with llvm-mingw's libc++
  never run on XP, 2003 or Vista; the real-OS lane there is the remote suite.
- **Windows 2000 imports come from a derived table**, not a dump of a real
  install (mingw-w64's `.def` version headers plus checked lists for six
  DLLs). `CreateWellKnownSid` is classed as Windows 2000 there but Microsoft
  documents it as XP; tazd does not import it.
- **The forced-legacy lane is not a real old OS.** It forces every fallback
  on a modern host. It proves the fallback code compiles and runs, not that
  the old kernel behaves as assumed.
- **Server 2012 R2 smoke:** `taz-windows-x86` (under WOW64) and
  `taz-windows-x64-legacy` on a 2012 R2 VM in remote mode, once that VM
  exists.

## Boot checklists

What each real boot has to confirm. Run the [remote
suite](remote-testing.md) there and add what is listed here by hand.

**Every legacy Windows target (XP SP3, 2003 SP2, 7, 2000 SP4):**

- `tazd --version` prints, and the header line of the remote suite names the
  right OS.
- The image loads with `DllCharacteristics` `0x8140` (i686) or `0x8160`
  (x86_64). If a boot refuses the exe, the strip is lld's
  `--disable-dynamicbase,--disable-nxcompat,--disable-high-entropy-va`.
- The pre-Vista `PROCESS_VM_READ` choice at each `OpenProcess` site:
  enumerate, inspect and watch work with it; start-key and kill work without.
  A modern host grants either mask, so only a real boot checks it.
- The suite's version-dependent rows fall the right way: empty command line
  before 8.1, named RUN_AS refused before 7.
- The helpers load. `verify-imports` judges only `tazd.exe`, so their imports
  are not gated; a helper that fails to load fails every row that uses it.

**Every target before Vista (2000 SP4, XP SP3, 2003 SP2):**

- The `GetModuleFileNameExW` path, which the VM runs only under the version
  override.
- Spawning under the pre-Vista rights. The forced lane pins the version
  checks to Windows 7 / 8 behaviour, so its spawn rows ran with Win7/8 rights
  and lookups, not the XP profile.

**Windows XP SP3 (TAZ-37):** XP loads an i686 image with lld's default 0xBC
load-config table (the PE spec asks for 64 bytes on x86 for XP). This goes
first.

**Windows Server 2003 SP2 (TAZ-38):** `taz-windows-x64-legacy` natively and
`taz-windows-x86` under WOW64.

**Windows 7 (TAZ-39):** the pre-Win8 EXEC job-nesting fix (a command's output
comes back, and tree kill still works).

**Windows 2000 SP4 (TAZ-40):**

- A real dump of the install's exports can replace the derived table.
- The four static 2000 gaps are closed by lookups, so check that the image
  loads and takes the fallbacks: `GetSystemInfo`, `NtQueryInformationProcess`,
  no dump, `UV_ENOTSUP`.
- libuv's `platform_output` and `can_ipv6()` tests on a host where
  `GetAdaptersAddresses` is missing, which the forced lane does not reach.

The media for all four is TAZ-36.

## Moving a cell to "real OS"

1. Run the remote suite against the artifact on that OS
   ([Remote testing](remote-testing.md)).
2. In the matrix, replace the cell's verification text with
   `real OS (<where>)`, and add a row to the verification record with the
   date, the commit and the suite's header line.
3. Run `just docs-check` and `just fmt-docs`.
