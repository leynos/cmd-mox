"""Tests for shim failure stream cleanup helpers."""

from __future__ import annotations

import io
import logging
import os
import types
import typing as typ
from unittest import mock

import pytest

from cmd_mox import _shim_failures as failures
from cmd_mox._shim_failures import _redirect_descriptor_to_null


@pytest.mark.parametrize(
    ("opened_descriptor", "duplicate_error", "expected_duplicate"),
    [(8, None, (8, 1)), (1, None, None), (8, OSError, (8, 1))],
)
def test_redirect_descriptor_to_null_closes_temporary_descriptor(
    monkeypatch: pytest.MonkeyPatch,
    opened_descriptor: int,
    duplicate_error: type[OSError] | None,
    expected_duplicate: tuple[int, int] | None,
) -> None:
    """Close the temporary descriptor after redirection when it is distinct."""
    open_calls: list[tuple[str, int]] = []
    duplicate_calls: list[tuple[int, int]] = []
    close_calls: list[int] = []

    def fake_open(path: str, flags: int) -> int:
        """Record the open call and return the preset descriptor."""
        open_calls.append((path, flags))
        return opened_descriptor

    def fake_dup2(source: int, destination: int) -> None:
        """Record the duplication and raise the configured error, if any."""
        duplicate_calls.append((source, destination))
        if duplicate_error is not None:
            raise duplicate_error

    def fake_close(descriptor: int) -> None:
        """Record each descriptor that is closed."""
        close_calls.append(descriptor)

    with monkeypatch.context() as scoped:
        scoped.setattr("cmd_mox._shim_failures.os.open", fake_open)
        scoped.setattr("cmd_mox._shim_failures.os.dup2", fake_dup2)
        scoped.setattr("cmd_mox._shim_failures.os.close", fake_close)

        _redirect_descriptor_to_null(1)

    assert open_calls == [(os.devnull, os.O_WRONLY)], (
        "The null device must be opened for writing"
    )
    expected_duplicates = [] if expected_duplicate is None else [expected_duplicate]
    assert duplicate_calls == expected_duplicates, (
        "The null descriptor must replace the requested descriptor when distinct"
    )
    expected_closes = [] if opened_descriptor == 1 else [opened_descriptor]
    assert close_calls == expected_closes, (
        "Only a distinct temporary descriptor should be closed"
    )


@pytest.mark.parametrize("error", [OSError, ValueError])
def test_broken_diagnostic_stream_preserves_status(error: type[Exception]) -> None:
    """Even a closed stderr must leave the requested exit code intact."""
    stream = mock.Mock()
    stream.write.side_effect = error()
    with (
        mock.patch.object(failures.sys, "stderr", stream),
        pytest.raises(SystemExit) as exit_info,
    ):
        failures._exit_ipc_error(RuntimeError(), 7)
    assert exit_info.value.code == 7


def test_stdin_timeout_diagnostic_is_preserved() -> None:
    """A trusted stdin timeout names the budget without worker details."""
    error = failures.StdinTimeoutError(2.5, worker_alive=True)
    assert failures._safe_error_detail(error, "stdin_read") == str(error)


def test_stdin_failure_preserves_bounded_worker_metadata() -> None:
    """Unknown errors must use a fixed category and omit their private text."""
    context = failures._ShimEventContext(
        "ipc.shim.stdin_read",
        "read_failed",
        1.0,
        "probe",
        strategy="fallback",
        worker_alive=True,
        outstanding_workers=2,
    )
    with (
        mock.patch.object(failures._observability, "emit") as emit,
        mock.patch.object(failures._observability, "elapsed_ms", return_value=1.5),
    ):
        failures._emit_shim_failure(context, LookupError("private"))
    emit.assert_called_once_with(
        failures._observability.StdinCaptureEvent(
            operation="ipc.shim.stdin_read",
            outcome="read_failed",
            error_category="Exception",
            duration_ms=1.5,
            correlation_id="probe",
            strategy="fallback",
            worker_alive=True,
            outstanding_workers=2,
        ),
        logger=logging.getLogger("cmd_mox.shim"),
    )


@pytest.mark.parametrize(("name", "descriptor"), [("stdout", 1), ("stderr", 2)])
def test_original_stream_failure_redirects_descriptor(
    name: typ.Literal["stdout", "stderr"], descriptor: int
) -> None:
    """A failed interpreter stream must be replaced at both shutdown aliases."""
    stream = io.StringIO()
    stream.close()
    original = f"__{name}__"
    streams = types.SimpleNamespace(**{original: stream, name: stream})
    with (
        mock.patch.object(failures, "sys", streams),
        mock.patch.object(failures, "_redirect_descriptor_to_null") as redirect,
        mock.patch.object(failures._path_utils, "IS_WINDOWS", new=True),
        mock.patch.object(failures._observability, "emit") as emit,
    ):
        failure = failures._write_response_stream(name, "private")
    assert failure is not None
    redirect.assert_called_once_with(descriptor)
    sink = getattr(streams, name)
    assert isinstance(sink, io.StringIO)
    assert sink is getattr(streams, original)
    assert sink.write("ok") == 2
    assert emit.call_args.args[0].transport == "named_pipe"
    assert emit.call_args.kwargs["logger"] is logging.getLogger("cmd_mox.shim")


def test_embedding_without_original_stream_keeps_descriptors() -> None:
    """An embedding may omit the interpreter's original stream attributes."""
    stream = io.StringIO()
    streams = types.SimpleNamespace(stdout=stream)
    with (
        mock.patch.object(failures, "sys", streams),
        mock.patch.object(failures, "_redirect_descriptor_to_null") as redirect,
    ):
        failures._replace_failed_stream_with_sink("stdout", stream)
    redirect.assert_not_called()
    assert streams.stdout is not stream
    assert isinstance(streams.stdout, io.StringIO)
