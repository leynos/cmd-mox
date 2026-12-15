# Changelog

## [Unreleased]

### Changed

- Rename `InvocationMatcher`'s `strict` keyword to `strict_matching`, so one
  name spans `ReplaySession`, the matcher, and the internal wiring; `strict`
  stays as a deprecated alias that emits a `DeprecationWarning`. Supplying both
  names, or neither, raises `TypeError`; the keyword was required before, so it
  stays required. The fluent `CommandDouble.replay(strict=...)` keyword keeps
  its documented spelling ([#431]).

### Removed

- **Breaking:** remove `StubCommand`, `MockCommand`, and `SpyCommand` from both
  `cmd_mox` and `cmd_mox.test_doubles`, with no aliases or warning shims. A
  double is always a `CommandDouble`; compare `double.kind` with `DoubleKind`,
  or read the `mox.stubs`, `mox.mocks`, and `mox.spies` mappings ([#404]).
- Remove the unused `ResponseStrategy`, `apply_expectation_env`, and
  `select_response_strategy` re-exports from `cmd_mox.response_strategy`;
  import them from `cmd_mox.response_policy` ([#404]).

## [0.3.0-beta1] - 2026-12-11

_If you are upgrading: please see the
[0.3.0 migration guide](docs/v0-3-0-migration-guide.md)._

<!-- markdownlint-disable-next-line MD024 -->
### Changed

- **Breaking:** require Python 3.12 or newer ([#149])
- **Breaking:** raise `ExpectationConfigurationError` when a double's argument
  expectation is set twice, or `with_args()` and `with_matching_args()` are
  mixed, instead of silently replacing or combining them ([#260])
- **Breaking:** treat a string in `with_matching_args()` as an exact-match
  literal, and reject any other non-callable matcher when the expectation is
  configured ([#455])
- **Breaking:** validate `times()` and `times_called()` counts when configured,
  rejecting booleans, non-integers, and negative values ([#452])
- **Breaking:** verify an explicit `times()` or `times_called()` count on a
  spy, including `times(0)`; spies without a count stay observational ([#444])
- **Breaking:** make `double.expectation.in_order()` and `any_order()` take
  effect, with ordering driven by double creation order ([#509])
- **Breaking:** make `CommandDouble` a plain slotted class: misspelt attributes
  raise `AttributeError`, spy assertions on stubs and mocks raise `TypeError`,
  and doubles no longer support weak references ([#507])
- **Breaking:** pass `.with_env()` values to handlers only through
  `Invocation.env`, without writing them into the test process's `os.environ`
  ([#456])
- **Breaking:** bound shim stdin capture with `CMOX_IPC_TIMEOUT` on every
  platform, so an unclosed input pipe fails with a diagnostic instead of
  hanging ([#344])
- **Breaking:** spend one `CMOX_IPC_TIMEOUT` budget per shim on every platform,
  and one budget per server connection for both the request and the reply
  ([#480])
- **Breaking:** limit both IPC transports to 8 MiB messages and 64 concurrent
  clients ([#229], [#479])
- **Breaking:** report a failing `passthrough_handler`'s own exception instead
  of wrapping it in `RuntimeError` ([#477])
- **Breaking:** mask sensitive environment values and credential-bearing
  command arguments in every diagnostic with one `<redacted>` token ([#361],
  [#506])
- **Breaking:** make late shim registration reuse healthy shims and raise
  `FileExistsError` for a foreign entry instead of overwriting it ([#478])
- Rename `create_shim_symlinks` to `create_shims`, keeping the old name as a
  deprecated alias ([#478])
- Deprecate `CMD_MOX_PLATFORM_OVERRIDE` and the platform helpers' `platform`
  argument, which only ever affected support classification ([#461])
- Restore only the keys a `temporary_env()` context set, so unrelated
  environment changes made inside it survive ([#456])
- Keep verification complete when `max_journal_entries` evicts entries from the
  diagnostic journal ([#453])
- Make `replay()` a no-op when the controller is already replaying ([#150])
- Explain the plugin's lifecycle switches and their precedence in
  `LifecycleError` messages ([#260])
- Publish the source distribution alongside the wheel, and attach both with
  their provenance bundle to GitHub Releases ([#340])
- Rename the usage guide to the user's guide, rework it from first test to
  expert use, and execute every published example in the test suite ([#392])

### Added

- Add record mode: `CommandDouble.record()` and `RecordingSession` save
  passthrough calls to JSON fixtures, with environment filtering and scrubbers
  ([#156], [#159])
- Add replay: `CommandDouble.replay()` and `ReplaySession` answer calls from
  fixtures with strict or fuzzy best-fit matching ([#161], [#162], [#163],
  [#164])
- Fail verification when a replayed fixture has unused recordings ([#165])
- Version fixture schemas as `MAJOR.MINOR.PATCH`, validating every field
  strictly and migrating older fixtures on load ([#157], [#341], [#457], [#483])
- Record only allowlisted and `.with_env()` variables for commands without a
  known prefix, and an exact list of Go variables for `go` ([#445], [#454])
- Measure each recording's wall-clock `duration_ms` ([#473])
- Save fixtures atomically and owner-only on POSIX, as UTF-8 with LF line
  endings on every platform ([#330], [#331], [#481])
- Make `RecordingSession` safe to share between threads, with case-insensitive
  `command_filter` matching and an `explicit_keys` argument to `record()`
  ([#445], [#481])
- Add fail-fast mode, which rejects a mismatched mock call at call time
  through `CmdMox(fail_fast=True)` or the plugin's `fail_fast` switches ([#459])
- Add strict `cmd_mox.ipc.wire` decoders that raise `WireFormatError` for a
  malformed payload ([#460])
- Add `shimgen.ensure_shim()`, `shimgen.inspect_shim()`, and
  `shimgen.ShimInspectionError` for shim creation policy ([#478])
- Export `ExpectationConfigurationError` and add the
  `CmdMox(lifecycle_hint=...)` option ([#260])
- Emit bounded, structured IPC observability events with correlation
  identifiers ([#229])
- Add a 0.3.0 migration guide and this changelog ([#392])

<!-- markdownlint-disable-next-line MD024 -->
### Removed

- **Breaking:** remove the `to_dict()` and `from_payload()` methods from
  `Invocation`, `Response`, `PassthroughRequest`, and `PassthroughResult` in
  favour of functions in `cmd_mox.ipc.wire` ([#349])
- **Breaking:** remove `request_from_payload` and the
  `json_utils.validate_invocation_payload` and `validate_passthrough_payload`
  helpers in favour of the `decode_*` functions ([#460])
- **Breaking:** move `RobustRmtreeError` from `cmd_mox.environment` to
  `cmd_mox.fs_retry` ([#138])
- **Breaking:** move `SENSITIVE_ENV_KEY_TOKENS` from `cmd_mox.expectations` to
  `cmd_mox.domain` ([#260])

### Fixed

- Stop installing the repository's `tests`, `scripts`, and `examples`
  directories as top-level packages alongside `cmd_mox` ([#392])
- Preserve `KeyboardInterrupt` and `SystemExit` raised during a test while the
  fixture tears down ([#324])
- Keep unresolvable `sys.path` entries during shim bootstrap instead of
  aborting start-up ([#348])
- Stop the Unix IPC server raising when a client disconnects mid-reply, and
  stop answering zero-byte readiness probes ([#259])
- Bound the shim's wait when the server rejects a payload ([#258])
- Remove dangling symbolic links in `retry_unlink()` and `robust_rmtree()`, and
  clear the Windows read-only attribute only on entries that failed ([#484])
- Refuse to finalize a `RecordingSession` that was never started, instead of
  writing an empty fixture over an existing one ([#481])

## [0.2.0] - 2025-11-27

<!-- markdownlint-disable-next-line MD024 -->
### Added

- Support Windows: generate `.cmd` shim launchers and talk to the test process
  over named pipes ([#116], [#127], [#129])

<!-- markdownlint-disable-next-line MD024 -->
### Fixed

- Report a descriptive error when replay starts without its shim directory or
  socket path ([#119])

## [0.1.0] - 2025-10-19

_Initial release._

[Unreleased]: https://github.com/leynos/cmd-mox/compare/v0.3.0-beta1...HEAD
[0.3.0-beta1]: https://github.com/leynos/cmd-mox/compare/v0.2.0...v0.3.0-beta1
[0.2.0]: https://github.com/leynos/cmd-mox/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/leynos/cmd-mox/releases/tag/v0.1.0
[#116]: https://github.com/leynos/cmd-mox/pull/116
[#119]: https://github.com/leynos/cmd-mox/pull/119
[#127]: https://github.com/leynos/cmd-mox/pull/127
[#129]: https://github.com/leynos/cmd-mox/pull/129
[#138]: https://github.com/leynos/cmd-mox/pull/138
[#149]: https://github.com/leynos/cmd-mox/pull/149
[#150]: https://github.com/leynos/cmd-mox/pull/150
[#156]: https://github.com/leynos/cmd-mox/pull/156
[#157]: https://github.com/leynos/cmd-mox/pull/157
[#159]: https://github.com/leynos/cmd-mox/pull/159
[#161]: https://github.com/leynos/cmd-mox/pull/161
[#162]: https://github.com/leynos/cmd-mox/pull/162
[#163]: https://github.com/leynos/cmd-mox/pull/163
[#164]: https://github.com/leynos/cmd-mox/pull/164
[#165]: https://github.com/leynos/cmd-mox/pull/165
[#229]: https://github.com/leynos/cmd-mox/pull/229
[#258]: https://github.com/leynos/cmd-mox/pull/258
[#259]: https://github.com/leynos/cmd-mox/pull/259
[#260]: https://github.com/leynos/cmd-mox/pull/260
[#324]: https://github.com/leynos/cmd-mox/pull/324
[#330]: https://github.com/leynos/cmd-mox/pull/330
[#331]: https://github.com/leynos/cmd-mox/pull/331
[#340]: https://github.com/leynos/cmd-mox/pull/340
[#341]: https://github.com/leynos/cmd-mox/pull/341
[#344]: https://github.com/leynos/cmd-mox/pull/344
[#348]: https://github.com/leynos/cmd-mox/pull/348
[#349]: https://github.com/leynos/cmd-mox/pull/349
[#361]: https://github.com/leynos/cmd-mox/pull/361
[#392]: https://github.com/leynos/cmd-mox/pull/392
[#404]: https://github.com/leynos/cmd-mox/issues/404
[#431]: https://github.com/leynos/cmd-mox/issues/431
[#444]: https://github.com/leynos/cmd-mox/pull/444
[#445]: https://github.com/leynos/cmd-mox/pull/445
[#452]: https://github.com/leynos/cmd-mox/pull/452
[#453]: https://github.com/leynos/cmd-mox/pull/453
[#454]: https://github.com/leynos/cmd-mox/pull/454
[#455]: https://github.com/leynos/cmd-mox/pull/455
[#456]: https://github.com/leynos/cmd-mox/pull/456
[#457]: https://github.com/leynos/cmd-mox/pull/457
[#459]: https://github.com/leynos/cmd-mox/pull/459
[#460]: https://github.com/leynos/cmd-mox/pull/460
[#461]: https://github.com/leynos/cmd-mox/pull/461
[#473]: https://github.com/leynos/cmd-mox/pull/473
[#477]: https://github.com/leynos/cmd-mox/pull/477
[#478]: https://github.com/leynos/cmd-mox/pull/478
[#479]: https://github.com/leynos/cmd-mox/pull/479
[#480]: https://github.com/leynos/cmd-mox/pull/480
[#481]: https://github.com/leynos/cmd-mox/pull/481
[#483]: https://github.com/leynos/cmd-mox/pull/483
[#484]: https://github.com/leynos/cmd-mox/pull/484
[#506]: https://github.com/leynos/cmd-mox/pull/506
[#507]: https://github.com/leynos/cmd-mox/pull/507
[#509]: https://github.com/leynos/cmd-mox/pull/509
