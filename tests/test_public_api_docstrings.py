"""Contract tests for the public lifecycle API docstrings.

``AGENTS.md`` requires comprehensive NumPy-style docstrings with examples for
public APIs. These tests parse the source, so a missing ``Raises`` entry or a
missing class section fails with the exact file, class, and method instead of
relying on a reviewer to notice.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

RAISES_CONTRACTS = [
    pytest.param(
        "cmd_mox/controller.py",
        "CmdMox",
        "verify",
        (
            "ExpectationConfigurationError",
            "LifecycleError",
            "MissingEnvironmentError",
            "OSError",
            "RuntimeError",
            "UnexpectedCommandError",
            "UnfulfilledExpectationError",
            "ValueError",
            "VerificationError",
        ),
        id="CmdMox.verify",
    ),
    pytest.param(
        "cmd_mox/controller.py",
        "CmdMox",
        "replay",
        ("LifecycleError", "MissingEnvironmentError", "OSError", "ValueError"),
        id="CmdMox.replay",
    ),
    pytest.param(
        "cmd_mox/controller.py",
        "CmdMox",
        "register_command",
        ("FileExistsError", "OSError", "ValueError"),
        id="CmdMox.register_command",
    ),
    pytest.param(
        "cmd_mox/controller.py",
        "CmdMox",
        "stub",
        ("FileExistsError", "OSError", "ValueError"),
        id="CmdMox.stub",
    ),
    pytest.param(
        "cmd_mox/controller.py",
        "CmdMox",
        "mock",
        ("FileExistsError", "OSError", "ValueError"),
        id="CmdMox.mock",
    ),
    pytest.param(
        "cmd_mox/controller.py",
        "CmdMox",
        "spy",
        ("FileExistsError", "OSError", "ValueError"),
        id="CmdMox.spy",
    ),
]

CLASS_SECTIONS = [
    pytest.param(
        "cmd_mox/controller.py",
        "CmdMox",
        ("Attributes", "Examples"),
        id="CmdMox",
    ),
    pytest.param(
        "cmd_mox/test_doubles.py",
        "CommandDouble",
        ("Attributes", "Examples"),
        id="CommandDouble",
    ),
    pytest.param(
        "cmd_mox/expectations.py",
        "Expectation",
        ("Attributes", "Examples"),
        id="Expectation",
    ),
]


def _module(path: str) -> ast.Module:
    """Parse *path* relative to the repository root."""
    return ast.parse((ROOT / path).read_text(encoding="utf-8"), filename=path)


def _class_node(tree: ast.Module, class_name: str, path: str) -> ast.ClassDef:
    """Return the module-level class named *class_name*."""
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return node
    msg = f"{path}: no module-level class {class_name!r}"
    raise AssertionError(msg)


def _method_node(
    class_node: ast.ClassDef, method_name: str, path: str
) -> ast.FunctionDef | ast.AsyncFunctionDef:
    """Return the method named *method_name* on *class_node*."""
    for node in class_node.body:
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == method_name
        ):
            return node
    msg = f"{path}: class {class_node.name!r} has no method {method_name!r}"
    raise AssertionError(msg)


def _docstring(
    node: ast.AsyncFunctionDef | ast.FunctionDef | ast.ClassDef | ast.Module,
    location: str,
) -> str:
    """Return *node*'s docstring, failing when it has none."""
    docstring = ast.get_docstring(node)
    assert docstring is not None, f"{location} has no docstring"
    return docstring


def _is_heading(lines: list[str], index: int) -> bool:
    """Return whether ``lines[index]`` starts a NumPy section."""
    return (
        index + 1 < len(lines)
        and bool(lines[index])
        and not lines[index][0].isspace()
        and len(lines[index + 1].strip()) >= 3
        and set(lines[index + 1].strip()) == {"-"}
    )


def _find_section_start(lines: list[str], title: str) -> int | None:
    """Return the index of the NumPy *title* heading, if present."""
    for index in range(len(lines) - 1):
        if lines[index].strip() == title and _is_heading(lines, index):
            return index
    return None


def _section_body(lines: list[str], start: int) -> list[str]:
    """Return the lines between *start* and the next NumPy heading."""
    body: list[str] = []
    for candidate in range(start + 2, len(lines)):
        if _is_heading(lines, candidate):
            break
        body.append(lines[candidate])
    return body


def _section(docstring: str, title: str, location: str) -> str:
    """Return the body of the NumPy *title* section."""
    lines = docstring.splitlines()
    start = _find_section_start(lines, title)
    if start is None:
        msg = f"{location} has no NumPy {title!r} section"
        raise AssertionError(msg)
    return "\n".join(_section_body(lines, start))


def _documented_exceptions(section: str) -> set[str]:
    """Return the exception names listed in a NumPy Raises body."""
    return {
        line.strip() for line in section.splitlines() if line and not line[0].isspace()
    }


@pytest.mark.parametrize(
    ("path", "class_name", "method_name", "required"), RAISES_CONTRACTS
)
def test_lifecycle_methods_document_caller_visible_exceptions(
    path: str,
    class_name: str,
    method_name: str,
    required: tuple[str, ...],
) -> None:
    """Every required exception appears in the method's Raises section."""
    class_node = _class_node(_module(path), class_name, path)
    method = _method_node(class_node, method_name, path)
    location = f"{path}:{class_name}.{method_name}"
    documented = _documented_exceptions(
        _section(_docstring(method, location), "Raises", location)
    )

    missing = sorted(set(required) - documented)
    assert not missing, (
        f"{location} Raises section is missing {missing}; "
        f"documented entries: {sorted(documented)}"
    )


@pytest.mark.parametrize(("path", "class_name", "sections"), CLASS_SECTIONS)
def test_public_classes_document_attributes_and_examples(
    path: str, class_name: str, sections: tuple[str, ...]
) -> None:
    """The lifecycle classes carry the required NumPy sections."""
    class_node = _class_node(_module(path), class_name, path)
    location = f"{path}:{class_name}"
    docstring = _docstring(class_node, location)

    for title in sections:
        body = _section(docstring, title, location)
        assert body.strip(), f"{location} has an empty {title!r} section"


def test_unfulfilled_expectation_error_describes_the_real_contract() -> None:
    """The error class describes ordered and counted shortages, not stubs."""
    path = "cmd_mox/errors.py"
    class_node = _class_node(_module(path), "UnfulfilledExpectationError", path)
    docstring = _docstring(class_node, f"{path}:UnfulfilledExpectationError")

    normalised = " ".join(docstring.split())
    assert "A stub or expectation was not called during replay." not in docstring, (
        "the obsolete stub-verification claim must be removed"
    )
    assert "ordered sequence" in normalised, (
        "the docstring must describe ordered-sequence shortages"
    )
    assert "required count" in normalised, (
        "the docstring must describe required-count shortages"
    )
