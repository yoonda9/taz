# Remote testing

The remote suite (`tests/remote/`) runs the daemon's operation families
against a `tazd` on another machine. It is how an old or foreign operating
system gets verified: boot it, start `tazd`, run the suite from a Linux
workstation. A passing run is what moves a cell of the [support
matrix](targets.md) to "real OS".

## What it covers, and what it does not

The suite drives every operation family the daemon advertises through the
client: PING, VERSION, CAPABILITY, configuration, EXEC (status, output,
stdin, environment, cwd, timeout, cancel, tree kill), DETACH and tasks,
PROCESS_LIST, INFO, KILL and MONITOR, file and directory operations (a few
MiB compared by sha256, and the SHA-256 a `FILE_PUT` returns on request),
LOG, TIMEOUT_SET, the documented error statuses, and RUN_AS where the daemon
advertises it. RESTART runs only with
`--remote-restart`, last.

Its expectations come from what the target reports (platform, OS version),
never from the machine running pytest, so it uses no local `sys.platform`,
`psutil`, files, signals or clock comparisons. Version-dependent rows key on
the parsed OS version: an empty PROCESS_INFO command line before 8.1, a named
RUN_AS refused before 7.

The ordinary suite (`tests/test_integration.py` and friends) is not
retrofitted: it launches its own daemon on 127.0.0.1, compares pids with the
local `psutil`, reads files directly and picks its Windows or POSIX
expectations from the host it runs on. That cannot work against another
machine, so the two suites stay separate. The remote suite does not run in
the default `just test`: it is not collected without `--remote`.

A forced-legacy build is not tested in remote mode.

## Starting tazd on a target

1. Copy the artifact (`tazd` or `tazd.exe`) to the target.
2. Choose a directory the daemon can write for scratch files (`--remote-tmp`).
3. Run it with a listening address other than loopback:

   ```text
   tazd --host 0.0.0.0 --port 5555
   ```

4. Open the port in the target's firewall, if it has one:

   | Windows                          | Command                                                                                               |
   | -------------------------------- | ----------------------------------------------------------------------------------------------------- |
   | Vista / 2008 and later           | `netsh advfirewall firewall add rule name=taz-remote dir=in action=allow protocol=TCP localport=5555` |
   | XP SP2 and SP3, 2003 SP1 and SP2 | `netsh firewall add portopening TCP 5555 taz-remote`                                                  |
   | 2000, XP RTM and SP1             | none: 2000 has no firewall, and XP's Internet Connection Firewall is off unless enabled               |

   On 8 / 2012 and later, PowerShell's `New-NetFirewallRule` does the same.

The daemon must outlive the session that starts it. On Windows, install it as
a service; where that is not possible, use one of the [other
ways](#without-a-service).

> **Security.** The protocol has no authentication, and the service runs as
> LocalSystem, so **whoever can reach the port controls the machine.** On
> anything but loopback, use it only on a trusted, isolated network. Install it
> from a directory that only administrators can write (`%ProgramFiles%\TAZ`),
> because whoever can replace the exe becomes SYSTEM.

### As a Windows service (recommended)

From an elevated prompt, with `tazd.exe` already copied to
`%ProgramFiles%\TAZ`:

```bat
"%ProgramFiles%\TAZ\tazd.exe" service install --port 5555 --host 0.0.0.0
net start tazd
```

`--port` is required (1 to 65535), since a service has no console to announce
a chosen port on. `--host` defaults to `127.0.0.1`. `install` only registers:
it does not start the service, copy the exe or open the firewall (step 4), and
it refuses if a `tazd` service already exists. `net stop tazd` stops it, and
this removes it, stopping it first if it runs:

```bat
"%ProgramFiles%\TAZ\tazd.exe" service uninstall
```

The service is named `tazd` (display name `TAZ Test Agent Daemon`), starts at
boot without a login and runs as LocalSystem. A logoff does not stop it. The
service control manager restarts it 1 s after its process first dies, 5 s
after the second time and 30 s after every later one; the count starts again
after a day. From Vista on, a failed start (the port is taken, say) counts as
such a failure too; before Vista the service then stays stopped. `sc query
tazd` shows the state and, after a failed start, the Windows error.

A `RESTART` request stops the service and starts it again, so the process id
changes and the port stays the installed one.

The working directory is `%SystemRoot%\System32`, so relative paths in requests
resolve there. A 32-bit `tazd` on 64-bit Windows gets `SysWOW64` under that
name.

The service has been run on Windows Server 2025 only.

### Without a service

Old targets usually have no ssh server, so start the daemon at the target's
console in one of these ways:

- **Any release**, from an open console window, for as long as nobody logs
  off:

  ```bat
  start "" tazd.exe --host 0.0.0.0 --port 5555
  ```

- **XP and later**, as a scheduled task running as SYSTEM (which the RUN_AS
  rows need too), surviving a logoff:

  ```bat
  schtasks /create /tn taz-remote /ru SYSTEM /sc onstart /tr "C:\taz\tazd.exe --host 0.0.0.0 --port 5555"
  schtasks /run /tn taz-remote
  ```

- **XP Professional and 2003**, as a process that outlives the console
  window that starts it (it runs as the caller):

  ```bat
  wmic process call create "C:\taz\tazd.exe --host 0.0.0.0 --port 5555"
  ```

- **2000**, through the `at` service, which runs it once as SYSTEM at the
  given time (a minute or so ahead):

  ```bat
  at 12:00 "C:\taz\tazd.exe --host 0.0.0.0 --port 5555"
  ```

- **Over ssh, with PowerShell 3 or later** (8 / 2012 and later, or 7 with
  WMF 3): `Start-Process` dies with the ssh session, so create the process
  through CIM, as in the [worked example](#worked-example):

  ```powershell
  Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine='C:\taz\tazd.exe --host 0.0.0.0 --port 5555'}
  ```

Run one suite session per target at a time. Before 8.1, PROCESS_INFO has no
command line, so the leftover check cannot tell two sessions' helpers apart,
and it would count and kill the other session's.

> **Security.** `tazd` has no authentication. A listener on a non-loopback
> address gives remote command execution to anyone who can reach the port.
> Use an isolated test network, or keep the listener on loopback and reach it
> through an SSH tunnel (`ssh -L 5555:127.0.0.1:5555 target`). Remove the
> firewall rule afterwards.

## Helpers

The suite uploads small helper programs (`taz_test_echo`, `taz_test_sleeper`,
`taz_test_exiter`, `taz_test_treeparent`) over FILE_PUT, so the target needs
nothing but `tazd`. Point `--remote-helpers` at a local directory holding the
ones built for the target:

- **Any Windows target:** the `mingw-i686-release` build's tests directory,
  `daemon/build/mingw-i686-release/tests`, whatever the daemon's own
  architecture. They are built with the same 5.0 stamp and legacy libuv as
  `taz-windows-x86`, but `verify-imports` judges only `tazd.exe`, so their
  imports are not gated: a 2000 or XP boot checks that they load.
- **Linux:** the tests directory of the musl preset that matches the target's
  architecture, such as `daemon/build/linux-musl-release/tests`.

## Running it

```sh
just test-remote HOST:PORT --remote-tmp DIR --remote-helpers LOCAL_DIR [pytest args]
```

Run it from Linux or macOS: the recipe passes its arguments through a POSIX
shell, so a Windows path in them keeps its backslashes. From a Windows
workstation, run `uv run pytest tests/remote --remote HOST:PORT ...` instead.
A target that cannot be reached, or a missing option, stops the run with one
message (exit status 4).

Options (registered in the root `conftest.py`):

| Option                 | Meaning                                                    |
| ---------------------- | ---------------------------------------------------------- |
| `--remote HOST:PORT`   | the target's `tazd` (IPv6 as `[addr]:port`)                |
| `--remote-tmp DIR`     | a directory on the target the daemon can write             |
| `--remote-helpers DIR` | local directory with the target's helper binaries          |
| `--remote-restart`     | also run RESTART, last (the daemon reconnects on the port) |
| `--remote-run-as USER` | a named account on a Windows target, for the RUN_AS row    |

The report header says what was tested:

```text
remote tazd HOST:PORT: tazd <version>, <platform>, <os version>
```

The suite makes a `taz-remote-<random>` directory under `--remote-tmp`. At
the end it gives its helpers a few seconds to exit, kills any that are still
running from that directory, removes it and pings. A leftover process fails
the session. The RUN_AS rows run only when the daemon advertises RUN_AS: on
Linux when it runs as root, on Windows when it runs as SYSTEM and
`--remote-run-as` names an account.

Two recipes run the suite without a second machine:

- `just test-remote-local TAZD [pytest args]` starts the given `tazd` on
  127.0.0.1 on a free port, runs the suite with a local temporary directory
  and the helpers from the binary's own build tree, and stops it. It is the
  same host, so it checks the target-OS expectations, not the separation.
  CI's Windows release job runs it.
- `just test-remote-container [preset] [pytest args]` (Linux, docker) builds a
  `FROM scratch` image holding that preset's `tazd` and a two-line
  `/etc/passwd` and `/etc/group` (RUN_AS looks accounts up there), runs it
  detached as root under docker's init with its port published on loopback,
  waits for the daemon's `LISTENING` line, runs the suite, and removes the
  container and the image. The container has its own filesystem and process
  namespace, so a row that quietly reads the pytest host's files or processes
  fails there. CI runs it for the musl x64 and i686 builds, and a missing
  docker fails the run under `CI=1`.

Never start a daemon on a non-loopback address on a machine you care about.

## Recording a result

When a run passes on a new OS, update [targets.md](targets.md):

1. Change the matrix cell to `real OS (<where>)`.
2. Add a row to the verification record with the date, the commit (the one
   that built the artifact) and the suite's header line.
3. Tick off the matching boot checklist items.
4. Run `just docs-check`.

## Worked example

From a Linux host to a disposable Windows Server 2025 clone (build 26100),
on 2026-12-23 at `8554850`. On the clone, over ssh (PowerShell), for each
artifact's `tazd.exe` and port:

```powershell
New-NetFirewallRule -DisplayName taz-remote-5386 -Direction Inbound -Protocol TCP -LocalPort 5386 -Action Allow
Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine='C:\taz\daemon\build\mingw-i686-release\tazd.exe --host 0.0.0.0 --port 5386'}
```

Then from Linux, with the helpers of the `mingw-i686-release` build:

```sh
just test-remote 192.168.1.220:5386 \
  --remote-tmp 'C:\Users\user\AppData\Local\Temp' \
  --remote-helpers daemon/build/mingw-i686-release/tests
```

And on the clone afterwards:

```powershell
Stop-Process -Name tazd -Force
Remove-NetFirewallRule -DisplayName taz-remote-5386
```

| Artifact                 | Header line                                                                                         | Result                                  |
| ------------------------ | --------------------------------------------------------------------------------------------------- | --------------------------------------- |
| `taz-windows-x86`        | `tazd 0.1.0, windows/386, Microsoft Windows [Version 10.0.26100.32230]`                             | 80 passed, 4 skipped, 1 deselected, 4 s |
| `taz-windows-x64-legacy` | `tazd 0.1.0, windows/amd64, Microsoft Windows [Version 10.0.26100.32230]`                           | 80 passed, 4 skipped, 1 deselected, 4 s |
| `taz-windows-x64`        | `tazd 0.1.0, windows/amd64, Microsoft Windows [Version 10.0.26100.32230]` (with `--remote-restart`) | 81 passed, 4 skipped, 5 s               |

Three skips are the RUN_AS rows (the daemon ran as an unprivileged user, so
it did not advertise RUN_AS) and one is FILE_CHMOD, which has no meaning on
Windows.
