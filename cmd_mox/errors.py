"""Custom exceptions for CmdMox.

The module defines the ``CmdMoxError`` hierarchy used for lifecycle and
verification failures, the stdin timeout error raised by the shim, and the
module ``logger``. ``add_verification_failure_note()`` attaches a suppressed
verification failure to the exception that is already propagating; attachment
is best-effort, and a failure to attach is logged at debug level without
replacing the primary exception.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class CmdMoxError(Exception):
    """Base exception for CmdMox errors."""


class LifecycleError(CmdMoxError):
    """Operation performed in an invalid lifecycle phase."""


class ExpectationConfigurationError(CmdMoxError):
    """Raised when a command double's expectation cannot be configured.

    Notes
    -----
    This occurs when ``with_args()`` or ``with_matching_args()`` is called
    after an argument expectation has already been configured, when
    ``with_matching_args()`` receives a matcher that is neither a ``str`` nor
    callable, or when ``in_order()`` is applied after a bounded journal
    discarded the stub's calls. Use ``cmd_mox.spy(name).runs(handler)`` to
    handle several calls to one command. Sensitive option values are redacted
    from the error message.
    """


class MissingEnvironmentError(CmdMoxError):
    """Required environment attribute is missing."""

    DEFAULT_MESSAGE = "Replay environment is not ready"


class VerificationError(CmdMoxError):
    """Base class for verification-related errors."""


class UnexpectedCommandError(VerificationError):
    """An unexpected command was invoked during replay."""


class UnfulfilledExpectationError(VerificationError):
    """Raised when verification finds fewer calls than a requirement demands.

    Specifically, verification may find fewer relevant calls than an ordered
    sequence requires, or fewer recorded calls than an expectation's required
    count.
    """


class StdinTimeoutError(TimeoutError):
    """The shim could not capture stdin before ``CMOX_IPC_TIMEOUT`` expired.

    Parameters
    ----------
    timeout:
        The deadline in seconds that elapsed while waiting for stdin.
    worker_alive:
        Whether a reader worker was still blocked when the error was raised.
        A live worker means the abandoned read could not be interrupted and
        the resource it holds will only be released once the stream closes.

    Notes
    -----
    The message never includes captured text, so partial input cannot leak
    into a diagnostic or a log record. ``worker_alive`` is deliberately absent
    from the text: the shim prints this message verbatim to command callers.
    """

    def __init__(self, timeout: float, *, worker_alive: bool) -> None:
        """Record the timeout and whether the reader worker is still alive."""
        self.timeout = timeout
        self.worker_alive = worker_alive
        # The diagnostic is shown to command callers, so it must stay stable
        # and free of internal reader state; ``worker_alive`` remains available
        # to telemetry and to the script entry point.
        super().__init__(f"stdin read timed out after {timeout:g} seconds")


def add_verification_failure_note(
    exc: BaseException, verify_error: BaseException
) -> None:
    """Attach a suppressed verification failure to the propagating exception.

    Parameters
    ----------
    exc:
        Exception that the caller is already propagating. Its primary message
        and traceback remain authoritative.
    verify_error:
        Verification failure that was suppressed in favour of *exc*.

    Notes
    -----
    The note appears in tracebacks formatted after it is attached (Python 3.11+
    note rendering). The text includes the verification error's message, which
    may echo command arguments, so the usual diagnostic disclosure caveats
    apply.

    Attachment is best-effort: an exception whose type blocks ``__notes__``
    assignment, such as a frozen dataclass exception, keeps propagating without
    the note rather than being replaced by the annotation failure.
    """
    try:
        exc.add_note(f"cmd-mox verification also failed: {verify_error}")
    except Exception:  # best-effort; the primary exception must propagate
        logger.debug(
            "Could not attach a verification-failure note to %s",
            type(exc).__name__,
            exc_info=True,
        )
