# Align IPC observability vocabularies and document the public IPC classes

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: COMPLETE

Delivered by PR [#531](https://github.com/leynos/cmd-mox/pull/531),
squash-merged to `main` as `d343760`, which closes issue #417.

Branch:
`issue-417-align-ipc-observability-vocabularies-and-document-the-public-ipc-classes`

Roadmap item: none.

## Purpose / big picture

CmdMox ships two IPC transports: a POSIX Unix-domain socket server and a
Windows named-pipe server. Both report the same connection lifecycle — a
request arrives, may time out, may be closed by the peer, may be rejected for
size or capacity, and its reply may be dropped — but they do so through two
incompatible observability vocabularies. The Unix transport emits
`operation="ipc.server.connection"` with outcomes
`receive_timeout|receive_closed|response_dropped|read_size_rejected|rejected`
and error categories drawn from Python exception names
(`TimeoutError|ConnectionError|OSError|ConnectionClosed`). The named-pipe
transport emits `operation="ipc.named_pipe.worker"` with outcomes
`admitted|rejected|completed|timeout|read_size_rejected` and categories drawn
from Win32 names (`ReadTimeout|BrokenPipe|NoData|PipeError|...`). An operator
reading logs or counter snapshots therefore has to know which platform produced
a record before interpreting it, and a timeout on one platform cannot be
compared with a timeout on the other.

A second problem is that `IPCEvent` has grown into the union of every emitter's
fields. The stdin-capture code smuggles `strategy`, `worker_alive`, and
`outstanding_workers` through the same event type that describes IPC
connections, so the type no longer describes a single concept.

A third problem is documentation. The public classes that users and integrators
touch — `IPCServer`, `CallbackIPCServer`, `NamedPipeServer`,
`CallbackNamedPipeServer`, `IPCHandlers`, `RetryConfig`, and the retry helpers
— carry one-line docstrings with no parameters, attributes, exceptions, or
examples. `_IPCHandler.handle` also carries a stale `# pragma: no cover` even
though the behaviour tests exercise it.

After this change an operator sees one transport-neutral connection vocabulary
on both platforms, the stdin-capture telemetry lives in its own event type, and
the public IPC surface documents its parameters, attributes, exceptions, and
timeout semantics with runnable examples. A new snapshot test asserts that both
transports produce the same outcome and category for a timeout, a peer close,
and a dropped reply.

## Constraints

- No payload bytes, exception messages, socket paths, pipe names, command
  arguments, stream content, or environment values may enter logs or counter
  keys.
- `EventKey` stays the same eight-tuple, so existing counter dimensions remain
  compatible.
- The shared connection vocabulary is closed: a fixed set of outcomes and a
  fixed set of error categories. A category that is not in
  `_COUNTER_ERROR_CATEGORIES` must not expand counter keys.
- `read_pipe_message` in `cmd_mox/ipc/windows.py` and the IPC client in
  `cmd_mox/ipc/client.py` are not changed by Phase 1.
- The named-pipe worker still disposes of its handle, untracks its thread, and
  releases exactly one permit on every exit path.
- `cmd_mox.fs_retry.RetryConfig` is left unchanged.
- Documentation describes the *current, verified* timeout semantics. It must not
  claim an end-to-end deadline that does not exist.
- All Python files stay within the DF12 800-line review ceiling.
- The ExecPlan file itself is excluded from every size tolerance.

## Tolerances (exception triggers)

- Files: more than 14 non-ExecPlan files changed.
- Code: more than 900 net lines (additions minus deletions), excluding this
  ExecPlan.
- Configuration: more than 50 net lines.
- Documentation: more than 250 net lines, excluding this ExecPlan.
- Iterations: stop after three failed attempts to make one gate pass.
- Ambiguity: stop and escalate if a requirement contradicts the existing
  cross-transport equivalence contract.

The survey behind these budgets: Phase 1 touches two production modules
(`server.py`, `named_pipe.py`), adds one module, edits `_observability.py` and
`_named_pipe_limits.py`, and updates roughly six test modules plus one new test
module and its snapshot. Phase 2 edits `_observability.py`,
`_shim_failures.py`, and two test modules. Phase 3 edits docstrings in four
modules and three prose documents. No comparable completed ExecPlan exists in
this repository for a vocabulary alignment; the closest, `issue-410`, spent its
budget mostly on tests and produced large `Surprises & discoveries` entries, so
the code budget above is deliberately generous for the test surface and tight
for production.

## Risks

- Risk: the connection vocabulary names collide with an existing emitter.
  Severity: medium Likelihood: low Mitigation: search every emitter for the
  chosen strings before finalizing names, and prefix with `connection_` on a
  collision.
- Risk: splitting the named-pipe worker changes which event carries the
  duration or the message size. Severity: medium Likelihood: medium Mitigation:
  keep worker-resource lifecycle in the worker event and connection outcomes in
  the shared event, and pin both with tests.
- Risk: `StdinCaptureEvent` changes counter keys. Severity: low Likelihood: low
  Mitigation: `EventKey` is unchanged; the stdin event's `key()` populates only
  operation, outcome, error category, and strategy.
- Risk: the new snapshot is flaky because duration is measured. Severity: low
  Likelihood: medium Mitigation: snapshot only the bounded outcome and category
  mapping, never durations or correlation identifiers.
- Risk: `make test` needs a writable `TMPDIR` outside `/tmp` in this
  environment. Severity: low Likelihood: high Mitigation: run gates with
  `TMPDIR=/run/user/1000/cmox`.

## Progress

- [x] (2026-12-14) Reconnaissance and ExecPlan drafted.
- [x] (2026-12-14) `EP-M1` complete. The shared connection vocabulary lives in
      `cmd_mox/ipc/_connection_events.py`; the Unix handler and the named-pipe
      worker both emit it; the stale coverage pragma is gone; the
      cross-transport snapshot passes. The named-pipe serving policy moved to
      `cmd_mox/ipc/_named_pipe_serving.py` to keep `named_pipe.py` under the
      800-line ceiling, and a shared `connection_reporter` factory removed the
      near-duplicate per-transport wrappers the duplication gate flagged.
- [x] (2026-12-14) `EP-M2` complete. `StdinCaptureEvent` and
      `ObservabilityEvent` live in `cmd_mox/ipc/_observability.py`; `IPCEvent`
      no longer carries `strategy`, `worker_alive`, or `outstanding_workers`;
      the shim emits `StdinCaptureEvent` for its stdin boundary; and the capture
      registry is split by event kind so `capture_ipc_events()` keeps IPC tests
      precisely typed. Two guard tests pin the union and the strategy-set
      equality with `_stdin_capture._Strategy`.
- [x] (2026-12-14) `EP-M3` complete. NumPy docstrings with Parameters,
      Attributes, Raises, Notes, and Examples cover `IPCServer`,
      `CallbackIPCServer`, `NamedPipeServer`, `CallbackNamedPipeServer`,
      `IPCHandlers`, `RetryConfig`, `_RetryStrategy` (including the
      `should_retry` signature), `_calculate_retry_delay`, and
      `_retry_with_backoff`. `docs/developers-guide.md`,
      `docs/python-native-command-mocking-design.md`, and
      `docs/v0-3-0-migration-guide.md` carry the shared connection vocabulary,
      the reduced worker vocabulary, the separate stdin event, and the current
      timeout boundaries, with issue #409 named as the pending unification.
      `make interrogate` reports 100% and Ruff `D`/`DOC` pass inside `make lint`.
- [x] (2026-12-14) Draft PR
      [#531](https://github.com/leynos/cmd-mox/pull/531) opened with the issue and
      Lody session references; the session link is posted on issue #417.
- [x] (2026-12-15) CodeRabbit's first completed review returned seven findings,
      all verified against the code and actioned. The material one was a real
      defect: `capture_events`/`capture_ipc_events` removed their buffer with
      `list.remove`, which matches by equality, so a nested capture whose buffer
      was empty-and-equal could unregister its parent's buffer; `_remove_by_identity`
      now matches on `is`, with a regression test. The others: two words
      spelled with -ise corrected to Oxford -ize (the callback-customize and
      delay-randomization docstrings); the `IPCHandlers`
      docstring now says an unhandled passthrough raises `RuntimeError` in the
      dispatcher; `serve_one_request` now emits its one terminal worker event even
      when a `BaseException` (such as `SystemExit`) bypasses the stage reporting,
      with a mutation-checked test; the connection-vocabulary tests dropped their
      unneeded `requires_unix_sockets` marker; the disconnect-code test now
      asserts the real `ScriptedWrite(error=...)` path reports
      `response_dropped`/`peer_closed`; and the migration guide's impact table
      gained the observability row.
- [x] (2026-12-16) CodeRabbit reviews cleared at each milestone. Three CLI
      passes ran to completion across 45-90 minute `vsleep` backoffs for the
      saturated shared org allowance; every real finding was actioned and the
      two fabricated-rule findings were rejected with reasons on the PR.
- [x] (2026-12-15) A second CodeRabbit review confirmed the first seven were
      resolved and raised six refinements, all actioned: `_named_pipe_serving`
      now logs through the shared `cmd_mox.ipc.named_pipe` logger so existing
      filters still match; `_connection_error_category` classifies the
      client-disconnect errnos (`ENOTCONN`, `ECONNABORTED`) as `peer_closed`,
      matching the reply handler's own disconnect test, with a parametrized
      regression test while `EBADF` stays `transport_error`; the `stop()` note
      now says it joins only the serving thread and that daemon request threads
      may outlive it; the `IPCHandlers.handler` note limits conversion to
      `Exception`; `test_peer_close_detection` gained an assertion message; and
      the stale "terminal Timeout event" sentences in `named_pipe.py` and
      `_named_pipe_reply.py` now describe the `response_dropped`/`timeout`
      connection event and the worker's `completed`.
- [x] (2026-12-15) CodeScene flagged `test_named_pipe_reply.py` for low
      cohesion after the strengthened disconnect assertion added a fourth
      responsibility cluster. The synchronous-completion cases and their
      fake-clock backend double moved to
      `test_named_pipe_reply_synchronous.py`; the same 22 cases now run across
      the two modules and `cs delta origin/main` reports no issues.
- [x] (2026-12-15) A third CodeRabbit pass returned four findings. Two were
      real and fixed: the "an `StdinCaptureEvent`" article became "a", and a
      stale design-doc paragraph that still described per-step Windows timeouts
      was replaced with the shared per-connection budget the code implements.
      Two were rejected with reasons in the PR reply because they cite rules
      that do not exist in this repository and contradict its conventions: the
      `.rules/python-typing.md` `match` guidance is for branching over
      structured data, not for replacing `isinstance` list-comprehension filters
      (used in 59 test files here), and there is no "avoid monkey-patching,
      prefer pytest-mock" rule — `pytest-mock` is not a dependency and
      `monkeypatch.setattr` is used in 86 test files.
- [x] (2026-12-16) PR merged at equilibrium. CI was green on the final reviewed
      head `a0269ca` (`build-dist`, `Linux QA`, `Windows smoke`, `Gecko
      Security`, and CodeScene Code Health), every applicable CodeRabbit finding
      was resolved, and the PR squash-merged to `main` as `d343760`, closing
      issue #417.

## Surprises & discoveries

- Observation: `TimeoutConfig` no longer exists on `main`; issue #417's
  "Proposed fix" cites it but commit `cf6a695` ("Shrink the public cmd_mox.ipc
  surface (#415)") removed it in favour of scalar `timeout`/`accept_timeout`
  keywords. Evidence: `git grep TimeoutConfig` at `main` finds only docs and a
  historical commit. Impact: Phase 3 documents the scalar keyword surface, not
  `TimeoutConfig`.
- Observation: `docs/ipc-timeout-migration-note.md` no longer exists; commit
  `8eca968` ("Audit and test the user-facing docs for 0.3.0 (#392)") deleted
  it. Impact: Phase 3 updates `docs/developers-guide.md`,
  `docs/python-native-command-mocking-design.md`, and
  `docs/v0-3-0-migration-guide.md` instead, which are the current homes of the
  timeout and vocabulary prose.
- Observation: `named_pipe.py` grew past the DF12 800-line ceiling once the
  worker stages were staged explicitly. Evidence: `wc -l` reported 911 lines.
  Impact: the read/pipeline/reply policy moved to
  `cmd_mox/ipc/_named_pipe_serving.py`, leaving `named_pipe.py` at 717 lines
  with its accept loop, admission, and I/O primitives intact.
- Observation: the duplication gate flagged the two three-line per-transport
  emit wrappers (`server.py::_emit_connection_outcome` and
  `_named_pipe_serving.py::report_connection`) as one family. Evidence: the
  `df12-duplication` report named both. Impact: a `connection_reporter` factory
  in `_connection_events.py` binds a transport's logger and name once, so each
  transport keeps a single-argument reporter with no second copy of the emit
  call. The now-stale `named_pipe.py ~ server.py` import-prelude exception was
  confirmed gone and removed from `pyproject.toml`.
- Observation: `tests/test_pytest_plugin_registration.py` fails on a pristine
  `main` checkout in this environment, because its nested pytester run finds a
  stray `/tmp/pyproject.toml`. Evidence: the test fails identically after a
  `git stash` of this branch's changes. Impact: record it as an environment
  artefact, not a regression; `tests/test_ipc_behaviour.py`'s bounded-timeout
  case is likewise flaky under a saturated four-worker run and passes alone.
- Observation: a four-worker `pytest -n 4` run on this freethreaded build
  intermittently fails eight timing-sensitive tests: the two documentation
  examples (30 s nested-pytest timeout), `test_ipc_behaviour`'s bounded
  shim-startup cases (`elapsed < 1.5`), `test_ipc_client_join_unit`, the
  Hypothesis deadline in `test_atomic_write`, the matcher-strategy property
  (documented as flaky), and the plugin `--help` text test (a stray
  `/tmp/pyproject.toml`). Evidence: each passes alone on this branch and the
  plugin/matcher cases also fail on a pristine `main`; the others pass alone in
  under 25 s. Impact: treat the per-file reruns as the signal; the failures are
  host contention on this freethreaded 3.15 build (slow process start, tight
  Hypothesis 200 ms deadlines, 30 s nested-pytest caps), not regressions, and
  the repository's CI runners are not freethreaded. A single-worker serial run
  narrowed the flaky set to ten such timing tests; the only one touching the
  changed budget logic, `test_shim_stdin_and_ipc_draw_on_the_same_budget`,
  passes alone in 17 s.

- Observation: the `capture_events()` buffer is shared by IPC and stdin
  emitters, so widening its element type to `ObservabilityEvent` forced a union
  narrowing at roughly eighty call sites. Evidence: `ty` reported 111
  diagnostics. Impact: the capture registry is now keyed by event type, with
  `capture_ipc_events()` for IPC-only tests and `stdin_capture_events()` for
  capture-only assertions. IPC suites keep a `list[IPCEvent]` and the union
  only appears where a test genuinely observes both.
- Observation: ty does not narrow a custom `TypeIs`-style predicate built on a
  plain function when it is named `is_ipc_event` returning `bool`, and PEP 695
  generic defaults on a context-manager function do not parse. Evidence: the
  scratch `capture[A]()` probe revealed `Unknown`, and the parameterized
  `capture_events[EventT = ...]()` form raised `SyntaxError`. Impact: narrowing
  uses `isinstance(..., IPCEvent)` inline, and the typed capture helpers are
  plain functions rather than a generic default.
- Observation: the retry helpers `_calculate_retry_delay`,
  `_RetryStrategy`, and `_retry_with_backoff` are private on `main`; a
  test-local `client._calculate_retry_delay` wrapper and private `client`
  re-exports also exist. Impact: Phase 3 documents the private policy helpers on
  `_retry.py` (their behaviour is the contract users rely on through
  `RetryConfig`) and the thin `client` wrappers that bind the module's jitter
  source, without making them public.

## Decision log

- Decision: use outcomes `receive_timeout|receive_closed|response_dropped` and
  categories `timeout|peer_closed|transport_error` as the shared vocabulary,
  prefixed with `connection_` only if a collision is found. Rationale: the
  issue proposes exactly these names and they are transport-neutral.
  Date/Author: 2026-12-14 / plan author.
- Decision: keep the named-pipe `admitted`, `completed`, and
  `read_size_rejected` outcomes as worker-resource lifecycle events, emitted
  under a worker operation, while connection outcomes move to the shared
  vocabulary. Rationale: admission and completion describe a worker's own
  lifetime, not a connection's fate, and the issue's follow-up prompt requires
  exactly one terminal worker event per admitted worker. The transport-neutral
  connection vocabulary covers the read, dispatch, and reply boundaries.
  Date/Author: 2026-12-14 / plan author.

- Observation: CodeScene's delta gate flagged the new `ipc_events` /
  `stdin_capture_events` pair as a code-duplication marker and
  `test_named_pipe_reply.py` as low cohesion. Evidence: `cs delta origin/main`
  reproduced both; the module's LCOM4 responsibilities rose above the threshold
  of four after the stdin narrowing helpers were added. Impact: the two filters
  now share one `_of_type` helper while `ipc_events` keeps a direct
  comprehension so the pair is no longer structurally identical, and
  `test_named_pipe_reply.py`'s single-use `_assert_unconfirmed_reply` helper
  was inlined into its one caller. `cs delta origin/main` reports no issues
  after the change.

## Outcomes & retrospective

All three milestones are implemented, validated, and delivered by PR
[#531](https://github.com/leynos/cmd-mox/pull/531), squash-merged to `main` as
`d343760` on 2026-12-15, closing issue #417. Both transports now report a
connection through one vocabulary in `cmd_mox/ipc/_connection_events.py`, and
that vocabulary is retained in counter keys, so the issue's headline defect — a
Unix connection failure losing its category — is fixed. The stdin capture is a
distinct `StdinCaptureEvent`, and the public IPC classes and the three guides
document the verified behaviour.

Verification evidence at delivery. The local gates (`make check-fmt`,
`make typecheck`, `make lint` including Ruff `D`/`DOC`, both Pylint tiers,
Skylos, duplication, spelling, and `interrogate` at 100%, `make markdownlint`,
`make nixie`) passed. The full suite reported 3507 passed and 21 skipped, with
the one failure `test_help_lists_plugin_options_and_ini_entries` being a
pre-existing environment artefact (a stray `/tmp/pyproject.toml` feeding the
nested pytest), which also fails on a pristine `main`. CodeScene's delta gate
reported no issues. On the merged head `a0269ca` all hosted checks passed:
`build-dist`, `Linux QA`, `Windows smoke`, `Gecko Security`, and CodeScene Code
Health.

Lessons worth carrying forward:

- The 800-line file ceiling forced a clean seam: extracting the named-pipe
  serving policy to `_named_pipe_serving.py` left `named_pipe.py` with only its
  accept loop, admission, and I/O primitives, and made the read/pipeline/reply
  staging readable in one place.
- Two deterministic gates caught writing that would otherwise have reached
  review: the duplication gate flagged the near-identical per-transport
  wrappers (fixed with one `connection_reporter` factory) and the two capture
  filters (fixed with one `_of_type` helper); CodeScene's delta gate flagged
  the reply test module's cohesion (fixed by inlining a single-use helper).
- A docstring is a claim to verify. The plan's premise that a named-pipe read
  keeps a fixed 30-second limit was false on `main` — #409 had already removed
  it — and the first docstring draft repeated it. Reading the read path caught
  it before review.
- The freethreaded 3.15 build on this host makes a parallel full-suite run
  unreliable for timing-sensitive tests; per-file reruns and a serial run
  separate genuine regressions from host contention.
- A review finding is a claim to verify too. Two of the third CLI pass's
  findings cited repository rules that do not exist — a `match`-over-
  `isinstance` preference and an avoid-monkey-patching rule — and contradicted
  the conventions (`isinstance` filters in 59 test files, `monkeypatch.setattr`
  in 86, no `pytest-mock` dependency). Grepping the quoted rule before acting
  separated the two real documentation fixes from the two to reject.
- The shared CodeRabbit allowance is a whole-org budget: a draft PR, a
  saturated `comenq` queue, and other agents' reviews all consume it, so
  progress came in review rounds separated by long backoffs rather than one
  immediate pass.

## Conformance basis

No Terms of Reference or technical-design revision governs this change; the
work is scoped entirely by GitHub issue #417. The relevant upstream identifiers
are therefore the issue's "Proposed fix" bullets and its "Tests" paragraph,
traced to milestones in `Verification plan`. Repository governing standards are
`AGENTS.md` (documentation maintenance, test-first delivery, quality gates) and
`docs/documentation-style-guide.md` (NumPy docstrings, en-GB-oxendict prose).

## Milestones

Milestone `EP-M1` introduces the shared connection vocabulary. A new module
`cmd_mox/ipc/_connection_events.py` holds the operation name
`ipc.server.connection`, a closed `ConnectionOutcome` alias, a closed
`ConnectionErrorCategory` alias, and a small adapter that both transports call.
Its categories join `_COUNTER_ERROR_CATEGORIES` so connection-failure counters
keep their category. The Unix handler in `cmd_mox/ipc/server.py` migrates to
it, keeping its errno-based DEBUG/ERROR diagnostics, its duration, and its
correlation handling, and the stale coverage pragma on `_IPCHandler.handle` is
removed. The named-pipe worker in `cmd_mox/ipc/named_pipe.py` is staged into
read, pipeline, and reply boundaries that emit the same connection outcomes and
categories, with an empty request treated as a peer close. The end state is two
transports whose connection telemetry is identical in shape, verified by a new
snapshot test `cmd_mox/unittests/test_ipc_connection_vocabulary.py`.

Milestone `EP-M2` separates stdin-capture observations from IPC-only events. A
frozen, slotted `StdinCaptureEvent` is added to `cmd_mox/ipc/_observability.py`
with a closed strategy `Literal` shared with `cmd_mox/_stdin_capture.py`.
`ObservabilityEvent = IPCEvent | StdinCaptureEvent` widens the seam typing for
`emit()` and `capture_events()`. The stdin fields leave `IPCEvent`, and
`cmd_mox/_shim_failures.py` switches to the new type. The `EventKey`
eight-tuple and every existing counter key stay identical. The end state is a
seam where an IPC event and a stdin-capture event are distinct types with no
field overlap.

Milestone `EP-M3` documents the public surface. NumPy docstrings with
`Parameters`, `Attributes`, `Raises`, `Notes`, and prompt-form `Examples` are
added to `IPCServer`, `CallbackIPCServer`, `NamedPipeServer`,
`CallbackNamedPipeServer`, `IPCHandlers`, `RetryConfig`, `_RetryStrategy`
(including `should_retry`'s signature), and `_calculate_retry_delay`, plus
`Parameters`, `Returns`, `Raises`, and `Examples` for the retry helpers. The
three prose documents name the shared connection vocabulary, the reduced worker
vocabulary, the separate stdin event, and the current timeout boundaries,
referencing issue #409 as pending. The end state is a documented surface whose
examples run and whose `Raises` sections match the validators.

## Concrete steps

Phase 1, from the repository root:

1. Write `cmd_mox/ipc/_connection_events.py` with the shared operation,
   outcome and category aliases, a frozen report dataclass, and an emit
   function.
2. Add the shared categories to `_COUNTER_ERROR_CATEGORIES` in
   `cmd_mox/ipc/_observability.py`, removing the superseded named-pipe and Unix
   names that the shared vocabulary replaces only where no other emitter uses
   them.
3. Migrate `cmd_mox/ipc/server.py` to the shared emitter and delete the
   `# pragma: no cover` from `_IPCHandler.handle`.
4. Refactor `cmd_mox/ipc/named_pipe.py`'s `_serve_one_request`,
   `_dispatch_request`, `_deliver_reply`, `_reply_timeout_event`, and
   `_cancellation_event` so the worker emits the shared connection outcomes and
   exactly one terminal worker event.
5. Add `cmd_mox/unittests/test_ipc_connection_vocabulary.py` with a syrupy
   snapshot covering the shared outcome and category mapping for timeout, peer
   close, and dropped reply, driven by `_named_pipe_fakes` and the Unix direct
   handler doubles.
6. Update the existing tests that assert the old labels.

Run the focused suites with:

```plaintext
TMPDIR=/run/user/1000/cmox uv run --group dev -- pytest -v \
  cmd_mox/unittests/test_ipc_connection_vocabulary.py \
  cmd_mox/unittests/test_named_pipe_dispatch.py \
  cmd_mox/unittests/test_named_pipe_reply.py \
  cmd_mox/unittests/test_named_pipe_read_chunk.py \
  cmd_mox/unittests/test_named_pipe_admission.py \
  cmd_mox/unittests/test_ipc_server_connection_events.py \
  tests/test_ipc_observability_seam.py
```

Generate the snapshot with `--snapshot-update` the first time, review the
`.ambr` file by hand, then re-run without the flag.

Phase 2 continues with the `StdinCaptureEvent` addition and the shim switch.
Phase 3 writes the docstrings and the prose updates, then runs:

```plaintext
make check-fmt
make typecheck
make test
make lint
make markdownlint
make nixie
```

Each Phase 3 docstring change is checked by `make interrogate` and Ruff
`D`/`DOC` rules via `make lint`.

## Validation and acceptance

Acceptance is observable:

- `cmd_mox/unittests/test_ipc_connection_vocabulary.py` passes, and its snapshot
  shows the same outcome and category for timeout, peer close, and dropped
  reply across the Unix and named-pipe paths.
- A `counter_snapshot()` after a Unix connection timeout, peer close, and
  dropped reply retains a non-`None` `error_category` for each.
- `EventKey` remains an eight-tuple with `strategy` as its last defaulted field,
  and `IPCEvent` no longer carries `strategy`, `worker_alive`, or
  `outstanding_workers`.
- `make lint` (including both pylint tiers, Skylos, duplication, and spelling),
  `make typecheck`, `make test`, `make check-fmt`, `make markdownlint`, and
  `make nixie` all pass.

## Idempotence and recovery

Every step is additive or a mechanical rename; re-running a failed step is
safe. If the snapshot test fails after a rename, regenerate the snapshot with
`--snapshot-update` and review the diff before committing. If a gate fails,
read the captured log under `/tmp` rather than re-running the gate blindly.

## Artefacts and notes

The snapshot file is
`cmd_mox/unittests/__snapshots__/test_ipc_connection_vocabulary.ambr`. The plan
file is this document.

## Interfaces and dependencies

After `EP-M1`, `cmd_mox/ipc/_connection_events.py` exports:

```python
type ConnectionOutcome = Literal["receive_timeout", "receive_closed", "response_dropped"]
type ConnectionErrorCategory = Literal["timeout", "peer_closed", "transport_error"]
```

plus a frozen report dataclass and an `emit_connection_outcome(report)`
function that both transports call. After `EP-M2`,
`cmd_mox/ipc/_observability.py` exports `StdinCaptureEvent`,
`ObservabilityEvent`, and the closed strategy `Literal`. No new third-party
dependency is introduced.

## Verification plan

Obligation `EP-M1-O1`: both transports emit the same `ConnectionOutcome` and
`ConnectionErrorCategory` for a timeout. Method: named pytest example in
`test_ipc_connection_vocabulary.py` driving the Unix direct handler and the
named-pipe scripted fakes. Evidence: equal tuples for both transports.
Non-vacuity: the test asserts the tuple is non-empty and that each transport
path is actually exercised (the Unix double raises `TimeoutError`; the
named-pipe fake reports `WAIT_TIMEOUT`).

Obligation `EP-M1-O2`: both transports emit the same outcome and category for a
peer close. Method: named pytest example using
`FakeWinError(ERROR_BROKEN_PIPE)` and a Unix `ConnectionResetError`, plus an
empty named-pipe request. Evidence: equal tuples. Non-vacuity: the
empty-request path returns `receive_closed`, and the explicit broken-pipe path
returns `peer_closed`; the test names both.

Obligation `EP-M1-O3`: both transports emit the same outcome and category for a
dropped reply. Method: named pytest example with a Unix broken-pipe write and a
named-pipe `WriteFile` that raises `ERROR_BROKEN_PIPE` during delivery.
Evidence: equal tuples. Non-vacuity: the named-pipe monkeypatched `WriteFile`
must actually be called, asserted by call count.

Invariant `EP-M1-I1`: exactly one terminal worker event is emitted per admitted
named-pipe worker. Method: parameterized pytest over the terminal outcomes
(`completed`, `read_size_rejected`, `timeout`). Evidence: the captured worker
events filter to one. Non-vacuity: an admitted-but-crashed worker would produce
zero, and a double emission would produce two; both are rejected.

Lemma `EP-M2-L1`: `StdinCaptureEvent.key()` equals the `EventKey` the old
`IPCEvent` produced for the same stdin dimensions. Method: named pytest example
in `tests/test_ipc_observability_seam.py` comparing the stdin event's key to
the literal eight-tuple. Evidence: exact equality. Non-vacuity: a changed
strategy value changes the key, so the assertion can fail.

Axiom `EP-M3-A1`: the retry helpers' attempt counting, delay floor, and final
attempt re-raise are the behaviour described in `_retry.py`. Method: existing
`cmd_mox/unittests/test_retry_helpers.py` continues to pass unchanged, and the
new docstrings' examples are executed in the doctests the repository already
runs where present. Evidence: `make test` green and `make interrogate` at 100%.

Residual gap: the Windows transport cannot run natively on this Linux host, so
its behaviour is verified through the scriptable `pywin32` fakes, as the
existing named-pipe suites already do. That substitution is the established
verification boundary for this repository.

## Revision note

- 2026-12-14: Initial draft. Records that `TimeoutConfig` and
  `docs/ipc-timeout-migration-note.md` were removed from `main` since the issue
  was filed, and retargets Phase 3 documentation accordingly.
- 2026-12-16: Status set to `COMPLETE` in a follow-up PR after PR #531
  squash-merged to `main` as `d343760` and closed issue #417. The two remaining
  Progress items (CodeRabbit clearance and the merge) are ticked with their
  evidence, the Outcomes section records the delivery-time verification, and
  the lessons gained two entries about verifying review findings and the shared
  review allowance. No implementation changed in this follow-up; it is
  documentation only.
