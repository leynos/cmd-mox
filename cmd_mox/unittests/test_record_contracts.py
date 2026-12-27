"""Recording state, migration and replay diagnostic contracts."""

from __future__ import annotations

import datetime as dt
import importlib.metadata
import sys
import typing as typ
from unittest import mock

import pytest

from cmd_mox import Invocation, Response
from cmd_mox.errors import LifecycleError, VerificationError
from cmd_mox.record import fixture
from cmd_mox.record.matching import InvocationMatcher
from cmd_mox.record.replay import ReplaySession
from cmd_mox.record.session import RecordingSession
from cmd_mox.unittests._replay_helpers import (
    RecordedInvocationSpec,
    make_recorded_invocation,
)

if typ.TYPE_CHECKING:
    from pathlib import Path


def test_recording_lifecycle(tmp_path: Path) -> None:
    """A finalized recording cannot be resumed or extended."""
    path = tmp_path / "session.json"
    session = RecordingSession(path)
    invocation = Invocation(command="git", args=["status"], stdin="", env={})
    response = Response(stdout="ok")
    with pytest.raises(
        LifecycleError,
        match=r"^Recording session has not been started; call start\(\) first$",
    ):
        session.record(invocation, response)
    session.start()
    assert session._started_at is not None, "Missing start time"
    assert session._started_at.tzinfo is dt.UTC, "Start time must use UTC"
    with pytest.raises(ValueError, match=r"^duration_ms must be non-negative, got -7$"):
        session.record(invocation, response, duration_ms=-7)
    session.record(invocation, response, duration_ms=0)
    session.finalize()
    with pytest.raises(
        LifecycleError, match=r"^Cannot record after the session has been finalized$"
    ):
        session.record(invocation, response)
    with pytest.raises(
        LifecycleError, match=r"^Cannot start a finalized recording session$"
    ):
        session.start()
    assert session._started_at is not None, "Missing start time"
    assert session._started_at.tzinfo is dt.UTC, "Start time must use UTC"
    replay = ReplaySession(path)
    with pytest.raises(
        LifecycleError, match=r"^Fixture not loaded; call load\(\) first$"
    ):
        replay.verify_all_consumed()
    replay.load()
    with pytest.raises(
        LifecycleError,
        match=r"^Fixture already loaded; load\(\) may only be called once$",
    ):
        replay.load()
    with pytest.raises(VerificationError, match="unconsumed") as failure:
        replay.verify_all_consumed()
    assert str(failure.value) == (
        "Not all fixture recordings were consumed during replay (1 unconsumed):\n"
        "  [0] git status"
    ), "Missing recording details"


def test_migration_chain_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Report the failing hop and reject a registry that cannot advance."""
    data = {"version": "2.3.4"}
    source, target = (2, 3, 4), (3, 1, 2)
    monkeypatch.setattr(fixture, "_MIGRATIONS", {})
    with pytest.raises(ValueError, match="No migration path") as missing:
        fixture._execute_migration_chain(data, source, target)
    assert (
        str(missing.value) == "No migration path from schema version '2.3.4' to '3.1.2'"
    ), "Missing schema path"
    monkeypatch.setitem(fixture._MIGRATIONS, 2, ((2, 4, 0), lambda item: item))
    with pytest.raises(ValueError, match="Misconfigured migration") as stalled:
        fixture._execute_migration_chain(data, source, target)
    assert str(stalled.value) == (
        "Misconfigured migration for major version 2: target (2, 4, 0) "
        "does not advance the major version"
    ), "Wrong migration diagnostic"


def test_fixture_versions() -> None:
    """Resolve the distribution name and preserve the unknown-version fallback."""
    with mock.patch.object(
        importlib.metadata, "version", return_value="1.2.3"
    ) as version:
        assert fixture._cmdmox_version() == "1.2.3", "Version not read"
        version.assert_called_once_with("cmd-mox")
        version.side_effect = importlib.metadata.PackageNotFoundError
        assert fixture._cmdmox_version() == "unknown", "Wrong fallback version"
    assert fixture._parse_version("2.3") == (2, 3, 0), "Missing legacy patch"
    assert fixture._parse_version("7.8.9") == (7, 8, 9), "Wrong schema components"


def test_match_statistics_and_candidate_indices() -> None:
    """Preserve non-contiguous caller indices when ranking environment matches."""
    invocation = Invocation(
        command="git", args=["status"], stdin="body", env={"A": "1", "B": "2"}
    )
    exact = make_recorded_invocation(
        RecordedInvocationSpec(stdin="body", env_subset={"A": "1", "B": "2", "C": "3"})
    )
    fuzzy = make_recorded_invocation(
        RecordedInvocationSpec(stdin="different", env_subset={"A": "1"})
    )
    matcher = InvocationMatcher(strict_matching=False)
    assert matcher._env_match_stats(invocation, exact) == (True, 2, 3), (
        "Incorrect matching key"
    )
    assert matcher.find_match(invocation, [(9, fuzzy), (27, exact)]) == 27, (
        "Lost original candidate index"
    )
    assert matcher.find_match(invocation, []) is None, "Empty input matched"


def test_schema_field_type() -> None:
    """Report the actual type of a supplied version."""
    with pytest.raises(ValueError, match=r"version: expected str, got int$"):
        fixture._normalize_version_field({"version": 3})


def test_oversized_version_component() -> None:
    """Keep numeric schema diagnostics stable at the interpreter digit limit."""
    limit = sys.get_int_max_str_digits()
    if not limit:
        pytest.skip("Interpreter has no integer conversion limit")
    version = "7" * (limit + 1) + ".2.1"
    with pytest.raises(ValueError, match="Invalid schema version") as failure:
        fixture._parse_version(version)
    assert str(failure.value) == (
        f"Invalid schema version {version!r}; expected numeric 'major.minor.patch'"
    ), "Wrong numeric conversion diagnostic"
