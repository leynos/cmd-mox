"""Win32 path-shortening doubles for the environment tests.

``GetShortPathNameW`` only exists on Windows, so the Windows path helpers in
:mod:`cmd_mox.environment` are exercised on every host through a fake
``kernel32``. The fake follows the documented buffer contract: a call whose
buffer is too small returns the required size, in characters including the
terminator, and writes nothing; a call with enough room writes the alias and
returns its length excluding the terminator. Failures return zero and leave a
last-error value the caller can read through ``ctypes.get_last_error``.

The real :func:`ctypes.create_unicode_buffer` is retained, so the production
code writes into the same kind of wide-character array it would use on
Windows, and the declared ``argtypes`` are validated through their own
``from_param`` conversion exactly as ctypes would validate them.
"""

from __future__ import annotations

import ctypes
import dataclasses as dc
import typing as typ

from cmd_mox import _path_utils as path_utils

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    import pytest

# Error code Windows reports for a null path or another bad argument.
_ERROR_INVALID_PARAMETER = 87


def _utf16_length(text: str) -> int:
    """Return *text*'s length in UTF-16 code units, as Win32 counts it."""
    return len(text.encode("utf-16-le")) // 2


class UnicodeBuffer(typ.Protocol):
    """Mutable wide-character buffer with a string ``value``."""

    value: str


class ArgumentType(typ.Protocol):
    """ctypes type that converts a Python value for a foreign call."""

    def from_param(self, value: object) -> object:
        """Convert *value* into the C argument representation."""


def install_windows_path_api(
    monkeypatch: pytest.MonkeyPatch,
    *,
    alias: str | None = "C:\\SHORT~1",
    error_code: int = 0,
    required_sizes: cabc.Sequence[int] = (),
) -> FakeWindowsPathApi:
    """Patch ctypes and the platform flag with a scripted Win32 short-path API.

    Parameters
    ----------
    monkeypatch : pytest.MonkeyPatch
        Patch handle that restores the real attributes after the test.
    alias : str or None
        Short path the API copies on success, or ``None`` to fail.
    error_code : int
        Value ``GetLastError`` reports when the API fails.
    required_sizes : collections.abc.Sequence[int]
        Sizes to report, in order, while the buffer is too small. When the
        sequence is exhausted, the alias length plus the terminator is used.

    Returns
    -------
    FakeWindowsPathApi
        The installed double, recording the calls made against it.
    """
    api = FakeWindowsPathApi(
        alias=alias,
        error_code=error_code,
        required_sizes=list(required_sizes),
    )
    monkeypatch.setattr(ctypes, "WinDLL", api.win_dll, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", api.get_last_error, raising=False)
    monkeypatch.setattr(ctypes, "FormatError", api.format_error, raising=False)
    monkeypatch.setattr(path_utils, "IS_WINDOWS", True)
    return api


@dc.dataclass(slots=True)
class FakeWindowsPathApi:
    """Scripted stand-in for the ctypes and kernel32 surface production uses.

    Attributes
    ----------
    alias : str or None
        Short path copied on success; ``None`` makes every call fail.
    error_code : int
        Error code reported for a failing call.
    required_sizes : list[int]
        Sizes reported while the caller's buffer is too small, consumed in
        order before falling back to ``len(alias) + 1``.
    dll_names : list[str]
        Names passed to ``WinDLL``, in call order.
    use_last_error : bool or None
        Flag passed to the most recent ``WinDLL`` call.
    last_error : int
        Error captured by the most recent failing call.
    failed_sizes : list[int]
        Buffer sizes that the API reported as too small.
    call_count : int
        Number of calls made against ``GetShortPathNameW``.
    max_calls : int
        Call budget that stops a runaway retry loop from reaching the suite
        timeout.
    """

    alias: str | None = "C:\\SHORT~1"
    error_code: int = 0
    required_sizes: list[int] = dc.field(default_factory=list)
    dll_names: list[str] = dc.field(default_factory=list)
    use_last_error: bool | None = None
    last_error: int = 0
    failed_sizes: list[int] = dc.field(default_factory=list)
    call_count: int = 0
    max_calls: int = 32

    def win_dll(self, name: str, *, use_last_error: bool = False) -> _FakeKernel32:
        """Load the fake ``kernel32`` and record how the caller asked for it.

        Parameters
        ----------
        name : str
            DLL name the production code requested.
        use_last_error : bool, optional
            Whether the caller asked ctypes to capture the last error.

        Returns
        -------
        _FakeKernel32
            Double exposing ``GetShortPathNameW``.

        Raises
        ------
        AssertionError
            If *name* is not ``"kernel32"``.
        """
        if name != "kernel32":
            msg = f"production code must load kernel32, not {name!r}"
            raise AssertionError(msg)
        self.dll_names.append(name)
        self.use_last_error = use_last_error
        return _FakeKernel32(self)

    def get_last_error(self) -> int:
        """Return the captured error, or zero when capture was not requested.

        Returns
        -------
        int
            The last error captured with ``use_last_error=True``, else zero.
        """
        return self.last_error if self.use_last_error else 0

    @staticmethod
    def format_error(code: int) -> str:
        """Return a stable message for a Win32 *code*.

        Parameters
        ----------
        code : int
            Win32 error code to describe.

        Returns
        -------
        str
            A message naming the code.
        """
        return f"Win32 error {code}"

    def next_required(self) -> int | None:
        """Return the size the next call reports, or ``None`` on failure.

        Returns
        -------
        int or None
            Required characters including the terminator, or ``None`` when
            the configured alias is absent.
        """
        if self.required_sizes:
            return self.required_sizes.pop(0)
        return None if self.alias is None else _utf16_length(self.alias) + 1

    def record_failure(self) -> None:
        """Capture :attr:`error_code` when the caller requested last-error tracking."""
        self.capture_error(self.error_code)

    def capture_error(self, code: int) -> None:
        """Store *code* only when the caller requested last-error tracking.

        Parameters
        ----------
        code : int
            Error code reported by the failing call.
        """
        self.last_error = code if self.use_last_error else 0

    def record_too_small(self, size: int) -> None:
        """Record a failed buffer size, rejecting a retry that did not grow.

        Parameters
        ----------
        size : int
            Buffer size the successful call reported as too small.

        Raises
        ------
        AssertionError
            If *size* is no larger than a buffer already reported as too
            small. A real caller that repeats a failed size cannot make
            progress, so the double fails the test instead of looping until
            the suite's timeout.
        """
        if self.failed_sizes and size <= max(self.failed_sizes):
            msg = (
                "GetShortPathNameW was called again without growing the "
                f"buffer past {max(self.failed_sizes)} characters"
            )
            raise AssertionError(msg)
        self.failed_sizes.append(size)


class _FakeKernel32:
    """Fake kernel32 library exposing the single function under test."""

    def __init__(self, api: FakeWindowsPathApi) -> None:
        """Attach a ``GetShortPathNameW`` double backed by *api*."""
        self.GetShortPathNameW = _FakeGetShortPathNameW(api)


class _FakeGetShortPathNameW:
    """Callable ``GetShortPathNameW`` following its buffer contract."""

    def __init__(self, api: FakeWindowsPathApi) -> None:
        """Create a function double with ctypes' default metadata."""
        self._api = api
        self.argtypes: tuple[object, ...] = ()
        # ctypes defaults a foreign function's result to C int; None would
        # declare a void result, which is what an explicit assignment does.
        self.restype: object = ctypes.c_int

    def __call__(self, path: str, buffer: UnicodeBuffer, size: int) -> int | None:
        """Resolve *path* into *buffer*, reporting the size it would need.

        Returns
        -------
        int or None
            The characters copied on success, the required size when the
            buffer is too small, zero on failure, or ``None`` when the
            declared restype is ``None`` (ctypes models that as void).
        """
        self._consume_call_budget()
        self._validate_arguments(path, buffer, size)

        if self.restype is None:
            return None

        return self._resolve(path, buffer, size)

    def _consume_call_budget(self) -> None:
        """Raise once the caller exceeds the configured call budget.

        Raises
        ------
        AssertionError
            If the call budget is exhausted.
        """
        self._api.call_count += 1
        if self._api.call_count > self._api.max_calls:
            msg = (
                "GetShortPathNameW call budget exhausted; the caller keeps "
                "retrying without converging"
            )
            raise AssertionError(msg)

    def _validate_arguments(self, path: str, buffer: UnicodeBuffer, size: int) -> None:
        """Validate the declared argtypes as ctypes would before the call.

        Raises
        ------
        TypeError
            If more argtypes are declared than arguments were supplied.
        """
        arguments = (path, buffer, size)
        if len(self.argtypes) > len(arguments):
            msg = (
                "GetShortPathNameW received fewer arguments than its argtypes declares"
            )
            raise TypeError(msg)
        for argtype, value in zip(self.argtypes, arguments, strict=False):
            typ.cast("ArgumentType", argtype).from_param(value)

    def _resolve(self, path: str, buffer: UnicodeBuffer, size: int) -> int:
        """Return the Win32 result for a non-void call."""
        if path is None:
            # A null path is a caller error; Win32 reports it as an invalid
            # parameter rather than resolving anything.
            self._api.capture_error(_ERROR_INVALID_PARAMETER)
            return 0

        required = self._api.next_required()
        if required is None:
            self._api.record_failure()
            return 0

        if size < required:
            self._api.record_too_small(size)
            return required

        return self._copy_alias(buffer)

    def _copy_alias(self, buffer: UnicodeBuffer) -> int:
        """Copy the configured alias into *buffer* and return its length.

        Returns
        -------
        int
            The alias length excluding the terminator.

        Raises
        ------
        AssertionError
            If no alias is configured to copy.
        """
        alias = self._api.alias
        if alias is None:
            msg = "required_sizes were configured without an alias to copy"
            raise AssertionError(msg)
        buffer.value = alias
        return _utf16_length(alias)
