"""Shared spy construction helpers for assertion tests."""

from __future__ import annotations

from cmd_mox.controller import CmdMox, CommandDouble
from cmd_mox.ipc import Invocation


def create_spy_with_invocation(
    cmd: str,
    args: list[str],
    stdin: str,
    env: dict[str, str],
) -> CommandDouble:
    """Create a spy pre-populated with a single invocation.

    Parameters
    ----------
    cmd : str
        Command name registered on the controller.
    args : list[str]
        Arguments recorded for the invocation.
    stdin : str
        Standard input recorded for the invocation.
    env : dict[str, str]
        Environment recorded for the invocation.

    Returns
    -------
    CommandDouble
        The spy containing the supplied invocation.
    """
    mox = CmdMox()
    spy = mox.spy(cmd)
    spy.invocations.append(Invocation(cmd, args, stdin, env))
    return spy
