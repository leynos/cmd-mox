"""Public lazy exports, bounded waits and command-aware diagnostic edges."""

from __future__ import annotations

from unittest import mock

import pytest

import cmd_mox
from cmd_mox import _argument_redaction as redaction
from cmd_mox import _bounded_thread as workers
from cmd_mox import comparators, domain, platform


def test_lazy_submodule_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cache a successful lookup and distinguish missing transitive dependencies."""
    monkeypatch.setattr(cmd_mox, "temporary_example", None, raising=False)
    with mock.patch.object(
        cmd_mox.importlib, "import_module", return_value=domain
    ) as load:
        assert cmd_mox.__getattr__("temporary_example") is domain, "Wrong lazy export"
        load.assert_called_once_with("cmd_mox.temporary_example")
        assert vars(cmd_mox)["temporary_example"] is domain, "Lazy export not cached"
        for name in ("missing", "cmd_mox.missing"):
            missing = ModuleNotFoundError(name=name)
            load.side_effect = missing
            with pytest.raises(
                AttributeError, match=r"^module 'cmd_mox' has no attribute 'missing'$"
            ) as caught:
                cmd_mox.__getattr__("missing")
            assert caught.value.__cause__ is missing, "Missing module cause dropped"
        load.side_effect = ModuleNotFoundError("dependency", name="dependency")
        with pytest.raises(ModuleNotFoundError, match="dependency"):
            cmd_mox.__getattr__("missing")


def test_lazy_fixture_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Return and cache the lazily loaded fixture under its public name."""
    monkeypatch.setattr(cmd_mox, "cmd_mox_fixture", None, raising=False)
    with mock.patch.object(cmd_mox, "load_cmd_mox_fixture") as load:
        result = cmd_mox.__getattr__("cmd_mox_fixture")
        assert result is load.return_value, "Wrong fixture"
        assert vars(cmd_mox)["cmd_mox_fixture"] is result, "Fixture not cached"


def test_explicit_platform_classification() -> None:
    """Forward explicit platforms and retain custom skip messages."""
    with mock.patch.object(
        platform, "_classify_platform", return_value="unsupported"
    ) as classify:
        assert not platform.is_supported("other"), "Ignored unsupported platform"
        classify.assert_called_once_with("other", function_name="is_supported")
        with pytest.raises(pytest.skip.Exception, match="custom"):
            platform.skip_if_unsupported(platform="other", reason="custom")
        classify.assert_called_with("other", function_name="skip_if_unsupported")


def test_diagnostic_lengths_and_fields() -> None:
    """Truncate at the exact limit and sort public fields with a separator."""
    assert [domain._shorten("abc", i) for i in range(4)] == ["", "…", "a…", "abc"], (
        "Truncation boundary moved"
    )
    item = comparators._ReprMixin()
    vars(item).update(second=2, first=1)
    assert repr(item) == "_ReprMixin(first=1, second=2)", "Wrong field order"


def test_option_context_and_separators() -> None:
    """Only the matching Git operation can disambiguate an ordinary option."""
    for arg, parts in [
        ("--key:a=b", ("--key", ":", "a=b")),
        ("--key=a:b", ("--key", "=", "a:b")),
        ("--key", ("--key", "", "")),
    ]:
        assert redaction._partition_option_argument(arg) == parts, "Wrong separator"
    for operation, flag in [("push", "-u"), ("checkout", "-b")]:
        args = [operation, flag]
        assert redaction._is_known_non_secret_short_option("git", args, 1), (
            "Lost Git option"
        )
        assert not redaction._is_known_non_secret_short_option("other", args, 1), (
            "Wrong executable"
        )
        assert not redaction._is_known_non_secret_short_option(
            "git", ["other", flag], 1
        ), "Wrong operation"
        assert not redaction._is_known_non_secret_short_option(
            "git", [operation, "-x"], 1
        ), "Wrong flag"
        assert not redaction._awaits_sensitive_value(args, "git"), (
            "Incorrect pending secret"
        )
    assert redaction._is_go_benchmark_option("-bench=.", "go"), "Lost Go benchmark"
    assert redaction._is_joined_curl_proxy_user_option("-Uvalue", "curl"), (
        "Lost proxy option"
    )


def test_stalled_clock_still_bounds_waits() -> None:
    """A stationary clock must not let either worker loop renew its budget."""
    event = mock.Mock()
    event.wait.side_effect = [False, True]
    assert not workers.wait_for_finish(event, 8.0, clock=lambda: 7.0), "Renewed wait"
    event.wait.assert_called_once_with(1.0)
    thread = mock.Mock()
    thread.is_alive.side_effect = [True] * 10
    policy = workers.CancelPolicy(
        grace=0.03125, request_cancel=mock.Mock(), clock=lambda: 1.0
    )
    assert workers.cancel_and_await_worker(thread, mock.Mock(), policy) is False, (
        "Live worker must return False"
    )
    thread.join.assert_called_once_with(pytest.approx(0.03125))


def test_missing_cancel_api() -> None:
    """An incomplete Win32 API must not open a handle it cannot use."""
    api = mock.Mock()
    workers.request_synchronous_io_cancel(
        mock.Mock(), win32file=mock.Mock(spec=[]), win32api=api, pywintypes=None
    )
    api.OpenThread.assert_not_called()
    workers.request_synchronous_io_cancel(
        mock.Mock(), win32file=mock.Mock(), win32api=mock.Mock(spec=[]), pywintypes=None
    )


def test_delimited_authentication_options() -> None:
    """Keep equals-delimited options separate from joined shorthand."""
    assert redaction._partition_option_argument("--key:a:b") == ("--key", ":", "a:b"), (
        "Wrong colon split"
    )
    assert redaction._classify_sensitive_argument_option("token=a=b") == (
        "token",
        "=",
        True,
    ), "Wrong assignment"
    assert redaction._contains_sensitive_argument_value("X Authorization: value"), (
        "Authorization missed"
    )
    assert not redaction._is_joined_short_authentication_option("-u=value"), (
        "Delimited user treated as joined"
    )
    assert not redaction._is_joined_curl_proxy_user_option("-U=value", "curl"), (
        "Delimited proxy treated as joined"
    )
    assert not redaction._is_go_benchmark_option("-bench=.", "other"), (
        "Wrong benchmark executable"
    )


def test_worker_wait_uses_the_smaller_budget() -> None:
    """Use fresh remaining time and deduct waits even when the clock stalls."""
    event = mock.Mock()
    event.wait.side_effect = [False, False, True]
    clock = mock.Mock(side_effect=[1.0, 2.0, 2.0, 2.0])
    assert not workers.wait_for_finish(event, 4.0, clock=clock), "Wait renewed"
    assert event.wait.call_args_list == [mock.call(2.0), mock.call(1.0)], (
        "Stale wait budget"
    )
    thread = mock.Mock()
    thread.is_alive.side_effect = [True, False, False, False]
    policy = workers.CancelPolicy(
        grace=0.125, request_cancel=mock.Mock(), clock=mock.Mock(side_effect=[1.0, 1.1])
    )
    assert workers.cancel_and_await_worker(thread, mock.Mock(), policy), (
        "Completed worker missed"
    )
    thread.join.assert_called_once_with(pytest.approx(0.025))


def test_worker_expiry_disallows_a_zero_length_join() -> None:
    """Observe a live worker after expiry without renewing its grace."""
    thread = mock.Mock()
    thread.is_alive.side_effect = [True, True, True]
    policy = workers.CancelPolicy(
        grace=1.0, request_cancel=mock.Mock(), clock=mock.Mock(side_effect=[1.0, 2.0])
    )
    assert workers.cancel_and_await_worker(thread, mock.Mock(), policy) is False, (
        "Missing expiry result"
    )
    thread.join.assert_not_called()
