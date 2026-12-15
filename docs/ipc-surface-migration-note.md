# IPC surface migration: cmd_mox.ipc

<!-- The documentation style guide's migration skeleton repeats "Before" and
"After" headings in every numbered task section, so MD024 is disabled here. -->
<!-- markdownlint-disable MD024 -->

## Who should read this

Read this note when you import from `cmd_mox.ipc`, configure `RetryConfig`,
construct `CallbackIPCServer` or `CallbackNamedPipeServer`, or use
`cmd_mox.fs_retry` directly. It covers the IPC surface changes for 0.3.0-beta2.
The beta 1 compatibility shims are removed directly, without a deprecation
window. Most test suites are unaffected: the supported record, replay, and
controller API does not change.

## Impact at a glance

| Priority           | Area                            | What to do                                                                                                                             |
| ------------------ | ------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| Required if called | `cmd_mox.ipc.models`            | Import the four classes from `cmd_mox.ipc`; the module is removed.                                                                     |
| Required if called | `RetryConfig(retries=...)`      | Pass `attempts=`; the `retries` keyword and property are removed.                                                                      |
| Required if called | `RetryConfig.validate()`        | Stop calling it; construction validates, and the client checks the timeout once per request.                                           |
| Required if called | Retry helpers and constants     | Stop importing `retry_with_backoff`, `RetryStrategy`, `calculate_retry_delay`, or the `DEFAULT_CONNECT_*` and `MIN_RETRY_SLEEP` names. |
| Required if called | `TimeoutConfig` and `timeouts=` | Pass `timeout=` and `accept_timeout=` keyword arguments to every server constructor.                                                   |
| Required if called | `cmd_mox.fs_retry.RetryConfig`  | Rename it to `RemovalRetryPolicy`; no compatibility alias remains.                                                                     |
| Required if called | `cmd_mox.ipc.random`            | Import the standard-library `random` module directly when you need it.                                                                 |
| Review if enabled  | Frozen `RetryConfig`            | Stop mutating a configuration after construction; assignment now raises `FrozenInstanceError`.                                         |
| Review if enabled  | `PipeReadResult`                | Rename any use to `_PipeReadResult`; the type was never exported and is now private.                                                   |

_Table 1: Obligations when adopting the new IPC surface._

## 1. Import domain values from cmd_mox.ipc

### Before

```python
from cmd_mox.ipc.models import Invocation, Response
```

### After

```python
from cmd_mox.ipc import Invocation, Response
```

The compatibility module is removed: importing `cmd_mox.ipc.models` raises
`ModuleNotFoundError`.

## 2. Rename RetryConfig's retries keyword to attempts

### Before

```python
from cmd_mox.ipc import RetryConfig

config = RetryConfig(retries=4, backoff=0.1)
assert config.retries == 4
```

### After

```python
from cmd_mox.ipc import RetryConfig

config = RetryConfig(attempts=4, backoff=0.1)
assert config.attempts == 4
```

`attempts` keeps the old meaning: the total number of calls, not the number of
retries after the first failure. Positional construction is unchanged:
`RetryConfig(4, 0.1, 0.2)`. The removed keyword is rejected with `TypeError`,
and reading `.retries` raises `AttributeError`. The configuration is frozen, so
build a new value instead of assigning to a field.

## 3. Configure callback servers with scalar timeouts

### Before

```python
from cmd_mox.ipc import CallbackIPCServer, TimeoutConfig

server = CallbackIPCServer(
    path,
    handler,
    passthrough_handler,
    timeouts=TimeoutConfig(timeout=10.0, accept_timeout=1.0),
)
```

### After

```python
from cmd_mox.ipc import CallbackIPCServer

server = CallbackIPCServer(
    path,
    handler,
    passthrough_handler,
    timeout=10.0,
    accept_timeout=1.0,
)
```

`IPCServer`, `NamedPipeServer`, and their callback variants now all accept the
same `timeout` and `accept_timeout` keywords, so one spelling covers every
transport. Validation happens once in the base server.

## 4. Rename the filesystem removal policy

### Before

```python
from cmd_mox.fs_retry import RetryConfig

removal = RetryConfig(max_attempts=3, retry_delay=0.5)
```

### After

```python
from cmd_mox.fs_retry import RemovalRetryPolicy

removal = RemovalRetryPolicy(max_attempts=3, retry_delay=0.5)
```

The policy had no relation to the IPC connection policy beyond its name.

## 5. Stop using the private retry helpers

### Before

```python
from cmd_mox.ipc import retry_with_backoff
```

### After

```python
from cmd_mox.ipc import RetryConfig, invoke_server

response = invoke_server(
    invocation,
    timeout=5.0,
    retry_config=RetryConfig(attempts=3),
)
```

The retry loop is an implementation detail of the client.

## What does not need to change

- `cmd_mox.ipc` still exports `CallbackIPCServer`, `CallbackNamedPipeServer`,
  `IPCHandlers`, `IPCServer`, `Invocation`, `KIND_INVOCATION`,
  `KIND_PASSTHROUGH_RESULT`, `MESSAGE_KINDS`, `NamedPipeServer`,
  `PassthroughRequest`, `PassthroughResult`, `Response`, `RetryConfig`,
  `invoke_server`, and `report_passthrough_result`.
- Retry defaults are unchanged: three attempts, a 0.05-second base backoff, and
  0.2 jitter.
- `PyWinErrorProtocol` keeps its public name and meaning. `Win32FileProtocol`
  and `PyWinTypesProtocol` are removed along with the raw pywin32 module views
  on `NamedPipeBackend`; callers that used them must go through the port's own
  methods (`read_file`, `write_file`, `open_pipe`, and so on) instead.
- The private deadline module is now `cmd_mox.ipc.deadline`; the functions it
  exposes keep their names and behaviour.
- Message kinds, wire payloads, server behaviour, and the record, replay, and
  controller APIs are unchanged.

## Windows timeout behaviour

The Windows named-pipe client no longer runs each I/O phase on a helper thread
with `CancelSynchronousIo` and a fixed one-second cancellation grace. It now
issues, waits, cancels, and drains the overlapped operation on the calling
thread, through `cmd_mox/ipc/_overlapped_io.py`. A timeout is therefore
reported once the cancelled operation drains, rather than at the deadline plus
the grace: the drain itself waits (unbounded) for the kernel to settle the
operation, so a slow completion can still push the report past the deadline.
The error type is unchanged: `invoke_server` and `report_passthrough_result`
still raise `TimeoutError` on expiry, and the reply phase raises the new
`ReplyTimeoutError`, which is a `TimeoutError` subclass.

## Migration checklist

- [ ] Replace `cmd_mox.ipc.models` imports with `cmd_mox.ipc`.
- [ ] Rename every `RetryConfig(retries=...)` keyword to `attempts=`.
- [ ] Remove calls to `RetryConfig.validate()`.
- [ ] Stop importing retry helpers and constants from `cmd_mox.ipc`.
- [ ] Replace `timeouts=TimeoutConfig(...)` with scalar keywords.
- [ ] Rename `cmd_mox.fs_retry.RetryConfig` to `RemovalRetryPolicy`.
- [ ] Confirm no code mutates a `RetryConfig` after construction.
- [ ] Replace any use of the exported `cmd_mox.ipc.random` with a direct
  `random` import.

## Common errors and fixes

- **Error:** `ModuleNotFoundError: No module named 'cmd_mox.ipc.models'`
  - **Fix:** Import the classes from `cmd_mox.ipc`.
- **Error:** `dataclasses.FrozenInstanceError`
  - **Fix:** Construct a new `RetryConfig` instead of assigning to it.
- **Error:** `TypeError: RetryConfig.__init__() got an unexpected keyword
  argument 'retries'`
  - **Fix:** Pass `attempts=` instead.
- **Error:** `AttributeError: 'RetryConfig' object has no attribute 'retries'`
  - **Fix:** Read `.attempts` instead.
- **Error:** `TypeError: __init__() got an unexpected keyword argument
  'timeouts'`
  - **Fix:** Pass `timeout=` and `accept_timeout=` instead.
- **Error:** `ImportError: cannot import name 'retry_with_backoff' from
  'cmd_mox.ipc'`
  - **Fix:** Remove the import; use `RetryConfig` with the client entry points.
