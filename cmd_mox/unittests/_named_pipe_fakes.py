"""Scriptable ``pywin32`` fakes shared by the named-pipe transport tests.

The Windows named-pipe transport cannot run on POSIX, so these fakes stand in
for ``pywintypes``, ``win32event``, ``win32file``, and ``win32pipe``. They are
deliberately scriptable: each fake takes a list of results that it consumes in
order, so a test can describe an exact Windows interaction sequence.

:class:`FakeNamedPipeBackend` implements the transport's
:class:`~cmd_mox.ipc.windows.NamedPipeBackend` port over those fakes. Tests
inject it through :func:`build_state`, so the transport itself never reaches
for a ``pywin32`` module global.
"""

from __future__ import annotations

import dataclasses as dc
import types
import typing as typ

import pytest

from cmd_mox import _path_utils as path_utils
from cmd_mox.ipc import named_pipe
from cmd_mox.ipc.windows import (
    NamedPipeBackend,
    NamedPipeCreateSpec,
    PipeFileOpenSpec,
    Win32FileProtocol,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cmd_mox.ipc.windows import PyWinErrorProtocol, PyWinTypesProtocol

type Scripted = object | BaseException | cabc.Callable[[], object]

UNEXPECTED_WINERROR: typ.Final[int] = 4321


class FakeWinError(Exception):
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

    def __init__(  # ruff: ignore[too-many-arguments,too-many-positional-arguments] - each argument scripts a distinct fake behaviour
        self,
        create_file_result: Scripted = None,
        reads: list[ScriptedRead] | None = None,
        writes: list[ScriptedWrite] | None = None,
        flush_errors: list[BaseException] | None = None,
        trace: list[IoCall] | None = None,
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
        trace:
            Optional shared lifecycle trace. Supplying one lets a test compare
            cancel, drain and close order across several fakes.
        """
        self._create_file_result = create_file_result
        self._reads = list(reads or [])
        self._writes = list(writes or [])
        self._flush_errors = list(flush_errors or [])
        self._current: ScriptedRead | None = None
        self._current_write: tuple[ScriptedWrite, int] | None = None
        self.closed: list[object] = []
        self.create_file_calls: list[tuple[object, ...]] = []
        self.cancelled: list[object] = []
        self.cancel_calls: list[tuple[object, object]] = []
        self.overlapped_results: list[tuple[object, object, bool]] = []
        self.writes: list[tuple[object, bytes]] = []
        self.overlapped_writes: list[tuple[object, bytes, object]] = []
        self.flushes: list[object] = []
        self.trace: list[IoCall] = trace if trace is not None else []
        self.read_calls = 0
        self.read_operations: list[tuple[object, bytearray, object]] = []

    def CloseHandle(self, handle: object) -> None:  # ruff: ignore[invalid-function-name] - mirrors pywin32 API casing
        """Record that *handle* was closed."""
        self.closed.append(handle)
        self.trace.append(IoCall("close", handle))

    def CreateFile(self, *args: object) -> object:  # ruff: ignore[invalid-function-name] - mirrors pywin32 API casing
        """Record the call arguments and return the scripted handle result."""
        self.create_file_calls.append(args)
        return resolve_scripted(self._create_file_result)

    def WriteFile(  # ruff: ignore[invalid-function-name] - mirrors pywin32 API casing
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
        self._current_write = (script, len(payload))
        if script.start_error is not None:
            raise script.start_error
        return script.status, len(payload)

    def FlushFileBuffers(self, handle: object) -> None:  # ruff: ignore[invalid-function-name] - mirrors pywin32 API casing
        """Record the flush and raise any scripted flush error.

        Raises
        ------
        BaseException
            The next scripted flush error, when the test supplied one.
        """  # ruff: ignore[docstring-extraneous-exception] - the scripted error is raised verbatim and stays caller-visible
        self.flushes.append(handle)
        self.trace.append(IoCall("flush", handle))
        if self._flush_errors:
            raise self._flush_errors.pop(0)

    @staticmethod
    def AllocateReadBuffer(size: int) -> bytearray:  # ruff: ignore[invalid-function-name] - mirrors pywin32 API casing
        """Return a writable buffer of *size* bytes.

        Returns
        -------
        bytearray
            A zeroed buffer standing in for a pywin32 read buffer.
        """
        return bytearray(size)

    def ReadFile(  # ruff: ignore[invalid-function-name] - mirrors pywin32 API casing
        self, handle: object, buffer: bytearray, overlapped: object
    ) -> tuple[int, bytearray]:
        """Start the next scripted overlapped read.

        Returns
        -------
        tuple[int, bytearray]
            The immediate status and the buffer the data was copied into.

        Raises
        ------
        AssertionError
            If the test scripted no further reads.
        BaseException
            The scripted ``start_error``, when one was supplied.
        """  # ruff: ignore[docstring-extraneous-exception] - the scripted start_error is raised verbatim and stays caller-visible
        self.read_calls += 1
        self.read_operations.append((handle, buffer, overlapped))
        if not self._reads:
            msg = "no scripted read remains"
            raise AssertionError(msg)
        self._current = self._reads.pop(0)
        size = min(len(self._current.data), len(buffer))
        buffer[:size] = self._current.data[:size]
        if self._current.start_error is not None:
            # The kernel fills the buffer asynchronously, so a pending read
            # still delivers its data even though ``ReadFile`` raised.
            raise self._current.start_error
        return self._current.status, buffer

    def GetOverlappedResult(  # ruff: ignore[invalid-function-name] - mirrors pywin32 API casing
        self,
        handle: object,
        overlapped: object,
        wait: bool,  # ruff: ignore[boolean-type-hint-positional-argument] - mirrors pywin32's positional wait flag
    ) -> int:
        """Complete the scripted overlapped read or write.

        Returns
        -------
        int
            The number of bytes the scripted operation transferred, or zero
            when completing an overlapped connect rather than a read or write.

        Raises
        ------
        FakeWinError
            If the scripted operation reports ``ERROR_MORE_DATA`` or another
            error.
        """
        self.overlapped_results.append((handle, overlapped, wait))
        self.trace.append(IoCall("drain", handle, overlapped))
        delivered = self._complete_write()
        if delivered is not None:
            return delivered
        current = self._current
        if current is None:
            # An overlapped ConnectNamedPipe transfers no bytes.
            return 0
        if current.error is not None:
            raise current.error
        if current.more:
            raise FakeWinError(named_pipe.ERROR_MORE_DATA)
        return len(current.data)

    def _complete_write(self) -> int | None:
        """Return the pending write's byte count, or ``None`` when none is queued."""
        if self._current_write is None:
            return None
        script, written = self._current_write
        self._current_write = None
        if script.error is not None:
            raise script.error
        return written

    def CancelIoEx(self, handle: object, overlapped: object) -> None:  # ruff: ignore[invalid-function-name] - mirrors pywin32 API casing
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
        """Script pipe handles, connection results, and any disconnect error."""
        self._handles = list(handles or [])
        self._connect_results = list(connect_results or [])
        self._disconnect_error = disconnect_error
        self.create_calls: list[tuple[object, ...]] = []
        self.create_specs: list[NamedPipeCreateSpec] = []
        self.connect_calls: list[object] = []
        self.connect_overlapped: list[tuple[object, object]] = []
        self.disconnected: list[object] = []
        self.trace: list[IoCall] = trace if trace is not None else []

    def CreateNamedPipe(self, *args: object) -> object:  # ruff: ignore[invalid-function-name] - mirrors pywin32 API casing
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

    def ConnectNamedPipe(self, handle: object, overlapped: object) -> object:  # ruff: ignore[invalid-function-name] - mirrors pywin32 API casing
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

    def DisconnectNamedPipe(self, handle: object) -> None:  # ruff: ignore[invalid-function-name] - mirrors pywin32 API casing
        """Record the disconnect and raise any scripted disconnect error."""
        self.disconnected.append(handle)
        self.trace.append(IoCall("disconnect", handle))
        if self._disconnect_error is not None:
            raise self._disconnect_error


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

    def CreateEvent(  # ruff: ignore[invalid-function-name] - mirrors pywin32 API casing
        self,
        security: object,
        manual_reset: bool,  # ruff: ignore[boolean-type-hint-positional-argument] - mirrors pywin32's positional flags
        initial_state: bool,  # ruff: ignore[boolean-type-hint-positional-argument] - mirrors pywin32's positional flags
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

    def SetEvent(self, handle: object) -> None:  # ruff: ignore[invalid-function-name] - mirrors pywin32 API casing
        """Record that *handle* was signalled."""
        self.signalled.append(handle)

    def WaitForMultipleObjects(  # ruff: ignore[invalid-function-name] - mirrors pywin32 API casing
        self,
        handles: list[object],
        wait_all: bool,  # ruff: ignore[boolean-type-hint-positional-argument] - mirrors pywin32's positional flags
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


class FakeNamedPipeBackend(NamedPipeBackend):
    """Fake :class:`NamedPipeBackend` delegating to the scriptable modules.

    The transport receives this instead of module globals, so tests describe a
    Windows interaction sequence without mutating ``cmd_mox.ipc.named_pipe``.

    Parameters
    ----------
    win32file:
        Fake ``win32file`` providing reads, writes, and handle bookkeeping.
    win32pipe:
        Fake ``win32pipe`` scripting pipe creation and connection.
    win32event:
        Fake ``win32event`` scripting event creation and waits.
    pywintypes:
        Fake ``pywintypes`` supplying the error type and ``OVERLAPPED``.
    """

    def __init__(
        self,
        win32file: FakeWin32File | None = None,
        win32pipe: FakeWin32Pipe | None = None,
        win32event: FakeWin32Event | None = None,
        pywintypes: FakePyWinTypes | None = None,
    ) -> None:
        """Wire the scriptable fakes into the named-pipe backend port."""
        # One trace spans the file and pipe fakes so a test can assert the
        # relative order of disconnect, cancel, drain, write, flush, and close.
        self.trace: list[IoCall] = []
        self._file_fake = win32file or FakeWin32File()
        self.pipe = win32pipe or FakeWin32Pipe()
        self.event = win32event or FakeWin32Event()
        self._pywintypes_fake = pywintypes or FakePyWinTypes()
        self._file_fake.trace = self.trace
        self.pipe.trace = self.trace
        # FakeWinError may omit ``winerror`` to exercise the transport's
        # defensive branch, so it is deliberately wider than the port's error
        # type, which models pywin32's always-coded error.
        self.error = typ.cast("type[PyWinErrorProtocol]", FakeWinError)

        self.INFINITE = FakeWin32Event.INFINITE
        self.WAIT_OBJECT_0 = FakeWin32Event.WAIT_OBJECT_0
        self.WAIT_TIMEOUT = FakeWin32Event.WAIT_TIMEOUT

        self.PIPE_ACCESS_DUPLEX = FakeWin32Pipe.PIPE_ACCESS_DUPLEX
        self.PIPE_TYPE_MESSAGE = FakeWin32Pipe.PIPE_TYPE_MESSAGE
        self.PIPE_READMODE_MESSAGE = FakeWin32Pipe.PIPE_READMODE_MESSAGE
        self.PIPE_WAIT = FakeWin32Pipe.PIPE_WAIT
        self.PIPE_UNLIMITED_INSTANCES = FakeWin32Pipe.PIPE_UNLIMITED_INSTANCES

        self.FILE_FLAG_OVERLAPPED = FakeWin32File.FILE_FLAG_OVERLAPPED
        self.GENERIC_READ = FakeWin32File.GENERIC_READ
        self.GENERIC_WRITE = FakeWin32File.GENERIC_WRITE
        self.OPEN_EXISTING = FakeWin32File.OPEN_EXISTING

    @property
    @typ.override
    def win32file(self) -> Win32FileProtocol:
        """The ``win32file`` view the transport hands to its shared helpers.

        The fakes model the whole overlapped-I/O surface, while the helper
        protocol declares only the synchronous subset those helpers call.
        Returning the concrete fake as that narrower view keeps the port
        honest without splitting the fake into two objects.
        """
        return typ.cast("Win32FileProtocol", self._file_fake)

    @property
    @typ.override
    def pywintypes(self) -> PyWinTypesProtocol:
        """The ``pywintypes`` view the transport hands to its shared helpers."""
        return typ.cast("PyWinTypesProtocol", self._pywintypes_fake)

    @typ.override
    def create_event(self) -> object:
        """Create a fake manual-reset event handle.

        Returns
        -------
        FakeEventHandle
            The newly recorded handle.
        """
        # CreateEvent(security, manual_reset, initial_state, name).
        return self.event.CreateEvent(None, True, False, None)  # ruff: ignore[boolean-positional-value-in-call] - mirrors pywin32's positional flags

    @typ.override
    def set_event(self, handle: object) -> None:
        """Record *handle* as signalled.

        Parameters
        ----------
        handle:
            The event handle to record.
        """
        self.event.SetEvent(handle)

    @typ.override
    def wait(self, handles: cabc.Sequence[object], timeout_ms: int) -> int:
        """Return the next scripted wait result.

        Parameters
        ----------
        handles:
            The event handles the transport asked to wait on.
        timeout_ms:
            Milliseconds the transport asked to wait.

        Returns
        -------
        int
            The scripted ``WaitForMultipleObjects`` result.
        """
        # WaitForMultipleObjects(handles, wait_all, timeout_ms).
        return self.event.WaitForMultipleObjects(list(handles), False, timeout_ms)  # ruff: ignore[boolean-positional-value-in-call] - mirrors pywin32's positional flag

    @typ.override
    def create_overlapped(self) -> tuple[object, object]:
        """Build a fake overlapped structure with a dedicated event.

        Returns
        -------
        tuple[FakeOverlapped, FakeEventHandle]
            The overlapped structure and the event attached to it.
        """
        overlapped = FakeOverlapped()
        event = self.create_event()
        overlapped.hEvent = event
        return overlapped, event

    @typ.override
    def get_overlapped_result(self, handle: object, overlapped: object) -> int:
        """Complete the scripted overlapped operation.

        Parameters
        ----------
        handle:
            The handle the overlapped operation was issued on.
        overlapped:
            The overlapped structure tracking that operation.

        Returns
        -------
        int
            The bytes the scripted read transferred, or zero for a connect.
        """
        return self._file_fake.GetOverlappedResult(handle, overlapped, True)  # ruff: ignore[boolean-positional-value-in-call] - mirrors pywin32's positional flag

    @typ.override
    def cancel_io(self, handle: object, overlapped: object) -> None:
        """Record the cancellation of *overlapped* on *handle*.

        Parameters
        ----------
        handle:
            The handle the overlapped operation was issued on.
        overlapped:
            The overlapped structure identifying the cancelled operation.
        """
        self._file_fake.CancelIoEx(handle, overlapped)

    @typ.override
    def create_named_pipe(self, spec: NamedPipeCreateSpec) -> object:
        """Create the next scripted pipe instance.

        Parameters
        ----------
        spec:
            The creation arguments the transport would pass to
            ``CreateNamedPipe``.

        Returns
        -------
        object
            The scripted pipe handle.
        """
        return self.pipe.CreateNamedPipe(
            spec.name,
            spec.open_mode,
            spec.pipe_mode,
            spec.max_instances,
            spec.out_buffer_size,
            spec.in_buffer_size,
            spec.default_timeout,
            spec.security_attributes,
        )

    @typ.override
    def connect_named_pipe(self, handle: object, overlapped: object) -> int:
        """Report the next scripted connection status.

        Parameters
        ----------
        handle:
            The pipe instance awaiting a client.
        overlapped:
            The overlapped structure tracking the connection attempt.

        Returns
        -------
        int
            The scripted ``ConnectNamedPipe`` status.
        """
        return typ.cast("int", self.pipe.ConnectNamedPipe(handle, overlapped))

    @typ.override
    def disconnect_named_pipe(self, handle: object) -> None:
        """Record the disconnection of *handle*.

        Parameters
        ----------
        handle:
            The connected pipe instance to detach.
        """
        self.pipe.DisconnectNamedPipe(handle)

    @typ.override
    def read_file(
        self, handle: object, buffer: cabc.Buffer, overlapped: object
    ) -> tuple[int, cabc.Buffer]:
        """Start the next scripted overlapped read.

        Parameters
        ----------
        handle:
            The connected pipe instance to read from.
        buffer:
            The buffer the scripted read copies its data into.
        overlapped:
            The overlapped structure tracking the read.

        Returns
        -------
        tuple[int, cabc.Buffer]
            The immediate status and the filled buffer.
        """
        return self._file_fake.ReadFile(
            handle, typ.cast("bytearray", buffer), overlapped
        )

    @typ.override
    def write_file(
        self, handle: object, payload: bytes, overlapped: object
    ) -> tuple[int, object]:
        """Start the next scripted overlapped write.

        Parameters
        ----------
        handle:
            The connected pipe instance to write to.
        payload:
            The bytes the transport wants to deliver.
        overlapped:
            The overlapped structure tracking the write.

        Returns
        -------
        tuple[int, object]
            The immediate status and the bytes accepted so far.
        """
        return typ.cast(
            "tuple[int, object]",
            self._file_fake.WriteFile(handle, payload, overlapped),
        )

    @typ.override
    def allocate_read_buffer(self, size: int) -> cabc.Buffer:
        """Return a writable buffer of *size* bytes.

        Parameters
        ----------
        size:
            Buffer capacity in bytes, normally one pipe chunk.

        Returns
        -------
        bytearray
            A zeroed buffer standing in for a pywin32 read buffer.
        """
        return self._file_fake.AllocateReadBuffer(size)

    @typ.override
    def create_file(self, spec: PipeFileOpenSpec) -> object:
        """Record the wakeup open and return its scripted result.

        Parameters
        ----------
        spec:
            The open arguments the transport would pass to ``CreateFile``.

        Returns
        -------
        object
            The scripted handle, or the scripted error is raised.
        """
        return self._file_fake.CreateFile(
            spec.file_name,
            spec.desired_access,
            spec.share_mode,
            spec.security_attributes,
            spec.creation_disposition,
            spec.flags_and_attributes,
            spec.template_file,
        )

    @typ.override
    def close_handle(self, handle: object) -> None:
        """Record *handle* as closed.

        Parameters
        ----------
        handle:
            The handle to record in the fake's closed-handle list.
        """
        self._file_fake.CloseHandle(handle)


type PatchWin32 = cabc.Callable[..., tuple[FakeWin32File, FakeWin32Pipe]]


#: Backend :func:`build_state` injects for the test currently running.
#:
#: ``fake_backend`` replaces this per test and ``monkeypatch`` restores it
#: afterwards. A shared singleton would leak recorded handles, writes, and
#: events from one test into the next.
_current_backend: FakeNamedPipeBackend | None = None


@pytest.fixture(name="fake_backend")
def fake_backend_fixture(monkeypatch: pytest.MonkeyPatch) -> FakeNamedPipeBackend:
    """Give each test a fresh fake backend and publish it to ``build_state``.

    Returns
    -------
    FakeNamedPipeBackend
        The fake adapter :func:`build_state` will inject.
    """
    backend = FakeNamedPipeBackend()
    monkeypatch.setattr(f"{__name__}._current_backend", backend)
    return backend


def closed_pipe_handles(file_fake: FakeWin32File) -> list[object]:
    """Return closed handles, excluding the transport's internal event handles.

    Returns
    -------
    list[object]
        Client and wakeup handles the transport closed, in order.
    """
    return [
        handle for handle in file_fake.closed if not isinstance(handle, FakeEventHandle)
    ]


@pytest.fixture(name="patch_win32")
def patch_win32_fixture(
    fake_backend: FakeNamedPipeBackend,
) -> PatchWin32:
    """Install the fake ``win32`` modules on this test's fake backend.

    The transport receives a :class:`FakeNamedPipeBackend` rather than module
    globals, so patching means swapping the fakes inside the backend the
    ``fake_backend`` fixture built and :func:`build_state` injects. Tests keep
    the familiar ``patch_win32(win32file=..., win32pipe=..., win32event=...)``
    spelling and the ``(file_fake, pipe_fake)`` return tuple.

    Returns
    -------
    collections.abc.Callable
        Factory installing the fakes and returning the file and pipe fakes.
    """

    def _patch(
        win32file: FakeWin32File | None = None,
        win32pipe: FakeWin32Pipe | None = None,
        win32event: FakeWin32Event | None = None,
    ) -> tuple[FakeWin32File, FakeWin32Pipe]:
        """Swap in the fake win32 modules and return the file and pipe fakes."""
        file_fake = win32file or FakeWin32File()
        pipe_fake = win32pipe or FakeWin32Pipe()
        # Mutate in place: the state under test already holds this backend.
        fake_backend._file_fake = file_fake
        fake_backend.pipe = pipe_fake
        fake_backend.event = win32event or FakeWin32Event()
        fake_backend._pywintypes_fake = FakePyWinTypes()
        # Keep the backend's lifecycle trace across the swap, so callers can
        # assert order over operations recorded by either fake.
        file_fake.trace = fake_backend.trace
        pipe_fake.trace = fake_backend.trace
        return file_fake, pipe_fake

    return _patch


@pytest.fixture(name="windows_platform")
def windows_platform_fixture(
    monkeypatch: pytest.MonkeyPatch, fake_backend: FakeNamedPipeBackend
) -> None:
    """Pretend the current platform is Windows for platform-gated code.

    Faking the platform flag on POSIX also has to supply a Win32 backend:
    :class:`~cmd_mox.ipc.named_pipe.NamedPipeServer` constructs the real
    adapter at its transport edge, and that adapter needs ``pywin32``, which
    is absent here. Redirecting the construction site to this test's fake
    adapter keeps the faked flag and the available backend consistent.
    """
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    monkeypatch.setattr(named_pipe, "Win32NamedPipeBackend", lambda: fake_backend)


def build_state(
    accept_timeout: float = 0.1, outer_timeout: float = 1.0
) -> named_pipe._NamedPipeState:
    """Create a state object detached from any real IPC server.

    A test using ``patch_win32`` or ``windows_platform`` gets the backend the
    ``fake_backend`` fixture published, so it may build its state before or
    after calling ``patch_win32``. A test that needs no scripted Win32 I/O
    gets a throwaway backend, which keeps the signature unchanged for the
    state-only tests.

    Parameters
    ----------
    accept_timeout:
        Poll interval the state uses while waiting for a client.
    outer_timeout:
        The per-connection budget the worker derives its deadline from.

    Returns
    -------
    cmd_mox.ipc.named_pipe._NamedPipeState
        A state instance whose outer server is an inert stand-in carrying
        *outer_timeout*, and whose backend is this test's fake adapter.
    """
    backend = (
        _current_backend if _current_backend is not None else FakeNamedPipeBackend()
    )
    outer = typ.cast("typ.Any", types.SimpleNamespace(timeout=outer_timeout))
    return named_pipe._NamedPipeState(
        pipe_name="pipe",
        outer=outer,
        accept_timeout=accept_timeout,
        backend=backend,
    )
