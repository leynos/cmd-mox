"""Check precise wire diagnostics at root and nested payload boundaries."""

from __future__ import annotations

from decimal import Decimal

import pytest

from cmd_mox.ipc.wire import (
    WireFormatError,
    decode_invocation,
    decode_passthrough_request,
    decode_response,
)


def test_missing_fields_are_sorted_and_delimited() -> None:
    """Report all missing model keys in a stable order."""
    with pytest.raises(WireFormatError) as excinfo:
        decode_invocation({})
    assert str(excinfo.value) == (
        "payload is missing required field(s): args, command, env, stdin"
    ), "missing fields must identify the root payload and each absent key"


@pytest.mark.parametrize(
    ("directive", "reason"),
    [
        ({1: "value"}, "passthrough must be an object with string keys"),
        (
            {"lookup_path": "bin", "invocation_id": False},
            "passthrough.invocation_id must be a string",
        ),
    ],
)
def test_nested_directive_errors_retain_their_path(
    directive: object, reason: str
) -> None:
    """Identify the nested directive without disclosing its values."""
    with pytest.raises(WireFormatError) as excinfo:
        decode_response({"passthrough": directive})
    assert str(excinfo.value) == reason, "lost the nested field path"


def test_non_json_numeric_timeout_is_rejected() -> None:
    """A positive Decimal is numeric but falls outside the wire types."""
    with pytest.raises(
        WireFormatError, match="timeout must be a positive finite number"
    ):
        decode_passthrough_request({
            "lookup_path": "bin",
            "invocation_id": "a",
            "timeout": Decimal(2),
        })
