"""Classify and redact credential-bearing command arguments.

These helpers mask supported secret-like option values, credential headers,
URL userinfo and credential-bearing query parameters, and embedded
``KEY=value`` assignments in command diagnostics. Query parameter names are
percent-decoded before classification, so an encoded name cannot bypass the
check. Argument positions are preserved so messages retain context.

Examples
--------
>>> redact_sensitive_argument_values(["--token", "opaque", "--output", "json"])
['--token', '<redacted>', '--output', 'json']
"""

from __future__ import annotations

import re
import typing as typ
from pathlib import PureWindowsPath
from urllib.parse import unquote

from .domain import (
    REDACTED_VALUE,
    is_sensitive_recording_env_key,
)
from .domain import (
    SENSITIVE_ENV_KEY_PATTERN as _SECRET_ENV_KEY_RE,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_AUTHENTICATION_ARGUMENT_OPTIONS: typ.Final[frozenset[str]] = frozenset({
    "--user",
    "--proxy-user",
    "--oauth2-bearer",
    "--cookie",
    "--authorization",
})
_SHORT_AUTHENTICATION_ARGUMENT_OPTIONS: typ.Final[frozenset[str]] = frozenset({
    "-u",
    "-b",
})
_CURL_PROXY_USER_SHORT_OPTION: typ.Final[str] = "-U"

_AUTHORIZATION_CREDENTIAL_RE: typ.Final[re.Pattern[str]] = re.compile(
    r"(?i)\bauthorization\s*[:=]\s*[^,;]+"
)
_COOKIE_HEADER_NAMES: typ.Final[frozenset[str]] = frozenset({"cookie", "set-cookie"})
_JOINED_SHORT_AUTHENTICATION_OPTIONS: typ.Final[frozenset[str]] = frozenset({
    "-u",
    "-b",
})
_JOINED_SHORT_HEADER_OPTION: typ.Final[str] = "-H"
_CREDENTIAL_HEADER_NAME_RE: typ.Final[re.Pattern[str]] = re.compile(
    r"(?i)^\s*(?P<name>[a-z0-9][a-z0-9_-]*)\s*:"
)
_URL_USERINFO_RE: typ.Final[re.Pattern[str]] = re.compile(
    r"(?i)(?P<prefix>\b[a-z][a-z0-9+.-]*://)[^/?#\s]+@"
)


def _is_sensitive_credential_header(arg: str) -> bool:
    """Return whether an argument is a credential-bearing header.

    Returns
    -------
    bool
        ``True`` when the argument names a sensitive header carrying a value.
    """
    header = _CREDENTIAL_HEADER_NAME_RE.match(arg)
    return bool(
        header
        and (
            _AUTHORIZATION_CREDENTIAL_RE.search(arg)
            or header.group("name").casefold() in _COOKIE_HEADER_NAMES
            or _SECRET_ENV_KEY_RE.search(header.group("name"))
        )
    )


def _is_sensitive_query_key(raw_key: str) -> bool:
    """Return whether a raw URL query key names a credential.

    Returns
    -------
    bool
        ``True`` when the percent-decoded key is classified as sensitive.
    """
    return is_sensitive_recording_env_key(unquote(raw_key))


def _iter_query_segment_spans(
    arg: str, start: int, end: int
) -> cabc.Iterator[tuple[int, int]]:
    """Yield sensitive value spans in one ``&``-separated query segment.

    Semicolons are ambiguous in a query string. When the segment's own key is
    sensitive, the whole value (including semicolons) is one span. Otherwise,
    semicolon-separated ``key=value`` subsegments are checked individually so
    a sensitive later key still masks its own value.

    Yields
    ------
    tuple[int, int]
        Half-open spans of value text to replace.
    """
    equals = arg.find("=", start, end)
    if equals < 0:
        return
    if _is_sensitive_query_key(arg[start:equals]):
        yield equals + 1, end
        return

    # Start at the segment start, not after the primary ``=``: a leading
    # ``flag;credentials=value`` has no value for the combined primary key,
    # and ``credentials`` must still be examined as its own parameter.
    part_start = start
    while part_start <= end:
        semicolon = arg.find(";", part_start, end)
        part_end = end if semicolon < 0 else semicolon
        sub_equals = arg.find("=", part_start, part_end)
        if sub_equals >= 0 and _is_sensitive_query_key(arg[part_start:sub_equals]):
            yield sub_equals + 1, part_end
        if semicolon < 0:
            break
        part_start = semicolon + 1


def _iter_sensitive_query_spans(arg: str) -> cabc.Iterator[tuple[int, int]]:
    """Yield the value spans of sensitive URL query parameters.

    The scan is linear in the argument length: it walks the query once and
    never restarts at each separator.

    Yields
    ------
    tuple[int, int]
        Half-open spans of query value text to replace.
    """
    query_start = arg.find("?")
    if query_start < 0:
        return
    query_end = arg.find("#", query_start + 1)
    if query_end < 0:
        query_end = len(arg)

    segment_start = query_start + 1
    while segment_start <= query_end:
        ampersand = arg.find("&", segment_start, query_end)
        segment_end = query_end if ampersand < 0 else ampersand
        yield from _iter_query_segment_spans(arg, segment_start, segment_end)
        if ampersand < 0:
            break
        segment_start = ampersand + 1


def _redact_url_credentials(arg: str) -> str:
    """Hide URL userinfo and secret-bearing query parameter values.

    Returns
    -------
    str
        The argument with URL credentials masked.
    """
    # The replacement text embeds the shared token without treating it as a
    # regex group reference.
    userinfo_replacement = r"\g<prefix>" + REDACTED_VALUE + "@"
    safe_arg = _URL_USERINFO_RE.sub(userinfo_replacement, arg)
    spans = list(_iter_sensitive_query_spans(safe_arg))
    if not spans:
        return safe_arg
    parts: list[str] = []
    last = 0
    for start, end in spans:
        parts.extend((safe_arg[last:start], REDACTED_VALUE))
        last = end
    parts.append(safe_arg[last:])
    return "".join(parts)


def _has_url_credentials(arg: str) -> bool:
    """Return whether *arg* carries URL userinfo or a secret query value.

    Detection reads the syntax rather than comparing the sanitizer's output:
    an already-redacted URL is left unchanged, yet its position still holds a
    credential the diagnostics must not reveal. Query names are
    percent-decoded before classification, so an encoded name cannot bypass
    the check.

    Returns
    -------
    bool
        Whether the argument names URL credentials.
    """
    if _URL_USERINFO_RE.search(arg):
        return True
    return any(True for _span in _iter_sensitive_query_spans(arg))


def _partition_option_argument(arg: str) -> tuple[str, str, str]:
    """Split a dash-prefixed option at its first supported separator.

    Returns
    -------
    tuple[str, str, str]
        Option, separator, and value from the argument.
    """
    option, separator, value = arg.partition(":")
    if separator:
        equals_index = option.find("=")
        if equals_index < 0:
            return option, separator, value
    return arg.partition("=")


def _is_sensitive_authentication_option(option: str, command: str | None) -> bool:
    """Recognize sensitive short and long authentication options.

    Parameters
    ----------
    option : str
        Option name without its inline value.
    command : str or None
        Executable name or path.

    Returns
    -------
    bool
        Whether the option is a credential-bearing authentication option.
    """
    if option in _SHORT_AUTHENTICATION_ARGUMENT_OPTIONS:
        return True
    if option.startswith("--"):
        return option.casefold() in _AUTHENTICATION_ARGUMENT_OPTIONS
    return (
        _command_basename(command) == "curl" and option == _CURL_PROXY_USER_SHORT_OPTION
    )


def _classify_sensitive_argument_option(
    arg: str, command: str | None = None
) -> tuple[str, str, bool]:
    """Classify an argument option and report whether its name is sensitive.

    Returns
    -------
    tuple[str, str, bool]
        Option name, separator if present, and sensitivity flag.
    """
    # A standalone header must be classified before splitting on ``=``; base64
    # padding would otherwise leave part of its credential in the option name.
    if not arg.startswith("-") and _is_sensitive_credential_header(arg):
        return arg, "", False

    option, separator, _value = arg.partition("=")
    if arg.startswith("-"):
        option, separator, _value = _partition_option_argument(arg)
    is_option = arg.startswith("-") or bool(separator)
    is_sensitive_option = is_option and (
        _is_sensitive_authentication_option(option, command)
        or is_sensitive_recording_env_key(option)
    )
    return option, separator, is_sensitive_option


def _contains_sensitive_argument_value(arg: str) -> bool:
    """Return whether an argument embeds a credential value.

    Returns
    -------
    bool
        Whether the argument contains a recognized credential marker.
    """
    if _is_sensitive_credential_header(arg):
        return True

    _option, separator, value = arg.partition("=")
    if separator:
        return bool(
            _SECRET_ENV_KEY_RE.search(value)
            or _AUTHORIZATION_CREDENTIAL_RE.search(arg)
            or _is_sensitive_credential_header(value)
        )
    return bool(_AUTHORIZATION_CREDENTIAL_RE.search(arg))


def _format_redacted_argument_value(option: str, separator: str) -> str:
    """Format a redacted argument value while preserving an inline option.

    Returns
    -------
    str
        The redacted argument representation.
    """
    if separator:
        return f"{option}{separator}{REDACTED_VALUE}"
    return REDACTED_VALUE


def _is_joined_short_authentication_option(
    arg: str, command: str | None = None
) -> bool:
    """Return whether *arg* joins a short authentication option to its value.

    Parameters
    ----------
    arg : str
        Command argument to check.
    command : str or None, optional
        Executable name or path, used to preserve known non-secret options.

    Returns
    -------
    bool
        Whether the argument begins with a short authentication option and
        continues directly into its value.
    """
    if _is_go_benchmark_option(arg, command):
        return False
    if _is_joined_curl_proxy_user_option(arg, command):
        return True
    return any(
        len(arg) > len(option) and arg.startswith(option) and arg[len(option)] != "="
        for option in _JOINED_SHORT_AUTHENTICATION_OPTIONS
    )


def _is_joined_curl_proxy_user_option(arg: str, command: str | None) -> bool:
    """Recognize curl's joined uppercase proxy-user credential option.

    Parameters
    ----------
    arg : str
        Command argument to check.
    command : str or None
        Executable name or path.

    Returns
    -------
    bool
        Whether the argument joins curl's ``-U`` option to its value.
    """
    return (
        _command_basename(command) == "curl"
        and len(arg) > len(_CURL_PROXY_USER_SHORT_OPTION)
        and arg.startswith(_CURL_PROXY_USER_SHORT_OPTION)
        and arg[len(_CURL_PROXY_USER_SHORT_OPTION)] != "="
    )


def _command_basename(command: str | None) -> str | None:
    """Return a case-folded executable name for command-aware exceptions.

    Parameters
    ----------
    command : str or None
        Executable name or path.

    Returns
    -------
    str or None
        Case-folded executable basename, or ``None`` when not supplied.
    """
    if command is None:
        return None
    return PureWindowsPath(command).name.casefold().removesuffix(".exe")


def _is_go_benchmark_option(arg: str, command: str | None) -> bool:
    """Return whether a Go benchmark flag is being redacted as a user value.

    Parameters
    ----------
    arg : str
        Command argument to check.
    command : str or None
        Executable name or path.

    Returns
    -------
    bool
        Whether the argument is a Go benchmark flag.
    """
    return _command_basename(command) == "go" and arg.startswith("-bench=")


def _is_known_non_secret_short_option(
    command: str | None, args: list[str], index: int
) -> bool:
    """Recognize short options whose values are ordinary in known commands.

    Parameters
    ----------
    command : str or None
        Executable name or path.
    args : list[str]
        Arguments being redacted.
    index : int
        Position of the argument to classify.

    Returns
    -------
    bool
        Whether this position is a known non-secret short option.
    """
    executable = _command_basename(command)
    arg = args[index]
    if executable == "git" and index > 0:
        operation = args[0]
        return (operation == "push" and arg == "-u") or (
            operation == "checkout" and arg == "-b"
        )
    return False


def _is_joined_sensitive_header_argument(arg: str) -> bool:
    """Return whether *arg* joins ``-H`` to a sensitive header.

    Parameters
    ----------
    arg : str
        Command argument to check.

    Returns
    -------
    bool
        Whether the argument contains a sensitive header after the short
        ``-H`` option.
    """
    if not arg.startswith(_JOINED_SHORT_HEADER_OPTION):
        return False
    return _is_sensitive_credential_header(arg[len(_JOINED_SHORT_HEADER_OPTION) :])


def _redact_current_argument(
    arg: str,
    classification: tuple[str, str, bool],
    *,
    command: str | None,
) -> tuple[str, bool]:
    """Redact inline sensitive options and embedded credential values.

    Returns
    -------
    tuple[str, bool]
        The diagnostic-safe argument representation and whether the argument
        itself held a credential.
    """
    option, separator, is_sensitive_option = classification
    if is_sensitive_option and separator:
        return _format_redacted_argument_value(option, separator), True
    if _is_joined_sensitive_header_argument(arg):
        return f"{_JOINED_SHORT_HEADER_OPTION}{REDACTED_VALUE}", True
    if _is_joined_short_authentication_option(arg, command):
        return f"{arg[:2]}{REDACTED_VALUE}", True
    if not _contains_sensitive_argument_value(arg):
        return arg, False
    return _format_redacted_argument_value(option, separator), True


def _iter_redacted_arguments(
    args: list[str], command: str | None = None
) -> cabc.Iterator[tuple[str, bool]]:
    """Yield each argument's redacted form and whether it held a secret.

    The flag is derived from the same classification that decides redaction, so
    it stays true even when the argument already looks like a placeholder.

    Parameters
    ----------
    args : list[str]
        Command arguments to make safe for diagnostic output.
    command : str or None, optional
        Executable name, used to preserve known non-secret short options.

    Yields
    ------
    tuple[str, bool]
        The safe representation and a sensitivity flag, preserving positions.
    """
    redact_next_value = False
    for index, arg in enumerate(args):
        safe_arg = _redact_url_credentials(arg)
        option, separator, is_sensitive_option = _classify_sensitive_argument_option(
            safe_arg, command
        )
        is_known_non_secret_option = _is_known_non_secret_short_option(
            command, args, index
        )
        if is_known_non_secret_option:
            is_sensitive_option = False
        if redact_next_value:
            yield REDACTED_VALUE, True
        else:
            redacted, is_sensitive_argument = _redact_current_argument(
                safe_arg,
                (option, separator, is_sensitive_option),
                command=command,
            )
            # URL credentials are stripped before classification, so the
            # sanitizer's syntax check is the only evidence they were there.
            yield redacted, is_sensitive_argument or _has_url_credentials(arg)
        # Preserve chained sensitive options after consuming their current value.
        redact_next_value = is_sensitive_option and not separator


def _iter_redacted_argument_values(
    args: list[str], command: str | None = None
) -> cabc.Iterator[str]:
    """Yield arguments with values for secret-like options hidden.

    Parameters
    ----------
    args : list[str]
        Command arguments to make safe for diagnostic output.
    command : str or None, optional
        Executable name, used to preserve known non-secret short options.

    Yields
    ------
    str
        Original arguments or ``<redacted>`` placeholders, preserving positions.
    """
    for redacted, _is_sensitive in _iter_redacted_arguments(args, command):
        yield redacted


def redact_sensitive_argument_values(
    args: list[str], *, command: str | None = None
) -> list[str]:
    """Return diagnostic-safe arguments with sensitive option values masked.

    Parameters
    ----------
    args : list[str]
        Command arguments to make safe for diagnostic output.
    command : str or None, optional
        Executable name, used to preserve known non-secret short options.

    Returns
    -------
    list[str]
        Arguments with sensitive option values replaced by ``<redacted>``.

    Examples
    --------
    >>> redact_sensitive_argument_values(["--token", "opaque", "--output", "json"])
    ['--token', '<redacted>', '--output', 'json']
    """
    return list(_iter_redacted_argument_values(args, command))


def sensitive_positions(
    args: cabc.Sequence[str], *, command: str | None = None
) -> set[int]:
    """Return the indices of *args* that hold a sensitive value.

    Callers that mask many rows from the same sources can union this result
    once per source and apply it with :func:`mask_argument_positions`, instead
    of reclassifying every source for every row.

    Parameters
    ----------
    args : collections.abc.Sequence[str]
        Raw arguments to classify.
    command : str or None, optional
        Executable name, used to preserve known non-secret short options.

    Returns
    -------
    set[int]
        Indices whose values are sensitive, including the position a dangling
        sensitive option at the end of *args* would occupy.

    Examples
    --------
    >>> sorted(sensitive_positions(["--token", "secret"]))
    [1]
    >>> sorted(sensitive_positions(["--token"]))
    [1]
    """
    raw = list(args)
    positions = {
        index
        for index, (_redacted, is_sensitive) in enumerate(
            _iter_redacted_arguments(raw, command)
        )
        if is_sensitive
    }
    if _awaits_sensitive_value(raw, command):
        positions.add(len(raw))
    return positions


def mask_argument_positions(
    values: cabc.Sequence[str], positions: cabc.Set[int]
) -> list[str]:
    """Return *values* with every index in *positions* replaced by a placeholder.

    Parameters
    ----------
    values : collections.abc.Sequence[str]
        Already redacted values to mask further.
    positions : collections.abc.Set[int]
        Indices that must be replaced.

    Returns
    -------
    list[str]
        Diagnostic-safe values with their positions preserved.

    Examples
    --------
    >>> mask_argument_positions(["a", "b", "c"], {1})
    ['a', '<redacted>', 'c']
    """
    return [
        REDACTED_VALUE if index in positions else value
        for index, value in enumerate(values)
    ]


def mask_sensitive_positions(
    expected: list[str], actual: list[str], *, command: str | None = None
) -> list[str]:
    """Mask *expected* values wherever *actual* holds a sensitive value.

    An expected list cannot always reveal its own secret positions: an option
    name may be represented by a placeholder, for instance a predicate matcher,
    which hides that the next entry is a credential. The actual invocation
    still shows the option, so the positions it marks as sensitive are masked
    in *expected* as well.

    Parameters
    ----------
    expected : list[str]
        Already redacted expected values, aligned with *actual* by position.
    actual : list[str]
        Raw actual arguments whose sensitive positions drive the masking.
    command : str or None, optional
        Executable name, used to preserve known non-secret short options.

    Returns
    -------
    list[str]
        Expected values with credential positions replaced by ``<redacted>``.
        Entries beyond *actual* keep the value they were given, except the one
        that would hold the value of a dangling sensitive option.

    Examples
    --------
    >>> mask_sensitive_positions(["", "opaque"], ["--token", "secret"])
    ['', '<redacted>']
    """
    return mask_argument_positions(
        expected, sensitive_positions(actual, command=command)
    )


def _awaits_sensitive_value(args: list[str], command: str | None) -> bool:
    """Return whether the final argument is a sensitive option awaiting a value."""
    if not args:
        return False
    index = len(args) - 1
    safe_arg = _redact_url_credentials(args[index])
    _option, separator, is_sensitive = _classify_sensitive_argument_option(
        safe_arg, command
    )
    if _is_known_non_secret_short_option(command, args, index):
        return False
    return is_sensitive and not separator
