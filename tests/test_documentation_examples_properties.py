"""Property checks for the documentation gate's fence parsing.

The named cases in ``test_documentation_examples.py`` pin representative
shapes and their diagnostics. These properties sample the wider space the
parser accepts: delimiter characters and lengths, closer lengths, container
indentation, and surrounding prose. Each compares the gate with an
independent statement of the CommonMark rule rather than with a value the
gate itself produced.
"""

from __future__ import annotations

import dataclasses as dc

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.helpers.documentation_examples import ExampleGateError, parse_examples

FENCE_CHARS = st.sampled_from(["`", "~"])
OPENER_LENGTHS = st.integers(min_value=3, max_value=6)
INDENTS = st.integers(min_value=0, max_value=3)
# Body and prose lines never start a fence, a blockquote, or a marker.
SAFE_TEXT = st.text(
    alphabet=st.sampled_from("abcXYZ 0123456789_=+()"), min_size=0, max_size=20
)


@dc.dataclass(frozen=True, slots=True)
class _FenceShape:
    """Delimiter geometry for one generated fence."""

    char: str
    opener: int
    closer: int
    indent: int
    closer_offset: int = 0


def _tested_fence(shape: _FenceShape, body: list[str]) -> str:
    """Return a marked tested fence with the given delimiter geometry.

    ``closer_offset`` indents the closing run that many columns beyond the
    opener's container indentation, independently of the opener itself.

    Returns
    -------
    str
        The Markdown source of one marked fence.
    """
    pad = " " * shape.indent
    closer_pad = " " * (shape.indent + shape.closer_offset)
    lines = [
        f"{pad}<!-- tested-example: probe -->",
        f"{pad}{shape.char * shape.opener}python",
        *(f"{pad}{line}" for line in body),
        f"{pad}assert value == 1",
        f"{closer_pad}{shape.char * shape.closer}",
    ]
    return "\n".join(lines) + "\n"


@st.composite
def _closing_fences(draw: st.DrawFn) -> tuple[_FenceShape, list[str]]:
    """Draw a fence whose closer is at least as long as its opener, and a body."""
    opener = draw(OPENER_LENGTHS)
    shape = _FenceShape(
        char=draw(FENCE_CHARS),
        opener=opener,
        closer=opener + draw(st.integers(min_value=0, max_value=3)),
        indent=draw(INDENTS),
    )
    body = draw(st.lists(SAFE_TEXT.map(lambda text: f"# {text}"), max_size=4))
    return shape, body


@given(fence=_closing_fences())
def test_a_closer_at_least_as_long_as_the_opener_ends_the_fence(
    fence: tuple[_FenceShape, list[str]],
) -> None:
    """Any closer of the same character and sufficient length closes the fence."""
    shape, body = fence

    (example,) = parse_examples("doc.md", _tested_fence(shape, body))

    expected = "\n".join([*body, "assert value == 1"]) + "\n"
    assert example.code == expected, (
        "the parsed body must equal the dedented fence body"
    )


@given(
    char=FENCE_CHARS,
    opener=st.integers(min_value=4, max_value=6),
    shortfall=st.integers(min_value=1, max_value=3),
    indent=INDENTS,
)
def test_a_shorter_closer_never_ends_the_fence(
    char: str, opener: int, shortfall: int, indent: int
) -> None:
    """A closing run shorter than the opener is content, so the fence stays open."""
    closer = max(3, opener - shortfall)
    if closer >= opener:
        closer = opener - 1
    text = _tested_fence(
        _FenceShape(char=char, opener=opener, closer=closer, indent=indent), []
    )

    with pytest.raises(ExampleGateError, match="unterminated fence"):
        parse_examples("doc.md", text)


@given(char=FENCE_CHARS, opener=OPENER_LENGTHS)
def test_the_other_fence_character_never_ends_the_fence(char: str, opener: int) -> None:
    """A backtick fence is not closed by tildes, nor a tilde fence by backticks."""
    other = "~" if char == "`" else "`"
    text = _tested_fence(
        _FenceShape(char=char, opener=opener, closer=opener, indent=0), []
    )
    text = text.rstrip("\n").rsplit("\n", 1)[0] + f"\n{other * opener}\n"

    with pytest.raises(ExampleGateError, match="unterminated fence"):
        parse_examples("doc.md", text)


@given(prose=st.lists(SAFE_TEXT, max_size=12))
def test_prose_without_fences_yields_no_examples(prose: list[str]) -> None:
    """Documents made only of prose publish nothing and break no rule."""
    assert not parse_examples("doc.md", "\n".join(prose) + "\n"), (
        "prose alone must not produce examples"
    )


@given(
    char=FENCE_CHARS,
    opener=OPENER_LENGTHS,
    indent=INDENTS,
    prose=st.lists(SAFE_TEXT.filter(str.strip), max_size=6),
)
def test_every_unmarked_fence_is_rejected_at_its_line(
    char: str, opener: int, indent: int, prose: list[str]
) -> None:
    """No delimiter geometry lets an unmarked fence escape, and the error names it."""
    pad = " " * indent
    lines = [
        *prose,
        "",
        f"{pad}{char * opener}python",
        f"{pad}print(1)",
        f"{pad}{char * opener}",
    ]
    fence_line = len(prose) + 2

    with pytest.raises(
        ExampleGateError, match=rf"^doc\.md:{fence_line}: unmarked fence$"
    ):
        parse_examples("doc.md", "\n".join(lines) + "\n")


@st.composite
def _offset_closers(draw: st.DrawFn, *, within: bool) -> _FenceShape:
    """Draw a fence whose closer is indented independently of its opener."""
    opener = draw(OPENER_LENGTHS)
    offsets = (
        st.integers(min_value=0, max_value=3)
        if within
        else st.integers(min_value=4, max_value=7)
    )
    return _FenceShape(
        char=draw(FENCE_CHARS),
        opener=opener,
        closer=opener,
        indent=draw(INDENTS),
        closer_offset=draw(offsets),
    )


@given(shape=_offset_closers(within=True))
def test_a_closer_up_to_three_columns_deeper_ends_the_fence(shape: _FenceShape) -> None:
    """CommonMark lets a closer sit up to three columns past its container."""
    (example,) = parse_examples("doc.md", _tested_fence(shape, []))

    assert example.code == "assert value == 1\n", "the closer must end the fence"


@given(shape=_offset_closers(within=False))
def test_a_closer_four_or_more_columns_deeper_is_content(shape: _FenceShape) -> None:
    """A run indented four or more columns past its container is indented code."""
    with pytest.raises(ExampleGateError, match="unterminated fence"):
        parse_examples("doc.md", _tested_fence(shape, []))
