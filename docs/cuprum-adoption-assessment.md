# Cuprum adoption assessment

This document records how CmdMox classifies every place it launches a child
process against the capabilities of the pinned Cuprum release,
`cuprum==0.2.0b3` (upstream tag `v0.2.0-beta3`, commit
`2d1b6e25303c8357caf5e7d1d271c7e9641fbcc1`). It is the step-two deliverable of
the adoption tracked by
[issue #525](https://github.com/leynos/cmd-mox/issues/525): an inventory of the
execution surface, a mapping onto documented Cuprum behaviour, and an explicit
classification of each site.

The classification uses four labels:

- **Migrated**: the site now runs through a documented Cuprum API.
- **Adapted**: the site uses Cuprum through a thin CmdMox adapter that
  translates CmdMox's own result contract.
- **Retained**: the site keeps the standard library, with a stated reason.
- **Blocked**: Cuprum cannot express the requirement today. No site is blocked;
  the nearer misses are recorded under [Capability gaps](#capability-gaps).

The two vendored upstream guides,
[cuprum-users-guide.md](cuprum-users-guide.md) and
[cuprum-v0-2-0-migration-guide.md](cuprum-v0-2-0-migration-guide.md), are the
API reference for everything this document maps onto.

## Constraints that shape the decision

Two measured facts decide where a Cuprum dependency can live.

1. **The shim is a short-lived, one-shot launcher.** Each mocked command
   invocation starts a fresh interpreter that performs one launch and exits.
   The passthrough path is reached through that shim, not through the pytest
   controller.
2. **Importing Cuprum costs far more than the launch it would perform.** In a
   fresh interpreter on this host, a one-shot `subprocess.run` of a trivial
   child took a median of **15.9 ms**. The same launch through Cuprum took a
   median of **301 ms**, because `import cuprum` alone takes roughly 200–470 ms
   (measured across CPython 3.12, 3.14 and 3.15). The import pulls in
   `cuprum.concurrent`, `cuprum.sh`, the byte-stream settlement machinery and
   the owned-process-handle tree. See
   [the postmortem](postmortems/cuprum-v0-2-0-beta3-adoption.md) for the raw
   figures and method.

These two facts are in tension with the issue's "preferred external command
execution abstraction" goal. The resolution is recorded below.

## Production execution surface

### Passthrough launch: `cmd_mox/shim.py` and `cmd_mox/command_runner.py`

This is the only production path that launches a real child. The shim receives a
`PassthroughRequest` from the controller's IPC server, resolves the real
executable (removing the shim directory from the search path so execution
cannot recurse into the mock), and runs it.

Classification: **Adapted**. The launch now goes through Cuprum inside
`cmd_mox/_cuprum_execution.py`, and `execute_command` in `command_runner.py`
translates Cuprum's result and exception model into CmdMox's `Response`
contract. The adapter is deliberately small because the observable contract is
exact:

- exit status `127` for a program that cannot be found, `126` for one that is
  not executable or fails to launch, and `124` with the message
  `<cmd>: timeout after {timeout:g} seconds` for a timeout;
- text-captured `stdout` and `stderr`, with the invocation's stdin supplied as
  input;
- no shell, and an absolute executable path resolved against the merged `PATH`
  with the shim directory removed;
- the child environment is `PATH`, then the invocation's environment, then the
  expectation's overrides, highest last.

Cuprum's own outcomes map onto these as follows, verified against the probe
harness described in the postmortem:

| CmdMox outcome  | Cuprum behaviour                                 | Adapter action                  |
| --------------- | ------------------------------------------------ | ------------------------------- |
| Non-zero exit   | a `CommandResult` with `ok == False`             | return a `CommandOutcome`       |
| Program missing | raises `FileNotFoundError` at launch             | map to `127`                    |
| Not executable  | raises `PermissionError` at launch               | map to `126`                    |
| Timeout         | raises `cuprum.TimeoutExpired`, a `TimeoutError` | map to `124`, formatted message |
| Any other error | raises                                           | map to `126`                    |

_Table 1: Mapping from Cuprum outcomes to CmdMox responses._

The adapter supplies CmdMox's environment precedence by passing the fully
merged mapping through `ExecutionContext(env=..., env_mode=EnvMode.REPLACE)`.
It does **not** use `EnvMode.OVERLAY`, because the shim has already computed
the exact child environment and must not inherit the shim process's own
variables. The pinned Cuprum release injects `LC_CTYPE` under `REPLACE` when
the platform provides a coercible locale; this is CPython's own start-up
behaviour and not a Cuprum defect, and it is harmless for CmdMox's contract.

The adapter keeps Cuprum's default `ProcessGroupPolicy.INHERIT` on every
platform. `OWN_GROUP` was measured to reap a timed-out command's descendants,
which the old `subprocess.run` launch did not, and it was tried first. It was
rejected because it also starts the child in a **new session**, which detaches
it from the caller's controlling terminal: a passthrough command that opens
`/dev/tty` or prompts would fail, and a terminal `SIGINT` or `SIGHUP` would no
longer reach the child. The launch this adoption replaces inherited the
session, so `OWN_GROUP` would have changed observable behaviour for
terminal-aware passthrough commands — a regression, not an improvement.
`INHERIT` preserves the old behaviour exactly. The trade-off, and the option to
opt in, are documented in
[the developers' guide](developers-guide.md#real-command-execution-through-cuprum).

**Why not Cuprum in the shim process?** The one-shot import cost above would
add hundreds of milliseconds to every mocked invocation, for a child launch
that already costs about 16 ms. That is a material regression for the feature
CmdMox exists to provide, and the issue's own performance requirement forbids
concealing it behind aggregate numbers. The adapter therefore imports Cuprum
lazily, inside `execute_command`, and only the passthrough branch pays the
cost. Every mocked interaction that CmdMox answers from a double never imports
Cuprum at all. This keeps the common case at its current speed while routing
the real-command path through Cuprum.

The cost is still paid once on the passthrough path. It is recorded as a
deliberate, measured trade-off rather than an unexamined regression, and the
postmortem records the workload characteristics that would change the
conclusion if Cuprum's import cost fell.

**System-Python fallback.** The issue's invariants include "The shim stays able
to start under a system Python outside the virtual environment." A POSIX shim
is a `#!/usr/bin/env python3` script, so from a checkout it can run under an
interpreter that cannot import the virtual environment's Cuprum. The mocked
path never imports Cuprum, so it is unaffected; but the passthrough path must
still run the real command. `run_command` therefore falls back to an equivalent
`subprocess.run` launch when Cuprum is not importable, reproducing the same
text capture, environment, deadline and newline contract, so the launch never
raises `ModuleNotFoundError` for a missing optional dependency.

**IPC budget.** Cuprum's import is charged inside the shim's anchored IPC
deadline, so a tight `CMOX_IPC_TIMEOUT` could leave no budget to report a
successful child result. The shim warms Cuprum on the passthrough branch and
extends its deadline by the import duration, so the import is not counted
against the caller's budget. See
[the developers' guide](developers-guide.md#real-command-execution-through-cuprum).

### Pre-existing shim start-up limitation (not caused by this adoption)

While testing the shim under interpreters other than the project virtual
environment's, measurement found a start-up failure that pre-dates this work
and is independent of Cuprum: running `shim.py` under CPython 3.12 through a
symlink whose target directory is `cmd_mox/` puts that directory first on
`sys.path`, so `platform` resolves to `cmd_mox/platform.py`. CPython 3.12's
`uuid` module imports `platform` eagerly at start-up and calls
`platform.system()`; the shadowing module has no such attribute, so the shim
raises `AttributeError` before it reads its environment. CPython 3.13 and later
do not import `platform` from `uuid` at start-up, so they are unaffected. The
condition reproduces at the base commit `20bd30f`, so it is not introduced
here. It is recorded because it shapes this assessment: the passthrough path
must keep working for an installed wheel under the running interpreter, and
that is verified in the postmortem rather than assumed. The underlying
shadowing is tracked by
[issue #425](https://github.com/leynos/cmd-mox/issues/425).

### `CommandRunner`: timeout holder, not a launcher

`CommandRunner` is retained as the owner of the 30-second passthrough timeout
that the controller passes into each `PassthroughRequest`. It never launches
anything; the launch happens in the shim.

This adoption deleted the class's dead `run`, `_prepare_environment` and
`_execute_command` methods. Once `execute_command` stopped calling
`_execute_command`, nothing in production reached `run`, and the Skylos tier
reported all three as dead code. Removing them is the same cleanup
[issue #419](https://github.com/leynos/cmd-mox/issues/419) proposes; the rest
of that issue — moving passthrough execution and deleting the runner entirely —
is still open and out of scope here.

Classification: **Retained** as a timeout holder and environment reference. It
is bookkeeping, not process creation.

### `PassthroughCoordinator`

Bookkeeping only: it records pending requests, times them, and finalizes
results. It launches nothing. Classification: **Retained**, and out of scope by
the same test as `CommandRunner`.

### IPC socket and named-pipe transport: `cmd_mox/ipc/*`

These modules read and write a byte stream over a Unix socket or a Windows
named pipe. They do not create processes. The issue excludes them, and adopting
Cuprum does not change them. Classification: **Retained**, excluded by scope.

### Shim generation: `cmd_mox/shimgen.py`

Writes symlinks and `.cmd` text. No process launch. Classification:
**Retained**.

### Requirements per site

Each relevant execution site and the requirements it must preserve, classified
as above. "Adapted" means the site runs through the Cuprum adapter; "retained"
means the standard library is deliberately kept.

| Site                                                                                                                                        | Resolution                                                                         | Args / env / cwd                                                         | Streams                                      | Timeout / cleanup                                                                                                  | Errors                                                                     | Observability / platform         | Class                           |
| ------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------- | ------------------------------------------------------------------------ | -------------------------------------------- | ------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------- | -------------------------------- | ------------------------------- |
| Passthrough launch (`shim.py` → `execute_command` → `_cuprum_execution`)                                                                    | absolute path from merged `PATH`, shim dir removed; `CMOX_REAL_COMMAND_*` override | argv verbatim; `PATH`+invocation+expectation env merged; no `cwd` change | text capture of stdout/stderr; stdin as text | controller-supplied timeout; `INHERIT` session; descendants not reaped; import excluded from IPC budget            | 127/126/124/126-generic; never a traceback; fallback timeout mapped to 124 | shim IPC events; POSIX + Windows | **Adapted**                     |
| `CommandRunner`                                                                                                                             | none (bookkeeping)                                                                 | none                                                                     | none                                         | holds the 30 s timeout                                                                                             | none                                                                       | none                             | **Retained**                    |
| `PassthroughCoordinator`                                                                                                                    | none                                                                               | none                                                                     | none                                         | per-request timing                                                                                                 | none                                                                       | duration recorded                | **Retained**                    |
| `cmd_mox/ipc/*`                                                                                                                             | none (transport)                                                                   | n/a                                                                      | byte stream over socket / named pipe         | transport deadlines                                                                                                | transport errors                                                           | shim IPC events; POSIX + Windows | **Retained** (excluded)         |
| `shimgen.py`                                                                                                                                | none (writes links/`.cmd`)                                                         | n/a                                                                      | n/a                                          | n/a                                                                                                                | collision errors                                                           | `.cmd` on Windows                | **Retained**                    |
| `examples/test_*.py`                                                                                                                        | reader's `shutil.which`                                                            | reader's argv/env                                                        | reader's capture                             | reader's timeout                                                                                                   | `CalledProcessError`                                                       | reader's                         | **Retained**                    |
| `tests/steps/*`, `tests/helpers/*`                                                                                                          | prepared command path                                                              | test harness                                                             | capture                                      | mixed: step launcher and parallel suite untimed; controller helper 30 s (`RUN_TIMEOUT_SECONDS`); docs runner 120 s | harness                                                                    | test-only                        | **Retained** (deferred to #440) |
| Real-process tests (`test_shim_timeout`, `test_shim_stdin_timeout`, `test_ipc_behaviour`, `test_shim_startup`, process-boundary unit tests) | test-created paths                                                                 | test env                                                                 | capture                                      | real OS deadlines                                                                                                  | real OS errors                                                             | operating-system boundary        | **Retained**                    |
| `tests/helpers/release_workflow.py`                                                                                                         | Bash                                                                               | workflow env                                                             | capture                                      | 30 s                                                                                                               | exit status                                                                | CI                               | **Retained** (out of scope)     |
| `scripts/uv_gate.py`                                                                                                                        | stdlib only, Python 3.9+                                                           | pre-venv env                                                             | capture                                      | its own                                                                                                            | its own                                                                    | stdlib tooling                   | **Retained** (excluded)         |

_Table 2: Command-execution sites with their preserved requirements and
classification._

## Development and example execution surface

### Examples: `examples/test_*.py`

The eight `subprocess.run` calls under `examples/` exist to demonstrate how a
reader drives a CmdMox shim from a test. They are deliberately the _plainest_
possible launcher, so the example shows the reader's own `subprocess.run`
working against CmdMox. Rewriting them to use Cuprum would (a) teach Cuprum at
a point where the lesson is CmdMox, and (b) add a Cuprum dependency to the
example suite that CmdMox does not otherwise need at that layer. The one
example that uses `shell=True` exercises a real shell pipeline on purpose.

Classification: **Retained**, with the reason that these are reader-facing
demonstrations of the standard library launcher, not production execution.

### Test infrastructure: `tests/` and `cmd_mox/unittests/`

Around thirty launch sites across the two test trees fall into three groups:

- **Independent real-process tests** that exist to exercise the operating
  system boundary itself: `tests/test_shim_timeout.py`,
  `tests/test_shim_stdin_timeout.py`, `tests/test_ipc_behaviour.py`,
  `tests/test_shim_startup.py`, and the process-boundary tests under
  `cmd_mox/unittests/`. These launch through the standard library on purpose,
  so that CmdMox's behaviour is measured by something other than Cuprum.
  Replacing them with Cuprum would create the circular verification the issue
  warns against: Cuprum and CmdMox would merely confirm one another's
  assumptions. Classification: **Retained**.
- **Test support** that runs a prepared command path. These are CmdMox's own
  harness, and the sites differ in how they launch, so they are listed
  separately:
  - `tests/steps/command_execution.py` `_run` launches a resolved shim with
    `capture_output`, `text=True`, `check=`, `env=`, no explicit timeout, and
    `shell=False`; the `run_pipeline`-style steps in the same tree use
    `shell=True` on purpose to exercise real shell pipelines, which the issue
    excludes. `tests/helpers/controller.py`
    `execute_command_with_details` adds `RUN_TIMEOUT_SECONDS` (30 s) and
    Windows batch-argument escaping.
  - `tests/helpers/data/parallel_suite.py` `_record` launches a shim with
    `capture_output`, `text=True`, `check=True` and no timeout, and its purpose
    is per-worker xdist isolation, not passthrough.
  - `tests/helpers/documentation_examples.py` runs generated examples in a
    child interpreter with a 120 s timeout and `stdin=DEVNULL`.
  Migrating these is the subject of
  [issue #440](https://github.com/leynos/cmd-mox/issues/440), which this
  adoption coordinates with but does not subsume. Classification: **Retained**,
  deferred to that issue (and, for the `shell=True` pipeline steps, excluded by
  the issue) so the two changes stay reviewable apart.
- **Docstring and publication checks** that run generated modules. Retained for
  the same reason as the examples: they test the reader's own launcher.

### Release workflow helpers: `tests/helpers/release_workflow.py`

These run checked-in Bash steps with a controlled environment; the "process" is
Bash, not a CmdMox-launched child. Classification: **Retained**, out of scope.

### `scripts/uv_gate.py`

Vendored byte for byte, standard-library only, and required to run under Python
3.9 and later before any virtual environment exists. It cannot depend on
Cuprum. Classification: **Retained**, excluded by the issue.

## Compatibility tests added

The issue asks for real-process evidence that Cuprum and CmdMox compose. The
new test module `tests/test_cuprum_passthrough.py` drives real Cuprum commands
and pipelines against CmdMox shims placed first on `PATH`, so the composition
is exercised from Cuprum's side rather than only from CmdMox's internal API. It
covers:

- a Cuprum `run_sync` that resolves a CmdMox shim and receives the mocked
  response;
- a Cuprum pipeline in which one stage is a CmdMox shim;
- a passthrough spy whose real command runs through the Cuprum adapter while
  CmdMox records the invocation;
- a real passthrough that must report its result under a tight
  `CMOX_IPC_TIMEOUT`, proving the import cost is excluded from the IPC budget;
- two overlapping real passthrough shims on a shared barrier with distinct
  `CMOX_IPC_TIMEOUT` values, both of which must complete and be recorded,
  showing each carries its own budget rather than serializing on one.

The independent-deadline property has one limit: the passthrough _child_
execution timeout is a fixed 30 seconds (from `CommandRunner.timeout`), not
per-call, so a real child that outright times out while an overlapping peer
succeeds would need a 30-second wall-clock wait. The coordinator's per-request
independent timing is therefore covered at the unit level
(`cmd_mox/unittests/test_controller_passthrough.py` with injected clocks), and
the real-process test above covers the per-shim IPC budgets. Combining both in
one real-process run is left unmeasured rather than staged with a 30-second
sleep.

These tests are independent of the shim's own launch path: they use Cuprum to
call into CmdMox, which is the opposite direction from the adapter and does not
assume that both use Cuprum internally.

The failure translations (`127` not found, `126` not executable or launch
failure, `124` timeout) are covered by the adapter unit tests in
`cmd_mox/unittests/test_cuprum_execution.py`
(`test_run_command_raises_file_not_found`, `..._permission_error`,
`..._timeout_error`) and by `cmd_mox/unittests/test_command_runner.py`
(`test_execute_command_translates_adapter_failures`,
`test_execute_command_maps_fallback_timeout_to_124`), not by the composition
tests above.

## Capability gaps

These are capabilities the issue's inventory names that the pinned release does
not provide, or does not provide in a form CmdMox can use. Each is a candidate
for the postmortem's upstream recommendations; none blocks the migrated path.

- **Bounded interactive stream control in a one-shot launch.** CmdMox's shim
  captures stdin before contacting the server and does not stream it to the
  child. Cuprum's `StdinStream` covers streaming input, but a shim needs the
  opposite ordering (capture then launch) and a bounded budget shared with the
  IPC deadline. This is a CmdMox architectural choice, not a Cuprum gap, and
  the adapter keeps it.
- **Import cost.** Covered above; the only gap CmdMox works around rather than
  adopting wholesale.
- **Encoding contract.** Cuprum defaults to UTF-8 with `errors="replace"`.
  CmdMox's current `subprocess.run(text=True)` uses the locale encoding with
  `errors="strict"`. The adapter passes
  `encoding=locale.getpreferredencoding(do_setlocale=False)` and
  `errors="strict"` explicitly, so a byte sequence the current contract rejects
  still raises rather than being silently replaced. This is a configuration
  difference, not a missing capability, but it is worth recording because the
  defaults are not interchangeable.
- **Descendant reclamation with session retention.** Cuprum's `OWN_GROUP`
  reaps a timed-out command's descendants, but it also runs the child as a
  session leader and so detaches it from the terminal. CmdMox keeps `INHERIT`
  to preserve the terminal; a caller that needs both is blocked until Cuprum
  separates the two.

## Decision summary

- Real-command passthrough: **Adapted** onto Cuprum, lazily, with an exact
  translation layer, keeping `ProcessGroupPolicy.INHERIT` on every platform so
  the child retains the caller's session and terminal.
- Everything that is bookkeeping, transport, generation, a reader-facing
  example, or an independent operating-system test: **Retained**, each with the
  reason above.
- No production execution site remains on `subprocess` except the adapter
  itself: it delegates the launch to Cuprum when Cuprum is importable, and to
  an equivalent `subprocess.run` fallback when it is not (a system Python
  outside the virtual environment). `command_runner.py` retains a `subprocess`
  import only to catch `subprocess.TimeoutExpired` for that fallback.

The upstream findings gathered while reaching this decision, including the
process-group evidence and the import-cost measurement, are carried into
[the postmortem](postmortems/cuprum-v0-2-0-beta3-adoption.md), which also links
the upstream issues raised or searched. The import cost is an open upstream
limitation tracked at
[cuprum#823](https://github.com/leynos/cuprum/issues/823); this adoption's
measured numbers are recorded there as downstream evidence.
