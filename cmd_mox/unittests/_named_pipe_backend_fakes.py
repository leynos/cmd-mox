"""Fake :class:`NamedPipeBackend` and test fixtures for named-pipe tests.

This module wires the scriptable fakes from
:mod:`cmd_mox.unittests._win32_fakes` into the transport's backend port and
publishes the per-test backend through :func:`build_state`. It is re-exported by
:mod:`cmd_mox.unittests._named_pipe_fakes`.
"""

from __future__ import annotations

import types
import typing as typ

import pytest

from cmd_mox import _path_utils as path_utils
from cmd_mox.ipc import named_pipe
from cmd_mox.ipc.windows import (
    NamedPipeBackend,
    NamedPipeCreateSpec,
    PipeFileOpenSpec,
    PyWinErrorProtocol,
)

from ._win32_fakes import (
    FakeEventHandle,
    FakeOverlapped,
    FakePyWinTypes,
    FakeWin32Event,
    FakeWin32File,
    FakeWin32Pipe,
    FakeWinError,
    IoCall,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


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
    def poll_overlapped_result(self, handle: object, overlapped: object) -> int:
        """Report the scripted operation as completed without blocking.

        The fake never models a still-pending poll, so a bounded drain always
        settles on the first poll.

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
        return self._file_fake.GetOverlappedResult(handle, overlapped, False)  # ruff: ignore[boolean-positional-value-in-call] - mirrors pywin32's positional flag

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
    def open_pipe(self, name: str) -> object:
        """Open a scripted client handle for *name*.

        The fake performs the same two calls the adapter does, so a test can
        assert the exact open arguments and the message-mode change without a
        real pipe.

        Parameters
        ----------
        name:
            The pipe name the client is opening.

        Returns
        -------
        object
            The scripted handle, or the scripted error is raised.
        """
        handle = self._file_fake.CreateFile(
            name,
            self.GENERIC_READ | self.GENERIC_WRITE,
            0,
            None,
            self.OPEN_EXISTING,
            self.FILE_FLAG_OVERLAPPED,
            None,
        )
        self.pipe.SetNamedPipeHandleState(
            handle,
            self.PIPE_READMODE_MESSAGE,
            None,
            None,
        )
        return handle

    @typ.override
    def wait_named_pipe(self, name: str, timeout_ms: int) -> None:
        """Record a scripted availability wait.

        Parameters
        ----------
        name:
            The pipe name the client waited on.
        timeout_ms:
            Milliseconds the client was willing to wait.
        """
        self.pipe.WaitNamedPipe(name, timeout_ms)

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
