"""Scriptable ``pywin32`` module fakes for the named-pipe transport tests.

The Windows named-pipe transport cannot run on POSIX, so these fakes stand in
for ``pywintypes``, ``win32event``, ``win32file``, and ``win32pipe``. They are
deliberately scriptable: each fake takes a list of results that it consumes in
order, so a test can describe an exact Windows interaction sequence.

The adapter that wires these fakes into the transport lives in
:mod:`cmd_mox.unittests._named_pipe_backend_fakes`; both modules are re-exported
by :mod:`cmd_mox.unittests._named_pipe_fakes`.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from cmd_mox.ipc.windows import ERROR_MORE_DATA, NamedPipeCreateSpec, PyWinErrorProtocol

if typ.TYPE_CHECKING:
    import collections.abc as cabc

type Scripted = object | BaseException | cabc.Callable[[], object]

UNEXPECTED_WINERROR: typ.Final[int] = 4321


class FakeWinError(PyWinErrorProtocol):
    """Stand-in for ``pywintypes.error`` carrying a Windows error code."""

    def __init__(self, winerror: int | None = None) -> None:
        """Build the fake error, optionally carrying a Windows error code."""
        super().__init__(f"fake win32 failure {winerror}")
        if winerror is not None:
            # Omitting the attribute models pywin32 errors lacking a code.
            self.winerror = winerror


class FakeOverlapped:
    """Stand-in for ``pywintypes.OVERLAPPED``."""

    def __init__(self) -> None:
        """Create an overlapped structure with no event attached."""
        self.hEvent: object | None = None


class FakePyWinTypes:
    """Fake ``pywintypes`` module exposing the pieces the transport uses."""

    error = FakeWinError
    OVERLAPPED = FakeOverlapped


class FakeEventHandle:
    """Opaque stand-in for a Win32 event handle."""


def resolve_scripted(item: Scripted) -> object:
    """Return the next scripted result, raising or calling it as needed.

    Returns
    -------
    object
        The scripted value, or the return value of a scripted callable.
    """
    if isinstance(item, BaseException):
        raise item
    if callable(item):
        # Scripted callables are side effects such as ``Event.set``.
        return typ.cast("cabc.Callable[[], object]", item)()
    return item


@dc.dataclass(slots=True, frozen=True)
class IoCall:
    """One recorded I/O lifecycle call, kept in a shared order trace.

    Parameters
    ----------
    operation:
        Name of the call, such as ``"cancel"``, ``"drain"``, ``"close"``,
        ``"write"`` or ``"flush"``.
    handle:
        The handle the call was made on, when the call has one.
    overlapped:
        The overlapped structure the call identified, when it has one.
    """

    operation: str
    handle: object | None = None
    overlapped: object | None = None


@dc.dataclass(slots=True)
class ScriptedRead:
    """One scripted overlapped read outcome.

    Parameters
    ----------
    data:
        Bytes copied into the caller's buffer.
    status:
        Status ``ReadFile`` reports immediately; ``ERROR_IO_PENDING`` makes the
        transport wait on the overlapped event.
    more:
        Whether ``GetOverlappedResult`` reports ``ERROR_MORE_DATA``.
    error:
        Optional error raised from ``GetOverlappedResult`` instead.
    start_error:
        Optional error raised from ``ReadFile`` itself, once the buffer has
        been filled. Windows reports a still-pending overlapped read this way,
        so it models ``ERROR_IO_PENDING`` as a raised error rather than a
        returned status.
    """

    data: bytes = b""
    status: int = 0
    more: bool = False
    error: BaseException | None = None
    start_error: BaseException | None = None


@dc.dataclass(slots=True)
class ScriptedWrite:
    """One scripted overlapped write outcome.

    Parameters
    ----------
    status:
        Status ``WriteFile`` reports immediately; ``ERROR_IO_PENDING`` makes the
        transport wait on the overlapped event.
    error:
        Optional error raised from ``GetOverlappedResult`` instead.
    start_error:
        Optional error raised from ``WriteFile`` itself, once the payload has
        been recorded.
    """

    status: int = 0
    error: BaseException | None = None
    start_error: BaseException | None = None


class FakeWin32File:
    """Fake ``win32file`` module recording handle and overlapped I/O calls."""

    GENERIC_READ = 0x8000_0000
    GENERIC_WRITE = 0x4000_0000
    FILE_FLAG_OVERLAPPED = 0x4000_0000
    OPEN_EXISTING = 3

    def __init__(
        self,
        create_file_result: Scripted = None,
        reads: list[ScriptedRead] | None = None,
        writes: list[ScriptedWrite] | None = None,
        flush_errors: list[BaseException] | None = None,
    ) -> None:
        """Script the handle result and the overlapped reads and writes.

        Parameters
        ----------
        create_file_result:
            Result of the next ``CreateFile`` call.
        reads:
            Scripted overlapped read outcomes, consumed in order.
        writes:
            Scripted overlapped write outcomes, consumed in order.
        flush_errors:
            Errors raised by successive ``FlushFileBuffers`` calls.
        """
        self._create_file_result = create_file_result
        self._reads = list(reads or [])
        self._writes = list(writes or [])
        self._flush_errors = list(flush_errors or [])
        # Each overlapped operation is keyed by its handle and overlapped
        # object, so completing one cannot consume or alter another.
        self._pending_reads: dict[tuple[object, object], tuple[ScriptedRead, int]] = {}
        self._pending_writes: dict[
            tuple[object, object], tuple[ScriptedWrite, int]
        ] = {}
        self.closed: list[object] = []
        self.create_file_calls: list[tuple[object, ...]] = []
        self.cancelled: list[object] = []
        self.cancel_calls: list[tuple[object, object]] = []
        self.overlapped_results: list[tuple[object, object, bool]] = []
        self.writes: list[tuple[object, bytes]] = []
        self.overlapped_writes: list[tuple[object, bytes, object]] = []
        self.flushes: list[object] = []
        self.trace: list[IoCall] = []
        self.read_calls = 0
        self.read_operations: list[tuple[object, bytearray, object]] = []

    def CloseHandle(self, handle: object) -> None:  # ruff: ignore[non-lowercase-function-name] - mirrors pywin32 API casing
        """Record that *handle* was closed."""
        self.closed.append(handle)
        self.trace.append(IoCall("close", handle))

    def CreateFile(self, *args: object) -> object:  # ruff: ignore[non-lowercase-function-name] - mirrors pywin32 API casing
        """Record the call arguments and return the scripted handle result."""
        self.create_file_calls.append(args)
        return resolve_scripted(self._create_file_result)

    def WriteFile(  # ruff: ignore[non-lowercase-function-name] - mirrors pywin32 API casing
        self, handle: object, payload: bytes, overlapped: object | None = None
    ) -> tuple[int, int] | None:
        """Record the write and script its overlapped completion.

        Returns
        -------
        tuple[int, int] | None
            The immediate status and bytes accepted for an overlapped write,
            or ``None`` for the synchronous client-side write.
        """
        self.trace.append(IoCall("write", handle, overlapped))
        if overlapped is None:
            self.writes.append((handle, payload))
            return None
        script = self._writes.pop(0) if self._writes else ScriptedWrite()
        self.overlapped_writes.append((handle, payload, overlapped))
        self._pending_writes[handle, overlapped] = (script, len(payload))
        if script.start_error is not None:
            raise script.start_error
        return script.status, len(payload)

    def FlushFileBuffers(self, handle: object) -> None:  # ruff: ignore[non-lowercase-function-name] - mirrors pywin32 API casing
        """Record the flush and raise any scripted flush error.

        Raises
        ------
        BaseException
            The next scripted flush error, when the test supplied one.
        """  # ruff: ignore[extraneous-docstring-exception] - the scripted error is raised verbatim and stays caller-visible
        self.flushes.append(handle)
        self.trace.append(IoCall("flush", handle))
        if self._flush_errors:
            raise self._flush_errors.pop(0)

    @staticmethod
    def AllocateReadBuffer(size: int) -> bytearray:  # ruff: ignore[non-lowercase-function-name] - mirrors pywin32 API casing
        """Return a writable buffer of *size* bytes.

        Returns
        -------
        bytearray
            A zeroed buffer standing in for a pywin32 read buffer.
        """
        return bytearray(size)

    def ReadFile(  # ruff: ignore[non-lowercase-function-name] - mirrors pywin32 API casing
        self,
        handle: object,
        buffer_or_size: bytearray | int,
        overlapped: object | None = None,
    ) -> tuple[int, bytearray] | tuple[int, bytes]:
        """Start a scripted read, synchronously or as an overlapped operation.

        Two call forms mirror the protocols the fakes serve: the backend passes
        a writable buffer and an overlapped structure, while the synchronous
        ``Win32FileProtocol`` view passes a chunk size.

        Returns
        -------
        tuple[int, bytearray] | tuple[int, bytes]
            The immediate status and the buffer or bytes read.

        Raises
        ------
        AssertionError
            If the test scripted no further reads.
        BaseException
            The scripted ``start_error``, when one was supplied.
        """  # ruff: ignore[extraneous-docstring-exception] - the scripted start_error is raised verbatim and stays caller-visible
        if overlapped is None:
            return self._read_synchronously(handle, typ.cast("int", buffer_or_size))
        buffer = typ.cast("bytearray", buffer_or_size)
        self.read_calls += 1
        self.read_operations.append((handle, buffer, overlapped))
        if not self._reads:
            msg = "no scripted read remains"
            raise AssertionError(msg)
        script = self._reads.pop(0)
        copied = min(len(script.data), len(buffer))
        buffer[:copied] = script.data[:copied]
        self._pending_reads[handle, overlapped] = (script, copied)
        if script.start_error is not None:
            # The kernel fills the buffer asynchronously, so a pending read
            # still delivers its data even though ``ReadFile`` raised.
            raise script.start_error
        return script.status, buffer

    def _read_synchronously(
        self, _handle: object, chunk_size: int
    ) -> tuple[int, bytes]:
        """Read one scripted chunk for the synchronous protocol view.

        Returns
        -------
        tuple[int, bytes]
            The immediate status and the bytes read.

        Raises
        ------
        AssertionError
            If the test scripted no further reads.
        BaseException
            The scripted ``start_error``, when one was supplied.
        """  # ruff: ignore[extraneous-docstring-exception] - the scripted start_error is raised verbatim and stays caller-visible
        self.read_calls += 1
        if not self._reads:
            msg = "no scripted read remains"
            raise AssertionError(msg)
        script = self._reads.pop(0)
        if script.start_error is not None:
            raise script.start_error
        return script.status, script.data[:chunk_size]

    def GetOverlappedResult(  # ruff: ignore[non-lowercase-function-name] - mirrors pywin32 API casing
        self,
        handle: object,
        overlapped: object,
        wait: bool,  # ruff: ignore[boolean-annotated-positional-parameter] - mirrors pywin32's positional wait flag
    ) -> int:
        """Complete the scripted operation named by *handle* and *overlapped*.

        Returns
        -------
        int
            The number of bytes the scripted operation transferred, or zero
            when completing an overlapped connect rather than a read or write.
            A scripted error, including ``ERROR_MORE_DATA``, is raised from the
            completion helper instead.
        """
        self.overlapped_results.append((handle, overlapped, wait))
        self.trace.append(IoCall("drain", handle, overlapped))
        key = (handle, overlapped)
        pending_write = self._pending_writes.pop(key, None)
        if pending_write is not None:
            return self._complete_write(pending_write)
        pending_read = self._pending_reads.pop(key, None)
        if pending_read is not None:
            return self._complete_read(pending_read)
        # An overlapped ConnectNamedPipe transfers no bytes.
        return 0

    @staticmethod
    def _complete_write(pending: tuple[ScriptedWrite, int]) -> int:
        """Return the bytes a completed write transferred, or raise its error."""
        script, written = pending
        if script.error is not None:
            raise script.error
        return written

    @staticmethod
    def _complete_read(pending: tuple[ScriptedRead, int]) -> int:
        """Return the bytes a completed read transferred, or raise its error."""
        script, copied = pending
        if script.error is not None:
            raise script.error
        if script.more:
            raise FakeWinError(ERROR_MORE_DATA)
        return copied

    def CancelIoEx(self, handle: object, overlapped: object) -> None:  # ruff: ignore[non-lowercase-function-name] - mirrors pywin32 API casing
        """Record that pending I/O on *handle* was cancelled."""
        self.cancelled.append(handle)
        self.cancel_calls.append((handle, overlapped))
        self.trace.append(IoCall("cancel", handle, overlapped))


class FakeWin32Pipe:
    """Fake ``win32pipe`` module scripting creation and connection results."""

    PIPE_ACCESS_DUPLEX = 0x3
    PIPE_TYPE_MESSAGE = 0x4
    PIPE_READMODE_MESSAGE = 0x2
    PIPE_WAIT = 0x0
    PIPE_UNLIMITED_INSTANCES = 255

    def __init__(
        self,
        *,
        handles: list[Scripted] | None = None,
        connect_results: list[Scripted] | None = None,
        disconnect_error: BaseException | None = None,
        trace: list[IoCall] | None = None,
    ) -> None:
        """Script pipe handles, connection results, and any disconnect error.

        Parameters
        ----------
        handles:
            One result per ``CreateNamedPipe`` attempt, consumed in order. A
            result may be a handle, an exception, or a callable.
        connect_results:
            Scripted ``ConnectNamedPipe`` results. Once the script is
            exhausted, a connection attempt reports success.
        disconnect_error:
            Optional error raised by every ``DisconnectNamedPipe`` call.
        trace:
            Optional shared lifecycle trace. Passing the file fake's trace
            records disconnect order alongside cancel, drain, write, flush,
            and close.
        """
        self._handles = list(handles or [])
        self._connect_results = list(connect_results or [])
        self._disconnect_error = disconnect_error
        self.create_calls: list[tuple[object, ...]] = []
        self.create_specs: list[NamedPipeCreateSpec] = []
        self.connect_calls: list[object] = []
        self.connect_overlapped: list[tuple[object, object]] = []
        self.disconnected: list[object] = []
        self.wait_calls: list[tuple[str, int]] = []
        self.mode_calls: list[tuple[object, ...]] = []
        self.trace: list[IoCall] = trace if trace is not None else []

    def CreateNamedPipe(self, *args: object) -> object:  # ruff: ignore[non-lowercase-function-name] - mirrors pywin32 API casing
        """Record the creation arguments and return the next scripted handle."""
        self.create_calls.append(args)
        self.create_specs.append(
            NamedPipeCreateSpec(
                name=typ.cast("str", args[0]),
                open_mode=typ.cast("int", args[1]),
                pipe_mode=typ.cast("int", args[2]),
                max_instances=typ.cast("int", args[3]),
                out_buffer_size=typ.cast("int", args[4]),
                in_buffer_size=typ.cast("int", args[5]),
                default_timeout=typ.cast("int", args[6]),
                security_attributes=args[7],
            )
        )
        return resolve_scripted(self._handles.pop(0))

    def ConnectNamedPipe(self, handle: object, overlapped: object) -> object:  # ruff: ignore[non-lowercase-function-name] - mirrors pywin32 API casing
        """Record the connection attempt and report its scripted status.

        Returns
        -------
        object
            The scripted ``ConnectNamedPipe`` status, defaulting to success.
        """
        self.connect_calls.append(handle)
        self.connect_overlapped.append((handle, overlapped))
        if self._connect_results:
            return resolve_scripted(self._connect_results.pop(0))
        return 0

    def DisconnectNamedPipe(self, handle: object) -> None:  # ruff: ignore[non-lowercase-function-name] - mirrors pywin32 API casing
        """Record the disconnect and raise any scripted disconnect error."""
        self.disconnected.append(handle)
        self.trace.append(IoCall("disconnect", handle))
        if self._disconnect_error is not None:
            raise self._disconnect_error

    def SetNamedPipeHandleState(self, *args: object) -> None:  # ruff: ignore[non-lowercase-function-name] - mirrors pywin32 API casing
        """Record the mode change the client applies to a new handle.

        Parameters
        ----------
        args:
            The handle, read mode, collect mode, and maximum collection count,
            exactly as ``win32pipe`` receives them.
        """
        self.mode_calls.append(args)

    def WaitNamedPipe(self, name: str, timeout_ms: int) -> None:  # ruff: ignore[non-lowercase-function-name] - mirrors pywin32 API casing
        """Record the availability wait a retrying client issues.

        Parameters
        ----------
        name:
            The pipe name the client waited on.
        timeout_ms:
            Milliseconds the client was willing to wait.
        """
        self.wait_calls.append((name, timeout_ms))


class FakeWin32Event:
    """Fake ``win32event`` module with scriptable wait results."""

    INFINITE = 0xFFFF_FFFF
    WAIT_OBJECT_0 = 0
    WAIT_TIMEOUT = 258

    def __init__(self, wait_results: list[int] | None = None) -> None:
        """Script the results returned by successive multi-object waits."""
        self._wait_results = list(wait_results or [])
        self.events: list[FakeEventHandle] = []
        self.create_calls: list[tuple[object, bool, bool, object]] = []
        self.signalled: list[object] = []
        self.waits: list[tuple[tuple[object, ...], bool, int]] = []

    def CreateEvent(  # ruff: ignore[non-lowercase-function-name] - mirrors pywin32 API casing
        self,
        security: object,
        manual_reset: bool,  # ruff: ignore[boolean-annotated-positional-parameter] - mirrors pywin32's positional flags
        initial_state: bool,  # ruff: ignore[boolean-annotated-positional-parameter] - mirrors pywin32's positional flags
        name: object,
    ) -> FakeEventHandle:
        """Create and record a fake event handle.

        Returns
        -------
        FakeEventHandle
            The newly created handle.
        """
        handle = FakeEventHandle()
        self.events.append(handle)
        self.create_calls.append((security, manual_reset, initial_state, name))
        return handle

    def SetEvent(self, handle: object) -> None:  # ruff: ignore[non-lowercase-function-name] - mirrors pywin32 API casing
        """Record that *handle* was signalled."""
        self.signalled.append(handle)

    def WaitForMultipleObjects(  # ruff: ignore[non-lowercase-function-name] - mirrors pywin32 API casing
        self,
        handles: list[object],
        wait_all: bool,  # ruff: ignore[boolean-annotated-positional-parameter] - mirrors pywin32's positional flags
        timeout_ms: int,
    ) -> int:
        """Return the next scripted wait result.

        Returns
        -------
        int
            ``WAIT_OBJECT_0`` unless the test scripted another outcome.
        """
        self.waits.append((tuple(handles), wait_all, timeout_ms))
        if self._wait_results:
            return self._wait_results.pop(0)
        return self.WAIT_OBJECT_0
