# CmdMox usage guide

CmdMox provides a fluent API for mocking, stubbing and spying on external
commands in test suites. This guide shows common patterns for everyday use.

## Getting started

Install the package and enable the pytest plugin:

```bash
pip install cmd-mox
```

This installs CmdMox from PyPI. PyPI provides both a wheel and a source
distribution. Releases produced by the current workflow attach the same
distribution bytes and their provenance bundle to the GitHub Release. The
`0.2.0` GitHub Release predates that process and carries only a separately
built wheel. See [ADR 003](./adrs/adr-0003-release-pipeline.md) for the release
details.

On Windows the wheel also pulls in `pywin32`, which provides the `win32pipe` and
`win32file` modules that power CmdMox's named-pipe IPC transport.

In the test suite's `conftest.py`:

```python
pytest_plugins = ("cmd_mox.pytest_plugin",)
```

Each test receives a `cmd_mox` fixture that provides access to the controller
object. By default, the plugin enters replay mode before the test body executes
and performs verification during teardown, so most tests only need to declare
expectations and exercise the code under test. A repeated `replay()` call while
the controller remains in replay mode is a no-op; calling `replay()` after
`verify()` raises `LifecycleError`. Tests using the automatic lifecycle should
omit explicit lifecycle calls. If both the test body and verification fail, the
verification error is suppressed so the original test failure surfaces. A
`BaseException` during fixture setup or while the test uses the fixture,
including `KeyboardInterrupt` or an xdist worker's `SystemExit`, is recorded as
a body failure before the original exception is re-raised. Interrupts raised by
the test body are recorded by the pytest call hook before fixture finalization.
If verification also fails but cleanup succeeds, teardown suppresses that
exception and preserves the original interrupt; cleanup failures remain
reportable. Automatic replay/verify can be disabled with the
`cmd_mox_auto_lifecycle` pytest.ini option set to `false`,
`@pytest.mark.cmd_mox(auto_lifecycle=False)`, an indirect `cmd_mox` fixture
parameter of `False` or `{"auto_lifecycle": False}`, or the command-line flag
`--no-cmd-mox-auto-lifecycle`. The `--cmd-mox-auto-lifecycle` flag explicitly
enables automatic replay and verification. Fixture parameters take precedence
over markers, which take precedence over command-line flags and then the ini
option.

The repository includes runnable examples under `examples/` covering stubs,
mocks, spies, pipelines, and passthrough mode. These examples can be run
directly with `pytest examples` or copied into an existing test suite. For
migrations from `shellmock`, see `docs/shellmock-migration-guide.md` for a
feature mapping and translated examples.

## Platform support

CmdMox supports Linux, macOS and Windows. Shims are generated as POSIX symlinks
on Unix-like systems and as `.cmd` launchers on Windows so that `CreateProcess`
resolves them via `PATHEXT`. The batch launchers embed the active Python
interpreter and forward all arguments to the shared `shim.py`, so no additional
wrappers or entry points are required.

When CmdMox enters replay mode on Windows it ensures `.CMD` is present in the
effective `PATHEXT` value, even if developers customized their shell to omit
the extension. The generated launchers always emit CRLF line endings and escape
carets/percent signs so the Windows command processor parses them consistently
with native batch scripts, even when arguments or installation paths include
spaces and other metacharacters. CmdMox also filters duplicate command names on
case-insensitive filesystems so two mocks whose names only differ by casing
cannot trample each other's shim files. At runtime the shim collapses doubled
carets (``^^``) in Windows arguments into single carets so multi-layer batch
escaping does not leak into IPC payloads. Arguments that genuinely need
repeated carets will therefore reach the server with a single literal caret.

Deeply nested workspaces can easily exceed the traditional `MAX_PATH` limit on
Windows. The environment manager now asks the filesystem for a short (8.3)
alias whenever the shim directory path would overflow the limit, ensuring shims
remain invocable while still cleaning up the real directory afterwards. PATH
filtering honours the underlying filesystem semantics too, so variations in
casing no longer leave behind duplicate entries when passthrough spies merge
their lookup paths.

Importing :mod:`cmd_mox.shim` no longer mutates ``sys.path`` or
``sys.modules``. The bootstrap that prefers stdlib modules over editable
installs runs only when the shim entrypoint executes. When shim helpers are
reused directly, ``cmd_mox._shim_bootstrap.bootstrap_shim_path()`` should be
called during setup first.

Shim bootstrap removes only entries that would shadow the package directory or
that mark an editable install. It keeps every other entry, including one it
cannot resolve. An unresolvable entry stays on ``sys.path`` and shim startup
continues instead of aborting.

Explicit decisions in a test module (for example, when using the context
manager API) can use the helper re-exported from the package:

```python
from cmd_mox import skip_if_unsupported

skip_if_unsupported()
```

`skip_if_unsupported` defers to `pytest.skip` on unsupported platforms.
`cmd_mox.is_supported()` returns a boolean for a gated code path. The
host-classification table is currently empty, so every recognized host is
reported as supported. The helpers classify hosts; they do not probe runtime
capabilities.

The `CMD_MOX_PLATFORM_OVERRIDE` environment variable (also exported as
`PLATFORM_OVERRIDE_ENV`) and the helpers' `platform` argument are deprecated.
They change only support classification. They never selected shim generation or
the IPC transport: `IS_WINDOWS`, derived from `os.name`, makes those choices.
Both inputs still work, but each emits a `DeprecationWarning` and will be
removed in a future release. See
[design decision 8.13](./python-native-command-mocking-design.md#813-design-decisions-for-the-platform-override).

To test an unsupported host, monkeypatch
`cmd_mox.platform._UNSUPPORTED_PLATFORMS` with a `(prefix, reason)` entry, or
patch the helper under test. To inspect Windows launchers on another host
without executing them, patch `cmd_mox._path_utils.IS_WINDOWS`; the unit tests
use that approach.

The cmd-mox test suite also uses the `pytest.mark.requires_unix_sockets` marker
for scenarios that need to bind a Unix domain socket. Marking these tests keeps
them green on platforms (or CI sandboxes) that disallow Unix sockets entirely.

## Basic workflow

CmdMox follows a strict record → replay → verify lifecycle. First declare
expectations, then run the code under test with the shims active, and finally
verify that interactions matched what was recorded.

The three phases are defined in the design document:

1. **Record** – describe each expected command call, including its arguments
   and behaviour.
2. **Replay** – run the code under test while CmdMox intercepts command
   executions.
3. **Verify** – ensure every expectation was met and nothing unexpected
   happened.

With pytest's default `cmd_mox` fixture, replay begins before the test body and
verification runs during teardown (see [Getting started](#getting-started)).
Declare expectations and exercise the code without calling `replay()` or
`verify()` manually:

```python
def test_clone_repo(cmd_mox):
    cmd_mox.mock("git").with_args("clone", "repo").returns(exit_code=0)
    my_tool.clone_repo("repo")
```

Calling `replay()` while the controller context is active and in the replay
phase is an idempotent no-op. A manually managed controller with the default
`verify_on_exit=True` verifies when its context exits and enters the verify
phase; a later `replay()` raises `LifecycleError`. With `verify_on_exit=False`,
the context exits while the controller is still in replay, so a later call
raises `LifecycleError` with the current phase reported as `replay`.

For manual lifecycle control, disable automatic replay and verification with
one of these settings:

- Run pytest with `--no-cmd-mox-auto-lifecycle`.
- Set `cmd_mox_auto_lifecycle = false` in the pytest configuration.
- Mark a test with `@pytest.mark.cmd_mox(auto_lifecycle=False)`.
- Pass `False` or `{"auto_lifecycle": False}` as an indirect `cmd_mox` fixture
  parameter.

With automatic lifecycle disabled, the phases can be called explicitly:

```python
def test_manual_lifecycle(cmd_mox):
    cmd_mox.mock("git").with_args("clone", "repo").returns(exit_code=0)
    cmd_mox.replay()
    my_tool.clone_repo("repo")
    cmd_mox.verify()
```

## Stubs, mocks and spies

Use the controller to register doubles:

```python
cmd_mox.stub("ls")
cmd_mox.mock("git")
cmd_mox.spy("curl")
```

- **Stubs** provide canned responses without strict checking.
- **Mocks** enforce exact usage during verification.
- **Spies** record every call for later inspection and can behave like stubs.

Each call returns a `CommandDouble` that offers a fluent DSL to configure
behaviour.

Mocks report a call that cannot match its expectation during `verify()` by
default, except when the call supplies a conflicting `with_env()` value, which
fails immediately. Set `fail_fast=True` on the controller, or enable the pytest
option described in [Running tests](#running-tests), to answer such a call with
exit status `1` and a `No mock expectation matches: ...` diagnostic instead.
The call is still recorded, so verification reports it too. Stubs and spies are
unaffected.

## Defining expectations

Combine methods to describe how a command should be invoked:

```python
cmd_mox.mock("git") \
    .with_args("clone", "https://example.com/repo.git") \
    .returns(exit_code=0)
```

Each command name maps to one double, and each double accepts one argument
expectation. Repeating `with_args()` or `with_matching_args()`, or mixing both
methods, raises `ExpectationConfigurationError` with the existing and attempted
expectation configurations, with sensitive option values redacted. The error
points to the `runs()` handler pattern for commands with several distinct calls.

Diagnostics that print environment values or structured command arguments mask
sensitive ones with the single `<redacted>` token while leaving key and option
names visible. That applies to conflict errors from `UnexpectedCommandError`,
verifier failures, spy assertion messages, replay diagnostics, and the `repr`
of an `Invocation`. Environment masking uses the same key vocabulary as
recording redaction, so segment-style names such as `DB_PWD`, `GITHUB_KEY`, and
`DOCKER_AUTH_CONFIG` are masked along with the `*_SECRET`, `*_TOKEN`,
`*_PASSWORD`, and `*_API_KEY` families. Argument masking covers
credential-bearing options and headers, URL userinfo, credential-named query
parameters, and embedded `KEY=value` assignments. Matching and recorded data
stay raw; only the rendered message changes. A message that names no sensitive
key or argument is unchanged. Both checks are coarse heuristics, and other
exposures, such as interpolating a `Response` or `Expectation` directly, are
outside this guarantee; the
[design document](python-native-command-mocking-design.md#994-environment-values-in-error-diagnostics)
lists the remaining exclusions.

Argument matchers support flexible matching. Each position accepts a literal
string, which must match exactly, or a comparator:

```python
from cmd_mox import Regex, Contains

cmd_mox.mock("curl") \
    .with_matching_args(Regex(r"--header=User-Agent:.*"), Contains("example"))
```

The design document lists the available comparators:

- `Any`
- `IsA`
- `Regex`
- `Contains`
- `StartsWith`
- `Predicate`

Each comparator is a callable that returns `True` on match, and literal strings
and comparators can be mixed freely. `with_matching_args` expects one matcher
per element of `argv[1:]`; the program name at `argv[0]` is excluded. Passing
any other value, such as an integer, raises `ExpectationConfigurationError`
naming the zero-based position and the value's type.

`with_stdin` accepts either an exact string or a predicate
`Callable[[str], object]` for flexible input checks. The predicate's result is
coerced with `bool`, and an exception raised by the predicate counts as a
non-match.

### Argument matchers (comparators)

CmdMox ships with a small set of matcher objects for `with_matching_args`. Each
position accepts a literal string for exact equality or a callable
(`Callable[[str], bool]`) for flexible matching. Literal strings and
comparators can be mixed freely, and custom predicates can be used alongside
the built-ins. Use `with_args()` when every argument is an exact literal.

- `Any` – matches any single argument.

  ```python
  from cmd_mox import Any

  cmd_mox.mock("git").with_matching_args("clone", Any()).returns(exit_code=0)
  ```

- `IsA(typ)` – matches arguments convertible to `typ` (for example `int`).

  ```python
  from cmd_mox import IsA

  cmd_mox.mock("tool").with_matching_args("--count", IsA(int)).returns()
  ```

- `Regex(pattern)` – matches when a regular expression search succeeds. The
  search is unanchored; use `^` and `$` to require a full match.

  ```python
  from cmd_mox import Regex

  cmd_mox.mock("curl").with_matching_args(Regex(r"^https://")).returns()
  ```

- `Contains(substring)` – matches when `substring` is present.

  ```python
  from cmd_mox import Contains

  cmd_mox.mock("echo").with_matching_args(Contains("hello")).returns()
  ```

- `StartsWith(prefix)` – matches when an argument begins with `prefix`.

  ```python
  from cmd_mox import StartsWith

  cmd_mox.mock("tool").with_matching_args(StartsWith("--flag=")).returns()
  ```

- `Predicate(func)` – wraps a custom callable and uses its truthiness.

  ```python
  from cmd_mox import Predicate

  cmd_mox.mock("tool").with_matching_args(Predicate(lambda v: v.endswith(".txt"))).returns()
  ```

## Running tests

Typical pytest usage looks like this:

```python
def test_clone(cmd_mox):
    cmd_mox.mock("git").with_args("clone", "repo").returns(exit_code=0)

    my_tool.clone_repo("repo")
    # No explicit replay() or verify() calls required.
```

The context manager interface is available when pytest fixtures are not in play:

```python
with CmdMox() as mox:
    mox.stub("ls").returns(stdout="")
    mox.replay()
    subprocess.run(["ls"], check=True)
```

If replay aborts—whether because the code under test raised an exception or an
interrupt arrived—`CmdMox` tears down the environment before surfacing the
original error. The controller catches interruptions during replay startup,
stops the IPC server, removes the shim directory (and its socket), and restores
`PATH` before re-raising, so temporary artefacts do not leak between tests.

The pytest plugin exposes fail-fast mock handling through several configuration
sources. The most specific setting wins: an indirect fixture parameter, then a
`@pytest.mark.cmd_mox` marker, then the command-line option, then the ini
default.

```python
@pytest.mark.cmd_mox(fail_fast=True)
def test_rejects_bad_call(cmd_mox):
    ...
```

```ini
[pytest]
cmd_mox_fail_fast = true
```

```bash
pytest --cmd-mox-fail-fast
pytest --no-cmd-mox-fail-fast
```

An indirect parameter may be a boolean, which keeps its historical meaning of
setting only `auto_lifecycle`, or a dictionary containing `auto_lifecycle`,
`fail_fast`, or both:

```python
@pytest.mark.parametrize(
    "cmd_mox", [{"auto_lifecycle": True, "fail_fast": True}], indirect=True
)
def test_combined(cmd_mox):
    ...
```

A dictionary with neither key raises `TypeError`; unrecognized extra keys are
ignored.

## Parallel execution and isolation

CmdMox test runs are isolated even when executed in parallel with
``pytest-xdist`` or other multiprocessing strategies. Every controller instance
creates its own temporary shim directory via ``tempfile.mkdtemp`` and the IPC
socket lives inside that directory (`ipc.sock`). The pytest plugin further
decorates the directory prefix with the worker ID and process ID so concurrent
workers never clash on shared filesystems. When the fixture tears down the
environment manager removes the directory, ensuring sockets and shims do not
leak between tests.

To verify that the test suite behaves correctly in parallel, run pytest with
multiple workers:

```bash
pytest -n auto
```

On Windows the dedicated smoke workflow that powers CI can be run via the
Makefile:

```bash
make windows-smoke
```

The target captures IPC debug output in `windows-ipc.log`, facilitating
attachment of shim diagnostics to CI artefacts or reproduction of
Windows-specific issues locally.

Each test continues to receive an independent ``cmd_mox`` fixture; the
environmental changes are scoped to the worker process, so tests cannot observe
one another's shims or sockets. When controllers are constructed manually
outside pytest, the same pattern should be followed—instantiate a new
``cmd_mox.CmdMox`` per test case so that every run receives its own environment
manager.

## Spies and passthrough mode

Spies expose `invocations` (a list of `Invocation` objects) and `call_count`
during and after replay, making it easy to inspect what actually ran:

```python
def test_spy(cmd_mox):
    spy = cmd_mox.spy("curl").returns(stdout="ok")
    run_download()
    assert spy.call_count == 1
```

Every dispatch path that reaches recording, including a replay match, applies
the same per-double recording rule: mocks and spies append the invocation to
`invocations`, while stubs do not. A strict replay mismatch raises before
recording, so it leaves no history.

A spy stays observational unless you configure a count explicitly with
`times(count)` or its spy-flavoured alias `times_called(count)`. Either call
makes `verify()` enforce that the spy was invoked exactly that many times:
fewer calls raise `UnfulfilledExpectationError`, and more calls raise
`UnexpectedCommandError`. Without an explicit count the spy's total is not
checked, so `spy.call_count` and the assertion helpers remain the way to check
ad hoc expectations. Ordering is the exception: an `in_order()` spy is expanded
to its count (one by default) by the order check, so it must be invoked exactly
that many times in sequence even without `times()`.

For multiple distinct calls to one command, use a handler that selects a
response from `invocation.args`. The `spy.invocations` list preserves the call
sequence for assertions. Handler exceptions become command failures rather than
pytest exceptions, so record unmatched arguments for an explicit assertion:

```python
unexpected_calls: list[list[str]] = []

def handle_cargo(invocation):
    match invocation.args:
        case ["nextest", "--version"]:
            return "", "", 0
        case ["metadata", *_]:
            return '{"packages": []}', "", 0
        case ["nextest", "run", *_]:
            return "", "", 100
        case unexpected:
            unexpected_calls.append(unexpected)
            raise AssertionError(f"Unexpected cargo arguments: {unexpected}")


cargo = cmd_mox.spy("cargo").runs(handle_cargo)
run_gate_script()
assert not unexpected_calls, f"Unexpected cargo arguments: {unexpected_calls}"
# These example invocations have no extra metadata or run arguments.
assert [invocation.args for invocation in cargo.invocations] == [
    ["nextest", "--version"],
    ["metadata"],
    ["nextest", "run"],
]
```

Plumbum snapshots `os.environ` when imported, so commands launched through
Plumbum can miss the shim on `PATH` and the IPC address installed by replay.
This can appear as `0 invocations recorded` or malformed JSON on the server.
With the pytest plugin's default automatic lifecycle, declare expectations
before the test body; the plugin replays before the body begins. Overlay the
live environment around the Plumbum call:

```python
import os

from plumbum import local

def test_with_plumbum(cmd_mox):
    spy = cmd_mox.spy("tool").returns(stdout="ok")
    with local.env(**os.environ):
        run_with_plumbum()
    assert spy.invocations
```

Tests that disable automatic lifecycle must call `replay()` before entering
`local.env(**os.environ)` and call `verify()` after exercising the code.

A spy can also forward to the real command while recording everything:

```python
mox.spy("aws").passthrough()
```

This "record mode" is helpful for capturing real interactions and later turning
them into mocks. During passthrough, the IPC server sends the shim a
`PassthroughRequest` containing the original `PATH` and any
expectation-specific environment overrides. The shim resolves and runs the real
command, then reports the captured `stdout`, `stderr`, and `exit_code` back to
the server before the call returns. The calling process therefore observes the
genuine behaviour while CmdMox records the interaction for later assertions.

For integration tests that need deterministic control over which executable a
passthrough spy invokes, set ``CMOX_REAL_COMMAND_<NAME>`` in the shim
environment. When present, the shim bypasses the PATH lookup and executes the
absolute path specified by the variable. This override is intended solely for
tests—production scenarios should allow the shim to resolve commands from the
original ``PATH`` to avoid masking misconfigurations.

Spies provide assertion helpers inspired by `unittest.mock` that can be called
in the test body or after verification:

```python
spy.assert_called()
spy.assert_called_with("--silent", stdin="payload")
# or, to ensure the spy never executed:
spy.assert_not_called()
```

These methods raise `AssertionError` when a spy's expectations are not met.
Calling one on a stub or mock is a usage error rather than a failed assertion:
it raises `TypeError` naming the method and stating that it is only valid for
spies.

`CommandDouble` is a plain class that declares every fluent method explicitly
and uses `__slots__`. Unknown attributes raise `AttributeError`, so a misspelt
method such as `assert_caled()` fails as an ordinary attribute error rather
than returning a typing-only placeholder. Instances reject attributes the class
does not declare, and they have no `__dict__`. The slots also omit
`__weakref__`, so `weakref.ref(double)` raises `TypeError`; hold a strong
reference instead.

## IPC payload migration

`Invocation`, `Response`, `PassthroughRequest`, and `PassthroughResult` remain
available from `cmd_mox.ipc`. Their JSON conversion methods have moved to
functions in `cmd_mox.ipc.wire`. Callers using those methods must update their
code as follows:

| Previous call                    | Replacement function                |
| -------------------------------- | ----------------------------------- |
| `invocation.to_dict()`           | `invocation_to_payload(invocation)` |
| `response.to_dict()`             | `response_to_payload(response)`     |
| `Response.from_payload(payload)` | `response_from_payload(payload)`    |
| `request.to_dict()`              | `passthrough_to_payload(request)`   |
| `result.to_dict()`               | `passthrough_to_payload(result)`    |

_Table: Replacements for removed IPC payload conversion methods._

Import the replacement functions from `cmd_mox.ipc.wire` when mapping these
values to or from IPC payloads. The domain classes no longer perform JSON
conversion themselves.

Decoding is strict. `response_from_payload(payload)` is retained as a
compatibility alias for `decode_response(payload)`; both validate every field
and raise `cmd_mox.ipc.wire.WireFormatError` for a wrong type, a missing or
unknown field, or a malformed `passthrough` directive. An invalid directive is
never treated as an ordinary response, so the shim exits non-zero instead of
skipping the real command. `request_from_payload` and the
`json_utils.validate_invocation_payload` / `validate_passthrough_payload`
aliases have been removed; use `decode_invocation`,
`decode_passthrough_result`, or `decode_passthrough_request`. Error messages
name only a field path and an expected type, so they do not disclose payload
values. The shared JSON loader rejects duplicate object keys at every depth and
treats oversized integers or excessive nesting as a bounded parse failure, so a
malformed reply cannot silently replace a validated value.

## Recording sessions (fixture capture)

A `RecordingSession` captures passthrough spy interactions and persists them as
versioned JSON fixture files. This is the foundation for Record Mode: run
commands against real systems once, then replay the recorded interactions in
future test runs without external dependencies.

### Creating a recording session

```python
from pathlib import Path
from cmd_mox.record import RecordingSession

session = RecordingSession(
    Path("fixtures/git_clone.json"),
    env_allowlist=["GIT_AUTHOR_NAME", "GIT_COMMITTER_EMAIL"],
)
```

The `env_allowlist` parameter names environment variable keys to keep in every
recording from this session, even if they would otherwise be filtered. A key is
kept only when it is present in the environment and is not a CmdMox internal
key.

### Lifecycle: start, record, finalize

A session follows a strict lifecycle:

```python
session.start()                              # Begin the session
session.record(invocation, response)         # Capture an interaction
session.record(invocation2, response2)       # Capture another
fixture = session.finalize()                 # Persist and return FixtureFile
```

- `start()` initializes the session timestamp. Calling `record()` before
  `start()` raises `LifecycleError`.
- `record(invocation, response, *, duration_ms=0, explicit_keys=None)` appends
  a recording with auto-incrementing sequence numbers and filtered environment
  variables. The optional `duration_ms` parameter records execution timing, and
  `explicit_keys` names keys requested through `.with_env()`. Such keys
  override the system-key and sensitive-name exclusions but never the
  CmdMox-internal exclusion, and are recorded only when present in the
  invocation environment.
- `finalize()` writes the fixture to disk and returns the `FixtureFile`. It
  is idempotent: calling it again returns the same object. Calling `record()`
  after `finalize()` raises `LifecycleError`.
- Finalizing a session that was never started raises `LifecycleError` and
  writes nothing, so an unstarted session cannot replace an existing fixture
  with an empty one.

### Record safely from several threads

A session may be shared by threads that record passthrough results while
another thread finalizes it:

- `finalize()` is serialized. When the save succeeds, concurrent calls write
  one fixture and every caller receives the same `FixtureFile`. A failed write
  leaves the session finalized but uncached, so a later call builds and writes
  again.
- Scrubbers run outside the session lock. A scrubber may therefore call back
  into the session, for example to read `is_started` or `fixture_path`, without
  deadlocking, and independent scrubs may run concurrently. Implementations
  must be thread-safe when one session is shared.
- The session assigns `sequence` after the scrubber returns, in append order.
  The provisional sequence a scrubber receives is a placeholder that the
  session replaces, so a scrubber cannot choose or reorder sequences. Raising
  from `scrub()` discards the recording and consumes no sequence number.
- If another thread finalizes while a scrub is in flight, that pending
  recording is rejected with `LifecycleError` instead of being appended to a
  fixture that has already been written.

### Limit which commands are recorded

Pass `command_filter=` to record only named commands. A string matches one
command; a list matches any of its entries. Matching ignores case, so a filter
of `"GIT"` records `git`, `Git` and `GIT`, and filter entries are normalized
when the session is constructed.

- `command_filter=None` and `command_filter=[]` disable filtering: every
  invocation is recorded.
- An empty-string entry (`command_filter=""` or `[""]`) is a real filter. It
  matches only the empty command name, not every command.

```python
session = RecordingSession(
    Path("fixtures/git.json"),
    command_filter=["git", "gh"],
)
```

### Decide what a recording keeps

Fixtures are meant to be committed, so a recording keeps only a small, portable
subset of the process environment. Filtering applies these rules in order:

1. **CmdMox internals are never recorded.** `CMOX_*` and `CMD_MOX_*` keys are
   dropped even when allowlisted or requested through `.with_env()`.
2. **Allowlisted and explicitly requested keys are kept.** A key on
   `env_allowlist`, or one named by `.with_env()` for that invocation, is
   recorded whenever it is present in the environment.
3. **System and sensitive keys are dropped.** `PATH`, `HOME`, `USER`,
   `SHELL`, `SSH_AUTH_SOCK`, `GPG_AGENT_INFO`, and sensitive keys are excluded.
   A key is sensitive when it contains `SECRET`, `TOKEN`, `API_KEY`, or
   `PASSWORD` anywhere, regardless of case. It is also sensitive when a segment
   starting at the key's beginning, after `_`, or after `-` is `KEY`, `TOKEN`,
   `SECRET`, `PASSWORD`, `PASSPHRASE`, `PASS`, `PWD`, `CREDENTIAL`, or
   `CREDENTIALS`, optionally with an `API` prefix, or is `AUTH_CONFIG` or
   `AUTHENTICATION_CONFIG`. That segment must end at `_`, `-`, `=`, `:`, a
   digit, or the end of the key. So `TOKENIZER_MODE` is excluded by the
   substring rule, while `GITHUB_KEY` and `DOCKER_AUTH_CONFIG` are excluded by
   the segment rule.
4. **Known command prefixes are kept.** The whole command name selects a
   prefix: `git` keeps `GIT_*`, `aws` keeps `AWS_*`, `docker` keeps `DOCKER_*`,
   `npm` keeps `NPM_*`, `pip` keeps `PIP_*`, `cargo` keeps `CARGO_*`, and
   `rustc` keeps `RUSTC_*`. `go` is the exception: it uses an exact list of
   documented Go variables (`GOPATH`, `GOFLAGS`, `GOOS`, and so on) because a
   bare `GO` prefix would also capture unrelated names such as
   `GOOGLE_CLOUD_PROJECT`. Other `GO*` names and `CGO_*` names are not recorded
   unless allowlisted. Lookup is exact and case-insensitive; paths such as
   `/usr/bin/git` and `git.exe` are not normalized and therefore gain no prefix.
5. **Everything else is dropped.** In particular, a command with no known
   prefix records no unrequested environment keys, so host names, user paths,
   tool caches and agent session identifiers held in the environment do not
   reach `env_subset`. This guarantee covers the environment only: recorded
   `stdin`, `stdout` and `stderr` still contain whatever the command received
   or printed, which can include host paths. Review those fields, or apply a
   scrubber, before committing a fixture.

`.with_env()` keys are captured automatically for the passthrough request that
declared them, including keys whose names would otherwise look sensitive. Use
`env_allowlist` for keys that every recorded invocation of the session should
keep. A key on either list is recorded only when it is present in the
environment, and never when it is a CmdMox internal key.

Scrubbers are a separate, value-level control: pass `scrubber=` to
`RecordingSession(...)` for manual sessions, or to `CommandDouble.record(...)`
for automatic recording, to rewrite `RecordedInvocation` fields before
persistence.

Strict replay, the default, requires every recorded `env_subset` pair to be
present in the live invocation. Recording only portable keys is what lets a
fixture recorded on one machine match on another or in CI. If strict matching
is too strong for a particular fixture, replay with `strict=False`, but prefer
re-recording with a narrower environment.

Existing fixtures are unaffected by the narrower `go` rule: the fixture loader
does not re-filter a stored `env_subset`, so recordings made before this change
keep the variables they captured, and strict replay continues to match them.
Only new `go` recordings omit non-Go `GO*` names.

### Fixture file format

Fixtures are stored as JSON with a versioned schema:

```json
{
  "version": "1.0.0",
  "metadata": {
    "created_at": "2025-01-15T10:30:00+00:00",
    "cmdmox_version": "0.2.0",
    "platform": "linux",
    "python_version": "3.12.0"
  },
  "recordings": [
    {
      "sequence": 0,
      "command": "git",
      "args": ["status"],
      "stdin": "",
      "env_subset": {"GIT_AUTHOR_NAME": "Test User"},
      "stdout": "M file.py\n",
      "stderr": "",
      "exit_code": 0,
      "timestamp": "2025-01-15T10:30:01+00:00",
      "duration_ms": 42
    }
  ],
  "scrubbing_rules": []
}
```

Fixture files can be loaded and round-tripped:

```python
from cmd_mox.record import FixtureFile

fixture = FixtureFile.load(Path("fixtures/git_clone.json"))
assert fixture.version == "1.0.0"
assert len(fixture.recordings) == 1
```

#### Durability and permissions

Fixture saves are atomic on POSIX: CmdMox serializes the document, writes it to
a hidden sibling temporary file, flushes it to stable storage, and renames it
over the destination. A reader therefore sees either the previous complete
fixture or the new one, never a partial document. On Windows the replacement is
a single metadata operation, but it is not documented as atomic.

A save that fails before the rename leaves the previous fixture byte-for-byte
intact. An ordinary exception after the rename, while synchronizing the
directory, raises `AtomicWriteError` with `target_replaced` true: the new
fixture is already in place and is not rolled back, because only durability is
in doubt. An interrupt such as `KeyboardInterrupt` propagates unchanged after
the same clean-up.

New fixtures are owner-only (`0o600`) on POSIX, whatever the process umask,
because fixture contents can include environment-derived values and command
output. Git tracks only the execute bit, so committed fixtures are unaffected.
Fixture bytes always use LF newlines on every platform, so a Windows checkout
writes the same Git-friendly bytes as a POSIX one.

A failed save raises `AtomicWriteError`, an `OSError` subclass that names the
target, the stage that failed, and whether the target had already been
replaced. Catch it when a test must report whether the previous fixture is
still usable.

Saves also create missing parent directories. Only the target's own directory
is synchronized, so crash durability is not promised for an ancestor directory
chain that the same save created.

If the process is killed hard (`SIGKILL`, the out-of-memory killer, or
`pytest-timeout`'s thread method), one orphaned temporary file can remain
beside the fixture. Its name is dot-prefixed and ends in `.tmp`, but a long
fixture name is truncated in the prefix, so the fixture name may not appear. Add
`.*.tmp` to `.gitignore` so such a file is never committed. A sweep of orphans
is planned for roadmap item `14.2`.

### Schema versioning and migration

Fixture files use the numeric semantic-version core `MAJOR.MINOR.PATCH` in the
`version` field. CmdMox parses it into a `(major, minor, patch)` tuple. Legacy
two-component values such as `1.0` remain accepted with an implicit patch of
zero and are normalized to `1.0.0`. This compatibility is one-way: older CmdMox
releases that require exactly two components cannot read fixtures written with
a three-component version.

Three-component versions use ASCII digits without leading zeroes in each
component. Legacy two-component versions require ASCII digits in each
component: leading zeroes such as `01.0` remain valid, but signs (`+1.0`,
`-0.0`), underscores (`0_1.0`), internal whitespace (`1. 2`) and non-ASCII
digits (`١.٠`) are rejected with `ValueError`.

CmdMox automatically migrates older fixture files to the current schema when
loading via `FixtureFile.load()` or `FixtureFile.from_dict()`. Minor and patch
differences within the same major version are tolerated—for example, a `1.1.0`
fixture loads correctly into `1.0.0` code because unknown fields are ignored. A
higher major version with no registered migration path raises `ValueError`.

### Fixture schema validation

Fixture loading validates the 1.0.0 schema strictly. A key written by the 1.0.0
schema is required unless it is `metadata.test_module`,
`metadata.test_function` or `scrubbing_rules[].description`, which may be
absent or `null`. Integers must be integers (booleans and fractional numbers
are rejected), `args` and `applied_to` must be arrays of strings, and
`env_subset` must map strings to strings. Unknown keys are ignored, including
`$schema`.

`version` is a separate exception. A fixture that omits it is treated as a
legacy `0.0.0` document and migrated forward, so the key is not required. An
explicit non-string `version` is still rejected.

Malformed values raise `ValueError` with a path, for example
`Invalid fixture schema: recordings[0].stdout: expected str, got NoneType`. A
fixture that omits a required key — including `recordings`, `scrubbing_rules`,
`applied_to`, or an invocation field such as `stdin` — now fails to load
instead of relying on a former default; add the key to the fixture. See the
[fixture validation policy](python-native-command-mocking-design.md#934-fixture-validation-policy)
in the design document for the complete rules.

## Automatic recording with `.record()`

The `CommandDouble.record()` fluent method connects passthrough spies to
recording sessions automatically. Instead of manually creating and managing a
`RecordingSession`, call `.record()` on a passthrough spy:

```python
def test_git_clone(cmd_mox):
    spy = cmd_mox.spy("git").passthrough().record("fixtures/git_clone.json")
    # ... run code that invokes git ...
    # Fixture is written automatically during verify()
```

Each passthrough invocation is captured by the `PassthroughCoordinator` and
persisted to the fixture file when `verify()` is called. When
`verify_on_exit=True` (the default for manually managed controllers), the
context manager calls `verify()` automatically on exit. A manually managed
controller with `verify_on_exit=False` requires an explicit `verify()` call to
write fixtures. The pytest plugin calls `verify()` during teardown when its
automatic lifecycle is enabled, so fixture-backed recordings need no explicit
verification call.

Each recording written by `.record()` carries the real command's wall-clock
duration in integer milliseconds. The `PassthroughCoordinator` measures the
interval from when it issues the passthrough directive to when the shim's
result arrives, so the value includes the IPC round trip as well as the command
itself. Durations are non-negative; a clock that moves backwards is clamped to
zero.

### Record parameters

The `record()` method accepts optional parameters for controlling what is
recorded:

```python
import dataclasses as dc

from cmd_mox.record.fixture import RecordedInvocation


class RedactSecrets:
    """Scrubber that replaces secret values in stdout."""

    def scrub(self, recording: RecordedInvocation) -> RecordedInvocation:
        return dc.replace(recording, stdout=recording.stdout.replace("AKIA", "****"))


spy = cmd_mox.spy("aws").passthrough().record(
    "fixtures/aws_s3.json",
    scrubber=RedactSecrets(),                      # sanitize sensitive data
    env_allowlist=["AWS_REGION", "AWS_PROFILE"],   # include these env vars
)
```

- **`fixture_path`** (`str | Path`): destination for the fixture JSON file.
- **`scrubber`** (`Scrubber | None`): optional scrubber instance for sanitizing
  recordings before persistence. When `None` (the default), no scrubbing is
  applied.
- **`env_allowlist`** (`list[str] | None`): environment variable keys to keep
  in recordings, in addition to any keys from a known command prefix. A key is
  kept only when it is present in the environment and is not a CmdMox internal
  key.

### Record validation

Calling `record()` without first calling `passthrough()` raises `ValueError`:

```python
# This raises ValueError: "record() requires passthrough(); call it first"
cmd_mox.spy("git").record("fixtures/git.json")
```

## Replay sessions (fixture replay)

A `ReplaySession` is the counterpart to `RecordingSession`. Where recording
captures real command interactions to fixture files, replay loads those
fixtures and uses them to respond to invocations without executing real
commands. This enables fast, deterministic tests from previously captured
interactions.

## Automatic replay with `.replay()`

The `CommandDouble.replay()` fluent method attaches a loaded replay fixture to
a spy during test setup. This keeps fixture validation close to the test code
that declares the double:

```python
def test_git_clone(cmd_mox):
    spy = cmd_mox.spy("git").replay("fixtures/git_clone.json")
    # ... run code that invokes git ...
```

Calling `.replay()` loads the fixture immediately. Missing files, malformed
JSON, and schema-version errors therefore fail the test during setup rather
than later during command execution.

Once replay mode is active on the controller, CmdMox consults the attached
replay session before the spy's normal `.returns(...)` or `.runs(...)`
behaviour. When a fixture recording matches, the recorded `stdout`, `stderr`,
and exit code are returned, and the invocation still appears in both
`spy.invocations` and `cmd_mox.journal`.

### Parameters

- **`fixture_path`** (`str | Path`): path to the JSON fixture file to load.
- **`strict`** (`bool`): when `True` (default), replay uses strict matching.
  When `False`, replay uses fuzzy matching.

### Validation

The `.replay()` fluent API is currently limited to spies. It also cannot be
combined with passthrough mode because the two behaviours conflict:

```python
# This raises ValueError: "replay() is only valid for spies"
cmd_mox.mock("git").replay("fixtures/git.json")

# This raises ValueError: "replay() cannot be combined with passthrough()"
cmd_mox.spy("git").passthrough().replay("fixtures/git.json")
```

Calling `.replay()` more than once on the same double raises `RuntimeError`.
The attached session is available via the read-only `replay_session` property,
and `has_replay_session` reports whether a session has been attached.

If strict replay is enabled and no fixture recording matches the live
invocation, CmdMox raises `UnexpectedCommandError` immediately during command
handling. If fuzzy replay is enabled and no fixture recording matches, CmdMox
falls back to the spy's configured response or handler instead of raising.
Either way, `CmdMox.verify()` later calls `verify_all_consumed()` for every
attached replay session. Any fixture entries left unused at verify time raise
`VerificationError` unless the session was created directly with
`allow_unmatched=True`.

### Creating and loading a replay session

```python
from cmd_mox.record import ReplaySession

session = ReplaySession("fixtures/git_clone.json")
session.load()  # loads and validates the fixture from disk
```

The constructor accepts:

- **`fixture_path`** (`str | Path`): path to the JSON fixture file to load.
- **`strict_matching`** (`bool`): when `True` (default), matching requires
  command, args, stdin, and env_subset to match. When `False`, only command and
  args must match (fuzzy mode).
- **`allow_unmatched`** (`bool`): when `True`, `verify_all_consumed()` does
  not raise even if some recordings were not consumed. Defaults to `False`.

Calling `load()` a second time raises `LifecycleError`. Calling `match()` or
`verify_all_consumed()` before `load()` also raises `LifecycleError`.

### Fixture file encoding

Fixture files are JSON written and read as UTF-8, whatever the process locale,
and a leading UTF-8 byte order mark is tolerated. Malformed JSON and
undecodable bytes raise their usual `json.JSONDecodeError` and
`UnicodeDecodeError`. Field types are validated as described under
[fixture validation policy](python-native-command-mocking-design.md#934-fixture-validation-policy);
values are never coerced, so a hand-edited `exit_code: "1"` is rejected rather
than converted to `1`. The writer escapes non-ASCII values, so its output is
pure ASCII; a file whose bytes are raw non-ASCII UTF-8 loads here on any host,
but an older release reads it with the locale encoding, and a legacy file in
another single-byte encoding such as `cp1252` may fail to decode or decode to
different text, so it must be converted from that encoding. See the
[fixture encoding migration note](fixture-encoding-migration-note.md).

### Matching invocations

```python
from cmd_mox.ipc import Invocation

invocation = Invocation(
    command="git", args=["status"], stdin="", env={}
)
response = session.match(invocation)
if response is not None:
    print(response.stdout)  # the recorded stdout
```

`match()` searches the loaded recordings and returns a `Response` built from
the best-fit unconsumed recording. When multiple recordings qualify, the
matcher selects the most appropriate one deterministically based on stdin
exactness and environment specificity. Each matched recording is marked as
consumed and will not match again.

### Matching modes

**Strict mode** (default) requires all of the following to match:

- Command name (exact equality)
- Arguments (exact list equality)
- Standard input (exact string equality)
- Environment subset (every key-value pair in the recorded `env_subset` must
  be present in the invocation `env`; extra keys in the invocation are allowed)

**Fuzzy mode** (`strict_matching=False`) requires only:

- Command name (exact equality)
- Arguments (exact list equality)

Stdin and environment differences are ignored, which is useful when those
fields contain non-deterministic values such as timestamps or UUIDs.

A strict miss has one sharp edge. When the replay-backed double is reached
through the shim, the `UnexpectedCommandError` is turned into a command result:
the command exits with status 1 and prints
`No fixture recording matches: <command>` on stderr. `CmdMox.verify()` reports
nothing about that miss, because the invocation was never journalled.
Verification can still fail for another reason — a different recording left
unconsumed, or another verifier failing — and it passes only when every other
check passes too. A test that compares only the exit status therefore observes
the miss, while a test that calls `verify()` alone does not. Roadmap item
12.2.7 covers making `verify()` report these misses alongside unconsumed
recordings.

```python
# Fuzzy mode: matches on command + args only
session = ReplaySession("fixtures/git.json", strict_matching=False)
session.load()
```

### Best-fit selection

When a fixture contains multiple recordings with the same command and
arguments, the replay session selects the most appropriate match
deterministically:

**In strict mode**, all recordings must fully match (command, args, stdin, and
env_subset). When multiple recordings qualify, the matcher prefers the one with:

1. More matching environment pairs
2. Larger `env_subset` (indicating greater specificity)
3. Lower recording `sequence` value (if scores tie)
4. Earlier position in the fixture's `recordings` list (if `sequence` ties too)

**In fuzzy mode**, only command and args are required. Among qualifying
recordings, the matcher prefers the one with:

1. Exact stdin match (if stdin matches the invocation)
2. More matching environment pairs
3. Larger `env_subset`
4. Lower recording `sequence` value (if scores tie)
5. Earlier position in the fixture's `recordings` list (if `sequence` ties too)

The `sequence` tie-break compares recorded values, not list position, so a
reordered list does not change which recording is served first. The list order
only decides when the `sequence` values are equal.

This ensures that when the same command is recorded with different contexts
(for example, `git status` with and without environment variables), replay
selects the recording that best matches the live invocation rather than always
consuming the first compatible entry.

### Consumed-record tracking

Each successful `match()` call marks the matched recording as consumed.
Consumed recordings are skipped in subsequent `match()` calls. When the fixture
contains two identical recordings, the first call consumes the first recording
and the second call consumes the second.

### Verifying all recordings were consumed

```python
session.verify_all_consumed()
```

`verify_all_consumed()` raises `VerificationError` if any recording was not
consumed, listing the unconsumed recordings by index, command, and arguments.
`CmdMox.verify()` applies the same check automatically to replay-backed spies,
so attaching a fixture through `.replay()` means tests must consume every
recording before verification completes.

When `allow_unmatched=True`, `verify_all_consumed()` always succeeds regardless
of how many recordings remain unconsumed. This is useful for fixtures that
contain more recordings than a specific test exercises. The fluent `.replay()`
helper does not expose this opt-out; use `ReplaySession` directly when
partial-consumption verification is the intended behaviour.

## Pipelines and shell syntax

CmdMox intercepts individual executables by prepending shims to `PATH`. It does
not interpret shell syntax itself, so constructs like pipelines (`|`) and
input/output redirection (`>`, `<`) are handled by the shell. Pipeline tests
mock each command separately and execute the full command line with
`shell=True` so the shell wires stdout to stdin:

```python
def test_pipeline(cmd_mox):
    cmd_mox.mock("grep").with_args("foo", "file.txt").returns(stdout="c a b")
    cmd_mox.mock("sort").with_args("-r").with_stdin("c a b").returns(stdout="c b a")

    result = subprocess.run(
        "grep foo file.txt | sort -r",
        shell=True,
        text=True,
        capture_output=True,
        check=True,
    )

    assert result.stdout.strip() == "c b a"
```

### Wiring a tool to a shim by absolute path

Some tools accept a configured executable path instead of resolving a command
name through `PATH`. Examples include Git merge and diff drivers, `sudoers`
command rules, systemd unit settings, and continuous integration (CI)
configuration. Pass an `EnvironmentManager` to `CmdMox`, then use the launcher
under `env_mgr.shim_dir` as the absolute shim path in the tool's configuration.
`__enter__` creates the directory; `mox.replay()` creates launchers for
registered commands. The filename has a `.cmd` suffix on Windows and no suffix
on POSIX:

```python
import os
import subprocess

from cmd_mox import CmdMox, EnvironmentManager, Invocation


def handler(inv: Invocation) -> tuple[str, str, int]:
    return "", "", 0


env_mgr = EnvironmentManager()
with CmdMox(environment=env_mgr) as mox:
    spy = mox.spy("stub-merge-driver").runs(handler)
    mox.replay()

    assert env_mgr.shim_dir is not None
    shim = env_mgr.shim_dir / "stub-merge-driver"
    if os.name == "nt":
        shim = shim.with_suffix(".cmd")
    path_without_shims = os.pathsep.join(
        path
        for path in os.environ["PATH"].split(os.pathsep)
        if path != str(env_mgr.shim_dir)
    )
    subprocess.run(
        [str(shim), "O", "A", "B", "7", "p.py"],
        env=os.environ | {"PATH": path_without_shims},
        stdin=subprocess.DEVNULL,
        check=True,
    )
    assert spy.call_count == 1
```

The shim finds the IPC server through `CMOX_IPC_SOCKET`, so it records the
invocation even when called by absolute path and the shim directory is absent
from `PATH`. Setting the tool's executable to this path removes `PATH` order
from the result: a failed interception cannot silently fall through to a real
binary with the same name.

The process that starts the shim must receive `CMOX_IPC_SOCKET` and be able to
access the IPC endpoint. A launcher such as `sudo` or systemd may filter or
replace the environment, so configure it to pass this variable through and
preserve endpoint access. An absolute path alone is not sufficient when that
environment is missing; the shim exits with `IPC socket not specified`.

Shims read non-terminal standard input until EOF to populate
`Invocation.stdin`; terminal input is skipped. That capture is bounded by the
absolute budget a shim anchors from `CMOX_IPC_TIMEOUT` at start-up, on every
platform and for every kind of stream. A stream that has not reached EOF by the
deadline is abandoned: the shim discards any partial input, does not contact
the IPC server, writes
`IPC error: stdin read timed out after <timeout> seconds` to stderr, and exits
with status `1`. On Windows a blocked pipe read is interrupted with
`CancelSynchronousIo`, and the shim allows a short bounded grace (about one
second) for that read to unwind before it writes the diagnostic and exits.
`CMOX_IPC_TIMEOUT` therefore bounds how long the capture waits for input; the
diagnostic and process exit follow the cleanup, so the deadline is not an exact
process-exit time. Because the shim reads stdin before opening IPC, a stalled
stdin read cannot itself produce a server-side `IPC received malformed JSON`
error. If that error appears, it does not identify stdin as the cause. Pass
`stdin=subprocess.DEVNULL`, or otherwise close or redirect stdin, unless the
caller intends to supply input.

## Controller configuration and journals

`CmdMox` offers configuration hooks that surface through both the fixture and
the context-manager API:

- `verify_on_exit` (default `True`) automatically calls `verify()` when a replay
  phase ends inside a `with CmdMox()` block. Disable it for manual verification
  control. When enabled, verification still runs if the body raises; when both
  verification and the body fail, the verification error is suppressed so the
  original exception surfaces.
- `max_journal_entries` bounds the number of invocations retained in the public
  diagnostic `journal` (oldest entries are evicted FIFO when the bound is
  reached). The journal is exposed via `cmd_mox.journal`, a
  `collections.deque[Invocation]` recorded during replay. The bound applies
  only to that diagnostic view: verification uses a separate internal record,
  so eviction never weakens verification. A bounded controller also requires
  `in_order()` to be applied before a stub's first call.
- `lifecycle_hint` (default `None`) appends caller-provided guidance to
  `LifecycleError` messages for invalid phase transitions.
- `fail_fast` (default `False`) answers a mock call that definitely cannot
  match its expectation with exit status `1` and a
  `No mock expectation matches: ...` diagnostic on stderr instead of the
  configured response. The call is still recorded, so `verify()` reports it as
  `UnexpectedCommandError`. Only literal argument inequality, matcher arity,
  unequal literal string matchers, and literal stdin inequality are checked
  early; predicate and regex matchers, environment constraints, counts, and
  ordering remain verify-time checks. A conflicting value for a `with_env()`
  key already fails at invocation time, whether or not `fail_fast` is enabled.
  Stubs and spies are unaffected.

The journal is especially handy when debugging:

```python
exercise_system()
assert [call.command for call in cmd_mox.journal] == ["git", "curl"]
# Verification will run during fixture teardown.
```

The internal verification record retains every mock, spy, unregistered-command
and ordered-stub call for the whole replay, regardless of
`max_journal_entries`. Memory savings therefore apply mainly to stub calls;
mock and spy histories are unbounded in all cases. With an unbounded journal
every call is retained in completion order, so `in_order()` may be applied
after calls complete. A bounded controller omits unordered stub calls, so
`in_order()` must be applied to a stub before its first call; applying it later
raises `ExpectationConfigurationError`. Verification reads only its own
snapshot copies, so mutating `cmd_mox.journal`, including its order or its
entries, does not affect verification. Verification also records the double
each call was dispatched to, so a double registered later cannot claim an
earlier call: a call made without a double is reported as unexpected even if a
mock or stub for that command is registered afterwards. A bounded controller
still reports an unexpected call that has already been evicted from the journal:

```python
import shutil
import subprocess

with CmdMox(max_journal_entries=1) as cmd_mox:
    cmd_mox.register_command("rm")
    cmd_mox.stub("ok").returns()
    cmd_mox.replay()
    for name in ("rm", "ok"):
        subprocess.run([shutil.which(name)], stdin=subprocess.DEVNULL)
# Verification still raises UnexpectedCommandError for the evicted "rm" call.
```

To intercept a command without configuring a double—for example, to ensure it
is treated as unexpected—register it explicitly. Any invocation of a registered
command without a matching double will be reported as unexpected during
verification:

```python
cmd_mox.register_command("name")
```

CmdMox creates the shim at replay start (or immediately when registration
occurs during an active replay) so the command is routed through the IPC
server, even without a stub, mock, or spy. Shims are cleaned up automatically
during fixture teardown.

## Fluent API reference

The DSL methods closely mirror those described in the design specification. A
few common ones are:

- `with_args(*args)` – require exact arguments.
- `with_matching_args(*matchers)` – match arguments using literal strings
  (exact equality) or comparators.
- `with_stdin(data_or_matcher)` – expect specific standard input (`str`) or
  validate it with a predicate `Callable[[str], object]`; the result is coerced
  with `bool`, and an exception counts as a non-match. Shims read non-terminal
  standard input until EOF; terminal input is skipped. Close or redirect
  standard input when no input is intended. See the
  [shim path guidance](#wiring-a-tool-to-a-shim-by-absolute-path).
- `with_env(mapping)` – inject additional environment variables into the
  invocation. CmdMox merges the mapping into `Invocation.env`, which custom
  handlers read. Canned responses carry the mapping on their response
  environment, and passthrough commands receive it as an environment overlay.
  CmdMox does not mutate the test process's `os.environ`. When the caller
  already provides a different value for a key, CmdMox raises
  `UnexpectedCommandError` instead of overriding it.
- `returns(stdout="", stderr="", exit_code=0)` – static response using text
  values; CmdMox operates in text mode—pass `str` (bytes are not supported).
  Note: For binary payloads, prefer `passthrough()` or encode/decode at the
  boundary (e.g., base64) so handlers exchange `str`.
- `runs(handler)` – call a function to produce dynamic output. The handler
  receives an `Invocation`; `invocation.args` is a `list[str]` and
  `invocation.env` carries any `with_env()` overrides. The handler returns
  either a `(stdout, stderr, exit_code)` tuple or a `Response` instance. It
  runs in the test process on an IPC request-handler worker thread, not in the
  shim subprocess. Path arguments may be relative to the invoked command's
  working directory, but `Invocation` does not carry that directory. Opening a
  relative argument directly in the handler resolves it against the test
  process's working directory. Provide the invoking working directory
  separately or use absolute paths. For a Git merge handler, capture the
  invoking repository path as `repository` and compute the merged text as
  `result`; then write the target with
  `(repository / invocation.args[1]).write_text(result)`.

  Example:

  Without a `with_args` constraint, this double accepts any argument list, so
  both `tool run` and `tool run --fail` reach the handler.

  ```python
  def handler(invocation):
      match invocation.args:
          case ["run", "--fail"]:
              return "", "boom", 2
          case ["run", *_]:
              return "ok", "", 0
          case _:
              return "", "unexpected tool arguments", 1

  cmd_mox.spy("tool").runs(handler)
  ```

- `times(count)` – expect the command exactly `count` times. Verification
  enforces the count for mocks and for spies that set it explicitly. A stub
  does not record invocations, so the count check skips it; if the stub is also
  `in_order()`, the order check still expands it to `count` calls and enforces
  that total against the journal.
- `times_called(count)` – alias for `times` that emphasizes spy call counts.
  Configuring either method makes an otherwise observational spy's count
  verified; an uncounted spy's total is not checked, except that `in_order()`
  alone still enforces one call in sequence.

  `count` must be a non-negative `int`. Bools are rejected even though `bool`
  subclasses `int`, and floats, strings, and `None` are rejected too. Invalid
  counts raise `TypeError` (wrong type) or `ValueError` (negative) when the
  expectation is configured, before any replay, and leave the expectation's
  count unchanged. A zero count means the command must not be invoked at all:
  verification passes when it never ran and raises `UnexpectedCommandError` if
  it ran even once.

- `in_order()` – include this expectation in the ordered sequence.
  Expectation ordering is opt-in: expectations are unordered by default.
  `double.in_order()` and `double.expectation.in_order()` set the same flag;
  the double method additionally applies the bounded-journal guard eagerly.
  Verification uses double creation order, so toggling the flag never
  repositions a double.
- `any_order()` – remove the expectation from the ordered sequence without
  moving any other expectation. `double.any_order()` and
  `double.expectation.any_order()` are equivalent.
- An ordered expectation's `times(n)` count expands into `n` consecutive slots
  in the sequence.
- `passthrough()` – for spies, run the real command while recording it.
- `assert_called()`, `assert_not_called()`,
  `assert_called_with(*args, stdin=None, env=None)` – spy-only helpers for
  post-verification assertions; calling one on a stub or mock raises
  `TypeError`.

Refer to the [design document](./python-native-command-mocking-design.md) for
the full table of methods and examples.

## Using the IPC server directly

Most projects interact with the IPC server through `CmdMox`, but advanced
scenarios can instantiate `cmd_mox.ipc.IPCServer` themselves. The server
accepts optional callbacks for simple composition:

```python
from cmd_mox.ipc import IPCHandlers, IPCServer, Response

def handle(invocation):
    return Response(stdout="custom output")

handlers = IPCHandlers(handler=handle)

with IPCServer(socket_path, handlers=handlers):
    ...
```

Providing `passthrough_handler=` to `IPCHandlers` intercepts passthrough
completions in the same fashion. When no callbacks are supplied the server
keeps its default echo behaviour, so existing code continues to work unchanged.
A direct call to `handle_invocation()` or `handle_passthrough_result()` lets a
callback exception propagate unchanged. An IPC request returns a failure
response instead: its `stderr` carries the message and the dispatch record
reports the class as `error_category`. `KeyboardInterrupt` and `SystemExit`
always escape the request pipeline. See
[Passthrough handler failures](users-guide.md#passthrough-handler-failures). On
Unix, the server selects its threaded socket base when the backend first starts
and caches a successful selection for the process lifetime. It prefers
`socketserver.ThreadingUnixStreamServer` and falls back to combining
`socketserver.UnixStreamServer` with `socketserver.ThreadingMixIn`. If neither
class is available, starting the Unix server raises `RuntimeError`; the failed
selection is retried on a later start. Direct Unix-server use on Windows also
raises `RuntimeError`, while `CmdMox` selects the Windows named-pipe transport.
Request dispatch invokes the public `handle_invocation()` and
`handle_passthrough_result()` hooks. Subclass `IPCServer` when server behaviour
requires overriding those hooks:

```python
from cmd_mox.ipc import IPCServer, Invocation, PassthroughResult, Response

class CustomIPCServer(IPCServer):
    def handle_invocation(self, invocation: Invocation) -> Response:
        return Response(stdout=f"handled {invocation.command}")

    def handle_passthrough_result(self, result: PassthroughResult) -> Response:
        return Response(stdout=f"recorded {result.invocation_id}")

with CustomIPCServer(socket_path):
    ...
```

The same dispatch contract applies to both the Unix-domain-socket transport and
the Windows named-pipe transport. Use callbacks for simple composition and
subclassing for behaviour that requires overridden hooks.

Zero-byte reads, including Unix readiness-probe connections, are logged at
DEBUG and receive no reply; non-empty malformed JSON retains its error log. On
Unix, if a client disconnects while the server writes or flushes its reply, the
server logs the disconnect at DEBUG and returns without a traceback.

On Windows the transport can be forced explicitly by swapping `IPCServer` for
:class:`NamedPipeServer`; `CmdMox` selects it automatically based on
``os.name``.

Both transports emit bounded, structured observability events with correlation
identifiers. They also enforce the same resource bounds: one message may carry
at most 8 MiB, and at most 64 clients are served at once. On Unix an oversized
request is read only up to the limit, is not dispatched, and receives no
response frame; the server records a `read_size_rejected` connection event
carrying the observed byte count. A connection that arrives while 64 are
already in flight is closed without a response frame and recorded as a
`rejected` connection event. That refusal ends the connection, so a shim that
is refused fails rather than waiting; a later connection attempt is admitted
once a permit returns. The Windows named-pipe transport applies the same limits
with its own `ipc.named_pipe.worker` events and per-client read time. See the
[design document](./python-native-command-mocking-design.md) for the event
vocabulary, permit ownership, and the deadline differences between transports.
Unix backend selection also emits bounded startup events before a request
exists, so those records do not carry a correlation identifier.

Projects that rely on :class:`CallbackIPCServer` can still customize the
per-connection budget and the accept-loop poll interval by passing a
:class:`TimeoutConfig` dataclass:

```python
import os

from cmd_mox.ipc import (
    CallbackIPCServer,
    CallbackNamedPipeServer,
    IPCHandlers,
    TimeoutConfig,
    Response,
)

Server = CallbackNamedPipeServer if os.name == "nt" else CallbackIPCServer

def handle_passthrough(result):
    return Response(stdout=result.stdout, stderr=result.stderr, exit_code=result.exit_code)

server = Server(
    socket_path,
    handler=handle,
    passthrough_handler=handle_passthrough,
    timeouts=TimeoutConfig(timeout=1.5, accept_timeout=0.05),
)
```

`timeout` is the per-connection budget shared by a connection's request read
and its reply delivery. `accept_timeout` is the accept loop's poll interval on
both transports, and it never limits how long a client may take to connect. On
Unix it also bounds how quickly an idle `stop()` is noticed, so a large value
makes Unix shutdown correspondingly slower. The Windows accept wait is woken by
a stop event rather than by the interval expiring, so Windows shutdown does not
wait for it. Leaving it `None` derives it from `timeout`.

## Environment variables

CmdMox exposes two environment variables to coordinate shims with the IPC
server.

- `CMOX_IPC_SOCKET` – path to the Unix domain socket used by shims on POSIX
  systems. Entering an `EnvironmentManager` sets this automatically and
  `IPCServer.start()` refreshes it, so manual overrides are rarely needed. On
  Windows `EnvironmentManager.export_ipc_environment` still exports a logical
  socket path, and the IPC layer hashes that path into a deterministic named
  pipe so existing PATH-filtering logic keeps working. Shims exit with an error
  if the variable is missing.
- `CMOX_IPC_TIMEOUT` – communication timeout in seconds. When the IPC server
  starts under an active `EnvironmentManager`, the configured timeout is
  exported automatically (default `5.0`). A shim anchors one absolute budget
  from this value at start-up on both platforms, and every later step spends
  that budget rather than starting a fresh one. Standard-input capture is
  bounded by it: reaching the deadline ends the shim with the
  `IPC error: stdin read timed out ...` diagnostic and status `1` whatever the
  stream's kind. On Windows the cancelled handle read is given a short bounded
  grace (about one second) to unwind after the deadline, so the diagnostic and
  exit follow that cleanup rather than happening exactly on the deadline. What
  the capture leaves then covers connection to the IPC endpoint, sending the
  request, receiving the response, and reporting passthrough results. Running
  the real passthrough command is not interrupted, but its duration is charged
  to the same budget, so the report only starts if time remains. On Windows a
  request that expires mid-exchange may likewise take up to about one second to
  cancel and drain its overlapped I/O before the timeout is reported.

  On the server side, a connection's request read and its reply delivery share
  one per-connection `timeout` budget, so a slow reader cannot buy itself a
  second budget for the reply.

  A non-empty request that cannot be parsed or fails validation receives a
  bounded error response on stderr and exit status 1. An empty read, including
  a readiness probe that closes without sending a request, is treated as a
  closed connection and receives no response frame. Connection failures and
  timeout expiry produce a controlled `IPC error: ...` diagnostic on stderr and
  a non-zero exit. If passthrough reporting fails, the shim preserves the real
  command's non-zero exit status.

Most tests should rely on the fixture to manage these variables.

## Public API reference

<!-- api-reference:start -->

This section lists the symbols exported directly from `cmd_mox` (the package
top-level). It mirrors `cmd_mox.__all__` so consumers can quickly find the
supported surface area without navigating modules.

### Controller and test doubles

- `CmdMox` – controller implementing record → replay → verify.
- `CommandDouble` – the fluent test-double object returned by factory methods.
- `StubCommand` – stub double type (returned by `CmdMox.stub()`).
- `MockCommand` – mock double type (returned by `CmdMox.mock()`).
- `SpyCommand` – spy double type (returned by `CmdMox.spy()`).
- `Expectation` – expectation model that powers argument/stdin/env matching.
- `Invocation` – captured invocation details (command, args, stdin, env,
  results).
- `Response` – result payload returned from `returns()`/`runs()` handlers.

### Matchers (comparators)

- `Any` – match any string argument.
- `IsA` – match values convertible to a type.
- `Regex` – regex search matcher.
- `Contains` – substring matcher.
- `StartsWith` – prefix matcher.
- `Predicate` – wrap a custom predicate function.

### IPC servers

- `IPCServer` – Unix-domain-socket IPC server; use `NamedPipeServer` on Windows.
- `NamedPipeServer` – explicit Windows named-pipe transport implementation.

### Shims and environment helpers

- `EnvironmentManager` – manages shim directory, `PATH`, and IPC env vars.
- `temporary_env` – context manager that temporarily sets the `os.environ`
  entries named in its mapping and restores only those keys on exit. Unrelated
  changes made inside the context survive. It provides no thread isolation.
- `create_shims` – low-level helper to generate command shims.
- `create_shim_symlinks` – deprecated alias for `create_shims`; it emits a
  `DeprecationWarning`.
- `SHIM_PATH` – filesystem path to the shared `shim.py` entrypoint used by
  shims.

Registering a command during replay reuses an existing healthy shim. On POSIX a
live symlink to the shim template is reused. On Windows a `name.cmd` launcher
is reused only when its bytes exactly match the current generator; a launcher
written by a different interpreter or package path raises `FileExistsError`
instead of being overwritten, and an unreadable launcher raises
`shimgen.ShimInspectionError`.

### Platform helpers

- `is_supported` – return `True` when cmd-mox classifies the platform as
  supported. Its `platform` argument is deprecated.
- `skip_if_unsupported` – `pytest.skip()` on classified-unsupported platforms.
  Its `platform` argument is deprecated.
- `unsupported_reason` – return a human-readable reason when unsupported. Its
  `platform` argument is deprecated.
- `PLATFORM_OVERRIDE_ENV` – deprecated name of the platform override env var
  (`CMD_MOX_PLATFORM_OVERRIDE`). It affects classification only, never shim
  generation or IPC transport selection.

See
[design decision 8.13](./python-native-command-mocking-design.md#813-design-decisions-for-the-platform-override)
for the rationale and migration path.

### Exceptions

- `CmdMoxError` – base exception for cmd-mox errors.
- `ExpectationConfigurationError` – raised when an argument expectation is set
  more than once on a command double.
- `LifecycleError` – raised on invalid record/replay/verify transitions.
- `MissingEnvironmentError` – raised when replay cannot start due to missing
  env.
- `UnexpectedCommandError` – raised when a command runs without a matching
  double, or when `verify()` reports a mock call that fail-fast rejected.
- `UnfulfilledExpectationError` – raised when expected calls did not occur.
- `VerificationError` – base class for verification failures.

### Pytest helper

- `cmd_mox_fixture` – alias for the pytest `cmd_mox` fixture function
  (lazy-loaded).

<!-- api-reference:end -->
