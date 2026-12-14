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


def _reference_translate(text: str) -> str:
    r"""Translate universal newlines over only ``\r\n``, ``\r`` and ``\n``.

    This is deliberately a separate, naive implementation so a test failing
    here cannot be satisfied by the very code under test. It must match what
    ``subprocess``'s text-mode reader does: collapse ``\r\n`` and a bare ``\r``
    to ``\n`` and leave everything else — including other Unicode line
    separators such as ``\v``, ``\f``, ``\x1c`` and U+2028 — untouched.

    Returns
    -------
    str
        The text with only CRLF and CR normalised to LF.
    """
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\r":
            out.append("\n")
            if index + 1 < len(text) and text[index + 1] == "\n":
                index += 2  # consume the LF of a CRLF pair
                continue
        else:
            out.append(char)
        index += 1
    return "".join(out)


@settings(max_examples=300, deadline=None)
@given(st.text())
def test_translate_newlines_matches_reference(text: str) -> None:
    r"""Translation equals an independent reference over arbitrary text.

    The reference collapses only ``\r\n`` and ``\r`` and preserves every other
    character, so an implementation that merely deleted all ``\r`` (or that
    also split on ``\v``/``\f``/U+2028) would fail this comparison.
    """
    result = _translate_newlines(text)

    assert result == _reference_translate(text), (
        "translation diverged from the universal-newline reference"
    )
    # Idempotent: a second pass changes nothing.
    assert _translate_newlines(result) == result, "translation is not idempotent"


@settings(max_examples=100, deadline=None)
@given(
    st.text(alphabet=st.sampled_from(["\r", "\n", "a", "\v", "\f", "\x1c", "\u2028"]))
)
def test_translate_newlines_leaves_other_separators_alone(text: str) -> None:
    r"""Only CR/CRLF change; other Unicode line separators are preserved."""
    result = _translate_newlines(text)

    assert "\r" not in result, "translation left a carriage return"
    for separator in ("\v", "\f", "\x1c", "\u2028"):
        assert result.count(separator) == text.count(separator), (
            f"translation altered {separator!r}, which is not a universal newline"
        )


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
