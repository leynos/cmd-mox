"""Python-native command mocking built around a record-replay-verify lifecycle.

For an overview of the architecture and guiding design, see the project
documentation (`https://github.com/leynos/cmd-mox/blob/main/docs/contents.md`).
"""

from __future__ import annotations

import importlib
import sys
import typing as typ

from . import _platform_support as platform
from ._lazy_exports import load_cmd_mox_fixture
from ._platform_support import (
    PLATFORM_OVERRIDE_ENV,
    is_supported,
    skip_if_unsupported,
    unsupported_reason,
)
from .comparators import Any, Contains, IsA, Predicate, Regex, StartsWith
from .environment import EnvironmentManager, temporary_env
from .errors import (
    CmdMoxError,
    ExpectationConfigurationError,
    LifecycleError,
    MissingEnvironmentError,
    UnexpectedCommandError,
    UnfulfilledExpectationError,
    VerificationError,
)
from .ipc import Invocation, IPCServer, NamedPipeServer, Response
from .shimgen import SHIM_PATH, create_shim_symlinks, create_shims

sys.modules[f"{__name__}.platform"] = platform  # ruff: ignore[non-empty-init-module] - compatibility import without a platform.py file that shadows the standard library

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from types import ModuleType as _ModuleType

    from .controller import CmdMox
    from .expectations import Expectation
    from .test_doubles import CommandDouble
else:  # pragma: no cover - typing fallback only
    _ModuleType = type(importlib)


@typ.overload
def __getattr__(
    name: typ.Literal["cmd_mox_fixture"],
) -> cabc.Callable[..., object]: ...


@typ.overload
def __getattr__(name: str) -> _ModuleType: ...


def __getattr__(name: str) -> _ModuleType | cabc.Callable[..., object]:
    """Lazily import optional dependencies when requested.

    Parameters
    ----------
    name : str
        Module attribute to resolve.

    Returns
    -------
    types.ModuleType or collections.abc.Callable[..., object]
        Imported submodule, controller class, double, expectation, or the pytest
        fixture when ``name`` is ``"cmd_mox_fixture"``.

    Raises
    ------
    AttributeError
        If ``name`` does not identify a submodule in :mod:`cmd_mox`.
    ModuleNotFoundError
        If importing a requested submodule fails because a dependency other
        than the requested module is unavailable.
    """
    # A one-shot shim only needs the IPC client. Importing the controller
    # here would also pull in dispatch, recording and verification.
    if name in {"CmdMox", "CommandDouble", "Expectation"}:
        from .controller import CmdMox
        from .expectations import Expectation
        from .test_doubles import CommandDouble

        globals().update(
            CmdMox=CmdMox, CommandDouble=CommandDouble, Expectation=Expectation
        )
        return globals()[name]
    if name == "cmd_mox_fixture":
        fixture = load_cmd_mox_fixture()
        globals()[name] = fixture
        return fixture

    try:
        module = importlib.import_module(f"{__name__}.{name}")
    except ModuleNotFoundError as exc:
        if exc.name in {f"{__name__}.{name}", name}:
            msg = f"module {__name__!r} has no attribute {name!r}"
            raise AttributeError(msg) from exc
        raise

    globals()[name] = module
    return module


__all__ = [
    "PLATFORM_OVERRIDE_ENV",
    "SHIM_PATH",
    "Any",
    "CmdMox",
    "CmdMoxError",
    "CommandDouble",
    "Contains",
    "EnvironmentManager",
    "Expectation",
    "ExpectationConfigurationError",
    "IPCServer",
    "Invocation",
    "IsA",
    "LifecycleError",
    "MissingEnvironmentError",
    "NamedPipeServer",
    "Predicate",
    "Regex",
    "Response",
    "StartsWith",
    "UnexpectedCommandError",
    "UnfulfilledExpectationError",
    "VerificationError",
    "cmd_mox_fixture",  # ruff: ignore[undefined-export] - resolved lazily by module __getattr__ so importing cmd_mox does not require pytest
    "create_shim_symlinks",
    "create_shims",
    "is_supported",
    "skip_if_unsupported",
    "temporary_env",
    "unsupported_reason",
]
