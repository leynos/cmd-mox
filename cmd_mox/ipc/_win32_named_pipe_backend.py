"""Win32 adapter for the named-pipe transport's :class:`NamedPipeBackend` port.

Both endpoints of a pipe exchange reach ``pywin32`` through
:class:`Win32NamedPipeBackend` rather than through module globals of their own,
so they run unchanged against a fake adapter on any platform. The port exposes
no raw module view: every operation a caller needs - including opening the
client end, waiting for a busy pipe, and issuing an overlapped write - is a
named method here, so the adapter's whole Win32 dependency is auditable in one
file. The guarded module bindings live in :mod:`cmd_mox.ipc.windows`, which
owns the single import guard for the whole package; this adapter only binds
the ones it needs onto an instance.
"""

from __future__ import annotations

import contextlib
import typing as typ

from .windows import (
    NamedPipeBackend,
    NamedPipeCreateSpec,
    PipeFileOpenSpec,
    PyWinErrorProtocol,
    pywintypes,
    win32event,
    win32file,
    win32pipe,
)

if typ.TYPE_CHECKING:  # pragma: no cover - type-checkers only
    import collections.abc as cabc


class Win32NamedPipeBackend(NamedPipeBackend):
    """Real :class:`NamedPipeBackend`, backed by the imported ``pywin32`` modules.

    Construction reads the guarded module bindings, not the class body, because
    those bindings are ``None`` off Windows: the transport is never started
    there, but this module still has to import so the rest of the package loads.

    Each method forwards one port operation to pywin32 and nothing else. That
    one-to-one correspondence is the point: it keeps this adapter's Win32 calls
    together in one file and lets a fake adapter stand in for this one.
    """

    def __init__(self) -> None:
        # Hold the modules on the instance: every operation below reads them
        # through ``self``, which makes the adapter's whole Win32 dependency
        # visible in one place instead of hidden behind module-global lookups.
        """Bind the pywin32 modules and constants that each port operation uses."""
        self._pywintypes = pywintypes
        self._win32event = win32event
        self._win32file = win32file
        self._win32pipe = win32pipe

        self.error: type[PyWinErrorProtocol] = pywintypes.error

        self.INFINITE: int = self._win32event.INFINITE
        self.WAIT_OBJECT_0: int = self._win32event.WAIT_OBJECT_0
        self.WAIT_TIMEOUT: int = self._win32event.WAIT_TIMEOUT

        self.PIPE_ACCESS_DUPLEX: int = self._win32pipe.PIPE_ACCESS_DUPLEX
        self.PIPE_TYPE_MESSAGE: int = self._win32pipe.PIPE_TYPE_MESSAGE
        self.PIPE_READMODE_MESSAGE: int = self._win32pipe.PIPE_READMODE_MESSAGE
        self.PIPE_WAIT: int = self._win32pipe.PIPE_WAIT
        self.PIPE_UNLIMITED_INSTANCES: int = self._win32pipe.PIPE_UNLIMITED_INSTANCES

        self.FILE_FLAG_OVERLAPPED: int = self._win32file.FILE_FLAG_OVERLAPPED
        self.GENERIC_READ: int = self._win32file.GENERIC_READ
        self.GENERIC_WRITE: int = self._win32file.GENERIC_WRITE
        self.OPEN_EXISTING: int = self._win32file.OPEN_EXISTING

    @typ.override
    def create_event(self) -> object:
        """Create the unnamed, manual-reset event the transport waits on.

        Returns
        -------
        object
            The new event handle.
        """
        # CreateEvent(security, manual_reset, initial_state, name).
        return self._win32event.CreateEvent(
            None,
            True,  # ruff: ignore[boolean-positional-value-in-call] - pywin32 takes this flag positionally
            False,  # ruff: ignore[boolean-positional-value-in-call] - pywin32 takes this flag positionally
            None,
        )

    @typ.override
    def set_event(self, handle: object) -> None:
        """Signal *handle* so every waiter wakes.

        Parameters
        ----------
        handle:
            The event handle to signal.
        """
        self._win32event.SetEvent(handle)

    @typ.override
    def wait(self, handles: cabc.Sequence[object], timeout_ms: int) -> int:
        """Wait until any of *handles* is signalled, or *timeout_ms* expires.

        Parameters
        ----------
        handles:
            The event handles to wait on.
        timeout_ms:
            Milliseconds to wait, or ``INFINITE`` to block until signalled.

        Returns
        -------
        int
            The ``WaitForMultipleObjects`` result code.
        """
        # WaitForMultipleObjects(handles, wait_all, timeout_ms).
        return self._win32event.WaitForMultipleObjects(
            list(handles),
            False,  # ruff: ignore[boolean-positional-value-in-call] - pywin32 takes this flag positionally
            timeout_ms,
        )

    @typ.override
    def create_overlapped(self) -> tuple[object, object]:
        """Build an ``OVERLAPPED`` with a dedicated manual-reset event.

        Returns
        -------
        tuple[object, object]
            The overlapped structure and its event handle.
        """
        overlapped = self._pywintypes.OVERLAPPED()
        # The overlapped event has the same manual-reset semantics the
        # transport wants for its shutdown event, so build it the same way.
        event = self.create_event()
        overlapped.hEvent = event
        return overlapped, event

    @typ.override
    def get_overlapped_result(self, handle: object, overlapped: object) -> int:
        """Wait for *overlapped* to complete and return the bytes transferred.

        Returns
        -------
        int
            The number of bytes the completed operation transferred.
        """
        return self._win32file.GetOverlappedResult(
            handle,
            overlapped,
            True,  # ruff: ignore[boolean-positional-value-in-call] - pywin32 takes this flag positionally
        )

    @typ.override
    def poll_overlapped_result(self, handle: object, overlapped: object) -> int:
        """Report whether *overlapped* completed, without waiting.

        Forwards ``GetOverlappedResult`` with the wait flag clear, so a
        still-pending operation raises ``pywintypes.error`` carrying
        ``ERROR_IO_INCOMPLETE`` rather than blocking.

        Returns
        -------
        int
            The bytes the completed operation transferred.
        """
        return self._win32file.GetOverlappedResult(
            handle,
            overlapped,
            False,  # ruff: ignore[boolean-positional-value-in-call] - pywin32 takes this flag positionally
        )

    @typ.override
    def cancel_io(self, handle: object, overlapped: object) -> None:
        """Request cancellation of the operation *overlapped* describes.

        ``CancelIoEx`` cancels the named operation and is preferred, but the
        pywin32 ``win32file`` module ships without it on some builds (only
        ``CancelIo`` is present). Falling back to ``CancelIo`` keeps
        cancellation working there: it cancels every pending operation on the
        handle, which is exactly this one, because the transport issues a single
        overlapped operation per handle at a time.

        Parameters
        ----------
        handle:
            The handle the overlapped operation was issued on.
        overlapped:
            The overlapped structure identifying the operation to cancel.
        """
        cancel_ex = getattr(self._win32file, "CancelIoEx", None)
        if cancel_ex is not None:
            cancel_ex(handle, overlapped)
            return
        self._win32file.CancelIo(handle)

    @typ.override
    def create_named_pipe(self, spec: NamedPipeCreateSpec) -> object:
        """Create one named-pipe instance described by *spec*.

        Parameters
        ----------
        spec:
            The creation arguments, already grouped as a value object so the
            eight positional ``CreateNamedPipe`` arguments stay named.

        Returns
        -------
        object
            The new pipe instance handle.
        """
        return self._win32pipe.CreateNamedPipe(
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
        """Start connecting *handle* to a client and report the initial status.

        Parameters
        ----------
        handle:
            The pipe instance awaiting a client.
        overlapped:
            The overlapped structure tracking the connection attempt.

        Returns
        -------
        int
            ``ERROR_IO_PENDING`` when the connect is asynchronous, otherwise
            the status reported synchronously.
        """
        return self._win32pipe.ConnectNamedPipe(handle, overlapped)

    @typ.override
    def disconnect_named_pipe(self, handle: object) -> None:
        """Disconnect *handle* from its client.

        Parameters
        ----------
        handle:
            The connected pipe instance to detach.
        """
        self._win32pipe.DisconnectNamedPipe(handle)

    @typ.override
    def read_file(
        self, handle: object, buffer: cabc.Buffer, overlapped: object
    ) -> tuple[int, cabc.Buffer]:
        """Start an overlapped read and report the immediate status.

        Parameters
        ----------
        handle:
            The connected pipe instance to read from.
        buffer:
            The writable buffer the kernel fills with the received bytes.
        overlapped:
            The overlapped structure tracking the read.

        Returns
        -------
        tuple[int, cabc.Buffer]
            The immediate status and the buffer filled by the read.
        """
        return self._win32file.ReadFile(handle, buffer, overlapped)

    @typ.override
    def write_file(
        self, handle: object, payload: bytes, overlapped: object
    ) -> tuple[int, object]:
        """Forward a whole-message write to ``win32file.WriteFile``.

        This method exists to keep the pywin32 dependency behind the backend
        protocol, so the transport can be driven by a scripted fake. The
        native call owns the immediate status and the overlapped object, and
        the caller waits for them under the connection deadline.

        Returns
        -------
        tuple[int, object]
            The immediate write status and the overlapped object Win32
            returns alongside it.
        """
        return self._win32file.WriteFile(handle, payload, overlapped)

    @typ.override
    def allocate_read_buffer(self, size: int) -> cabc.Buffer:
        """Allocate a writable buffer of *size* bytes for an overlapped read.

        Parameters
        ----------
        size:
            Buffer capacity in bytes, normally one pipe chunk.

        Returns
        -------
        collections.abc.Buffer
            A zeroed buffer the kernel can write into.
        """
        return self._win32file.AllocateReadBuffer(size)

    @typ.override
    def create_file(self, spec: PipeFileOpenSpec) -> object:
        """Open the pipe described by *spec*, used only to wake the accept loop.

        Parameters
        ----------
        spec:
            The open arguments, already grouped as a value object so the seven
            positional ``CreateFile`` arguments stay named.

        Returns
        -------
        object
            The opened handle.
        """
        return self._win32file.CreateFile(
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
        """Open a client end of *name* for duplex, message-mode, overlapped I/O.

        The handle is opened with ``FILE_FLAG_OVERLAPPED`` because every
        blocking call the transport makes is issued against an ``OVERLAPPED``
        structure. A handle opened without it completes synchronously, so a
        deadline could not cancel the operation and the read would block its
        thread past every budget the transport maintains.

        Mode setup is undone on failure: a handle left open when
        ``SetNamedPipeHandleState`` fails would leak, because the caller only
        receives a handle from a successful call and therefore never closes
        the one this method abandoned.

        Parameters
        ----------
        name:
            Fully qualified pipe name, as produced by
            :func:`~cmd_mox.ipc.windows.derive_pipe_name`.

        Returns
        -------
        object
            The opened, message-mode handle.

        Raises
        ------
        pywintypes.error
            If the open or the mode change fails. The handle is closed first
            when only the mode change fails.
        """  # ruff: ignore[docstring-extraneous-exception] - pywintypes.error is raised by the forwarded Win32 calls, not named in this body
        handle = self._win32file.CreateFile(
            name,
            self._win32file.GENERIC_READ | self._win32file.GENERIC_WRITE,
            0,
            None,
            self._win32file.OPEN_EXISTING,
            self._win32file.FILE_FLAG_OVERLAPPED,
            None,
        )
        try:
            # The constant is bound at construction, so it is present here; a
            # build that omitted it would already have failed in ``__init__``.
            self._win32pipe.SetNamedPipeHandleState(
                handle,
                self.PIPE_READMODE_MESSAGE,
                None,
                None,
            )
        except self.error:
            # Releasing the abandoned handle must not mask the mode failure.
            with contextlib.suppress(self.error):
                self._win32file.CloseHandle(handle)
            raise
        return handle

    @typ.override
    def wait_named_pipe(self, name: str, timeout_ms: int) -> None:
        """Wait for *name* to have a free instance, bounded by *timeout_ms*.

        Parameters
        ----------
        name:
            Fully qualified pipe name to wait on.
        timeout_ms:
            Milliseconds to wait before reporting the pipe as still busy.
        """
        self._win32pipe.WaitNamedPipe(name, timeout_ms)

    @typ.override
    def close_handle(self, handle: object) -> None:
        """Release *handle*.

        Parameters
        ----------
        handle:
            The handle to release, as returned by this adapter's creation
            methods.
        """
        self._win32file.CloseHandle(handle)


__all__ = ["Win32NamedPipeBackend"]
