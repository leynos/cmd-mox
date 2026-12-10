# Command double migration note

This note helps projects prepare for the next minor release, which makes
`CommandDouble` a plain slotted class and distinguishes spy-assertion misuse
from a failed assertion. It does not assume a release number. For the complete
behaviour, see the [fluent API reference](usage-guide.md#fluent-api-reference)
and
[Command double attributes and spy misuse](users-guide.md#command-double-attributes-and-spy-misuse).

## Update code that catches `AssertionError` for misuse

Calling `assert_called()`, `assert_not_called()` or `assert_called_with()` on a
stub or mock is now reported as `TypeError`, because it is a usage error rather
than a failed assertion. Earlier releases raised `AssertionError` for the same
call. Update any handler that catches `AssertionError` around these helpers to
catch `TypeError` as well, or fix the double so the helper runs on a spy.

An unmet expectation on a spy still raises `AssertionError`, so existing spy
assertions do not need to change.

## Hold a strong reference to a double

`CommandDouble` now uses `__slots__` without `__weakref__`, so `weakref.ref()`
on a double raises `TypeError`. Replace weak references with a strong reference
in the test or closure that needs the double. A double is owned by its `CmdMox`
controller for the lifetime of the test, so a strong reference does not extend
its life beyond that scope in practice.

## Stop assigning undeclared attributes

Unknown attributes now raise `AttributeError`, and assignment to an attribute
the class does not declare is rejected. A misspelt helper method therefore
fails immediately instead of returning a typing-only placeholder. Move any
ad-hoc state on a double into a declared `__slots__` field, a class attribute,
or a separate mapping in the test.

## Rely on `bool` coercion for `with_stdin()` predicates

`with_stdin()` accepts predicates returning any object, coerces the result with
`bool`, and treats an exception as a non-match. Predicates that already return
`bool` need no change. Non-boolean results were already coerced by the matching
engine; the public annotation now states that contract.
