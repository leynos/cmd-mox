"""Unit tests for sensitive command-argument redaction."""

from __future__ import annotations

import ast
import dataclasses as dc
import string
import subprocess
import sys
import time
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from cmd_mox import ExpectationConfigurationError
from cmd_mox._argument_diagnostics import render_argument_tuple
from cmd_mox._argument_redaction import (
    mask_argument_positions,
    mask_sensitive_positions,
    redact_sensitive_argument_values,
    sensitive_positions,
)
from cmd_mox.domain import REDACTED_VALUE, format_args
from cmd_mox.expectations import Expectation


@given(
    arguments=st.lists(
        st.text(alphabet=string.ascii_letters + string.digits, max_size=32).map(
            lambda suffix: f"argument-{suffix}"
        ),
        max_size=24,
    )
)
def test_redaction_preserves_safe_arguments_and_positions(
    arguments: list[str],
) -> None:
    """Ordinary positional arguments retain their values and positions."""
    redacted = redact_sensitive_argument_values(arguments)

    assert redacted == arguments, "safe arguments must remain unchanged"


@given(
    option=st.sampled_from(("--authorization", "--token", "--password", "--api-key")),
    credential=st.text(
        alphabet=string.ascii_letters + string.digits,
        min_size=1,
        max_size=48,
    ).map(lambda suffix: f"credential-{suffix}"),
)
def test_redaction_masks_generated_detached_credentials(
    option: str,
    credential: str,
) -> None:
    """Detached secrets stay hidden in redacted args and conflict diagnostics."""
    arguments = ["before", option, credential, "after"]

    redacted = redact_sensitive_argument_values(arguments)

    assert len(redacted) == len(arguments), "redaction must preserve positions"
    assert redacted == ["before", option, "<redacted>", "after"], (
        "only the detached credential must be masked"
    )
    assert credential not in repr(redacted), "credential must be hidden"

    expectation = Expectation("cargo").with_args(*arguments)
    with pytest.raises(ExpectationConfigurationError) as exc_info:
        expectation.with_args("replacement")

    message = str(exc_info.value)
    assert f"args={redacted!r}" in message, "message must show redacted args"
    assert credential not in message, "credential must be hidden in the error"


@given(arguments=st.lists(st.text(max_size=32), max_size=24))
def test_redaction_preserves_argument_count_and_is_idempotent(
    arguments: list[str],
) -> None:
    """Redaction preserves list shape and remains stable on safe output."""
    redacted = redact_sensitive_argument_values(arguments)

    assert len(redacted) == len(arguments), "redaction must preserve list shape"
    assert redact_sensitive_argument_values(redacted) == redacted, (
        "redaction must be idempotent"
    )


_SENSITIVE_QUERY_KEYS = ("token", "password", "api_key", "secret")


@st.composite
def _encoded_sensitive_query(draw: st.DrawFn) -> tuple[str, str]:
    """Draw a percent-encoded sensitive key and a distinctive value."""
    key = draw(st.sampled_from(_SENSITIVE_QUERY_KEYS))
    flags = draw(st.lists(st.booleans(), min_size=len(key), max_size=len(key)))
    encoded = "".join(
        f"%{ord(char):02X}" if flag else char
        for char, flag in zip(key, flags, strict=True)
    )
    suffix = draw(st.text(alphabet=string.ascii_letters + string.digits, max_size=16))
    return encoded, f"credential-{suffix}"


@given(query=_encoded_sensitive_query())
@settings(max_examples=50, deadline=None)
def test_percent_encoded_query_keys_mask_the_complete_value(
    query: tuple[str, str],
) -> None:
    """Percent-encoded sensitive query keys hide the complete value."""
    encoded_key, value = query
    url = f"https://example.invalid/?{encoded_key}={value}"

    redacted = redact_sensitive_argument_values([url])

    assert value not in redacted[0], "query value leaked"
    assert REDACTED_VALUE in redacted[0], "query value was not masked"


_arg_text = st.text(alphabet=string.ascii_letters + string.digits + "-=_", max_size=8)


def _assert_positions_are_masked(
    rendered: list[str], source: list[str], command: str
) -> None:
    """Assert every in-range sensitive *source* position renders as the mask."""
    for index in sensitive_positions(source, command=command):
        if index < len(rendered):
            assert rendered[index] == REDACTED_VALUE


@given(
    actual=st.lists(_arg_text, max_size=6),
    expected=st.lists(_arg_text, max_size=6),
)
@settings(max_examples=50, deadline=None)
def test_cross_tuple_sensitive_positions_render_as_the_mask(
    actual: list[str], expected: list[str]
) -> None:
    """Every opposite-sensitive position renders as the bare mask token."""
    actual_rendered = list(
        ast.literal_eval(render_argument_tuple("cmd", actual, other_args=expected))
    )
    expected_rendered = list(
        ast.literal_eval(render_argument_tuple("cmd", expected, other_args=actual))
    )

    _assert_positions_are_masked(actual_rendered, expected, "cmd")
    _assert_positions_are_masked(expected_rendered, actual, "cmd")


@given(args=st.lists(st.text(max_size=16), max_size=10))
@settings(max_examples=50, deadline=None)
def test_format_args_returns_a_new_list_without_mutation(
    args: list[str],
) -> None:
    """The shared formatter returns a new list and leaves its input unchanged."""
    snapshot = list(args)

    formatted = format_args("cmd", args)

    assert isinstance(formatted, list)
    assert formatted is not args
    assert len(formatted) == len(args)
    assert args == snapshot, "formatter mutated its input"


def test_long_question_mark_run_renders_without_quadratic_slowdown() -> None:
    """A long run of query separators is scanned in linear time."""
    arg = "https://example.invalid/?" + "?" * 20000

    started = time.perf_counter()
    redacted = redact_sensitive_argument_values([arg])
    elapsed = time.perf_counter() - started

    assert redacted == [arg]
    assert elapsed < 2.0, f"redaction took {elapsed:.2f}s"


def test_domain_module_load_does_not_import_argument_redaction() -> None:
    """Loading ``domain.py`` in isolation keeps redaction out of its imports."""
    code = (
        "import importlib.util, pathlib, sys\n"
        "path = pathlib.Path('cmd_mox/domain.py')\n"
        "spec = importlib.util.spec_from_file_location('isolated_domain', path)\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "sys.modules[spec.name] = module\n"
        "spec.loader.exec_module(module)\n"
        "assert 'cmd_mox._argument_redaction' not in sys.modules\n"
    )
    root = Path(__file__).resolve().parents[2]

    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv
        [sys.executable, "-c", code],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (
            ("--token", "opaque", "--output", "json"),
            ("--token", "<redacted>", "--output", "json"),
        ),
        (("--token=opaque",), ("--token=<redacted>",)),
        (("-u", "alice:opaque"), ("-u", "<redacted>")),
        (("-ualice:opaque",), ("-u<redacted>",)),
        (("--header", "Authorization: Bearer opaque"), ("--header", "<redacted>")),
        (("-HCookie: session=opaque",), ("-H<redacted>",)),
        (
            ("https://alice:opaque@example.test/path",),
            ("https://<redacted>@example.test/path",),
        ),
        (
            ("https://example.invalid/?%74oken=opaque",),
            ("https://example.invalid/?%74oken=<redacted>",),
        ),
        (
            ("https://example.invalid/?token=opaque;tail",),
            ("https://example.invalid/?token=<redacted>",),
        ),
        (
            ("https://example.invalid/?page=1;token=opaque",),
            ("https://example.invalid/?page=1;token=<redacted>",),
        ),
        (
            ("https://example.invalid/?flag;credentials=opaque",),
            ("https://example.invalid/?flag;credentials=<redacted>",),
        ),
        (("PGPASSWORD=opaque",), ("PGPASSWORD=<redacted>",)),
        (("--auth-config=opaque",), ("--auth-config=<redacted>",)),
        (
            ("--output", "json", "ordinary positional"),
            ("--output", "json", "ordinary positional"),
        ),
        (("--user-agent", "Firefox"), ("--user-agent", "Firefox")),
    ],
    ids=(
        "detached-option",
        "inline-option",
        "detached-short-option",
        "joined-short-option",
        "authorization-header",
        "joined-cookie-header",
        "url-userinfo",
        "url-percent-encoded-query",
        "url-semicolon-value",
        "url-semicolon-later-key",
        "url-semicolon-leading-flag",
        "embedded-assignment",
        "auth-config-option",
        "safe-near-miss",
        "safe-option-near-miss",
    ),
)
def test_redact_sensitive_argument_values(
    args: tuple[str, ...], expected: tuple[str, ...]
) -> None:
    """Sensitive branches hide values while safe arguments remain unchanged."""
    assert redact_sensitive_argument_values(list(args)) == list(expected), (
        "redaction must hide sensitive values and keep safe arguments unchanged"
    )


@pytest.mark.parametrize(
    ("command", "args"),
    [
        pytest.param("git", ("push", "-u", "origin", "main"), id="git-push-upstream"),
        pytest.param(
            r"C:\Program Files\Git\bin\git.exe",
            ("push", "-u", "origin", "main"),
            id="windows-git-executable",
        ),
        pytest.param("git", ("checkout", "-b", "feature"), id="git-checkout-branch"),
        pytest.param("git", ("diff", "-U", "3"), id="git-diff-context"),
        pytest.param("curl", ("-B", "upload.txt"), id="curl-use-ascii"),
        pytest.param("go", ("test", "-bench=."), id="go-test-benchmark"),
    ],
)
def test_expectation_conflict_retains_known_non_secret_short_options(
    command: str, args: tuple[str, ...]
) -> None:
    """Known non-secret short options remain visible in conflict messages."""
    expectation = Expectation(command).with_args(*args)

    with pytest.raises(ExpectationConfigurationError) as exc_info:
        expectation.with_args("replacement")

    assert f"args={list(args)!r}" in str(exc_info.value), (
        "conflict diagnostics must preserve the known command arguments"
    )


@pytest.mark.parametrize(
    ("args", "redacted_args"),
    [
        (("-U", "alice:opaque"), "'-U', '<redacted>'"),
        (("-Ualice:opaque",), "'-U<redacted>'"),
    ],
    ids=("separate-proxy-user", "joined-proxy-user"),
)
def test_curl_proxy_user_short_option_is_redacted(
    args: tuple[str, ...], redacted_args: str
) -> None:
    """Curl's uppercase proxy-user option remains credential-sensitive."""
    expectation = Expectation("curl").with_args(*args)

    with pytest.raises(ExpectationConfigurationError) as exc_info:
        expectation.with_args("replacement")

    message = str(exc_info.value)
    assert "opaque" not in message, "proxy credentials must be hidden"
    assert redacted_args in message, "the proxy-user option must remain visible"


@pytest.mark.parametrize(
    ("credential_url", "secret_values", "visible_values"),
    [
        (
            "https://alice:urlsecret@example.test/path?token=querysecret",
            ("alice", "urlsecret", "querysecret"),
            (),
        ),
        (
            "--url=https://alice:urlsecret@example.test/path?access_token=querysecret",
            ("alice", "urlsecret", "querysecret"),
            (),
        ),
        (
            "https://api.test/x?page=1&token=querysecret",
            ("querysecret",),
            ("page=1",),
        ),
        (
            "--url=https://api.test/x?page=1&apikey=querysecret",
            ("querysecret",),
            ("page=1",),
        ),
        (
            "https://api.test/x?page=1&password=querysecret",
            ("querysecret",),
            ("page=1",),
        ),
    ],
    ids=(
        "positional-url-userinfo",
        "inline-url-userinfo",
        "positional-url-token-after-query",
        "inline-url-apikey-after-query",
        "positional-url-password-after-query",
    ),
)
def test_duplicate_argument_error_redacts_combined_url_credentials(
    credential_url: str,
    secret_values: tuple[str, ...],
    visible_values: tuple[str, ...],
) -> None:
    """URL credentials are hidden while ordinary query parameters remain visible."""
    expectation = Expectation("deploy").with_args(credential_url)

    with pytest.raises(ExpectationConfigurationError) as exc_info:
        expectation.with_args("replacement")

    message = str(exc_info.value)
    for secret in secret_values:
        assert secret not in message, f"URL credential {secret!r} must be hidden"
    for visible in visible_values:
        assert visible in message, f"ordinary query value {visible!r} should remain"


@dc.dataclass(frozen=True, slots=True)
class _DuplicateArgumentRedactionCase:
    """Inputs and expected diagnostic fragment for a redaction example."""

    identifier: str
    existing_args: tuple[str, ...]
    attempted_args: tuple[str, ...]
    credentials: tuple[str, str]
    redacted_fragment: str


@pytest.mark.parametrize(
    (
        "existing_secret_args",
        "attempted_secret_args",
        "existing_redacted",
        "attempted_redacted",
    ),
    [
        (
            ("--apikey=old-secret",),
            ("--apikey", "new-secret"),
            "--apikey=<redacted>",
            "'--apikey', '<redacted>'",
        ),
        (
            ("--passphrase", "old-secret"),
            ("--passphrase=new-secret",),
            "'--passphrase', '<redacted>'",
            "--passphrase=<redacted>",
        ),
        (
            ("--passphrase=old-secret",),
            ("--passphrase", "new-secret"),
            "--passphrase=<redacted>",
            "'--passphrase', '<redacted>'",
        ),
        (
            ("--header=Authorization: Bearer old-secret",),
            ("--env=API_KEY=new-secret",),
            "'--header=<redacted>'",
            "'--env=<redacted>'",
        ),
        (
            ("--header=X-API-Key: old-secret",),
            ("--header=X-Auth-Token: new-secret",),
            "'--header=<redacted>'",
            "'--header=<redacted>'",
        ),
        (
            ("--header", "X-API-Key: old-secret"),
            ("--header", "X-Auth-Token: new-secret"),
            "'--header', '<redacted>'",
            "'--header', '<redacted>'",
        ),
        (
            ("--token:old-secret",),
            ("--token:new-secret",),
            "--token:<redacted>",
            "--token:<redacted>",
        ),
        (
            ("--token", "--api-key", "old-secret"),
            ("--password", "--api-key", "new-secret"),
            "'--token', '<redacted>', '<redacted>'",
            "'--password', '<redacted>', '<redacted>'",
        ),
    ],
)
def test_duplicate_argument_error_redacts_sensitive_values(
    existing_secret_args: tuple[str, ...],
    attempted_secret_args: tuple[str, ...],
    existing_redacted: str,
    attempted_redacted: str,
) -> None:
    """Configuration errors retain safe arguments but hide secret values."""
    expectation = Expectation("deploy").with_args(
        *existing_secret_args, "--output", "json"
    )

    with pytest.raises(ExpectationConfigurationError) as exc_info:
        expectation.with_args(*attempted_secret_args, "--output", "yaml")

    message = str(exc_info.value)
    assert "old-secret" not in message, "the existing secret value must be hidden"
    assert "new-secret" not in message, "the attempted secret value must be hidden"
    assert existing_redacted in message, "the existing sensitive option must remain"
    assert attempted_redacted in message, "the attempted sensitive option must remain"
    assert "'--output', 'json'" in message, "the existing safe arguments must remain"
    assert "'--output', 'yaml'" in message, "the attempted safe arguments must remain"


@pytest.mark.parametrize(
    "case",
    [
        _DuplicateArgumentRedactionCase(
            "camel-case-access-token",
            ("--accessToken=oldopaque123",),
            ("--accessToken=newopaque456",),
            ("oldopaque123", "newopaque456"),
            "--accessToken=<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "camel-case-client-secret",
            ("--clientSecret=oldopaque123",),
            ("--clientSecret=newopaque456",),
            ("oldopaque123", "newopaque456"),
            "--clientSecret=<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "joined-auth-token",
            ("--authtoken=oldopaque123",),
            ("--authtoken=newopaque456",),
            ("oldopaque123", "newopaque456"),
            "--authtoken=<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "java-property-password",
            ("-Dpassword=oldopaque123",),
            ("-Dpassword=newopaque456",),
            ("oldopaque123", "newopaque456"),
            "-Dpassword=<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "environment-style-password",
            ("PGPASSWORD=oldopaque123",),
            ("PGPASSWORD=newopaque456",),
            ("oldopaque123", "newopaque456"),
            "PGPASSWORD=<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "curl-short-user-option",
            ("-u", "alice:oldopaque123"),
            ("-u", "bob:newopaque456"),
            ("alice:oldopaque123", "bob:newopaque456"),
            "'-u', '<redacted>'",
        ),
        _DuplicateArgumentRedactionCase(
            "curl-long-user-option",
            ("--user", "alice:oldopaque123"),
            ("--user", "bob:newopaque456"),
            ("alice:oldopaque123", "bob:newopaque456"),
            "'--user', '<redacted>'",
        ),
        _DuplicateArgumentRedactionCase(
            "curl-proxy-user-option",
            ("--proxy-user", "alice:oldopaque123"),
            ("--proxy-user", "bob:newopaque456"),
            ("alice:oldopaque123", "bob:newopaque456"),
            "'--proxy-user', '<redacted>'",
        ),
        _DuplicateArgumentRedactionCase(
            "curl-oauth2-bearer-option",
            ("--oauth2-bearer", "oldopaque123"),
            ("--oauth2-bearer", "newopaque456"),
            ("oldopaque123", "newopaque456"),
            "'--oauth2-bearer', '<redacted>'",
        ),
        _DuplicateArgumentRedactionCase(
            "curl-short-cookie-option",
            ("-b", "oldopaque123"),
            ("-b", "newopaque456"),
            ("oldopaque123", "newopaque456"),
            "'-b', '<redacted>'",
        ),
        _DuplicateArgumentRedactionCase(
            "curl-long-cookie-option",
            ("--cookie", "session=oldopaque123"),
            ("--cookie", "session=newopaque456"),
            ("session=oldopaque123", "session=newopaque456"),
            "'--cookie', '<redacted>'",
        ),
        _DuplicateArgumentRedactionCase(
            "curl-joined-short-user-option",
            ("-ualice:oldopaque123",),
            ("-ubob:newopaque456",),
            ("alice:oldopaque123", "bob:newopaque456"),
            "-u<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "curl-joined-short-cookie-option",
            ("-bsession=oldopaque123",),
            ("-bsession=newopaque456",),
            ("oldopaque123", "newopaque456"),
            "-b<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "curl-short-user-equals",
            ("-u=alice:oldopaque123",),
            ("-u=bob:newopaque456",),
            ("alice:oldopaque123", "bob:newopaque456"),
            "-u=<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "curl-long-user-equals",
            ("--user=alice:oldopaque123",),
            ("--user=bob:newopaque456",),
            ("alice:oldopaque123", "bob:newopaque456"),
            "--user=<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "positional-url",
            ("https://alice:oldopaque123@github.com/org/repo.git",),
            ("https://bob:newopaque456@github.com/org/repo.git",),
            ("alice:oldopaque123", "bob:newopaque456"),
            "https://<redacted>@github.com/org/repo.git",
        ),
        _DuplicateArgumentRedactionCase(
            "url-option",
            ("--url=https://alice:oldopaque123@github.com/org/repo.git",),
            ("--url=https://bob:newopaque456@github.com/org/repo.git",),
            ("alice:oldopaque123", "bob:newopaque456"),
            "--url=https://<redacted>@github.com/org/repo.git",
        ),
        _DuplicateArgumentRedactionCase(
            "password-containing-at",
            ("https://alice:p@ss@github.com/org/repo.git",),
            ("https://bob:n@ew@github.com/org/repo.git",),
            ("alice:p@ss", "bob:n@ew"),
            "https://<redacted>@github.com/org/repo.git",
        ),
        _DuplicateArgumentRedactionCase(
            "non-standard-authorization-schemes",
            ("--header=Authorization: Token abc123",),
            ("--header=Authorization: Digest def456",),
            ("abc123", "def456"),
            "--header=<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "aws-and-bare-authorization-credentials",
            ("--header=Authorization: AWS4-HMAC-SHA256 abc123",),
            ("--header=Authorization: barevalue789",),
            ("abc123", "barevalue789"),
            "--header=<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "separate-cookie-header",
            ("-H", "Cookie: session=oldopaque123"),
            ("-H", "Cookie: session=newopaque456"),
            ("oldopaque123", "newopaque456"),
            "'<redacted>'",
        ),
        _DuplicateArgumentRedactionCase(
            "inline-cookie-header",
            ("--header=Cookie: session=oldopaque123",),
            ("--header=Cookie: session=newopaque456",),
            ("oldopaque123", "newopaque456"),
            "--header=<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "joined-authorization-header",
            ("-HAuthorization: Bearer oldopaque123",),
            ("-HAuthorization: Bearer newopaque456",),
            ("oldopaque123", "newopaque456"),
            "-H<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "joined-cookie-header",
            ("-HCookie: session=oldopaque123",),
            ("-HCookie: session=newopaque456",),
            ("oldopaque123", "newopaque456"),
            "-H<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "joined-api-key-header",
            ("-HX-API-Key: oldopaque123",),
            ("-HX-API-Key: newopaque456",),
            ("oldopaque123", "newopaque456"),
            "-HX-API-Key:<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "joined-api-key-header-padding",
            ("-HX-API-Key: b2xkLXNlY3JldA==",),
            ("-HX-API-Key: bmV3LXNlY3JldA==",),
            ("b2xkLXNlY3JldA", "bmV3LXNlY3JldA"),
            "-HX-API-Key:<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "colon-option-value-with-equals",
            ("--api-key:oldopaque123=ignored",),
            ("--api-key:newopaque456=ignored",),
            ("oldopaque123", "newopaque456"),
            "--api-key:<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "authorization-basic-padding",
            ("-H", "Authorization: Basic dXNlcjpwYXNz=="),
            ("-H", "Authorization: Basic YXR0ZW1wdA=="),
            ("dXNlcjpwYXNz", "YXR0ZW1wdA"),
            "'<redacted>'",
        ),
        _DuplicateArgumentRedactionCase(
            "api-key-padding",
            ("-H", "X-API-Key: b2xkLXNlY3JldA=="),
            ("-H", "X-API-Key: bmV3LXNlY3JldA=="),
            ("b2xkLXNlY3JldA", "bmV3LXNlY3JldA"),
            "'<redacted>'",
        ),
        _DuplicateArgumentRedactionCase(
            "authorization-equals",
            ("Authorization=Bearer oldopaque123",),
            ("Authorization=Bearer newopaque456",),
            ("oldopaque123", "newopaque456"),
            "Authorization=<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "option-authorization-equals",
            ("--authorization=Bearer oldopaque123",),
            ("--authorization=Bearer newopaque456",),
            ("oldopaque123", "newopaque456"),
            "--authorization=<redacted>",
        ),
        _DuplicateArgumentRedactionCase(
            "detached-option-authorization",
            ("--authorization", "Bearer oldopaque123"),
            ("--authorization", "Bearer newopaque456"),
            ("oldopaque123", "newopaque456"),
            "'<redacted>'",
        ),
    ],
    ids=lambda case: case.identifier,
)
def test_duplicate_argument_error_redacts_credential_arguments(
    case: _DuplicateArgumentRedactionCase,
) -> None:
    """Credential-bearing arguments are redacted from conflict diagnostics."""
    for args, credential in zip(
        (case.existing_args, case.attempted_args), case.credentials, strict=True
    ):
        redacted_args = repr(redact_sensitive_argument_values(list(args)))
        assert credential not in redacted_args, "credential values must be hidden"
        assert case.redacted_fragment in redacted_args, (
            "the sensitive argument should retain its redacted representation"
        )

    expectation = Expectation("deploy").with_args(*case.existing_args)

    with pytest.raises(ExpectationConfigurationError) as exc_info:
        expectation.with_args(*case.attempted_args)

    message = str(exc_info.value)
    for credential in case.credentials:
        assert credential not in message, "credential values must be hidden"
    assert message.count(case.redacted_fragment) == 2, (
        "both argument sets must retain the redacted representation"
    )


def test_duplicate_argument_error_preserves_key_like_positionals() -> None:
    """Non-assignment arguments with key-like segments remain diagnosable."""
    expectation = Expectation("deploy").with_args("my-key-file", "ssh-key")

    with pytest.raises(ExpectationConfigurationError) as exc_info:
        expectation.with_args("replacement-file")

    message = str(exc_info.value)
    assert "'my-key-file'" in message, "safe key-like positionals must remain visible"
    assert "'ssh-key'" in message, "safe key-like positionals must remain visible"


@pytest.mark.parametrize(
    ("expected", "actual", "want"),
    [
        pytest.param(
            ["", "expected-secret"],
            ["--token", "actual-secret"],
            ["", "<redacted>"],
            id="predicate-option-name",
        ),
        pytest.param(
            ["status", "value"],
            ["status", "value"],
            ["status", "value"],
            id="no-sensitive-position",
        ),
    ],
)
def test_mask_sensitive_positions_follows_actual_arguments(
    expected: list[str],
    actual: list[str],
    want: list[str],
) -> None:
    """Expected literals are masked wherever the actual call holds a secret."""
    assert mask_sensitive_positions(expected, actual) == want


def test_mask_sensitive_positions_preserves_expected_length() -> None:
    """Expected values beyond the actual call survive unmasked and in place."""
    masked = mask_sensitive_positions(["a", "b", "c"], ["--token", "secret"])

    assert masked == ["a", "<redacted>", "c"]


def test_mask_sensitive_positions_masks_value_of_dangling_option() -> None:
    """A trailing sensitive option masks the expected value it never received."""
    masked = mask_sensitive_positions(["", "expected-secret"], ["--token"])

    assert masked == ["", "<redacted>"]


def test_mask_sensitive_positions_masks_already_redacted_actual_value() -> None:
    """An actual value that is already masked still marks its position."""
    masked = mask_sensitive_positions(
        ["", "expected-secret"], ["--token", "<redacted>"]
    )

    assert masked == ["", "<redacted>"]


def test_mask_sensitive_positions_flags_url_credentials() -> None:
    """An argument redacted as a URL with credentials marks its position."""
    masked = mask_sensitive_positions(
        ["expected-secret", "safe"],
        ["https://alice:secret@example.test", "safe"],
    )

    assert masked == ["<redacted>", "safe"]


def test_mask_sensitive_positions_flags_already_redacted_url_credentials() -> None:
    """A URL whose userinfo is already masked still marks its position."""
    masked = mask_sensitive_positions(
        ["expected-secret", "safe"],
        ["https://<redacted>@example.test", "safe"],
    )

    assert masked == ["<redacted>", "safe"]


def test_mask_sensitive_positions_flags_already_redacted_query_credentials() -> None:
    """A URL query value already masked still marks its position."""
    masked = mask_sensitive_positions(
        ["expected-secret"],
        ["https://example.test/path?token=<redacted>"],
    )

    assert masked == ["<redacted>"]


@pytest.mark.parametrize(
    ("args", "want"),
    [
        pytest.param(["--token", "secret"], {1}, id="option-value"),
        pytest.param(["--token"], {1}, id="dangling-option"),
        pytest.param(["status", "clean"], set(), id="no-secret"),
    ],
)
def test_sensitive_positions_reports_the_masked_indices(
    args: list[str], want: set[int]
) -> None:
    """Positions identify exactly the values a diagnostic must mask."""
    assert sensitive_positions(args) == want


def test_mask_argument_positions_applies_precomputed_indices() -> None:
    """A unioned position set masks every row it is applied to."""
    values = ["--token", "secret", "--label", "other"]

    assert mask_argument_positions(values, {1, 3}) == [
        "--token",
        "<redacted>",
        "--label",
        "<redacted>",
    ]
