"""Execute the examples published in CmdMox's user-facing documents.

The executed examples are the behavioural contract: a reader who copies one
into a project should see the same outcome. The parser cases below pin the
rules that stop a new example from escaping that contract unnoticed.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import typing as typ

import pytest

from cmd_mox.record import FixtureFile
from tests.helpers.documentation_examples import (
    DOCUMENTS,
    ROOT,
    ExampleGateError,
    _child_environment,
    conftest_for,
    describe_failure,
    documented_examples,
    parse_examples,
    run_example,
)

if typ.TYPE_CHECKING:
    from pathlib import Path

    from tests.helpers.documentation_examples import Example

# The published examples import ``cmd_mox`` in a child interpreter rooted at a
# temporary directory. Under mutation that import loads mutmut's trampolines,
# which read the project configuration from the child's working directory and
# fail without it. Skip only the contracts that spawn that child; the parser
# and in-process fixture tests stay attributable to mutants.
_CHILD_INTERPRETER_SKIP = pytest.mark.skipif(
    bool(os.environ.get("MUTANT_UNDER_TEST")),
    reason="mutated cmd_mox cannot be imported by the example child",
)

EXAMPLES = documented_examples()
TESTED = [example for example in EXAMPLES if example.kind == "tested"]
FIXTURES = [example for example in EXAMPLES if example.kind == "fixture"]


@_CHILD_INTERPRETER_SKIP
@pytest.mark.parametrize("example", TESTED, ids=[example.name for example in TESTED])
def test_published_example_behaves_as_documented(
    example: Example, tmp_path: Path
) -> None:
    """Run one published example and require its outcome checks to pass."""
    result = run_example(example, tmp_path, conftest_for(example.path, EXAMPLES))
    assert result.returncode == 0, describe_failure(example, result)


@pytest.mark.parametrize(
    "example", FIXTURES, ids=[example.name for example in FIXTURES]
)
def test_published_fixture_loads(example: Example) -> None:
    """A published recording fixture loads through the current schema."""
    fixture = FixtureFile.from_dict(json.loads(example.code))
    assert fixture.recordings, f"{example.name}: fixture has no recordings"


@pytest.mark.parametrize("path", DOCUMENTS)
def test_every_published_document_exists(path: str) -> None:
    """Each gated document is present, so the gate cannot pass vacuously."""
    assert (ROOT / path).is_file(), f"{path} is registered but missing"


def _require_runnable_quick_start(example: Example) -> None:
    """Fail unless ``example`` is executed as a collected pytest test."""
    assert example.kind == "tested", (
        f"{example.name} must be a tested-example so the suite executes it"
    )
    has_conventional_test = any(
        isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
        for node in ast.parse(example.code).body
    )
    assert has_conventional_test, f"{example.name} must stay a pytest test"


def _gate_quick_start(text: str) -> None:
    """Parse ``text`` as the README and apply the quick-start requirement."""
    (example,) = parse_examples("README.md", text)
    _require_runnable_quick_start(example)


def test_readme_quick_start_is_gated() -> None:
    """The README's first example is executed as a pytest test."""
    readme = {
        example.name: example for example in EXAMPLES if example.path == "README.md"
    }
    assert "readme-quick-start" in readme, "README quick start is not gated"
    _require_runnable_quick_start(readme["readme-quick-start"])


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(
            "<!-- tested-example: readme-quick-start -->\n```python\n"
            "def check_latest_tag(cmd_mox):\n    assert tag == 'v1'\n```\n",
            id="test-function-renamed",
        ),
        pytest.param(
            "<!-- conftest-example: readme-quick-start -->\n```python\n"
            "def test_latest_tag(cmd_mox):\n    assert tag == 'v1'\n```\n",
            id="wrong-marker-kind",
        ),
    ],
)
def test_quick_start_gate_rejects_unrunnable_shapes(text: str) -> None:
    """A renamed test or a non-tested marker would let the quick start go unrun.

    A renamed test is caught by the parser, because its assertion would never
    run; a different marker kind is caught by the quick-start check.
    """
    with pytest.raises(
        AssertionError, match=r"readme-quick-start must|example has no outcome check"
    ):
        _gate_quick_start(text)


def test_readme_publishes_the_plugin_set_up() -> None:
    """The README's ``conftest.py`` instruction is what enables the plugin."""
    conftest = conftest_for("README.md", EXAMPLES)
    assert "cmd_mox.pytest_plugin" in conftest, "README conftest must enable it"


def test_a_document_without_set_up_inherits_the_readme_conftest() -> None:
    """A guide that omits ``conftest.py`` is tested with the README's."""
    readme = parse_examples(
        "README.md", "<!-- conftest-example: setup -->\n```python\nX = 1\n```\n"
    )
    assert conftest_for("docs/other.md", readme) == "X = 1\n", (
        "a document without its own conftest must inherit the README's"
    )


def test_shell_examples_are_published_but_not_executed() -> None:
    """A marked shell fence is accepted without joining the executed set."""
    text = "<!-- shell-example: install -->\n\n```shell\npip install cmd-mox\n```\n"
    assert not parse_examples("doc.md", text), "shell example was queued to run"


def test_fixture_examples_are_returned_for_loading() -> None:
    """A marked JSON fence is returned with its kind so the suite loads it."""
    text = '<!-- fixture-example: data -->\n```json\n{"a": 1}\n```\n'
    (example,) = parse_examples("doc.md", text)
    assert (example.kind, example.code) == ("fixture", '{"a": 1}\n'), (
        "fixture example must keep its kind and exact body"
    )


def test_illustrative_examples_are_published_but_not_executed() -> None:
    """An illustrative fence in any language is accepted without being run."""
    text = (
        "- `plumbum`: needs a package CmdMox does not depend on.\n"
        "<!-- illustrative-example: plumbum -->\n"
        "```python\nfrom plumbum import local\n```\n"
    )
    assert not parse_examples("doc.md", text), "illustrative example was queued"


def test_a_wrapped_bullet_states_its_reason() -> None:
    """A reason that wraps onto continuation lines still justifies exclusion."""
    text = (
        "- `build`:\n"
        "  needs a prepared runner and a checkout.\n"
        "<!-- illustrative-example: build -->\n"
        "```yaml\n- name: Build\n```\n"
    )
    assert not parse_examples("doc.md", text), "wrapped reason was not accepted"


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(
            "<!-- illustrative-example: unexplained -->\n```yaml\n- name: Build\n```\n",
            id="no-prose",
        ),
        pytest.param(
            "Building happens elsewhere.\n"
            "<!-- illustrative-example: build -->\n"
            "```yaml\n- name: Build\n```\n",
            id="name-only-inside-a-longer-word",
        ),
        pytest.param(
            "- `build`:\n<!-- illustrative-example: build -->\n"
            "```yaml\n- name: Build\n```\n",
            id="bullet-names-the-example-without-a-reason",
        ),
        pytest.param(
            "The build example needs a prepared runner.\n"
            "<!-- illustrative-example: build -->\n"
            "```yaml\n- name: Build\n```\n",
            id="reason-away-from-a-bullet",
        ),
    ],
)
def test_illustrative_examples_require_a_documented_reason(text: str) -> None:
    """An exclusion the document's prose does not name fails the gate."""
    with pytest.raises(AssertionError, match="has no documented exclusion reason"):
        parse_examples("doc.md", text)


def test_indented_markers_and_fences_are_recognized() -> None:
    """A tested fence nested in a list item keeps its Python, dedented."""
    text = (
        "  <!-- tested-example: nested -->\n"
        "  ```python\n"
        "  value = 1\n"
        "  assert value == 1\n"
        "  ```\n"
    )
    (example,) = parse_examples("doc.md", text)
    assert example.code == "value = 1\nassert value == 1\n", (
        "an indented tested example must be dedented into valid Python"
    )


def test_a_longer_fence_needs_an_equally_long_closer() -> None:
    """A four-backtick fence is not closed by a three-backtick line inside it."""
    text = (
        "- `workflow`: needs a prepared runner.\n"
        "<!-- illustrative-example: workflow -->\n"
        "````yaml\n"
        "```\n"
        "````\n"
    )
    assert not parse_examples("doc.md", text), "the inner fence closed the example"


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        pytest.param("def test_x():\n    assert x == 1\n", True, id="pytest-function"),
        pytest.param(
            "class TestThing:\n    def test_x(self):\n        assert x == 1\n",
            True,
            id="pytest-class",
        ),
        pytest.param("assert x == 1\n", False, id="script"),
        pytest.param(
            "def helper():\n    def test_inner():\n        pass\nassert x == 1\n",
            False,
            id="nested-test-name-is-not-collected",
        ),
    ],
)
def test_pytest_modules_are_detected_by_top_level_tests(
    code: str, *, expected: bool
) -> None:
    """Only module-level ``test_*`` functions route an example through pytest."""
    (example,) = parse_examples(
        "doc.md", f"<!-- tested-example: probe -->\n```python\n{code}```\n"
    )
    assert example.is_pytest_module is expected, "pytest detection is wrong"


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("```shell\npip install cmd-mox\n```\n", id="unmarked-fence"),
        pytest.param("~~~python\nassert True\n~~~\n", id="unmarked-tilde-fence"),
        pytest.param(
            "<!-- shell-example: sneaky -->\n```python\nprint(1)\n```\n",
            id="python-behind-shell-marker",
        ),
        pytest.param(
            "<!-- tested-example: wrong -->\n```shell\nls\n```\n",
            id="shell-behind-tested-marker",
        ),
        pytest.param(
            "<!-- fixture-example: wrong -->\n```python\nassert 1\n```\n",
            id="python-behind-fixture-marker",
        ),
    ],
)
def test_misdeclared_fences_are_rejected(text: str) -> None:
    """Every fence needs a marker whose kind matches its language."""
    with pytest.raises(AssertionError):
        parse_examples("doc.md", text)


@pytest.mark.parametrize(
    ("text", "diagnostic"),
    [
        pytest.param(
            "<!-- tested-example: gap -->\nProse.\n```python\nassert 1\n```\n",
            "doc.md:2: marker is not beside a fence",
            id="marker-separated-by-text",
        ),
        pytest.param(
            "Intro.\n<!-- tested-example: orphan -->\n",
            "doc.md: marker without a fence",
            id="marker-without-fence",
        ),
        pytest.param(
            "<!-- tested-example: open -->\n```python\nassert 1\n",
            "doc.md:2: unterminated fence",
            id="unterminated-fence",
        ),
        pytest.param(
            "<!-- tested-example: quiet -->\n```python\nprint(1)\n```\n",
            "doc.md:2: example has no outcome check",
            id="no-outcome-check",
        ),
        pytest.param(
            (
                "<!-- tested-example: fake -->\n"
                '```python\n# assert x\ns = "assert y"\n```\n'
            ),
            "doc.md:2: example has no outcome check",
            id="assert-only-in-comment-or-string",
        ),
    ],
)
def test_malformed_examples_report_their_location(text: str, diagnostic: str) -> None:
    """Placement and outcome errors name the document and the offending line."""
    with pytest.raises(AssertionError, match=re.escape(diagnostic)):
        parse_examples("doc.md", text)


def _tested(name: str, code: str) -> Example:
    """Return the single tested example parsed from ``code``."""
    (example,) = parse_examples(
        "doc.md", f"<!-- tested-example: {name} -->\n```python\n{code}```\n"
    )
    return example


def test_constant_assertions_are_not_outcome_checks() -> None:
    """``assert True`` proves nothing, so it cannot satisfy the gate."""
    with pytest.raises(ExampleGateError, match="example has no outcome check"):
        parse_examples(
            "doc.md", "<!-- tested-example: trivial -->\n```python\nassert True\n```\n"
        )


@_CHILD_INTERPRETER_SKIP
def test_an_assertion_in_an_uncalled_function_is_not_an_outcome_check(
    tmp_path: Path,
) -> None:
    """A script that only defines a function never runs the function's assert."""
    text = (
        "<!-- tested-example: uncalled -->\n```python\n"
        "def check():\n    assert 1 == 2\n```\n"
    )
    (example,) = parse_examples("doc.md", text)
    result = run_example(example, tmp_path, conftest_for("README.md", EXAMPLES))
    assert result.returncode != 0, describe_failure(example, result)
    assert "no tests were collected" in describe_failure(example, result), (
        "the uncalled function must not count as a collected test"
    )


@pytest.mark.parametrize(
    "code",
    [
        pytest.param(
            "class TestOuter:\n    class TestInner:\n        def test_value(self):\n"
            "            assert 1 + 1 == 2\n",
            id="nested-test-class",
        ),
        pytest.param(
            "class TestThing:\n    def test_value(self):\n        assert 1 + 1 == 2\n",
            id="test-class",
        ),
    ],
)
def test_assertions_in_collected_test_methods_count(code: str) -> None:
    """Asserts in Test* classes run, nested ones included: pytest collects them."""
    (example,) = parse_examples(
        "doc.md", f"<!-- tested-example: collected -->\n```python\n{code}```\n"
    )
    assert example.is_pytest_module, "the example must run under pytest"


@pytest.mark.parametrize(
    "opt_out",
    [
        pytest.param("__test__ = False", id="dunder-test-false"),
        pytest.param("def __init__(self):\n            pass", id="defines-init"),
        pytest.param(
            "__test__ = True\n        __test__ = False", id="finally-disabled"
        ),
        pytest.param("__test__ = False\n        __test__ = 0", id="finally-falsy"),
        pytest.param(
            "__test__ = False\n        __test__ = True\n\n"
            "        def __new__(cls):\n            return super().__new__(cls)",
            id="defines-new",
        ),
    ],
)
@_CHILD_INTERPRETER_SKIP
def test_assertions_in_an_uncollected_test_class_do_not_count(
    opt_out: str, tmp_path: Path
) -> None:
    """A Test* class that opts out of collection never runs its asserts."""
    text = (
        "<!-- tested-example: optout -->\n```python\n"
        "def test_smoke():\n    pass\n\n\n"
        "class TestOuter:\n    class TestInner:\n"
        f"        {opt_out}\n\n"
        "        def test_value(self):\n            assert 1 == 2\n```\n"
    )
    _assert_example_has_no_executed_assertions(text, tmp_path)


def test_a_re_enabled_test_class_counts() -> None:
    """The final ``__test__`` assignment decides collection, as in pytest."""
    text = (
        "<!-- tested-example: reenabled -->\n```python\n"
        "class TestOuter:\n    class TestInner:\n"
        "        __test__ = False\n        __test__ = True\n\n"
        "        def test_value(self):\n            assert 1 + 1 == 2\n```\n"
    )
    (example,) = parse_examples("doc.md", text)
    assert example.is_pytest_module, "a re-enabled class must still count"


@_CHILD_INTERPRETER_SKIP
def test_assertions_in_a_non_test_class_do_not_count(tmp_path: Path) -> None:
    """A class without the Test prefix is never collected, so its asserts never run."""
    text = (
        "<!-- tested-example: helperclass -->\n```python\n"
        "class Helper:\n    def test_value(self):\n        assert 1 + 1 == 2\n\n\n"
        "def test_example():\n    pass\n```\n"
    )
    _assert_example_has_no_executed_assertions(text, tmp_path)


@_CHILD_INTERPRETER_SKIP
def test_an_assertion_in_an_uncalled_pytest_helper_is_not_an_outcome_check(
    tmp_path: Path,
) -> None:
    """A collected test that asserts nothing cannot borrow a helper's assert."""
    text = (
        "<!-- tested-example: helper -->\n```python\n"
        "def helper():\n    assert 1 == 2\n\n\ndef test_example():\n    pass\n```\n"
    )
    _assert_example_has_no_executed_assertions(text, tmp_path)


def _assert_example_has_no_executed_assertions(text: str, tmp_path: Path) -> None:
    """Require a pytest example to fail when its apparent check never runs."""
    (example,) = parse_examples("doc.md", text)
    result = run_example(example, tmp_path, conftest_for("README.md", EXAMPLES))
    assert result.returncode != 0, describe_failure(example, result)
    assert "no executed assertions" in describe_failure(example, result), (
        "the example must fail for missing runtime assertion evidence"
    )


@_CHILD_INTERPRETER_SKIP
@pytest.mark.parametrize(
    ("code", "pytest_ini"),
    [
        pytest.param(
            "import pytest\n\n@pytest.mark.skip\ndef test_hidden():\n"
            "    assert 1 == 1\n\ndef test_smoke():\n    pass\n",
            "",
            id="skipped-assertion",
        ),
        pytest.param(
            "class TestHidden:\n    __test__ = False\n"
            "    def test_value(self):\n        assert 1 == 1\n"
            "\ndef test_smoke():\n    pass\n",
            "",
            id="class-opt-out",
        ),
        pytest.param(
            "class TestHidden:\n    def test_value(self):\n"
            "        assert 1 == 1\n\ndef test_smoke():\n    pass\n",
            "[pytest]\npython_classes = Spec*\n",
            id="custom-python-classes",
        ),
    ],
)
def test_pytest_example_requires_an_executed_assertion(
    code: str, pytest_ini: str, tmp_path: Path
) -> None:
    """A collected test without an assertion cannot borrow an unrun check."""
    if pytest_ini:
        (tmp_path / "pytest.ini").write_text(pytest_ini, encoding="utf-8")
    text = f"<!-- tested-example: unobserved -->\n```python\n{code}```\n"
    _assert_example_has_no_executed_assertions(text, tmp_path)


@_CHILD_INTERPRETER_SKIP
def test_pytest_example_with_custom_collection_names_runs(tmp_path: Path) -> None:
    """Custom class and function patterns can collect a real outcome check."""
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\npython_classes = Spec*\npython_functions = check_*\n",
        encoding="utf-8",
    )
    example = _tested(
        "custom-collection",
        "class SpecThing:\n    def check_value(self):\n        assert 2 + 2 == 4\n",
    )
    result = run_example(example, tmp_path, conftest_for("README.md", EXAMPLES))
    assert result.returncode == 0, describe_failure(example, result)


@pytest.mark.parametrize(
    "marker", ["- ", "* ", "1. ", "2) ", "- > ", "> - ", "1. > > "]
)
def test_fences_opening_on_a_list_item_line_are_rejected(marker: str) -> None:
    """An unterminated fence on a list-item line must not pass as prose."""
    text = f"Intro.\n\n{marker}```python\n  assert False\n"
    with pytest.raises(ExampleGateError, match="opening on a list-item line"):
        parse_examples("doc.md", text)


def test_fences_inside_blockquotes_are_rejected() -> None:
    """A quoted fence cannot carry a marker, so it must not pass as prose."""
    text = "> Quoted example:\n>\n> ```python\n> print(1)\n> ```\n"
    with pytest.raises(ExampleGateError, match="fences inside blockquotes"):
        parse_examples("doc.md", text)


def test_illustrative_fences_must_declare_a_language() -> None:
    """An excluded fence still states what language it shows."""
    text = (
        "- `bare`: needs a prepared runner.\n"
        "<!-- illustrative-example: bare -->\n```\nsomething\n```\n"
    )
    with pytest.raises(ExampleGateError, match="must declare a language"):
        parse_examples("doc.md", text)


def test_a_tab_indented_fence_line_stays_inside_the_example() -> None:
    """A tab advances to column four, beyond a closer's allowed indentation."""
    code = 'text = """\n\t```\n"""\nassert "```" in text\n'
    assert _tested("tabbed", code).code == code, "the tab line closed the fence"


@pytest.mark.parametrize("excluded", ["shell", "illustrative"])
def test_duplicate_names_are_rejected_across_documents(
    tmp_path: Path, excluded: str
) -> None:
    """Every marker name is unique across the set, excluded fences included."""
    (tmp_path / "a.md").write_text(
        "<!-- tested-example: shared -->\n```python\nassert x == 1\n```\n"
    )
    language = "shell" if excluded == "shell" else "yaml"
    (tmp_path / "b.md").write_text(
        "- `shared`: needs a prepared runner.\n"
        f"<!-- {excluded}-example: shared -->\n```{language}\nstep\n```\n"
    )
    with pytest.raises(ExampleGateError, match=r"duplicate examples: \['shared'\]"):
        documented_examples(("a.md", "b.md"), root=tmp_path)


def test_a_document_without_any_conftest_is_rejected() -> None:
    """A pytest example needs a published conftest.py from somewhere."""
    with pytest.raises(ExampleGateError, match="no conftest example governs"):
        conftest_for("docs/other.md", [])


def test_two_conftest_examples_in_one_document_are_rejected() -> None:
    """One document publishes at most one conftest.py."""
    text = (
        "<!-- conftest-example: one -->\n```python\nA = 1\n```\n"
        "<!-- conftest-example: two -->\n```python\nB = 2\n```\n"
    )
    examples = parse_examples("README.md", text)
    with pytest.raises(ExampleGateError, match="more than one conftest example"):
        conftest_for("README.md", examples)


def test_child_environment_drops_session_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Children inherit neither the outer pytest session nor CmdMox state."""
    for key in ("PYTEST_ADDOPTS", "CMOX_IPC_SOCKET", "CMD_MOX_PLATFORM_OVERRIDE"):
        monkeypatch.setenv(key, "leak")
    monkeypatch.setenv("KEEP_ME", "yes")
    monkeypatch.setenv("PYTHONPATH", "/elsewhere")

    env = _child_environment()

    leaked = sorted(
        key for key in env if key.startswith(("PYTEST_", "CMOX_", "CMD_MOX_"))
    )
    assert not leaked, f"session variables leaked into the child: {leaked}"
    assert env["KEEP_ME"] == "yes", "unrelated variables must be inherited"
    assert env["PYTHONPATH"].split(os.pathsep) == [str(ROOT), "/elsewhere"], (
        "the checkout must come first on the child's PYTHONPATH"
    )


@pytest.mark.parametrize(
    ("returncode", "expected"),
    [
        pytest.param(5, "no tests were collected", id="nothing-collected"),
        pytest.param(3, "exit status 3", id="other-failure"),
    ],
)
def test_failure_descriptions_name_the_cause(returncode: int, expected: str) -> None:
    """The diagnostic distinguishes an empty pytest run from other failures."""
    example = _tested("probe", "assert x == 1\n")
    result = subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout="", stderr=""
    )
    assert expected in describe_failure(example, result), (
        "diagnostic names the wrong cause"
    )


@_CHILD_INTERPRETER_SKIP
@pytest.mark.parametrize(
    "code",
    [
        pytest.param("value = 1\nassert value == 2\n", id="script"),
        pytest.param(
            "def test_fails():\n    assert 1 + 1 == 3\n", id="pytest-function"
        ),
        pytest.param(
            "class TestFails:\n    def test_fails(self):\n        assert 1 + 1 == 3\n",
            id="pytest-class",
        ),
    ],
)
def test_a_failing_example_fails_the_gate(tmp_path: Path, code: str) -> None:
    """A broken published example makes the gate fail, whatever its shape."""
    result = run_example(_tested("broken", code), tmp_path, conftest="")
    assert result.returncode != 0, "a failing example must not pass the gate"
