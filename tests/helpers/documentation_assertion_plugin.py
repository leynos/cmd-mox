"""Count assertions that actually pass inside a documentation example."""

from __future__ import annotations

import os
import sys
from pathlib import Path

_EXAMPLE_PATH = Path(os.environ["DOC_EXAMPLE_MODULE_PATH"])
_COUNT_PATH = Path(os.environ["DOC_EXAMPLE_ASSERTION_COUNT_PATH"])
_passing_assertions = 0


def pytest_assertion_pass(item: object, lineno: int, orig: str, expl: str) -> None:
    """Record a passing assertion executed from the example module."""
    del item, lineno, orig, expl
    global _passing_assertions  # pytest calls this hook repeatedly
    frame = sys._getframe(1)
    while frame is not None:
        if Path(frame.f_code.co_filename) == _EXAMPLE_PATH:
            _passing_assertions += 1
            return
        frame = frame.f_back


def pytest_sessionfinish(session: object, exitstatus: int) -> None:
    """Write the count for the parent process after pytest finishes."""
    del session, exitstatus
    _COUNT_PATH.write_text(str(_passing_assertions), encoding="utf-8")
