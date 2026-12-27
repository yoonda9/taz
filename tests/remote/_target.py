"""Parsing of the --remote target and of what it says about its machine."""

from __future__ import annotations

_LINUX_MACHINES = {
    "x86_64": "amd64",
    "i386": "386",
    "i486": "386",
    "i586": "386",
    "i686": "386",
    "aarch64": "arm64",
    "arm64": "arm64",
}
_WINDOWS_MACHINES = {"AMD64": "amd64", "x86": "386", "ARM64": "arm64"}


def parse_remote_target(text: str) -> tuple[str, int]:
    """Split ``HOST:PORT`` or ``[IPv6]:PORT`` into ``(host, port)``."""
    if text.startswith("["):
        host, sep, rest = text[1:].partition("]")
        if not sep or not rest.startswith(":"):
            raise ValueError(f"expected [addr]:port, got {text!r}")
        port_text = rest[1:]
    else:
        host, sep, port_text = text.rpartition(":")
        if not sep or ":" in host:
            raise ValueError(f"expected HOST:PORT, got {text!r}")
    if not host or not port_text.isdigit() or not 0 < int(port_text) < 65536:
        raise ValueError(f"expected HOST:PORT, got {text!r}")
    return host, int(port_text)


def linux_machine_arch(text: str) -> str:
    """``/proc/sys/kernel/arch`` in ``platform``'s arch vocabulary."""
    return _LINUX_MACHINES.get(text.strip(), "unknown")


def windows_machine_arch(echoed: str) -> str:
    """The hardware arch from the echo of
    ``%PROCESSOR_ARCHITEW6432%;%PROCESSOR_ARCHITECTURE%``.

    The first variable exists only under WOW64, where the second describes
    the 32-bit process instead of the machine.
    """
    wow, _, own = echoed.strip().partition(";")
    name = own if wow.startswith("%") else wow
    return _WINDOWS_MACHINES.get(name, "unknown")
