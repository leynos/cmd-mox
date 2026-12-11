"""Behavioural tests for the Windows-only environment path helpers.

The helpers can run on any host once the platform flag and the Win32
short-path API are substituted, so these tests describe the buffer contract,
the error policy, and the ``PATHEXT`` rules without a Windows runner.
"""

from __future__ import annotations

import ctypes
import os
from pathlib import Path

import hypothesis.strategies as st
import pytest
from hypothesis import HealthCheck, given, settings

import cmd_mox.environment as envmod
from cmd_mox import _path_utils as path_utils
from cmd_mox.unittests._windows_path_fakes import install_windows_path_api

DEFAULT_PATHEXT = os.pathsep.join([".COM", ".EXE", ".BAT", ".CMD"])
# Carry the extra byte needed for the terminator.
BOUNDARY_ALIAS = "C:\\" + "a" * 256
LONG_ALIAS = "C:\\" + "b" * 257


def test_get_short_path_returns_none_off_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Off Windows the helper declines before it imports any Win32 surface."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", False)
    calls: list[object] = []

    def unexpected_win_dll(*args: object, **kwargs: object) -> None:
        """Fail the test if Windows-only code reaches the DLL loader."""
        calls.append((args, kwargs))

    monkeypatch.setattr(ctypes, "WinDLL", unexpected_win_dll, raising=False)

    assert envmod._get_short_path(Path("C:/Projects/Example")) is None, (
        "off Windows the helper must decline"
    )
    assert calls == [], "the DLL loader must not run off Windows"


def test_get_short_path_returns_the_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful call returns the short path the API copied."""
    api = install_windows_path_api(monkeypatch, alias="C:\\SHORT~1")

    result = envmod._get_short_path(Path("C:\\Projects\\Example"))

    assert result == Path("C:\\SHORT~1"), "the short alias must be returned"
    assert api.dll_names == ["kernel32"], "only kernel32 may be loaded"
    assert api.use_last_error is True, "error codes require last-error tracking"


def test_get_short_path_accepts_an_alias_that_fills_the_initial_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An alias plus its terminator may exactly fill the initial buffer."""
    install_windows_path_api(monkeypatch, alias=BOUNDARY_ALIAS)

    result = envmod._get_short_path(Path("C:\\short"))

    assert result == Path(BOUNDARY_ALIAS), (
        "an alias that fills the buffer must be returned"
    )


def test_get_short_path_grows_the_buffer_for_a_long_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A required size past the initial buffer grows the buffer and retries."""
    install_windows_path_api(monkeypatch, alias=LONG_ALIAS)

    result = envmod._get_short_path(Path("C:\\short"))

    assert result == Path(LONG_ALIAS), "a grown buffer must return the long alias"


def test_get_short_path_follows_repeated_growth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each reported size above the current buffer drives another retry."""
    api = install_windows_path_api(
        monkeypatch,
        alias="C:\\SHORT~1",
        required_sizes=[300, 400, 500],
    )

    result = envmod._get_short_path(Path("C:\\short"))

    assert result == Path("C:\\SHORT~1"), "the short alias must be returned"
    assert api.call_count <= 4, "the retries must stay bounded"


def test_get_short_path_uses_a_long_input_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long caller path still resolves to the short alias."""
    install_windows_path_api(monkeypatch, alias="C:\\SHORT~1")

    result = envmod._get_short_path(Path("C:\\" + "x" * 300))

    assert result == Path("C:\\SHORT~1"), (
        "a long input path must still resolve to the alias"
    )


def test_get_short_path_round_trips_a_supplementary_character_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-BMP alias is returned unchanged."""
    alias = "C:\\" + "a" * 255 + "\U0001f600"
    install_windows_path_api(monkeypatch, alias=alias)

    result = envmod._get_short_path(Path("C:\\short"))

    assert result == Path(alias), "the supplementary-character alias must round-trip"


def test_short_path_double_counts_utf16_units(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The double sizes buffers in UTF-16 units, not Python characters."""
    alias = "C:\\" + "a" * 255 + "\U0001f600"
    api = install_windows_path_api(monkeypatch, alias=alias)
    get_short_path = api.win_dll("kernel32", use_last_error=True).GetShortPathNameW
    # The double only tests restype for None, which ctypes models as void.
    get_short_path.restype = object()

    short_buffer = ctypes.create_unicode_buffer(260)
    required = get_short_path(alias, short_buffer, 260)

    assert required == 261, "the required size must count UTF-16 units"
    assert short_buffer.value == "", "a short buffer must not receive the alias"

    exact_buffer = ctypes.create_unicode_buffer(261)
    copied = get_short_path(alias, exact_buffer, 261)

    assert copied == 260, "the copied length must exclude the terminator"
    assert exact_buffer.value == alias, "the alias must round-trip"


@given(
    required_sizes=st.lists(
        st.integers(min_value=1, max_value=2000), min_size=1, max_size=8
    )
)
@settings(
    max_examples=50,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
def test_get_short_path_converges_for_any_reported_size_sequence(
    monkeypatch: pytest.MonkeyPatch, required_sizes: list[int]
) -> None:
    """Every sequence of short-buffer reports converges on the alias."""
    api = install_windows_path_api(
        monkeypatch, alias="C:\\SHORT~1", required_sizes=required_sizes
    )

    result = envmod._get_short_path(Path("C:\\short"))

    assert result == Path("C:\\SHORT~1"), (
        "any sequence of reported sizes must converge on the alias"
    )
    assert api.call_count <= len(required_sizes) + 1, (
        "the double must need at most one call per report plus the success"
    )


@pytest.mark.parametrize("error_code", [0, 2, 3])
def test_get_short_path_treats_absent_aliases_as_unavailable(
    monkeypatch: pytest.MonkeyPatch, error_code: int
) -> None:
    """The documented non-fatal error codes fall back to the original path."""
    api = install_windows_path_api(monkeypatch, alias=None, error_code=error_code)

    assert envmod._get_short_path(Path("C:\\Projects\\Example")) is None, (
        "a missing alias must resolve to None"
    )
    assert api.use_last_error is True, "the error code must be captured"


def test_get_short_path_raises_for_other_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unexpected Win32 failures surface the system message as ``OSError``."""
    install_windows_path_api(monkeypatch, alias=None, error_code=5)

    with pytest.raises(OSError, match=r"^Win32 error 5$") as excinfo:
        envmod._get_short_path(Path("C:\\Projects\\Example"))

    assert str(excinfo.value) == "Win32 error 5", (
        "the system message must name the Win32 error"
    )


def test_maybe_shorten_windows_path_selects_the_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long Windows path is replaced by the API-provided short alias."""
    install_windows_path_api(monkeypatch, alias="C:\\SHORT~1")
    monkeypatch.setattr(envmod, "_MAX_PATH_THRESHOLD", 1)
    original = Path("C:\\long-directory-name")

    assert envmod._maybe_shorten_windows_path(original) == Path("C:\\SHORT~1"), (
        "a long path must adopt the alias"
    )


def test_maybe_shorten_windows_path_falls_back_on_error_two(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing short alias keeps the caller's original path."""
    install_windows_path_api(monkeypatch, alias=None, error_code=2)
    monkeypatch.setattr(envmod, "_MAX_PATH_THRESHOLD", 1)
    original = Path("C:\\long-directory-name")

    assert envmod._maybe_shorten_windows_path(original) == original, (
        "an absent alias must keep the original path"
    )


def test_maybe_shorten_windows_path_propagates_other_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failures outside the absent-alias policy are not swallowed."""
    install_windows_path_api(monkeypatch, alias=None, error_code=5)
    monkeypatch.setattr(envmod, "_MAX_PATH_THRESHOLD", 1)

    with pytest.raises(OSError, match="Win32 error 5"):
        envmod._maybe_shorten_windows_path(Path("C:\\long-directory-name"))


def _pathext_after_ensure(
    monkeypatch: pytest.MonkeyPatch, snapshot: dict[str, str]
) -> str:
    """Run the helper and return the resulting live ``PATHEXT`` value."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    original_snapshot = dict(snapshot)
    previous = os.environ.get("PATHEXT")

    try:
        envmod._ensure_windows_pathext(snapshot)

        assert snapshot == original_snapshot, "the snapshot must not be mutated"
        return os.environ["PATHEXT"]
    finally:
        if previous is None:
            os.environ.pop("PATHEXT", None)
        else:
            os.environ["PATHEXT"] = previous


@pytest.mark.parametrize(
    ("snapshot", "expected"),
    [
        pytest.param({}, DEFAULT_PATHEXT, id="missing"),
        pytest.param({"PATHEXT": ""}, DEFAULT_PATHEXT, id="empty"),
        pytest.param(
            {"PATHEXT": os.pathsep.join([".COM", ".EXE"])},
            os.pathsep.join([".COM", ".EXE", ".CMD"]),
            id="existing-without-cmd",
        ),
        pytest.param(
            {"PATHEXT": os.pathsep.join([".com", " .exe "])},
            os.pathsep.join([".com", ".exe", ".CMD"]),
            id="lowercase-and-whitespace",
        ),
        pytest.param(
            {"PATHEXT": os.pathsep.join([".COM", ".CMD", ".EXE"])},
            os.pathsep.join([".COM", ".CMD", ".EXE"]),
            id="existing-uppercase-cmd",
        ),
        pytest.param(
            {"PATHEXT": os.pathsep.join([".com", ".cmd"])},
            os.pathsep.join([".com", ".cmd"]),
            id="existing-lowercase-cmd",
        ),
        pytest.param(
            {"PATHEXT": os.pathsep.join(["", ""])},
            ".CMD",
            id="separator-only",
        ),
        pytest.param({"PATHEXT": "   "}, ".CMD", id="whitespace-only"),
        pytest.param(
            {"PATHEXT": os.pathsep.join([".CMD", ".CMD"])},
            os.pathsep.join([".CMD", ".CMD"]),
            id="duplicate-cmd",
        ),
        pytest.param(
            {"PATHEXT": os.pathsep.join([" .COM ", " "])},
            os.pathsep.join([".COM", ".CMD"]),
            id="empty-segment",
        ),
    ],
)
def test_ensure_windows_pathext_adds_cmd_with_exact_ordering(
    monkeypatch: pytest.MonkeyPatch,
    snapshot: dict[str, str],
    expected: str,
) -> None:
    """``.CMD`` is present without reordering or duplicating existing entries."""
    assert _pathext_after_ensure(monkeypatch, snapshot) == expected, (
        "the exact PATHEXT ordering must be preserved"
    )


def test_ensure_windows_pathext_uses_the_snapshot_not_the_live_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The entry snapshot decides the result even when the live value differs."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    monkeypatch.setenv("PATHEXT", ".LIVE")
    snapshot = {"PATHEXT": ".OLD"}
    expected = os.pathsep.join([".OLD", ".CMD"])

    envmod._ensure_windows_pathext(snapshot)

    assert os.environ["PATHEXT"] == expected, (
        "the snapshot value must replace the live value"
    )
    assert snapshot == {"PATHEXT": ".OLD"}, "the snapshot must not be mutated"


def test_ensure_windows_pathext_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeating the call against one snapshot leaves the same value."""
    snapshot = {"PATHEXT": ".COM"}
    first = _pathext_after_ensure(monkeypatch, snapshot)
    second = _pathext_after_ensure(monkeypatch, snapshot)

    assert first == second == os.pathsep.join([".COM", ".CMD"]), (
        "repeated calls must be idempotent"
    )


def test_ensure_windows_pathext_is_a_noop_off_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Off Windows neither an existing nor an absent variable is touched."""
    monkeypatch.setattr(path_utils, "IS_WINDOWS", False)
    monkeypatch.setenv("PATHEXT", ".KEEP")

    envmod._ensure_windows_pathext({"PATHEXT": ".SNAP"})

    assert os.environ["PATHEXT"] == ".KEEP", (
        "an off-Windows call must not touch an existing value"
    )
    monkeypatch.delenv("PATHEXT")
    envmod._ensure_windows_pathext({})
    assert "PATHEXT" not in os.environ, (
        "an off-Windows call must not create the variable"
    )
