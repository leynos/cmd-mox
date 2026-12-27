"""Parse the environment supplied to one standalone command shim."""

from __future__ import annotations

import dataclasses as dc
import sys
import typing as typ
from pathlib import Path

from ._validators import validate_positive_finite_timeout
from .environment import (
    CMOX_IPC_SOCKET_ENV,
    CMOX_IPC_TIMEOUT_ENV,
    CMOX_REAL_COMMAND_ENV_PREFIX,
    CMOX_SHIM_COMMAND_ENV,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class ShimConfigError(ValueError):
    """Report one safe, bounded shim configuration failure."""

    def __init__(self, reason: typ.Literal["socket", "timeout"]) -> None:
        """Select a fixed diagnostic for the failing configuration field."""
        self.safe_detail = (
            "socket not specified" if reason == "socket" else "invalid CMOX_IPC_TIMEOUT"
        )
        super().__init__(self.safe_detail)


@dc.dataclass(frozen=True, slots=True)
class ShimConfig:
    """Environment values bound for one shim invocation.

    Attributes
    ----------
    socket_path : pathlib.Path
        Endpoint used for both the request and passthrough report.
    timeout : float
        Shared IPC timeout in seconds.
    command_name : str
        Command name selected by the launcher or its override.
    real_command_override : str or None
        Optional executable selected for a passthrough launch.
    """

    socket_path: Path
    timeout: float
    command_name: str
    real_command_override: str | None

    @classmethod
    def from_environ(
        cls, environ: cabc.Mapping[str, str], *, executable: str | None = None
    ) -> ShimConfig:
        """Read and validate a shim configuration once.

        Parameters
        ----------
        environ : collections.abc.Mapping[str, str]
            Environment visible when the shim starts.
        executable : str or None, optional
            Launcher path used when ``CMOX_SHIM_COMMAND`` is absent.

        Returns
        -------
        ShimConfig
            Bound endpoint, timeout, command identity and override.

        Raises
        ------
        ShimConfigError
            If the endpoint is absent or the timeout is invalid.
        """
        socket = environ.get(CMOX_IPC_SOCKET_ENV)
        if not socket:
            raise ShimConfigError("socket")

        try:
            timeout = float(environ.get(CMOX_IPC_TIMEOUT_ENV, "5.0"))
            validate_positive_finite_timeout(timeout)
        except (TypeError, ValueError) as exc:
            raise ShimConfigError("timeout") from exc

        command_name = (
            environ.get(CMOX_SHIM_COMMAND_ENV)
            or Path(executable if executable is not None else sys.argv[0]).name
        )
        return cls(
            socket_path=Path(socket),
            timeout=timeout,
            command_name=command_name,
            real_command_override=environ.get(
                f"{CMOX_REAL_COMMAND_ENV_PREFIX}{command_name}"
            ),
        )

    def deadline_from(self, start: float) -> float:
        """Return the shared absolute IPC deadline anchored at *start*.

        Parameters
        ----------
        start : float
            Monotonic reading at shim start-up.

        Returns
        -------
        float
            Absolute deadline for capture, request and report.
        """
        return start + self.timeout
