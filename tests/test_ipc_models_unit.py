"""Unit tests for IPC data models."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import typing as typ
from pathlib import Path

import pytest

from cmd_mox.domain import (
    Invocation,
    PassthroughRequest,
    PassthroughResult,
    Response,
)
from cmd_mox.ipc.wire import (
    WireFormatError,
    invocation_to_payload,
    passthrough_to_payload,
    response_from_payload,
    response_to_payload,
)

if typ.TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion

_REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


def _run_python(
    code: str, *, warnings_as_errors: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run *code* in a fresh interpreter rooted at the repository.

    Returns
    -------
    subprocess.CompletedProcess[str]
        The finished process, with captured standard output and error.
    """
    command = [sys.executable]
    if warnings_as_errors:
        command.extend(["-W", "error::DeprecationWarning"])
    command.extend(["-c", code])
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv
        command,
        cwd=_REPOSITORY_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


_WARNING_RECORD_CODE = textwrap.dedent(
    """
    import warnings

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        import cmd_mox.ipc.models

    [warning] = caught
    print(type(warning.message).__name__)
    print(warning.message)
    """
)


def test_importing_models_warns_with_the_removal_version(
    snapshot: SnapshotAssertion,
) -> None:
    """Importing the compatibility module names its replacement and removal."""
    result = _run_python(_WARNING_RECORD_CODE)

    assert result.returncode == 0, result.stderr
    assert result.stdout == snapshot, "the deprecation message changed"


def test_importing_models_fails_under_warnings_as_errors() -> None:
    """The deprecated import is an error when deprecations are errors."""
    result = _run_python("import cmd_mox.ipc.models\n", warnings_as_errors=True)

    assert result.returncode != 0, "the deprecated import did not warn"


def test_importing_the_ipc_package_does_not_warn() -> None:
    """The supported import path stays warning-free under warnings-as-errors."""
    code = "import cmd_mox.ipc\n"

    result = _run_python(code, warnings_as_errors=True)

    assert result.returncode == 0, result.stderr


def test_models_reexports_the_domain_classes() -> None:
    """The compatibility module preserves the four domain class identities."""
    code = textwrap.dedent(
        """
        import warnings

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            import cmd_mox.ipc.models as models

        import cmd_mox
        import cmd_mox.ipc as ipc
        from cmd_mox.domain import (
            Invocation,
            PassthroughRequest,
            PassthroughResult,
            Response,
        )

        assert cmd_mox.Invocation is ipc.Invocation is models.Invocation is Invocation
        assert cmd_mox.Response is ipc.Response is models.Response is Response
        assert ipc.PassthroughRequest is models.PassthroughRequest is PassthroughRequest
        assert ipc.PassthroughResult is models.PassthroughResult is PassthroughResult
        """
    )

    result = _run_python(code)

    assert result.returncode == 0, result.stderr


def test_invocation_to_payload_round_trip(snapshot: SnapshotAssertion) -> None:
    """Invocation wire encoding should preserve supported fields."""
    invocation = Invocation(
        command="cmd",
        args=["--flag"],
        stdin="input",
        env={"FOO": "1"},
        stdout="out",
        stderr="err",
        exit_code=2,
        invocation_id="abc",
    )

    assert invocation_to_payload(invocation) == snapshot, "Invocation payload changed"


def test_passthrough_request_to_payload_includes_defaults() -> None:
    """Passthrough requests should expose all relevant fields."""
    request = PassthroughRequest(
        invocation_id="123",
        lookup_path="/bin/echo",
    )

    assert passthrough_to_payload(request) == {
        "invocation_id": "123",
        "lookup_path": "/bin/echo",
        "extra_env": {},
        "timeout": 30.0,
    }, "Assertion failed"


def test_passthrough_result_to_payload() -> None:
    """Passthrough results retain their established wire fields."""
    result = PassthroughResult(
        invocation_id="123", stdout="out", stderr="err", exit_code=2
    )
    expected = {
        "invocation_id": "123",
        "stdout": "out",
        "stderr": "err",
        "exit_code": 2,
    }

    assert passthrough_to_payload(result) == expected, "Result payload changed"


def test_response_from_payload_rejects_invalid_env_without_logging(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Response decoding rejects a non-mapping env without logging its contents."""
    payload = {
        "stdout": "out",
        "stderr": "",
        "exit_code": 0,
        "env": ["synthetic-secret-value"],
    }

    with (
        caplog.at_level("DEBUG", logger="cmd_mox.ipc.wire"),
        pytest.raises(WireFormatError) as excinfo,
    ):
        response_from_payload(payload)

    assert "env must be an object" in str(excinfo.value), "Wrong field diagnostic"
    assert all(
        "synthetic-secret-value" not in record.getMessage() for record in caplog.records
    ), "Malformed environment contents reached the log"


def test_invalid_passthrough_does_not_log_environment(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Malformed directives must not disclose environment values in logs."""
    payload = {
        "passthrough": {
            "lookup_path": "/bin/echo",
            "extra_env": {"TOKEN": "synthetic-secret-value"},
        }
    }

    with (
        caplog.at_level("DEBUG", logger="cmd_mox.ipc.wire"),
        pytest.raises(WireFormatError) as excinfo,
    ):
        response_from_payload(payload)

    assert "passthrough is missing required field(s)" in str(excinfo.value), (
        "Malformed directive was not rejected"
    )
    assert all(
        "synthetic-secret-value" not in record.getMessage() for record in caplog.records
    ), "Passthrough environment contents reached the log"


def test_response_serialises_passthrough(snapshot: SnapshotAssertion) -> None:
    """Responses should serialise passthrough requests when present."""
    request = PassthroughRequest(
        invocation_id="123",
        lookup_path="/bin/echo",
        extra_env={"A": "1"},
        timeout=4.2,
    )
    response = Response(stdout="", stderr="", exit_code=0, passthrough=request)

    assert json.loads(json.dumps(response_to_payload(response))) == snapshot, (
        "Passthrough response payload changed"
    )


def test_response_from_payload_rejects_invalid_fields() -> None:
    """Response decoding rejects fields outside the response model."""
    with pytest.raises(WireFormatError, match="unknown field"):
        response_from_payload({"unexpected": "field"})


def test_response_from_payload_decodes_passthrough_without_mutating_input() -> None:
    """A valid nested directive decodes without mutating the supplied payload."""
    payload: dict[str, typ.Any] = {
        "stdout": "out",
        "passthrough": {
            "invocation_id": "123",
            "lookup_path": "/bin/echo",
            "extra_env": {"COUNT": "2"},
            "timeout": 4.5,
        },
    }
    original = json.loads(json.dumps(payload))

    response = response_from_payload(payload)

    assert response.passthrough == PassthroughRequest(
        invocation_id="123",
        lookup_path="/bin/echo",
        extra_env={"COUNT": "2"},
        timeout=4.5,
    ), "Passthrough directive changed"
    assert payload == original, "Input payload was mutated"


def test_invocation_apply_updates_result_fields() -> None:
    """Invocation.apply should pull response status fields in-place."""
    invocation = Invocation(command="cmd", args=[], stdin="", env={})
    response = Response(stdout="new", stderr="err", exit_code=5)

    invocation.apply(resp=response)

    assert invocation.stdout == "new", "Assertion failed"
    assert invocation.stderr == "err", "Assertion failed"
    assert invocation.exit_code == 5, "Assertion failed"
