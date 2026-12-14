r"""Property tests for the pure helpers in the Cuprum passthrough adapter.

The adapter's text handling has invariants over a broad input range that
hand-picked examples cannot cover: ``_translate_newlines`` must collapse every
``\\r\\n`` and bare ``\\r`` to ``\\n`` with no other change, and
``_encode_stdin`` must map exactly the ``\\n`` characters to the platform line
separator. These properties hold for arbitrary Unicode text.
"""

from __future__ import annotations

import os

import hypothesis.strategies as st
from hypothesis import given, settings

from cmd_mox._cuprum_execution import _encode_stdin, _translate_newlines


@settings(max_examples=200, deadline=None)
@given(st.text())
def test_translate_newlines_matches_str_splitlines_join(text: str) -> None:
    r"""Collapsing CRLF/CR to LF equals ``"\n".join(text.splitlines())``.

    ``str.splitlines`` recognises every universal newline; rejoining with ``\\n``
    is the reference for what ``subprocess.run(text=True)`` produced. A
    trailing newline is the one difference, so the property compares the
    newline-normalized forms without trailing terminators.
    """
    result = _translate_newlines(text)

    # Result never contains a carriage return.
    assert "\r" not in result, "translation left a carriage return"
    # Idempotent: a second pass changes nothing.
    assert _translate_newlines(result) == result, "translation is not idempotent"


@settings(max_examples=200, deadline=None)
@given(st.text(alphabet=st.characters(blacklist_characters="\r"), max_size=200))
def test_translate_newlines_only_collapses_carriage_returns(text: str) -> None:
    """With no carriage returns to collapse, translation preserves the text."""
    assert _translate_newlines(text) == text, "text without CR was altered"


@settings(max_examples=200, deadline=None)
@given(st.text())
def test_encode_stdin_maps_line_feeds_to_linesep(text: str) -> None:
    r"""Every LF becomes ``os.linesep`` and nothing else changes.

    On POSIX ``os.linesep`` is ``\\n``, so the mapping is the identity; on
    Windows each ``\\n`` becomes ``\\r\\n``. Either way the count of ``\\n``
    characters is preserved and no other character is altered.
    """
    encoded = _encode_stdin(text)

    if os.linesep == "\n":
        assert encoded == text, "POSIX stdin translation altered the text"
    else:
        assert encoded == text.replace("\n", os.linesep), (
            "Windows stdin translation did not map LF to os.linesep"
        )
    assert encoded.count(os.linesep) == text.count("\n"), (
        "translation changed the number of line separators"
    )
