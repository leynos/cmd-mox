# Passthrough handler error migration note

This note helps projects prepare for the next minor release, which stops
wrapping exceptions raised by a passthrough callback. It does not assume a
release number. For the complete behaviour, see
[Passthrough handler failures](users-guide.md#passthrough-handler-failures).

## Understand the new failure response

A `passthrough_handler` registered through `IPCHandlers` used to have its
exceptions wrapped in
`RuntimeError("Exception in passthrough handler for {id}: {message}")`. The
dispatch record therefore always reported `error_category="RuntimeError"`,
whatever the callback raised.

Now the original exception reaches the request error path unchanged:

- `stderr` carries the exception message, or the exception class name when the
  message is empty;
- `stdout` is empty and the exit code is `1`;
- the dispatch record's `error_category` is the real exception class, such as
  `ValueError`, matching how invocation handler failures are reported.

## Update code that matches the old failure

Code that matches the wrapper text, or that expects `RuntimeError` for every
passthrough failure, must change. Direct callers of
`IPCServer.handle_passthrough_result()` also observe the original exception
instead of the wrapper.

```python
# Before: the wrapper hid the callback's exception class
try:
    server.handle_passthrough_result(result)
except RuntimeError:
    record_failure("passthrough", category="RuntimeError")

# After: the original exception and class reach the caller
try:
    server.handle_passthrough_result(result)
except ValueError as exc:
    record_failure("passthrough", category=type(exc).__name__)
```

Do not look for the old text, or the exception message, in dispatch logs or
counters. Dispatch records carry only the exception class as `error_category`,
and counters keep `error_category` only for the closed backend, named-pipe, and
Unix-connection categories, so an application exception class collapses to
`None` there. Read the message from the caller's failure response, and select
application handler failures in counters by the `handler_error` outcome rather
than by exception class.

## Keep the unchanged defaults

A passthrough result that arrives when no handler is configured still raises
`RuntimeError("Unhandled passthrough result for {id}")`, so its category remains
`RuntimeError`. Invocation handler failures keep their existing message and
category behaviour.

## Where to look

- [Passthrough handler failures](users-guide.md#passthrough-handler-failures)
  for the user-facing contract.
- [Using the IPC server directly](usage-guide.md#using-the-ipc-server-directly)
  for handler registration.
- [IPC request dispatch](developers-guide.md#ipc-request-dispatch) for how
  `error_category` is recorded.
