# Route the named-pipe client and server through one Win32 backend and cancellation model

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: IN PROGRESS (PR #533, ready, CI green, merging)

Branch:
`issue-411-route-the-named-pipe-client-and-server-through-one-win32-backend-and-cancellation-model`

Issue: [#411](https://github.com/leynos/cmd-mox/issues/411)

Lody session:
<https://lody.ai/leynos/sessions/5d252c3d-a106-493c-8391-205334b5ef14>

Roadmap item: none.

## Purpose / big picture

The Windows named-pipe transport had two concurrency designs. The server read
and cancelled through an injected `NamedPipeBackend` port using overlapped I/O
and `WaitForMultipleObjects`. The client bypassed that port, calling `pywin32`
module globals and cancelling a blocked `ReadFile` with a thread per operation
plus `CancelSynchronousIo`, an outcome dict, and a sentinel. The port also
leaked the `win32file` and `pywintypes` module views, so the server's reply
write bypassed it too. The result was two cancellation models and two families
of test fakes.

After this change both endpoints run every overlapped operation through one
helper, `cmd_mox/ipc/_overlapped_io.py`, over one `NamedPipeBackend` port with
no raw module views. The client issues, waits, cancels, and drains on its own
thread, so no worker can linger holding the handle. The drain polls for a short
grace, so a cooperative cancellation reports the timeout promptly; a driver
that ignores the cancellation delays the report until the operation settles,
because the buffer must outlive it. Server reply delivery shares the
per-connection deadline with the request read, and the shutdown event ends the
wait, so a peer that stops reading cannot pin a worker past the deadline — the
deadline or the shutdown event ends the I/O wait, after which the worker
cancels and drains the pending operation (the drain is unbounded, as for the
client) and only then releases its slot.

## Constraints

- Preserve the public `cmd_mox.ipc` surface and the `NamedPipeBackend` port
  methods the server already relied on.
- Keep the client retry policy, observability events, and per-phase deadlines.
- Keep `read_pipe_message`'s bounds, error semantics, and `PipeReadOptions`
  positional contract.
- Remove `Win32FileProtocol` and `PyWinTypesProtocol`; keep
  `PyWinErrorProtocol`.
- Keep every `pywin32` import behind the existing single platform guard in
  `cmd_mox/ipc/windows.py`.
- Windows-only integration tests stay gated and runnable under
  `make windows-smoke`.

## Tolerances

- Windows-only code paths cannot be executed on the POSIX development host;
  their behaviour is pinned by fake-backend unit tests and the Windows-gated
  integration tests, run in CI.
- The full gate suite must be green before each push that runs CI.

## Risks

- Removing the client's `CancelSynchronousIo` path replaces a fixed
  cancellation grace with an unbounded drain: the timeout is still reported
  only after the cancelled operation settles, just without a separate worker to
  join. The client docstrings and the migration note say the report follows the
  drain; the drain polls briefly then blocks until the kernel settles the
  operation, so the report can trail the deadline.
- ~~A separate reply budget changes the earlier "one shared deadline"
  contract.~~ **Superseded by the merge with #417**: the branch now keeps the
  shared per-connection deadline, so reply delivery draws on the same budget as
  the request read.

## Progress

- [x] (2026-12-14) Created branch, set session title, linked the session on the
      issue.
- [x] Added `cmd_mox/ipc/_overlapped_io.py` with `PipeIoSession`,
      `run_overlapped`, `read_overlapped_chunk`, `write_overlapped_message`,
      `OverlappedCancelled`, and `PipeWriteError`.
- [x] Added `open_pipe` and `wait_named_pipe` to `NamedPipeBackend`; removed
      the `win32file`/`pywintypes` views and the unused `win32api` binding.
- [x] Rewrote `read_pipe_message` to take an injected chunk reader and error
      type; deleted `write_pipe_payload` and the synchronous `_read_pipe_chunk`.
- [x] Moved the server read and reply onto the shared helper; added
      `REPLY_TIMEOUT_SECONDS`, `ReplyTimeoutError`, and the `ReplyTimeout`
      worker-event category.
- [x] Moved the client onto the backend and shared helper; deleted
      `_run_blocking_io`, `_validate_initial_deadline`,
      `_join_with_timeout_and_cancel`, `_extract_outcome`, `_SENTINEL`, and the
      `_bounded_thread` use in `client.py`.
- [x] Rewrote the client and named-pipe tests against `FakeNamedPipeBackend`;
      removed the obsolete blocking/join test modules.
- [x] Updated the developer guide, design document, and migration note.
- [x] PR #533 opened as draft; session linked on the issue.
- [x] Fixed two real Windows defects CI surfaced: the `PipeIoSession` wait
      seam received a pre-built handle list while the server's wrapper wrapped
      it again (nested list), and `win32file.CancelIoEx` does not exist in
      pywin32 (only `CancelIo`), a latent bug the client migration promoted to
      a hard failure by cancelling on the calling thread. The wait seam is now
      list-taking end to end, and `cancel_io` falls back to `CancelIo`.
- [x] CI green on the fix commit (Linux QA, Windows smoke, build-dist,
      CodeScene, Gecko).
- [x] CodeRabbit review: 10 findings, all addressed — the write-phase
      cancellation now translates to `TimeoutError` (with a write-stall test),
      the dead `PipeReadOptions.read_chunk` field is removed, the reply and
      dispatch test scaffolding/wording is corrected, two assertions gained
      diagnostic messages, the non-reading-peer test keeps the peer connected
      through `stop()`, the slow-read test advances the clock inside the read,
      and the timeout documentation states the drain is unbounded.
- [x] CodeRabbit round 2 (14 findings): preserved the operation error when
      the event/handle close also fails, documented the separate reply budget
      and the unbounded drain, made the stalled-phase client tests
      deterministic, delivered oversized undecodable replies through
      continuation reads, and added diagnostic assertion messages.
- [x] CodeRabbit round 3 (4 findings): `_reply_timeout_event` classifies by the
      cause recorded on `ReplyTimeoutError` so a `stop()` during the drain no
      longer relabels an expired deadline; qualified the worker-release
      guarantee in the purpose section; strengthened the non-reading-peer test
      with an idempotent-second-stop release check.
- [x] CodeRabbit round 4 (3 findings): restored a test assertion that each
      I/O phase receives the supplied deadline, corrected the developer-guide
      shutdown wording to "bounded by `self.timeout`", and documented why the
      non-reading-peer test releases the peer only after the drain (holding it
      open while asserting worker exit would deadlock).
- [x] PR marked ready (head `ae60279`), CI green.
- [x] CodeRabbit round 5: caught a real gap — a short reply write raised
      `PipeWriteError`, which escaped the worker's except chain leaving an
      `admitted` event with no terminal event; now reported as a `PipeError`
      completion. Removed a dead `getattr` fallback in `open_pipe`, corrected
      `ReplyTimeout` -> `ReplyTimeoutError` in the docs, added a Windows
      timeout-behaviour section to the migration note, and lengthened the raw
      peer's hold so it cannot close on a wait timeout.
- [x] CodeRabbit round 6: `run_overlapped` now re-checks the budget only for
      a synchronous completion, since an awaited one was already validated
      in-budget by the wait; added a short-write `PipeError` completion test and
      corrected the adapter wording to distinguish single-forward methods from
      the composite open operations.
- [x] Rebased the branch onto a moved `main`, which had landed #417's
      transport-neutral connection-event vocabulary (`_connection_events.py`,
      `_named_pipe_serving.py`). Reconciled by adopting main's connection model
      (a reply timeout is a `response_dropped` connection outcome, not a
      separate worker category) while keeping this branch's `_overlapped_io`
      unification: `_read_chunk` translates `OverlappedCancelled` back to
      `PipeReadCancelled` for the serving layer, and `_deliver_reply` uses the
      shared connection deadline. Dropped the now-redundant
      `REPLY_TIMEOUT_SECONDS`/`ReplyTimeout` category. Full suite green (3474
      passed).
- [x] CodeRabbit on the merged commit found a major issue: with the client now
      cancelling on its own thread, an operation that a driver refuses to
      cancel could block the unbounded `get_overlapped_result(wait=True)` drain,
      delaying the timeout report and the handle close indefinitely. The drain
      is now `cancel_io` then a short `poll_overlapped_result` grace
      (`GetOverlappedResult` with the wait flag clear, reporting
      `ERROR_IO_INCOMPLETE` while pending). If the grace expires still pending,
      the drain blocks in `get_overlapped_result` rather than freeing the
      buffer under the kernel, so a cooperative cancellation reports promptly
      and an uncooperative one delays the report until the operation settles.
- [x] CI green on the merged, bounded-drain branch (Linux QA, Windows smoke,
      build-dist, CodeScene, Gecko). A transient `pygments` registry download
      and a mdtablefix drift on the developer guide were the only failures;
      both are environmental/formatting, now resolved.
- [x] CodeRabbit then found that a drain which gave up at its grace could
      free the OVERLAPPED/buffer while Windows still referenced them. The drain
      now polls for the grace (prompt timeout for a cooperative cancellation)
      then blocks in `get_overlapped_result` so the buffer is freed only after
      terminal completion; added a fallback test and corrected the docs that
      still said the drain was unbounded or gave up.
- [x] CodeRabbit then caught a real data-loss edge: a synchronous `ReadFile`
      returning `ERROR_MORE_DATA` lost its continuation status because
      `run_overlapped` took the count from `get_overlapped_result`, which
      cannot replay that status, so the reader stopped at a full buffer.
      `run_overlapped` now returns `(status, transferred)`. The remaining
      "drain can block" and "Ctrl+C during drain" notes describe the same
      inherent trade: a cancelled operation's buffer must outlive it, so a
      driver that refuses to cancel delays the report; the code prefers memory
      safety over a prompt report there.
- [ ] Final CodeRabbit review round, merge.

## Surprises & discoveries

- The stray `/tmp/pyproject.toml` from another project on this host injects a
  `descriptor_guard` plugin that breaks the documentation-example tests and the
  plugin-help test when `TMPDIR` resolves under `/tmp`. Running the gates with
  `TMPDIR` outside `/tmp` and `NO_COLOR=1` avoids it; this is environmental and
  unrelated to the change.
- CI's Windows smoke run surfaced two defects the POSIX host cannot see. The
  first: the shared helper built the handle list `[event, stop]` and passed it
  to the injected wait, but the server's `_wait_for_overlapped` still took a
  single event and wrapped it again, so `WaitForMultipleObjects` got a nested
  list. The second: pywin32's `win32file` exposes `CancelIo`, not `CancelIoEx`,
  a latent bug that only warned while cancellation ran on a daemon thread but
  became fatal once the client cancels on its own thread. Both are fixed here.

## Decision log

- Bundled the per-operation collaborators (`backend`, `stop`, `wait`, `clock`)
  into `PipeIoSession` and the in-flight handles into `_InFlight` to satisfy
  the four-argument source ceiling without suppressing it.
- Kept `ReplyTimeoutError` distinct from the shared `TimeoutError` so the reply
  phase is reported under its own `ReplyTimeout` worker category.

## Outcomes & retrospective

The change unifies both named-pipe endpoints on one backend port and one
overlapped-I/O helper. CI's Windows smoke run proved the value of the shared
model immediately: it caught two defects the POSIX host cannot see (a nested
handle list at the wait seam, and a missing `CancelIoEx` in pywin32), both now
fixed and covered. The CodeRabbit rounds converged from fourteen findings to
four and then to refinement-only, each round surfacing a smaller, more local
concern.

Lessons:

- A Windows-only transport must be validated by the Windows CI job, not only by
  fake-backed unit tests; the fake modelled the handle list wrongly until the
  real `WaitForMultipleObjects` rejected it.
- The pre-existing `CancelIoEx` bug was masked because cancellation ran on a
  daemon thread; moving it to the calling thread made a latent bug fatal. That
  is the kind of change a "one cancellation model" refactor must anticipate.

## Conformance basis

The change is conformant when `make check-fmt`, `make lint` (including Skylos
and the duplication gate), `make typecheck`, and `make test` all pass, and the
Windows-only tests are present and gated.

## Verification plan

1. `make check-fmt`, `make lint`, `make typecheck`, `make test` on the POSIX
   host, with `TMPDIR` outside `/tmp`.
2. `make windows-smoke` and `make windows` in CI for the Windows-gated tests.
3. CodeRabbit review cleared before marking the PR ready.
