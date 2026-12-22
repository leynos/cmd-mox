"""Windows-specific IPC helpers shared by client and server modules."""

from __future__ import annotations

import dataclasses as dc
import hashlib
import importlib
import logging
import os
import typing as typ

from cmd_mox import _path_utils as path_utils

from ._limits import (
    DEFAULT_READ_CHUNK_SIZE,
    MessageTooLargeError,
    ReadBounds,
)
from ._limits import MAX_MESSAGE_SIZE as MAX_MESSAGE_SIZE

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: pywin32 is imported lazily: it is a Windows-only dependency, so the guard
#: keeps ``cmd_mox.ipc`` importable on other platforms while still failing
#: with an actionable message when a Windows transport is actually used. Each
#: transport module binds these names and packages that call the Win32 API
#: from other modules import them back from here, so the guard exists once.
if path_utils.IS_WINDOWS:  # pragma: win32-only
    try:
        pywintypes = importlib.import_module("pywintypes")
        win32event = importlib.import_module("win32event")
        win32file = importlib.import_module("win32file")
        win32pipe = importlib.import_module("win32pipe")
    except ModuleNotFoundError as exc:  # pragma: no cover - import guard
        msg = "pywin32 is required for Windows named pipe support"
        raise RuntimeError(msg) from exc
else:  # pragma: no cover - non-Windows fallbacks for type-checkers
    pywintypes = typ.cast("typ.Any", None)
    win32event = typ.cast("typ.Any", None)
    win32file = typ.cast("typ.Any", None)
    win32pipe = typ.cast("typ.Any", None)

#: Reads one chunk of *chunk_size* bytes, returning ``(status, data)``.
type PipeChunkReader = cabc.Callable[[int], tuple[int, bytes]]

WINDOWS_PIPE_PREFIX: typ.Final[str] = r"\\.\pipe\cmdmox-"
PIPE_CHUNK_SIZE: typ.Final[int] = DEFAULT_READ_CHUNK_SIZE
ERROR_BROKEN_PIPE: typ.Final[int] = 109
ERROR_PIPE_BUSY: typ.Final[int] = 231
ERROR_NO_DATA: typ.Final[int] = 232
ERROR_MORE_DATA: typ.Final[int] = 234
ERROR_PIPE_CONNECTED: typ.Final[int] = 535
ERROR_OPERATION_ABORTED: typ.Final[int] = 995
ERROR_IO_PENDING: typ.Final[int] = 997
ERROR_IO_INCOMPLETE: typ.Final[int] = 996
ERROR_FILE_NOT_FOUND: typ.Final[int] = 2

logger = logging.getLogger(__name__)


class PipeMessageTooLargeError(MessageTooLargeError):
    """Raised when a named-pipe message exceeds the configured size limit.

    This is the named-pipe spelling of the shared
    :class:`~cmd_mox.ipc._limits.MessageTooLargeError`. It carries byte counts
    only; message content is dropped as soon as the limit is breached and is
    never retained, logged, or embedded in the exception, so it is safe to
    report through the bounded observability seam.

    Attributes
    ----------
    received:
        Number of bytes read when the limit was breached.
    limit:
        Configured maximum message size in bytes.
    """

    _message_prefix: typ.ClassVar[str] = "named pipe message"


class PyWinErrorProtocol(Exception):  # ruff: ignore[exception-class-without-error-suffix] - the Protocol suffix names the pywin32 error interface that test doubles model; it is never raised by production code
    """Minimal pywin32 error interface for type checking."""

    winerror: int


@dc.dataclass(frozen=True, slots=True)
class NamedPipeCreateSpec:
    """The arguments one ``CreateNamedPipe`` instance needs.

    ``win32pipe.CreateNamedPipe`` takes eight positional arguments, which is
    more than a call site can pass without the reader having to hold the
    Win32 signature in their head. Grouping them into a value object keeps the
    port signature small and lets a test name the field it cares about instead
    of counting positions.

    Attributes
    ----------
    name:
        Fully qualified pipe name, usually from :func:`derive_pipe_name`.
    open_mode:
        Duplex access plus the overlapped-I/O flag.
    pipe_mode:
        Message-mode flags.
    max_instances:
        Upper bound on simultaneous instances.
    out_buffer_size:
        Size of the server-to-client buffer.
    in_buffer_size:
        Size of the client-to-server buffer.
    default_timeout:
        Default timeout in milliseconds for blocking pipe operations.
    security_attributes:
        Optional ``SECURITY_ATTRIBUTES``, or ``None`` for the default.
    """

    name: str
    open_mode: int
    pipe_mode: int
    max_instances: int
    out_buffer_size: int
    in_buffer_size: int
    default_timeout: int
    security_attributes: object


@dc.dataclass(frozen=True, slots=True)
class PipeFileOpenSpec:
    """The arguments one ``CreateFile`` call needs.

    The transport uses ``CreateFile`` for a single purpose: opening the pipe
    once so its accept loop wakes up. Naming the fields keeps that call site
    readable and stops the seven-positional-argument shape of ``CreateFile``
    from spreading through the port.

    Attributes
    ----------
    file_name:
        Path to the object being opened.
    desired_access:
        Requested access rights.
    share_mode:
        Sharing flags, usually ``0`` for an exclusive open.
    security_attributes:
        Optional ``SECURITY_ATTRIBUTES``, or ``None`` for the default.
    creation_disposition:
        Whether to create or open an existing object.
    flags_and_attributes:
        Additional file flags.
    template_file:
        Optional template handle, or ``None``.
    """

    file_name: str
    desired_access: int
    share_mode: int
    security_attributes: object
    creation_disposition: int
    flags_and_attributes: int
    template_file: object


class NamedPipeBackend(typ.Protocol):
    """Narrow port over the Win32 named-pipe operations both endpoints need.

    :class:`~cmd_mox.ipc.named_pipe._NamedPipeState` and
    :mod:`cmd_mox.ipc.client` each own one end of a named-pipe exchange, but
    neither may reach for ``pywin32`` module globals. This port is that single
    seam: the Windows adapter implements it over the real modules, and the
    tests implement it over scriptable fakes. Because both ends go through it,
    there is one cancellation model to reason about rather than two.

    Handles, buffers, and overlapped structures stay opaque ``object`` values.
    They are created by this port and only ever passed back to it, so naming
    the concrete Win32 types here would add coupling without adding safety.

    The port deliberately exposes no ``win32file`` or ``pywintypes`` module
    view. An attribute holding a whole module would let a caller perform raw
    I/O - and match a raw error type - outside the operations declared here,
    which is exactly the bypass this seam exists to prevent.
    """

    #: Exception type raised by every failing Win32 call.
    error: type[PyWinErrorProtocol]

    #: ``win32event`` timeout sentinel meaning "wait forever".
    INFINITE: int
    #: ``win32event`` result reporting that the first handle was signalled.
    WAIT_OBJECT_0: int
    #: ``win32event`` result reporting that the wait timed out.
    WAIT_TIMEOUT: int

    #: ``win32pipe`` access mode granting both directions.
    PIPE_ACCESS_DUPLEX: int
    #: ``win32pipe`` mode delivering whole messages.
    PIPE_TYPE_MESSAGE: int
    #: ``win32pipe`` mode reading whole messages.
    PIPE_READMODE_MESSAGE: int
    #: ``win32pipe`` mode making blocking calls wait rather than fail.
    PIPE_WAIT: int
    #: ``win32pipe`` sentinel allowing an unbounded instance count.
    PIPE_UNLIMITED_INSTANCES: int

    #: ``win32file`` flag opening the pipe for overlapped I/O.
    FILE_FLAG_OVERLAPPED: int
    #: ``win32file`` access right granting reads.
    GENERIC_READ: int
    #: ``win32file`` access right granting writes.
    GENERIC_WRITE: int
    #: ``win32file`` creation disposition opening an existing object.
    OPEN_EXISTING: int

    def create_event(self) -> object:
        """Create the unnamed, manual-reset event the transport waits on.

        Returns
        -------
        object
            The new event handle.
        """
        ...

    def set_event(self, handle: object) -> None:
        """Signal *handle* so every waiter wakes.

        Parameters
        ----------
        handle:
            The event handle to signal.
        """
        ...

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
            The Win32 wait result: ``WAIT_OBJECT_0`` plus the index of the
            signalled handle, ``WAIT_TIMEOUT``, or another status.
        """
        ...

    def create_overlapped(self) -> tuple[object, object]:
        """Build an ``OVERLAPPED`` with a dedicated manual-reset event.

        Returns
        -------
        tuple[object, object]
            The overlapped structure and its event handle. The caller owns the
            event and must close it.
        """
        ...

    def get_overlapped_result(self, handle: object, overlapped: object) -> int:
        """Wait for *overlapped* to complete and return the bytes transferred.

        Parameters
        ----------
        handle:
            The handle the overlapped operation was issued on.
        overlapped:
            The overlapped structure tracking that operation.

        Returns
        -------
        int
            The number of bytes the completed operation transferred.
        """
        ...

    def poll_overlapped_result(self, handle: object, overlapped: object) -> int:
        """Report whether *overlapped* completed, without waiting.

        After a cancellation request, a bounded drain polls this until the
        operation settles or a grace expires, rather than blocking forever in
        :meth:`get_overlapped_result`. A still-pending operation raises the
        backend's error carrying ``ERROR_IO_INCOMPLETE``.

        Parameters
        ----------
        handle:
            The handle the overlapped operation was issued on.
        overlapped:
            The overlapped structure tracking that operation.

        Returns
        -------
        int
            The bytes the completed operation transferred.

        Raises
        ------
        pywintypes.error
            With ``ERROR_IO_INCOMPLETE`` while the operation is still pending.
        """
        ...

    def cancel_io(self, handle: object, overlapped: object) -> None:
        """Request cancellation of the operation *overlapped* describes.

        Parameters
        ----------
        handle:
            The handle the overlapped operation was issued on.
        overlapped:
            The overlapped structure identifying the operation to cancel.
        """
        ...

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
        ...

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
        ...

    def disconnect_named_pipe(self, handle: object) -> None:
        """Disconnect *handle* from its client.

        Parameters
        ----------
        handle:
            The connected pipe instance to detach.
        """
        ...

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
        ...

    def write_file(
        self, handle: object, payload: bytes, overlapped: object
    ) -> tuple[int, object]:
        """Queue one message for an overlapped write to the connected client.

        Delivery is asynchronous: a status of ``ERROR_IO_PENDING`` means the
        caller must wait on *overlapped*'s event before the connection
        deadline expires. The payload is queued whole rather than in
        chunk-sized pieces, because a client stops reading at the first status
        that is not ``ERROR_MORE_DATA``.

        Returns
        -------
        tuple[int, object]
            The status reported at once and the overlapped object Win32
            returns alongside it.
        """
        ...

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
        ...

    def open_pipe(self, name: str) -> object:
        """Open *name* for duplex, message-mode, overlapped I/O as a client.

        Unlike :meth:`create_file`, which exists only to wake the accept loop,
        this opens the client end the transport actually exchanges messages
        over. The returned handle must therefore be overlapped and in message
        read mode, because both endpoints issue every blocking call against an
        ``OVERLAPPED`` structure.

        Parameters
        ----------
        name:
            Fully qualified pipe name, usually from :func:`derive_pipe_name`.

        Returns
        -------
        object
            The opened, mode-configured pipe handle. The caller owns it and
            must close it through :meth:`close_handle`.
        """
        ...

    def wait_named_pipe(self, name: str, timeout_ms: int) -> None:
        """Wait until *name* has a free server instance, or *timeout_ms* expires.

        Parameters
        ----------
        name:
            Fully qualified pipe name to wait on.
        timeout_ms:
            Milliseconds to wait before reporting the pipe as still busy,
            already clamped by the caller to the remaining connect budget.
        """
        ...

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
        ...

    def close_handle(self, handle: object) -> None:
        """Release *handle*.

        Parameters
        ----------
        handle:
            The handle to release. Handles only ever come back to this port
            from its own creation methods.
        """
        ...


def derive_pipe_name(identifier: os.PathLike[str] | str) -> str:
    """Return a deterministic named pipe name for *identifier*.

    The helper hashes the identifier to ensure the resulting pipe name is both
    unique per shim directory and compatible with Windows' ``PIPE`` naming
    rules and maximum length constraints.

    Returns
    -------
    str
        The deterministic Windows named-pipe path.
    """
    raw_value = os.fspath(identifier)
    digest = hashlib.sha256(raw_value.encode("utf-8")).hexdigest()
    # Windows limits pipe names to 256 characters; a 32-character digest keeps
    # plenty of headroom for the prefix while remaining collision-resistant.
    return f"{WINDOWS_PIPE_PREFIX}{digest[:32]}"


@dc.dataclass(frozen=True, slots=True)
class PipeReadOptions(ReadBounds):
    """The byte bounds :func:`read_pipe_message` enforces.

    Inherits the validated byte budget and receive chunk size from
    :class:`~cmd_mox.ipc._limits.ReadBounds`. The chunk reader itself is a
    required argument of :func:`read_pipe_message` rather than a field here, so
    this type carries only the numeric bounds.

    A non-positive ``chunk_size`` is the more dangerous invalid bound: a
    zero-byte read reports ``ERROR_MORE_DATA`` with no data, so the received
    count never grows and :func:`read_pipe_message` spins forever. A
    non-positive ``max_bytes`` does not hang — it fails fast with
    :class:`PipeMessageTooLargeError` on the first chunk — but it is equally a
    misconfiguration, so both are rejected up front.

    Parameters
    ----------
    chunk_size:
        Bytes requested per chunk read.
    max_bytes:
        Maximum total message size. Exceeding it raises
        :class:`PipeMessageTooLargeError`.
    """


def _continue_reading(status: int) -> bool:
    """Return whether the message continues past the chunk just read.

    Returns
    -------
    bool
        ``True`` when Windows reported ``ERROR_MORE_DATA``; ``False`` on
        completion or on an unexpected status, which is logged.
    """
    if status == 0:
        return False
    if status == ERROR_MORE_DATA:
        return True
    logger.warning("Unexpected ReadFile status: %s; returning partial data", status)
    return False


def _read_pipe_chunk(
    read_chunk: PipeChunkReader,
    chunk_size: int,
    *,
    error: type[PyWinErrorProtocol],
) -> tuple[int, bytes] | None:
    """Read one chunk, returning ``None`` when the peer disconnected."""
    try:
        return read_chunk(chunk_size)
    except error as exc:
        if exc.winerror == ERROR_BROKEN_PIPE:
            return None
        raise


def read_pipe_message(
    *,
    read_chunk: PipeChunkReader,
    error: type[PyWinErrorProtocol],
    options: PipeReadOptions | None = None,
) -> bytes:
    """Read a complete, size-bounded message from a named pipe.

    Windows delivers named pipe messages in chunks, reporting ``ERROR_MORE_DATA``
    while the message continues. We loop until the status indicates completion
    or the peer disappears (``ERROR_BROKEN_PIPE``), returning whatever data was
    received so callers can decide how to handle disconnects.

    The chunk reader is supplied by the caller rather than reaching for
    ``win32file`` here. Both endpoints now read through
    :func:`cmd_mox.ipc._overlapped_io.read_overlapped_chunk`, so the reader is
    what carries each end's deadline, shutdown event, and cancellation policy.

    Reading stops as soon as the accumulated message would exceed
    ``options.max_bytes``. The buffered prefix is discarded at that point, so an
    oversized message is never fully retained in memory.

    Parameters
    ----------
    read_chunk:
        Reads one ``(status, data)`` chunk of the requested size.
    error:
        The Win32 error type *read_chunk* raises, used to recognise a peer
        disconnect.
    options:
        Bounds for the read, defaulting to :class:`PipeReadOptions`.

    Returns
    -------
    bytes
        The complete message, or the received prefix after a peer disconnect.

    Raises
    ------
    PipeMessageTooLargeError
        If the peer sends more than ``options.max_bytes`` bytes.
    """
    options = options or PipeReadOptions()
    chunks: list[bytes] = []
    received = 0
    while True:
        result = _read_pipe_chunk(read_chunk, options.chunk_size, error=error)
        if result is None:
            break
        status, data = result
        received += len(data)
        if received > options.max_bytes:
            # Drop the buffered prefix: the message is already unusable, and
            # retaining it would defeat the point of the limit.
            chunks.clear()
            raise PipeMessageTooLargeError(received=received, limit=options.max_bytes)
        chunks.append(data)
        if not _continue_reading(status):
            break
    return b"".join(chunks)


__all__ = sorted([
    "ERROR_BROKEN_PIPE",
    "ERROR_FILE_NOT_FOUND",
    "ERROR_IO_INCOMPLETE",
    "ERROR_IO_PENDING",
    "ERROR_MORE_DATA",
    "ERROR_NO_DATA",
    "ERROR_OPERATION_ABORTED",
    "ERROR_PIPE_BUSY",
    "ERROR_PIPE_CONNECTED",
    "MAX_MESSAGE_SIZE",
    "NamedPipeBackend",
    "NamedPipeCreateSpec",
    "PIPE_CHUNK_SIZE",
    "PipeChunkReader",
    "PipeFileOpenSpec",
    "PipeMessageTooLargeError",
    "PipeReadOptions",
    "PyWinErrorProtocol",
    "WINDOWS_PIPE_PREFIX",
    "derive_pipe_name",
    "pywintypes",
    "read_pipe_message",
    "win32event",
    "win32file",
    "win32pipe",
])
