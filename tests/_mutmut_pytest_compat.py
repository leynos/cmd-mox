"""Compatibility support for the pinned mutmut and pytest versions.

Mutmut 3.6 reads ``pytest.Item._nodeid`` while attributing test durations,
but pytest 9 removed that private alias in favour of the public ``nodeid``.
A mutation run therefore fails its baseline with an ``AttributeError`` the
moment pytest reports a test, even though the suite is healthy.

:func:`_install_mutmut_pytest_item_compatibility` installs ``_nodeid`` as a
read-only property over ``nodeid``. It acts only when ``mutmut`` is already
imported (a mutation run) and when the alias is absent, so ordinary test
runs and future pytest releases that restore the alias are untouched. The
root ``conftest.py`` calls it during start-up, which is early enough for
every item mutmut observes.

Mutmut also executes its statistics suite and its clean suite as two
``pytest.main`` calls in one process. Hypothesis remembers the instance that
first ran each wrapped method, so the clean session's fresh instance trips
the ``differing_executors`` health check.
:func:`_suppress_mutmut_hypothesis_executor_check` loads a profile that
disables just that check, and only while ``MUTANT_UNDER_TEST`` is set.
"""

from __future__ import annotations

import os
import sys

import pytest


def _install_mutmut_pytest_item_compatibility() -> None:
    """Restore the legacy item attribute required by mutmut 3.6."""
    if "mutmut" not in sys.modules or hasattr(pytest.Item, "_nodeid"):
        return

    # pytest.Item declares no `_nodeid`, so install the alias at runtime.
    type.__setattr__(pytest.Item, "_nodeid", property(lambda item: item.nodeid))


def _suppress_mutmut_hypothesis_executor_check() -> None:
    """Disable Hypothesis's cross-executor check during a mutation run.

    Mutmut runs its statistics suite and its clean suite as separate
    ``pytest.main`` calls in one process. Hypothesis remembers the test
    instance that first ran each wrapped method; the second session builds a
    new instance, which its ``differing_executors`` health check reports as
    the method being called from several executors. The sessions are serial,
    not concurrent, so the warning does not describe this run. The profile
    also disables Hypothesis's deadline: mutmut's forked, heavily loaded runs
    make the 200 ms bound noise rather than a signal, and one deadline trip
    aborts the whole mutation baseline. Loading the profile before collection
    lets class-level ``@settings`` decorators inherit both settings.
    """
    if "MUTANT_UNDER_TEST" not in os.environ:
        return

    from hypothesis import HealthCheck, settings

    profile = "mutmut-in-process-sessions"
    default_settings = settings.default
    inherited = (
        () if default_settings is None else default_settings.suppress_health_check
    )
    settings.register_profile(
        profile,
        deadline=None,
        suppress_health_check=[*inherited, HealthCheck.differing_executors],
    )
    settings.load_profile(profile)
