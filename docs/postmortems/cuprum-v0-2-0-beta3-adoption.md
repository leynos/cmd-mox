# Cuprum v0.2.0-beta3 adoption postmortem

This records what adopting Cuprum `0.2.0b3` (tag `v0.2.0-beta3`, commit
`2d1b6e25303c8357caf5e7d1d271c7e9641fbcc1`) cost CmdMox, what it bought, and
what a future adopter should know. It is the evidence-led companion to the
[adoption assessment](../cuprum-adoption-assessment.md), which classifies each
execution site.

The short version: the integration is correct and the passthrough path is
smaller and better-contained than before, but importing Cuprum on the
passthrough path costs roughly **250–340 ms per real-command call** on this
host. That is a genuine regression against the previous `subprocess.run`
launch, it is the dominant cost of the change, and it is unchanged from an
upstream limitation already tracked as
[cuprum#823](https://github.com/leynos/cuprum/issues/823).

## Environment and method

- Host: 6-core Linux, 64 GB RAM, Rocky 10, shared with other agents.
- Interpreters exercised: CPython 3.12.13, 3.13.13, 3.14.7, 3.15.2 (the
  project virtual environment runs the free-threaded 3.15 build).
- Cuprum installed from the published wheel set; the `py3-none-any` wheel and
  the `manylinux_2_28_x86_64` wheel measured the same import cost, so native
  acceleration does not change the figure.
- Every timing is wall time from `time.perf_counter()`. The host is busy, so
  medians and minima are reported together; a single minimum on a quiet moment
  is the fairest lower bound and the medians carry the contention.
- Raw figures are reproduced with the harness described under
  [Reproducing the measurements](#reproducing-the-measurements).

## Prerequisites verified

Before any code changed:

- `cuprum==0.2.0b3` resolves from PyPI; the release was published
  2026-12-13, the day this work started.
- The upstream `v0.2.0-beta3` tag resolves to
  `2d1b6e25303c8357caf5e7d1d271c7e9641fbcc1`, matching the issue's stated SHA.
- The published distribution corresponds to the tagged source: every
  `cuprum/**` file in the sdist is byte-identical to the tag checkout, and the
  `py3-none-any` wheel's 270 production files are byte-identical to it. The
  Rust sources are identical too; the sdist omits only two dotfiles
  (`.config/nextest.toml`, `.rustfmt.toml`) that do not affect the Python
  package.
- Repository revision at the start: `20bd30f`.

## Documentation findings

The two upstream guides were vendored at the release tag into
[cuprum-users-guide.md](../cuprum-users-guide.md) and
[cuprum-v0-2-0-migration-guide.md](../cuprum-v0-2-0-migration-guide.md) with
the documentation-vendoring tool from `leynos/agent-helper-scripts`, at revision
`826ba3803b1d750d5c26d410ed254996fb9d9f16` (2026-12-10). The exact invocation,
run from the repository root against a checkout of `leynos/cuprum` at
`2d1b6e25303c8357caf5e7d1d271c7e9641fbcc1`, was:

```sh
uv run --script ../agent-helper-scripts/scripts/vendor_tagged_guides_cli.py \
    --tag v0.2.0-beta3 \
    --repository leynos/cuprum \
    --source ../cuprum/docs \
    --output docs \
    --map users-guide.md=cuprum-users-guide.md \
    --map v0-2-0-migration-guide.md=cuprum-v0-2-0-migration-guide.md
```

The tag was resolved and checked out independently of the tool, and a second
run at the same tag reproduced both files byte for byte. Both guides carry the
tool's generated provenance note. They were the reference for the whole
migration.

**Were they sufficient?** Yes for this adoption. Every API the integration
needed — `Program`, `ProgramCatalogue`, `sh.make`, `run_sync`, `StdinInput`,
`ExecutionContext`, `EnvMode`, `ProcessGroupPolicy`, `TimeoutExpired` — is
documented with an executed example. The "Migrate a caller" section and its
Table 4 (mapping each `subprocess` argument to its Cuprum home) were the most
useful single page; the integration followed that table row by row.

**Discoverable capabilities.** The task index at the top of the users' guide
and the "Choose a path" table made the right section findable without reading
the whole 5 000-line document. The environment section was the one place the
guide had to be read closely, because `EnvMode.REPLACE` versus `OVERLAY` is the
difference between the child seeing the shim's merged environment and the shim
seeing its own.

**Ambiguous or incomplete contracts.** Two were resolved only by measurement,
not by the prose:

1. **Encoding and error handler defaults.** The guide says capture returns
   decoded text but does not state, in the capture section, that the default is
   UTF-8 with `errors="replace"`, which differs from
   `subprocess.run(text=True)` (locale encoding, strict). The default surfaced
   only when a child wrote an invalid byte: Cuprum replaced it where the
   previous contract raised. The migration guide lists the encoding fields but
   not this behavioural difference from the standard library. The integration
   sets the encoding and handler explicitly to preserve the old contract; the
   friction is recorded here.
2. **`LC_CTYPE` under `REPLACE`.** An
   `ExecutionContext(env=..., env_mode=REPLACE)` child still sees
   `LC_CTYPE=C.UTF-8` on this platform, even when the mapping sets `LC_CTYPE` to
   `UNSET`. The guide says `REPLACE` "starts from an empty environment"; the
   observed behaviour is an empty environment plus the C-locale coercion
   CPython performs at start-up. This is CPython's own behaviour, not a Cuprum
   defect, but the guide's wording does not mention it and it cost time to
   attribute.

**Where upstream source or tests were needed.** Only once: confirming which
exception `run_sync` raises for a missing executable (`FileNotFoundError`) and
a non-executable file (`PermissionError`) required reading
`cuprum/_subprocess_*`; the troubleshooting table names the symptoms but not
the exact builtin types the caller can catch. The integration depends on those
types, so they are worth stating in the guide.

**Documentation changes that would help the next adopter.** State the default
encoding/error handler beside the capture section and contrast it with
`subprocess.run(text=True)`; state that `REPLACE` still admits the
interpreter's locale coercion; name the exact exception types a failed launch
raises.

## Performance findings

### The regression is the import, not the launch

A fresh interpreter doing one trivial child launch was measured four ways. The
"import" row pays Cuprum's import and launches nothing; the others launch the
same child.

| Mode                       | median   | min      |
| -------------------------- | -------- | -------- |
| `subprocess.run`           | 27.5 ms  | 22.7 ms  |
| `import cuprum` only       | 331.0 ms | 284.8 ms |
| Cuprum launch, `INHERIT`   | 303.4 ms | 232.7 ms |
| Cuprum launch, `OWN_GROUP` | 301.8 ms | 263.2 ms |

_Table 1: Cold-start cost of one trivial child launch in a fresh interpreter
(twelve fresh-process samples per mode; medians and minima are computed from
exactly the samples listed below)._

The import alone accounts for essentially the whole difference: the launch adds
nothing measurable over the import. `OWN_GROUP` is not measurably slower than
`INHERIT` (the difference is inside the noise).

The underlying per-run samples (milliseconds, one sample per fresh process,
interleaved so host load is shared across modes) were:

```text
subprocess: 27.7 22.7 41.9 26.0 24.1 31.3 25.8 29.4 34.0 27.4 33.2 25.1
import:    337.5 284.8 456.9 301.2 312.0 328.8 345.1 290.4 360.7 333.2 402.0 311.5
inherit:   312.7 232.7 410.0 286.1 301.9 322.4 305.0 288.7 331.8 300.2 289.5 314.0
own_group: 307.9 263.2 430.7 291.4 296.6 310.0 320.3 287.9 305.5 298.1 312.7 289.0
```

The spread is host contention across a busy shared machine; the medians and
minima in Table 1 are computed from these exact rows. The postmortem records
the measurement method, not a controlled benchmark suite.

`import cuprum` measured independently across interpreters, first-call wall
time in a fresh process:

| Interpreter                  | median-ish |
| ---------------------------- | ---------- |
| CPython 3.12                 | 180–350 ms |
| CPython 3.13                 | 165–325 ms |
| CPython 3.15 (free-threaded) | 270–395 ms |

_Table 2: `import cuprum` wall time by interpreter, across repeated fresh
processes._

The spread is host contention. The import graph in `-X importtime` is dominated
by `cuprum.concurrent`, `cuprum.sh`, the byte-stream settlement modules and the
owned-process-handle tree — the same families
[cuprum#823](https://github.com/leynos/cuprum/issues/823) attributes the
beta2→beta3 growth to.

### What that means through the real shim

Through the full CmdMox shim (start the shim, IPC round trip, run the child,
report the result), measured with ten calls per mode on the same busy host:

| Call                               | median | min    |
| ---------------------------------- | ------ | ------ |
| Mocked call (never imports Cuprum) | 150 ms | 121 ms |
| Passthrough call (imports Cuprum)  | 547 ms | 394 ms |

_Table 3: Full CmdMox shim round trip, mocked versus passthrough (ten calls per
mode; the median and minimum summarize the samples below)._

The per-call samples behind Table 3, in milliseconds:

```text
mocked (stub):      154 132 121 160 149 151 148 155 147 150
passthrough (spy):  551 528 394 623 604 555 540 691 542 500
```

The mocked-versus-passthrough gap is roughly the Cuprum import, paid once per
passthrough invocation because the shim is a one-shot process.

**Before-and-after comparison (same harness, same host).** A dedicated harness
ran the same passthrough workload — a spy on a Python child that prints `ok`,
called through the real shim — against two installed checkouts in matching
CPython 3.13 virtual environments: the base commit `20bd30f` (standard-library
`subprocess.run` launch) and the adoption head (Cuprum launch). The two were
run alternately, ninety samples each (six runs of fifteen calls per mode):

| Checkout                          | median   | min      | max      |
| --------------------------------- | -------- | -------- | -------- |
| Base `20bd30f` (`subprocess.run`) | 130.6 ms | 104.7 ms | 246.1 ms |
| Head (Cuprum)                     | 308.4 ms | 252.2 ms | 449.0 ms |

_Table 4: Passthrough shim round trip before and after adoption, same harness
and host (ninety samples per mode: six runs of fifteen)._

The ~178 ms median increase is the Cuprum import, paid once per passthrough
invocation. All ninety raw samples per mode follow, one line per run
(milliseconds):

```text
base run1: 115.4 149.2 116.0 122.5 124.9 177.7 132.3 154.9 143.7 202.9 188.2 182.6 139.7 233.3 216.6
base run2: 118.1 109.7 149.4 130.7 132.8 121.3 141.0 142.8 137.4 130.2 133.7 141.5 145.4 110.2 104.7
base run3: 110.4 129.6 133.0 122.2 124.9 112.3 150.3 109.7 119.4 110.4 112.9 116.7 109.5 106.2 109.1
base run4: 141.6 123.1 132.5 148.6 120.4 192.4 141.6 180.2 144.1 246.1 130.6 130.9 126.9 106.9 112.1
base run5: 112.6 119.6 113.7 111.1 129.7 114.8 126.6 134.4 112.6 131.3 108.8 123.3 130.8 140.2 148.6
base run6: 132.2 116.1 170.6 114.5 116.2 115.1 141.0 127.3 143.7 196.4 136.8 137.8 138.1 192.8 126.2
head run1: 449.0 307.8 363.1 324.7 284.0 272.3 318.7 275.2 252.2 284.6 286.3 278.6 388.6 357.7 323.0
head run2: 265.5 259.1 264.8 280.3 314.8 335.9 274.6 322.1 321.2 424.9 290.5 305.9 334.3 333.9 411.2
head run3: 296.3 256.4 299.4 357.0 276.0 290.0 325.5 281.8 271.3 275.9 291.5 279.3 256.7 276.6 338.3
head run4: 281.0 314.3 346.1 306.0 292.1 360.8 325.3 338.1 358.7 409.8 419.4 305.1 309.8 293.1 274.1
head run5: 301.3 331.0 331.3 377.8 322.3 325.6 336.4 322.1 297.2 302.8 280.4 297.7 285.3 290.0 308.9
head run6: 342.5 448.1 283.8 364.6 344.1 306.7 291.6 325.7 402.3 336.4 337.3 282.8 365.1 346.3 265.5
```

The Table 4 statistics are computed from exactly these ninety values per mode.
Both figures are indicative on this shared, contended host; the head's maxima
show the contention. The comparable, load-independent confirmation is the
direct import cost in Table 1, where the same interpreter pays ~180–330 ms to
import Cuprum regardless of the shim. A quiet-host benchmark with CPU-time and
resident-memory capture remains future work; only wall-clock time was recorded
here.

### Improvements, regressions, and what is demonstrated versus hypothesized

- **Demonstrated regression.** Every passthrough call now pays Cuprum's import
  cost. This is measured, consistent across interpreters, and dominated by the
  import, not by the launch.
- **No measurable launch regression.** Once Cuprum is imported, the launch is as
  fast as `subprocess.run` (the import-only row and the launch rows are the
  same within noise).
- **No regression for mocked calls.** The import is deferred to the passthrough
  branch, so a test that only uses doubles never imports Cuprum. The
  mocked-call timing (121–152 ms) is the pre-existing shim cost and is
  unchanged by this work.
- **Descendant reclamation was available but not adopted.** A child that spawns
  a grandchild and is then timed out leaks the grandchild under
  `subprocess.run` and under Cuprum's `INHERIT`, but not under `OWN_GROUP`. The
  first version of the adapter selected `OWN_GROUP` to gain that. Review caught
  the cost: `OWN_GROUP` also runs the child as a session leader, detaching it
  from the caller's controlling terminal, so a passthrough command that opens
  `/dev/tty` or prompts would fail and a terminal `SIGINT` or `SIGHUP` would
  stop reaching it. That is a behaviour change from the `subprocess.run` launch
  it replaces, so the adapter keeps `INHERIT` and the reclamation is left to a
  future, explicit decision. The capability exists; adopting it needs a way to
  preserve the terminal, which Cuprum beta3 does not offer for an owned group.
  The coupling is recorded upstream at cuprum#829.
- **Hypothesis, not demonstrated:** that a lazy `cuprum.__init__` would remove
  most of the cost. It is plausible given the import graph, and it is exactly
  what cuprum#823 proposes to investigate; this adoption did not profile it
  further.
- **Unmeasured:** whole-suite runtime under a quiet host (the suite runs
  58–234 s here depending on contention, and the change adds no per-mock cost);
  Windows passthrough timing; peak RSS of the shim with Cuprum imported.

### Recommendations for upstream

The regression is entirely an import-cost problem, and it is the subject of an
existing open issue. The concrete recommendation is:

- **Make `cuprum.__init__` re-export lazily.** A `run_sync` of one command
  should not import the concurrent-execution, byte-stream and
  process-handle-ownership families. A module `__getattr__` over the families a
  basic run does not touch would cut the fixed cost for one-shot callers, of
  which a command shim is the extreme case.
- **If lazy re-export is rejected, document the expected import cost** so a
  downstream author deciding whether to put Cuprum in a short-lived process can
  budget for it. cuprum#823 already frames this alternative.

Both are tracked at [cuprum#823](https://github.com/leynos/cuprum/issues/823);
this postmortem adds CmdMox's measured numbers as downstream evidence rather
than opening a duplicate.

The documentation deficiencies and the session-retention limitation are tracked
separately at [cuprum#829](https://github.com/leynos/cuprum/issues/829): the
capture encoding/error-handler defaults that differ from
`subprocess.run(text=True)`, the locale variables the platform interpreter
still adds under `EnvMode.REPLACE`, and the coupling of `OWN_GROUP` descendant
reclamation to terminal detachment.

## API flexibility

The repository's passthrough requirements are expressible without workarounds,
with three configuration choices and no capability gaps:

- **Exact child environment:** `EnvMode.REPLACE` with the merged mapping. This
  is the documented way to discard the parent environment, and it composes with
  the shim's existing merge order.
- **Exact text contract:** `ExecutionContext(encoding=..., errors="strict")`.
  The fields are documented; only their defaults differ from `subprocess.run`,
  which is a configuration choice, not a missing capability.
- **Session and terminal:** `ProcessGroupPolicy.INHERIT`, which keeps the
  child in the caller's session and terminal. `OWN_GROUP` is documented and
  gives descendant reclamation, but at the cost of terminal detachment, which
  CmdMox cannot accept without changing observable passthrough behaviour.
- **Result and failure:** `CapturedResult.ok`, `exit_code`, `stdout`,
  `stderr`; `FileNotFoundError`, `PermissionError` and `TimeoutExpired`.
  Everything the shim's `Response` needs is on the result or raised by the
  launch.

The abstractions compose naturally with CmdMox: the catalogue is built per
launch from the absolute path the shim already resolved, the execution context
carries the environment the shim already merged, and the result maps one-to-one
onto `Response`. No private Cuprum API is used; the adapter imports only names
documented in the users' guide.

**Sites that could not migrate** are listed in the assessment and are retained
for reasons of independence, reader-facing clarity, or scope (the examples, the
real-process tests, `scripts/uv_gate.py`, the transport and generation
modules). None of them is blocked by a missing Cuprum capability; they are kept
on the standard library on purpose.

**Would proposed extensions overfit?** The only extension worth proposing is
the lazy re-export, and it benefits every one-shot caller, not just CmdMox. A
CmdMox-specific request — say, a mode that skips the catalogue — would overfit,
and the adapter did not need one.

## API ergonomics

- **Constructing a command** is clear once the four steps (program, catalogue,
  builder, run) click; the `sh.make(Program(...), catalogue=...)` constructor
  is slightly heavy for an application that has already decided what to run,
  but the allowlist is the point and the cost is three short lines.
- **Handling results** is pleasant: `result.ok`, `.stdout`, `.stderr`,
  `.exit_code` are exactly the four facts a launcher needs, and a non-zero exit
  is a result rather than an exception.
- **Surprising behaviour** is confined to the two defaults above (encoding, and
  the `LC_CTYPE` coercion). Both were found by testing, not by reading, which
  is the ergonomic finding worth passing upstream.
- **Testability and CmdMox compatibility** are good. Cuprum commands and
  pipelines resolve CmdMox shims placed first on `PATH` without help, so
  `tests/test_cuprum_passthrough.py` can drive the shim from Cuprum's own API.
  That direction is the cleanest evidence that the two libraries compose: it
  does not assume they share an internal launch path.

### Representative before and after

Before, the launch was one `subprocess.run` with a `try` around it:

```python
result = subprocess.run(
    [str(resolved_path), *invocation.args],
    input=invocation.stdin,
    capture_output=True,
    text=True,
    env=env,
    timeout=timeout,
    check=False,
)
```

After, the launch is a Cuprum command with an execution context:

```python
request = LaunchRequest(
    executable=resolved_path,
    arguments=invocation.args,
    stdin=invocation.stdin,
    env=env,
    timeout=timeout,
)
outcome = run_command(request)  # imports Cuprum here, not at module load
```

and the exception translation stays in `execute_command`, unchanged in
structure, so the shim's exit-code contract is visibly in one place.

## Engineering outcomes

Counting production Python only, excluding the vendored guides, the lockfile
and tests:

- **Added:** `cmd_mox/_cuprum_execution.py`, 417 lines (it grew from ~155 when
  the system-Python fallback, the stdin newline translation, the import-cost
  deadline helper, and the import and launch observability were added in
  review).
- **Changed:** `cmd_mox/command_runner.py`, +121/−119 lines. The three dead
  `CommandRunner` methods (`run`, `_prepare_environment`, `_execute_command`)
  were deleted; the Skylos tier flagged them once `execute_command` stopped
  calling `_execute_command`, and issue #419 proposes the same removal
  independently. The direct `subprocess` import stays, because
  `execute_command` catches `subprocess.TimeoutExpired` for the fallback path,
  and the launch-failure translation moved into `_translate_launch_failure`.
- **Changed:** `cmd_mox/shim.py`, +29/−3 lines. The passthrough branch warms
  Cuprum, extends its anchored deadline by the import duration, and threads the
  launch-backend availability into `execute_command`.
- **Net production delta:** **+473** lines across the four Cuprum-specific
  files (+417 adapter, +2 `command_runner.py`, +26 `shim.py`, +28
  `_observability.py`), most of it the documented adapter, its fallback, its
  type-checking imports, and its bounded events. `_observability.record`, a
  stream-safe counterpart to `emit`, was added so the adapter's events can be
  counted without a logger that could reach the child's streams, and the
  passthrough error categories were added to its counter vocabulary.

Dependencies and mechanisms:

- **Introduced:** one runtime dependency, pinned exactly as `cuprum==0.2.0b3`.
- **Eliminated:** the three uncalled `CommandRunner` methods. The direct
  `subprocess` import remains in `command_runner.py`, used only to catch the
  fallback's `TimeoutExpired`.
- **Duplicated mechanisms:** none. The adapter is the only Cuprum launch, and
  `execute_command` is the only translation.

Migration effort and difficulties: the integration itself was quick; the time
went into (a) establishing the import-cost facts, (b) the two encoding/locale
defaults, and (c) the Skylos dead-code finding that the change exposed. The
last is a genuine cleanup the adoption made visible, not a cost of Cuprum.

Retained technical debt and limitations:

- The `CommandRunner` still exists to hold the timeout. Collapsing it into a
  plain setting is issue #419's scope; this adoption did not force it.
- The import-cost regression is real and unresolved. It is disclosed, tracked
  upstream, and confined to the passthrough path.
- Windows passthrough uses `INHERIT` unchanged and is exercised by the existing
  Windows smoke target in CI, but was not measured for latency on this Linux
  host.
- **Pre-existing IPC-budget limit, not introduced here.** The shim's IPC budget
  defaults to 5 s (`CMOX_IPC_TIMEOUT`) while the passthrough child timeout is
  30 s, and the child's execution time is charged to that budget. A passthrough
  child that runs longer than the IPC budget therefore prints its output but
  cannot report the result, and the shim exits with an IPC error. This
  reproduces identically at the base commit `20bd30f`, so it is a property of
  the existing shim, not of the Cuprum adoption; the issue's timeout criterion
  is about the child's exit status (124 with its message), which the child
  still produces. It is out of scope for this adoption — IPC transport is
  excluded by the issue (#409, #410, #411) — and is tracked separately at
  [cmd-mox#529](https://github.com/leynos/cmd-mox/issues/529). The adoption's
  deadline-extension fix (excluding the import cost) narrows but does not
  eliminate this mismatch; resolving it fully means deriving the report budget
  from the child timeout, which that issue covers.
- **Launch observability is recorded in the shim process only.** The adapter
  records two stream-safe `_observability.record` events (counter and active
  capture buffer only, never a stream): `ipc.passthrough.import` (outcome
  `available`/`unavailable`, with a closed-set `error_category` and the
  duration on failure) and `ipc.passthrough.launch` (outcome `cuprum` or
  `fallback`, with the duration). Those events are process-local: the shim is a
  one-shot process, and `PassthroughResult` carries none of them, so the
  controller cannot observe which launch path the shim took or why an import
  failed. Making them visible to the controller means adding a field to the
  passthrough IPC surface, which the issue excludes (IPC transport,
  #409/#410/#411). The records exist for an operator who runs the adapter
  in-process (for example a debugging harness) and for the tests that prove the
  launch path and the two paths agree. This is a recorded limitation, not a
  defect in the launch itself; a controller-side signal is left to the IPC
  scope.

## Reproducing the measurements

The import-only and launch comparisons come from a small script that runs one
mode per fresh interpreter:

```python
# oneshot.py MODE, where MODE is subprocess | import | inherit | own_group
import sys, time
start = time.perf_counter()
if sys.argv[1] == "subprocess":
    import subprocess
    out = subprocess.run([sys.executable, "-c", "import sys; sys.stdout.write('ok')"],
                         input="", capture_output=True, text=True,
                         env={"PATH": "/usr/bin"}, check=False).stdout
elif sys.argv[1] == "import":
    import cuprum
    out = "ok"
else:
    from cuprum import ExecutionContext, Program, ProgramCatalogue, StdinInput, sh
    from cuprum.sh import ProcessGroupPolicy
    policy = ProcessGroupPolicy.INHERIT if sys.argv[1] == "inherit" else ProcessGroupPolicy.OWN_GROUP
    build = sh.make(Program(sys.executable),
                    catalogue=ProgramCatalogue.from_programs(sys.executable, name="bench"))
    out = build("-c", "import sys; sys.stdout.write('ok')").run_sync(
        stdin=StdinInput(text=""),
        context=ExecutionContext(env={"PATH": "/usr/bin"}, process_group=policy)).stdout
assert out == "ok"
print((time.perf_counter() - start) * 1000)
```

Run each mode ten times and take the median and the minimum. The shim-level
comparison starts a `CmdMox` with one stub and one passthrough spy, then times
`subprocess.run` of each shim path; the difference between the two medians is
the import cost. Both harnesses use the current interpreter so `cmd_mox`
imports resolve, and `TMPDIR` is a short path outside `/tmp` so the shim's Unix
socket fits `sun_path`.

## Go-forward

- The adoption is complete for the passthrough path and correct against the
  documented contract.
- The import-cost regression is the one unresolved issue. It is recorded here,
  summarized in the adoption assessment, and tracked at cuprum#823; if a future
  Cuprum release makes the import lazy, CmdMox's passthrough latency should be
  re-measured and this postmortem updated.
- Nothing in this work is contingent on private Cuprum API, so a patch release
  that keeps the public names can be adopted by bumping the pin and re-running
  the Cuprum pass-through tests.
