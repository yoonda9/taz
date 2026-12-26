"""TazClient: high-level API for the TAZ daemon."""

from __future__ import annotations

import time
from collections.abc import Callable
from types import TracebackType

from google.protobuf.message import Message

from taz.c3.command import CommandNamespace
from taz.c3.connection import Connection
from taz.c3.directory import DirectoryNamespace
from taz.c3.errors import (
    TazConnectionLost,
    TazError,
    TazPriorityError,
    TazProtocolError,
)
from taz.c3.file import FileNamespace
from taz.c3.logs import LogEntry
from taz.c3.process import ProcessNamespace
from taz.c3.protocol.dispatch import Dispatcher, PriorityPolicy
from taz.c3.protocol.frame import Frame, wait_readable
from taz.c3.settings import Backlog, Keepalive
from taz.c3.task import TaskNamespace
from taz.v1 import advanced_pb2, common_pb2, daemon_control_pb2


def _parse_error(frame: Frame) -> None:
    """Raise TazError from an ERROR frame."""
    info = common_pb2.ErrorInfo()
    info.ParseFromString(frame.payload)
    raise TazError(info.code, info.message, info.detail)


class TazClient:
    """High-level client for the TAZ daemon.

    Usage::

        with TazClient("127.0.0.1", 5555) as client:
            client.ping()
            info = client.version()
            result = client.command.exec("ls", args=["-la", "/tmp"])

    ``priority_policy`` decides what happens to a detached task's
    CRITICAL-priority failure (a PRIORITY error): ``"raise"`` (the default)
    raises ``TazPriorityError`` from the discrete call in flight, or from the
    next one, before it sends anything, when the error arrived during a
    stream or with no call in flight. ``"queue"`` appends it to
    ``priority_errors`` and calls ``on_priority_error``, if given, from
    inside whichever call is reading; that callback must not call back into
    the client, and an exception it raises is logged (logger
    ``taz.c3.protocol.dispatch``) and ignored.
    """

    def __init__(
        self,
        host: str,
        port: int,
        *,
        timeout: float | None = None,
        keepalive: Keepalive | None = None,
        backlog: Backlog | None = None,
        priority_policy: PriorityPolicy = "raise",
        on_priority_error: Callable[[TazPriorityError], None] | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._keepalive = keepalive if keepalive is not None else Keepalive()
        self._conn = Connection(timeout=timeout)
        self._dispatcher = Dispatcher(
            self._conn,
            backlog,
            priority_policy=priority_policy,
            on_priority_error=on_priority_error,
        )
        self.command = CommandNamespace(self)
        self.file = FileNamespace(self)
        self.directory = DirectoryNamespace(self)
        self.process = ProcessNamespace(self)
        self.task = TaskNamespace(self)

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    def connect(self) -> None:
        """Open the TCP connection and complete the CAPABILITY handshake."""
        self._conn.connect(self._host, self._port)

    def close(self) -> None:
        """Close the underlying socket."""
        self._conn.close()

    @property
    def closed(self) -> bool:
        """Mirrors ``Connection.closed``."""
        return self._conn.closed

    def __enter__(self) -> TazClient:
        self.connect()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    @property
    def priority_errors(self) -> list[TazPriorityError]:
        """Every PRIORITY error seen so far, recorded under ``policy="queue"``."""
        return self._dispatcher.priority_errors

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _call[M: Message](
        self,
        opcode: int,
        payload: bytes,
        response_type: type[M],
        keepalive: Keepalive | None,
        *,
        on_stream_id: Callable[[int], None] | None = None,
        discrete: bool = True,
    ) -> M:
        kv = keepalive if keepalive is not None else self._keepalive
        if discrete:
            # A PRIORITY error deferred during a stream is raised here,
            # before this call's request exists on the daemon.
            self._dispatcher.raise_pending_priority()
        stream_id = self._conn.send_request(opcode, payload)
        if on_stream_id is not None:
            on_stream_id(stream_id)
        try:
            frame = self._dispatcher.recv_response(
                stream_id,
                kv,
                expected_opcode=opcode,
                response_type=response_type,
                discrete=discrete,
            )
        except TazPriorityError:
            # Not a connection failure: the dispatcher has only closed the
            # interrupted call's own stream (so its late RESPONSE is
            # discarded), leaving the connection itself fully usable.
            raise
        except BaseException as exc:
            # wait_readable may raise outside Connection._io so ensure the
            # connection is closed and the failure recorded here too.
            if self._conn._failure is None:
                self._conn._failure = exc
            self._conn.close()
            raise
        if frame.type == common_pb2.FRAME_TYPE_ERROR:
            _parse_error(frame)
        resp = response_type()
        resp.ParseFromString(frame.payload)
        return resp

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def ping(self, keepalive: Keepalive | None = None) -> None:
        """Send a FRAME_TYPE_PING and wait for FRAME_TYPE_PONG."""
        self._conn._check_failure()
        kv = keepalive if keepalive is not None else self._keepalive
        # _send_ping wraps the send in _io(), handling send-side failures.
        self._conn._send_ping()
        # recv_pong may raise via wait_readable outside _io, so record here.
        try:
            self._dispatcher.recv_pong(kv)
        except BaseException as exc:
            if self._conn._failure is None:
                self._conn._failure = exc
            self._conn.close()
            raise

    def version(
        self, keepalive: Keepalive | None = None
    ) -> daemon_control_pb2.VersionResponse:
        """Return the daemon's version information.

        ``host_info`` (OS version, hardware and process architecture, the
        daemon's own OS floor) is unset on a daemon older than protocol 1.1:
        check ``HasField("host_info")``.
        """
        req = daemon_control_pb2.VersionRequest()
        return self._call(
            common_pb2.OPCODE_VERSION,
            req.SerializeToString(),
            daemon_control_pb2.VersionResponse,
            keepalive,
        )

    def capabilities(self) -> daemon_control_pb2.CapabilityPayload:
        """Return the CAPABILITY payload received during the handshake.

        ``host_info`` (OS version, hardware and process architecture, the
        daemon's own OS floor) is unset on a daemon older than protocol 1.1:
        check ``HasField("host_info")``.
        """
        return self._conn.capabilities

    def config_get(
        self,
        keys: list[str] | None = None,
        keepalive: Keepalive | None = None,
    ) -> dict[str, str]:
        """Return the daemon's current configuration.

        If ``keys`` is given, only those keys are returned.  Unknown keys are
        silently omitted.  With no ``keys`` argument all keys are returned.
        """
        req = daemon_control_pb2.ConfigurationGetRequest()
        if keys:
            req.keys.extend(keys)
        resp = self._call(
            common_pb2.OPCODE_CONFIGURATION_GET,
            req.SerializeToString(),
            daemon_control_pb2.ConfigurationGetResponse,
            keepalive,
        )
        return {kv.key: kv.value for kv in resp.config}

    def config_update(
        self,
        config: dict[str, str],
        keepalive: Keepalive | None = None,
    ) -> daemon_control_pb2.ConfigurationUpdateResponse:
        """Apply ``config`` key/value pairs to the daemon configuration.

        Returns the full ``ConfigurationUpdateResponse`` so callers can inspect
        ``applied`` and ``rejected`` lists.
        """
        req = daemon_control_pb2.ConfigurationUpdateRequest()
        for key, value in config.items():
            kv = req.config.add()
            kv.key = key
            kv.value = value
        return self._call(
            common_pb2.OPCODE_CONFIGURATION_UPDATE,
            req.SerializeToString(),
            daemon_control_pb2.ConfigurationUpdateResponse,
            keepalive,
        )

    def timeout(self, timeout_ms: int, keepalive: Keepalive | None = None) -> int:
        """Set the connection's default COMMAND_EXEC timeout, in milliseconds.

        Returns the previous default. Applies only to COMMAND_EXEC calls
        dispatched after this one returns, and only when their own
        ``timeout_ms`` is 0 (a nonzero per-call ``timeout_ms`` always
        overrides it). 0 disables the default.
        """
        req = advanced_pb2.TimeoutSetRequest(timeout_ms=timeout_ms)
        resp = self._call(
            common_pb2.OPCODE_TIMEOUT_SET,
            req.SerializeToString(),
            advanced_pb2.TimeoutSetResponse,
            keepalive,
        )
        return resp.previous_ms

    def run_as(self, user: str, keepalive: Keepalive | None = None) -> str:
        """Set (or, with ``user=""``, reset) the connection's RUN_AS identity.

        Returns the ``effective_user`` now in effect: ``user``, or after a
        reset the daemon's own user. Applies only to subsequent COMMAND_EXEC
        calls that do not pass their own ``as_user``. The child also gets
        that user's environment unless ``env`` overrides it: ``USER``,
        ``LOGNAME`` and ``HOME`` on POSIX, the user's own profile
        environment on Windows. Raises ``TazError(NOT_SUPPORTED)`` locally,
        without sending anything, if the daemon does not advertise RUN_AS
        (it runs neither as root nor, on Windows, as SYSTEM).
        """
        req = advanced_pb2.RunAsRequest(user=user)
        resp = self._call(
            common_pb2.OPCODE_RUN_AS,
            req.SerializeToString(),
            advanced_pb2.RunAsResponse,
            keepalive,
        )
        return resp.effective_user

    def log(
        self,
        lines: int = 100,
        since: int = 0,
        level: str = "DEBUG",
        keepalive: Keepalive | None = None,
    ) -> list[LogEntry]:
        """Return up to ``lines`` recorded log entries, oldest first.

        ``lines=0`` returns every matching entry. ``since`` excludes entries
        at or before that Unix timestamp. ``level`` is a minimum, one of
        ``"DEBUG"``, ``"INFO"``, ``"WARN"`` or ``"ERROR"`` (case-sensitive;
        empty means DEBUG); anything else raises
        ``TazError(INVALID_REQUEST)``. A chunked ``LogResponse`` (more than
        64 entries) is merged by the dispatcher before this method sees it.
        """
        req = advanced_pb2.LogRequest(lines=lines, since=since, level=level)
        resp = self._call(
            common_pb2.OPCODE_LOG,
            req.SerializeToString(),
            advanced_pb2.LogResponse,
            keepalive,
        )
        return [
            LogEntry(
                timestamp=entry.timestamp, level=entry.level, message=entry.message
            )
            for entry in resp.entries
        ]

    def cancel(self, stream_id: int, keepalive: Keepalive | None = None) -> bool:
        """Cancel the transfer on ``stream_id``.

        Returns the daemon's ``cancelled`` verdict. Afterwards, the dispatcher
        discards any further frame for ``stream_id`` (late or already
        buffered). Raises ``TazError(NOT_SUPPORTED)`` without sending anything
        if the daemon does not advertise CANCEL.
        """
        return self._cancel(stream_id, keepalive, discrete=True)

    def _cancel(
        self, stream_id: int, keepalive: Keepalive | None, *, discrete: bool
    ) -> bool:
        # discrete=False is for cleanup (closing a stream, abandoning a
        # transfer): it neither raises a deferred PRIORITY error nor is
        # interrupted by a new one, which stays deferred instead.
        req = advanced_pb2.CancelRequest(target_stream_id=stream_id)
        was_already_closed = self._dispatcher.is_closed(stream_id)
        resp = self._call(
            common_pb2.OPCODE_CANCEL,
            req.SerializeToString(),
            advanced_pb2.CancelResponse,
            keepalive,
            discrete=discrete,
        )
        self._dispatcher.close_after_cancel(stream_id, was_already_closed)
        return resp.cancelled

    def restart(self, delay_ms: int = 0, keepalive: Keepalive | None = None) -> int:
        """Ask the daemon to restart after ``delay_ms`` and return the delay it used.

        The daemon clamps ``delay_ms`` to its own minimum; the return value
        is that ``effective_delay_ms``. The daemon closes this connection
        once the delay elapses, so this call then discards any frames still
        arriving and waits for that closure, bounded by
        ``effective_delay_ms / 1000 + keepalive.timeout`` (unbounded when
        that timeout is infinite, as with ``Keepalive.OFF``); it then closes
        the socket itself, so later calls raise ``TazConnectionLost``, as
        after any lost connection. Raises ``TazProtocolError`` if the daemon
        does not close the connection within that bound, or
        ``TazError(BUSY)`` (leaving the connection open) if a shutdown is
        already in progress. Raises ``TazError(NOT_SUPPORTED)`` locally,
        without sending anything, if the daemon does not advertise RESTART.
        """
        kv = keepalive if keepalive is not None else self._keepalive
        req = daemon_control_pb2.RestartRequest(delay_ms=delay_ms)
        resp = self._call(
            common_pb2.OPCODE_RESTART,
            req.SerializeToString(),
            daemon_control_pb2.RestartResponse,
            kv,
        )
        effective_delay_ms = resp.effective_delay_ms
        max_wait = effective_delay_ms / 1000 + kv.timeout
        # An infinite keepalive timeout means no bound at all; a socket
        # timeout of inf would overflow.
        deadline = None if max_wait == float("inf") else time.monotonic() + max_wait
        while True:
            remaining: float | None = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    failure = TazProtocolError(
                        "daemon did not close the connection within"
                        f" {max_wait:g} s of acknowledging RESTART"
                    )
                    if self._conn._failure is None:
                        self._conn._failure = failure
                    self._conn.close()
                    raise failure
            sock = self._conn._sock
            try:
                ready = sock is not None and wait_readable(sock, remaining)
            except TazConnectionLost:
                break
            if ready:
                try:
                    self._conn.recv_frame()
                except TazConnectionLost:
                    break
        self._conn._failure = TazConnectionLost("connection closed by daemon restart")
        self._conn.close()
        return effective_delay_ms
