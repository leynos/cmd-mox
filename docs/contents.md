# Documentation Contents

- [User Guide](./users-guide.md): User-facing workflows and shim timeout
  behaviour.
- [Usage Guide](./usage-guide.md): Mocking, stubbing, and spying on commands.
- [Developer Guide](./developers-guide.md): Local checks and linting policy.
- [Argument Matcher Migration Note](./with-matching-args-migration-note.md):
  Prepare for literal string matching and configuration-time rejection of
  invalid matchers in the next minor release.
- [IPC Timeout Migration Note](./ipc-timeout-migration-note.md): Prepare for
  bounded shim stdin and IPC waits in the next minor release.
- [IPC Payload Migration Note](./ipc-payload-migration-note.md): Replace
  removed payload conversion methods before upgrading.
- [Passthrough Handler Error Migration Note](./passthrough-handler-error-migration-note.md):
  Stop matching the wrapped passthrough error and read the real exception class
  from dispatch records.
- [Expectation Count Migration Note](./expectation-count-migration-note.md):
  Replace invalid `times()` counts and update explicitly counted spies.
- [Command Double Migration Note](./command-double-migration-note.md): Prepare
  for plain slotted doubles, `TypeError` for spy-assertion misuse, and the loss
  of weak-reference support.
- [Expectation Ordering Migration Note](./expectation-ordering-migration-note.md):
  Prepare for direct expectation ordering toggles taking effect.
- [Fixture Schema Migration Note](./fixture-schema-migration-note.md): Prepare
  for three-component recording fixture versions.
- [Fixture Durability Migration Note](./fixture-durability-migration-note.md):
  Prepare for atomic saves, owner-only fixtures, and LF bytes on Windows.
- [Go Environment Migration Note](./go-env-migration-note.md): Prepare for
  exact-name filtering of Go variables in new recordings.
- [Recording Duration Migration Note](./recording-duration-migration-note.md):
  Prepare for measured `duration_ms` values in new recordings.
- [Recording Session Lifecycle Migration Note](
  ./recording-session-lifecycle-migration-note.md): Prepare for strict
  finalization and case-insensitive command filters in concurrent recording
  sessions.
- [Handler Environment Migration Note](./handler-environment-migration-note.md):
  Read `with_env()` overrides from `Invocation.env` and expect touched-key
  restoration from `temporary_env()`.
- [v0.4.0 Migration Guide](./v-0-4-0-migration-guide.md): Prepare for
  restricted environment capture in recordings and `.with_env()` capture for
  known-prefix commands.
- [Shellmock Migration Guide](./shellmock-migration-guide.md): Migrate from
  `shellmock` to CmdMox.
- [Design Doc](./python-native-command-mocking-design.md): Design rationale.
- [Fake Capabilities Design](./cmd-mox-fake-capabilities-design.md):
  Durable fixture writes and reusable helpers for stateful command fakes.
- [RFC 001](./rfcs/rfc-0001-act-execution-environment.md): Proposed container
  execution environment and Act integration for workflow command doubles.
- [Roadmap](./roadmap.md): Planned features and progression.
- [ADR 001](./adrs/adr-0001-linting-architecture.md): Python linting
  architecture, including the dated addendum for the fourth Skylos tier.
- [ADR 002](./adrs/adr-0002-code-duplication-gate.md): The nose code-duplication
  gate, its scan scope, its exception contract and its provisioning.
- [ADR 003](./adrs/adr-0003-release-pipeline.md): The sdist-first release
  pipeline, Trusted Publishing and reconciliation between PyPI and GitHub
  Releases.
