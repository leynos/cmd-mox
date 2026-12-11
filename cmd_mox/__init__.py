"""Python-native command mocking built around a record-replay-verify lifecycle.

For an overview of the architecture and guiding design, see the project
documentation (`https://github.com/leynos/cmd-mox/blob/main/docs/contents.md`).
"""

from __future__ import annotations

import importlib
import typing as typ

from ._deprecated_aliases import resolve_deprecated_alias
from ._lazy_exports import load_cmd_mox_fixture
from .comparators import Any, Contains, IsA, Predicate, Regex, StartsWith
from .controller import CmdMox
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
from .expectations import Expectation
from .ipc import Invocation, IPCServer, NamedPipeServer, Response
from .platform import (
    PLATFORM_OVERRIDE_ENV,
    is_supported,
    skip_if_unsupported,
    unsupported_reason,
)
from .shimgen import SHIM_PATH, create_shim_symlinks, create_shims
from .test_doubles import CommandDouble

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from types import ModuleType as _ModuleType

    # Type checkers resolve the deprecated aliases statically through this
    # import; the runtime values come from __getattr__, which warns on every
    # access.
    from .test_doubles import (
        MockCommand as MockCommand,
    )
    from .test_doubles import (
        SpyCommand as SpyCommand,
    )
    from .test_doubles import (
        StubCommand as StubCommand,
    )
else:  # pragma: no cover - typing fallback only
    _ModuleType = type(importlib)


@typ.overload
def __getattr__(
    name: typ.Literal["cmd_mox_fixture"],
) -> cabc.Callable[..., object]: ...


@typ.overload
def __getattr__(name: str) -> _ModuleType: ...


def __getattr__(
    name: str,
) -> _ModuleType | cabc.Callable[..., object] | type[CommandDouble]:
    """Lazily import optional dependencies or resolve deprecated aliases.

    Parameters
    ----------
    name : str
        Module attribute to resolve.

    Returns
    -------
    types.ModuleType, collections.abc.Callable[..., object], or type[CommandDouble]
        Imported submodule, the ``cmd_mox`` pytest fixture callable when
        ``name`` is ``"cmd_mox_fixture"``, or the ``CommandDouble`` class for
        a deprecated alias name.

    Raises
    ------
    AttributeError
        If ``name`` is neither a deprecated alias nor a submodule in
        :mod:`cmd_mox`.
    ModuleNotFoundError
        If importing a requested submodule fails because a dependency other
        than the requested module is unavailable.
    """
    if name == "cmd_mox_fixture":
        fixture = load_cmd_mox_fixture()
        globals()[name] = fixture
        return fixture

    alias = resolve_deprecated_alias(name)
    if alias is not None:
        return alias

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
