# Expectation ordering migration note

This note helps projects prepare for the next minor release, which makes the
expectation's `ordered` flag authoritative. It does not assume a release
number. For the complete behaviour, see the
[usage guide](usage-guide.md#spies-and-passthrough-mode) and the
[fluent API reference](usage-guide.md#fluent-api-reference).

## Direct expectation toggles now take effect

Earlier releases ignored `double.expectation.in_order()` and
`double.expectation.any_order()` during verification. Ordering came from a
private controller list maintained by the double-level methods. The new release
reads `Expectation.ordered` directly, so both forms set the same flag.

Audit tests that call these methods directly. A test that relied on the flags
doing nothing can now fail in either direction:

- A call that was previously unordered may now be out of sequence and raise
  `UnexpectedCommandError`.
- An expectation marked `any_order()` directly now leaves the ordered sequence,
  so the order check no longer includes it.

If the test intends the sequence, make the exercised calls follow the creation
order of the doubles. If it does not, remove the direct toggle or use
`.any_order()` on the double to keep the expectation out of the sequence.

## Creation order and bounded journals

Verification uses double creation order, not the order in which `in_order()`
was called. Repeated toggles keep the double's creation position, and an ordered
`times(n)` expectation expands into `n` consecutive slots.

A bounded controller (`max_journal_entries` set to a finite value) discards
unordered stub calls. `double.in_order()` therefore raises
`ExpectationConfigurationError` if that command's calls were already discarded:
register ordering before the first call, or construct the controller with
`max_journal_entries=None`. Direct `double.expectation.in_order()` sets the
flag and defers the same check to verification.

## Replay recording

Replay matches follow the same per-double recording rule as other dispatch
paths: mocks and spies append the invocation to `invocations`, while stubs do
not. A strict replay mismatch raises before recording, so it leaves no history.
