# Documentation Contents

- [User's Guide](./users-guide.md): From a first test to record and replay,
  troubleshooting, and the public API reference.
- [0.3.0 Migration Guide](./v0-3-0-migration-guide.md): Upgrade a suite from
  CmdMox 0.2 to 0.3.0, including pre-release record-mode changes.
- [IPC Surface Migration Note](./ipc-surface-migration-note.md): Migrate to the
  new `cmd_mox.ipc` surface, including `RetryConfig`, callback timeouts, and
  `cmd_mox.fs_retry`.
- [Changelog](../CHANGELOG.md): Notable changes in each release.
- [Developer Guide](./developers-guide.md): Local checks and linting, the IPC
  and shim architecture, extension points, test placement, mutation workflow
  contracts, and release publishing.
- [Documentation Style Guide](./documentation-style-guide.md): Conventions for
  writing documentation in this repository.
- [Shellmock Migration Guide](./shellmock-migration-guide.md): Migrate from
  `shellmock` to CmdMox.
- [Design Doc](./python-native-command-mocking-design.md): Design rationale.
- [Cuprum Users' Guide](./cuprum-users-guide.md): Vendored upstream guide for
  the pinned Cuprum release that CmdMox uses to run real commands.
- [Cuprum 0.2.0 Migration Guide](./cuprum-v0-2-0-migration-guide.md): Vendored
  upstream guide for moving an existing Cuprum integration to that release.
- [Cuprum Adoption Assessment](./cuprum-adoption-assessment.md): How CmdMox
  classifies each command-execution site against Cuprum, and why some are
  deliberately retained.
- [Cuprum Adoption Postmortem](./postmortems/cuprum-v0-2-0-beta3-adoption.md):
  Documentation, performance, API, and engineering findings from adopting
  Cuprum v0.2.0-beta3.
- [Fake Capabilities Design](./cmd-mox-fake-capabilities-design.md):
  Durable fixture writes, stateful command helpers, and proposed scripted
  stream and process fakes.
- [RFC 001](./rfcs/rfc-0001-act-execution-environment.md): Proposed container
  execution environment and Act integration for workflow command doubles.
- [WSL Testing](./wsl-testing.md): Configure the uv cache so the quality gates
  run on WSL against Windows-mounted checkouts.
- [Roadmap](./roadmap.md): Planned features and progression.
- [ADR 001](./adrs/adr-0001-linting-architecture.md): Python linting
  architecture, including the dated addendum for the fourth Skylos tier.
- [ADR 002](./adrs/adr-0002-code-duplication-gate.md): The nose code-duplication
  gate, its scan scope, its exception contract and its provisioning.
- [ADR 003](./adrs/adr-0003-release-pipeline.md): The sdist-first release
  pipeline, Trusted Publishing and reconciliation between PyPI and GitHub
  Releases.
