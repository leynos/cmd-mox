"""Parse, validate, and run the examples published in CmdMox's documentation.

The gate follows the model used by the cuprum project: every fenced block in a
published document carries a marker comment that declares how the suite treats
it.

``tested-example``
    A Python fence the suite executes. A fence that defines ``test_*``
    functions runs under pytest with the CmdMox plugin enabled, exactly as a
    reader's suite would run it; any other fence runs as a script. Either way
    it must contain an ``assert`` so a passing run proves an outcome.
``conftest-example``
    A Python fence showing how to enable the plugin. The suite writes it as
    the ``conftest.py`` beside every pytest-style example from the same
    document, so the published set-up instruction is itself exercised.
``fixture-example``
    A JSON fence holding a recording fixture. The suite loads it with
    ``FixtureFile.from_dict`` so the published schema cannot drift from the
    code.
``shell-example``
    A shell fence (an installation command, for example) published for
    copying and never run.
``illustrative-example``
    A fence in any language whose dependencies or side effects make execution
    unsuitable. The document must say why, in a bullet that names it.

An unmarked fence fails the gate, so a new example cannot silently escape
testing.
"""

from __future__ import annotations

import ast
import dataclasses as dc
import os
import re
import subprocess
import sys
import typing as typ
from pathlib import Path

if typ.TYPE_CHECKING:
    import collections.abc as cabc

ROOT = Path(__file__).resolve().parents[2]
DOCUMENTS = (
    "README.md",
    "docs/users-guide.md",
    "docs/v0-3-0-migration-guide.md",
)
MARKER = re.compile(
    r"^\s*<!-- (tested|conftest|fixture|illustrative|shell)-example: "
    r"([a-z0-9-]+) -->\s*$"
)
# Each executed or validated kind accepts exactly one fence language.
LANGUAGES = {
    "tested": "python",
    "conftest": "python",
    "fixture": "json",
    "shell": "shell",
}
# Kinds whose bodies the suite runs, writes, or loads.
CHECKED = frozenset({"tested", "conftest", "fixture"})
ILLUSTRATIVE = "illustrative"
# Both CommonMark fence characters open a block, so neither can hide an
# example from marker validation.
FENCE_DELIMITERS = ("```", "~~~")
# A fence nested in a blockquote, or opened on a list-item line, cannot carry
# a marker beside it, so the gate rejects it rather than letting it pass as
# prose. Fences indented under a list item on their own lines are supported.
NESTED_FENCE_OPENER = re.compile(
    r"^\s*(?:(?:>\s*)|(?:(?:[-*+]|\d+[.)])\s+))+(?:```|~~~)"
)
# Variables that would leak the outer pytest session into a child run.
_INHERITED_PREFIXES = ("PYTEST_", "CMOX_", "CMD_MOX_")
# A child pytest run that collects nothing exits with this status.
_NO_TESTS_COLLECTED = 5


class ExampleGateError(AssertionError):
    """Raised when a published document breaks the example-marking rules."""


def _fail(message: str) -> typ.NoReturn:
    """Raise :class:`ExampleGateError` carrying ``message``.

    Raises
    ------
    ExampleGateError
        Always.
    """
    raise ExampleGateError(message)


def _require(condition: object, message: str) -> None:
    """Fail the gate with ``message`` unless ``condition`` holds."""
    if not condition:
        _fail(message)


@dc.dataclass(frozen=True, slots=True)
class Example:
    """One marked example: its document, name, kind, and fenced body."""

    path: str
    name: str
    kind: str
    code: str

    @property
    def is_pytest_module(self) -> bool:
        """Whether pytest would collect tests from the example's module.

        A module-level ``test_*`` function or a ``Test*`` class makes the
        example a pytest module, so its assertions run inside collected tests
        rather than being skipped by a plain script run.
        """
        return any(_is_collected_test(node) for node in ast.parse(self.code).body)


def _is_collected_test(node: ast.stmt) -> bool:
    """Return whether pytest's default rules collect ``node`` as a test."""
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return node.name.startswith("test_")
    return isinstance(node, ast.ClassDef) and node.name.startswith("Test")


_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def _real_assertions(node: ast.AST) -> cabc.Iterator[ast.Assert]:
    """Yield non-constant ``assert`` statements below ``node``, skipping definitions."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, _DEFINITIONS):
            continue
        if isinstance(child, ast.Assert) and not isinstance(child.test, ast.Constant):
            yield child
        yield from _real_assertions(child)


def _class_opts_out_of_collection(body: list[ast.stmt]) -> bool:
    """Return whether a ``Test*`` class body stops pytest collecting it.

    Returns
    -------
    bool
        Whether the class defines ``__init__`` or ``__new__``, or its final
        top-level ``__test__`` assignment is falsy, matching pytest's rules.
    """
    dunder_test: object = True
    for statement in body:
        match statement:
            case ast.Assign(
                targets=[ast.Name(id="__test__")], value=ast.Constant(value=value)
            ):
                dunder_test = value
            case ast.FunctionDef(name="__init__" | "__new__"):
                return True
            case _:
                pass
    return not dunder_test


def _collected_test_bodies(
    statements: cabc.Iterable[ast.stmt],
) -> cabc.Iterator[ast.AST]:
    """Yield the functions pytest collects from ``statements``.

    This models pytest's default collection rules: ``test_*`` functions and
    the ``test_*`` methods of ``Test*`` classes, including ``Test*`` classes
    nested inside them, except classes that opt out with ``__test__ = False``
    or by defining ``__init__``. Collection customised through configuration
    or plugins is out of scope; the gated documents use the defaults.

    Yields
    ------
    ast.AST
        Each collected test function or method.
    """
    for node in statements:
        match node:
            case ast.ClassDef(name=name, body=body) if name.startswith(
                "Test"
            ) and not _class_opts_out_of_collection(body):
                yield from _collected_test_bodies(body)
            case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name) if (
                name.startswith("test_")
            ):
                yield node
            case _:
                pass


def _has_outcome_assertion(code: str) -> bool:
    """Return whether running ``code`` checks something that can actually fail.

    Only assertions that execute count: module-level statements, and the
    bodies of the tests pytest collects. An ``assert`` on a constant, such as
    ``assert True``, proves nothing, and one inside a helper function, a class
    body, or a nested definition counts only if something runs it, which the
    gate does not try to prove, so it is not accepted as the outcome check.

    Returns
    -------
    bool
        Whether the code executes at least one non-constant ``assert``.
    """
    tree = ast.parse(code)
    scopes: list[ast.AST] = [tree, *_collected_test_bodies(tree.body)]
    return any(next(_real_assertions(scope), None) is not None for scope in scopes)


def _dedent_body(lines: list[str], indent: str) -> str:
    """Return fenced lines with up to the fence's indentation removed."""
    width = len(indent)
    dedented = (line[min(width, len(line) - len(line.lstrip(" "))) :] for line in lines)
    return "\n".join(dedented) + "\n"


def _opening_delimiter(opening: str) -> str:
    """Return the full backtick or tilde run that opens a fence."""
    marker = opening[0]
    return marker * (len(opening) - len(opening.lstrip(marker)))


def _indent_columns(line: str) -> int:
    """Return the width of ``line``'s leading whitespace in CommonMark columns."""
    columns = 0
    for char in line:
        match char:
            case " ":
                columns += 1
            case "\t":
                columns += 4 - columns % 4
            case _:
                break
    return columns


def _is_closing_fence(line: str, delimiter: str, indent: str) -> bool:
    """Return whether ``line`` closes a fence opened by ``delimiter``.

    CommonMark lets a closer use a longer run than the opener, and indent it
    by at most three columns from its container's content column; anything
    deeper is indented code and therefore example content. The gate does not
    parse list containers, so it allows ``max(3, opener indentation)``
    columns. At the top level that is CommonMark's rule exactly; inside a list
    item it accepts a closer aligned with its opener, and a closer deeper than
    the opener is treated as content, so the fence fails as unterminated rather
    than ending early.

    Returns
    -------
    bool
        Whether ``line`` terminates the fence.
    """
    stripped = line.strip()
    if len(stripped) < len(delimiter) or set(stripped) != {delimiter[0]}:
        return False
    return _indent_columns(line) <= max(3, _indent_columns(indent))


def _check_opening(path: str, number: int, opening: str, kind: str) -> str:
    """Validate a fence's opening line for ``kind``.

    Returns
    -------
    str
        The backtick or tilde run that opened the fence.
    """
    delimiter = _opening_delimiter(opening)
    if kind == ILLUSTRATIVE:
        _require(
            opening[len(delimiter) :].strip(),
            f"{path}:{number}: illustrative fence must declare a language",
        )
    else:
        _require(
            opening == f"{delimiter}{LANGUAGES[kind]}",
            f"{path}:{number}: expected {LANGUAGES[kind]} fence for {kind} example",
        )
    return delimiter


def _consume_fence(
    path: str, lines: list[str], index: int, marker: tuple[str, str]
) -> tuple[int, Example | None]:
    """Validate the marked fence opening at ``index`` and consume it.

    Returns
    -------
    tuple[int, Example | None]
        The index of the first line after the closing fence, and the example
        the suite must check, if the fence holds one.
    """
    kind, name = marker
    raw_opening = lines[index]
    indent = raw_opening[: len(raw_opening) - len(raw_opening.lstrip())]
    delimiter = _check_opening(path, index + 1, raw_opening.strip(), kind)
    start = index + 1
    end = next(
        (
            number
            for number in range(start, len(lines))
            if _is_closing_fence(lines[number], delimiter, indent)
        ),
        None,
    )
    if end is None:
        _fail(f"{path}:{start}: unterminated fence")
    if kind not in CHECKED:
        return end + 1, None
    code = _dedent_body(lines[start:end], indent)
    if kind == "tested":
        _require(
            _has_outcome_assertion(code),
            f"{path}:{start}: example has no outcome check",
        )
    return end + 1, Example(path=path, name=name, kind=kind, code=code)


def _names_example(prose: str, name: str) -> bool:
    """Return whether ``prose`` mentions ``name`` as a whole token."""
    return re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", prose) is not None


def _exclusion_bullets(prose: str) -> list[str]:
    """Return each Markdown bullet, with wrapped continuation lines joined."""
    bullets: list[str] = []
    current: list[str] = []
    for line in prose.splitlines():
        stripped = line.strip()
        if stripped.startswith(("- ", "* ")):
            if current:
                bullets.append(" ".join(current))
            current = [stripped]
        elif current and line.startswith((" ", "\t")):
            current.append(stripped)
        elif current:
            bullets.append(" ".join(current))
            current = []
    if current:
        bullets.append(" ".join(current))
    return bullets


def _exclusion_reason(bullet: str, name: str) -> str:
    """Return a bullet's text without its code spans or the example name."""
    text = re.sub(r"`[^`]*`", "", bullet[2:])
    return re.sub(rf"(?<![\w-]){re.escape(name)}(?![\w-])", "", text)


def _states_exclusion(prose: str, name: str) -> bool:
    """Return whether a bullet names ``name`` and says why it is excluded."""
    return any(
        _names_example(bullet, name)
        and re.search(r"[A-Za-z]{3,}", _exclusion_reason(bullet, name))
        for bullet in _exclusion_bullets(prose)
    )


@dc.dataclass(slots=True)
class _DocumentScan:
    """Walk one document's lines, pairing each marker with the fence below it."""

    path: str
    lines: list[str]
    examples: list[Example] = dc.field(default_factory=list)
    prose: list[str] = dc.field(default_factory=list)
    illustrative: list[tuple[str, int]] = dc.field(default_factory=list)
    marker_names: list[str] = dc.field(default_factory=list)
    pending: tuple[str, str] | None = None

    def step(self, index: int) -> int:
        """Handle the line at ``index`` and return the next index to read."""
        line = self.lines[index]
        marker = MARKER.fullmatch(line)
        if marker is not None:
            self._record_marker(index, marker)
            return index + 1
        if line.lstrip().startswith(FENCE_DELIMITERS):
            return self._consume_marked_fence(index)
        _require(
            NESTED_FENCE_OPENER.match(line) is None,
            f"{self.path}:{index + 1}: fences inside blockquotes or opening on a "
            "list-item line are not supported",
        )
        self._record_prose(index, line)
        return index + 1

    def _record_marker(self, index: int, marker: re.Match[str]) -> None:
        """Remember a marker until the fence it declares arrives."""
        _require(
            self.pending is None, f"{self.path}:{index + 1}: marker without a fence"
        )
        self.pending = (marker.group(1), marker.group(2))
        self.marker_names.append(self.pending[1])
        if self.pending[0] == ILLUSTRATIVE:
            self.illustrative.append((self.pending[1], index + 1))

    def _consume_marked_fence(self, index: int) -> int:
        """Consume the fence at ``index`` under its pending marker."""
        if self.pending is None:
            _fail(f"{self.path}:{index + 1}: unmarked fence")
        next_index, found = _consume_fence(self.path, self.lines, index, self.pending)
        if found is not None:
            self.examples.append(found)
        self.pending = None
        return next_index

    def _record_prose(self, index: int, line: str) -> None:
        """Keep prose for exclusion reasons; only blank lines may follow a marker."""
        _require(
            self.pending is None or not line,
            f"{self.path}:{index + 1}: marker is not beside a fence",
        )
        self.prose.append(line)

    def finish(self) -> list[Example]:
        """Check the end-of-document rules and return the examples found."""
        _require(self.pending is None, f"{self.path}: marker without a fence")
        prose_text = "\n".join(self.prose)
        for name, line_number in self.illustrative:
            _require(
                _states_exclusion(prose_text, name),
                f"{self.path}:{line_number}: illustrative example {name!r} has no "
                "documented exclusion reason",
            )
        return self.examples


def _scan_document(path: str, text: str) -> _DocumentScan:
    """Scan ``text`` completely, raising on the first rule it breaks."""
    scan = _DocumentScan(path=path, lines=text.splitlines())
    index = 0
    while index < len(scan.lines):
        index = scan.step(index)
    scan.finish()
    return scan


def parse_examples(path: str, text: str) -> list[Example]:
    """Return a document's checked examples, rejecting uncovered fences.

    Parameters
    ----------
    path : str
        Document path used in diagnostics.
    text : str
        Markdown source of the document.

    Returns
    -------
    list[Example]
        The tested, conftest, and fixture examples, in document order.
    """
    return _scan_document(path, text).examples


def documented_examples(
    documents: cabc.Iterable[str] = DOCUMENTS, *, root: Path = ROOT
) -> list[Example]:
    """Load every checked example across the published documents.

    Every marker name must be unique across the set, including the names of
    shell and illustrative fences that are never run, so a reader can refer
    to any published example by name.

    Parameters
    ----------
    documents : cabc.Iterable[str]
        Paths of the gated documents, relative to ``root``.
    root : Path
        Directory the document paths are resolved against.

    Returns
    -------
    list[Example]
        Checked examples from every document, in document order.
    """
    examples: list[Example] = []
    names: list[str] = []
    for path in documents:
        scan = _scan_document(path, (root / path).read_text(encoding="utf-8"))
        examples.extend(scan.examples)
        names.extend(scan.marker_names)
    duplicates = sorted({name for name in names if names.count(name) > 1})
    _require(not duplicates, f"duplicate examples: {duplicates}")
    return examples


def conftest_for(path: str, examples: cabc.Sequence[Example]) -> str:
    """Return the ``conftest.py`` a pytest-style example from ``path`` uses.

    A document that publishes its own set-up instruction is tested against
    it; one that does not inherits the README's, which every reader meets
    first.

    Returns
    -------
    str
        The body of the governing ``conftest-example``.

    Raises
    ------
    ExampleGateError
        If no document in the chain publishes a ``conftest-example``.
    """
    candidates = [example for example in examples if example.kind == "conftest"]
    for source in (path, "README.md"):
        found = [example.code for example in candidates if example.path == source]
        if found:
            _require(len(found) == 1, f"{source}: more than one conftest example")
            return found[0]
    msg = f"{path}: no conftest example governs its pytest examples"
    raise ExampleGateError(msg)


def _child_environment() -> dict[str, str]:
    """Return a clean environment that can import this checkout's ``cmd_mox``."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(_INHERITED_PREFIXES)
    }
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        str(ROOT) if not existing else os.pathsep.join((str(ROOT), existing))
    )
    return env


def _write_mutmut_child_config(workdir: Path) -> None:
    """Give a child run the mutmut configuration a mutated import needs.

    Mutmut rewrites every mutated module to import its trampoline runtime at
    module scope, and that runtime reads mutmut's configuration from the
    working directory. A child that imports the checkout from a temporary
    directory therefore fails before the example runs unless the directory
    names the source path. The child keeps ``MUTANT_UNDER_TEST`` so the
    example observes the active mutant; without this file it cannot import
    the package at all.
    """
    if "MUTANT_UNDER_TEST" not in os.environ:
        return
    # ConfigParser applies basic interpolation to values, so a checkout path
    # containing a percent sign must escape it to survive the read.
    source_path = str(ROOT / "cmd_mox").replace("%", "%%")
    (workdir / "setup.cfg").write_text(
        f"[mutmut]\nsource_paths = {source_path}\n",
        encoding="utf-8",
    )


def run_example(
    example: Example, workdir: Path, conftest: str
) -> subprocess.CompletedProcess[str]:
    """Run a tested example in a fresh interpreter rooted at ``workdir``.

    Parameters
    ----------
    example : Example
        A ``tested`` example.
    workdir : Path
        Empty directory that becomes the example's working directory.
    conftest : str
        Published ``conftest.py`` body that enables the plugin for a
        pytest-style example.

    Returns
    -------
    subprocess.CompletedProcess[str]
        The finished child process, with its output captured.
    """
    module = workdir / f"test_{example.name.replace('-', '_')}.py"
    module.write_text(example.code, encoding="utf-8")
    _write_mutmut_child_config(workdir)
    if example.is_pytest_module:
        (workdir / "conftest.py").write_text(conftest, encoding="utf-8")
        command = [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-q",
            module.name,
        ]
    else:
        command = [sys.executable, module.name]
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed interpreter and generated file
        command,
        cwd=workdir,
        env=_child_environment(),
        # A shim reads open stdin to EOF, so an inherited pipe would stall it.
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def describe_failure(example: Example, result: subprocess.CompletedProcess[str]) -> str:
    """Return a diagnostic naming the example and the child's output."""
    detail = (
        "no tests were collected"
        if result.returncode == _NO_TESTS_COLLECTED
        else f"exit status {result.returncode}"
    )
    return (
        f"{example.path}: example {example.name!r} failed ({detail})\n"
        f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
    )
