# Migration guide: v0.2.0 to v0.3.0

<!-- The documentation style guide's migration skeleton repeats "Before" and
"After" headings in every numbered task section, so MD024 is disabled here. -->
<!-- markdownlint-disable MD024 -->

## Who should read this

Read this guide when moving a test suite from CmdMox 0.2.0 to 0.3.0. Most
suites need only a few of the tasks below: the impact table says which apply to
whom. Sections 1 to 15 affect suites upgrading from the 0.2.0 release. Record
and replay are new in 0.3.0, so sections 16 to 20 matter only to users of
pre-release record-mode builds from `main`. Sections 21 and 22 affect suites
that adopted the beta1 `StubCommand`, `MockCommand`, or `SpyCommand` aliases or
imported response-policy names through `cmd_mox.response_strategy`. Section 23
affects code that constructs `InvocationMatcher` directly, which is an
advanced-use export.

CmdMox 0.3.0 also adds features that need no migration: record and replay
fixtures, fail-fast mode for mismatched mock calls, verification that survives
a bounded journal, an exported `ExpectationConfigurationError`, and a
passthrough path backed by [Cuprum](https://github.com/leynos/cuprum). The
[user's guide](users-guide.md) covers them, and the
[changelog](../CHANGELOG.md) lists every change with links to the pull requests
behind it.

Cuprum is a new runtime dependency, pinned at `cuprum==0.2.0b3`, so a fresh
install and an updated lock file both gain it. No code changes: a real
passthrough call pays Cuprum's import cost once in the short-lived shim, and a
shim running under an interpreter that cannot import Cuprum falls back to an
equivalent standard-library launch, so passthrough keeps working. The
[passthrough section](users-guide.md#run-the-real-command-with-passthrough) of
the user's guide describes both.

If the project also constrains Cuprum itself, relax that constraint first. A
pin such as `cuprum>=0.1.0, <0.2.0` excludes the `0.2.0b3` pre-release, so the
two requirements cannot resolve together until the upper bound admits `0.2.0b3`.

CmdMox 0.3.0 is currently in beta. Installers skip pre-releases unless asked,
so request it explicitly with `python -m pip install "cmd-mox>=0.3.0b1"` or
`uv add --dev "cmd-mox>=0.3.0b1"`; the same requirement keeps working once
0.3.0 itself is released.

Every example below is executed by the CmdMox test suite, except these, which
show code or behaviour that 0.3.0 no longer supports:

- `migration-repeated-args-before`: calls `with_args()` twice, which now
  raises at configuration time.
- `migration-handler-env-before`: reads `os.environ`, which no longer carries
  `with_env()` values, so the handler silently returns nothing.
- `migration-open-stdin-before`: leaves standard input open, which now makes
  the shim fail after the stdin timeout.
- `migration-wire-before`: calls conversion methods that 0.3.0 removed.
- `migration-passthrough-error-before` and `migration-passthrough-error-after`:
  need a running IPC server whose passthrough handler raises.
- `migration-double-aliases-before`: imports a name that 0.3.0-beta2 removed.
- `migration-matcher-strict-before`: passes the deprecated `strict=` keyword,
  which still works but emits a `DeprecationWarning`.
- `migration-policy-import-before`: imports names that 0.3.0-beta2 removed from
  `cmd_mox.response_strategy`.

## Impact at a glance

| Priority           | Area                                                                                                     | Who is affected                                                                      | What to do                                                                                             |
| ------------------ | -------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------ |
| Required           | [Python version](#1-move-to-python-312-or-newer)                                                         | Suites still running on Python 3.11                                                  | Run the suite on Python 3.12 or newer.                                                                 |
| Required if called | [Repeated argument expectations](#2-use-one-argument-expectation-per-double)                             | Tests that call `with_args()` twice on one command                                   | Replace a second `with_args()` or `with_matching_args()` on one double with a `runs()` handler.        |
| Required if called | [`with_matching_args()` values](#3-pass-literal-strings-or-comparators-to-with_matching_args)            | Tests that pass non-callable matchers other than strings                             | Pass a string or a comparator in each position.                                                        |
| Required if called | [`times()` counts](#4-pass-valid-counts-and-expect-spy-counts-to-be-verified)                            | Tests that set `times()` on spies, or pass unusual counts                            | Pass a non-negative `int`; expect explicit spy counts to be verified.                                  |
| Required if called | [Ordering toggles](#5-apply-ordering-toggles-deliberately)                                               | Tests that call `double.expectation.in_order()` or `any_order()`                     | Check tests that call `double.expectation.in_order()` or `any_order()`.                                |
| Required if called | [`CommandDouble` attributes](#6-treat-commanddouble-as-a-plain-class)                                    | Code that catches spy misuse, sets ad hoc attributes, or weakrefs                    | Fix misspelt methods, ad hoc attributes, weak references, and caught spy misuse.                       |
| Required if called | [Handler environment](#7-read-with_env-values-from-the-invocation)                                       | Handlers that read `with_env()` values from `os.environ`                             | Read `with_env()` values from `invocation.env`.                                                        |
| Required if called | [Standard input](#8-close-standard-input-before-waiting-for-a-command)                                   | Code that runs commands with an open stdin pipe                                      | Close or redirect a command's standard input.                                                          |
| Required if called | [IPC payloads](#9-build-and-parse-payloads-with-cmd_moxipcwire)                                          | Tools that build or parse IPC payloads by hand                                       | Use the `cmd_mox.ipc.wire` functions.                                                                  |
| Required if called | [Passthrough handler errors](#10-catch-passthrough-handler-failures-by-their-real-class)                 | Custom IPC servers with a `passthrough_handler`                                      | Catch the handler's own exception class.                                                               |
| Required if called | [Diagnostic text](#11-update-assertions-on-diagnostic-text)                                              | Tests that assert on the text of CmdMox errors                                       | Update assertions that match masked values.                                                            |
| Required if called | [Moved internal names](#12-stop-importing-moved-internal-names)                                          | Code importing CmdMox private modules or the installed `tests` package               | Import from the new private modules, or stop importing `tests`.                                        |
| Review if enabled  | [IPC limits and observability](#13-check-ipc-message-and-client-limits-and-the-observability-vocabulary) | Tools that send very large messages, hold many shims open, or match event categories | Check custom IPC tools against the 8 MiB and 64-client limits; match the shared connection categories. |
| Recommended        | [`create_shims`](#14-replace-create_shim_symlinks-with-create_shims)                                     | Code that calls `create_shim_symlinks`                                               | Rename calls to `create_shim_symlinks`.                                                                |
| Recommended        | [Platform override](#15-stop-using-the-platform-override)                                                | Code that sets `CMD_MOX_PLATFORM_OVERRIDE` or passes `platform=`                     | Stop setting `CMD_MOX_PLATFORM_OVERRIDE` or passing `platform=`.                                       |
| Review if enabled  | [Fixture versions](#16-check-fixture-versions-and-validation)                                            | Users of pre-release record-mode fixtures                                            | Pre-release record mode: fix fixtures that fail strict validation.                                     |
| Review if enabled  | [Fixture bytes](#17-check-fixture-encoding-and-durability)                                               | Users of pre-release record-mode fixtures                                            | Pre-release record mode: re-save non-UTF-8 fixtures; allow for `0o600`.                                |
| Review if enabled  | [Recorded environment](#18-re-record-fixtures-that-captured-host-data)                                   | Users of pre-release record-mode fixtures                                            | Pre-release record mode: re-record fixtures that captured host data.                                   |
| Review if enabled  | [Recording durations](#19-stop-expecting-zero-durations)                                                 | Tests that assert on recorded durations                                              | Pre-release record mode: stop expecting `duration_ms == 0`.                                            |
| Review if enabled  | [Recording sessions](#20-start-sessions-before-finalizing-them)                                          | Code that drives `RecordingSession` directly                                         | Pre-release record mode: start sessions before finalizing them.                                        |
| Required if called | [Removed double aliases](#21-replace-the-removed-double-aliases)                                         | Code importing `StubCommand`, `MockCommand`, or `SpyCommand`                         | Import `CommandDouble` and compare `double.kind` with `DoubleKind`.                                    |
| Required if called | [Response-policy imports](#22-import-policy-names-from-cmd_moxresponse_policy)                           | Code importing policy names from `cmd_mox.response_strategy`                         | Import them from `cmd_mox.response_policy`.                                                            |
| Recommended        | [Matcher strict keyword](#23-rename-invocationmatcherstrict-to-strict_matching)                          | Code that constructs `InvocationMatcher` directly                                    | Rename `strict=` to `strict_matching=`.                                                                |

_Table 1: Obligations when moving from v0.2.0 to v0.3.0._

## 1. Move to Python 3.12 or newer

CmdMox 0.3.0 uses Python 3.12 syntax and no longer installs on Python 3.11. Pip
on Python 3.11 keeps resolving to CmdMox 0.2.0, so an unchanged 3.11 suite
keeps working, but does not receive this release. Move the test environment to
Python 3.12 or newer before upgrading.

## 2. Use one argument expectation per double

In 0.2, calling `with_args()` twice on one double silently kept the last call,
and mixing `with_args()` with `with_matching_args()` applied both. Both
patterns usually hid a mistake: a second expectation for a second call that
never actually took effect. CmdMox 0.3.0 raises `ExpectationConfigurationError`
at the second call, with a message showing both expectations. A command called
more than one way needs one double with a handler that dispatches on the
arguments.

### Before

<!-- illustrative-example: migration-repeated-args-before -->

```python
def test_two_git_calls(cmd_mox):
    cmd_mox.mock("git").with_args("fetch").returns()
    cmd_mox.mock("git").with_args("rev-parse", "HEAD").returns(stdout="abc123\n")
```

### After

<!-- tested-example: migration-one-handler -->

```python
import shutil
import subprocess


def handle_git(invocation):
    match invocation.args:
        case ["fetch"]:
            return "", "", 0
        case ["rev-parse", "HEAD"]:
            return "abc123\n", "", 0
        case unexpected:
            return "", f"unexpected git arguments: {unexpected}\n", 1


def test_two_git_calls(cmd_mox):
    git = cmd_mox.spy("git").runs(handle_git)

    subprocess.run([shutil.which("git"), "fetch"], stdin=subprocess.DEVNULL, check=True)
    head = subprocess.run(
        [shutil.which("git"), "rev-parse", "HEAD"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    assert head == "abc123\n"
    assert [call.args for call in git.invocations] == [["fetch"], ["rev-parse", "HEAD"]]
```

The user's guide section
[Several calls to one command](users-guide.md#several-calls-to-one-command)
shows a fuller version.

## 3. Pass literal strings or comparators to `with_matching_args()`

In 0.2, `with_matching_args()` accepted a plain string but then tried to call
it, so the expectation could never match. In 0.3.0 a string means "this exact
argument", and any other non-callable value, such as an integer, raises
`ExpectationConfigurationError` when the expectation is configured, naming the
command, the position, and the value's type. Replace each invalid value with
the string itself, with a comparator such as `IsA(int)` or `Regex(...)`, or use
`with_args()` when every argument is literal. A literal wrapped in a comparator
only to get an exact match can be unwrapped.

### Before

<!-- tested-example: migration-literal-matchers-before -->

```python
import shutil
import subprocess

from cmd_mox import Any, Regex


def test_clone(cmd_mox):
    cmd_mox.mock("git").with_matching_args(Regex(r"^clone$"), Any()).returns()

    result = subprocess.run(
        [shutil.which("git"), "clone", "https://example.com/repo.git"], stdin=subprocess.DEVNULL
    )

    assert result.returncode == 0
```

### After

<!-- tested-example: migration-literal-matchers -->

```python
import shutil
import subprocess

from cmd_mox import Any


def test_clone(cmd_mox):
    cmd_mox.mock("git").with_matching_args("clone", Any()).returns()

    result = subprocess.run(
        [shutil.which("git"), "clone", "https://example.com/repo.git"], stdin=subprocess.DEVNULL
    )

    assert result.returncode == 0
```

## 4. Pass valid counts and expect spy counts to be verified

`times(count)` and `times_called(count)` now check their argument when the
expectation is configured: `count` must be a non-negative `int`. A `bool`,
`float`, string, or `None` raises `TypeError`, and a negative number raises
`ValueError`. In 0.2 the same mistakes surfaced later as an `IndexError` or
`TypeError` from inside verification.

In 0.2, a count on a spy was accepted and then ignored. In 0.3.0 a spy that
sets a count explicitly has it verified, including `times(0)`. For each counted
spy, either keep the count and make the code produce exactly that many calls,
or remove it so the spy stays an observer and assert on `call_count` or
`invocations` instead. A spy without a count is unchanged, except that
`in_order()` places it in the ordered sequence (one call, unless a count says
otherwise).

## 5. Apply ordering toggles deliberately

In 0.2, only `double.in_order()` affected verification;
`double.expectation.in_order()` and `double.expectation.any_order()` set a flag
that nothing read. Both forms now set the same flag, so a test that called the
expectation's methods may start enforcing (or relaxing) an order. If the test
intends a sequence, make the calls follow the order in which the doubles were
created; if not, remove the toggle or call `any_order()`.

With `max_journal_entries` set, `in_order()` must be applied to a stub before
its first call; applying it later raises `ExpectationConfigurationError`.
Configure ordering before exercising the code, or leave the journal unbounded.

## 6. Treat `CommandDouble` as a plain class

`CommandDouble` (and so every stub, mock, and spy) no longer forwards unknown
attributes through a typing-only proxy:

- A misspelt method such as `assert_caled()` raises `AttributeError` instead of
  returning a placeholder that raised `NotImplementedError` when called.
- Calling `assert_called()`, `assert_not_called()`, or `assert_called_with()`
  on a stub or mock raises `TypeError`, not `AssertionError`, because it is a
  usage mistake. Code that caught `AssertionError` around those calls should
  fix the double or also catch `TypeError`. An unmet expectation on a spy still
  raises `AssertionError`.
- Doubles use `__slots__`: assigning an undeclared attribute fails, and
  `weakref.ref(double)` raises `TypeError`. Keep ad hoc state in the test, and
  hold a strong reference instead of a weak one.
- `with_stdin()` predicates may return any object; the result is treated as
  true or false, and a predicate that raises counts as a non-match.

## 7. Read `with_env()` values from the invocation

In 0.2, CmdMox wrapped each handler call in `temporary_env()`, writing the
double's `with_env()` values into the test process's `os.environ` and then
restoring a snapshot of the whole environment. Handlers run on concurrent IPC
threads, so those snapshots could interleave and leak or discard variables. In
0.3.0 handlers find the values in `invocation.env`, and `os.environ` is left
alone.

### Before

<!-- illustrative-example: migration-handler-env-before -->

```python
import os

from cmd_mox import Response


def handler(invocation):
    return Response(stdout=os.environ.get("HELLO", ""))
```

### After

<!-- tested-example: migration-handler-env -->

```python
import os
import shutil
import subprocess

from cmd_mox import Response


def handler(invocation):
    return Response(stdout=invocation.env.get("HELLO", ""))


def test_handler_reads_the_invocation(cmd_mox):
    cmd_mox.stub("greet").with_env({"HELLO": "world"}).runs(handler)

    result = subprocess.run(
        [shutil.which("greet")],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout == "world"
    assert "HELLO" not in os.environ
```

`temporary_env(mapping)` itself now restores only the keys in its mapping, so
changes to other variables made inside the context survive. It still provides
no thread isolation. Canned responses are unaffected: they still carry the
values to the shim.

## 8. Close standard input before waiting for a command

A shim reads standard input until end of file whenever it is not a terminal. In
0.2 that read had no limit, so a caller that left a pipe open hung the test. In
0.3.0 the read is bounded by `CMOX_IPC_TIMEOUT` (five seconds by default) on
every platform. When the deadline passes, the shim discards the partial input,
does not contact the test process, prints
`IPC error: stdin read timed out after <timeout> seconds`, and exits with status
`1`. A test that used to hang now fails quickly with that message; make sure
the command's input ends.

### Before

<!-- illustrative-example: migration-open-stdin-before -->

```python
import shutil
import subprocess
import sys

# Inherits the caller's standard input, which may never reach end of file.
subprocess.run([shutil.which("tool")], stdin=sys.stdin, capture_output=True, text=True)
```

### After

<!-- tested-example: migration-close-stdin -->

```python
import shutil
import subprocess


def test_input_is_closed(cmd_mox):
    cmd_mox.mock("tool").with_stdin("").returns(stdout="done\n")

    result = subprocess.run(
        [shutil.which("tool")], stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True
    )

    assert result.stdout == "done\n"
```

The timeout is now one budget that a shim fixes when it starts, on every
platform: input capture, the exchange with the test process, and reporting a
passthrough result all spend from it, and a passthrough command's running time
is charged to it too. The one exception is the cost of importing Cuprum on the
passthrough path: the shim imports it before running the command and extends
its budget by the import duration, so a slow import does not consume the time
left to report the result. On Windows a cancelled read or exchange may take up
to about a second longer to clean up.
[Environment variables](users-guide.md#environment-variables) has the full
description.

## 9. Build and parse payloads with `cmd_mox.ipc.wire`

`Invocation`, `Response`, `PassthroughRequest`, and `PassthroughResult` are
still importable from `cmd_mox.ipc` (and `Invocation` and `Response` from
`cmd_mox`), but their JSON conversion methods have moved to functions in
`cmd_mox.ipc.wire`. The payload format itself is unchanged.

| 0.2 method                       | 0.3.0 replacement                   |
| -------------------------------- | ----------------------------------- |
| `invocation.to_dict()`           | `invocation_to_payload(invocation)` |
| `response.to_dict()`             | `response_to_payload(response)`     |
| `Response.from_payload(payload)` | `decode_response(payload)`          |
| `request.to_dict()`              | `passthrough_to_payload(request)`   |
| `result.to_dict()`               | `passthrough_to_payload(result)`    |

_Table 2: Replacements for the removed IPC conversion methods._

Decoding is now strict. `decode_invocation`, `decode_response`,
`decode_passthrough_request`, and `decode_passthrough_result` raise
`cmd_mox.ipc.wire.WireFormatError` for a wrong type, a missing or unknown
field, or a malformed passthrough directive, instead of coercing or silently
dropping values; the message names the field and expected type, never the value.
`response_from_payload` remains as an alias of `decode_response`.
`request_from_payload` and the `json_utils.validate_invocation_payload` and
`validate_passthrough_payload` helpers are gone; use the `decode_*` functions.

### Before

<!-- illustrative-example: migration-wire-before -->

```python
from cmd_mox.ipc import Invocation, Response

payload = Invocation(command="git", args=["status"], stdin="", env={}).to_dict()
response = Response.from_payload({"stdout": "clean\n", "stderr": "", "exit_code": 0, "env": {}})
```

### After

<!-- tested-example: migration-wire-functions -->

```python
from cmd_mox.ipc import Invocation, Response
from cmd_mox.ipc.wire import decode_response, invocation_to_payload, response_to_payload

payload = invocation_to_payload(Invocation(command="git", args=["status"], stdin="", env={}))
assert payload["command"] == "git" and payload["args"] == ["status"]

response = Response(stdout="clean\n", exit_code=0)
assert decode_response(response_to_payload(response)) == response
```

## 10. Catch passthrough handler failures by their real class

In 0.2, an exception raised by a `passthrough_handler` registered through
`IPCHandlers` was wrapped in
`RuntimeError("Exception in passthrough handler for <id>: <message>")`, so
dispatch records always reported `RuntimeError`. In 0.3.0 the original
exception is reported: the failure response carries its message on `stderr`
with exit status `1`, and the dispatch record's `error_category` is its real
class. Calling `handle_passthrough_result()` directly now lets the original
exception propagate. Stop matching the old wrapper text. A passthrough result
that arrives with no handler configured still fails with
`RuntimeError("Unhandled passthrough result for <id>")`.

### Before

<!-- illustrative-example: migration-passthrough-error-before -->

```python
try:
    server.handle_passthrough_result(result)
except RuntimeError:
    record_failure("passthrough", category="RuntimeError")
```

### After

<!-- illustrative-example: migration-passthrough-error-after -->

```python
try:
    server.handle_passthrough_result(result)
except ValueError as exc:
    record_failure("passthrough", category=type(exc).__name__)
```

## 11. Update assertions on diagnostic text

In 0.2, error messages hid environment values for keys containing `SECRET`,
`TOKEN`, `API_KEY`, or `PASSWORD`, using `***`, while `Invocation.__repr__` used
`<redacted>`. In 0.3.0:

- Segment-style names such as `DB_PWD`, `GITHUB_KEY`, and
  `DOCKER_AUTH_CONFIG` are masked too.
- Credential-bearing command arguments are masked as well: options and headers
  such as `--token`, `--password`, `-u`, and `Authorization:`, passwords in
  URLs, credential-named query parameters, and `KEY=value` assignments.
- Every message uses the single token `<redacted>`.
- Masking covers `UnexpectedCommandError` messages, verifier failures, spy
  assertions, replay diagnostics, and `Invocation.__repr__`.

Only the message text changes. A test that matches the full text of a CmdMox
error containing such a value needs its expected text updated, including any
`***` it expected. The user's guide lists
[the full rules](users-guide.md#sensitive-values-in-diagnostics).

## 12. Stop importing moved internal names

These names were never part of the documented API, but were importable:

- `RobustRmtreeError` moved from `cmd_mox.environment` to `cmd_mox.fs_retry`.
- `SENSITIVE_ENV_KEY_TOKENS` moved from `cmd_mox.expectations` to
  `cmd_mox.domain`.
- `cmd_mox.ipc.models` is removed; import the domain values from
  `cmd_mox.ipc` instead. See the
  [IPC surface migration note](ipc-surface-migration-note.md).
- The internal `execute_handler()` no longer accepts an `overrides` argument;
  pass the values through `Invocation.env`.
- The installed distribution no longer contains top-level `tests`, `scripts`,
  or `examples` packages. The 0.2.0 wheel installed a `tests` package by
  mistake; code that imported from it must vendor what it needs.

## 13. Check IPC message and client limits, and the observability vocabulary

In 0.2 neither transport limited message size or concurrency. In 0.3.0 both
accept messages of at most 8 MiB and serve at most 64 clients at once. An
oversized request, or a connection beyond the 64th, is closed without a reply,
so the shim fails with an `IPC error: ...` diagnostic; a later connection is
admitted once a slot frees up. Ordinary tests stay far inside these limits;
review only tools that send very large messages or hold many shims open.

On the server side, `TimeoutConfig.timeout` is now one budget per connection,
shared by reading the request and delivering the reply, and `accept_timeout` is
the accept loop's polling interval rather than a limit on clients; on Unix it
bounds how quickly an idle `stop()` is noticed. (0.3.0-beta2 replaces
`TimeoutConfig` with scalar `timeout` and `accept_timeout` keywords; see the
[IPC surface migration note](ipc-surface-migration-note.md).) The budget is
still not a single end-to-end deadline: the request read and the one reply
delivery each draw on what remains of it, `accept_timeout` is the accept loop's
poll interval, and `stop()` has no hard total bound while a handler runs past
its budget.

Observability is unified across the two transports. A connection outcome is a
single `ipc.server.connection` event with the transport-neutral categories
`timeout`, `peer_closed`, and `transport_error` in place of the previous
per-transport exception and Win32 names, and those categories now appear in
counter keys. The named-pipe worker keeps only its own lifecycle outcomes
(`admitted`, `rejected`, `completed`, `read_size_rejected`), and the shim's
stdin capture is a distinct `StdinCaptureEvent` rather than an `IPCEvent`. Any
tooling that matched the old category strings (`TimeoutError`, `BrokenPipe`,
`ReadTimeout`, `ServerStopped` on a connection event) should match the shared
categories and, for a worker's own lifetime, the worker outcomes. Instance
timeout and deadline semantics themselves are unchanged; their pending
unification is tracked in issue #409.

## 14. Replace `create_shim_symlinks` with `create_shims`

The low-level shim generator is renamed `create_shims`, because Windows shims
are `.cmd` launchers rather than symbolic links. `create_shim_symlinks` remains
as an alias that emits
`DeprecationWarning: create_shim_symlinks is deprecated; use create_shims instead`.

### Before

<!-- tested-example: migration-create-shims-before -->

```python
import os
import tempfile
from pathlib import Path

import pytest

from cmd_mox import create_shim_symlinks

shim_dir = Path(tempfile.mkdtemp())
with pytest.warns(DeprecationWarning, match="use create_shims instead"):
    create_shim_symlinks(shim_dir, ["git"])

assert (shim_dir / ("git.cmd" if os.name == "nt" else "git")).exists()
```

### After

<!-- tested-example: migration-create-shims -->

```python
import os
import tempfile
from pathlib import Path

from cmd_mox import create_shims

shim_dir = Path(tempfile.mkdtemp())
create_shims(shim_dir, ["git"])

assert (shim_dir / ("git.cmd" if os.name == "nt" else "git")).exists()
```

Registering a command while replay is running is also stricter about what
already sits at the shim's path. A healthy shim is reused untouched, and a
dangling POSIX link is repaired, but any other entry raises `FileExistsError`
instead of being overwritten, and an unreadable Windows launcher raises
`cmd_mox.shimgen.ShimInspectionError`. Command names that differ only in case
are rejected on Windows. A failed late registration removes only the name it
added, so it can be retried once the cause is fixed.

## 15. Stop using the platform override

`CMD_MOX_PLATFORM_OVERRIDE` (exported as `PLATFORM_OVERRIDE_ENV`) and the
`platform` argument of `is_supported()`, `unsupported_reason()`, and
`skip_if_unsupported()` now emit `DeprecationWarning`. They only ever changed
the support classification, never shim generation or the IPC transport, and
they will be removed in a future release. To test an unsupported host,
monkeypatch `cmd_mox.platform._UNSUPPORTED_PLATFORMS`; to inspect Windows
launchers elsewhere, patch `cmd_mox._path_utils.IS_WINDOWS`. See
[design decision 8.13](python-native-command-mocking-design.md#813-design-decisions-for-the-platform-override).

## 16. Check fixture versions and validation

Earlier pre-release builds wrote a two-part `version` such as `1.0`. CmdMox
0.3.0 writes `1.0.0`, still reads `1.0` (normalizing it to `1.0.0`), and
tolerates minor and patch differences within a major version. Legacy version
parts must be plain ASCII digits; signs, underscores, spaces, and non-ASCII
digits are rejected. Compatibility runs one way: a build that requires two-part
versions cannot read a fixture written by 0.3.0. Upgrade every consumer of a
shared fixture before sharing fixtures written by 0.3.0, keep a copy of
existing fixtures, and do not expect a lossless downgrade.

Loading is also strict now. A fixture that omits a required key, such as
`recordings`, `scrubbing_rules`, a rule's `applied_to`, or an invocation field
like `stdin` or `duration_ms`, fails with `ValueError` naming the path instead
of being filled with a default. Add the missing key or fix the value's type.
Only `metadata.test_module`, `metadata.test_function`, and a rule's
`description` may be missing or `null`. `version` is the other exception: a
fixture without it is treated as a legacy `0.0.0` document and migrated, but an
explicit `null` is still rejected.

## 17. Check fixture encoding and durability

Fixtures are now read and written as UTF-8 whatever the locale, and a leading
byte order mark is accepted. The writer escapes non-ASCII text, so fixtures it
writes need no conversion. A hand-edited fixture in another encoding, such as
`cp1252`, must be decoded from that encoding and re-saved; check the values
after re-saving, because a successful load does not prove the text is right.

Saves are atomic on POSIX. A save that fails before the new fixture replaces
the old one leaves the previous fixture intact; one that fails afterwards (for
example while flushing the directory) leaves the new fixture in place and
raises an `OSError` whose `target_replaced` attribute is true. New fixtures are
owner-only (`0o600`) on POSIX, so a workflow that reads freshly recorded
fixtures as another user must adjust the mode afterwards. Git does not record
ordinary read permissions, so committed fixtures are shared as before, but
re-recording an existing fixture replaces it with an owner-only file in the
working tree. Fixture bytes now use LF on Windows too, so a byte-for-byte
comparison with a Windows-recorded fixture changes once on its first re-save.
Add `.*.tmp` to `.gitignore` in repositories that record fixtures, in case a
killed process leaves a temporary file behind.

## 18. Re-record fixtures that captured host data

Earlier builds recorded the whole environment, minus system and sensitive keys,
for any command without a known prefix. 0.3.0 records only variables named in
`env_allowlist` or requested with `.with_env()` for such commands, so host
names, paths, and session identifiers no longer reach `env_subset`.
`.with_env()` keys are now recorded for every command, even when their names
look sensitive, so review fixtures for secrets passed that way. `go` records an
exact list of Go's own variables (`GOPATH`, `GOFLAGS`, `GOOS`, and so on)
instead of every name starting with `GO`, so `GOOGLE_CLOUD_PROJECT` and `CGO_*`
are no longer recorded by default.

Existing fixtures keep what they stored and still replay where those values are
present. Strict replay requires every stored `env_subset` pair, so a fixture
full of host data usually fails on another machine; re-record it, and allowlist
any variable that genuinely matters:

<!-- tested-example: migration-rerecord -->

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
os.environ["GREET_SETTING"] = "portable"

with CmdMox() as mox:
    mox.spy("greet").passthrough().record(fixture_path, env_allowlist=["GREET_SETTING"])
    mox.replay()
    subprocess.run([shutil.which("greet"), "-c", "print('hi')"], capture_output=True, stdin=subprocess.DEVNULL)

(recording,) = FixtureFile.load(fixture_path).recordings
assert recording.env_subset == {"GREET_SETTING": "portable"}
```

Replaying with `strict=False` is a stop-gap only: it also stops requiring
standard input to match.

## 19. Stop expecting zero durations

`.record()` now stores each call's real duration in `duration_ms`; earlier
builds wrote `0`. Replay and matching ignore the field. Replace any assertion
that a fresh recording has `duration_ms == 0` with `duration_ms >= 0`, and
avoid comparing whole fixture files byte for byte.

## 20. Start sessions before finalizing them

- `RecordingSession.finalize()` on a session that was never started raises
  `LifecycleError` and writes nothing; earlier builds wrote an empty fixture
  that could replace a real one. Start every session before finalizing it.
- `command_filter` matches command names case-insensitively, so `"GIT"` now
  matches `git`. `None` and `[]` both record everything; an empty-string entry
  matches only an empty command name.
- Sessions are safe to share between threads: concurrent `finalize()` calls
  write one fixture and return the same object. Scrubbers run outside the
  session's lock and must be thread-safe when a session is shared; a scrubber
  that raises discards that recording.
- `RecordingSession.record()` accepts `explicit_keys=` for variables requested
  for that call, as `.with_env()` does.

## 21. Replace the removed double aliases

CmdMox 0.3.0-beta2 removes `StubCommand`, `MockCommand`, and `SpyCommand` from
both `cmd_mox` and `cmd_mox.test_doubles`. There is no direct replacement name
and no deprecation period: every factory returns a `CommandDouble`, and
`double.kind` reports whether it is a stub, mock, or spy. Import `DoubleKind`
from `cmd_mox.test_doubles` to compare kinds, or use the `mox.stubs`,
`mox.mocks`, and `mox.spies` mappings.

### Before

<!-- illustrative-example: migration-double-aliases-before -->

```python
from cmd_mox import StubCommand

double: StubCommand = cmd_mox.stub("date")
```

### After

<!-- tested-example: migration-double-kind -->

```python
from cmd_mox.test_doubles import DoubleKind


def test_date_is_a_stub(cmd_mox):
    double = cmd_mox.stub("date")
    assert double.kind is DoubleKind.STUB
```

## 22. Import policy names from `cmd_mox.response_policy`

`cmd_mox.response_strategy` no longer re-exports `ResponseStrategy`,
`apply_expectation_env`, or `select_response_strategy`. Import all three from
`cmd_mox.response_policy`, which defines them and is the only supported import
location.

### Before

<!-- illustrative-example: migration-policy-import-before -->

```python
from cmd_mox.response_strategy import (
    ResponseStrategy,
    apply_expectation_env,
    select_response_strategy,
)
```

### After

<!-- tested-example: migration-policy-import -->

```python
from cmd_mox.response_policy import (
    ResponseStrategy,
    apply_expectation_env,
    select_response_strategy,
)


def test_policy_names_are_imported_from_the_policy_module():
    assert ResponseStrategy.REGULAR.name == "REGULAR"
    assert callable(apply_expectation_env)
    assert callable(select_response_strategy)
```

## 23. Rename `InvocationMatcher(strict=...)` to `strict_matching`

`InvocationMatcher`'s keyword-only mode flag is now `strict_matching`, the same
name `ReplaySession` uses. The old `strict` keyword still works but emits
`DeprecationWarning: InvocationMatcher(strict=…) is deprecated; use
strict_matching=… instead`;
supplying both names, or neither, raises `TypeError`.
`CommandDouble.replay(strict=...)` is unchanged, so only code that constructs
`InvocationMatcher` directly needs to migrate.

### Before

<!-- illustrative-example: migration-matcher-strict-before -->

```python
from cmd_mox.record import InvocationMatcher

matcher = InvocationMatcher(strict=True)
```

### After

<!-- tested-example: migration-matcher-strict -->

```python
from cmd_mox.record import InvocationMatcher

matcher = InvocationMatcher(strict_matching=True)
assert isinstance(matcher, InvocationMatcher)
```

## What does not need to change

These stay exactly as they were in 0.2:

- Registering the plugin with `pytest_plugins = ("cmd_mox.pytest_plugin",)`,
  the `cmd_mox` fixture, and its automatic replay-then-verify lifecycle.
- Mocks still answer a mismatched call and report it at verification;
  fail-fast mode is opt-in.
- Stubs are still never verified, and spies without an explicit count are still
  observers.
- The IPC payload format on the wire, and the `CMOX_IPC_SOCKET` and
  `CMOX_IPC_TIMEOUT` variables with their five-second default.
- The public names exported from `cmd_mox`, apart from the removed
  `StubCommand`, `MockCommand`, and `SpyCommand` aliases and the deprecated
  `create_shim_symlinks` alias.
- Passthrough behaviour. It now runs through the pinned `cuprum==0.2.0b3`
  dependency, so installers and lock files gain it, but no test code changes:
  the result codes, text capture and fallback are described in the
  [passthrough section](users-guide.md#run-the-real-command-with-passthrough).

## Migration checklist

- [ ] 1. Run the suite on Python 3.12 or newer.
- [ ] 2. Replace any second argument expectation on one double with a
  `runs()` handler.
- [ ] 3. Pass a string or a comparator in every `with_matching_args()`
  position.
- [ ] 4. Pass non-negative `int` counts, and fix or remove spy counts.
- [ ] 5. Check tests that toggle ordering on `double.expectation`.
- [ ] 6. Fix misspelt double methods, ad hoc attributes, weak references, and
  caught spy misuse.
- [ ] 7. Make handlers read `with_env()` values from `invocation.env`.
- [ ] 8. Close or redirect standard input wherever a test now fails with
  `stdin read timed out`.
- [ ] 9. Replace removed IPC conversion methods with `cmd_mox.ipc.wire`
  functions.
- [ ] 10. Catch passthrough handler failures by their real class.
- [ ] 11. Update assertions on masked diagnostic text.
- [ ] 12. Update imports of moved internal names.
- [ ] 13. Check custom IPC tools against the message and client limits.
- [ ] 14. Rename `create_shim_symlinks` calls to `create_shims`.
- [ ] 15. Stop using the platform override.
- [ ] 16 to 20. If pre-release record-mode fixtures are in use, check versions,
  bytes, recorded environment, durations, and session lifecycle.
- [ ] 21. Replace removed `StubCommand`, `MockCommand`, and `SpyCommand`
  imports with `CommandDouble` and `DoubleKind` or `.kind`.
- [ ] 22. Import `ResponseStrategy`, `apply_expectation_env`, and
  `select_response_strategy` from `cmd_mox.response_policy`.
- [ ] 23. Rename `InvocationMatcher(strict=...)` to
  `InvocationMatcher(strict_matching=...)`.
- [ ] Run the suite again; it should pass without CmdMox warnings.

## Common errors and fixes

- **Error:**
  <!-- markdownlint-disable-next-line MD013 -->
  `ExpectationConfigurationError: Command 'x' already has args=['a']; cannot set args=['b']`
  - **Fix:** use one `runs()` handler for the command
    ([section 2](#2-use-one-argument-expectation-per-double)).
- **Error:**
  <!-- markdownlint-disable-next-line MD013 -->
  `ExpectationConfigurationError: Command 'git' matcher at position 0 must be a str or callable, got int`
  - **Fix:** pass a string or a comparator, or use `with_args()`
    ([section 3](#3-pass-literal-strings-or-comparators-to-with_matching_args)).
- **Error:** `TypeError: count must be an integer` or
  `ValueError: count must be >= 0`
  - **Fix:** pass a non-negative `int` to `times()`
    ([section 4](#4-pass-valid-counts-and-expect-spy-counts-to-be-verified)).
- **Error:** `UnfulfilledExpectationError` or `UnexpectedCommandError` naming a
  spy
  - **Fix:** a spy count that 0.2 ignored is now verified; fix the count or
    remove it
    ([section 4](#4-pass-valid-counts-and-expect-spy-counts-to-be-verified)).
- **Error:** `TypeError: assert_called() is only valid for spies`
  - **Fix:** use a spy for call assertions
    ([section 6](#6-treat-commanddouble-as-a-plain-class)).
- **Error:** `AttributeError: 'CommandDouble' object has no attribute ...`
  - **Fix:** correct the method name, or keep ad hoc state in the test
    ([section 6](#6-treat-commanddouble-as-a-plain-class)).
- **Error:** `IPC error: stdin read timed out after 5 seconds`
  - **Fix:** pass `stdin=subprocess.DEVNULL` or `input=...`
    ([section 8](#8-close-standard-input-before-waiting-for-a-command)).
- **Error:** `WireFormatError: stdout must be a string`
  - **Fix:** build payloads with the `cmd_mox.ipc.wire` functions
    ([section 9](#9-build-and-parse-payloads-with-cmd_moxipcwire)).
- **Error:**
  `DeprecationWarning: create_shim_symlinks is deprecated; use create_shims instead`
  - **Fix:** rename the call
    ([section 14](#14-replace-create_shim_symlinks-with-create_shims)).
- **Error:** `DeprecationWarning:` `InvocationMatcher(strict=…)
  is deprecated; use strict_matching=… instead`
  - **Fix:** rename the keyword to `strict_matching=`
    ([section 23](#23-rename-invocationmatcherstrict-to-strict_matching)).
- **Error:** `ImportError: cannot import name 'MockCommand' from 'cmd_mox'`
  - **Fix:** import `CommandDouble` and compare `double.kind` with `DoubleKind`
    ([section 21](#21-replace-the-removed-double-aliases)).
- **Error:**
  `ImportError: cannot import name 'ResponseStrategy' from 'cmd_mox.response_strategy'`
  - **Fix:** import the policy names from `cmd_mox.response_policy`
    ([section 22](#22-import-policy-names-from-cmd_moxresponse_policy)).
- **Error:**
  `ValueError: Invalid fixture schema: recordings[0].stdout: expected str, got NoneType`
  - **Fix:** add the missing field or fix its type
    ([section 16](#16-check-fixture-versions-and-validation)).
