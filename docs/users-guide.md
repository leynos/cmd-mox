# CmdMox user's guide

CmdMox replaces the external commands that code under test runs (`git`, `curl`,
`aws`, and so on) with small shims for the duration of a test. Each shim
reports its call back to the test process, where a mock, stub, or spy decides
the answer and remembers what was asked.

This guide describes CmdMox 0.3.0, currently in beta. It starts with a first
test and adds one idea per section, so reading from the top is the gentlest
route. Each section also stands alone for readers who arrive with a specific
question.

| Reader                             | Start here                                                                                                   |
| ---------------------------------- | ------------------------------------------------------------------------------------------------------------ |
| New to CmdMox                      | [Getting started](#getting-started), then [Choose a double](#choose-a-double)                                |
| Writing everyday tests             | [Describe the calls you expect](#describe-the-calls-you-expect) and [Respond to calls](#respond-to-calls)    |
| Testing code with awkward plumbing | [Run commands the way the code does](#run-commands-the-way-the-code-does)                                    |
| Capturing real behaviour once      | [Passthrough](#run-the-real-command-with-passthrough), then [Record and replay](#record-and-replay-fixtures) |
| Something is not working           | [Troubleshooting](#troubleshooting)                                                                          |
| Upgrading from 0.2                 | The [0.3.0 migration guide](v0-3-0-migration-guide.md)                                                       |
| Coming from `shellmock`            | The [shellmock migration guide](shellmock-migration-guide.md)                                                |

_Table 1: Where to start in this guide._

Every Python example in this guide is executed by the CmdMox test suite, so
each one can be copied into a project as it stands.

## Getting started

### Install CmdMox

CmdMox needs Python 3.12 or newer and runs on Linux, macOS, and Windows. It is
a pytest plugin, so install it alongside pytest. While 0.3.0 is in beta,
installers skip it unless asked, so request it explicitly:

<!-- shell-example: guide-install-pip -->

```shell
python -m pip install "cmd-mox>=0.3.0b1" pytest
```

In a [uv](https://docs.astral.sh/uv/) project, add both as development
dependencies:

<!-- shell-example: guide-install-uv -->

```shell
uv add --dev "cmd-mox>=0.3.0b1" pytest
```

The same requirement keeps working once 0.3.0 itself is released.

PyPI carries both a wheel and a source distribution. GitHub Releases attach the
same files together with their provenance bundle; see
[ADR 003](adrs/adr-0003-release-pipeline.md) for how releases are built. On
Windows the package also installs `pywin32`, which provides the named-pipe
transport the shims use there.

### Enable the pytest plugin

CmdMox does not register itself with pytest automatically. Enable it once, in
the `conftest.py` at the root of the test suite:

<!-- conftest-example: guide-conftest -->

```python
pytest_plugins = ("cmd_mox.pytest_plugin",)
```

Every test can then request the `cmd_mox` fixture.

### Write a first test

The function below is the code under test: it asks `git` for the current
branch. The test replaces `git` with a mock, so no repository is needed.

<!-- tested-example: guide-first-test -->

```python
import shutil
import subprocess


def current_branch() -> str:
    """Return the checked-out branch name."""
    result = subprocess.run(
        [shutil.which("git"), "branch", "--show-current"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def test_current_branch(cmd_mox):
    cmd_mox.mock("git").with_args("branch", "--show-current").returns(stdout="main\n")

    assert current_branch() == "main"
```

`shutil.which("git")` is how this guide's examples find a command. It honours
the `PATHEXT` variable on Windows, where shims are `.cmd` files that a plain
`subprocess.run(["git", ...])` would skip. Code that already runs commands
through a shell, or through a library that resolves names this way, needs no
change.

### What happened

CmdMox works in three phases, often summarized as record → replay → verify:

1. **Record.** The test body declares doubles: `mock("git")` and its
   `with_args(...)` and `returns(...)` calls describe what to expect and how to
   answer.
2. **Replay.** CmdMox puts a temporary directory of shims at the front of
   `PATH`. When the code under test runs `git`, it runs a shim, which sends the
   call to the test process over a Unix domain socket (or a named pipe on
   Windows) and prints whatever answer comes back.
3. **Verify.** After the test, CmdMox checks the calls it saw against the
   declared expectations, then removes the shims and restores `PATH`.

The `cmd_mox` fixture starts replay before the test body runs and verifies
during teardown, so a typical test only declares doubles and exercises code.
Doubles declared in the body are live immediately, because CmdMox creates each
shim as it is registered. [Control the lifecycle](#control-the-lifecycle)
covers the alternatives.

The repository's [`examples/`](../examples) directory holds further runnable
tests for stubs, mocks, spies, pipelines, and passthrough. They import a shared
`resolve_command()` helper from `examples/_utils.py`, which is the same
`shutil.which` lookup shown above.

## Choose a double

CmdMox offers three kinds of double. All three are configured with the same
fluent methods; they differ in what verification demands.

- **Stubs** answer calls and are never verified. Use one for a command whose
  output the code needs but whose use is not the point of the test.
- **Mocks** are strict. Each declared mock must be called, with the declared
  arguments and the declared number of times, or verification fails.
- **Spies** answer calls and record every one for inspection. Assertions on
  what happened are written in the test itself.

<!-- tested-example: guide-doubles -->

```python
import shutil
import subprocess


def run(*argv: str) -> str:
    """Run a command and return its standard output."""
    completed = subprocess.run(
        [shutil.which(argv[0]), *argv[1:]],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout


def test_three_doubles(cmd_mox):
    cmd_mox.stub("date").returns(stdout="2026-11-18\n")
    cmd_mox.mock("git").with_args("tag", "v0.3.0").returns()
    notify = cmd_mox.spy("notify-send").returns()

    today = run("date").strip()
    run("git", "tag", "v0.3.0")
    run("notify-send", f"Tagged on {today}")

    assert notify.call_count == 1
    notify.assert_called_with("Tagged on 2026-11-18")
```

Each factory returns a `CommandDouble`, whose `kind` attribute records whether
it is a stub, mock, or spy; the `mox.stubs`, `mox.mocks`, and `mox.spies`
mappings group the registered doubles the same way. Compare `kind` with
`DoubleKind` from `cmd_mox.test_doubles`:

<!-- tested-example: guide-double-kind -->

```python
from cmd_mox.test_doubles import DoubleKind


def test_double_kind(cmd_mox):
    double = cmd_mox.stub("date")
    assert double.kind is DoubleKind.STUB
```

`StubCommand`, `MockCommand`, and `SpyCommand` were removed in 0.3.0-beta2. Use
`CommandDouble` for the type and compare `double.kind` with `DoubleKind`, or
read the `mox.stubs`, `mox.mocks`, and `mox.spies` mappings. The
[changelog](../CHANGELOG.md#unreleased) records the removal, and the
[0.3.0 migration guide](v0-3-0-migration-guide.md) maps the old imports to the
new ones.

## Describe the calls you expect

### Exact arguments

`with_args(*args)` matches the arguments after the program name exactly, in
order. The first test above used it. Arguments are always strings, because that
is what a process receives.

### Flexible arguments with comparators

`with_matching_args(*matchers)` takes one matcher per argument, again excluding
the program name. Each matcher is either a literal string, which must match
exactly, or a comparator: any callable that takes the argument string and
returns `True` on a match. Literals and comparators mix freely. CmdMox ships
six comparators:

- `Any()` matches any single argument.
- `IsA(typ)` matches when `typ(argument)` succeeds, so `IsA(int)` matches
  `"42"`. The argument itself stays a string.
- `Regex(pattern)` matches when `re.search` finds the pattern. The search is
  unanchored, so use `^` and `$` to require a full match.
- `Contains(substring)` matches when the substring is present.
- `StartsWith(prefix)` matches when the argument begins with the prefix.
- `Predicate(func)` wraps any callable and uses its truthiness.

Any other value, such as an integer, raises `ExpectationConfigurationError`
when the expectation is configured, naming the zero-based position and the
value's type. When every argument is a literal, `with_args()` says the same
thing more plainly.

<!-- tested-example: guide-comparators -->

```python
import shutil
import subprocess

from cmd_mox import Any, Contains, IsA, Predicate, Regex, StartsWith


def run(*argv: str) -> str:
    """Run a command and return its standard output."""
    completed = subprocess.run(
        [shutil.which(argv[0]), *argv[1:]],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout


def test_comparators(cmd_mox):
    cmd_mox.mock("git").with_matching_args("clone", Any()).returns()
    cmd_mox.mock("curl").with_matching_args(
        StartsWith("--header=User-Agent:"), Contains("example.com")
    ).returns(stdout="ok")
    cmd_mox.mock("head").with_matching_args("-n", IsA(int)).returns()
    cmd_mox.mock("wc").with_matching_args(Predicate(lambda arg: arg.endswith(".txt"))).returns()

    run("git", "clone", "https://example.com/repo.git")
    assert run("curl", "--header=User-Agent: tests", "https://example.com/") == "ok"
    run("head", "-n", "5")
    run("wc", "notes.txt")
```

### Standard input

`with_stdin(data)` matches the text the command receives on standard input,
either exactly (a string) or with a predicate. The predicate's result is
treated as true or false, and a predicate that raises counts as a non-match:

<!-- tested-example: guide-stdin -->

```python
import shutil
import subprocess


def test_sort_receives_lines(cmd_mox):
    cmd_mox.mock("sort").with_stdin("pear\napple\n").returns(stdout="apple\npear\n")
    cmd_mox.mock("wc").with_stdin(lambda text: "apple" in text).returns(stdout="2\n")

    sorted_text = subprocess.run(
        [shutil.which("sort")], input="pear\napple\n", capture_output=True, text=True, check=True
    ).stdout
    count = subprocess.run(
        [shutil.which("wc"), "-l"], input=sorted_text, capture_output=True, text=True, check=True
    ).stdout

    assert (sorted_text, count) == ("apple\npear\n", "2\n")
```

A shim reads standard input until end of file whenever it is not a terminal.
Code that does not mean to send input should close or redirect it, for example
with `stdin=subprocess.DEVNULL`; otherwise the shim waits, and then fails after
a timeout. [Troubleshooting](#a-shim-fails-with-stdin-read-timed-out) has the
details.

### Extra environment variables

`with_env(mapping)` adds variables to the environment the double sees. The
values appear in `Invocation.env`, which is where handlers and spies read them;
canned responses carry them in their response environment, and passthrough
commands receive them as an overlay on the real command's environment. CmdMox
never writes them into the test process's own `os.environ`, so a handler that
reads `os.environ` sees nothing injected.

<!-- tested-example: guide-env -->

```python
import os
import shutil
import subprocess


def test_with_env_reaches_the_handler(cmd_mox):
    cmd_mox.stub("deploy").with_env({"DEPLOY_TARGET": "staging"}).runs(
        lambda invocation: (invocation.env["DEPLOY_TARGET"], "", 0)
    )

    result = subprocess.run(
        [shutil.which("deploy")],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout == "staging"
    assert "DEPLOY_TARGET" not in os.environ
```

If the calling process already sets one of those variables to a different
value, the invocation fails at once with `UnexpectedCommandError` naming the
conflicting keys, rather than silently picking one.

### Call counts and order

Mocks expect exactly one call unless told otherwise. `times(count)` changes
that; its alias `times_called(count)` reads better on spies. `count` must be a
non-negative `int`: a `bool`, `float`, string, or `None` raises `TypeError`,
and a negative number raises `ValueError`, as soon as the expectation is
configured. `times(0)` means the command must not run at all.

Expectations are unordered by default. `in_order()` adds an expectation to the
ordered sequence, so its calls must happen in the order the ordered doubles
were created, and `any_order()` takes it out again. An ordered `times(n)`
expectation occupies `n` consecutive places in the sequence.

<!-- tested-example: guide-counts-and-order -->

```python
import shutil
import subprocess


def run(*argv: str) -> None:
    """Run a command, failing on a non-zero exit status."""
    subprocess.run(
        [shutil.which(argv[0]), *argv[1:]],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
    )


def test_build_then_upload_twice(cmd_mox):
    cmd_mox.mock("make").with_args("dist").returns().in_order()
    cmd_mox.mock("twine").with_args("upload", "dist/*").returns().times(2).in_order()

    run("make", "dist")
    run("twine", "upload", "dist/*")
    run("twine", "upload", "dist/*")

    assert [call.command for call in cmd_mox.journal] == ["make", "twine", "twine"]
```

What verification enforces depends on the double:

- **Mocks:** the count (one by default) and, when ordered, the order.
- **Spies:** nothing by default, so a spy stays an observer. Setting
  `times()` or `times_called()` explicitly makes verification enforce that
  count, and `in_order()` enforces the spy's place in the sequence (one call,
  unless a count says otherwise).
- **Stubs:** never counted, though an `in_order()` stub still takes its place
  in the sequence.

`double.in_order()` and `double.expectation.in_order()` set the same flag, as
do the two `any_order()` forms. Count and order failures are reported by
`verify()`, not at the moment of the call.

<!-- tested-example: guide-counted-spy -->

```python
import shutil
import subprocess


def test_counted_spy_and_forbidden_command(cmd_mox):
    notify = cmd_mox.spy("notify-send").returns().times_called(2)
    cmd_mox.mock("rm").times(0)  # verification fails if rm runs at all

    for message in ("build started", "build finished"):
        subprocess.run([shutil.which("notify-send"), message], stdin=subprocess.DEVNULL, check=True)

    assert [call.args for call in notify.invocations] == [["build started"], ["build finished"]]
```

### One expectation per command

Each command name maps to one double, and each double holds one argument
expectation. Calling `with_args()` or `with_matching_args()` a second time, or
mixing the two, raises `ExpectationConfigurationError` straight away instead of
silently replacing the first expectation:

<!-- tested-example: guide-one-expectation -->

```python
import pytest

from cmd_mox import ExpectationConfigurationError


def test_second_argument_expectation_is_rejected(cmd_mox):
    git = cmd_mox.stub("git").with_args("status")

    with pytest.raises(ExpectationConfigurationError) as error:
        git.with_args("log")

    assert "runs(" in str(error.value)
```

The error message shows both expectations, with sensitive option values
redacted, and points to the handler pattern in
[Several calls to one command](#several-calls-to-one-command).

## Respond to calls

### Canned output

`returns(stdout="", stderr="", exit_code=0)` gives a fixed answer: `stdout` and
`stderr` are strings, and `exit_code` is an integer. CmdMox works in text mode
throughout, and passthrough captures the real command's output as text too, so
binary payloads must be encoded at the boundary (base64, for example).

### Handlers

`runs(handler)` calls a Python function for each invocation. The handler
receives an `Invocation`, whose `args` attribute is a `list[str]` and whose
`env` carries any `with_env()` values, and returns either a
`(stdout, stderr, exit_code)` tuple or a `Response`:

<!-- tested-example: guide-handler -->

```python
import shutil
import subprocess

from cmd_mox import Response


def handle_tool(invocation):
    if invocation.args == ["run", "--fail"]:
        return Response(stderr="boom\n", exit_code=2)
    return Response(stdout=f"ran {' '.join(invocation.args)}\n")


def test_handler_chooses_the_answer(cmd_mox):
    cmd_mox.stub("tool").runs(handle_tool)
    tool = shutil.which("tool")

    ok = subprocess.run([tool, "run"], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    failed = subprocess.run(
        [tool, "run", "--fail"], stdin=subprocess.DEVNULL, capture_output=True, text=True
    )

    assert (ok.returncode, ok.stdout) == (0, "ran run\n")
    assert (failed.returncode, failed.stderr) == (2, "boom\n")
```

Two details are easy to trip over:

- The handler runs in the test process, on an IPC worker thread, not in the
  shim's process. A relative path in `invocation.args` is relative to the
  command's working directory, which `Invocation` does not carry; opening it in
  the handler resolves it against the test process's directory instead. Pass
  absolute paths, or give the handler the working directory some other way.
- An exception raised in a handler becomes a failed command (exit status `1`,
  with the message on stderr), not a pytest error. To fail the test on an
  unexpected call, record it and assert afterwards, as the next example does.

### Several calls to one command

Since a command has one double, a command called several ways is best served by
one handler that dispatches on `invocation.args` with `match`. A spy keeps the
calls in order for assertions:

<!-- tested-example: guide-several-calls -->

```python
import shutil
import subprocess

unexpected_calls: list[list[str]] = []


def handle_cargo(invocation):
    match invocation.args:
        case ["nextest", "--version"]:
            return "cargo-nextest 0.9.0\n", "", 0
        case ["metadata", *_]:
            return '{"packages": []}', "", 0
        case ["nextest", "run", *_]:
            return "", "1 test failed\n", 100
        case unexpected:
            unexpected_calls.append(unexpected)
            return "", f"unexpected cargo arguments: {unexpected}\n", 1


def run_gate_script() -> int:
    """The code under test: check the tool, read metadata, run the tests."""
    cargo = shutil.which("cargo")
    subprocess.run(
        [cargo, "nextest", "--version"], stdin=subprocess.DEVNULL, capture_output=True, check=True
    )
    subprocess.run(
        [cargo, "metadata", "--format-version=1"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
    )
    return subprocess.run(
        [cargo, "nextest", "run"], stdin=subprocess.DEVNULL, capture_output=True
    ).returncode


def test_gate_script_reports_test_failures(cmd_mox):
    cargo = cmd_mox.spy("cargo").runs(handle_cargo)

    assert run_gate_script() == 100
    assert not unexpected_calls, f"unexpected cargo arguments: {unexpected_calls}"
    assert [invocation.args for invocation in cargo.invocations] == [
        ["nextest", "--version"],
        ["metadata", "--format-version=1"],
        ["nextest", "run"],
    ]
```

## Inspect what ran

### Spies

A spy exposes `invocations` (a list of `Invocation` objects) and `call_count`
during and after the test. Assertion helpers modelled on `unittest.mock` read
naturally in the test body:

- `assert_called()` fails when the spy never ran.
- `assert_not_called()` fails when it ran at all.
- `assert_called_with(*args, stdin=None, env=None)` checks the most recent
  call's arguments and, when given, its standard input and environment.

<!-- tested-example: guide-spy-assertions -->

```python
import shutil
import subprocess


def test_spy_assertions(cmd_mox):
    curl = cmd_mox.spy("curl").returns(stdout="ok")
    wget = cmd_mox.spy("wget")

    subprocess.run([shutil.which("curl"), "--silent"], input="payload", text=True, capture_output=True)

    curl.assert_called()
    curl.assert_called_with("--silent", stdin="payload")
    wget.assert_not_called()
    assert curl.invocations[0].stdin == "payload"
```

On a spy, an unmet expectation raises `AssertionError` with a description of
the mismatch. Calling one of these helpers on a stub or mock is a usage mistake
rather than a failed assertion, so it raises `TypeError` instead.

Mocks and spies record each call in `invocations`; stubs do not. That rule is
the same however the call was answered, including from a replay fixture.

`CommandDouble` is a plain class with `__slots__`, so a misspelt method such as
`assert_caled()` raises `AttributeError` straight away, and doubles do not
support weak references.

### The journal

`cmd_mox.journal` is a `collections.deque` of every `Invocation` seen during
replay, across all doubles, in the order they happened. It is a diagnostic
view: verification keeps its own record, so changing or trimming the journal
never changes what `verify()` reports. It is handy for debugging and for
checking an overall sequence:

<!-- tested-example: guide-journal -->

```python
import shutil
import subprocess


def test_journal_shows_the_sequence(cmd_mox):
    cmd_mox.stub("git").returns()
    cmd_mox.stub("curl").returns()

    subprocess.run([shutil.which("git"), "fetch"], stdin=subprocess.DEVNULL, check=True)
    subprocess.run(
        [shutil.which("curl"), "-O", "https://example.com/a"], stdin=subprocess.DEVNULL, check=True
    )

    assert [call.command for call in cmd_mox.journal] == ["git", "curl"]
```

### Catch a command that must not run

`register_command(name)` installs a shim without a double. Any call to it is
reported as unexpected at verification, which makes it a safety net for
commands such as `rm` or `kubectl`:

<!-- tested-example: guide-register-command -->

```python
import shutil
import subprocess

import pytest

from cmd_mox import CmdMox, UnexpectedCommandError

with pytest.raises(UnexpectedCommandError, match="rm"):
    with CmdMox() as mox:
        mox.register_command("rm")
        mox.replay()
        subprocess.run([shutil.which("rm"), "-rf", "build"], stdin=subprocess.DEVNULL)

assert [call.args for call in mox.journal] == [["-rf", "build"]]
```

The call itself still succeeds (the shim echoes the command name), so the code
under test carries on and the problem is reported once, at verification. This
example uses the context-manager form described in
[Without pytest](#without-pytest-the-context-manager) so that it can expect the
error; under the fixture, the same failure is reported during teardown.

## Control the lifecycle

### The automatic lifecycle

By default the `cmd_mox` fixture enters replay before the test body and
verifies during teardown. If both the test body and verification fail and
controller cleanup succeeds, the body exception remains primary: the
verification error is suppressed and shown in the failure report as a
`cmd_mox verification` teardown section when `--show-capture` permits report
sections. It is also attached to the original exception as a
`cmd-mox verification also failed: ...` note when the exception type accepts
notes; an exception that rejects them keeps its primary error and the report
section. An interrupt such as `KeyboardInterrupt`, or an xdist worker's
`SystemExit`, is recorded as a test failure and re-raised once cleanup has run,
so shims and sockets never leak. If verification also fails but cleanup
succeeds, teardown follows the same policy for interrupts: it annotates the
original interrupt when the exception type accepts notes, and preserves it,
while cleanup failures remain reportable.

### Manual lifecycle

To call the phases explicitly, turn the automatic lifecycle off with any of
these switches:

- `@pytest.mark.cmd_mox(auto_lifecycle=False)` on a test.
- `False` or `{"auto_lifecycle": False}` as an indirect `cmd_mox` fixture
  parameter.
- `--no-cmd-mox-auto-lifecycle` on the pytest command line
  (`--cmd-mox-auto-lifecycle` turns it back on).
- `cmd_mox_auto_lifecycle = false` in the pytest configuration file.

The most specific switch wins: fixture parameters override markers, markers
override the command line, and the command line overrides the configuration
file.

<!-- tested-example: guide-manual-lifecycle -->

```python
import shutil
import subprocess

import pytest


@pytest.mark.cmd_mox(auto_lifecycle=False)
def test_manual_lifecycle(cmd_mox):
    cmd_mox.mock("git").with_args("fetch").returns()
    cmd_mox.replay()

    subprocess.run([shutil.which("git"), "fetch"], stdin=subprocess.DEVNULL, check=True)

    cmd_mox.verify()
    assert cmd_mox.mocks["git"].call_count == 1
```

Calling `replay()` again while already replaying does nothing. Calling it after
`verify()` raises `LifecycleError`, as does any other out-of-order transition.

### Fail fast on a mismatched mock call

By default a mock answers every call with its configured response, even one
whose arguments or standard input cannot match its expectation, and `verify()`
reports the mismatch afterwards. That keeps the test body running to its own
assertions, but the code under test may carry on with an answer meant for a
different call.

Fail-fast mode rejects such a call where it happens: the command exits with
status `1`, prints nothing on standard output, and writes a diagnostic such as
`No mock expectation matches: git push (arguments ['push'] != ['status'])` to
standard error. The call is still recorded, so `verify()` reports it too. Only
mismatches that need no callback are rejected early: literal argument
inequality, the wrong number of arguments, unequal literal matchers, and
literal standard-input inequality. Predicates, regular expressions, environment
constraints, counts, and ordering stay verification-time checks, so a call that
might still match is never rejected. Stubs and spies are unaffected.

Turn it on with any of these switches; as with the lifecycle switches, the most
specific one wins:

- `@pytest.mark.cmd_mox(fail_fast=True)` on a test.
- `{"fail_fast": True}` as an indirect `cmd_mox` fixture parameter (a
  dictionary may combine `auto_lifecycle` and `fail_fast`; a dictionary with
  neither key raises `TypeError`).
- `--cmd-mox-fail-fast` or `--no-cmd-mox-fail-fast` on the command line.
- `cmd_mox_fail_fast = true` in the pytest configuration file.
- `CmdMox(fail_fast=True)` outside pytest.

<!-- tested-example: guide-fail-fast -->

```python
import shutil
import subprocess

import pytest

from cmd_mox import CmdMox, UnexpectedCommandError

with pytest.raises(UnexpectedCommandError):
    with CmdMox(fail_fast=True) as mox:
        mox.mock("git").with_args("status").returns(stdout="clean\n")
        mox.replay()
        push = subprocess.run(
            [shutil.which("git"), "push"], capture_output=True, text=True, stdin=subprocess.DEVNULL
        )

assert push.returncode == 1
assert push.stdout == ""
assert "No mock expectation matches" in push.stderr
```

A `with_env()` conflict, where the caller already supplies a different value
for an injected variable, always fails at call time, whether or not fail-fast
is on.

### Without pytest: the context manager

`CmdMox` is also a context manager, for scripts and other test runners. Inside
the block, call `replay()` before running the code under test. With the default
`verify_on_exit=True`, leaving the block verifies:

<!-- tested-example: guide-context-manager -->

```python
import shutil
import subprocess

from cmd_mox import CmdMox

with CmdMox() as mox:
    mox.stub("ls").returns(stdout="a.txt\nb.txt\n")
    mox.replay()
    listing = subprocess.run(
        [shutil.which("ls")], capture_output=True, text=True, stdin=subprocess.DEVNULL, check=True
    ).stdout

assert listing.splitlines() == ["a.txt", "b.txt"]
```

If the block raises, or an interrupt arrives during replay, CmdMox stops the
IPC server, removes the shim directory, and restores `PATH` before the original
error propagates. Verification still runs on exit; if it also fails while the
block is already raising, the body exception stays primary: the verification
failure is attached to it as a `cmd-mox verification also failed: ...` note
when the exception type accepts notes, and logged at `WARNING` by the
`cmd_mox.controller` logger.

### Controller options

The `CmdMox` constructor takes keyword-only options:

- `verify_on_exit` (default `True`) verifies when the `with` block ends. When
  both verification and the body fail, the body exception remains primary; the
  verification failure is attached to it as a
  `cmd-mox verification also failed: ...` note when the exception type accepts
  notes, and logged at `WARNING` by the `cmd_mox.controller` logger. With
  `False`, call `verify()` explicitly before leaving the block.
- `max_journal_entries` (default unbounded) caps the diagnostic journal; the
  oldest entries are dropped first. Verification keeps its own record, so the
  cap never weakens it, but the memory saving applies mainly to stub calls.
  With a cap, `in_order()` must be applied to a stub before its first call;
  applying it later raises `ExpectationConfigurationError`.
- `fail_fast` (default `False`) rejects mismatched mock calls at call time, as
  described in
  [Fail fast on a mismatched mock call](#fail-fast-on-a-mismatched-mock-call).
- `environment` accepts a prepared `EnvironmentManager`, which exposes the
  shim directory (see
  [Point a tool at a shim by absolute path](#point-a-tool-at-a-shim-by-absolute-path)).
- `lifecycle_hint` appends a sentence of guidance to `LifecycleError`
  messages.

The pytest fixture manages these itself: it verifies through the plugin rather
than `verify_on_exit`, offers `fail_fast` through the switches above, and does
not expose the others.

## Run commands the way the code does

### Pipelines and shell syntax

CmdMox intercepts programs, not shell syntax. Pipelines and redirection are the
shell's job, so code that runs a command line through a shell works unchanged:
each program in the pipeline is a separate double.

<!-- tested-example: guide-pipeline -->

```python
import subprocess


def test_pipeline(cmd_mox):
    cmd_mox.mock("grep").with_args("foo", "file.txt").returns(stdout="c a b")
    cmd_mox.mock("sort").with_args("-r").with_stdin("c a b").returns(stdout="c b a")

    result = subprocess.run(
        "grep foo file.txt | sort -r",
        stdin=subprocess.DEVNULL,
        shell=True,
        text=True,
        capture_output=True,
        check=True,
    )

    assert result.stdout == "c b a"
```

### Point a tool at a shim by absolute path

Some tools take a configured executable path instead of looking a name up on
`PATH`: Git merge and diff drivers, `sudoers` rules, systemd units, and
continuous integration (CI) configuration, for example. Pass an
`EnvironmentManager` to `CmdMox`, then use the launcher in its `shim_dir`. The
directory exists once the `with` block is entered, and launchers appear when
replay starts. The launcher has a `.cmd` suffix on Windows and none elsewhere:

<!-- tested-example: guide-absolute-path -->

```python
import os
import subprocess

from cmd_mox import CmdMox, EnvironmentManager

env_mgr = EnvironmentManager()
with CmdMox(environment=env_mgr) as mox:
    driver = mox.spy("stub-merge-driver").returns()
    mox.replay()

    shim = env_mgr.shim_dir / "stub-merge-driver"
    if os.name == "nt":
        shim = shim.with_suffix(".cmd")
    path_without_shims = os.pathsep.join(
        entry for entry in os.environ["PATH"].split(os.pathsep) if entry != str(env_mgr.shim_dir)
    )
    subprocess.run(
        [str(shim), "O", "A", "B", "7", "p.py"],
        env=os.environ | {"PATH": path_without_shims},
        stdin=subprocess.DEVNULL,
        check=True,
    )
    assert driver.call_count == 1
```

The shim finds the test process through the `CMOX_IPC_SOCKET` variable, so it
works even when its directory is missing from `PATH`. Pointing the tool at this
path also means a failed interception cannot quietly fall through to a real
binary of the same name.

The process that starts the shim must still receive `CMOX_IPC_SOCKET` and be
able to reach the socket. Launchers such as `sudo` and systemd often filter the
environment; configure them to pass the variable through, or the shim exits with
`IPC socket not specified`.

### Libraries that snapshot the environment

Plumbum copies `os.environ` when it is imported. Commands it launches may then
miss the shim directory on `PATH` and the `CMOX_IPC_SOCKET` variable, which
shows up as `0 invocations recorded`. Overlay the live environment around the
Plumbum call:

<!-- illustrative-example: guide-plumbum -->

```python
import os

from plumbum import local


def test_with_plumbum(cmd_mox):
    tool = cmd_mox.spy("tool").returns(stdout="ok")
    with local.env(**os.environ):
        local["tool"]()
    assert tool.invocations
```

This example is not executed by the test suite:

- `guide-plumbum`: Plumbum is not a CmdMox dependency, so the suite has no
  copy to import.

With the automatic lifecycle turned off, call `replay()` before entering
`local.env(...)`, so the overlay copies the shim's environment, and call
`verify()` afterwards.

## Run the real command with passthrough

A spy in passthrough mode runs the real command and records the call. The
calling code sees genuine output, and the test can still assert on what ran.
The shim looks the command up on the `PATH` that was in force before CmdMox
added its shims.

For deterministic tests, `CMOX_REAL_COMMAND_<name>` names the executable to run
instead, where `<name>` is the command name exactly as registered (so
`CMOX_REAL_COMMAND_greet` for `spy("greet")`). This example uses it to make
`greet` run the Python interpreter, so it works on any machine:

<!-- tested-example: guide-passthrough -->

```python
import shutil
import subprocess
import sys


def test_passthrough_runs_the_real_command(cmd_mox, monkeypatch):
    monkeypatch.setenv("CMOX_REAL_COMMAND_greet", sys.executable)
    greet = cmd_mox.spy("greet").passthrough()

    result = subprocess.run(
        [shutil.which("greet"), "-c", "print('hello')"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() == "hello"
    greet.assert_called_with("-c", "print('hello')")
```

Keep `CMOX_REAL_COMMAND_<name>` for tests. Elsewhere, letting the shim resolve
the command from the original `PATH` avoids masking a misconfigured system.

The real command runs through [Cuprum](https://github.com/leynos/cuprum), which
CmdMox pins as a runtime dependency. The passthrough result is unchanged: exit
status `127` for a missing program, `126` for one that cannot run, `124` and a
`"<cmd>: timeout after <n> seconds"` message for a timeout, text capture of
stdout and stderr, and the child keeps the calling process's session and
terminal. Two things do change:

- **Latency.** Cuprum's import costs roughly 150–350 ms, paid once per
  passthrough call in the short-lived shim. A test that only uses doubles never
  imports Cuprum and pays nothing for it; only a real passthrough call does.
- **Fallback.** If the shim runs under an interpreter that cannot import
  Cuprum — for example a system Python outside the virtual environment — the
  real command still runs, through an equivalent standard-library launch, so
  passthrough keeps working. The [Cuprum users' guide](cuprum-users-guide.md)
  documents the underlying API.

Both the import outcome and the launch path are recorded as bounded events in
the shim's own process (`ipc.passthrough.import` and `ipc.passthrough.launch`).
They are counted in process and are not logged or sent to the test process, so
seeing them requires capturing in-process events rather than configuring
logging; [the developers' guide](developers-guide.md#passthrough-observability)
describes them. This keeps a shim's logging handlers from writing into the
command's captured output.

## Record and replay fixtures

Passthrough can also save what it sees. Recording runs a real command once and
writes its answers to a JSON fixture; replaying feeds those answers back in
later runs, with no network, credentials, or installed tool required.

### Record with `.record()`

Add `.record(fixture_path)` after `.passthrough()`. CmdMox writes the fixture
when verification runs, which is during teardown under the pytest fixture and
on leaving the block for the context manager:

<!-- tested-example: guide-record -->

```python
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from cmd_mox import CmdMox
from cmd_mox.record import FixtureFile

fixture_path = Path(tempfile.mkdtemp()) / "greet.json"
os.environ["CMOX_REAL_COMMAND_greet"] = sys.executable

with CmdMox() as mox:
    mox.spy("greet").passthrough().record(fixture_path)
    mox.replay()
    subprocess.run(
        [shutil.which("greet"), "-c", "print('hello')"], capture_output=True, stdin=subprocess.DEVNULL
    )

fixture = FixtureFile.load(fixture_path)
(recording,) = fixture.recordings
assert (recording.command, recording.args, recording.stdout) == ("greet", ["-c", "print('hello')"], "hello\n")
```

`record()` takes two optional keyword arguments:

- `scrubber`: an object with a `scrub(recording) -> RecordedInvocation`
  method, applied to each recording before it is saved.
- `env_allowlist`: environment variable names to keep in every recording, even
  when the filter below would drop them. A name is kept only when it is set,
  and never when it is one of CmdMox's own variables.

Calling `record()` without `passthrough()` first raises `ValueError`.

Each recording also carries the call's wall-clock duration in `duration_ms`, in
whole milliseconds. It runs from the moment CmdMox hands the call to the real
command until the result comes back, so it includes a little IPC overhead. The
value is descriptive only: replay and matching ignore it.

### Decide what a recording keeps

Each recording stores the command, arguments, standard input, output, exit
status, a timestamp, the duration, and a filtered subset of the environment
(`env_subset`). Fixtures are meant to be committed, so the filter keeps only a
small, portable subset, applying these rules in order:

1. **CmdMox's own variables are never saved.** `CMOX_*` and `CMD_MOX_*` are
   dropped even when allowlisted or requested.
2. **Requested variables are kept.** A name on `env_allowlist`, or one the
   double sets with `.with_env()`, is saved whenever it is set, even if its
   name looks sensitive.
3. **System and sensitive variables are dropped.** `PATH`, `HOME`, `USER`,
   `SHELL`, `SSH_AUTH_SOCK`, and `GPG_AGENT_INFO` go, as does any name that
   contains `SECRET`, `TOKEN`, `API_KEY`, or `PASSWORD`, or has a segment such
   as `KEY`, `PASS`, `PWD`, `PASSPHRASE`, `CREDENTIAL`, or `AUTH_CONFIG` (so
   `GITHUB_KEY`, `DB_PWD`, and `DOCKER_AUTH_CONFIG` are all dropped).
4. **Known tools keep their own variables.** `git`, `aws`, `docker`, `npm`,
   `pip`, `cargo`, and `rustc` keep variables with their prefix (`GIT_*`,
   `AWS_*`, and so on). `go` keeps an exact list of Go's documented variables
   (`GOPATH`, `GOFLAGS`, `GOOS`, and the rest), because a bare `GO` prefix
   would also catch names such as `GOOGLE_CLOUD_PROJECT`. The command name must
   match exactly (ignoring case), so `/usr/bin/git` and `git.exe` count as
   unfamiliar commands.
5. **Everything else is dropped.** An unfamiliar command records no variables
   that were not requested, so host names, user paths, and session identifiers
   held in the environment stay out of the fixture.

Two things still deserve a look before a fixture is committed. A variable
requested with `.with_env()` is saved even when it holds a secret, and the
filter covers only the environment: standard input, output, and error are saved
exactly as the command saw and printed them. A scrubber can rewrite any field
before the recording is saved:

<!-- tested-example: guide-scrubber -->

```python
import dataclasses as dc
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from cmd_mox import CmdMox
from cmd_mox.record import FixtureFile, RecordedInvocation


class MaskAccessKeys:
    """Hide AWS-style access key prefixes in recorded output."""

    def scrub(self, recording: RecordedInvocation) -> RecordedInvocation:
        return dc.replace(recording, stdout=recording.stdout.replace("AKIA", "****"))


fixture_path = Path(tempfile.mkdtemp()) / "greet.json"
os.environ["CMOX_REAL_COMMAND_greet"] = sys.executable
os.environ["LANG"] = "C.UTF-8"

with CmdMox() as mox:
    mox.spy("greet").passthrough().record(fixture_path, scrubber=MaskAccessKeys(), env_allowlist=["LANG"])
    mox.replay()
    subprocess.run(
        [shutil.which("greet"), "-c", "print('AKIA1234')"], capture_output=True, stdin=subprocess.DEVNULL
    )

(recording,) = FixtureFile.load(fixture_path).recordings
assert recording.env_subset == {"LANG": "C.UTF-8"}  # only the allowlisted variable
assert recording.stdout == "****1234\n"
```

A scrubber may also report the rules it applied. Add `scrub_with_rules()` beside
`scrub()`, and the object satisfies `RuleReportingScrubber`: the session
copies each reported rule, removes duplicates by value while keeping the first
occurrence, and saves the result in the fixture's `scrubbing_rules` list.

<!-- tested-example: guide-rule-reporting -->

```python
import dataclasses as dc
import tempfile
from pathlib import Path

from cmd_mox.ipc import Invocation, Response
from cmd_mox.record import (
    FixtureFile,
    RecordedInvocation,
    RecordingSession,
    RuleReportingScrubber,
    ScrubbingRule,
)


class MaskTokens:
    """Redact token arguments and report the rule that did it."""

    rule = ScrubbingRule(
        pattern=r"token=\S+",
        replacement="token=<REDACTED>",
        applied_to=["args"],
        description="Command-line token",
    )

    def scrub(self, recording: RecordedInvocation) -> RecordedInvocation:
        return self.scrub_with_rules(recording)[0]

    def scrub_with_rules(
        self, recording: RecordedInvocation
    ) -> tuple[RecordedInvocation, list[ScrubbingRule]]:
        has_token = any(arg.startswith("token=") for arg in recording.args)
        args = [
            self.rule.replacement if arg.startswith("token=") else arg
            for arg in recording.args
        ]
        applied = [self.rule] if has_token else []
        return dc.replace(recording, args=args), applied


assert isinstance(MaskTokens(), RuleReportingScrubber)

fixture_path = Path(tempfile.mkdtemp()) / "tool.json"
session = RecordingSession(fixture_path, scrubber=MaskTokens())
session.start()
session.record(
    Invocation(command="tool", args=["token=s3cret"], stdin="", env={}),
    Response(stdout="", stderr="", exit_code=0),
)
fixture = session.finalize()

assert FixtureFile.load(fixture_path).recordings[0].args == ["token=<REDACTED>"]
assert fixture.scrubbing_rules == [MaskTokens.rule]
```

A plain scrubber that implements only `scrub()` keeps working and leaves
`scrubbing_rules` empty. An empty list is the normal outcome when no reporting
scrubber is in use, or when the one in use applied no rules; it does not mean
the recording failed.

Rule fields are written to the fixture verbatim. Report generic patterns and
never embed the literal secret a rule redacts, for example by escaping a token
value into `pattern`; doing so would save the secret in the fixture.

Strict replay (below) expects every saved `env_subset` pair to be present
again, so keeping the subset small is also what lets a fixture recorded on one
machine replay on another or in CI.

### Saving fixtures safely

Fixtures are saved atomically on POSIX: CmdMox writes a hidden temporary file
beside the fixture, flushes it, and renames it into place, so a reader sees
either the old fixture or the new one, never half of either. If the save fails
before the rename, the previous fixture is left byte-for-byte intact. A failed
save raises an `OSError` whose message names the file and the stage that
failed; its `target_replaced` attribute says whether the old fixture had
already been replaced. On Windows the replacement is a single metadata
operation, though not documented as atomic.

New fixtures are created owner-only (`0o600`) on POSIX whatever the umask,
because they can hold environment values and command output. Git records only
the execute bit, so a committed fixture's permissions are not shared, but
re-recording an existing fixture replaces it with an owner-only file in the
working tree; another account that needs to read it must have the mode
restored. Fixture bytes always use LF line endings. A process killed outright
mid-save can leave one hidden `.*.tmp` file beside the fixture, so adding
`.*.tmp` to `.gitignore` is a good idea.

### The fixture file format

Fixtures are versioned JSON. This is a complete, minimal fixture:

<!-- fixture-example: guide-fixture-format -->

```json
{
  "version": "1.0.0",
  "metadata": {
    "created_at": "2026-11-18T10:30:00+00:00",
    "cmdmox_version": "0.3.0b1",
    "platform": "linux",
    "python_version": "3.12.7 (main, Oct  1 2026, 08:00:00) [GCC 14.2.0]"
  },
  "recordings": [
    {
      "sequence": 0,
      "command": "git",
      "args": ["status", "--short"],
      "stdin": "",
      "env_subset": {"GIT_AUTHOR_NAME": "Test User"},
      "stdout": " M file.py\n",
      "stderr": "",
      "exit_code": 0,
      "timestamp": "2026-11-18T10:30:01+00:00",
      "duration_ms": 0
    }
  ],
  "scrubbing_rules": []
}
```

Loading is strict. Every key shown above is required, except
`metadata.test_module`, `metadata.test_function`, and a scrubbing rule's
`description`, which may be missing or `null`, and `version`: a fixture without
one is treated as a legacy document and migrated, although an explicit `null`
is rejected. Values are checked rather than coerced: integers must be integers,
`args` must be a list of strings, and `env_subset` must map strings to strings.
A malformed fixture raises `ValueError` naming the path that failed, for example
`Invalid fixture schema: recordings[0].stdout: expected str, got NoneType`.
Unknown keys are ignored. `version` follows `MAJOR.MINOR.PATCH`; see
[Schema versions](#schema-versions).

Fixtures are read and written as UTF-8 whatever the locale, and a leading byte
order mark is accepted. The writer escapes non-ASCII text, so the files it
produces are pure ASCII. A fixture edited by hand in another encoding, such as
`cp1252`, must be converted to UTF-8 first.

### Replay with `.replay()`

`.replay(fixture_path)` attaches a fixture to a spy. The file is loaded at
once, so a missing file, malformed JSON, or an unsupported schema version fails
the test during set-up rather than halfway through. During the test, CmdMox
answers each call from the best-matching unused recording before falling back
to the spy's own `returns()` or `runs()` configuration. Replayed calls still
appear in `spy.invocations` and in the journal.

<!-- tested-example: guide-replay -->

```python
import json
import shutil
import subprocess

RECORDING = {
    "sequence": 0,
    "command": "git",
    "args": ["status", "--short"],
    "stdin": "",
    "env_subset": {},
    "stdout": " M file.py\n",
    "stderr": "",
    "exit_code": 0,
    "timestamp": "2026-11-18T10:30:01+00:00",
    "duration_ms": 12,
}
METADATA = {
    "created_at": "2026-11-18T10:30:00+00:00",
    "cmdmox_version": "0.3.0b1",
    "platform": "linux",
    "python_version": "3.12.7",
}


def test_replay_answers_from_the_fixture(cmd_mox, tmp_path):
    fixture_path = tmp_path / "git.json"
    fixture = {
        "version": "1.0.0",
        "metadata": METADATA,
        "recordings": [RECORDING],
        "scrubbing_rules": [],
    }
    fixture_path.write_text(json.dumps(fixture))
    git = cmd_mox.spy("git").replay(fixture_path)

    result = subprocess.run(
        [shutil.which("git"), "status", "--short"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )

    assert result.stdout == " M file.py\n"
    assert git.call_count == 1
```

`.replay()` takes one option, `strict` (default `True`); pass `strict=False`
for fuzzy matching. `strict` is the documented name on the fluent API; the
underlying `ReplaySession` and `InvocationMatcher` call the same flag
`strict_matching`, so a directly constructed session uses that spelling. It is
valid on spies only, cannot be combined with `passthrough()`, and can be called
once per double; the attached session is available as `replay_session`, and
`has_replay_session` says whether there is one.

### Strict and fuzzy matching

**Strict matching** (the default) requires the command name, the argument list,
and standard input to be equal, and every recorded `env_subset` pair to be
present in the live call's environment. Extra live variables are fine.

**Fuzzy matching** requires only the command name and arguments. Use it when
standard input or the environment carries values that change between runs, such
as timestamps or random identifiers.

When a call matches no recording, strict mode fails the command (exit status
`1`, with `No fixture recording matches: <command> <args>` on stderr); fuzzy
mode falls back to the spy's own configuration. A strict miss is not recorded
anywhere, so `verify()` says nothing about it: a test that only calls
`verify()` will not notice the miss, while one that checks the command's exit
status will. (Making `verify()` report such misses is roadmap item 12.2.7.)

When several unused recordings match, CmdMox picks one deterministically. In
fuzzy mode it prefers an exact standard-input match first. In both modes it
then prefers more matching environment pairs, then a larger `env_subset`, then
the lowest `sequence`, and finally the earliest position in the file. Each
recording answers at most one call, so two identical recordings answer two
identical calls in order.

### Every recording must be used

Verification fails with `VerificationError` if any recording was not consumed,
listing each one by index, command, and arguments. This keeps fixtures honest:
a recording the code no longer triggers is a sign that the code or the fixture
has changed. The lower-level `ReplaySession` below can opt out with
`allow_unmatched=True`.

### Lower-level sessions

`RecordingSession` and `ReplaySession`, both in `cmd_mox.record`, are the
building blocks behind `.record()` and `.replay()`. They are useful for tools
that manage fixtures outside a test, or for replay that tolerates unused
recordings:

<!-- tested-example: guide-sessions -->

```python
import tempfile
from pathlib import Path

from cmd_mox import Invocation, Response
from cmd_mox.record import RecordingSession, ReplaySession

fixture_path = Path(tempfile.mkdtemp()) / "git.json"

recorder = RecordingSession(fixture_path, env_allowlist=["GIT_AUTHOR_NAME"])
recorder.start()
recorder.record(
    Invocation(command="git", args=["status"], stdin="", env={"GIT_AUTHOR_NAME": "Test User"}),
    Response(stdout="clean\n"),
    duration_ms=42,
)
recorder.record(Invocation(command="git", args=["log"], stdin="", env={}), Response(stdout="abc123\n"))
recorder.finalize()

replayer = ReplaySession(fixture_path, strict_matching=False, allow_unmatched=True)
replayer.load()
response = replayer.match(Invocation(command="git", args=["status"], stdin="", env={}))

assert response is not None and response.stdout == "clean\n"
replayer.verify_all_consumed()  # passes: allow_unmatched tolerates the unused "git log"
```

- `RecordingSession(fixture_path, *, scrubber=None, env_allowlist=None, command_filter=None)`
  follows `start()`, then any number of
  `record(invocation, response, *, duration_ms=0, explicit_keys=None)` calls,
  then `finalize()`, which writes the file and returns the `FixtureFile`.
  `explicit_keys` names variables requested for that call, as `.with_env()`
  does. Calling `finalize()` again returns the same object. Recording before
  `start()` or after `finalize()`, or finalizing a session that never started,
  raises `LifecycleError`, so an unstarted session cannot overwrite a fixture
  with an empty one.
- `command_filter` records only the named commands: a string or a list,
  matched case-insensitively. `None` and `[]` both record everything.
- A session may be shared between threads. Concurrent `finalize()` calls write
  one fixture and return the same object. Scrubbers run outside the session's
  lock and must be thread-safe when the session is shared. A scrubber that
  raises discards that recording. A rule-reporting scrubber must not call
  `record()` on the same session, either from `scrub_with_rules()` or while
  iterating the rules it returns: that re-enters the scrubber and can recurse
  without bound. Other calls, such as `start()`, are safe because rule
  iteration happens outside the lock; `finalize()` from either place rejects
  the pending recording. Rules it reports are saved in `scrubbing_rules`,
  deduplicated by value in first-seen order.
- `ReplaySession(fixture_path, *, strict_matching=True, allow_unmatched=False)`
  needs `load()` before `match()` or `verify_all_consumed()`, and `load()` may
  be called once; both misuses raise `LifecycleError`. `match()` returns a
  `Response`, or `None` when nothing matches.

### Schema versions

`version` uses the numeric `MAJOR.MINOR.PATCH` form, with ASCII digits and no
leading zeroes. The legacy two-part form `1.0`, written by pre-release builds,
still loads and is normalized to `1.0.0`; its parts must be plain ASCII digits,
so signs, underscores, spaces, and non-ASCII digits are rejected. A fixture
with no `version` at all is treated as a legacy document and migrated.
`FixtureFile.load()` and `FixtureFile.from_dict()` migrate older fixtures
automatically and tolerate minor and patch differences within a major version,
ignoring unknown fields. A fixture with a higher major version and no migration
path raises `ValueError`.

<!-- tested-example: guide-schema-version -->

```python
from cmd_mox.record import FixtureFile

legacy = {
    "version": "1.0",
    "metadata": {
        "created_at": "2026-02-01T00:00:00+00:00",
        "cmdmox_version": "0.3.0b1",
        "platform": "linux",
        "python_version": "3.12.7",
    },
    "recordings": [],
    "scrubbing_rules": [],
}

assert FixtureFile.from_dict(legacy).version == "1.0.0"
```

Compatibility runs one way: a release that only understands two-part versions
cannot read a three-part fixture. Upgrade every consumer of a shared fixture
before sharing fixtures written by CmdMox 0.3.0.

## Parallel runs and isolation

Every controller creates its own temporary shim directory, with the IPC socket
inside it, and removes both afterwards. Under pytest the directory name also
includes the xdist worker and process identifiers, so parallel runs never
collide, even on shared filesystems:

<!-- shell-example: guide-xdist -->

```shell
pytest -n auto
```

Each test gets its own `cmd_mox` fixture, and outside pytest each test case
should create its own `CmdMox`. Shims and sockets are never shared.

## Platform support

CmdMox supports Linux, macOS, and Windows. Shims are symbolic links to one
shared Python script on Unix-like systems, and `.cmd` launchers on Windows.

On Windows:

- Resolve commands with `shutil.which`, or run them through a shell, as
  explained in [Write a first test](#write-a-first-test). `CreateProcess` looks
  only for `.exe` files when given a bare name, so a plain
  `subprocess.run(["git", ...])` misses the shim and may run a real `git`.
- CmdMox makes sure `.CMD` is in the effective `PATHEXT` during replay, even if
  a developer's shell removed it.
- Launchers use CRLF line endings and escape carets and percent signs, so
  arguments and paths with spaces or metacharacters survive. Doubled carets
  (`^^`) in arguments are collapsed to one, so an argument that genuinely needs
  repeated carets arrives with a single caret.
- Two command names that differ only in case are rejected, because their
  launchers would overwrite each other.
- When the shim directory's path would exceed the classic `MAX_PATH` limit,
  CmdMox uses its short (8.3) alias.

Registering a command while replay is already running creates its shim at once.
A healthy shim is reused untouched: a live symbolic link to the shim script, or
a Windows launcher whose bytes match what CmdMox would write. A dangling POSIX
link is repaired. Anything else already at the shim's path raises
`FileExistsError` instead of being overwritten, and a launcher that cannot be
read raises `cmd_mox.shimgen.ShimInspectionError`.

The package exports `is_supported()`, `unsupported_reason()`, and
`skip_if_unsupported()` for code that wants to gate on platform support (see
[Platform helpers](#platform-helpers)). They classify the host against a table
of unsupported platforms that is currently empty, so they report support
everywhere today. Classification is not a capability check: a host can still
lack a usable IPC transport.

<!-- tested-example: guide-platform -->

```python
import cmd_mox

assert cmd_mox.is_supported()
assert cmd_mox.unsupported_reason() is None
```

The `CMD_MOX_PLATFORM_OVERRIDE` environment variable (exported as
`PLATFORM_OVERRIDE_ENV`) and the helpers' `platform` argument are deprecated.
They only ever changed this classification, never how shims are generated or
which IPC transport is used, and each now emits a `DeprecationWarning`. To test
an unsupported host, monkeypatch `cmd_mox.platform._UNSUPPORTED_PLATFORMS` with
a `(prefix, reason)` entry; to inspect Windows launchers on another host
without running them, patch `cmd_mox._path_utils.IS_WINDOWS`. The
[design document](python-native-command-mocking-design.md#813-design-decisions-for-the-platform-override)
records the decision.

## Troubleshooting

### Reading a verification failure

Verification failures show what was expected beside what happened. A mock that
was never called produces:

<!-- tested-example: guide-failure-message -->

```python
import pytest

from cmd_mox import CmdMox, UnfulfilledExpectationError

with pytest.raises(UnfulfilledExpectationError) as failure:
    with CmdMox() as mox:
        mox.mock("git").with_args("status").returns(stdout="clean")
        mox.replay()

message = str(failure.value)
assert "Expected:\n  git('status')" in message
assert "Observed calls:\n  0 (expected 1)" in message
```

A call with the wrong arguments is reported as an `UnexpectedCommandError`, with
`Expected`, `Actual`, and a `Reason` such as
`arguments ['push'] != ['status']`. Verification stops at the first mismatch it
finds, so fix that one and rerun to reveal any others.

By default a mismatched call still gets the mock's configured answer while the
test runs, so the code under test may carry on until verification reports the
problem, sometimes failing in a confusing way first. When that happens, turn on
[fail-fast mode](#fail-fast-on-a-mismatched-mock-call)
to see the mismatch where it occurs.

### A double records no invocations

When a test reports `0 invocations recorded` but the code clearly ran the
command:

- On Windows, check that the command is resolved with `shutil.which` or a
  shell (see [Platform support](#platform-support)).
- Check that the code under test inherits the live environment. A library that
  copies `os.environ` early (see
  [Libraries that snapshot the environment](#libraries-that-snapshot-the-environment))
  or a launcher that filters it, such as `sudo`, hides the shim.
- Check that the code does not call the command by an absolute path such as
  `/usr/bin/git`. Shims only take over names looked up on `PATH`.

### A shim fails with "stdin read timed out"

A shim reads standard input until end of file whenever input is not a terminal.
If the caller leaves a pipe open and never closes it, the shim gives up after
`CMOX_IPC_TIMEOUT` seconds (five by default), discards the partial input, writes
`IPC error: stdin read timed out after <timeout> seconds` to stderr, and exits
with status `1` without reaching the test process.

This most often happens when a script, rather than pytest, runs the code under
test and the child inherits the script's own standard input. Pass
`stdin=subprocess.DEVNULL`, supply the input with `input=...`, or otherwise
close the pipe. On Windows the cancelled read is given up to about a second to
unwind, so the exit follows the deadline closely rather than exactly.

### Other shim errors

- `IPC socket not specified`: the shim ran without `CMOX_IPC_SOCKET`, usually
  because a launcher filtered the environment or replay had not started.
- `IPC error: ...` with another reason: the shim could not connect, or the
  exchange timed out.
- A non-empty request that the test process cannot parse or validate gets a
  short error on stderr and exit status `1`. An empty connection, such as a
  readiness probe, is treated as closed and gets no reply.
- One IPC message may carry at most 8 MiB, and at most 64 shims are served at
  once. A larger request, or a connection beyond the 64th, is closed without a
  reply, so the shim fails with an `IPC error: ...` diagnostic; a later attempt
  is admitted once a slot frees up.
- If reporting a passthrough result fails, the shim keeps the real command's
  non-zero exit status.

### Sensitive values in diagnostics

Diagnostics replace sensitive values with `<redacted>` while keeping names
visible, so a message still shows which variable or option differed. This covers
`UnexpectedCommandError` messages, verification failures, spy assertions,
replay misses and unused-recording reports, and the `repr` of an `Invocation`.

- **Environment values** are masked when the variable's name looks sensitive,
  using the same rules as
  [Decide what a recording keeps](#decide-what-a-recording-keeps): `GITHUB_KEY`,
  `DB_PWD`, and `DOCKER_AUTH_CONFIG` are masked along with `*_SECRET`,
  `*_TOKEN`, `*_PASSWORD`, and `*_API_KEY`.
- **Command arguments** are masked when they carry credentials: options and
  headers such as `--token`, `--password`, `-u`, and `Authorization:`,
  passwords in URLs, credential-named query parameters, and embedded
  `KEY=value` assignments.

Only the rendered message changes; matching, recording, and fixtures see the
real values. Both checks are heuristics, so an unusual encoding can slip
through, and formatting a `Response` or `Expectation` directly is not covered.
Review diagnostics and fixtures before sharing them; the
[design document](python-native-command-mocking-design.md#994-environment-values-in-error-diagnostics)
lists what remains outside the guarantee.

## Use the IPC server directly

Most projects never touch the IPC layer, but tools built on CmdMox can run a
server of their own. `IPCServer` (Unix domain sockets) and `NamedPipeServer`
(Windows) take an optional `IPCHandlers` object whose `handler` answers
invocations and whose `passthrough_handler` handles completed passthrough runs.
`invoke_server` is the client side that the shim uses:

<!-- tested-example: guide-ipc-server -->

```python
import os

from cmd_mox import EnvironmentManager
from cmd_mox.ipc import (
    IPCHandlers,
    IPCServer,
    Invocation,
    NamedPipeServer,
    Response,
    invoke_server,
)


def handle(invocation: Invocation) -> Response:
    return Response(stdout=f"handled {invocation.command}")


Server = NamedPipeServer if os.name == "nt" else IPCServer

with EnvironmentManager() as env, Server(env.socket_path, handlers=IPCHandlers(handler=handle)):
    response = invoke_server(Invocation(command="git", args=["status"], stdin="", env={}), timeout=5.0)

assert response.stdout == "handled git"
```

Without a `handler`, the server echoes the command name.

For behaviour that callbacks cannot express, subclass the server and override
`handle_invocation()` and `handle_passthrough_result()`; both transports
dispatch through these hooks. Calling a hook directly lets a callback's
exception propagate unchanged; over IPC it becomes a failure response instead.
`CallbackIPCServer` and `CallbackNamedPipeServer` take the two callbacks as
constructor arguments.

All servers accept `timeout=` and `accept_timeout=` keyword arguments; the
defaults are `timeout=5.0` and `accept_timeout=None`. `timeout` is one budget
per connection, shared by reading the request and delivering the reply, so a
slow client cannot earn a second budget for the reply. `accept_timeout` is the
accept loop's polling interval; it never limits how long a client may take to
connect, but on Unix it bounds how quickly an idle `stop()` is noticed. Leaving
it `None` derives it from `timeout`. The
[IPC surface migration note](ipc-surface-migration-note.md) covers the recent
changes to this layer.

Both transports accept messages of up to 8 MiB and serve up to 64 clients at
once, and emit bounded, structured observability events with correlation
identifiers; the [design document](python-native-command-mocking-design.md)
lists the event vocabulary and the remaining differences between transports.

### Passthrough handler failures

When a `passthrough_handler` raises, the server answers with a failure:
`stderr` carries the exception's message (or its class name when the message is
empty), `stdout` is empty, and the exit status is `1`. The dispatch record's
`error_category` is the original exception class, such as `ValueError`, just as
for invocation handler failures. A passthrough result that arrives when no
handler is configured fails with
`RuntimeError("Unhandled passthrough result for <id>")`.

### Building payloads by hand

The domain values `Invocation`, `Response`, `PassthroughRequest`, and
`PassthroughResult` no longer convert themselves to JSON. The functions in
`cmd_mox.ipc.wire` do both directions:

- `invocation_to_payload`, `response_to_payload`, and
  `passthrough_to_payload` build payloads.
- `decode_invocation`, `decode_response`, `decode_passthrough_request`, and
  `decode_passthrough_result` parse them strictly, raising
  `cmd_mox.ipc.wire.WireFormatError` for a wrong type, a missing or unknown
  field, or a malformed passthrough directive. The message names the field and
  the expected type, never the value. `response_from_payload` remains as an
  alias of `decode_response`.

<!-- tested-example: guide-wire -->

```python
import pytest

from cmd_mox.ipc import Invocation
from cmd_mox.ipc.wire import WireFormatError, decode_invocation, decode_response, invocation_to_payload

payload = invocation_to_payload(Invocation(command="git", args=["status"], stdin="", env={}))
assert decode_invocation(payload).args == ["status"]

with pytest.raises(WireFormatError):
    decode_response({"stdout": 1, "stderr": "", "exit_code": "x", "env": {}})
```

## Environment variables

CmdMox sets these variables during replay. Most tests never need to touch them.

- `CMOX_IPC_SOCKET`: where the shim finds the test process. Entering an
  `EnvironmentManager` sets it. On Windows it is a logical path that the IPC
  layer maps to a named pipe. A shim without it exits with an error.
- `CMOX_IPC_TIMEOUT`: the timeout in seconds, exported when the server starts
  (default `5.0`). A shim turns it into one absolute budget when it starts, on
  every platform, and each step spends from that budget rather than starting a
  fresh one. Standard-input capture comes first (see
  [Troubleshooting](#a-shim-fails-with-stdin-read-timed-out)); whatever remains
  covers connecting, sending the request, receiving the answer, and reporting a
  passthrough result. A passthrough command itself is never interrupted, but
  its running time is charged to the same budget. The one exception is Cuprum's
  import cost on the passthrough path: the shim imports Cuprum before running
  the command and extends its budget by the import duration, so a slow import
  does not consume the time left to report the result. On Windows a cancelled
  read or exchange may take up to about a second longer to clean up.
- `CMOX_REAL_COMMAND_<name>`: for passthrough spies, the executable to run
  instead of searching `PATH`. Intended for tests only.
- `CMD_MOX_PLATFORM_OVERRIDE`: deprecated; the platform the support helpers
  classify (see [Platform support](#platform-support)).

## Fluent API reference

Every double offers these methods. Each returns the double, so calls chain.

- `with_args(*args)`: require exact arguments.
- `with_matching_args(*matchers)`: match arguments with one literal string or
  comparator each.
- `with_stdin(data_or_predicate)`: match standard input exactly or with a
  predicate; a predicate that raises counts as a non-match.
- `with_env(mapping)`: add variables to the invocation's environment.
- `returns(stdout="", stderr="", exit_code=0)`: answer with fixed text.
- `runs(handler)`: answer with `handler(invocation)`, returning a tuple or a
  `Response`.
- `times(count)` and `times_called(count)`: expect exactly `count` calls, a
  non-negative `int` (verified for mocks, and for spies that set it).
- `in_order()` and `any_order()`: opt into or out of ordered verification;
  `double.expectation` offers the same two methods.
- `passthrough()`: for spies, run the real command.
- `record(fixture_path, *, scrubber=None, env_allowlist=None)`: for
  passthrough spies, save calls to a fixture.
- `replay(fixture_path, *, strict=True)`: for spies, answer from a fixture.

Spies also offer `invocations`, `call_count`, `assert_called()`,
`assert_not_called()`, and `assert_called_with(*args, stdin=None, env=None)`;
calling the three assertion helpers on a stub or mock raises `TypeError`. The
[design document](python-native-command-mocking-design.md) has the full
rationale.

## Public API reference

<!-- api-reference:start -->

These symbols are exported from the `cmd_mox` package itself, mirroring
`cmd_mox.__all__`.

### Controller and test doubles

- `CmdMox` – controller implementing record → replay → verify.
- `CommandDouble` – the fluent test double returned by the factory methods.
- `Expectation` – the argument, stdin, and environment expectation behind a
  double.
- `Invocation` – a captured call: command, args, stdin, env, and results.
- `Response` – an answer: stdout, stderr, exit code, and environment.

### Matchers (comparators)

- `Any` – match any argument.
- `IsA` – match values convertible to a type.
- `Regex` – regular-expression search.
- `Contains` – substring match.
- `StartsWith` – prefix match.
- `Predicate` – wrap a custom predicate.

### IPC servers

- `IPCServer` – Unix-domain-socket server.
- `NamedPipeServer` – Windows named-pipe server.

### Shims and environment helpers

- `EnvironmentManager` – manages the shim directory, `PATH`, and IPC
  variables.
- `temporary_env` – context manager that temporarily sets the `os.environ`
  entries in its mapping and restores only those keys; unrelated changes made
  inside it survive. It provides no thread isolation.
- `create_shims` – low-level helper that generates shims.
- `create_shim_symlinks` – deprecated alias for `create_shims`; it emits a
  `DeprecationWarning`.
- `SHIM_PATH` – path to the shared `shim.py` entry point.

### Platform helpers

- `is_supported` – whether the platform is classified as supported. Its
  `platform` argument is deprecated.
- `skip_if_unsupported` – `pytest.skip()` on a platform classified as
  unsupported. Its `platform` argument is deprecated.
- `unsupported_reason` – why the platform is unsupported, or `None`. Its
  `platform` argument is deprecated.
- `PLATFORM_OVERRIDE_ENV` – deprecated name of the platform override env var
  (`CMD_MOX_PLATFORM_OVERRIDE`). It affects classification only, never shim
  generation or IPC transport selection.

See
[design decision 8.13](python-native-command-mocking-design.md#813-design-decisions-for-the-platform-override)
for the rationale and migration path.

### Exceptions

- `CmdMoxError` – base class for CmdMox errors.
- `ExpectationConfigurationError` – an expectation was configured
  incorrectly: arguments set twice on one double, an invalid matcher, or
  `in_order()` applied too late under a bounded journal.
- `LifecycleError` – an invalid record, replay, or verify transition.
- `MissingEnvironmentError` – replay cannot start because its environment is
  missing.
- `UnexpectedCommandError` – a command ran without a matching double, or
  `verify()` is reporting a call that fail-fast mode rejected.
- `UnfulfilledExpectationError` – expected calls did not happen.
- `VerificationError` – base class for verification failures.

### Pytest helper

- `cmd_mox_fixture` – the pytest `cmd_mox` fixture function (loaded lazily).

<!-- api-reference:end -->

The record-and-replay API lives in `cmd_mox.record` (`RecordingSession`,
`ReplaySession`, `InvocationMatcher`, `FixtureFile`, `RecordedInvocation`,
`Scrubber`, and `filter_env_subset`), and the IPC layer in `cmd_mox.ipc` and
`cmd_mox.ipc.wire`. `InvocationMatcher(strict_matching=...)` is the advanced
selector behind replay; its former `strict` keyword is a deprecated alias that
emits a `DeprecationWarning`. Supply exactly one of `strict_matching` and
`strict`; supplying both, or neither, raises `TypeError`.

Response-strategy policy names (`ResponseStrategy`, `apply_expectation_env`, and
`select_response_strategy`) live in `cmd_mox.response_policy`;
`cmd_mox.response_strategy` executes their outcome and no longer re-exports
them.
