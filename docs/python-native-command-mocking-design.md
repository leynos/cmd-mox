# `CmdMox`: A Technical Design Specification for Python-Native Command Mocking

## I. Conceptual Framework: Unifying PyMox and Shell Command Mocking

This document presents the technical design for `CmdMox`, a Python library for
stubbing, mocking, and spying on external commands in Unix-like environments.
The primary objective is to provide a robust, ergonomic, and Python-native
alternative to shell-based testing frameworks like BATS and `shellmock`. The
design prioritizes a fluent API modelled on the PyMox framework, combined with
a powerful and reliable command interception mechanism. This section
establishes the core principles and architectural philosophy that underpin the
library's design.

### 1.1 The "Record-Replay-Verify" Paradigm for External Processes

The foundational testing paradigm adopted by `CmdMox` is
"Record-Replay-Verify," a disciplined workflow popularized by the EasyMock
framework for Java and its Python counterpart, PyMox. This paradigm structures
tests into three distinct, sequential phases, enforcing clarity and
explicitness about a system's interactions with its dependencies.

1. **Record Phase:** In this initial phase, the developer uses the `CmdMox` API
   to declaratively define a set of expectations. An expectation is a precise
   description of a single external command invocation, including the command
   name, its arguments, expected standard input, and the behaviour it should
   exhibit (e.g., its `stdout`, `stderr`, and exit code). This is the setup
   portion of the test, where the "script" for the test doubles is written.

2. **Replay Phase:** Once all expectations are recorded, the test transitions
   the framework into the replay phase. During this phase, the system or
   component under test is executed. Any attempt to invoke an external command
   is intercepted by `CmdMox`. The framework consults the recorded expectations
   to find one that matches the actual invocation. If a match is found,
   `CmdMox` provides the specified behaviour. If no match is found, it is
   treated as an unexpected interaction, which will cause the test to fail
   during the final phase.

3. **Verify Phase:** After the code under test has completed its execution, the
   test enters the final verification phase. In this phase, `CmdMox` checks
   whether the actual invocations that occurred during the replay phase
   perfectly match the expectations set during the record phase. The test
   succeeds only if every mock expectation, every ordered expectation, and
   every spy whose count was set explicitly, was met exactly as specified
   (including call counts and ordering) and no unexpected command calls
   occurred. Any deviation results in a `VerificationError` with a detailed
   report of the discrepancy.

Adopting this strict paradigm for command-line testing offers significant
advantages. It forces developers to be deliberate about the external process
dependencies of their applications. Unlike more lenient mocking styles, it
prevents "dependency creep" by immediately failing a test if an unexpected
command is called. The resulting tests are highly self-documenting; the record
phase serves as a clear specification of the application's external
interactions.

<!-- markdownlint-disable MD013 -->

### 1.2 The Core Architectural Principle: Command Interception via Dynamic `PATH` Manipulation

<!-- markdownlint-enable MD013 -->

The fundamental mechanism for intercepting command invocations will be the
dynamic manipulation of the `PATH` environment variable. This is a well-
established and reliable technique employed by a wide array of shell-based
mocking tools to redirect command calls.

The process works as follows:

- At the beginning of a test run, `CmdMox` creates a temporary, securely-named
  directory (e.g., within `/tmp`).

- For each command that needs to be mocked (e.g., `git`, `ls`, `curl`), the
  library creates a corresponding executable file, or "shim," inside this
  temporary directory.

- The absolute path of this temporary directory is then prepended to the `PATH`
  environment variable of the test process.

- When the code under test attempts to execute a command like `git`, the
  operating system's standard library functions for finding executables (such as
  `execvp`) search the directories listed in `PATH` in order. The OS will find
  the `CmdMox`-generated shim in the temporary directory before it finds the
  real system command in a standard location like `/usr/bin/git`.

- This shim then becomes the entry point for the mocked behaviour.

- Upon test completion (or failure), the `PATH` variable is restored to its
  original state, and the temporary directory and all its shims are removed,
  ensuring no side effects linger beyond the test's execution.

While the `PATH` hijacking technique is common, `CmdMox` introduces a critical
architectural improvement over existing tools. Frameworks like `shellmock` and
`bats-mock` generate *shell scripts* to act as shims. These shell shims are
inherently limited. To communicate invocation details back to the main test
runner process, they must resort to writing to temporary log files (e.g.,
`shellmock.out`, `*.playback.capture.tmp`). The test runner then has the
brittle and inefficient task of parsing these flat text files to verify the
interactions. This approach struggles with structured data, concurrency, and
complex quoting or argument-passing scenarios.

`CmdMox` currently generates lightweight *Python scripts* as its shims. This
design choice already unlocks a far more robust implementation than shell
scripts. A Python shim can leverage the standard library for sophisticated
Inter-Process Communication (IPC). Instead of writing to fragile log files, the
shim can communicate with the main `CmdMox` test process over a dedicated,
high-performance channel like a Unix domain socket. This allows for the
bidirectional transfer of rich, structured data (e.g., JSON-serialized objects
representing the command, its arguments, environment, and `stdin` content).

To further reduce launcher fragility, the next design increment introduces a
native Rust mock-command binary (`cmdmox-mock`) as an alternative shim
entrypoint. Instead of relying on shell wrappers (notably `.cmd` launchers on
Windows) to bootstrap Python, per-command shims can target the Rust binary
directly (`git -> cmdmox-mock` on POSIX, `git.exe -> cmdmox-mock.exe` on
Windows). The binary will speak the same IPC protocol and preserve the same
record/replay/verify semantics while eliminating a class of quoting, escaping,
and interpreter-resolution failures.

### 1.3 Defining the Terminology: Stubs, Mocks, and Spies

To ensure clarity, `CmdMox` will adopt precise definitions for its test
doubles, based on established software testing theory and adapted for the
context of external commands.

- **Stub:** A stub is a simple, "fire-and-forget" replacement for a command. Its
  purpose is to provide a fixed, canned response to a command invocation to
  allow the code under test to proceed. For example, a test might stub the
  `git` command to always return a successful exit code. A stub does not
  perform any verification; if the stubbed command is never called, the test
  still passes. Stubs are used to satisfy a dependency, not to test an
  interaction.

- **Mock:** A mock is a "verifiable" replacement for a command. Like a stub, it
  provides a defined behaviour. However, a mock also carries a set of strict
  expectations about how it must be invoked. These expectations can include the
  exact arguments, the number of times it should be called, and the order of
  invocation relative to other mocks. The `verify()` phase of the test will
  fail if these expectations are not met precisely. Mocks are used to test that
  the system under test interacts with its dependencies *in a specific, correct
  way*. This aligns with the strict philosophy of PyMox.

- **Spy:** A spy is an "observational" test double. A spy wraps a command to
  record all invocations made to it, including arguments, `stdin`, and
  environment variables. A spy can either be configured with a stubbed
  behaviour or it can "passthrough" and execute the real underlying command.
  After the test run, the developer can inspect the spy's recorded history to
  make assertions about how the command was used. This provides a more flexible,
  `assert`-based verification style, similar to the functionality found in
  tools like `bash_placebo`, and is useful when the exact sequence or number of
  calls is not known beforehand or is not the primary subject of the test.

## II. The Public API: A `CmdMox` User's Guide

The design of the `CmdMox` public API is paramount, with a primary goal of
providing an ergonomic, intuitive, and "Pythonic" user experience. The API is
heavily inspired by the fluent, chainable Domain-Specific Language (DSL) of the
modern PyMox fork, particularly its "New Elegant Way" of integration with
testing frameworks. This section serves as the definitive contract for how a
developer will interact with the library.

### 2.1 The `CmdMox` Controller: The Central Orchestrator

The central class and primary user entry point for the library will be
`cmd_mox.CmdMox`. An instance of this class encapsulates the entire state for a
single test case, including all recorded expectations, the invocation journal,
lifecycle and environment management context. It is analogous to the `mox.Mox`
class in PyMox and is responsible for orchestrating the record-replay-verify
lifecycle.

### 2.2 Ergonomic Integrations: `pytest` Fixtures and Context Managers

To minimize boilerplate and promote best practices, the library will offer
seamless integration with modern Python testing workflows.

**Primary Interface:** `pytest` **Fixture**

The recommended and primary method for using `CmdMox` will be through a
`pytest` fixture. This aligns with the "New Elegant Way" promoted by PyMox and
the broader Python testing ecosystem. Users will enable the plugin, and a
`cmd_mox` fixture will be automatically available to their test functions. This
fixture provides a fresh, properly configured `cmd_mox.CmdMox` instance for
each test, with setup and teardown handled automatically. The fixture enters
replay mode before the test body executes and calls `verify()` during teardown,
removing the need for explicit lifecycle calls in most test code. Teams can opt
out globally with the ``cmd_mox_auto_lifecycle`` pytest.ini flag, override the
setting for a single run via ``--cmd-mox-auto-lifecycle`` or
``--no-cmd-mox-auto-lifecycle``, and apply per-test overrides with
``@pytest.mark.cmd_mox(auto_lifecycle=False)`` when manual lifecycle control is
required.

*Example Usage:*
```python
# In conftest.py
pytest_plugins = ("cmd_mox.pytest_plugin",)

# In test_my_cli_tool.py
def test_git_clone_functionality(cmd_mox):
    # The 'cmd_mox' fixture is a ready-to-use cmd_mox.CmdMox instance.
    # Record phase:
    cmd_mox.mock('git').with_args('clone', 'https://a.b/c.git').returns(exit_code=0)

    result = my_cli_tool.clone_repo('https://a.b/c.git')

    # Assertions on the code under test:
    assert result is True
```

#### Alternative Interface: Context Manager

For use cases outside of `pytest` or when more explicit control is desired, a
standard Python context manager will be provided. The context manager ensures
that the environment is correctly set up on entry and, critically, that it is
torn down and restored on exit, even in the case of an exception.

*Example Usage:*
```python
import cmd_mox
import subprocess

with cmd_mox.CmdMox() as mox:
    mox.stub('ls').with_args('-l').returns(stdout='total 0')
    mox.replay()

    # The PATH is now modified within this block.
    output = subprocess.check_output(['ls', '-l'], text=True)
    assert output == 'total 0'
# Exiting the block automatically calls ``mox.verify()`` and restores PATH
```

`__enter__` delegates to :class:`EnvironmentManager`, ensuring the PATH and IPC
variables are set up. By default `__exit__` invokes :meth:`verify`, stopping
any running server and restoring the original environment. This behaviour can
be disabled via `CmdMox(verify_on_exit=False)` when manual control is required.

On Windows the manager also normalizes the shim directory path before
publishing it inside `PATH`. Extremely deep worktrees can exceed the historical
`MAX_PATH` limit, so the manager requests the filesystem's short (8.3) alias
whenever the expanded path approaches that threshold. Comparisons performed
during teardown normalize casing via `ntpath.normcase`, ensuring that
reassigning `environment.shim_dir` with a differently cased string still points
at the same directory and allows `__exit__` to clean up after itself. PATH
filtering and passthrough spies reuse the same normalization routines so a
single shim directory never appears twice just because its casing changed.

### 2.3 Creating Test Doubles: `mox.mock()`, `mox.stub()`, and `mox.spy()`

The `CmdMox` controller instance provides three distinct factory methods for
creating the different types of test doubles, each returning a chainable object
for further configuration.

- `mox.mock(command_name: str) -> CommandDouble`: Creates a strict
  `CommandDouble` whose `kind` is `DoubleKind.MOCK`. This is used for
  interactions that must be verified. The returned object is used to build up a
  complete expectation using the fluent API.

- `mox.stub(command_name: str) -> CommandDouble`: Creates a `CommandDouble`
  whose `kind` is `DoubleKind.STUB`. This is used to provide canned responses
  for dependencies that are not the focus of the test.

- `mox.spy(command_name: str) -> CommandDouble`: Creates a `CommandDouble`
  whose `kind` is `DoubleKind.SPY`. This is used to record invocations for
  later inspection without the strict upfront expectations of a mock.

Early iterations of the library exposed distinct `StubCommand`, `MockCommand`
and `SpyCommand` classes. These have since been unified into a single
`CommandDouble` implementation tagged with a `kind` attribute. CmdMox
0.3.0-beta2 removed the beta1 compatibility aliases outright, without a
deprecation window, as decided by issues #404 and #448; code should import
`CommandDouble` and compare `double.kind` with `DoubleKind`. The factories
`mox.stub()`, `mox.mock()` and `mox.spy()` still exist for ergonomics but
internally return `CommandDouble` instances. Each double tracks invocations so
verification can assert on call counts and order. Mocks and spies record calls
(`double.is_recording` is `True`), while stubs do not. Mocks always enforce
their counts; spies enforce a count only when it was set explicitly and
otherwise remain observational. Ordering is independent of that distinction: an
`in_order()` expectation is expanded to its configured count (one by default)
in the order check, so an ordered spy or stub is still held to that sequence
and total.

The `kind` flag determines whether a double is considered an expectation (stubs
and mocks) or merely observational (spies). It also governs how
`CmdMox.verify()` checks the journal for unexpected or missing commands.

### 2.4 The Fluent API for Defining Expectations

The core of the library's ergonomic design lies in its fluent, chainable API
for defining the behaviour and expectations of test doubles. This DSL allows
developers to write clear, readable, and expressive test setups, drawing direct
inspiration from PyMox's method-chaining style.

- `.with_args(*args: str)`**:** Specifies the exact, ordered list of
  command-line arguments that are expected. The match must be precise.

- `.with_matching_args(*matchers)`**:** For more flexible matching, this method
  accepts a literal string, a `CmdMox` comparator object (see Section V), or
  any callable predicate at each position. A literal string requires exact
  equality; a callable allows matching based on type, regular expressions, or
  custom logic. A value that is neither a string nor callable raises
  `ExpectationConfigurationError` when the expectation is configured.

  Each `CommandDouble` accepts one argument expectation. A second call to
  `with_args()` or `with_matching_args()`, including a call that mixes both
  methods, raises `ExpectationConfigurationError` rather than replacing or
  combining the existing expectation. Use `cmd_mox.spy(name).runs(handler)` for
  multiple invocations of one command with different arguments.

- `.with_stdin(data: Union[str, bytes, Comparator])`**:** Defines an expectation
  for the data that is piped to the command's standard input. This can be a
  literal string or bytes, or a comparator for flexible matching.

<!-- markdownlint-disable MD013 -->

- `.returns(stdout: Union[str, bytes] = b'', stderr: Union[str, bytes] = b'', exit_code: int = 0)`
  **:**

<!-- markdownlint-enable MD013 -->

Specifies the static result of the command invocation. The mock will write the
given `stdout` and `stderr` to the corresponding streams and exit with the
provided `exit_code`.

- `.runs(handler: Callable)`**:** Provides a powerful mechanism for dynamic
  behaviour. The `handler` is a Python callable that will be executed by the
  `CmdMox` framework when the mock is invoked. The callable receives a
  structured `Invocation` object containing details of the call (args, `stdin`,
  env). The handler must return a tuple of `(stdout, stderr, exit_code)` using
  UTF-8–decoded strings. Handlers may return raw bytes; these are decoded as
  UTF-8 before the values are recorded on the `Invocation` for journal
  inspection. This significantly enhances PyMox's callback feature, enabling
  stateful mocks and complex conditional logic.

- `.times(count: int)`**:** Specifies the exact number of times this specific
  expectation is expected to be met. This is inspired by PyMox's
  `MultipleTimes()` modifier. Mocks always enforce the count. A spy enforces it
  only when the count was set through this method or `.times_called()`;
  otherwise the spy stays observational. A stub does not record invocations, so
  the count check skips it; `.in_order()` still expands the expectation to
  `count` calls and checks that total against the journal.

- `.in_order()`**:** Marks this expectation as part of the ordered sequence.
  Expectations are unordered by default. Verification follows the creation
  order of the registered doubles, so `.any_order()` can opt an expectation out
  without repositioning the others.

Implementation note: the concrete implementation stores the expected call count
in a `count` attribute but exposes a `times()` convenience method to match the
DSL described here. Both `times()` and the more explicit `times_called()` alias
also set a non-comparison `count_explicit` flag on the expectation.
Verification uses that flag to distinguish an explicit `times(1)` from the
implicit default, which lets counted spies take part in verification without
changing the observational behaviour of uncounted ones. The order check does
not consult the flag: it always expands an ordered expectation to its `count`,
so an uncounted ordered spy is still held to one call in sequence.

The count is validated when the expectation is configured, before any replay.
It must be a non-negative `int`: `bool` is rejected along with every other
non-integer type, because `bool` subclasses `int` and would otherwise be
accepted as zero or one. Invalid types raise `TypeError` and negative values
raise `ValueError`; a rejected value leaves the previously configured count
unchanged. A count of zero is valid and means the command must not run at all.
Validation is deliberately at the fluent boundary rather than in the verifier,
so an invalid expectation fails at the line that created it instead of
producing an obscure `IndexError` or `TypeError` during verification.

To ensure `CmdMox` is a compelling replacement for `shellmock`, the following
table maps the core features of `shellmock` to their more expressive `CmdMox`
API equivalents, demonstrating complete functional parity.

**Table 1:** `shellmock` **to** `CmdMox` **Feature Mapping** <!-- markdownlint-
disable MD013 -->

| shellmock Feature (from)                     | Proposed CmdMox API Equivalent                     |
| -------------------------------------------- | -------------------------------------------------- |
| Mock an executable cmd                       | mock_cmd = mox.mock('cmd')                         |
| Define behaviour for specific args (--match) | mock_cmd.with_args('arg1', 'arg2')                 |
| Define exit code (--status \<exit_code>)     | mock_cmd.returns(exit_code=\<exit_code>)           |
| Define stdout (--output \<string>)           | mock_cmd.returns(stdout=\<string>)                 |
| Partial argument matching (--type partial)   | mock_cmd.with_matching_args(Contains('arg'))       |
| Regex argument matching (--type regex)       | mock_cmd.with_matching_args(Regex(r'--file=\\S+')) |
| Match on stdin (--match-stdin)               | mock_cmd.with_stdin('some input')                  |
| Custom behaviour (--exec \<command>)         | mock_cmd.runs(lambda inv: ('output', b'', 0))      |
| Verify calls (shellmock_verify)              | mox.verify()                                       |
<!-- markdownlint-enable MD013 -->

### 2.5 The Lifecycle in Practice: `replay()` and `verify()`

The `CmdMox` controller provides two methods that demarcate the phases of the
testing lifecycle. When using the pytest `cmd_mox` fixture, these are called
automatically (replay before the test body executes, verification during
teardown) so most tests only declare expectations and exercise the system under
test.

Phase checks can append optional, generic hint text supplied by an integration.
The pytest fixture manager supplies auto-lifecycle opt-out guidance when it has
already replayed the fixture. Pytest-specific policy remains in the plugin,
while the controller treats the hint as opaque text.

```mermaid
sequenceDiagram
  autonumber
  actor Runner as Pytest Runner
  participant Pytest as pytest
  participant Fixture as cmd_mox fixture
  participant CmdMox as CmdMox
  Note over Pytest,Fixture: resolve auto_lifecycle (marker → param → CLI → ini)
  Pytest->>Fixture: request fixture (setup)
  Fixture->>CmdMox: __enter__(verify_on_exit=False, env_prefix=worker_prefix)
  alt auto_lifecycle enabled
    Fixture->>CmdMox: replay()
    Note right of CmdMox: Phase → REPLAY
  end
  Pytest-->>Runner: run test body
  Runner->>Pytest: test completes
  Pytest->>Fixture: pytest_runtest_makereport
  alt auto_lifecycle enabled and eligible
    Fixture->>CmdMox: verify()
    Note right of CmdMox: Phase → VERIFY
    Fixture->>Pytest: attach verification outcome to report
  else skip/failed
    Note over Fixture: verification suppressed or recorded differently
  end
  Pytest->>Fixture: teardown
  Fixture->>CmdMox: __exit__ (cleanup)
```

The `_CmdMoxManager` consolidates the auto-lifecycle orchestration that the
fixture previously delegated to individual helper functions. The following
sequence diagram highlights how the manager collaborates with pytest and the
`CmdMox` controller while capturing verification and cleanup failures.

```mermaid
sequenceDiagram
  autonumber
  participant PyTest as PyTest
  participant Plugin as _CmdMoxManager
  participant Mox as CmdMox

  rect rgb(245,248,255)
    PyTest->>Plugin: fixture setup (enter)
    Plugin->>Mox: __enter__()
    alt auto_lifecycle
      Plugin->>Mox: replay()
    end
  end

  PyTest->>PyTest: run test body
  alt call raises KeyboardInterrupt
    PyTest->>Plugin: pytest_runtest_call wrapper sees KeyboardInterrupt
    Plugin->>Plugin: store STASH_CALL_FAILED = True
    Plugin-->>PyTest: return without changing the call outcome
    Note over PyTest: propagate the original interrupt after wrappers finish
  else call returns or raises SystemExit
    opt call raises SystemExit
      PyTest->>Plugin: pytest_runtest_call wrapper sees SystemExit
      Plugin->>Plugin: store STASH_CALL_FAILED = True
      Plugin-->>PyTest: return without changing the call outcome
      Note over PyTest: capture SystemExit in CallInfo and create a failed call report
    end
    PyTest->>Plugin: pytest_runtest_makereport
    Plugin->>Plugin: store report failure state
  end

  rect rgb(245,255,245)
    PyTest->>Plugin: fixture teardown (exit, body_failed?)
    Note over Plugin: effective failure combines body_failed and call-stage state
    alt auto_lifecycle and in REPLAY
      Plugin->>Mox: verify()
      note over Plugin: record verification section if error
    end
    Plugin->>Mox: __exit__()  %% cleanup
    alt any errors
      Plugin-->>PyTest: pytest.fail(formatted combined error)
    else
      Plugin-->>PyTest: teardown complete
    end
  end
```

```mermaid
sequenceDiagram
    participant Test as Test execution
    participant Fixture as cmd_mox fixture
    participant Manager as CmdMox manager
    participant Teardown as Fixture teardown

    Fixture->>Manager: enter()
    alt BaseException during setup or yield
        Manager-->>Fixture: KeyboardInterrupt or SystemExit
        Fixture->>Fixture: body_failed = True
        Teardown->>Fixture: verify or close handling
        Teardown-->>Test: preserve propagating interrupt
        Fixture-->>Test: re-raise original exception
    else Normal execution
        Fixture-->>Test: yield manager.mox
    end
```

For screen readers: The diagram follows fixture setup into two exception paths.
If setup fails or an exception is delivered into the fixture generator, the
fixture sets `body_failed` before re-raising it. During a test call,
`KeyboardInterrupt` is re-raised after the hook wrappers finish; `SystemExit`
is captured in `CallInfo` and produces a failed call report. Teardown combines
the call and fixture failure state and preserves a propagating interrupt when
cleanup succeeds.

_Figure 1: Fixture setup, exception propagation, and teardown behaviour._

- `mox.replay()`: This method must be called after all expectations have been
  recorded. It signals the end of the record phase and the beginning of the
  replay phase. Internally, this call triggers the creation of the temporary
  shim directory, the generation of the shim executables, and the modification
  of the `PATH` environment variable. It effectively "arms" the mocking
  framework.

- `mox.verify()`: This method must be called after the code under test has been
  executed. It signals the end of the replay phase. It performs the critical
  verification logic, comparing the journal of actual invocations against the
  list of recorded expectations. If any discrepancy is found—such as an
  unexpected call, an unfulfilled expectation, or an incorrect argument—it
  raises a detailed `VerificationError`. The error messages will be designed
  for maximum debuggability, providing a clear "diff" between the expected and
  actual interactions, similar to the highly-regarded error reporting of PyMox.
  Finally, it orchestrates the cleanup of all test artefacts, including
  restoring the `PATH`.

## III. Architectural Blueprint: Inside `CmdMox`

This section details the internal architecture of `CmdMox`, providing a
blueprint for implementation. The design focuses on robustness, process safety,
and performance, leveraging Python's strengths to overcome the limitations of
existing shell-based tools.

### 3.1 The Shim Generation Engine

This component is responsible for the on-the-fly creation of the executable
launchers that intercept command calls. To maximize efficiency and minimize
disk I/O, the engine will not write a unique launcher for every mocked command.

CmdMox is designed to support two launcher backends:

- **Python backend (current):** a single, generic `shim.py` template.
- **Rust backend (Phase XIII, planned):** a single, generic `cmdmox-mock`
  native binary.

Backend selection is planned to be runtime-configurable via `CMOX_SHIM_BACKEND`:
`auto` (default), `python`, or `rust`. See roadmap §13.1–§13.2 for the backend
probe and selection work.

When `mox.replay()` is invoked, the `CmdMox` controller executes the following
steps:

1. Create a temporary directory with a unique, process-safe name (e.g.,
   `/tmp/cmdmox-pytest-worker-1-pid-12345`).

2. Resolve the active launcher artefact (`shim.py` or `cmdmox-mock[.exe]`) from
   the selected backend.

3. For each unique command name being mocked (e.g., `git`, `curl`), create a
   lightweight filesystem entry in the temporary directory that points to the
   launcher artefact.
   - POSIX: symlink `git -> <launcher>`.
   - Windows Python backend: generate `git.cmd` wrapper targeting `shim.py`.
   - Windows Rust backend: create `git.exe` hardlink/copy to
     `cmdmox-mock.exe`.

4. Ensure the launcher artefact is executable.

5. The launcher determines which command it impersonates from its invocation
   name (`argv[0]`). The current Windows `.cmd` wrapper passes the command name
   through `CMOX_SHIM_COMMAND` instead.

This single-launcher approach is efficient and ensures bug fixes are applied in
one place per backend. The Python backend preserves current behaviour, while
the Rust backend removes shell-wrapper hops from the invocation path.

For the Python backend on Windows, the generator writes lightweight `.cmd`
launchers that shell out to `shim.py`. The launchers use CRLF delimiters for
native compatibility and CmdMox amends `PATHEXT` during replay so the command
processor will resolve the batch wrappers even on hosts where the extension was
removed from the user environment. See :class:`EnvironmentManager` in :mod:
`cmd_mox.environment` for the Windows-specific `PATHEXT` management logic.

The batch template also doubles percent signs and carets so Windows-specific
metacharacters survive the hand-off to Python, even when user arguments contain
spaces or escape sequences. Case-insensitive hosts are handled by rejecting
duplicate command names whose casing only differs, ensuring shim files cannot
trample each other on NTFS. When shims are regenerated from Linux or macOS the
launcher still uses CRLF delimiters so the resulting `.cmd` remains byte-for-
byte identical to the Windows-generated variant. At runtime the shared shim
script further normalizes Windows argv by repeatedly collapsing doubled carets
(`^^`) into single carets. This intentionally lossy step counteracts the
multi-layer escaping performed by `cmd.exe` so the IPC payload reflects the
user's intended text instead of the intermediate batch form.

Shim health and collision policy is owned by `shimgen.ensure_shim()`, which the
controller calls when a command is registered during replay. On POSIX a live
symlink to the template is reused, dangling and foreign-targeted links are
repaired, and any other entry is reported. On Windows a launcher whose bytes
match the generator is reused unchanged, and every other entry is foreign.
`shimgen.inspect_shim()` exposes the same classification as a read-only query
with a platform object carrying the expected launcher bytes and template, so
health decisions do not read the interpreter or module globals. Windows late
registration writes the launcher to a private temporary file and hard-links it
into place, so a concurrent entry fails the link instead of being replaced and
no partial launcher is published. `create_shims()` remains the bulk path: it
replaces entries in the session-private shim directory when replay starts,
which is why it does not apply the collision policy.
```mermaid
sequenceDiagram
    actor User
    participant App as Application
    participant FS as FileSystem
    User->>App: Call create_shims(directory, commands)
    App->>FS: Check if directory exists
    alt Directory does not exist
        App->>User: Raise FileNotFoundError
    else Directory exists
        App->>FS: Set SHIM_PATH executable
        loop For each command
            App->>FS: Replace existing entry (POSIX non-symlink raises)
            App->>FS: Create symlink or .cmd launcher
        end
        App->>User: Return mapping of command to shim path
    end
```

```mermaid
sequenceDiagram
    actor App as CmdMox
    participant SG as shimgen
    participant FS as FileSystem
    App->>SG: register_command(name) during replay
    SG->>FS: inspect_shim(directory, name)
    alt Healthy
        SG-->>App: Return existing shim path
    else Repairable
        SG->>FS: Ensure template executable
        SG->>FS: Create or replace shim
        SG-->>App: Return shim path
    else Foreign
        SG-->>App: Raise FileExistsError
    end
```

### Response strategy and domain boundaries

`cmd_mox.domain` owns invocation, response, and passthrough values without
transport serialization. `cmd_mox.ipc.wire` maps those values to and from
JSON-ready payloads at the IPC boundary. `cmd_mox.response_policy` merges
expectation environment overrides into `Invocation.env` and validates them;
`cmd_mox.response_strategy` executes handlers without accepting overrides and
without modifying `os.environ`, and the controller finalizes the response
environment.

The following diagram groups the response-strategy concepts. It is a conceptual
overview, not the literal call order: environment validation occurs before
handler execution; passthrough prepares a request rather than executing the
handler here; and a missing double bypasses strategy selection.

For screen readers: The diagram shows an invocation passing through strategy
selection. A missing double leads to a default response; passthrough and
regular strategies lead through handler execution, expectation environment
validation, and response environment finalization. Each path leads to a domain
response. The preceding paragraph explains how the actual call order differs.

```mermaid
flowchart TD
    Invocation[Invocation received] --> Select["select_response_strategy(double)"]
    Select --> Missing[MISSING_DOUBLE\ndefault_response]
    Select --> Passthrough[PASSTHROUGH\nexecute_handler]
    Select --> Regular[REGULAR\nexecute_handler]
    Passthrough --> Env["apply_expectation_env(double, invocation)"]
    Regular --> Env
    Env --> Finalize["finalize_response_env(response, overrides)"]
    Missing --> Response[Domain Response]
    Finalize --> Response
```

_Figure: Conceptual response-strategy flow for one invocation._

### 3.2 State Management and Inter-Process Communication (IPC)

The communication between the main test process (hosting the `CmdMox`
controller) and the numerous, short-lived shim processes is the most critical
architectural element of `CmdMox`. The design moves away from the fragile,
file- based communication methods used by shell-based tools in favour of a
modern, robust IPC bus.

This IPC bus will be implemented using a Unix domain socket, which provides a
fast and reliable stream-based communication channel between processes on the
same host. On Windows hosts, where Unix sockets are not universally available,
`CmdMox` still exports ``CMOX_IPC_SOCKET`` with the logical socket path inside
the shim directory, but the transport hashes that path into a dedicated named
pipe (`\\.\pipe\cmdmox-<hash>`) via ``derive_pipe_name``. Shims therefore keep
working with socket semantics (PATH filtering, env setup, etc.) while the IPC
layer transparently maps that logical path to a Windows named pipe using
``win32pipe``/``win32file`` (provided by the ``pywin32`` dependency). The
server transport reaches those modules through an injected backend port
(``NamedPipeBackend``) rather than through direct module globals. The workflow
is as follows:

1. **Server Initialization:** When the `CmdMox` controller enters the replay
   phase, it starts a lightweight server thread. This thread creates a
   `socket.socket` listening on a unique path within the temporary shim
   directory (e.g., `/tmp/ cmd_mox.../ipc.sock`).

2. **Environment Setup:** The controller exports the path to this socket in an
   environment variable (e.g., `CMOX_IPC_SOCKET`). This variable is inherited
   by any child processes, including the code under test and, consequently, the
   shims it invokes.

3. **Shim Setup:** The shim parses its endpoint, timeout, command name and
   real-command override into one `ShimConfig`. If the socket variable is unset
   or the timeout is invalid, it emits a bounded configuration failure and
   exits before reading standard input.

4. **Invocation Reporting:** Before opening IPC, the shim gathers the command
   name, the list of arguments (`sys.argv[1:]`), the complete content of its
   standard input, and a copy of its current environment variables. Reading
   non-terminal standard input continues until end-of-file. Large payloads may
   require future streaming or truncation.

5. **Shim Connection:** After creating the invocation, the shim connects to the
   listening server thread in the main test process and sends the serialized
   invocation over the socket.

6. **Server-Side Processing:** An IPC request-handler worker thread in the main
   process receives the JSON payload and uses `cmd_mox.ipc.wire` to decode it
   into a domain `Invocation` object. Decoding is strict: every field is
   type-checked and a malformed payload raises `WireFormatError`, which the
   shared pipeline reports as an `invalid_request` rejection without
   dispatching a handler. The shared JSON loader rejects duplicate object keys
   at every depth, and parser limits such as oversized integers or excessive
   nesting become a bounded parse rejection rather than an unhandled exception.
   The controller resolves the invocation against its configured double and
   expectations, then selects the response. A configured `.runs(handler)`
   callback runs on an IPC request-handler worker thread in the main test
   process.

7. **Response Delivery:** The controller applies the response to the invocation
   and appends it to the in-memory Invocation Journal only when it is
   non-passthrough. Passthrough invocations are appended after the shim reports
   the command result. The server maps the domain response to a wire payload
   and sends it back to the shim.

8. **Shim Action:** The shim receives the response payload from the server. It
   writes the `stdout` and `stderr` data to its own standard streams and then
   terminates with the specified `exit_code`.

#### Absolute-path shim invocation

Diagram description: The configured tool starts the shim by its absolute path
and passes the exported `CMOX_IPC_SOCKET` environment variable to it. When
standard input is not a terminal, the shim reads it until end-of-file; terminal
input is skipped. It sends the invocation to the IPC server through
`CMOX_IPC_SOCKET`. The server invokes the handler configured with
`runs(handler)` and returns its response to the shim, which applies standard
output, standard error, and the exit code to the configured tool.

```mermaid
sequenceDiagram
    participant Tool as Configured tool
    participant Shim as Absolute shim path
    participant Server as IPC server
    participant Handler as runs(handler)

    Tool->>Shim: Execute launcher by absolute path
    Shim->>Shim: Read stdin until EOF
    Shim->>Server: Send invocation via CMOX_IPC_SOCKET
    Server->>Handler: runs(invocation)
    Handler-->>Server: Return response
    Server-->>Shim: Return response
    Shim-->>Tool: Apply stdout, stderr, and exit_code
```

_Figure: Absolute-path invocation from the configured tool through the IPC
server and handler._

This socket-based IPC architecture is the key technical differentiator for
`CmdMox`. It is transactional, inherently process-safe, and allows for the
exchange of rich, complex data structures, providing a foundation for advanced
features that are infeasible with file-based logging.

#### Implementation Notes

- Unless otherwise stated, these notes describe the Python shim backend. The
  Rust backend must preserve the same externally visible semantics and IPC
  payload shape.
- The shim infers the command name from ``argv[0]`` via :class:`pathlib.Path`
  so that the same script can impersonate any executable linked into the shim
  directory.
- The Rust launcher mirrors this behaviour using OS-native path APIs and sends
  the same normalized command identity to the controller.
- Platform support is stored in `cmd_mox/_platform_support.py`, avoiding a
  `platform.py` file beside the symlink target that could shadow the standard
  library during shim start-up. The `cmd_mox.platform` compatibility import
  resolves to that module through the package initializer.
- The Python shim passes the endpoint parsed by `ShimConfig` to both IPC
  exchanges, so a later environment change cannot redirect its passthrough
  report. Other IPC callers may still use the environment default.
- On Windows the shim still exports :data:`CMOX_IPC_SOCKET` pointing at the
  temporary shim directory, but the IPC layer deterministically hashes that
  value into a named pipe (``\\.\pipe\cmdmox-<hash>``). This keeps the PATH
  filtering logic working unchanged while the transport communicates through
  `win32pipe`/`win32file` provided by `pywin32`.
- The shim captures non-terminal standard input before IPC and bounds that
  capture by `CMOX_IPC_TIMEOUT` on every platform; terminal-bound streams are
  skipped. One private component, `cmd_mox._stdin_capture`, owns the deadline
  and the strategy choice, so `cmd_mox.shim` never reads stdin itself. On
  expiry, it discards partial input and raises `StdinTimeoutError`, and the
  shim reports a bounded diagnostic and exits `1` without contacting IPC. The
  strategy table is:

  | Host and stream                          | Strategy                                              | Deadline enforcement                                                                                                                  |
  | ---------------------------------------- | ----------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------- |
  | Any host, `isatty()`                     | None                                                  | Not read; the interactive prompt stays with the user.                                                                                 |
  | Any host, `io.StringIO`                  | Direct `read()`                                       | In-memory streams cannot block.                                                                                                       |
  | POSIX, pollable descriptor               | `select.poll`, with `select.select` as a second probe | Poll is retried with the remaining budget until the deadline.                                                                         |
  | POSIX, regular file                      | Daemon worker                                         | Worker abandoned at the deadline; the file is not a waitable object.                                                                  |
  | Windows, resolvable handle               | `ReadFile` on a daemon worker                         | `CancelSynchronousIo` aborts the blocked call; the worker is joined within a grace period that is additional to the capture deadline. |
  | Any host, no usable descriptor or handle | Tracked daemon worker running the stream's `read()`   | Abandoned at the deadline and registered as outstanding.                                                                              |

  _Table: Bounded stdin capture strategies by host and stream kind._

  Planning produces a frozen, strategy-specific value: `_PollPlan` carries a
  descriptor and poller, `_RegularPlan` carries a descriptor, `_Win32Plan`
  carries a handle and the resolved pywin32 modules, and `_FallbackPlan`
  carries no optional resources. Readers consume only the resources their plan
  guarantees. Regular, polled and Windows readers share the same incremental
  decoder and final EOF flush; property tests compare their output with
  `TextIOWrapper.read` across encodings and byte splits. The shim classifies an
  interactive stream once, emits the success event and skips capture; the
  reader itself does not probe `isatty()` again.

  Every worker strategy accepts a result only when the monotonic clock is
  strictly before the deadline at the moment the waiter observes completion.
  `Event.wait` reports that a worker finished, not when, so a waiting thread
  that resumes after the deadline must not mistake a late result for an
  in-budget one; the polled reader already rejects readiness at or after the
  deadline. On Windows the cancellation grace is additional to the capture
  deadline: the diagnostic and process exit follow the cleanup of a cancelled
  `ReadFile`, so "bounded by `CMOX_IPC_TIMEOUT`" describes the input wait, not
  an exact exit time.

  Every operating-system and process operation those strategies need is reached
  through an injected `StdinSystem` (`cmd_mox._stdin_system`), whose production
  implementation is `SYSTEM_STDIN` and whose default is the `system` keyword of
  `read_stdin`. The boundary covers poller creation, descriptor reads and
  status queries, the Windows module and handle lookups, daemon-worker
  creation, and completion events. It exists so a strategy test can supply a
  poller, a read script, or a worker double without replacing `os`, `select`, or
  `threading` for the whole process; a process-wide patch outlives the test
  and can break pytest's own capture teardown. The `WindowsStdinSystem` half
  keeps pywin32 imports lazy, so the Windows arms stay reachable and testable
  on a POSIX host. The clock and the strategy observer travel together in
  `_CaptureOptions`, which keeps `read_stdin` at four arguments while the
  `system` seam stays explicit.

  A strategy that cannot be interrupted leaves a worker blocked in the stream's
  own read. Only the stream's owner can end it, by closing the stream or
  reaching EOF, so the shim's script entry point is the final cancellation
  boundary: when workers are still outstanding it flushes its streams and calls
  `os._exit`, which does not wait for them. `main()` itself never calls
  `os._exit`, so an in-process caller receives `SystemExit` and keeps
  responsibility for the stream.

  Capture reads at the descriptor or handle layer, because that is the only
  layer whose read can be bounded and, on Windows, cancelled. It therefore
  cannot see data Python has already buffered above that layer: after a partial
  `sys.stdin.read()`, the remaining text can live in the `TextIOWrapper` while
  the descriptor is already at EOF, and no public, non-blocking API reports
  that state. The shim captures stdin before anything else reads it, so the
  supported entry point never starts in that state. An in-process caller that
  has already read from `sys.stdin` is outside the contract, and the same
  limitation applies to the POSIX polled and regular-file strategies.
- The shim sends a shallow copy of ``os.environ`` to the IPC server. This
  captures environment variables at call time without mutating the caller's
  process state.
- Responses received from the server are written directly to ``stdout`` and
  ``stderr`` before the process exits using the supplied exit code. Any
  environment overrides returned by the server are merged into the shim's
  process environment, enabling later invocations in the same process to see
  those changes. Successive overrides accumulate, so commands executed within
  the same process observe the union of all previously injected variables.
- The shim reads :data:`cmd_mox.environment.CMOX_IPC_TIMEOUT_ENV` to determine
  its IPC timeout, defaulting to ``5.0`` seconds. Non-default overrides are
  validated to ensure they remain positive, finite floats before being applied.
- PATH merging uses a single `_build_search_path` helper that trims whitespace,
  removes the active shim directory, and de-duplicates entries via the shared
  ``normalize_path_string`` utility. Windows hosts therefore treat differently
  cased paths as duplicates while POSIX hosts preserve casing.

```mermaid
flowchart TD
    A["Start with env_path and lookup_path"] --> B["Collect raw entries in order (env_path then lookup_path)"]
    B --> C["Strip whitespace; skip empty entries"]
    C --> D["identity = normalize_path_string(entry)"]
    D --> E{Is the identity the shim directory or already in the seen set?}
    E -- "Yes" --> F["Skip entry"]
    E -- "No" --> G["Add entry to path_parts and identity to seen"]
    G --> H["Join path_parts with os.pathsep and return"]
    H --> Z["Resulting PATH is cross-platform, deduplicated, shim-filtered, and normalized"]
```

The Unix transport ships with a lightweight `IPCServer` class. It resolves its
`socketserver` base class lazily, when backend creation first needs it, and
retains both that class selection and the generated inner-server class for the
process lifetime when resolution succeeds. The resolver prefers Python's
`socketserver.ThreadingUnixStreamServer`; when that class is unavailable but
`socketserver.UnixStreamServer` exists, it composes the latter with
`socketserver.ThreadingMixIn`. If neither class exists, resolution raises
`RuntimeError`, and that failure is not cached, so a later backend start
retries resolution. Starting the Unix server directly on Windows also raises
`RuntimeError`; the controller selects the named-pipe transport there. Incoming
JSON messages are dispatched by their `kind` field to `Invocation` or
`PassthroughResult` objects and processed in background threads with reasonable
timeouts (default: 5.0s). Callers can pass an `IPCHandlers` dataclass to
provide invocation and passthrough callbacks when constructing the server for
simple composition. Subclassing remains supported when custom behaviour
requires overriding the public handler hooks. The `CallbackIPCServer` wrapper
takes keyword-only `timeout` and `accept_timeout` arguments, so callers can
customize the per-connection budget and the accept-loop poll interval without
exceeding the four-argument limit. On Windows hosts the controller constructs a
`NamedPipeServer`, which shares the same handler plumbing but uses `win32pipe`/
`win32file` (via `pywin32`) to host a duplex named pipe that mirrors the Unix
socket behaviour. The named pipe name is derived from the logical socket path,
so shims can keep filtering the shim directory out of ``PATH`` without needing
Windows-specific logic. The server attaches the corresponding response data
(`stdout`, `stderr`, `exit_code`) to the `Invocation` before appending it to
the journal. On Unix systems the server cleans up the socket on shutdown to
prevent stale sockets from interfering with subsequent tests, while the Windows
transport simply closes the pipe handles. The timeout is configurable via :data:
`cmd_mox.environment.CMOX_IPC_TIMEOUT_ENV` (seconds).

Both named-pipe endpoints are split along a port and adapter boundary.
`NamedPipeServer._create_backend` builds a `Win32NamedPipeBackend` and injects
it into `_NamedPipeState`, and `cmd_mox/ipc/client.py` builds one in
`_create_backend`. Each end performs every Win32 operation through the
`NamedPipeBackend` protocol declared in `cmd_mox/ipc/windows.py`; neither
imports a `pywin32` module at run time.
`cmd_mox/ipc/_win32_named_pipe_backend.py` forwards each port operation to the
guarded bindings it imports from `cmd_mox/ipc/windows.py`. The port exposes no
`win32file` or `pywintypes` module view: a whole-module attribute would let a
caller perform raw I/O, and match a raw error type, outside the declared
operations. The shared `read_pipe_message` helper in `windows.py` therefore
takes a chunk reader and the backend's `error` type instead, and both endpoints
build their chunk reader from `cmd_mox/ipc/_overlapped_io.py`. The import guard
itself lives in `windows.py` and exists once for the package. `write_file`,
`open_pipe`, and `wait_named_pipe` sit on the port, so neither the reply write
nor the client's open and busy-wait bypasses it. `write_pipe_payload` and the
synchronous `_read_pipe_chunk` are gone. Tests inject `FakeNamedPipeBackend`
from `cmd_mox/unittests/_named_pipe_fakes.py` in their place, which lets the
transport logic run on any platform without replacing `pywin32` module globals.

Both endpoints now run every overlapped operation through one helper,
`cmd_mox/ipc/_overlapped_io.py`, which issues the operation, treats a returned
or raised `ERROR_IO_PENDING` as in flight, waits on the operation event and, on
the server, the shutdown event for the remaining budget, and on expiry or
shutdown cancels and drains the operation before the buffer is released. The
client previously ran its I/O on a helper thread and cancelled a blocked
`ReadFile` with `CancelSynchronousIo`; it now does the issue, wait, cancel, and
drain on the calling thread, so both ends share one cancellation model and no
thread lingers to own the handle.

#### Dispatch and observability decision (2026-08-21)

The IPC dispatch metadata stores public hook names, and both the Unix-domain-
socket and Windows named-pipe transports share `_request_pipeline`. Dispatch
remains virtual, so subclasses can override the server hooks. The payload
parser and validator run before any hook invocation. Observability records only
bounded request metadata and never payload data.

##### Empty reads and disconnected clients

An empty read means the peer closed the connection without sending a request,
which includes readiness probes. The server logs it at INFO level, emits an
`ipc.server.connection` event with outcome `receive_closed`, and sends no
reply. Malformed or unsupported content retains its error log and receives a
bounded error response with exit status 1. Requests that fail validation
receive the same form of response. Only valid requests reach a handler.

For screen readers: The client sends a request to IPCHandler. The handler
passes the raw bytes to request_pipeline, which returns response bytes. The
handler writes and flushes the reply. If the client disconnects before the
reply is written, the handler logs a debug message and returns without a
traceback.

```mermaid
sequenceDiagram
    participant Client
    participant Handler as IPCHandler
    participant Pipeline as request_pipeline
    participant Logger

    Client->>Handler: send request
    Handler->>Pipeline: _request_pipeline(raw, unix)
    Pipeline-->>Handler: response_bytes
    Handler->>Client: wfile.write(response_bytes)
    Handler->>Client: wfile.flush()
    alt client disconnected before reply
        Client--xHandler: OSError
        Handler->>Logger: debug("IPC client disconnected before reply was written")
    end
```

_Figure: IPC reply writes and client-disconnect handling._

#### Observability seam and correlation identifiers (2026-08-28)

`cmd_mox.ipc._observability` is a dependency-free seam shared by the client and
both server transports. It defines a frozen `IPCEvent` carrying only bounded
dimensions — `operation`, `transport`, `kind`, `selection_mode`, `outcome`,
`cache_name`, `cache_outcome`, `error_category`, `attempt`, `duration_ms`,
`message_size`, and `correlation_id` — renders applicable values as structured
logging fields and logs them at INFO. The in-process registry uses a narrower
counter key: message kinds and caller-defined exception class names remain
available in logs but do not label counters; closed backend and named-pipe
error categories do. Tests assert on emissions through `capture_events()` and
`counter_snapshot()` rather than an external metrics collector. The module
documents a never-log list: command names, arguments, standard streams,
environments, socket paths, exception messages, and raw payloads must never
become fields.

Requests carry an opaque `correlation_id` as a top-level envelope field beside
`kind`. The client reuses the model's `invocation_id` when the request already
has one and otherwise mints a fresh `uuid4().hex`; identifiers are never
derived from request content. The server strips both envelope fields before
validating the body, so `Invocation`/`PassthroughResult` never see them, and
carries the identifier on `ParsedRequest`. When an older shim omits the field,
the server falls back to the validated model's `invocation_id` and otherwise
omits the dimension rather than manufacturing a substitute. The field is
optional on the wire, so servers still accept requests without it.

Client events use the operations `ipc.client.request` (outcomes `started`,
`success`, `error`) and `ipc.client.connect_retry` (outcome `attempt_failed`,
with a 1-based `attempt`). Server dispatch keeps the existing
`IPC dispatch outcome` record under the `ipc.dispatch` operation, now also
carrying `transport` and `correlation_id`.

Unix backend creation emits `ipc.backend_selection` events at the cached
inner-class lookup and backend construction boundaries. The `selection_mode`
dimension is one of `native`, `compatibility`, `windows_unsupported`, or
`unsupported_platform`; cache observations name either `unix_server_base` or
`inner_server_class` and report `hit` or `miss`. Outcomes distinguish selected
bases, cache accesses, failed resolution, Windows rejection, and
backend-construction failure. Error categories are fixed values such as
`unsupported_platform`, `windows_unsupported`, and `os_error`; exception
messages and socket paths never enter logs or counters. The cached resolver
itself remains free of logging side effects.

Shim failures while reading stdin or writing and flushing response streams use
the same seam with fixed operation, outcome, and error-category values, a
duration, and a correlation identifier when available. Passthrough reporting
already emits `ipc.client.request` events, while Unix server response-write
failures and both transports' connection outcomes emit `ipc.server.connection`
events. These additions retain the never-log rules: event fields contain no
exception messages or stream content. Events are sent to structured logging and
counted in process; the seam has no external metrics or tracing collector.

Each passthrough has three timed phases. The controller emits
`passthrough.prepare` and `passthrough.finalize`. The shim records
`passthrough.execute` in process only, so a logging handler cannot change the
child's standard error. Each phase includes elapsed milliseconds, a success or
error outcome and the bounded invocation identifier when available. A non-zero
child exit still completes execution successfully. Counters omit the
identifier. No phase includes command arguments, environment keys or values,
stream contents or exception messages. Captures are local to each process.

#### Named-pipe resource bounds (2026-08-28)

The Windows named-pipe transport bounds concurrency, message size, and client
lifetime so a single misbehaving peer cannot exhaust the server. The bounds
themselves are transport-neutral and live in `cmd_mox.ipc._limits`, which both
transports import: `MAX_ACTIVE_CLIENTS` (64) caps simultaneously served clients
through a `threading.BoundedSemaphore` acquired non-blockingly *before* a
worker thread is spawned, `MAX_MESSAGE_SIZE` (8 MiB) caps a single message, and
`ClientSlot` beside `acquire_client_slot` accounts for one admitted client. The
named-pipe modules re-export those names to keep their existing import surface
stable. `cmd_mox.ipc._named_pipe_limits` adds only the pipe-only worker event
vocabulary. `CLIENT_READ_TIMEOUT_SECONDS` (30.0) bounded how long one client
could take to deliver its request; that limit was later removed.
`read_pipe_message` stops reading once the size limit would be exceeded,
discards the buffered prefix, and raises `PipeMessageTooLargeError`, a
`MessageTooLargeError` subclass that keeps the named-pipe wording while
carrying byte counts only and never message data.

> **Superseded (2026-11-17):** `CLIENT_READ_TIMEOUT_SECONDS` is removed. One
> `outer.timeout` budget now bounds both the request read and the reply
> delivery; see "Unified IPC deadline semantics (2026-11-17)" above. The other
> limits described below still apply.

Each admitted client owns exactly one permit. The accept loop acquires it, the
worker's `finally` block releases it, and the accept loop releases it itself
when the thread fails to start; `ClientSlot.release` latches under a lock, so
no exit path can release twice or miss a release. Refusals never break the
accept loop: the handle is disconnected and closed, and serving continues.

Reads and replies are cancellable rather than watchdogged. Pipe instances are
created with `FILE_FLAG_OVERLAPPED`, and `ConnectNamedPipe`, `ReadFile` and the
reply `WriteFile` are issued asynchronously and then awaited with
`WaitForMultipleObjects` on the operation's event plus a Win32 shutdown event.
A deadline or a `stop()` therefore wakes the waiting thread itself, which
cancels with `CancelIoEx` and drains with `GetOverlappedResult` before
releasing the buffer, so no thread is left blocked in the kernel.
`ConnectNamedPipe` is always passed an `OVERLAPPED` because a null one is
documented to report completion incorrectly on an overlapped handle.

Workers emit a small lifecycle vocabulary under the operation
`ipc.named_pipe.worker` with `transport="named_pipe"` and outcomes `admitted`,
`rejected`, `completed`, and `read_size_rejected`. Rejections carry
`error_category`, completions carry `duration_ms`, and read-size rejections
carry `message_size`. No worker event carries a `correlation_id`: a worker
never parses the envelope, so none is available, and the size rejection happens
before parsing. The correlated record remains the `ipc.dispatch` event.

A connection's own fate is not a worker event. The named-pipe worker reports a
timeout, a peer close, and a dropped reply through the shared
`ipc.server.connection` vocabulary in `cmd_mox/ipc/_connection_events.py`,
exactly as the Unix transport does, so the same failure yields the same
`(outcome, error_category)` pair on either platform. The worker vocabulary
therefore describes only the worker's resource lifetime: it was admitted, it
was refused, or it completed.

When `IPCServer.start()` executes inside an active :class:
`~cmd_mox.environment.EnvironmentManager`, the manager exports both the socket
and timeout environment variables automatically. This keeps tests and shim
workflows from having to patch :mod:`os.environ` manually when they rely on the
higher-level context manager.

#### POSIX IPC deadline and request rejection (2026-10-09)

CMOX_IPC_TIMEOUT yields two deadlines on POSIX, not one shared budget. Stdin
capture starts its own deadline when :func:`cmd_mox._stdin_capture.read_stdin`
is entered, because the shim hands that function only the configured timeout.
The IPC deadline is anchored separately where `main()` starts, and applies to
Unix socket connection attempts and retry backoff, request sending, response
reads, and passthrough reporting. Each socket wait receives only the remaining
budget, so partial response chunks and retries cannot restart the IPC timeout.
A capture that uses its whole timeout therefore leaves the IPC exchange
correspondingly less time, and a later expiry of the anchored deadline is
reported without retrying. Windows keeps its named-pipe timeout behaviour. Read
failures still use the shim's controlled IPC diagnostic.

> **Superseded (2026-10-26):** the bounded stdin work that followed this
> decision extended the capture deadline to every stream kind, and it is what
> split stdin capture out of the single POSIX deadline described here. See
> "Implementation Notes" above for the strategy table and the script entry
> point that terminates the process when a reader cannot be interrupted.
>
> **Superseded further (2026-11-17):** one absolute deadline is now anchored in
> `main()` on both platforms, stdin capture spends what start-up left of it
> rather than starting its own, and the named-pipe client shares it, so the
> POSIX and Windows IPC exchanges follow the same rule. The server likewise
> shares one per-connection budget between the request read and the reply
> delivery. See "Unified IPC deadline semantics (2026-11-17)" below.

#### Unified IPC deadline semantics (2026-11-17)

`CMOX_IPC_TIMEOUT` yields one absolute deadline per shim, anchored in `main()`
before stdin capture on both platforms. The Windows special case that left the
named-pipe client without that deadline is gone: `_send_pipe_request` computes
one deadline when the connection context has none and passes it to the connect,
write, and read, so a slow phase cannot renew the budget for the next one.
Stdin capture spends what start-up left of that deadline rather than starting a
fresh budget, and running the real passthrough command is not interrupted even
though its duration is charged to the same budget. On Windows, a blocked stdin
read is cancelled with `CancelSynchronousIo` and joined within a bounded grace
of about one second; an overlapped pipe operation is cancelled and then drained
with a drain that polls for a short grace then falls back to a blocking
`get_overlapped_result(wait=True)`: a cooperative cancellation reports the pipe
timeout promptly, and an uncooperative one delays the report until the
operation settles rather than freeing its buffer early.

The named-pipe transport previously bounded each client read with a fixed
30-second limit independent of the configured timeout; that limit is removed.
One per-connection deadline from `outer.timeout` now bounds both the request
read and reply delivery, so a slow reader cannot renew its budget mid-exchange,
and the shutdown event ends a reply wait when the server stops.

Reply delivery no longer relies on `FlushFileBuffers`. On a server-side pipe
handle that call does wait until the client has read the buffered data, but it
takes no timeout and cannot be cancelled, so a client that never reads blocks
the handler and server shutdown indefinitely. The transport instead writes the
reply with one overlapped `WriteFile`, then issues a bounded overlapped read
and treats the client's close (`ERROR_BROKEN_PIPE` or `ERROR_NO_DATA`) as the
acknowledgement. The close acknowledges the exchange, not consumption: a reply
that fits the pipe buffer is completed by `WriteFile` before the client reads
it, so a client that closes without reading is still reported as delivered,
matching what a successful Unix flush guarantees. Unexpected data leaves the
reply unconfirmed and is reported as a `response_dropped` connection event; a
timeout is a `response_dropped`/`timeout` connection event and a stop is
reported on the worker lifecycle as a `ServerStopped` completion. A budget
spent during dispatch withholds the reply while leaving the handler's side
effects committed. The Unix handler applies the same per-connection budget: the
socket timeout is re-drawn before the reply write and again before the flush,
and a spent budget takes the `response_dropped` path. On Windows both the reply
write and the probe read run through `cmd_mox/ipc/_overlapped_io.py`, which on
expiry or shutdown cancels the pending operation and then drains it. The drain
polls for a short grace so a cooperative cancellation settles promptly, then
falls back to a blocking wait: Win32 requires the `OVERLAPPED` and its buffer
to stay valid until the operation completes, so freeing them under an
uncooperative driver would be unsafe.

`accept_timeout` is the accept loop's poll interval on both transports. Unix
passes it to `serve_forever` instead of assigning `server.timeout`, bounded to
the longest wait a selector accepts, and the Windows connect wait is sliced at
it, re-waiting on the same pending `ConnectNamedPipe` so a client arriving
between slices is not dropped. It never limits how long a client may take to
connect. On Unix it also bounds how long an idle `stop()` takes to be noticed;
on Windows `stop()` signals the accept wait's stop event, so shutdown is
immediate whatever the interval.

The Unix server applies a read deadline to each accepted connection. A
non-empty malformed or invalid request receives a bounded error response that
the shim can decode and report. An empty read means the peer closed without a
request, which includes the server's readiness probes; it is logged as a closed
connection and receives no response frame. If the peer closes while a response
is being written, the server logs the same connection-drop class. Shim-side IPC
failures, including response writes and passthrough reporting, produce a
controlled diagnostic and exit status rather than an unhandled traceback. If
passthrough reporting fails, the shim still writes the captured command output
before exiting.

To avoid races and corrupted state, `IPCServer.start()` first checks if an
existing socket is in use before unlinking it. After launching the background
thread, the server polls for the socket path using an exponential backoff to
ensure it appears before clients connect. On the client side, `invoke_server()`
retries connection attempts with a linear backoff and small jitter to avoid
retry storms and transparently switches to a Windows named pipe when
``os.name == 'nt'``. Retry behaviour is configured via the frozen `RetryConfig`
dataclass, which groups the attempt count (`attempts`), backoff, and jitter
parameters. The Unix socket and named pipe clients both delegate to a shared
`_retry_with_backoff` helper so jitter bounds, logging, and retry calculations
are tuned in one place rather than duplicated across transports. The client
then validates that the server's reply is valid JSON, raising a `RuntimeError`
if decoding fails. These safeguards make the IPC bus robust on slower or
heavily loaded systems.

#### Unix socket resource bounds (2026-11-17)

The POSIX transport enforces the same concurrency and message-size bounds as
the named-pipe transport, using the shared definitions in `cmd_mox.ipc._limits`.
`MAX_ACTIVE_CLIENTS` (64) is enforced by a `threading.BoundedSemaphore`, and
`MAX_MESSAGE_SIZE` (8 MiB) is enforced by `socket_utils.read_until_eof`, which
both the client and the server use in place of their former read-to-EOF loops.

The reader is bounded in both directions. It requests
`min(chunk_size, max_bytes - received + 1)` bytes per receive, so the read at
the limit becomes a one-byte EOF probe: a payload of exactly 8 MiB followed by
EOF succeeds, while a single further byte proves the message is oversized.
Bytes accumulate in one `bytearray` rather than one object per receive, so a
peer that dribbles minimal fragments cannot inflate retained storage beyond the
byte budget. An oversized message drops its buffered prefix before raising
`MessageTooLargeError`, which carries byte counts only. Both transports default
to a 64 KiB receive chunk.

`_InnerServer.process_request` acquires one permit without blocking before it
asks the thread mixin for a worker. At capacity it emits a `rejected`
connection event with `error_category="ClientLimitReached"` and closes the
request without starting a thread or writing a frame. If the worker thread
cannot start, it returns the permit, emits `rejected` with
`error_category="ThreadStartFailed"`, and re-raises so `socketserver` still
reports the failure and closes the socket. `_InnerServer.shutdown_request`
calls the superclass close in a `try` and returns the permit in `finally`, so
the accept loop, an early-finishing worker, and a failing handler all release
exactly once; repeated cleanup finds no permit and does nothing. Permits are
not released in `stop()` or `server_close()`, because a worker that outlives
the listener owns its permit until its own request socket closes. Each
restarted backend constructs a fresh semaphore, so permits are never inherited
across instances.

`_IPCHandler.handle` catches `MessageTooLargeError` before the socket failures.
It emits one `read_size_rejected` connection event carrying the observed
`message_size` and the elapsed duration, logs a fixed message, and returns
without dispatch or a response, so the client sees EOF rather than a misleading
error frame. No payload byte or exception message reaches the event or the log.

Connection events use the shared, transport-neutral outcomes `receive_timeout`,
`receive_closed`, `response_dropped`, `read_size_rejected`, and `rejected`,
with bounded categories `timeout`, `peer_closed`, `transport_error`,
`MessageTooLargeError`, `ClientLimitReached`, `ThreadStartFailed`, and
`ServerStopping`. Both transports map their own failures onto this one set, so
a timeout, a peer close, and a dropped reply produce the same
`(outcome, error_category)` pair on Unix and Windows; a cross-transport
snapshot test pins that equivalence. Counter keys approve these categories
alongside the backend and named-pipe lifecycle vocabularies; `message_size` is
logged but excluded from the key because an exact byte count has unbounded
cardinality. Because the connection categories are retained, a Unix timeout and
a Unix peer close keep separate counters instead of collapsing into one.

Both transports now apply one per-connection budget to the request read and the
reply delivery, so neither end can renew it mid-exchange. On POSIX the socket
timeout is re-drawn from that deadline before each receive and before the reply
write and flush, so trickled bytes cannot extend the budget. On Windows each
overlapped wait is bounded by the time remaining on the same deadline, with
cancellable overlapped reads. The client applies its own anchored deadline to
connection attempts, request sending, and response reads.
```mermaid
classDiagram
    class IPCServer {
        - Path socket_path
        - float timeout
        - BaseServer _server
        - Thread _thread
        + __enter__() IPCServer
        + __exit__(exc_type, exc, tb) None
        + start() None
        + stop() None
        + handle_invocation(invocation: Invocation) Response
    }
    class InnerServerFactory {
        <<cached function>>
        + _inner_server_cls()
    }
    class UnixServerBaseResolver {
        <<cached function>>
        + resolve_unix_server_base()
    }
    class _InnerServer {
        - IPCServer outer
        + __init__(socket_path: Path, outer: IPCServer)
    }
    class _IPCHandler {
        + handle() None
    }
    class Invocation {
        + str command
        + list[str] args
        + str stdin
        + dict[str, str] env
        + str stdout
        + str stderr
        + int exit_code
    }
    class Response {
        + str stdout
        + str stderr
        + int exit_code
        + dict[str, str] env
        + PassthroughRequest | None passthrough
    }
    IPCServer --> InnerServerFactory : requests class when creating backend
    InnerServerFactory ..> UnixServerBaseResolver : resolves platform base
    InnerServerFactory ..> _InnerServer : creates and caches
    _InnerServer --> _IPCHandler : uses
    class WireMapping {
        + decode_invocation() Invocation
        + decode_passthrough_result() PassthroughResult
        + decode_response() Response
        + response_to_payload() dict
    }
    _IPCHandler --> WireMapping : maps payloads
    WireMapping --> Invocation : decodes
    WireMapping --> Response : encodes
    _IPCHandler --> Response : returns
    IPCServer --> Invocation : handles
    IPCServer --> Response : returns
```
```mermaid
sequenceDiagram
    actor Shim
    participant IPCServer
    participant Handler as _IPCHandler
    participant App as Application Logic

    Shim->>IPCServer: Connect via Unix socket
    Shim->>IPCServer: Send JSON Invocation
    IPCServer->>Handler: Pass connection
    Handler->>Handler: Parse Invocation
    Handler->>App: handle_invocation(Invocation)
    App-->>Handler: Response
    Handler->>Shim: Send JSON Response
    Shim->>Shim: Write stdout, stderr, exit code
```

The following diagram expands on the transport differences when the controller
boots an IPC server on Windows versus POSIX hosts.

```mermaid
sequenceDiagram
    participant Controller
    participant Server
    participant Client
    participant WindowsPipe as "Windows Named Pipe (Windows only)"
    participant UnixSocket as "Unix Domain Socket (POSIX only)"
    Controller->>Server: Start IPC server
    alt Windows
        Controller->>Server: Select NamedPipeServer
        Server->>WindowsPipe: Create named pipe (derive name from socket path)
        WindowsPipe-->>Server: Ready event set
        Client->>WindowsPipe: Connect to named pipe
        WindowsPipe->>Server: Forward request
        Server->>Client: Send response
    else POSIX
        Server->>Server: Call cached inner-server factory
        Server->>Server: Resolve and cache Unix server base
        alt ThreadingUnixStreamServer available
            Server-->>Server: Use native threaded server class
        else Only UnixStreamServer available
            Server-->>Server: Compose UnixStreamServer with ThreadingMixIn
        else No Unix server class available
            Server-->>Controller: Raise RuntimeError
        end
        Server->>UnixSocket: Create Unix domain socket
        UnixSocket-->>Server: Socket ready
        Client->>UnixSocket: Connect to socket
        UnixSocket->>Server: Forward request
        Server->>Client: Send response
    end
```

The relationships between the Windows transport helpers are summarized below.

```mermaid
erDiagram
    Path ||--o| NamedPipeServer : derives
    NamedPipeServer ||--|{ _NamedPipeState : manages
    NamedPipeServer ||--|| Win32NamedPipeBackend : "injects into state"
    _NamedPipeState }o--|| NamedPipeBackend : uses
    Path ||--|{ derive_pipe_name : input
    derive_pipe_name }|--|| WINDOWS_PIPE_PREFIX : uses
    NamedPipeServer ||--|| derive_pipe_name : uses
```

### 3.3 The Environment Manager

This component will be implemented as a robust, exception-safe context manager
that handles all modifications to the process environment.

- On `__enter__`:

  1. It will save a copy of the original `os.environ`.

  2. Create the temporary shim directory.

  3. Prepend the shim directory's path to `os.environ`.

  4. Set any other necessary environment variables for the IPC
     mechanism, such as `CMOX_IPC_SOCKET`. Clients may additionally honour
     :data:`cmd_mox.environment.CMOX_IPC_TIMEOUT_ENV` to override the default
     connection timeout.

- On `__exit__`:

  1. Execute in a `finally` block to guarantee cleanup, even if the test fails
     with an exception.

  2. Restore the original `PATH` and unset any `CmdMox`-specific environment
     variables.

  3. Perform a recursive deletion of the temporary shim directory and all its
     contents (symlinks and the IPC socket).

The manager is not reentrant. Nested usage would overwrite the saved
environment snapshot, so attempts to use it recursively will raise
`RuntimeError`. Instead of clearing `os.environ` on exit, the manager restores
only those variables that changed and removes any that were added. This
approach avoids disrupting other threads that might rely on the environment
remaining mostly stable.

This rigorous management ensures that each test runs in a perfectly isolated
environment and leaves no artefacts behind, a critical requirement for a
reliable testing framework.

`CmdMox` enforces this guarantee even when replay aborts unexpectedly. The
controller treats any failure while starting the IPC server—including
``KeyboardInterrupt`` and ``SystemExit``—as a signal to immediately invoke the
environment manager's teardown routine before re-raising the error. Capturing
``BaseException`` in :meth:`CmdMox.replay` ensures that shim directories,
socket files, and `PATH` mutations are reversed deterministically so users
never have to remember to manually call :meth:`CmdMox.__exit__` after an
interrupt.

### 3.4 The Invocation Journal

The Invocation Journal is a simple but crucial in-memory data structure within
each `CmdMox` controller instance. A `collections.deque` backs the journal,
preserving call order and enabling efficient pruning when bounded. It stores a
chronological record of command calls during replay.

Each time the IPC server receives an invocation report from a shim, it
constructs an `Invocation` object containing the command name, arguments,
`stdin`, and environment. The controller selects and applies a response before
appending non-passthrough invocations to the journal, so those entries also
contain the resulting `stdout`, `stderr`, and `exit_code`. Passthrough
invocations are appended after the shim reports their command results.
`verify()` does not read the bounded diagnostic journal directly. It uses a
separate internal verification record of immutable snapshots that retains mock,
spy, unregistered-command and ordered-stub calls for the whole replay, so a
bounded journal cannot hide a discrepancy, and mutating the public journal
cannot alter verification. Each record also stores the double the call was
dispatched to, or `None` when no double existed, so a double registered later
cannot retroactively claim an earlier call as expected or count it toward its
expectation. The record shares the journal's completion order and is cleared
with it when replay starts. An unbounded journal retains every call, so
`in_order()` may be applied after calls complete; a bounded controller discards
unordered stub calls and rejects late `in_order()` for them.

## IV. Feature Deep Dive: Stubbing

This section details the implementation of the simplest form of test double:
the stub. Stubs are essential for satisfying dependencies of the system under
test without coupling the test to the implementation details of those
dependencies.

### 4.1 Simple, "Fire-and-Forget" Replacements

The primary use case for a stub is to provide a fixed, predictable response. An
API call like `mox.stub('grep').returns(stdout='match', exit_code=0)` initiates
the following process:

1. **Configuration:** The call creates a `Stub` configuration object within the
   `CmdMox` controller. This object stores the command name (`grep`) and the
   associated response data (stdout, stderr, exit code).

2. **Replay Phase:** During `mox.replay()`, this configuration is made available
   to the IPC server thread. It might be stored in a simple dictionary mapping
   command names to stub configurations.

3. **Invocation:** When the code under test executes `grep`, the `grep` shim is
   invoked. The shim connects to the IPC server and reports its invocation.

4. **Response:** The IPC server looks up `grep` in its stub configurations. It
   finds the defined behaviour and sends a JSON response like
   `{'stdout': 'match', 'stderr': '', 'exit_code': 0}` back to the shim.

5. **Execution:** The shim receives this payload, prints "match" to its
   `stdout`, and exits with status 0.

6. **Verification:** During `mox.verify()`, stubs are not checked. If the
   `grep` command is never called, the test still passes. This
   "fire-and-forget" nature is the defining characteristic of a stub.

   Implementation-wise, the controller marks only mocks as "expected". Unused
   stubs therefore never raise `UnfulfilledExpectationError` during
   verification. Stub invocations still appear in the global journal for later
   inspection.

### 4.2 Advanced Stubs: Callable Handlers

To support dynamic or stateful behaviour, `CmdMox` allows stubs to be
configured with a callable handler via the `.runs()` method, for example:
`mox.stub('date').runs(my_date_handler)`.

The implementation of this feature leverages the IPC architecture:

1. The `my_date_handler` callable itself is a Python object that exists only in
   the main test process. It is *not* serialized or sent to the shim process.

2. When the `date` shim is invoked and reports its call to the IPC server, the
   server identifies that the corresponding stub is configured with a `.runs()`
   handler.

3. An IPC request-handler worker thread—which runs within the main test process
   and therefore has direct access to `my_date_handler`—executes the handler.
   It passes the structured `Invocation` object as an argument to the handler;
   after the handler returns, the controller applies the resulting output
   streams and exit code to that invocation.

4. The handler performs its logic (which can involve accessing or modifying
   state within the test function's scope) and returns a result tuple:
   `(stdout_bytes, stderr_bytes, exit_code)`.

5. The IPC server serializes this dynamic result and sends it back to the `date`
   shim, which then acts accordingly.

This powerful feature enables the creation of sophisticated stubs that can, for
instance, return different values on subsequent calls, simulate I/O operations,
or interact with other components of the test setup, far exceeding the
capabilities of static mocks defined in shell scripts.

## V. Feature Deep Dive: Mocking

This section details the implementation of the library's core feature: strict,
verifiable mocking. Mocks are the foundation of the "Record-Replay-Verify"
paradigm and are used to assert that the system under test interacts with its
external dependencies in a precisely defined manner.

```mermaid
sequenceDiagram
    participant Test as Test Code
    participant CmdMox as CmdMox
    participant Double as CommandDouble
    participant Shim as Shim
    participant IPC as IPC Server

    Test->>CmdMox: Setup mock with expectations (args, stdin, env, order, times)
    Test->>Shim: Run command (with args, stdin)
    Shim->>IPC: Send invocation (args, stdin)
    IPC->>CmdMox: Forward invocation
    CmdMox->>Double: Match invocation (args, stdin, env)
    alt Match success
        Double->>CmdMox: Return response (stdout, stderr, env)
        CmdMox->>IPC: Send response
        IPC->>Shim: Return response
        Shim->>Shim: Inject env if present
        Shim->>Test: Return output
    else Match failure
        CmdMox->>IPC: Return error
        IPC->>Shim: Return error
        Shim->>Test: Raise error
    end
    Test->>CmdMox: verify()
    CmdMox->>Double: Check call count, order, expectations
    alt All expectations met
        CmdMox->>Test: Success
    else Expectation failed
        CmdMox->>Test: Raise verification error
    end
```

### 5.1 The Argument Matching Engine and Comparators

To provide flexibility beyond exact argument matching, `CmdMox` will include a
rich set of comparator objects, directly inspired by the comparators in PyMox.
These objects allow for defining expectations based on patterns and properties
rather than just literal values.

The library will provide a suite of built-in comparators:

- `cmd_mox.Any()`: Matches any single argument at a given position.

- `cmd_mox.IsA(type)`: Matches any argument that is an instance of the given
  Python type (after basic parsing).

- `cmd_mox.Regex(pattern: str)`: Matches any argument that conforms to the given
  regular expression.

- `cmd_mox.Contains(substring: str)`: Matches any argument that contains the
  given substring.

- `cmd_mox.StartsWith(prefix: str)`: Matches any argument that starts with the
  given prefix.

- `cmd_mox.Predicate(callable)`: The most flexible comparator. It accepts a
  callable that takes the argument as input and returns `True` for a match and
  `False` otherwise.

A position may also hold a literal string, which matches only an identical
argument, so `with_matching_args('clone', Any())` mixes exact and flexible
matching. When a developer defines an expectation using
`with_matching_args(IsA(str), Regex(r'--file=\S+'))`, these comparator objects
are stored as part of the `Expectation` configuration. During the replay phase,
when the IPC server receives an invocation from a shim, it iterates through its
list of recorded expectations. For each expectation, it compares the incoming
arguments against the stored comparators to determine if there is a match. This
engine is the key to writing flexible yet precise tests. If a comparator
rejects an argument, the verifier reports the failing index and comparator
representation to aid debugging. If a comparator raises an exception, the
message includes the exception type and text. These diagnostics originate from
`Expectation.explain_mismatch()`. It pinpoints the failing argument index and
comparator.

### 5.2 Verification Logic: The Heart of `mox.verify()`

The `mox.verify()` method encapsulates the most complex logic in the library.
Its purpose is to algorithmically reconcile the list of predefined
`Expectation` objects with the chronological `InvocationJournal` collected
during the replay phase. A mismatch of any kind constitutes a test failure.

The verification algorithm will perform several critical checks:

1. **Unexpected Invocations:** It iterates through the `InvocationJournal`. For
   each actual invocation, it checks if it matches any of the recorded
   expectations. If an invocation occurs that does not match *any* unfulfilled
   expectation, it signifies an unexpected command call. This immediately
   raises an `UnexpectedCommandError`, analogous to PyMox's
   `UnexpectedMethodCallError`. The error message will clearly state the
   unexpected command that was called.

2. **Unfulfilled Expectations:** After checking all actual invocations, the
   algorithm checks if any `Expectation` objects remain unfulfilled. If an
   expectation was recorded but never matched by an actual invocation, it
   raises an `UnfulfilledExpectationError`. This is equivalent to PyMox's
   "Expected methods never called" error and is critical for ensuring that the
   code under test is actually exercising its dependencies as intended.

3. **Incorrect Call Counts:** For mock expectations, and for spy expectations
   whose count was set explicitly with `.times(N)` or `.times_called(N)`, the
   verifier ensures that the expectation was met exactly `N` times. If it was
   met more or fewer times, a `VerificationError` is raised. The count check
   covers every mock and every spy that set a count explicitly, while a spy
   without an explicit count is permissive and a stub is intentionally
   non-strict and ignores counts. Ordering is separate: an `.in_order()`
   expectation is expanded to its configured count, so an uncounted ordered
   spy's default count of one must still match the journal exactly. Because
   verification runs before the IPC server stops, the count check also includes
   passthrough spy calls that are still in flight, so a call that has started
   but not yet reported its result still counts: it can satisfy a positive
   count and can also cause an excess-count failure.

4. **Order Violations:** For expectations whose `ordered` flag is set, the
   verifier ensures that their matching invocations follow the creation order
   of the registered doubles. It maintains a pointer to the "current" expected
   ordered call and advances it only when a match is found. An out-of-order
   call is treated as an unexpected invocation.

The error messages generated by `verify()` are a key part of the user
experience. They will be meticulously crafted to provide maximum diagnostic
information, showing the expected call (including arguments and comparators)
and contrasting it with the actual call that was received, or noting its
absence entirely.

## VI. Feature Deep Dive: Spying

Spying provides a more flexible, observational approach to testing
interactions, complementing the strictness of mocks. Spies are useful for when
the exact details of an interaction are not critical to the test's success, but
the developer still wants to assert that a call was made.

### 6.1 The Spy API and Invocation History

Creating a spy is straightforward: `spy = mox.spy('curl')`. This registers
`curl` as a spied command. By default, a spy will act like a stub that does
nothing and returns a successful exit code. Its primary purpose is to record
calls.

Spies are observational by default. Calling `times(count)` or its spy-flavoured
alias `times_called(count)` on a spy marks the count as explicit, and
`mox.verify()` then enforces it: too few calls raise
`UnfulfilledExpectationError`, and too many raise `UnexpectedCommandError`. An
uncounted spy's own count is never checked, though an `in_order()` spy is still
expanded to its count (one by default) for the ordering check.

After `mox.verify()` has been called (which for an uncounted, unordered spy
confirms only that no unexpected errors occurred and performs cleanup), the
test can inspect the spy object to access its recorded history. The spy object
will expose a public API for this purpose:

- `spy.call_count`: An integer representing the total number of times the
  command was called.

- `spy.invocations`: A list of `Invocation` objects, where each object provides
  structured access to a single call's details, including captured `stdout`,
  `stderr`, and `exit_code`.

- `spy.assert_called()`, `spy.assert_not_called()`, and
  `spy.assert_called_with(*args, stdin=None, env=None)`: Helpers mirroring
  `unittest.mock` assertions for presence, absence, and arguments.

*Example Assertion-Style Verification:*
```python
def test_downloader_uses_correct_user_agent(mox):
    spy = mox.spy('curl')
    spy.returns(stdout='Success') # Spies can also be given behavior
    mox.replay()

    download_file('http://example.com/file.zip')

    mox.verify()

    assert spy.call_count == 1
    invocation = spy.invocations
    assert invocation.args == ['curl', 'http://example.com/file.zip']
    assert 'User-Agent: MyDownloader/1.0' in invocation.env
```

This style of verification is less rigid than mocking and is preferred when the
goal is simply to check that "a call happened with these properties" rather
than enforcing a strict sequence of interactions.

A spy is permissive by default, but a test can opt into strictness by setting a
count with `times()` or `times_called()`. When a count is set explicitly,
verification requires exactly that many calls, including zero. This is a
deliberate asymmetry: the spy's default remains observational, while an
explicit count is a promise the test has chosen to make. Stubs are
intentionally non-strict and ignore counts entirely. The implementation tracks
the distinction with `Expectation.count_explicit`, which is excluded from
equality and repr, and `CmdMox._run_verifiers()` includes only explicitly
counted spies in the count check.

### 6.2 Passthrough Spies: The "Record Mode"

A powerful extension of the spy concept is the "passthrough" spy. This feature
enables a "record and replay" workflow for test generation, an incredibly
useful tool for bootstrapping tests for legacy systems or complex command-line
interactions, similar in spirit to the record mode of `bash_placebo`.

A passthrough spy is created with `spy = mox.spy('aws').passthrough()`. The
implementation leverages the IPC architecture in a unique way:

1. When the `aws` shim is invoked, it reports the call to the IPC server as
   usual.

2. The IPC server identifies the spy is in passthrough mode. Instead of
   returning a canned response, it sends a `PassthroughRequest` back to the
   shim containing the original `PATH`, any expectation-specific environment
   overrides, and a unique invocation identifier.

3. The shim resolves the real executable by searching the supplied `PATH`. If
   the lookup fails or the binary is not executable, the shim keeps the error
   as the passthrough result.

4. When the executable is found, the shim runs it with the recorded arguments
   and `stdin`, merging the expectation environment with the original
   invocation environment so nested commands continue to route through CmdMox.
   Expectation variables win on key conflicts to ensure overrides apply even
   when the caller already defines the same environment variable.

5. The shim sends a follow-up `PassthroughResult` message containing the real
   command's `stdout`, `stderr`, and `exit_code` to the server.

6. The server combines the invocation details with the passthrough result,
   records the invocation in the spy history and journal, and relays the final
   `Response` back to the shim so the calling process observes the real
   behaviour.

The core message types and their relationships are illustrated below:

```mermaid
erDiagram
    Invocation {
        string command
        list args
        string stdin
        dict env
        string stdout
        string stderr
        int exit_code
        string invocation_id
    }
    PassthroughRequest {
        string invocation_id
        string lookup_path
        dict extra_env
        float timeout
    }
    PassthroughResult {
        string invocation_id
        string stdout
        string stderr
        int exit_code
    }
    Response {
        string stdout
        string stderr
        int exit_code
        dict env
        PassthroughRequest passthrough
    }
    Invocation ||--o{ PassthroughRequest : "uses"
    PassthroughRequest ||--o{ PassthroughResult : "results in"
    Response ||--o| PassthroughRequest : "may contain"
    PassthroughResult ||--o| Response : "reported as"
```

The interaction between the shim, controller, and passthrough coordinator is
shown below. It captures both the passthrough and non-passthrough branches so
test authors can understand how control flows through the IPC pipeline:

```mermaid
sequenceDiagram
  autonumber
  actor Caller as Calling process
  participant Shim
  participant Server
  participant Controller
  participant Passthrough as PassthroughCoordinator
  participant Runner as RealCommand

  Caller->>Shim: invoke mocked command
  Shim->>Server: send Invocation (kind=invocation, invocation_id)
  Server->>Controller: handle invocation
  alt controller selects passthrough
    Controller->>Passthrough: prepare_request(double, invocation, PassthroughConfig, expectation_env)
    Passthrough-->>Controller: Response(passthrough=PassthroughRequest)
    Controller-->>Server: Response with passthrough
    Server-->>Shim: Response with PassthroughRequest
    Shim->>Runner: resolve real command (override or PATH) and run (env, timeout)
    Runner-->>Shim: stdout, stderr, exit_code
    Shim->>Server: kind=passthrough-result (PassthroughResult)
    Server->>Controller: handle_passthrough_result
    Controller->>Passthrough: finalize_result(PassthroughResult)
    Passthrough-->>Controller: (double, invocation, Response)
    Controller-->>Server: Final Response
    Server-->>Shim: Final Response
  else no passthrough
    Controller-->>Server: Response (normal)
    Server-->>Shim: Response (normal)
  end
  Shim-->>Caller: emit stdout/stderr and exit with code
```

To support deterministic behavioural tests, the shim honours
``CMOX_REAL_COMMAND_<NAME>`` environment variables. When present, they override
the executable path resolved in step 3, allowing tests to point a passthrough
spy at a controlled binary on disk. The override is intentionally opt-in and
namespaced so production usage continues to rely on the original `PATH`.

The immediate benefit is that a test can run against a real system while
`CmdMox` transparently records every interaction. The long-term implication is
the potential for a powerful test generation utility. A developer could run a
complex script under a `CmdMox` recorder, which would use passthrough spies to
capture all external command interactions. The recorder could then
automatically generate a complete, self-contained `pytest` file, with all the
real interactions converted into `mox.mock(...).returns(...)` definitions. This
would dramatically lower the barrier to entry for placing legacy command-line
tools under test.

## VII. Advanced Topics and Implementation Considerations

This section addresses known complexities, edge cases, and non-functional
requirements that the implementation must handle to be considered a robust and
professional-grade library.

### 7.1 Handling Complex Shell Interactions: Pipelines and Redirection

A critical aspect to define is the library's scope regarding shell syntax.
`PATH` hijacking, as a mechanism, intercepts the execution of individual
commands. It does not, and cannot, intercept or interpret the functionality of
the shell itself, such as pipelines (`|`), I/O redirection (`>`, `<`), or
process substitution (`<()`).

Therefore, the design explicitly states that `CmdMox` mocks the *tools*, not
the *shell* that glues them together. When a user needs to test a script that
contains a command like `grep foo file.txt | sort -r`, the test is not on the
pipeline itself, but on the behaviour of `grep` and `sort`.

The user would test this by executing the full command line (e.g., via
`subprocess.run(..., shell=True)`) and setting up mocks for each individual
command in the pipeline:

*Example Pipeline Test:*
```python
def test_pipeline_logic(mox):
    # Mock the first command in the pipe
    mox.mock('grep').with_args('foo', 'file.txt').returns(stdout='c\na\nb\n')

    # Mock the second command, expecting the output of the first as its input
    mox.mock('sort').with_args('-r').with_stdin('c\na\nb\n').returns(stdout='c\nb\na\n')

    mox.replay()

    # Run the actual shell command
    result = subprocess.check_output('grep foo file.txt | sort -r', shell=True, text=True)

    assert result == 'c\nb\na\n'
    mox.verify()
```

This approach correctly tests that the application invokes the constituent
commands as expected. This limitation and the proper testing pattern must be
clearly documented for users.

### 7.2 Managing the Mocked Environment

Applications often depend on environment variables. `CmdMox` must provide a way
to control the environment in which the mocked commands execute. The fluent API
will include a `.with_env(vars: dict)` method on `MockCommand`, `StubCommand`,
and `SpyCommand` objects.

When this method is used, the provided dictionary of environment variables is
stored with the expectation. This data is then passed to the shim as part of
the response payload from the IPC server. Before executing its primary action
(e.g., printing `stdout` or running a handler), the shim script will update its
own environment using `os.environ |= vars`. This ensures that any further
processes spawned by a `.runs()` handler, for example, will inherit the
correct, mock-specific environment.

### 7.3 Concurrency and Parallelization (`pytest-xdist`)

Modern test suites are frequently run in parallel using tools like
`pytest- xdist` to reduce execution time. `CmdMox` must be designed from the
ground up to be fully compatible with parallel execution, where each test
worker runs in a separate process.

The proposed IPC-based architecture is inherently conducive to safe
parallelization. The file-based communication used by shell-based mockers would
require complex file locking or intricate namespacing schemes to avoid race
conditions between parallel workers. `CmdMox` avoids this entirely.

The `pytest` fixture will be designed to be "xdist-aware." It can access the
worker ID provided by `pytest-xdist` (e.g., `gw0`, `gw1`). This ID will be
incorporated into the names of the temporary directory and the IPC socket:

- Worker 0 Directory: `/tmp/cmdmox-gw0-pid12345/`

- Worker 0 Socket: `/tmp/cmdmox-gw0-pid12345/ipc.sock`

- Worker 1 Directory: `/tmp/cmdmox-gw1-pid54321/`

- Worker 1 Socket: `/tmp/cmdmox-gw1-pid54321/ipc.sock`

Because each worker process gets its own `CmdMox` instance, its own unique shim
directory, and its own private IPC socket, there is no shared state between
workers. Each test runs in a completely isolated `CmdMox` environment,
eliminating the possibility of cross-test interference and ensuring correctness
and reliability in parallel test runs.

The implementation now enforces this isolation with automated tests. Unit tests
exercise the `EnvironmentManager` to confirm every context manager invocation
produces a distinct shim directory and socket path. Behavioural tests execute a
generated suite under ``pytest -n2`` to prove that separate workers never reuse
paths and that cleanup removes the temporary directories after each test. These
checks provide confidence that parallel execution cannot leak shims or socket
files across worker boundaries.

<!-- markdownlint-disable MD013 -->

#### Table 2: Fluent API Method Reference

This table provides a quick, scannable reference for the core Domain-Specific
Language (DSL) used to build expectations.

| Method                              | Purpose                                                           | Example                             |
| ----------------------------------- | ----------------------------------------------------------------- | ----------------------------------- |
| .with_args(\*args)                  | Specifies the exact arguments the command must be called with.    | .with_args('ls', '-l', '/tmp')      |
| .with_matching_args(\*matchers)     | Specifies literal strings or flexible argument matchers.          | .with_matching_args('clone', Any()) |
| .with_stdin(data)                   | Specifies expected stdin content. Can use strings or comparators. | .with_stdin(Contains('payload'))    |
| .with_env(vars)                     | Specifies environment variables for the command's context.        | .with_env({'API_KEY': 'secret'})    |
| .returns(stdout, stderr, exit_code) | Defines the static output and exit code of the mocked command.    | .returns(stdout=b'OK', exit_code=0) |
| .runs(handler)                      | Provides a callable for dynamic, stateful behaviour.              | .runs(my_handler_func)              |
| .times(count)                       | Sets the expected number of times the command will be called.     | .times(2)                           |
| .in_order()                         | Marks this expectation as part of an ordered sequence.            | .in_order()                         |
| .any_order()                        | Explicitly opts out of ordered verification.                      | .any_order()                        |
| .passthrough()                      | (Spy only) Executes the real command and records the interaction. | mox.spy('ssh').passthrough()        |

<!-- markdownlint-enable MD013 -->

## VIII. Conclusion and Future Roadmap

### 8.1 Summary of the `CmdMox` Design

This document outlines a comprehensive design for `CmdMox`, a Python library
poised to significantly improve the testing landscape for command-line tools
and scripts. By synthesizing the ergonomic, "Record-Replay-Verify" paradigm of
PyMox with a robust `PATH`-hijacking mechanism, `CmdMox` offers a powerful and
developer-friendly solution.

The key architectural innovations—the move from shell shims to structured IPC,
and a backend-pluggable launcher strategy (Python shim today, Rust launcher
next)—liberate the framework from the brittleness of file-based communication
and shell-wrapper edge cases. This design provides a solid foundation for
reliable, process-safe, and highly-featured test doubles. The fluent, chainable
API ensures that tests are not only effective but also readable and
maintainable. The inclusion of stubs, strict mocks, and observational spies
(including a passthrough mode) provides a complete toolkit for tackling a wide
range of testing scenarios.

#### Packaging and release

CmdMox is currently distributed as a pure-Python wheel and source distribution.
The shared build action runs plain `uv build`, which creates the source
distribution first and builds the wheel from that archive. Pull-request CI
checks that each build contains exactly one source distribution.

Tagged releases check the tag against `project.version`, attest every
distribution, and pass the attested files and Sigstore bundle together as the
`release-dist` artefact. Trusted Publishing sends only files PyPI does not
already list. The workflow then reconciles the draft GitHub Release with PyPI
using SHA-256 digests, preserving existing assets and attaching the bytes PyPI
holds. The published GitHub Release carries the same distribution bytes and
their provenance bundle. See [ADR 003](./adrs/adr-0003-release-pipeline.md) for
the decision and operating constraints.

### 8.2 Future Roadmap

While the design for version 1.0 is comprehensive for Linux, FreeBSD, and
Darwin environments, several avenues for future expansion exist.

- **Rust Mock Command Binary (Phase XIII):** To reduce fragility in launcher
  startup paths, CmdMox will introduce a native `cmdmox-mock` binary written in
  Rust. Following the structure proven in `leynos/cuprum`, CmdMox will add a
  top-level `rust/` workspace and a focused binary crate, while retaining a
  Python-side backend probe and fallback mode. This keeps the existing Python
  shim path as a compatibility and debugging reference while enabling a more
  robust default on platforms with native binaries available.

- **Windows Support:** CmdMox now provides first-class Windows support. The IPC
  layer retains Unix domain sockets where available and augments the startup
  handshake so Windows clients can detect readiness even though no filesystem
  socket appears. Shim generation currently uses the Python backend, which
  writes `<name>.cmd` launchers with CRLF line endings. Each launcher disables
  delayed expansion, sets `CMOX_SHIM_COMMAND` to the command name, and runs the
  generating interpreter (`sys.executable`) with `shim.py` and `%*`. Native
  `*.exe` launchers backed by `cmdmox-mock.exe` are planned under roadmap §13
  (§13.2–§13.3). Both the current and planned backends preserve argument
  quoting and inherit the test process environment. Environment management
  reuses the existing `PATH`-based interception, ensures `.CMD` lives in
  `PATHEXT`, and restores the original environment on teardown. Long shim paths
  are collapsed to their short (8.3) counterparts whenever the Windows
  `MAX_PATH` limit is at risk, PATH filtering treats casing consistently, and
  duplicate command names that differ only by case are rejected to avoid
  filesystem collisions. A dedicated Windows smoke job now runs in CI via the
  `windows-smoke` Makefile target, exercising mocked invocations and
  passthrough spies while publishing `windows-ipc.log` for diagnostics.

- **Record Mode (Phase XII):** The comprehensive design for Record Mode is
  detailed in Section IX. Core recording and replay are implemented:
  passthrough spy recordings are persisted as versioned JSON fixtures and
  replayed in later runs. Scrubbing utilities and the CLI tool remain planned
  under roadmap §12.3.1 and §12.5 respectively.

- **Shell Function Mocking:** The current design explicitly excludes the mocking
  of shell functions defined within a script, a notoriously difficult problem.
  Future research could explore techniques to achieve this, such as pre-
  processing the script under test to replace target function definitions with
  calls to a `cmdmox-shim` command before sourcing it. This remains a complex
  area with many edge cases.

- **Performance Optimizations:** For test suites with extremely high-frequency
  command calls, the performance of the JSON serialization and socket
  communication could become a factor. Future versions could investigate
  higher- performance IPC strategies, such as using a binary serialization
  format like MessagePack or exploring shared memory for certain use cases.

### 8.3 Design Decisions for the Initial Controller

The first implementation of the :class:`CmdMox` controller focuses on lifecycle
management and a minimal stub facility. The controller wraps
`EnvironmentManager` and `IPCServer` to orchestrate environment setup and
inter-process communication. Invocations from shims are appended to an internal
journal. When a stub is registered for a command, the controller returns the
configured :class:`Response`; otherwise it echoes the command name.

During `verify()` the controller fails if unexpected commands were executed or
if any registered mock command was never called. Stubs are ignored during this
phase. This simplified verification establishes the record → replay → verify
workflow and lays the groundwork for upcoming expectation and spy features.
```mermaid
sequenceDiagram
    actor Tester
    participant CmdMox
    participant EnvironmentManager
    participant IPCServer
    participant Shim

    Tester->>CmdMox: Create instance
    Tester->>CmdMox: stub('hi').returns(stdout='hello')
    Tester->>CmdMox: replay()
    CmdMox->>EnvironmentManager: __enter__()
    CmdMox->>Shim: create_shims()
    CmdMox->>IPCServer: start()
    Tester->>Shim: run 'hi' (as subprocess)
    Shim->>IPCServer: connect and send invocation
    IPCServer->>CmdMox: handle_invocation(invocation)
    CmdMox->>IPCServer: return Response(stdout='hello')
    IPCServer->>Shim: send response
    Shim->>Tester: output 'hello'
    Tester->>CmdMox: verify()
    CmdMox->>IPCServer: stop()
    CmdMox->>EnvironmentManager: __exit__()
```

Custom exception classes clarify failure modes: `LifecycleError` signals
improper use of `replay()` or `verify()`, `UnexpectedCommandError` indicates an
invocation without a matching stub, and `UnfulfilledExpectationError` reports
stubs that were never called. To aid debugging, these errors include the
controller's active phase in their messages.
```mermaid
classDiagram
    class CmdMox {
        - EnvironmentManager environment
        - IPCServer _server
        - bool _entered
        - str _phase
        - list expectations
        - dict stubs
        - list spies
        - deque journal
        - set _commands
        + __enter__()
        + __exit__()
        + register_command(name)
        + stub(command_name)
        + replay()
        + verify()
        - _handle_invocation(invocation)
    }
    class StubCommand {
        - str name
        - CmdMox controller
        - Response response
        + returns(stdout, stderr, exit_code)
    }
    class EnvironmentManager {
    }
    class IPCServer {
        + start()
        + stop()
        + handle_invocation(invocation)
    }
    class Invocation {
    }
    class Response {
    }
    CmdMox "1" -- "1" EnvironmentManager : uses
    CmdMox "1" -- "1" IPCServer : manages
    CmdMox "1" -- "*" StubCommand : has
    CmdMox "1" -- "*" Invocation : records
    StubCommand "1" -- "1" Response : configures
    IPCServer "1" -- "*" Invocation : handles
```
```mermaid
classDiagram
    class CmdMoxError {
    }
    class LifecycleError {
    }
    class MissingEnvironmentError {
    }
    class VerificationError {
    }
    class UnexpectedCommandError {
    }
    class UnfulfilledExpectationError {
    }
    CmdMoxError <|-- LifecycleError
    CmdMoxError <|-- MissingEnvironmentError
    CmdMoxError <|-- VerificationError
VerificationError <|-- UnexpectedCommandError
VerificationError <|-- UnfulfilledExpectationError
```

### 8.4 Design Decisions for the Pytest Plugin

The plugin exposes a `cmd_mox` fixture that yields a ready-to-use :class:
`CmdMox` instance.  The fixture enters the :class:`EnvironmentManager` before
yielding and always exits it afterwards to guarantee environment cleanup.

To support `pytest-xdist` each fixture instance incorporates the worker ID into
the temporary directory prefix.  The prefix takes the form
`cmdmox-{worker}-{pid}-` ensuring that socket paths and shim directories are
unique across parallel workers. When `PYTEST_XDIST_WORKER` is absent the
fixture falls back to `main` so the prefix becomes `cmdmox-main-{pid}-`.

### 8.5 Design Decisions for `MockCommand` Expectations

Expectation configuration now lives in a dedicated :class:`Expectation` object
held by each `CommandDouble`. Builder methods such as `with_args()` and
`with_stdin()` delegate to this object. During replay, the IPC handler merges
any `with_env()` variables into the recorded :class:`Invocation` before
executing the double. Handlers read those overrides from `Invocation.env`, and
canned responses receive them on their response environment; CmdMox does not
mutate the test process's `os.environ` while a handler runs. Verification
matches against the same `Invocation.env` observed at execution time. When the
caller supplies conflicting values the handler now raises
``UnexpectedCommandError`` so mismatched expectations fail immediately instead
of silently replacing the provided values.

`Expectation.with_env()` also validates that keys and values are non-empty
strings. This catches typos and accidental `None` values during test
configuration rather than deep within the replay loop.

Verification is split into focused components. `UnexpectedCommandVerifier`
checks that every entry in the verification record matches a registered
expectation. `OrderVerifier` receives every registered expectation in double
creation order, filters on each expectation's `ordered` flag before expanding
counts, and then ensures the flagged expectations appear in the same relative
order in the verification record. It filters the record to invocations that
match those expectations so interleaved unordered mocks, even when they share a
command name, are ignored. `CountVerifier` verifies that each expectation was
met exactly the declared number of times. This modular approach simplifies the
logic within :meth:`CmdMox.verify` and clarifies how mixed ordered and
unordered calls are handled.

The verifiers now emit diff-style diagnostics that show the expected call, the
actual invocation, and any mismatching context such as stdin or environment
variables. Environment values are passed through `mask_env_value` and command
arguments through `format_args` in :mod:`cmd_mox.domain`, the shared formatters
for diff-style diagnostics. These helpers reduce credential exposure in failure
messages, but they do not make every diagnostic safe to share: stdin can appear
verbatim in a deferred verification message, so inspect diagnostics before
copying them into a bug report. The helpers build on
`is_sensitive_recording_env_key`, the classifier that recording redaction and
expectation mismatch reasons already use, which masks segment-style keys such as
`DB_PWD`, `GITHUB_KEY`, `*_PASSPHRASE`, and `*_CREDENTIALS` as well as the
substring tokens `secret`, `token`, `api_key`, and `password`. A false positive
such as `TOKENIZER` only hides one value from a diagnostic, so the shared
vocabulary favours consistency over precision. `UnexpectedCommandVerifier`
tracks call counts as it scans the journal, raising immediately when a mock is
invoked more often than permitted. `OrderVerifier` prints both the expected and
observed sequences with the first divergence highlighted, while `CountVerifier`
lists the recorded invocations for expectations that were never fulfilled.
These detailed reports make it obvious what changed between record and replay,
reducing the time spent reverse-engineering verification failures.

To keep the expectation matcher readable, `Expectation.matches` now delegates
individual checks to small helper methods. These helpers verify the command
name, arguments, standard input, and environment separately, reducing
cyclomatic complexity without altering behaviour.

The controller's `replay()` and `verify()` methods were likewise broken down
into dedicated helper functions such as `_check_replay_preconditions` and
`_finalize_verification`. This keeps the high-level workflow clear while
localizing error handling and environment cleanup details.

### 8.6 Design Decisions for `SpyCommand`

Spies now support a `passthrough()` mode that executes the real command instead
of a canned response. When a passthrough spy is invoked the controller
constructs a `PassthroughRequest` containing the original `PATH`, expectation
environment overrides, and a unique invocation identifier. The shim resolves
the real command, then executes it through Cuprum
(`cmd_mox/_cuprum_execution.py`) and reports the captured result via a
`PassthroughResult` message. Cuprum is imported lazily on this path only, so
mocked calls never pay its import cost; the shim extends its anchored IPC
deadline by the import duration so that cost is not charged to the caller's
budget. When Cuprum is not importable — for example under a system Python
outside the virtual environment — an equivalent standard-library launch runs
the command instead, preserving the passthrough contract. The controller merges
the outcome into the invocation journal and spy history before replying to the
shim. This split keeps the server thread lightweight while ensuring passthrough
invocations faithfully reproduce the real command's behaviour. See
[the Cuprum adoption assessment](cuprum-adoption-assessment.md) for the site
classification and retained mechanisms.

To simplify post-replay assertions, spies expose `assert_called`,
`assert_not_called`, and `assert_called_with` methods modelled after
`unittest.mock`. `assert_called_with` accepts optional `stdin` and `env`
keyword arguments to verify standard input and environment variables. Each
helper raises `AssertionError` when expectations are unmet, offering a
lightweight alternative to inspecting the `invocations` list directly.

The runner validates that the resolved command path is absolute and executable.
It enforces a configurable timeout (30 seconds by default) to prevent hanging
processes. Any unexpected exceptions are converted into error responses instead
of bubbling up.

Both mocks and spies maintain an `invocations` list. A convenience property
`call_count` exposes `len(invocations)` for assertion-style tests.

### 8.7 Design Decisions for Comparator Matching

Comparator helpers such as :class:`Any`, :class:`IsA`, :class:`Regex`, :class:
`Contains`, :class:`StartsWith`, and :class:`Predicate` are implemented as
simple callables. Each inherits a lightweight `_ReprMixin` so failing tests
display meaningful values. `Expectation.with_matching_args` accepts a literal
string or a callable with the signature `Callable[[str], bool]` at each
position and requires one matcher per positional argument. A literal string
matches only an identical argument; a callable's result is interpreted as
truthy. Any other value is rejected with `ExpectationConfigurationError` at
configuration time. This keeps the matching engine agnostic to comparator
implementations while enabling user-supplied predicates to participate
alongside the built-ins. Regular expressions are compiled once per comparator
and `IsA` relies on type conversion to avoid bespoke parsing logic. Comparator
exceptions surface their class and message in mismatch reports.

### 8.8 Design Decisions for the Invocation Journal

The controller maintains a `journal` attribute to record every invocation in
chronological order. Each entry is an :class:`Invocation` dataclass containing
the command name, argument list, captured standard input, environment at call
time, and the resulting `stdout`, `stderr`, and `exit_code`. A
`collections.deque` backs the journal to guarantee append performance and
preserve ordering for later inspection. Configure bounds via
`CmdMox(max_journal_entries=n)`; when full, the oldest entries are pruned.

Verification does not consume this bounded deque. A separate internal
verification record retains only the calls the verifiers need: mock, spy and
unregistered-command calls, plus calls to ordered stubs. Unordered stub calls
are omitted, so the memory saving from `max_journal_entries` applies mainly to
stub traffic. Both records are appended under one lock at the same completion
point, which keeps their order identical, and both are cleared together when
replay starts. The verification record stores immutable snapshots and the
double each call was dispatched to, so mutating the public journal, including
its order or its entries, cannot change verification, and a double registered
after a call cannot retroactively claim it. `UnexpectedCommandVerifier` and
`CountVerifier` therefore use the dispatch-time association: a call made
without a double is unexpected, and only calls dispatched to an expectation
that count verification covers (a mock, or a spy with an explicit count) count
towards it. Verification takes one snapshot of that record under the lock, so
evicting a diagnostic journal entry never weakens verification. An unbounded
journal retains every call, which keeps calls that completed before
`in_order()` was applied available to `OrderVerifier`. A bounded controller
discards unordered stub calls, so it rejects `in_order()` applied after a
stub's first call with `ExpectationConfigurationError`.

### 8.9 Design Decisions for Documentation and Examples

CmdMox ships with a set of runnable example tests under `/examples`. Each file
is a small, user-facing pytest module that demonstrates a single pattern (stub,
mock, spy, pipeline, passthrough). Keeping these examples as executable tests
ensures they stay in sync with the public API and prevents documentation drift.

Pipeline examples rely on shell parsing (`shell=True`) and therefore assume a
POSIX-like shell. For portability the repository's behavioural pipeline check
only runs in Unix-socket environments, and the standalone pipeline example is
skipped on Windows where shell semantics and built-in commands differ.

### 8.10 Design Decisions for API Documentation Completeness

CmdMox treats `cmd_mox.__all__` as the source of truth for the package's
top-level public API. The user's guide therefore includes a dedicated "Public
API reference" section that mirrors `__all__` so consumers can see what is
supported without inspecting the source.

To prevent documentation drift, the test suite enforces that every symbol
listed in `cmd_mox.__all__` is present in the user's guide's API reference.
This check is implemented twice:

- A unit test asserts coverage at the string level for fast feedback.
- A `pytest-bdd` scenario verifies the same user-facing behaviour as an
  acceptance criterion ("the docs list every public symbol").

The published examples are held to the same standard. `README.md`,
`docs/users-guide.md`, and `docs/v0-3-0-migration-guide.md` mark every fenced
block with an HTML comment declaring how it is checked, following the model
used by the cuprum project:

- `tested-example` fences are Python that the suite executes in a fresh
  interpreter. A fence defining `test_*` functions runs under pytest with the
  document's own `conftest-example` written as `conftest.py`, so the published
  plugin set-up is exercised too; a `Test*` class counts as well, and anything
  else runs as a script. Each must contain an `assert` on something other than
  a constant, so passing proves an outcome rather than merely an absence of
  exceptions.
- `fixture-example` fences are JSON recording fixtures, loaded through
  `FixtureFile.from_dict()` so the documented schema cannot drift.
- `shell-example` fences (installation commands) are published but not run.
- `illustrative-example` fences are excluded from execution only with a
  bullet in the document that names them and states the reason.

An unmarked fence, or any fence inside a blockquote, fails the suite, so a new
example cannot escape testing unnoticed. Marker names are unique across all
gated documents, including fences that are never run. The parser lives in
`tests/helpers/documentation_examples.py`; the executing tests are in
`tests/test_documentation_examples.py`, with a `pytest-bdd` scenario in
`features/documentation.feature`.

### 8.11 Design Decisions for the `shellmock` Migration Guide

The `shellmock` migration guide will be published as a standalone document at
`docs/shellmock-migration-guide.md` to keep migration content focused without
overloading the user's guide. The documentation index in `docs/contents.md`
will link to this guide, and `docs/users-guide.md` will include a short
cross-link for discoverability.

The guide will include a concise feature mapping table (`shellmock` CLI flags
to CmdMox fluent API calls), at least two end-to-end translated examples (a
simple stub and a strict mock with verification), and a brief migration
checklist. This keeps parity with the mapping in Table 1 while providing
actionable, copy-pasteable examples for new users. `shellmock` snippets will be
labelled as conceptual to acknowledge CLI variations across `shellmock`
versions, with a note to confirm exact flags in documentation.

### 8.12 Design Decisions for the Rust Mock Command Binary

The Rust launcher exists to remove the most fragile layer in the current
execution path: shell and batch wrappers used to bootstrap the mock process.
Known fragile areas include escaping rules in `cmd.exe`, wrapper generation
correctness, and interpreter-resolution drift when Python is relocated between
test runs.

CmdMox will follow a Cuprum-inspired repository layout for Rust adoption:

- Keep the Python package as-is under `cmd_mox/`.
- Add `rust/Cargo.toml` as a workspace root for native components.
- Add `rust/cmdmox-mock/` as the dedicated launcher binary crate.
- Optionally add `rust/Makefile` with native-only `build`, `lint`, `test`, and
  `check-fmt` targets to keep Rust workflows isolated from Python workflows.

Backend selection remains explicit and testable:

- `CMOX_SHIM_BACKEND=auto`: use Rust launcher when available, else Python.
- `CMOX_SHIM_BACKEND=rust`: require Rust launcher; fail fast if unavailable.
- `CMOX_SHIM_BACKEND=python`: force existing `shim.py` backend.

Packaging and distribution follow an additive model:

- Publish platform-specific wheels containing `cmdmox-mock` binaries for
  supported targets.
- Continue publishing a pure Python wheel that ships without native binaries.
- Keep runtime fallback automatic so unsupported platforms still function.

Verification treats both backends as first-class:

- Parametrize shim-related tests to run against both `python` and `rust`
  backends.
- Add parity tests that assert identical invocation payloads, response handling,
  passthrough behaviour, and failure diagnostics.
- Extend CI to run at least one backend-parity job per supported OS.

### 8.13 Design Decisions for the Platform Override

`CMD_MOX_PLATFORM_OVERRIDE` (exported as `PLATFORM_OVERRIDE_ENV`) and the
`platform` parameter of `is_supported()`, `unsupported_reason()` and
`skip_if_unsupported()` feed only the support-classification table. That table,
`_UNSUPPORTED_PLATFORMS`, is empty, so every host identifier is classified as
supported. Earlier documentation claimed the override could "exercise
Windows-specific shims from a Linux runner". It never could: shim generation
and IPC transport selection read `IS_WINDOWS`, which is derived from `os.name`,
and never consult the classification helpers.

Three directions were considered:

- **Populate the table with a legacy UNIX denylist.** Rejected. CmdMox supports
  POSIX hosts and Windows, so a denylist would misclassify supported hosts and
  imply a capability guarantee the helpers cannot make.
- **Detect missing capabilities such as `AF_UNIX` or `pywin32`.** Rejected.
  Classification would become environment probing, duplicating the availability
  checks that transport construction already performs and turning a clear
  construction error into a silent skip.
- **Deprecate the inputs and keep classification unchanged.** Chosen. It
  removes a misleading knob without changing any result or skip decision.

The deprecated inputs remain functional for now. Each public entry point emits
one `DeprecationWarning` per deprecated input per call, attributed to the
caller with `stacklevel=4`. The message names the public function, states that
the input changes only support classification rather than shim generation or
IPC transport selection, and announces removal in a future release. An explicit
`platform` argument warns whenever it is supplied, including a falsy value such
as `""`. A non-empty `CMD_MOX_PLATFORM_OVERRIDE` warns only when it is
consulted, so a truthy explicit `platform` masks it for that call. When the
`cmd_mox` fixture is the caller, the warning is attributed to
`cmd_mox/pytest_plugin.py`.

Migration is mechanical:

- Remove `platform=` arguments and stop setting `CMD_MOX_PLATFORM_OVERRIDE`.
- To test an unsupported host, monkeypatch `_UNSUPPORTED_PLATFORMS` with a
  `(prefix, reason)` entry, or patch the helper under test.
- To inspect Windows launchers on another host, patch
  `cmd_mox._path_utils.IS_WINDOWS` and assert on the generated launcher without
  executing it.

Classification is not a runtime capability guarantee. A host reported as
supported may still lack a usable IPC transport, and the transport layer
reports that failure directly.

### 8.14 Design decisions for distribution contents

The built distribution installs only the `cmd_mox` package and its subpackages.
`[tool.setuptools.packages.find]` therefore sets
`include = ["cmd_mox", "cmd_mox.*"]` rather than excluding unwanted directories.

- **Why an include list.** pyproject-based setuptools discovery defaults to
  `namespaces = true`, so every repository directory without a `.` in its name
  is a package candidate, with or without an `__init__.py`. An exclude list
  must name each one and silently admits any directory added later; the 0.2.0
  wheel shipped a top-level `tests` package for exactly that reason, and the
  0.3.0b1 candidate would also have shipped `scripts` and `examples`. Generic
  top-level names such as these shadow other projects' modules in a user's
  `site-packages`.
- **What it excludes.** `tests`, `scripts`, `examples`, `docs`, `features`,
  and every other top-level directory, including a sibling whose name merely
  starts with `cmd_mox` (such as `cmd_mox_tools`), which a `cmd_mox*` pattern
  would have admitted.
- **Why `cmd_mox/unittests` stays.** The in-package unit tests are deliberately
  shipped inside `cmd_mox` (see the mutation-testing and Skylos configuration in
  `pyproject.toml`). They are namespaced, so they cannot shadow another
  project's modules.
- **Consequence for the test suite.** The editable install now exposes only
  `cmd_mox`, so test code that runs pytest in a fresh process names the
  checkout explicitly; `run_nested_pytester` passes `-o pythonpath=<checkout>`.
- **Enforcement.** `tests/test_packaging_contract.py` applies the configured
  discovery rules, including the namespace default, and fails if a package
  outside `cmd_mox` would be installed. The developer's guide section "Package
  contents" adds the pre-release artefact checks (`check-wheel-contents` and
  `twine check --strict`).

## IX. Record Mode: Persisting Passthrough Recordings

This section details the design for Record Mode, a feature that transforms
passthrough spy recordings into reusable test fixtures. Record Mode enables
developers to capture real command interactions during test execution and
replay them in subsequent runs, dramatically reducing test friction and
enabling deterministic, fast test execution without external dependencies.

> **Design Document Conventions:** This section contains both normative API
> contracts and illustrative implementation details. **Normative** elements
> (marked with "MUST", "SHALL", or presented in API tables) define the public
> contract that implementations must honour. **Illustrative** elements
> (class diagrams, code snippets showing internal wiring, and sequence diagrams)
> demonstrate one possible implementation approach and may evolve without
> constituting a breaking change. When in doubt, the public fluent API methods
> (`.record()`, `.replay()`) and the fixture JSON schema are normative; internal
> class structures and controller integration details are illustrative.

### 9.1 Conceptual Overview

Record Mode operates in two complementary phases:

1. **Record Phase:** Execute real commands via passthrough spies while capturing
   all interactions (command, args, stdin, env, stdout, stderr, exit_code) to
   persistent fixture files.

2. **Replay Phase:** Load previously recorded fixtures and use them to respond
   to command invocations without executing real commands.

This approach bridges the gap between realistic integration testing
(passthrough mode) and fast, deterministic unit testing (mocked responses).
Developers can record interactions once against real systems, then replay them
indefinitely in CI environments without external dependencies.

### 9.2 Architecture

The Record Mode architecture introduces several new components that integrate
with the existing passthrough infrastructure:

```mermaid
flowchart TB
    subgraph TestCode["Test Code"]
        A["spy('git').passthrough().record('fixtures/git.json')"]
    end

    subgraph CmdMox["CmdMox Controller"]
        B[PassthroughCoordinator]
        C[RecordingSession]
    end

    subgraph Execution["Command Execution"]
        D[Real Command]
    end

    subgraph Persistence["Fixture Store"]
        E["fixtures/git.json"]
    end

    A --> B
    B --> C
    B --> D
    D --> B
    C --> E
```

The recording flow extends the existing passthrough mechanism:

```mermaid
sequenceDiagram
    autonumber
    participant Test as Test Code
    participant CmdMox as CmdMox Controller
    participant Spy as PassthroughSpy
    participant Recorder as RecordingSession
    participant RealCmd as Real Command
    participant Store as FixtureStore

    Test->>CmdMox: spy("git").passthrough().record("fixtures/git")
    CmdMox->>Spy: Configure passthrough + recording
    Test->>Spy: Command invocation (via shim)
    Spy->>Recorder: Start recording invocation
    Spy->>RealCmd: Execute real command
    RealCmd-->>Spy: stdout, stderr, exit_code
    Spy->>Recorder: Complete recording with result
    Recorder->>Store: Persist to fixture file
    Spy-->>Test: Return real command output
    Test->>CmdMox: verify()
    CmdMox->>Recorder: Finalize session
```

The following diagram provides a detailed view of the recording flow, showing
the interactions between `CommandDouble`, `PassthroughCoordinator`,
`RecordingSession`, and the fixture store:

```mermaid
sequenceDiagram
    autonumber
    participant TestCode as TestCode
    participant CmdMox as CmdMoxController
    participant CommandDouble as CommandDouble
    participant Passthrough as PassthroughCoordinator
    participant RecordingSession as RecordingSession
    participant RealCommand as RealCommand
    participant FixtureStore as FixtureStore

    TestCode->>CmdMox: spy("git")
    CmdMox-->>TestCode: CommandDouble
    TestCode->>CommandDouble: passthrough()
    TestCode->>CommandDouble: record("fixtures/git.json", scrubber, env_allowlist)
    CommandDouble->>RecordingSession: __init__(fixture_path, scrubber, env_allowlist)
    CommandDouble->>Passthrough: attach RecordingSession

    TestCode->>CommandDouble: invoke via shim
    CommandDouble->>Passthrough: handle_invocation(invocation)
    Passthrough->>RealCommand: execute(invocation)
    RealCommand-->>Passthrough: stdout, stderr, exit_code
    Passthrough-->>CommandDouble: result
    Passthrough->>RecordingSession: record(invocation, response)
    RecordingSession->>RecordingSession: env_subset
    opt scrubber is not None
        RecordingSession->>RecordingSession: scrub
    end
    RecordingSession->>FixtureStore: append_recording()
    CommandDouble-->>TestCode: response

    TestCode->>CmdMox: verify()
    CmdMox->>RecordingSession: finalize()
    RecordingSession->>FixtureStore: save_fixture()
    CmdMox-->>TestCode: verification_result
```

The replay flow substitutes recorded responses for real command execution:

```mermaid
sequenceDiagram
    autonumber
    participant Test as Test Code
    participant CmdMox as CmdMox Controller
    participant Replay as ReplaySession
    participant Store as FixtureStore

    Test->>CmdMox: spy("git").replay("fixtures/git")
    CmdMox->>Store: Load fixture file
    Store-->>Replay: Parsed Invocation records
    Test->>Replay: Command invocation (via shim)
    Replay->>Replay: Match invocation to recording
    Replay-->>Test: Return recorded output
    Test->>CmdMox: verify()
    CmdMox->>Replay: Validate all recordings consumed
```

The following diagram provides a detailed view of the replay flow, showing the
interactions between `CommandDouble`, `ReplaySession`, `InvocationMatcher`, and
the fixture store, including the matching logic and error handling paths:

```mermaid
sequenceDiagram
    autonumber
    participant TestCode as TestCode
    participant CmdMox as CmdMoxController
    participant CommandDouble as CommandDouble
    participant ReplaySession as ReplaySession
    participant InvocationMatcher as InvocationMatcher
    participant FixtureStore as FixtureStore

    TestCode->>CmdMox: spy("git")
    CmdMox-->>TestCode: CommandDouble
    TestCode->>CommandDouble: replay("fixtures/git.json", strict=True)
    CommandDouble->>ReplaySession: __init__(fixture_path, strict_matching)
    ReplaySession->>FixtureStore: load(fixture_path)
    FixtureStore-->>ReplaySession: FixtureFile

    TestCode->>CommandDouble: invoke via shim
    CommandDouble->>ReplaySession: match(invocation)
    ReplaySession->>ReplaySession: candidates = unconsumed indexed recordings
    ReplaySession->>InvocationMatcher: find_match(invocation, candidates)
    InvocationMatcher-->>ReplaySession: original index or None
    alt match found
        ReplaySession->>ReplaySession: mark_recording_consumed(index)
        ReplaySession-->>CommandDouble: recorded_response
        CommandDouble-->>TestCode: recorded_response
    else no match and strict_matching
        ReplaySession-->>CommandDouble: None
        CommandDouble->>TestCode: raise UnexpectedCommandError
    else no match and not strict_matching
        ReplaySession-->>CommandDouble: None
        CommandDouble-->>TestCode: fallback_to_other_strategies
    end

    TestCode->>CmdMox: verify()
    CmdMox->>ReplaySession: verify_all_consumed()
    ReplaySession-->>CmdMox: ok_or_error
    CmdMox-->>TestCode: verification_result
```

### 9.3 Fixture Format Specification

Fixtures use JSON format for several reasons: human-readability, native Python
support without dependencies, Git-friendliness (mergeable, diffable), and
compatibility with the established invocation-field schema.

#### 9.3.1 Schema definition (Version 1.0.0)

<!-- markdownlint-disable MD013 -->

```json
{
  "$schema": "https://cmdmox.dev/schemas/fixture-v1.json",
  "version": "1.0.0",
  "metadata": {
    "created_at": "2024-01-15T10:30:00Z",
    "cmdmox_version": "0.5.0",
    "platform": "linux",
    "python_version": "3.13.1",
    "test_module": "tests/test_git_operations.py",
    "test_function": "test_git_clone"
  },
  "recordings": [
    {
      "sequence": 0,
      "command": "git",
      "args": ["clone", "https://github.com/example/repo.git"],
      "stdin": "",
      "env_subset": {
        "GIT_AUTHOR_NAME": "Test User"
      },
      "stdout": "Cloning into 'repo'...\n",
      "stderr": "",
      "exit_code": 0,
      "timestamp": "2024-01-15T10:30:01Z",
      "duration_ms": 1234
    }
  ],
  "scrubbing_rules": [
    {
      "pattern": "\\b[A-Za-z0-9]{40}\\b",
      "replacement": "<GITHUB_TOKEN>",
      "applied_to": ["env", "stdout", "stderr"],
      "description": "Redacts GitHub personal access tokens"
    }
  ]
}
```

<!-- markdownlint-enable MD013 -->

#### 9.3.2 Field Definitions

| Field                           | Type    | Description                                 |
| ------------------------------- | ------- | ------------------------------------------- |
| `$schema`                       | string  | Optional schema identifier; ignored on load |
| `version`                       | string  | Schema version for forward compatibility    |
| `metadata.created_at`           | ISO8601 | Fixture creation timestamp                  |
| `metadata.cmdmox_version`       | string  | CmdMox version used for recording           |
| `metadata.platform`             | string  | OS platform (linux/darwin/win32)            |
| `metadata.python_version`       | string  | Python runtime version used for recording   |
| `metadata.test_module`          | string  | Optional: originating test file             |
| `metadata.test_function`        | string  | Optional: originating test function         |
| `recordings[].sequence`         | int     | Invocation order within session             |
| `recordings[].command`          | string  | Command name                                |
| `recordings[].args`             | list    | Command arguments                           |
| `recordings[].stdin`            | string  | Standard input content                      |
| `recordings[].env_subset`       | dict    | Relevant environment variables              |
| `recordings[].stdout`           | string  | Captured standard output                    |
| `recordings[].stderr`           | string  | Captured standard error                     |
| `recordings[].exit_code`        | int     | Process exit code                           |
| `recordings[].timestamp`        | ISO8601 | When invocation occurred                    |
| `recordings[].duration_ms`      | int     | Real execution time                         |
| `scrubbing_rules`               | list    | Rules a reporting scrubber attributed       |
| `scrubbing_rules[].pattern`     | string  | Regex pattern to redact                     |
| `scrubbing_rules[].replacement` | string  | Replacement text for matches                |
| `scrubbing_rules[].applied_to`  | list    | Recording fields the rule applies to        |
| `scrubbing_rules[].description` | string  | Optional: human-readable rule description   |

_Table: Fixture schema field definitions._

The `scrubbing_rules` list is populated only by a scrubber that implements
`RuleReportingScrubber` and reports rules for a recording the session accepts.
A plain scrubber, no scrubber, or a reporting scrubber that applied no rules
leaves the list empty. Rules are deduplicated by value in first-seen order, and
replay ignores the list because it describes sanitization rather than matching.
The recorded fixture therefore states which rules were applied instead of
merely reserving a field.

#### 9.3.3 Environment Variable Subset Strategy

Recording the full environment would bloat fixture files (100+ variables
typical), include system-specific paths that break portability, and potentially
leak sensitive data. Instead, `filter_env_subset()` selects an `env_subset`
from:

1. Variables explicitly requested via `.with_env()` for that passthrough
   request
2. Variables specified in a configurable allowlist
3. Variables matching a known command prefix (e.g., `GIT_*`, `AWS_*`,
   `DOCKER_*`) when the command is exactly that tool's name, or, for `go`, the
   documented exact names such as `GOPATH` and `GOFLAGS`

CmdMox internal variables are never recorded. A command without a known prefix
records no unrequested variables, which reduces machine dependence: strict
replay no longer requires every host variable to be present. It does not remove
that dependence entirely, because an allowlisted or explicitly requested key
can still hold a machine-specific value such as `HOME`, and replay then
requires the same value. Request-time explicit keys keep their provenance per
request in `PassthroughCoordinator`, so a later mutation of the expectation
does not change an earlier recording.

#### 9.3.4 Fixture validation policy

The loader validates the 1.0.0 schema strictly instead of coercing values. A
key emitted by the 1.0.0 writer is required unless it is one of three optional,
nullable keys: `metadata.test_module`, `metadata.test_function` and
`scrubbing_rules[].description`. The two metadata keys become `None` when
absent or null. A missing or null rule description becomes the empty string and
reserializes as `null`.

`version` is a separate exception: a fixture that omits it is treated as a
legacy `0.0.0` document and migrated forward, so the key is not required. An
explicit non-string `version` is still rejected.

Types are checked rather than converted:

- Integers (`sequence`, `exit_code`, `duration_ms`) must be JSON integers.
  Booleans and fractional numbers are rejected.
- `args` and `scrubbing_rules[].applied_to` must be arrays of strings.
- `env_subset` must be an object whose keys and values are strings.
- All other required fields must be strings, arrays or objects as appropriate
  for the schema.

Unknown keys at any level are ignored, so fixtures written by a later minor
version still load. `$schema` is one such ignored key.

Field-validation failures raise `ValueError` in one of two forms, where
`<path>` uses dotted keys and indexed list positions such as
`recordings[0].stdout`:

```plaintext
Invalid fixture schema: missing required field '<path>'
Invalid fixture schema: <path>: expected <kind>, got <type name>
```

Version syntax and migration failures keep their existing distinct messages,
such as `Invalid schema version ...` and
`Unsupported fixture schema version …`; a non-string `version` field uses the
field-validation form above.

The loader validates types only. It does not parse timestamp formats,
range-check integers, compile scrubbing patterns, or require `$schema`.

**Migration note.** Older fixtures must include every required key the 1.0.0
writer emits, apart from `version` (which may be omitted and is then treated as
legacy `0.0.0`) and the three optional fields listed above. In particular,
`recordings`, `scrubbing_rules`, `scrubbing_rules[].applied_to`, and the
invocation fields `stdin`, `env_subset`, `stdout`, `stderr`, `exit_code` and
`duration_ms` are no longer defaulted or coerced. A fixture that omits one of
them, or stores a value of the wrong type, fails to load with the path-aware
errors above rather than replaying incorrect data. Rewrite such fixtures with
the missing key before loading them.

### 9.4 Module Structure

**Status:** Implemented, except `cli.py`, which is planned (roadmap §12.5).

Record Mode introduces a new subpackage within `cmd_mox`:

```
cmd_mox/
    record/
        __init__.py      # Public API exports
        env_filter.py    # filter_env_subset
        fixture.py       # FixtureFile, FixtureMetadata, RecordedInvocation
        matching.py      # InvocationMatcher for replay
        replay.py        # ReplaySession
        scrubber.py      # Scrubber protocol, ScrubbingRule, ScrubbingRuleDict
        session.py       # RecordingSession
        cli.py           # CLI tool (planned, roadmap §12.5)
```

The modules other than `cli.py` are implemented and exported from
`cmd_mox.record`, not from the top-level `cmd_mox` package.

### 9.5 Core Classes

#### 9.5.1 RecordingSession

The `RecordingSession` class manages the capture of passthrough invocations to
fixture files:

```mermaid
classDiagram
    class RecordingSession {
        - Path fixture_path
        - str | list~str~ | None command_filter
        - Scrubber | None scrubber
        - list~str~ env_allowlist
        - list~RecordedInvocation~ _recordings
        - datetime | None _started_at
        - bool _finalized
        + start() None
        + record(invocation: Invocation, response: Response, duration_ms: int, explicit_keys: Iterable~str~ | None) None
        + finalize() FixtureFile
        + from_passthrough_spy(spy, fixture_path, **kwargs) RecordingSession
    }
```

Key responsibilities:

- Track recording session lifecycle (start, record, finalize)
- Apply scrubbing rules before persisting
- Filter environment variables to the configured subset
- Generate fixture metadata including timestamps and platform info

`command_filter` decides which invocations are recorded. The constructor
case-folds every supplied entry into a fresh list, so the caller's list cannot
change what a constructed session records, and matching compares the command
name case-folded against those entries. The command's spelling is used as
given: paths such as `/usr/bin/git` and extensions such as `git.exe` are not
stripped, so neither gains a match. `None` and an empty list both disable
filtering; an empty-string entry is a real filter that matches only the empty
command name. The lookup mirrors `filter_env_subset()`, which also case-folds
the command before consulting its whole-name prefix tables.

The following sequence diagram illustrates the complete `RecordingSession`
lifecycle, including environment filtering, optional scrubbing, and idempotent
finalization:

```mermaid
sequenceDiagram
    actor TestCode
    participant Session as RecordingSession
    participant EnvFilter as filter_env_subset
    participant Scrubber as Scrubber
    participant Fixture as FixtureFile
    participant FS as FileSystem

    TestCode->>Session: RecordingSession(fixture_path, scrubber, env_allowlist, command_filter)
    TestCode->>Session: start()
    activate Session

    TestCode->>Session: record(invocation, response, duration_ms, explicit_keys)
    alt session not started
        Session-->>TestCode: raise LifecycleError
    else session started and not finalized
        Session->>EnvFilter: filter_env_subset(invocation.env, command, allowlist, explicit_keys)
        EnvFilter-->>Session: env_subset
        Session->>Session: build RecordedInvocation
        opt scrubber is not None
            Session->>Scrubber: scrub(recording)
            Scrubber-->>Session: scrubbed_recording
        end
        Session->>Session: append to _recordings
    end

    TestCode->>Session: finalize()
    alt already finalized
        Session-->>TestCode: return existing FixtureFile
    else first finalize
        Session->>Fixture: FixtureFile(version, metadata, recordings, scrubbing_rules)
        Session->>FS: save(fixture_path, FixtureFile)
        FS-->>Session: ok
        Session-->>TestCode: FixtureFile
    end
    deactivate Session
```

Concurrency is governed by two locks. `_finalize_lock` wraps the entire
finalize sequence — cached-fixture check, state snapshot, save, and cache
assignment — so, when the save succeeds, concurrent finalizers write one
fixture and all receive the same object. A failed save caches nothing, so a
later call builds and writes again. `_lock` guards only short in-memory
transitions: the lifecycle flags, the fields of a recording being built, and
the append. File I/O never holds `_lock`, so a slow filesystem cannot block
`record()` or `start()`.

`record()` builds its provisional recording under `_lock`, releases the lock to
run the scrubber, then re-acquires it to reject a finalized session, assign the
append-order sequence, and append. Running scrubbers outside the lock keeps a
scrubber free to call back into the session, and makes scrubber thread-safety
the implementation's responsibility. Because the sequence is assigned after
scrubbing, a scrubber cannot choose or reorder it, and a scrubber that raises
discards the recording without consuming a sequence.

`finalize()` on a session that was never started raises `LifecycleError` rather
than persisting an empty fixture. A failed save leaves the session finalized
but uncached, so a later call retries; the append race between a scrub in
flight and a concurrent finalize is resolved by rejecting the pending recording
with `LifecycleError`.

#### 9.5.2 ReplaySession

The `ReplaySession` class replays recorded fixtures as mock responses:

```mermaid
classDiagram
    class ReplaySession {
        - Path fixture_path
        - bool strict_matching
        - bool allow_unmatched
        - FixtureFile | None _fixture
        - set~int~ _consumed
        + load() None
        + match(invocation: Invocation) Response | None
        + verify_all_consumed() None
    }
```

Key responsibilities:

- Load and parse fixture files with strict schema validation (see
  [§9.3.4](#934-fixture-validation-policy))
- Match incoming invocations to recorded entries
- Track which recordings have been consumed
- Verify all recordings were replayed during `verify()`

#### 9.5.3 FixtureFile

The `FixtureFile` class represents a persisted fixture with full serialization
support:

```mermaid
classDiagram
    class FixtureFile {
        + str version
        + FixtureMetadata metadata
        + list~RecordedInvocation~ recordings
        + list~ScrubbingRule~ scrubbing_rules
        + load(path: Path) FixtureFile
        + save(path: Path) None
        + to_dict() dict
        + from_dict(data: dict) FixtureFile
    }

    class FixtureMetadata {
        + str created_at
        + str cmdmox_version
        + str platform
        + str python_version
        + str | None test_module
        + str | None test_function
    }

    class RecordedInvocation {
        + int sequence
        + str command
        + list~str~ args
        + str stdin
        + dict~str, str~ env_subset
        + str stdout
        + str stderr
        + int exit_code
        + str timestamp
        + int duration_ms
    }

    FixtureFile *-- FixtureMetadata
    FixtureFile *-- RecordedInvocation
```

`FixtureFile.save()` writes through the internal
`cmd_mox._atomic_write.atomic_write_json` helper with mode `0o600` on POSIX. On
POSIX the serialized bytes are unchanged from the earlier
`Path.write_text(...)` implementation; on Windows the helper writes binary and
therefore LF, where the old text-mode write emitted CRLF. A save is now atomic
on POSIX: a failure before the rename leaves any previous fixture byte-for-byte
intact, and readers see either the old complete document or the new one. A
failure after the rename reports `target_replaced` and does not roll back, and
Windows replacement is a single metadata operation that is not documented as
atomic. `FixtureFile.load()` and the fixture schema are unchanged. See
[the fake-capabilities design](cmd-mox-fake-capabilities-design.md#atomic-json-persistence)
for the persistence contract.

#### 9.5.4 Scrubber

**Status:** The `Scrubber` protocol, the optional `RuleReportingScrubber`
protocol, and the `ScrubbingRule` dataclass are implemented. A session persists
the rules a reporting scrubber attributes to accepted recordings. The concrete
default-pattern `Scrubber`, its `add_rule()` method, and the default secret
patterns remain planned (roadmap §12.3.1).

A scrubber that implements only `scrub()` is unchanged: the session calls it
and the fixture's `scrubbing_rules` list stays empty. A scrubber that also
implements `scrub_with_rules()` satisfies `RuleReportingScrubber`; it returns
the sanitized recording and the rules it applied. The session copies each rule
and its `applied_to` list, merges them under the lock in the same critical
section that appends the recording, and deduplicates by value in first-seen
order. Rules attributed to a recording that a scrubber error or a concurrent
`finalize()` rejects are never stored. Reporting is optional, so the protocol
extension does not change existing scrubbers. The class diagram below shows the
planned concrete default-pattern implementation:

```mermaid
classDiagram
    class Scrubber {
        - list~ScrubbingRule~ _rules
        + scrub(recording: RecordedInvocation) RecordedInvocation
        + add_rule(rule: ScrubbingRule) None
        - _default_rules() list~ScrubbingRule~
    }

    class ScrubbingRule {
        + str | Pattern pattern
        + str replacement
        + list~str~ applied_to
        + str description
    }

    Scrubber *-- ScrubbingRule
```

When implemented, the default scrubbing rules will detect and redact:

- GitHub personal access tokens (`ghp_*`, `gho_*`, `ghu_*`, `ghs_*`, `ghr_*`)
- AWS access key IDs (`AKIA*`)
- Generic API keys and tokens (`api_key=*`, `token=*`, `secret=*`)
- Bearer authorization headers
- SSH private keys
- Database connection strings with embedded credentials

#### 9.5.5 InvocationMatcher

The `InvocationMatcher` class handles matching incoming invocations to recorded
entries during replay using a best-fit selection approach:

```mermaid
classDiagram
    class InvocationMatcher {
        - bool strict_matching
        + matches(invocation: Invocation, recording: RecordedInvocation) bool
        + find_match(invocation: Invocation, candidates: Iterable~tuple~) int | None
        - _stdin_matches(invocation: Invocation, recording: RecordedInvocation) bool
        - _matching_env_pairs(invocation: Invocation, recording: RecordedInvocation) int
        - _env_match_stats(invocation: Invocation, recording: RecordedInvocation) tuple
    }
```

The constructor takes one boolean, `strict_matching`, the same name
`ReplaySession` uses. The earlier `strict` keyword remains as a deprecated
alias that emits a `DeprecationWarning`; supplying both names raises
`TypeError` rather than silently picking one. The fluent
`CommandDouble.replay(strict=...)` keyword keeps its documented spelling and
forwards to `ReplaySession(strict_matching=...)`, so the rename stops at the
fluent boundary.

Matching modes:

- **Strict:** Command and args must be equal, stdin must be equal, and every
  `env_subset` pair must be present in the live environment with the same
  value. A missing live key never satisfies a pair, so a recording whose
  `env_subset` names a variable the live invocation does not carry does not
  qualify; extra live keys are allowed. When multiple recordings qualify, the
  matcher selects the most specific one using a lexicographic score.
- **Fuzzy:** Command and args must match; stdin and env are optional. When
  multiple recordings qualify, the matcher prefers candidates with matching
  stdin and more matching environment pairs.

Best-fit scoring:

The matcher computes a stats tuple
`(stdin_match, matching_env_pairs, env_subset_size)` for each compatible
recording and selects the highest-scoring candidate. When two candidates have
identical stats, the one with the lower `sequence` value wins; when the
`sequence` values are also equal, the first candidate encountered wins. This
ensures deterministic selection that prioritizes:

1. Exact stdin match (True > False)
2. Number of matching environment pairs (higher is better)
3. Size of env_subset (higher indicates more specificity)
4. Lower recording `sequence` value (tie-breaker)
5. First candidate encountered (final tie-break)

`find_match()` ranks only the candidates its caller supplies: `ReplaySession`
omits already-consumed recordings and passes the remaining
`(original_index, recording)` pairs in fixture order, so selection itself holds
no consumption state and returns the caller's original index unchanged. The
final tie-break therefore resolves to the earlier fixture-list position for
`ReplaySession`, while a caller that supplies a different order gets its first
encountered candidate instead.

#### 9.5.6 Record Module Class Relationships

The following class diagram shows the relationships between all implemented
record module types, including the `EnvFilter` module-level function and the
`Invocation`/`Response` IPC models consumed during recording:

```mermaid
classDiagram
    class RecordingSession {
        - Path _fixture_path
        - Scrubber | None _scrubber
        - list~str~ _env_allowlist
        - list~str~ | None _command_filter
        - list~RecordedInvocation~ _recordings
        - datetime | None _started_at
        - bool _finalized
        - FixtureFile | None _fixture_file
        + RecordingSession(fixture_path, scrubber, env_allowlist, command_filter)
        + start() void
        + record(invocation, response, duration_ms, explicit_keys) void
        + finalize() FixtureFile
    }

    class RecordedInvocation {
        + int sequence
        + str command
        + list~str~ args
        + str stdin
        + dict~str, str~ env_subset
        + str stdout
        + str stderr
        + int exit_code
        + str timestamp
        + int duration_ms
        + to_dict() dict~str, any~
        + from_dict(data) RecordedInvocation
    }

    class FixtureMetadata {
        + str created_at
        + str cmdmox_version
        + str platform
        + str python_version
        + str | None test_module
        + str | None test_function
        + to_dict() dict~str, any~
        + from_dict(data) FixtureMetadata
        + create(test_module, test_function) FixtureMetadata
    }

    class FixtureFile {
        + str version
        + FixtureMetadata metadata
        + list~RecordedInvocation~ recordings
        + list~ScrubbingRule~ scrubbing_rules
        + to_dict() dict~str, any~
        + from_dict(data) FixtureFile
        + save(path) void
        + load(path) FixtureFile
    }

    class ScrubbingRule {
        + str pattern
        + str replacement
        + list~str~ applied_to
        + str description
        + to_dict() dict~str, any~
        + from_dict(data) ScrubbingRule
    }

    class Scrubber {
        <<protocol>>
        + scrub(recording) RecordedInvocation
    }

    class Invocation {
        + str command
        + list~str~ args
        + str stdin
        + dict~str, str~ env
    }

    class Response {
        + str stdout
        + str stderr
        + int exit_code
    }

    class EnvFilter {
        <<module>>
        + filter_env_subset(env, command, allowlist, explicit_keys) dict~str, str~
    }

    RecordingSession --> FixtureFile : creates
    RecordingSession --> RecordedInvocation : aggregates
    RecordingSession ..> Scrubber : optional
    RecordingSession ..> EnvFilter : uses
    FixtureFile o-- FixtureMetadata
    FixtureFile o-- RecordedInvocation
    FixtureFile o-- ScrubbingRule
    Scrubber ..> RecordedInvocation : scrubs
    RecordingSession ..> Invocation : consumes
    RecordingSession ..> Response : consumes
```

### 9.6 Public API Extensions

#### 9.6.1 Fluent API

**Status:** `.passthrough().record()` and `.replay(path, strict=...)` are
implemented. The `Scrubber()` and `add_rule()` custom-rules example is planned
(roadmap §12.3.1).

The `CommandDouble` class gains two new methods for recording and replay:

```python
# Recording passthrough interactions to a fixture
spy = cmd_mox.spy("git").passthrough().record("fixtures/git_clone.json")

# Recording with custom scrubbing rules (planned, roadmap §12.3.1)
scrubber = Scrubber()
scrubber.add_rule(ScrubbingRule(
    pattern=r"--token=\S+",
    replacement="--token=<TOKEN>",
    description="CLI token argument"
))
spy = cmd_mox.spy("aws").passthrough().record(
    "fixtures/aws_s3.json",
    scrubber=scrubber,
    env_allowlist=["AWS_REGION", "AWS_PROFILE"]
)

# Replaying from a recorded fixture
spy = cmd_mox.spy("git").replay("fixtures/git_clone.json")

# Fuzzy replay (match on command + args only)
spy = cmd_mox.spy("git").replay("fixtures/git_clone.json", strict=False)
```

Until the concrete scrubber lands, supply any object that implements
`scrub(recording) -> RecordedInvocation`; see the user's guide's
[recording section](./users-guide.md#record-with-record).

Recordings written through `.record()` carry the real command's wall-clock
duration as an integer number of milliseconds. The passthrough coordinator
measures the interval from issuing the passthrough directive to receiving the
shim's result, so the value includes IPC overhead as well as command execution
time. See [§9.10.5](#9105-duration-tracking-in-recordingsession).

#### 9.6.2 Table 3: Record Mode API Methods

**Status:** `.record()`, `.replay()`, and `ScrubbingRule` are implemented.
`Scrubber()` and `add_rule()` are planned (roadmap §12.3.1).

<!-- markdownlint-disable MD013 -->

| Method                                      | Purpose                                    | Example                                           | Status                    |
| ------------------------------------------- | ------------------------------------------ | ------------------------------------------------- | ------------------------- |
| `.record(path, *, scrubber, env_allowlist)` | Enable recording on passthrough spy        | `.record("fixtures/git.json")`                    | Implemented               |
| `.replay(path, *, strict)`                  | Load fixture and replay responses on a spy | `.replay("fixtures/git.json")`                    | Implemented               |
| `Scrubber()`                                | Create scrubber with default rules         | `Scrubber()`                                      | Planned (roadmap §12.3.1) |
| `Scrubber.add_rule(rule)`                   | Add custom scrubbing rule                  | `scrubber.add_rule(rule)`                         | Planned (roadmap §12.3.1) |
| `ScrubbingRule(pattern, replacement)`       | Define a scrubbing pattern                 | `ScrubbingRule(r"token=\S+", "token=<REDACTED>")` | Implemented               |

<!-- markdownlint-enable MD013 -->

#### 9.6.3 Pytest Markers

**Status:** Planned (roadmap §12.4.1–§12.4.2). The plugin currently registers
only the `cmd_mox` lifecycle marker and the `cmd_mox` fixture.

Record Mode is designed to integrate with pytest through markers for automatic
fixture management:

```python
# Automatically record to fixtures/<test_name>_<command>.json
@pytest.mark.cmdmox_record(fixture_dir="fixtures/")
def test_git_operations(cmd_mox):
    spy = cmd_mox.spy("git").passthrough()
    # Recording happens automatically
    ...

# Automatically replay from fixtures/<test_name>_<command>.json
@pytest.mark.cmdmox_replay(fixture_dir="fixtures/")
def test_git_operations(cmd_mox):
    spy = cmd_mox.spy("git")
    # Replay happens automatically
    ...
```

#### 9.6.4 Context Manager Interface

**Status:** `RecordingContext` and `ReplayContext` are planned. No dedicated
roadmap item exists; roadmap §12.4 is the related pytest-integration work. The
`with CmdMox()` context manager is implemented.

For explicit control or use outside pytest:

```python
from cmd_mox.record import RecordingContext, ReplayContext

# Recording context captures all passthrough invocations
with cmd_mox.CmdMox() as mox:
    with RecordingContext(mox, "fixtures/session.json") as recording:
        mox.spy("git").passthrough()
        mox.spy("docker").passthrough()
        mox.replay()

        # Execute code under test...

    # Fixture automatically saved on context exit

# Replay context loads fixture and configures spies
with cmd_mox.CmdMox() as mox:
    with ReplayContext(mox, "fixtures/session.json") as replay:
        # Spies automatically configured from fixture
        mox.replay()

        # Execute code under test with recorded responses
```

### 9.7 CLI Tool

**Status:** Planned (roadmap §12.5.1–§12.5.5): `record` (§12.5.1), `replay`
(§12.5.2), `generate-test` (§12.5.3), `scrub` (§12.5.4), and `validate`
(§12.5.5). No `[project.scripts]` entry exists yet.

Record Mode will include a command-line interface for recording, replaying, and
managing fixtures:

```bash
# Record command interactions during script execution
cmdmox record --output fixtures/session.json -- ./my_script.sh

# Record specific commands only
cmdmox record --commands git,docker --output fixtures/ci.json -- make deploy

# Replay from fixture during script execution
cmdmox replay --fixture fixtures/session.json -- ./my_script.sh

# Generate pytest test code from recorded fixture
cmdmox generate-test --fixture fixtures/session.json --output tests/test_generated.py

# Scrub sensitive data from an existing fixture
cmdmox scrub --fixture fixtures/session.json --rules rules.yaml

# Validate fixture format and schema
cmdmox validate fixtures/*.json
```

### 9.8 Integration with Existing Components

#### 9.8.1 PassthroughCoordinator recording integration

The `PassthroughCoordinator` inspects each double's `_recording_session`
attribute when finalizing passthrough results. No constructor parameter is
needed because recording sessions are per-double (see decision 9.10.9):

```python
class PassthroughCoordinator:
    def finalize_result(
        self, result: PassthroughResult
    ) -> tuple[CommandDouble, Invocation, Response]:
        """Finalize passthrough and optionally record the interaction."""
        # ... resolve pending entry, build response ...

        recording_session = getattr(double, "_recording_session", None)
        if recording_session is not None:
            recording_session.record(invocation, resp)

        return double, invocation, resp
```

`getattr()` is used for defensive access because test fakes may not carry the
`_recording_session` slot. Session finalization (persistence to disk) is
performed by the controller in `verify()` after verifiers run but before
environment teardown.

#### 9.8.2 CommandDouble Extension

The `CommandDouble` class gains recording and replay session attributes:

```python
class CommandDouble:
    # ... existing attributes ...
    _recording_session: RecordingSession | None = None
    _replay_session: ReplaySession | None = None

    def record(
        self,
        fixture_path: str | Path,
        *,
        scrubber: Scrubber | None = None,
        env_allowlist: list[str] | None = None,
    ) -> Self:
        """Enable recording of passthrough invocations to a fixture file."""
        if not self.passthrough_mode:
            raise ValueError("record() requires passthrough(); call it first")
        self._recording_session = RecordingSession(
            fixture_path=Path(fixture_path),
            scrubber=scrubber,
            env_allowlist=env_allowlist or [],
        )
        return self

    def replay(
        self,
        fixture_path: str | Path,
        *,
        strict: bool = True,
    ) -> Self:
        """Load a fixture and replay recorded responses."""
        if self.kind is not DoubleKind.SPY:
            raise ValueError("replay() is only valid for spies")
        if self.passthrough_mode:
            raise ValueError("replay() cannot be combined with passthrough()")
        if self._replay_session is not None:
            raise RuntimeError(
                "replay() already called; finalize the existing session first"
            )
        self._replay_session = ReplaySession(
            fixture_path=Path(fixture_path),
            strict_matching=strict,
        )
        self._replay_session.load()
        return self

    @property
    def has_replay_session(self) -> bool:
        return self._replay_session is not None

    @property
    def replay_session(self) -> ReplaySession | None:
        return self._replay_session
```

#### 9.8.3 Controller Integration

The `CmdMox` controller integrates replay into the response generation flow:

```python
class CmdMox:
    def _make_response(self, invocation: Invocation) -> Response:
        """Build response, checking replay sessions first."""
        double = self._doubles.get(invocation.command)

        # Check for replay session before other strategies
        if double and double.replay_session:
            matched = double.replay_session.match(invocation)
            if matched:
                double.invocations.append(invocation)
                return matched
            if double.replay_session.strict_matching:
                raise UnexpectedCommandError(
                    f"No fixture recording matches: {invocation.command}"
                )
            return self._response_for_regular(double, invocation)

        # Fall through to existing logic
        return self._make_response_original(invocation)
```

Replay integration in `_make_response()` is intentionally separate from replay
consumption verification in `verify()`. The former is roadmap item `12.2.4`;
the latter is implemented by extending the existing verifier pass rather than
the teardown path. Count verification covers every mock and every spy whose
count was set explicitly; stubs stay non-strict, and passthrough calls that are
still in flight, or that expired, are merged in from the coordinator's
unrecorded registry:

```python
class CmdMox:
    def _run_verifiers(self) -> None:
        """Execute the ordered verification checks."""
        # Mocks always count; spies join only when a setter marked it explicit.
        expectations = {
            name: double.expectation
            for name, double in self._doubles.items()
            if double.kind is DoubleKind.MOCK
            or (double.kind is DoubleKind.SPY and double.expectation.count_explicit)
        }
        # Snapshot unrecorded calls first; a call leaves the registry only after
        # it is appended to the log, so these snapshots cannot miss one.
        unrecorded = self._passthrough_coordinator.unrecorded_invocations()
        with self._history_lock:
            verification_log = list(self._verification_log)
            dispatch_doubles = list(self._verification_doubles)
            discarded = set(self._discarded_stub_calls)

        dispatched = list(zip(verification_log, dispatch_doubles, strict=True))
        inv_map = verifiers.build_count_map(
            expectations, self._doubles, dispatched, unrecorded
        )
        # Creation order is authoritative; OrderVerifier filters on the flag.
        registered_expectations = [d.expectation for d in self._doubles.values()]

        UnexpectedCommandVerifier().verify(
            verification_log, self._doubles, dispatch_doubles
        )
        OrderVerifier(registered_expectations, discarded).verify(verification_log)
        CountVerifier().verify(expectations, inv_map)
        self._verify_replay_sessions_consumed()

    def _verify_replay_sessions_consumed(self) -> None:
        """Fail verify() when any attached replay fixture is left unused."""
        for double in self._doubles.values():
            replay_session = double.replay_session
            if replay_session is not None:
                replay_session.verify_all_consumed()
```

This ordering keeps replay completeness as part of verification rather than
cleanup. `verify()` still enters its existing `finally` block afterwards, so
IPC teardown and recording-session finalization run even when
`verify_all_consumed()` raises `VerificationError`.

Iteration stops at the first double whose fixture has unconsumed recordings, so
when several doubles are incomplete `verify()` reports only the earliest
registered one. That is pinned by
`test_controller_replay.py::TestControllerReplayIndependence::test_verify_reports_the_first_registered_double`
rather than changed here.

One subtle consequence is that fuzzy replay remains additive at invocation time
but not at verification time. A fuzzy mismatch can fall back to the spy's
configured handler or canned response, yet `verify()` still fails later if the
fixture recording was never consumed. Tests that intentionally use only part of
a fixture must construct `ReplaySession(..., allow_unmatched=True)` directly
rather than relying on `.replay()`.

### 9.9 Security Considerations

#### 9.9.1 Default Scrubbing Patterns

**Status:** Planned (roadmap §12.3.1). No default scrubbing is applied today.

The table below describes the default patterns that the planned concrete
`Scrubber` will apply.

<!-- markdownlint-disable MD013 -->

| Pattern          | Example                           | Replacement                          |
| ---------------- | --------------------------------- | ------------------------------------ |
| GitHub PATs      | `ghp_1234567890abcdef...`         | `<GITHUB_TOKEN>`                     |
| AWS Access Keys  | `AKIAIOSFODNN7EXAMPLE`            | `<AWS_ACCESS_KEY>`                   |
| Generic API keys | `api_key=abc123`                  | `api_key=<REDACTED>`                 |
| Bearer tokens    | `Authorization: Bearer xyz`       | `Authorization: Bearer <REDACTED>`   |
| SSH private keys | `-----BEGIN RSA PRIVATE KEY-----` | `<SSH_PRIVATE_KEY>`                  |
| Database URLs    | `postgres://user:pass@host/db`    | `postgres://user:<REDACTED>@host/db` |

<!-- markdownlint-enable MD013 -->

**Security caveat:** Recordings are not scrubbed by default. The default is
`scrubber=None`, so arguments, stdin, stdout, and stderr are stored raw unless
the caller supplies a scrubber. Fixtures contain `scrubbing_rules=[]`.
Environment filtering checks key names only, and an allowlist can add sensitive
keys. Diagnostic masking does not sanitize fixtures. Review fixtures before
committing or sharing them.

#### 9.9.2 Environment Variable Filtering

**Excluded by default** (system-specific or sensitive):

- `PATH`, `HOME`, `USER`, `SHELL` (system-specific)
- `SSH_AUTH_SOCK`, `GPG_AGENT_INFO` (session-specific)
- Variables matching `*_KEY`, `*_SECRET`, `*_TOKEN`, `*_PASSWORD`
- Variables matching `*_AUTH_CONFIG`, which hold credential documents rather
  than a single secret. `DOCKER_AUTH_CONFIG` is the motivating case: its value
  is JSON containing registry `auth` fields. The segment must stand alone, so
  `AUTH_CONFIGURATION` and `XAUTH_CONFIG` stay readable.

**Included by default**:

- Variables explicitly requested via `.with_env()` for that passthrough
  request
- Variables on the user-defined allowlist
- Variables matching command-specific prefixes (e.g., `GIT_*` for git), or,
  for `go`, the documented exact names such as `GOPATH` and `GOFLAGS`

**Excluded for commands without a known prefix**:

- Every variable that is neither explicitly requested nor allowlisted.
  Recording the whole environment leaked host-specific values into committed
  fixtures and made strict replay fail on any other machine. A key still has to
  be present in the environment, and CmdMox internal keys stay excluded even
  when requested.

`filter_env_subset()` accepts `explicit_keys` and `allowlist` and applies their
union with one precedence. `RecordingSession.record()` forwards the keys each
passthrough request captured through `.with_env()`, and
`PassthroughCoordinator` snapshots them when the request is prepared.

The sensitive-key classifier is a name-based heuristic and an explicit request
overrides it, so review fixtures before committing or sharing them.

**Excluded for commands without a known prefix**:

- Every variable that is neither explicitly requested nor allowlisted.
  Recording the whole environment leaked host-specific values into committed
  fixtures and made strict replay fail on any other machine. A key still has to
  be present in the environment, and CmdMox internal keys stay excluded even
  when requested.

#### 9.9.3 Command argument diagnostics

Every structured-argument diagnostic renders through
`cmd_mox.domain.format_args`, which applies the shared pure redactor with the
invoked command as context. It masks values for credential-bearing options and
headers, along with URL userinfo, sensitive query parameters, and credential
assignments, while preserving argument positions and option names. The lazy
import inside `format_args` breaks the cycle with
`cmd_mox._argument_redaction`, which imports the domain classifier and token.
The helper accepts any sequence and returns a new list, so callers never mask
raw data in place.

The covered paths are expectation configuration conflicts, the verifier's
Expected, Actual, and Reason sections, spy `assert_called_with` and
`assert_not_called` messages, fail-fast rejection messages, strict replay
misses, unconsumed-recording reports, and `Invocation.__repr__`. Redaction
affects diagnostic output only; registered expectations and invocation
arguments retain their original values, and matching, arity checks,
first-failure indices, predicate call counts, recording, and fixture
persistence continue to use them.

A spy argument comparison applies one additional rule: every position that the
opposite tuple marks sensitive is replaced entirely by `REDACTED_VALUE`. No raw
prefix is kept, even from a partially redacted or key-shaped value, because a
retained prefix can itself be credential material.

#### 9.9.4 Environment values in error diagnostics

The diagnostics below mask sensitive environment entries and structured command
arguments with the single `REDACTED_VALUE` token (`<redacted>`) owned by
`cmd_mox.domain`. They are the paths this design protects; the exposures in the
closing list are not covered.

- `UnexpectedCommandError` raised by `apply_expectation_env` when an invocation
  environment conflicts with an expectation. The key name stays visible, only
  the conflicting invocation value is masked, and expected values are still
  omitted from the message.
- Verifier diagnostics, whose Expected and Actual sections render through the
  masked formatter. Their Reason section carries the mismatch description from
  `Expectation.explain_mismatch`, which masks independently as described below.
- Spy assertion failures from `assert_not_called`, `assert_called_with`, and
  `assert_called_with(env=...)`, which mask recorded and expected arguments and
  environment mappings.
- Fail-fast rejection messages, strict replay misses, and unconsumed-recording
  reports, which render arguments through `format_args`.
- `Invocation.__repr__`, which routes arguments through `format_args` and the
  environment through `mask_env_mapping`.

`Expectation._explain_env_mismatch` calls `mask_env_value` for both the
recorded and expected value. A missing recorded value stays `None`, which keeps
it distinguishable from a hidden value. The same helper masks the conflict and
spy-assertion mappings, and `mask_env_value` leaves a benign value unchanged.

Masking happens where each diagnostic string is built, so the IPC server's
`str(exc)` forwarding to the shim's standard error needs no sanitizer of its
own. A downstream sanitizer cannot detect secrets inside free-form text, which
is why the boundary sits at the message rather than at the transport.

Compatibility is deliberate: the exception types, the
`Invocation for ... provided conflicting environment values:` wording, and the
comma-separated list are unchanged. Non-sensitive messages stay byte-identical,
so only diagnostics naming a sensitive key or argument change. Conflict
detection compares raw values, and invocation and expectation data are never
mutated or masked in place; masking is a formatting concern applied to a copy.

Because the vocabulary is shared, extending it is not confined to diagnostics.
The classifier also backs recording subset filtering
(`cmd_mox/record/env_filter.py`) and argument and query-parameter redaction in
`cmd_mox/_argument_redaction.py`. Adding `*_AUTH_CONFIG` therefore also drops
such variables from fixtures and masks them in argument diagnostics, which is
the intended coarse-grained posture: a false positive hides one value, while a
false negative discloses a credential. `DOCKER_AUTH_CONFIG` carried registry
credentials that no earlier rule classified, and it is the case that prompted
the addition. Variables named explicitly through `.with_env()` for a
passthrough request remain exempt from subset filtering by the existing
precedence rule; the coordinator snapshots those keys at request time, and
CmdMox internal keys stay excluded regardless.

Known exposures remain out of scope here and need their own design decisions:

- The default dataclass representations of `Response.env`, `Expectation.env`,
  and `PassthroughRequest.extra_env`, which print raw values if a caller
  interpolates the object directly. `Invocation.__repr__` is covered because it
  is the object users routinely interpolate.
- Matcher `repr` output at positions the classifier does not mark sensitive,
  and predicate or handler callback text that embeds a value or pattern.
- Stdin, stdout, and stderr contents. Stdin is omitted from fail-fast
  diagnostics but can appear in a deferred verification message.
- Asymmetric paired argument lists, where only one side names the option that
  identifies the following credential; masking is positional and cannot infer a
  position absent from the shorter list.
- Pytest plugin log and report sections, which inherit whatever the exception
  text contains.

#### 9.9.5 Review workflow

**Status:** Planned (roadmap §12.3.4), including `review_mode=True`, `.review`
files, CLI warnings, and the `review_acknowledged` field.

For sensitive fixtures, a review mode will generate a companion file for manual
verification:

```python
spy = cmd_mox.spy("aws").passthrough().record(
    "fixtures/aws.json",
    review_mode=True  # Generates fixtures/aws.json.review
)
```

The review file contains original values alongside scrubbed values, warnings
for potentially sensitive data, and instructions for manual review before
committing the fixture to version control.

**Review File Structure:**

The `.review` file is a human-readable report (not JSON) containing:

1. A header warning that the file contains unscrubbed sensitive data
2. For each recording, a side-by-side comparison of original and scrubbed values
3. Flagged fields where scrubbing rules matched, with rule descriptions
4. A checklist for the reviewer to acknowledge each sensitive field
5. Instructions for deleting the review file after approval

**Storage Practices (MUST follow):**

Review files are **never** intended for version control. Projects using Record
Mode MUST add the following patterns to `.gitignore`:

```gitignore
# CmdMox review files - contain unscrubbed sensitive data
*.review
**/*.review
```

The CLI tool (`cmdmox record --review`) prints a warning reminding developers
to verify ignore patterns are in place. The `cmdmox validate` command can
optionally check for accidentally committed `.review` files.

**Acknowledgement Workflow:**

1. Run recording with `review_mode=True`
2. Inspect the generated `.review` file for unintended sensitive data leakage
3. If scrubbing is insufficient, add custom `ScrubbingRule` entries and
   re-record
4. Once satisfied, delete the `.review` file
5. Commit only the scrubbed `.json` fixture

The fixture file itself includes a `review_acknowledged` timestamp field (set
when the review file is deleted after inspection) to provide an audit trail.

### 9.10 Design Decisions and Trade-offs

#### 9.10.1 JSON vs YAML for Fixtures

**Decision:** JSON

**Rationale:**

- `RecordedInvocation.to_dict()` already produces JSON-compatible output
- No additional dependency (YAML requires `pyyaml`)
- Better tooling support (JSON Schema validation, IDE formatters)
- Slightly faster parsing than YAML

**Trade-off:** YAML would be more human-readable for manual editing, but JSON's
tooling advantages outweigh this.

#### 9.10.2 Strict vs Fuzzy Matching

**Decision:** Support both via `strict` parameter

**Rationale:**

- Strict matching ensures deterministic replay for consistent CI
- Fuzzy matching accommodates non-deterministic elements (timestamps, UUIDs)
- Users choose based on their specific requirements

#### 9.10.3 Full Environment vs Subset

**Decision:** Record environment subset only

**Rationale:**

- Full environment is 100+ variables, mostly irrelevant
- Reduces fixture size by approximately 90%
- Improves portability across machines and platforms
- Reduces secret exposure risk

#### 9.10.4 Per-Command vs Session-Level Fixtures

**Decision:** Support both

**Rationale:**

- Per-command fixtures are simpler for single-command tests
- Session fixtures capture cross-command interactions and ordering
- Different use cases require different granularity

#### 9.10.5 Duration Tracking in RecordingSession

**Decision:** Accept `duration_ms` as an optional keyword argument to
`RecordingSession.record()` defaulting to `0`

**Rationale:**

- The `RecordingSession` receives pre-built `(Invocation, Response)` pairs
- Timing is the responsibility of the caller (the passthrough coordinator
  brackets the real command execution)
- Accepting it as a parameter keeps the session stateless with respect to
  timing and avoids coupling to execution infrastructure

The coordinator stores a reading from an injectable monotonic clock when it
issues the passthrough directive, and takes a second reading when the result
arrives. It records the difference rounded to integer milliseconds and clamped
to zero, so `.record()` writes real wall-clock durations rather than a constant
zero. Because the interval spans directive issue to result receipt, it includes
the IPC round trip to and from the shim. Injecting the clock keeps unit tests
deterministic without changing the IPC payload, which carries no timing field.

The end-to-end test that exercises this path resolves the generated shim
through the shared `IS_WINDOWS` rule and the same subprocess timeout as the
other controller tests, so the Windows `.cmd` variant is located by the same
classification that generates it, and both can be patched through the seams
described in [§8.13](#813-design-decisions-for-the-platform-override).

#### 9.10.6 Scrubber as a protocol and optional rule reporting

**Decision:** Define `Scrubber` as a `typing.Protocol` with a single `scrub()`
method, and define `RuleReportingScrubber` as an optional protocol that extends
it with `scrub_with_rules()`.

**Rationale:**

- Protocols enable structural subtyping without requiring inheritance
- Any object with a matching `scrub()` method satisfies the `Scrubber` type
  constraint, so existing scrubbers keep working
- Rule reporting is a separate capability: only a scrubber implementing both
  methods is treated as a `RuleReportingScrubber`, and the fixture's
  `scrubbing_rules` list stays empty otherwise
- Reported rules make a persisted fixture self-describing. The session copies
  and deduplicates them in first-seen order, so later mutation of the reported
  objects cannot change the saved metadata
- The concrete default-pattern scrubber remains roadmap item 12.3.1; these
  protocols only define how a caller-supplied scrubber plugs in and reports
  what it did

#### 9.10.7 Version Detection via importlib.metadata

**Decision:** Retrieve the CmdMox version at runtime via
`importlib.metadata.version("cmd-mox")` with a fallback to `"unknown"`

**Rationale:**

- The project does not expose `__version__` in `cmd_mox/__init__.py`
- `importlib.metadata` is the standard mechanism for accessing installed
  package metadata in Python 3.8+

#### 9.10.8 Tuple-Based Version Comparison and Migration Registry

**Decision:** Parse schema version strings into `(major, minor, patch)` integer
tuples for comparison. Continue accepting legacy two-component strings as
`(major, minor, 0)` and normalize them to three components. Maintain a
migration registry keyed by source major version, with chainable migration
functions (major 0 -> major 1 -> major 2, etc.). Minor and patch differences
within the same major version are tolerated without migration.

`_CURRENT_VERSION` is the single source of the current schema version, and the
public `FixtureFile.SCHEMA_VERSION` string derives from it. Migration targets
are historical facts: each registry entry names the version its migration
produces and stays fixed once registered, so only a newly added hop derives its
target from `_CURRENT_VERSION`. The migration chain, not each migration
callable, stamps the registered target version after every hop; callables only
transform the fixture mapping. This keeps the `0 -> 1` step intact when a later
release adds a `1 -> 2` hop and makes each callable indifferent to the version
string.

Legacy two-component version components must be non-empty ASCII decimal digits
before `int()` runs. Leading zeroes such as `01.0` remain accepted, while
signs, underscores, internal whitespace and non-ASCII digits are rejected as
`Invalid schema version`. The ASCII-digit rule makes a separate non-negative
check unreachable, so it is not maintained.

**Rationale:**

- String comparison of version numbers is unreliable (e.g. `"9.0.0" < "10.0.0"`
  is `False` with string comparison)
- Keying migrations by major version avoids registering an entry for every
  possible minor version
- Chainable migrations let each function know only about two adjacent major
  versions, following the Django/Alembic pattern
- Same-major tolerance follows the schema contract: minor and patch versions
  add fields that existing readers can ignore
- One tuple defines the current version, while fixed historical targets keep
  each migration's output stable as the current version advances
- Restricting legacy components to ASCII digits rejects values that `int()`
  would otherwise silently accept, such as signs, underscores and non-ASCII
  decimal digits

#### 9.10.9 Coordinator-Based Recording Integration

**Decision:** Integrate recording into
`PassthroughCoordinator.finalize_result()` by inspecting
`double._recording_session` rather than adding a constructor parameter to the
coordinator. The coordinator uses `getattr()` for defensive access since test
fakes may not carry the attribute.

**Rationale:**

- Recording sessions are per-double: each spy can record to a different fixture
  file, so a single `recording_session` parameter on the shared coordinator
  does not fit
- The coordinator already stores the double in its pending dict and returns it
  from `finalize_result()`, so it can inspect the double's session attribute
  directly with zero additional state
- `getattr(double, "_recording_session", None)` provides safe access without
  requiring test fakes to carry the attribute
- Session finalization is handled by the controller in `verify()` after
  verifiers run but before environment teardown, ensuring fixture files are
  persisted even if verification raises

#### 9.10.10 ReplaySession module placement

**Decision:** Place `ReplaySession` in a dedicated `cmd_mox/record/replay.py`
module rather than alongside `RecordingSession` in `session.py`.

**Rationale:**

- Each session type has distinct responsibilities and lifecycle semantics:
  `RecordingSession` captures and persists, `ReplaySession` loads and matches
- Separate modules improve readability and avoid a growing monolithic file
- The public import path via `cmd_mox/record/__init__.py` is unaffected; both
  classes are exported from the package root

#### 9.10.11 Matching logic inside ReplaySession

**Decision:** Implement matching logic as private methods inside `ReplaySession`
(`_matches_strict`, `_matches_fuzzy`) rather than as a separate
`InvocationMatcher` class.

**Rationale:**

- `InvocationMatcher` is a dedicated roadmap item (12.2.2) and may introduce
  scoring heuristics, best-fit selection, and configurable match dimensions
- For the initial `ReplaySession` (12.2.1), simple first-unconsumed-match
  logic suffices and keeps the implementation self-contained
- When 12.2.2 is implemented, the matching methods can be extracted into
  `InvocationMatcher` without changing the `ReplaySession` public API
  (`match()` delegates internally)

#### 9.10.12 Env_subset matching semantics

**Decision:** Use subset containment for `env_subset` matching during replay:
every key-value pair in the recorded `env_subset` must be present in the
invocation `env`, but extra keys in the live environment are allowed.

**Rationale:**

- A recorded `env_subset` captures only the relevant environment variables at
  recording time; the live `Invocation.env` contains the full process
  environment
- Requiring exact equality would always fail because the live env has keys not
  present in `env_subset`
- This mirrors how `.with_env()` matching works elsewhere in CmdMox

#### 9.10.13 InvocationMatcher extraction and best-fit scoring

**Decision:** Extract matching logic from `ReplaySession` into a dedicated
`InvocationMatcher` class with deterministic best-fit selection. Use a
lexicographic stats tuple `(stdin_match, matching_env_pairs, env_subset_size)`
to rank candidates, with lower `sequence` as an explicit tie-breaker, to select
the most appropriate recording when multiple candidates qualify.

`ReplaySession` owns consumption: it filters out already-consumed indices and
passes the remaining `(original_index, recording)` candidates to
`find_match()`, which ranks them without any knowledge of consumption state.
The candidate-pair signature intentionally replaces the earlier
`(invocation, recordings, consumed)` call shape. Direct callers of the exported
`InvocationMatcher` must filter consumed indices themselves;
`ReplaySession.match()` remains the supported replay surface.

**Rationale:**

- Separation of concerns: `ReplaySession` handles lifecycle, loading, consumed
  tracking, and locking; `InvocationMatcher` handles candidate selection logic
- First-match semantics (roadmap 12.2.1) were simple but could select the wrong
  recording when fixtures contain multiple entries with the same command and
  args
- Lexicographic scoring provides a clear, auditable ranking that prioritizes
  stdin exactness, then environment specificity
- Using a stats tuple instead of weighted integers keeps the ranking logic
  transparent and debuggable
- Deterministic tie-breaking (prefer lower recording `sequence` value) ensures
  repeatable replay behaviour

**Alternatives considered:**

- **Weighted numeric score:** Rejected because it obscures the relative
  importance of different matching dimensions and makes the selection logic
  harder to explain
- **Requiring unique command+args in fixtures:** Rejected because real-world
  recordings often repeat commands with different inputs or environment contexts
- **Exposing InvocationMatcher as a primary API:** Deferred. The class is
  exported from `cmd_mox.record` for advanced use cases, but the primary
  user-facing contract remains `ReplaySession.match()`

#### 9.10.14 `CommandDouble.replay()` scope and eager loading

**Decision:** Implement `CommandDouble.replay()` as a spy-only fluent API that
constructs and immediately loads a `ReplaySession`, and expose the attached
session through read-only `has_replay_session` and `replay_session` properties.

**Rationale:**

- Eager loading surfaces missing files, malformed fixtures, and schema errors
  during test setup, which is earlier and easier to diagnose than deferring
  them until command execution
- Restricting `.replay()` to spies avoids mixing replay-backed responses with
  mock and stub semantics before roadmap items `12.2.4` and `12.2.5` complete
  controller integration and replay verification
- Mirroring the recording accessors gives tests and documentation a public way
  to inspect replay attachment without reaching into private slots

**Alternatives considered:**

- **Allow replay on all double kinds:** Deferred because, without controller
  integration, that broadens the public contract faster than the roadmap stage
  justifies
- **Lazy loading on first command invocation:** Rejected because it delays
  validation and makes fixture problems harder to localize

#### 9.10.15 Replay-backed controller dispatch and strict-miss handling

**Decision:** When a spy has an attached replay session,
`CmdMox._make_response()` consults that replay session before the spy's normal
response or handler path. Matched replay invocations are recorded in the spy
history, strict misses raise `UnexpectedCommandError` immediately, and fuzzy
misses fall back to the spy's configured behaviour.

**Rationale:**

- Replay fixtures are intended to drive live command execution, not merely to
  be attached as inert configuration on the double
- Recording matched replay invocations in `spy.invocations` keeps spy
  assertions and journal inspection consistent with the existing non-replay spy
  behaviour
- Raising immediately on strict mismatches surfaces the failure at the exact
  invocation that violated the fixture contract
- Allowing fuzzy mismatches to fall back keeps fuzzy replay additive and useful
  for invocation-time partial-fixture scenarios, while verify-time consumption
  checks still catch unused recordings unless `allow_unmatched=True` is used
  with a direct `ReplaySession`

**Alternatives considered:**

- **Delay strict replay failures until `verify()`:** Rejected because that
  hides the failing invocation behind later verification work and weakens the
  strict replay contract
- **Treat fuzzy replay as all-or-nothing:** Rejected because it makes fuzzy
  replay much less useful for tests that only fixture a subset of command
  variants

**Observed deviation (2026-11-25):** over the IPC transport the strict miss
does not fail the test by itself. `_server_core._execute_request` converts the
handler's `UnexpectedCommandError` into a `Response` with the message on stderr
and exit status 1, so the shim exits 1 while verification reports nothing about
that miss, because it was raised before the invocation was journalled.
Verification can still fail for an unrelated reason — another recording left
unconsumed, or another verifier failing — and passes only when every other
check passes, so a strict miss with all recordings consumed is invisible to
`CmdMox.verify()`. The behaviour is pinned by `features/controller.feature`
("exhausted strict replay fails the shim run but not verification") and left
for roadmap item 12.2.7 to change.

#### 9.10.16 Opt-in fail-fast handling for mismatched mock calls (2026-11-12)

**Decision:** Add an opt-in `fail_fast` mode for mocks. When enabled, a mock
call that definitely cannot match its expectation is answered at invocation
time with exit status `1`, empty stdout, and a
`No mock expectation matches: ...` stderr diagnostic instead of the configured
handler or canned response. The rejected call is recorded in a dedicated ledger
and still reported by `verify()` as `UnexpectedCommandError`.

The early check is deliberately callback-free. It rejects only literal argument
inequality, matcher arity mismatch, unequal literal string matchers, and
literal stdin inequality. Predicate and regex matchers, environment
constraints, call counts, and ordering remain verify-time checks, so a call
that might still match is never rejected. An invocation that supplies a
conflicting value for a `with_env()` key keeps its existing invocation-time
failure, which is a caller error rather than an expectation match. Stubs and
spies keep their existing behaviour.

**Rationale:**

- Answering a clearly wrong call with a success status hides the defect from the
  code under test, which then acts on a response the test never intended
- Matching strict replay, which already fails at invocation time with
  `No fixture recording matches`, gives one consistent failure point for
  call-time rejections
- Keeping the default deferred mode preserves the established API and lets a
  test body run to its own assertions before `verify()` reports the first
  mismatch it finds
- A separate ledger keeps rejection reporting independent of journal bounds and
  of matcher re-evaluation, so the stored redacted reason is what verification
  prints

**Alternatives considered:**

- **Fail fast by default:** Rejected because it changes existing tests that
  exercise a command's behaviour after a wrong call and rely on the configured
  response
- **Reject every mismatch, including callbacks:** Rejected because invoking a
  user predicate at invocation time changes when its side effects run and may
  reject calls that verification would accept
- **Raise from the invocation instead of returning a failure response:**
  Rejected because the shim must answer every call with a `Response`; an
  exception would surface as an IPC error rather than the intended diagnostic

#### 9.10.17 Three-component fixture schema versions (2026-10-26)

**Decision:** Represent fixture schema versions with numeric
`MAJOR.MINOR.PATCH` components. Continue accepting legacy two-component
versions by treating the missing patch as zero and normalize them to three
components when loaded.

**Compatibility:** Tolerate minor and patch differences within the same major
version. Reject a higher major version when no migration path is registered.
Compatibility with older readers is one-way: this version loads legacy
two-component fixture versions and writes three-component versions, while older
releases that require exactly two components cannot read fixtures written by
this version.

**Rationale:** Three components match the semantic-version core used by the
fixture schema while preserving compatibility with existing two-component
fixtures.

#### 9.10.18 UTF-8 fixture encoding

**Decision:** `FixtureFile.save()` writes UTF-8 and `FixtureFile.load()` reads
UTF-8 while tolerating one leading byte order mark (`utf-8-sig`).

Rationale: RFC 8259 section 8.1 requires UTF-8 for JSON text exchanged between
systems and permits parsers to ignore a byte order mark. Reading with the
process locale, the previous behaviour, made the same fixture parse or fail
depending on the machine, and a byte order mark written by some Windows editors
made `json.loads` raise `JSONDecodeError`. `json.dumps` keeps its default
`ensure_ascii=True`, so this encoding change alone leaves ASCII-only fixtures
byte-for-byte unchanged. The atomic writer in §9.10.19 also affects bytes on
Windows: it writes binary and emits LF, where the previous text-mode write
emitted CRLF, including for ASCII-only fixtures.

#### 9.10.19 Atomic fixture persistence (2026-11-25)

**Decision:** Persist fixtures through a private, staged, atomic write helper in
`cmd_mox/_atomic_write.py` rather than writing the destination directly.

**Rationale:** A direct write can leave a truncated JSON document when the
process is interrupted or the disk fills part-way through, and it creates the
file with whatever permissions the process umask allows. Fixtures can contain
environment-derived values and command output, so owner-only permissions are
the safer default. The helper serializes before touching the filesystem,
commits through a unique sibling temporary file and `os.replace`, applies the
requested mode before writing any content, and reports failures through
`AtomicWriteError` with the failing stage and whether the target was already
replaced.

**Trade-offs:** Each write now costs two `fsync` calls, and a hard kill can
leave one orphaned `.<name>.<random>.tmp` file beside the target. The orphan
pattern is documented, a `.gitignore` line is recommended, and a sweep is
deferred to roadmap item `14.2` where the lock makes removal safe. Unsupported
directory synchronization is logged and skipped rather than treated as a failed
write, because WSL drvfs, Docker Desktop bind mounts, virtiofs, and some FUSE
mounts reject it while still providing the required visibility guarantee.

See
[the fake-capabilities design](cmd-mox-fake-capabilities-design.md#atomic-json-persistence)
for the full contract and the recorded deviations.

#### 9.10.20 Controller runtime mixins (2026-12-11)

**Decision:** Extract the private dispatch and verification mechanics from
`cmd_mox/controller.py` into two private mixins.
`cmd_mox/_controller_dispatch.py` owns `Phase`, the `_Unset` sentinel, and
`_DispatchRuntime`; `cmd_mox/_controller_verification.py` owns
`_VerificationRuntime`. `CmdMox(_DispatchRuntime, _VerificationRuntime)`
inherits both, and private method names are unchanged. `_start_ipc_server`
remains on `CmdMox` so `cmd_mox.controller.create_shims` remains the patch
point used by `tests/test_replay_error.py`.

**Rationale:** The public lifecycle docstrings required by the API
documentation task would push `controller.py` past the DF12
`max-module-lines = 800` ceiling. The split keeps each module below it, groups
dispatch and verification mechanics with their state, and keeps every existing
private helper available through inheritance. Public API, lifecycle behaviour,
and test-facing private names are unchanged.

**Trade-offs:** The controller's implementation now spans three modules, so a
reader must follow the `CmdMox` inheritance to find a helper. Mixin typing
requires the private state annotations to be declared in the owning mixin.
Skylos does not follow attribute calls through inherited mixin state, so four
typed entry-point rules document the real callers, and one independent
`TYPE_CHECKING` import block needs a reasoned duplication exception.

See [the developer guide](developers-guide.md#controller-runtime-mixins) for
the module ownership summary.

### 9.11 Versioning and Forward Compatibility

#### 9.11.1 Schema Versioning

Fixture schema versions use the numeric `MAJOR.MINOR.PATCH` semantic-version
core, such as `1.0.0`. CmdMox parses the field into a three-integer tuple.
Legacy two-component versions such as `1.0` are accepted with an implicit patch
of zero and normalized to `1.0.0` when loaded; their components must be ASCII
digits, so signs, underscores, internal whitespace and non-ASCII digits are
rejected. This compatibility is one-way: older CmdMox releases that require
exactly two components cannot read fixtures written with a three-component
version.

- Breaking changes increment the major version
- New optional fields increment the minor version
- CmdMox maintains a migration table for old versions
- Minor and patch differences within the same major version are tolerated
- A higher major version with no migration path raises `ValueError`
- `_CURRENT_VERSION` defines the current version once, the migration chain
  stamps each registered target, and historical targets stay fixed

#### 9.11.2 Upgrade Path

```python
import copy
import re

_CURRENT_VERSION = (1, 0, 0)


def _format_version(version: tuple[int, int, int]) -> str:
    return ".".join(str(component) for component in version)


_SCHEMA_VERSION = _format_version(_CURRENT_VERSION)
_SEMVER_CORE_PATTERN = re.compile(
    r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}"
)


def _parse_version(version_str: str) -> tuple[int, int, int]:
    parts = version_str.strip().split(".")
    if len(parts) not in (2, 3):
        raise ValueError("expected 'major.minor.patch'")
    if len(parts) == 3:
        if _SEMVER_CORE_PATTERN.fullmatch(version_str.strip()) is None:
            raise ValueError("expected 'major.minor.patch'")
    elif not all(part.isascii() and part.isdecimal() for part in parts):
        raise ValueError("expected numeric 'major.minor.patch'")
    components = [int(part) for part in parts]
    if len(components) == 2:
        components.append(0)
    return (components[0], components[1], components[2])


def _migrate_v0_to_v1(data: dict) -> dict:
    # Major 0 is synthetic; the chain stamps the registered target version.
    return data


# Migration registry: source major version -> (target version, function).
# A target is historical and stays fixed once registered.
_MIGRATIONS = {0: ((1, 0, 0), _migrate_v0_to_v1)}


def _execute_migration_chain(data: dict, file_ver: tuple, current: tuple) -> dict:
    """Reject future majors, then chain hops and stamp each target."""
    if file_ver[0] > current[0]:
        raise ValueError("no migration path to the current schema")
    while file_ver[0] < current[0]:
        entry = _MIGRATIONS.get(file_ver[0])
        if entry is None:
            raise ValueError("no migration path to the current schema")
        target, migrate_fn = entry
        if target[0] <= file_ver[0]:
            raise ValueError("migration target does not advance the major version")
        data = migrate_fn(data)
        data["version"] = _format_version(target)
        file_ver = target
    return data


def _apply_migrations(data: dict) -> dict:
    """Deep-copy data and chain migrations to the current schema."""
    data = copy.deepcopy(data)
    if "version" not in data:
        data["version"] = "0.0.0"
    file_ver = _parse_version(data["version"])
    data["version"] = _format_version(file_ver)
    return _execute_migration_chain(data, file_ver, _CURRENT_VERSION)


class FixtureFile:
    @classmethod
    def load(cls, path: Path) -> FixtureFile:
        data = json.load(path.open())
        data = _apply_migrations(data)
        return cls.from_dict(data)
```

### 9.12 Class Relationships Summary

The concrete `Scrubber` with `_rules` and `add_rule()` shown below is planned
(roadmap §12.3.1); the current `Scrubber` is a protocol, as shown in §9.5.6.

```mermaid
classDiagram
    class CommandDouble {
        + record(path, scrubber) Self
        + replay(path, strict) Self
        - _recording_session RecordingSession
        - _replay_session ReplaySession
    }

    class RecordingSession {
        - Path fixture_path
        - Scrubber scrubber
        - list~str~ env_allowlist
        - list~RecordedInvocation~ _recordings
        + start() None
        + record(invocation, response, duration_ms, explicit_keys) None
        + finalize() FixtureFile
    }

    class ReplaySession {
        - Path fixture_path
        - bool strict_matching
        - FixtureFile _fixture
        - set~int~ _consumed
        + load() None
        + match(invocation) Response
        + verify_all_consumed() None
    }

    class FixtureFile {
        + str version
        + FixtureMetadata metadata
        + list~RecordedInvocation~ recordings
        + list~ScrubbingRule~ scrubbing_rules
        + load(path) FixtureFile
        + save(path) None
    }

    class Scrubber {
        - list~ScrubbingRule~ _rules
        + scrub(recording) RecordedInvocation
        + add_rule(rule) None
    }

    class PassthroughCoordinator {
        + finalize_result(result) tuple
    }

    CommandDouble --> RecordingSession : _recording_session
    CommandDouble --> ReplaySession : _replay_session
    RecordingSession --> FixtureFile : creates
    RecordingSession --> Scrubber : uses
    ReplaySession --> FixtureFile : loads
    PassthroughCoordinator ..> CommandDouble : inspects _recording_session
```
