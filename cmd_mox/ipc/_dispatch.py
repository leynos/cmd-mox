"""Decode and dispatch requests for both IPC transports."""

from __future__ import annotations

import dataclasses as dc
import json
import logging
import time
import typing as typ

from cmd_mox._correlation import bounded_correlation_id
from cmd_mox.domain import Invocation, PassthroughResult, Response

from . import _observability
from .constants import KIND_INVOCATION, KIND_PASSTHROUGH_RESULT
from .json_utils import JSONParseError, decode_json
from .wire import (
    WireFormatError,
    decode_invocation,
    decode_passthrough_result,
    response_to_payload,
)

if typ.TYPE_CHECKING:
    from ._lifecycle import _BaseIPCServer

logger = logging.getLogger(__name__)

type _DispatchOutcome = typ.Literal[
    "success", "invalid_request", "rejection_frame", "handler_error"
]

DISPATCH_OPERATION: typ.Final[str] = "ipc.dispatch"
_DISPATCH_MESSAGE: typ.Final[str] = "IPC dispatch outcome"


@dc.dataclass(frozen=True, slots=True)
class _Accepted:
    """A decoded request with bounded envelope metadata."""

    request: Invocation | PassthroughResult
    kind: str
    correlation_id: str | None


@dc.dataclass(frozen=True, slots=True)
class _Rejection:
    """Keep untrusted field values out of response frames and events."""

    reason: typ.Literal[
        "empty", "malformed_json", "not_mapping", "unknown_kind", "invalid_fields"
    ]
    kind: str = "unknown"
    correlation_id: str | None = None

    @property
    def is_parse_error(self) -> bool:
        """Distinguish framing errors from invalid model fields."""
        return self.reason != "invalid_fields"


def _parse_payload(raw: bytes) -> _Accepted | _Rejection:
    """Decode the envelope and model before allowing dispatch."""
    if raw == b"":
        logger.info("IPC connection closed before request was received")
        return _Rejection("empty")

    try:
        payload = decode_json(raw)
    except JSONParseError:
        # Parse failures include invalid UTF-8, duplicate keys, oversized
        # integers, and excessive nesting. All are bounded rejections.
        logger.error("IPC received malformed JSON")  # ruff: ignore[logging-error-instead-of-exception] - decode-error messages embed a snippet of the untrusted payload, so the traceback must not be logged
        return _Rejection("malformed_json")

    if not isinstance(payload, dict):
        logger.error("IPC payload is not a mapping")
        return _Rejection("not_mapping")

    kind = payload.pop("kind", KIND_INVOCATION)
    correlation_id = bounded_correlation_id(payload.pop("correlation_id", None))
    try:
        match kind:
            case value if value == KIND_INVOCATION:
                request = decode_invocation(payload)
            case value if value == KIND_PASSTHROUGH_RESULT:
                request = decode_passthrough_result(payload)
            case _:
                logger.error("Unknown IPC payload kind")
                return _Rejection("unknown_kind")
    except WireFormatError:
        return _Rejection("invalid_fields", kind, correlation_id)
    return _Accepted(request, kind, correlation_id)


def _encode_response(response: Response) -> bytes:
    """Serialize a response to UTF-8 JSON bytes for the wire."""
    return json.dumps(response_to_payload(response)).encode("utf-8")


@dc.dataclass(slots=True)
class _DispatchRecord:
    """Bounded metadata describing one IPC dispatch outcome.

    Every field is safe to log: nothing derived from request payloads, command
    arguments, standard streams, environments, socket paths, or exception
    messages may be added here.
    """

    kind: str
    request: Invocation | PassthroughResult | None
    outcome: _DispatchOutcome
    duration_ms: float
    error_category: str | None = None
    correlation_id: str | None = None
    transport: _observability.Transport | None = None

    def to_event(self) -> _observability.IPCEvent:
        """Render the record as a shared observability event.

        Returns
        -------
        _observability.IPCEvent
            The bounded event describing this dispatch.
        """
        return _observability.IPCEvent(
            operation=DISPATCH_OPERATION,
            transport=self.transport,
            kind=self.kind,
            outcome=self.outcome,
            error_category=self.error_category,
            duration_ms=self.duration_ms,
            correlation_id=self.correlation_id,
        )

    def extra_fields(self) -> dict[str, str | int | float]:
        """Return bounded fields the shared event does not model.

        Returns
        -------
        dict[str, str | int | float]
            The passthrough-only invocation identifier, when one exists and is
            within the length bound.
        """
        # Invocation requests carry no server-assigned identifier, so only
        # passthrough results contribute one; never manufacture a substitute.
        # The value is client-supplied, so it passes the same length bound as
        # the envelope identifier and is omitted when it fails.
        if isinstance(self.request, PassthroughResult):
            invocation_id = bounded_correlation_id(self.request.invocation_id)
            if invocation_id is not None:
                return {"invocation_id": invocation_id}
        return {}


def _emit_dispatch_outcome(record: _DispatchRecord) -> None:
    """Emit bounded metadata for one IPC dispatch outcome."""
    _observability.emit(
        record.to_event(),
        logger=logger,
        extra=record.extra_fields(),
        message=_DISPATCH_MESSAGE,
    )


def _resolve_correlation_id(
    parsed: _Accepted, obj: Invocation | PassthroughResult | None
) -> str | None:
    """Return the identifier correlating this dispatch with the client record.

    Older shims omit the envelope field, so fall back to the validated model's
    ``invocation_id`` when it has one and omit the dimension otherwise. The
    fallback is bounded exactly like the envelope field, so a client cannot
    smuggle an unbounded string into the record by omitting the envelope.

    Returns
    -------
    str or None
        The correlation identifier, or ``None`` when none is available.
    """
    if parsed.correlation_id is not None:
        return parsed.correlation_id
    return bounded_correlation_id(getattr(obj, "invocation_id", None))


@dc.dataclass(frozen=True, slots=True)
class _RequestResult:
    """Encoded response and bounded request metadata for a transport."""

    response_bytes: bytes | None
    correlation_id: str | None


def _rejection_record(
    parsed: _Rejection,
    started: float,
    transport: _observability.Transport | None,
) -> _DispatchRecord:
    """Build bounded metadata for a rejected request without emitting it.

    Returns
    -------
    _DispatchRecord
        Bounded metadata describing the rejection.
    """
    is_parse_error = parsed.is_parse_error
    kind = parsed.kind
    correlation_id = parsed.correlation_id
    return _DispatchRecord(
        kind=kind,
        request=None,
        outcome="rejection_frame" if is_parse_error else "invalid_request",
        duration_ms=_observability.elapsed_ms(started),
        error_category=("RequestParseError" if is_parse_error else "ValidationError"),
        correlation_id=correlation_id,
        transport=transport,
    )


def _rejection_result(parsed: _Rejection) -> _RequestResult:
    """Build the safe response frame for a rejected request.

    Returns
    -------
    _RequestResult
        The encoded rejection response and its bounded correlation identifier.
    """
    is_parse_error = parsed.is_parse_error
    correlation_id = parsed.correlation_id
    message = (
        "IPC request could not be parsed"
        if is_parse_error
        else "IPC request payload failed validation"
    )
    return _RequestResult(
        response_bytes=_encode_response(Response(stderr=f"{message}\n", exit_code=1)),
        correlation_id=correlation_id,
    )


def _request_pipeline(
    server: _BaseIPCServer[typ.Any],
    raw: bytes,
    transport: _observability.Transport | None = None,
) -> _RequestResult:
    """Parse, validate, dispatch, and encode an IPC request in order.

    Returns
    -------
    _RequestResult
        The encoded response and its validated correlation identifier, or an
        empty response and no identifier when the connection closed without a
        request.
    """
    # Scope the measurement to the whole pipeline so parsing, validation, and
    # hook execution are all attributed to the dispatch record.
    started = time.perf_counter()
    parsed = _parse_payload(raw)
    if isinstance(parsed, _Rejection):
        if parsed.reason == "empty":
            return _RequestResult(response_bytes=None, correlation_id=None)
        _emit_dispatch_outcome(_rejection_record(parsed, started, transport))
        return _rejection_result(parsed)

    obj = parsed.request
    response, error_category = _execute_request(server, obj)
    correlation_id = _resolve_correlation_id(parsed, obj)
    outcome: _DispatchOutcome = "success"
    if error_category is not None:
        outcome = "handler_error"
    _emit_dispatch_outcome(
        _DispatchRecord(
            kind=parsed.kind,
            request=obj,
            outcome=outcome,
            duration_ms=_observability.elapsed_ms(started),
            error_category=error_category,
            correlation_id=correlation_id,
            transport=transport,
        )
    )
    return _RequestResult(
        response_bytes=_encode_response(response),
        correlation_id=correlation_id,
    )


def _execute_request(
    server: _BaseIPCServer[typ.Any],
    obj: Invocation | PassthroughResult,
) -> tuple[Response, str | None]:
    """Run the processor for a validated request, turning failures into responses."""
    try:
        match obj:
            case Invocation() as invocation:
                return server.handle_invocation(invocation), None
            case PassthroughResult() as result:
                return server.handle_passthrough_result(result), None
    except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - IPC converts arbitrary application handler failures into responses.
        message = str(exc) or exc.__class__.__name__
        return Response(stderr=message, exit_code=1), exc.__class__.__name__
