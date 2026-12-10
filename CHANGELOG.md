# Changelog

## [Unreleased]

_If you are upgrading: see the
[handler environment migration note](docs/handler-environment-migration-note.md),
the
[fixture durability migration note](docs/fixture-durability-migration-note.md),
the
[recording session lifecycle migration note](docs/recording-session-lifecycle-migration-note.md),
the [command double migration note](docs/command-double-migration-note.md),
and the [v0.4.0 migration guide](docs/v-0-4-0-migration-guide.md)._

### Changed

- Diagnostics apply heuristic masking to recognized credential-bearing command
  arguments as well as sensitive environment values, and all rendered values
  use one `<redacted>` token across verifier, spy-assertion, replay, and
  `Invocation` output. Unrecognized encodings may remain visible; see the
  [sensitive-values guidance](docs/users-guide.md#sensitive-values-in-diagnostics).
  Matching, recording, and fixtures keep raw values
  ([#397](https://github.com/leynos/cmd-mox/issues/397); leynos)
- `create_shim_symlinks` is renamed to `create_shims`; the old name remains as
  a deprecated alias that emits `DeprecationWarning`. Late registration now
  reuses a healthy shim, rejects a foreign entry with `FileExistsError` instead
  of overwriting it, rejects case-variant duplicates on Windows, and rolls back
  only the name it added ([#478](https://github.com/leynos/cmd-mox/pull/478);
  leynos)
- `RecordingSession.finalize()` raises `LifecycleError` on a session that was
  never started instead of writing an empty fixture. Concurrent `finalize()`
  calls now write one fixture and return the same `FixtureFile`, and scrubbers
  run outside the session lock so a re-entrant scrubber no longer deadlocks
  ([#434](https://github.com/leynos/cmd-mox/issues/434); leynos)
- `RecordingSession` command filters match command names case-insensitively;
  `None` and an empty list still disable filtering
  ([#434](https://github.com/leynos/cmd-mox/issues/434); leynos)
- Recorded fixtures are written atomically on POSIX and, on POSIX, created
  owner-only (`0o600`) whatever the process umask allows. A save that fails
  before the rename leaves the previous fixture intact; an ordinary exception
  after the rename reports `target_replaced` without rollback, while an
  interrupt such as `KeyboardInterrupt` propagates unchanged. Fixture bytes now
  use LF on Windows ([#331](https://github.com/leynos/cmd-mox/pull/331); leynos)
- **Breaking:** handlers no longer observe `.with_env()` overrides in
  `os.environ`; read them from `Invocation.env`. CmdMox stops mutating the test
  process's environment while a handler runs, removing a race between
  concurrent IPC worker threads
  ([#394](https://github.com/leynos/cmd-mox/issues/394); leynos)
- `temporary_env()` restores only the keys in its mapping, including after a
  partial update fails. Unrelated environment changes made inside the context
  now survive ([#394](https://github.com/leynos/cmd-mox/issues/394); leynos)
- **Breaking:** record only allowlisted and `.with_env()` keys for commands
  without a known prefix, instead of the whole environment
  ([#368](https://github.com/leynos/cmd-mox/issues/368); leynos)
- Record `.with_env()` keys for known-prefix commands, so passthrough
  recordings keep requested values that the earlier sensitive-name filter
  dropped ([#368](https://github.com/leynos/cmd-mox/issues/368); leynos)
- **Breaking:** `CommandDouble` is a plain class: the typing-only `__getattr__`
  proxy is gone, so a misspelt attribute such as `assert_caled()` raises
  `AttributeError`, the class's `__slots__` take effect, and instances no
  longer support weak references (`weakref.ref()` raises `TypeError`). Spy
  assertions called on a stub or mock now raise `TypeError` rather than
  `AssertionError`, and `with_stdin()` accepts a `Callable[[str], object]`
  predicate whose result is coerced with `bool`
  ([#396](https://github.com/leynos/cmd-mox/issues/396); leynos)

### Added

- Add `shimgen.ensure_shim()` as the single owner of platform-specific shim
  path, health, and collision policy, `shimgen.inspect_shim()` as its read-only
  classification query, and `shimgen.ShimInspectionError` for launchers that
  cannot be read ([#478](https://github.com/leynos/cmd-mox/pull/478); leynos)
- Add `explicit_keys` to `RecordingSession.record()` for request-scoped
  environment keys ([#368](https://github.com/leynos/cmd-mox/issues/368);
  leynos)

### Fixed

- `retry_unlink()` and `robust_rmtree()` remove a dangling symlink instead of
  treating it as already absent, and `robust_rmtree()` clears the Windows
  read-only attribute only for entries whose removal failed
  ([#423](https://github.com/leynos/cmd-mox/issues/423); leynos)

[Unreleased]: https://github.com/leynos/cmd-mox/compare/v0.2.0...HEAD
