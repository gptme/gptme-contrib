"""Recognizable prose values avoid false outbound blocks (#2202).

The unquoted secret_assignment branch accepts any non-space run after
``key:``/``token =``/``KEY=``. Status reports routinely say things like
``drained key: the probe ...``. Those values are still masked (HIGH) so exports
never leak a tail, but they no longer reach the CRITICAL gate that
``guard_outbound`` blocks on.
"""

import pytest
from redact import Severity, redact
from redact.cli import main

PROSE = [
    "Closed 3 positions at 0.06/token = -$12.34 total",
    'thread sseToken through to EventSource ?token= (<a href="https://example.com">#1</a>)',
    "dropped the assumed data key: <code> from the loader",
    "Adapter output parsing: emit KEY=VALUE output and parse it",
    "Verified the fix against the live drained key: the probe now reports quota",
    "Refunded token = -$1,234.56 to the account",
    "Set API_KEY=<your-key> in the environment",
    "export OPENAI_API_KEY=xxxxxxxx before running",
    # Inline-code-wrapped identifiers and placeholders are prose (#2202 shape 3).
    "dropped the assumed data key: <code>sleep_score</code> from the loader",
    "dropped the assumed data key: <code>sleep_score</code>, then reloaded",
    "the cache key: <tt>user_profile_index</tt> is rebuilt nightly",
    "renamed the lookup key: `sleep_score` in the loader",
    "the dedup token: <code>the</code> was too generic",
    "Set API_KEY=<code>VALUE</code> in the environment",
    "Set API_KEY=`xxxxxxxx` in the environment",
    # Money inside Markdown emphasis; the closing marker can sit words later.
    "Closed 3 positions at 0.08/token = **-$1.23 total**",
    "Closed 3 positions at 0.08/token = **-$1.23**.",
    "Closed 3 positions at 0.08/token = **-$1.23.** total",
    "refund per token: _$4.50_ each",
    # A status word after a spaced/colon separator.
    "ANTHROPIC_API_KEY: confirmed safe. Loop already unsets it",
    "API_KEY: missing.",
    "the token: Unavailable, retry later",
    # The value names another secret variable; it refers to one, it isn't one.
    "- Key: OPENROUTER_API_KEY_REVIEW is not set on the host",
    "token: GITHUB_TOKEN, scoped to the repo",
    "password: DB_PASSWORD.",
    "key: KEY_NAME_FOR_REVIEW stays unset",
]


@pytest.mark.parametrize("text", PROSE)
def test_prose_assignment_does_not_block(text):
    result = redact(text, literals=[])
    assert not result.blocked, result.block_reasons
    assert all(f.severity < Severity.CRITICAL for f in result.findings)


@pytest.mark.parametrize("text", PROSE)
def test_prose_assignment_still_masked_and_preview_hidden(text):
    # Downgraded, not ignored: export redaction keeps masking the value and the
    # HIGH preview never echoes a prefix/suffix window of it.
    result = redact(text, literals=[])
    findings = [f for f in result.findings if f.category == "secret_assignment"]
    assert findings and findings[0].severity == Severity.HIGH
    assert findings[0].preview == "****"
    assert redact(text, literals=[], block_severity=Severity.HIGH).blocked


@pytest.mark.parametrize(
    "text",
    [
        "COHERE_API_KEY=Xj4kL9mNb2vC8wQ1rT5yU7pA3sD6fG0hJ2kZ9xV",
        "db_password: hunter2_longvalue_XYZ123",
        'PASSWORD="hunter2"',  # quoted values are deliberate assignments
        "PASSWORD='abc'",
        "PASSWORD=$1$saltsalt$hashhashhash",  # crypt hash, not a currency amount
        "API_KEY=<abcdefgh",  # '<' without a tag shape is password bytes
        # Markup must not hide a credential suffix (review ce55fb5132a4).
        "key: <b>Xj4kL9mNb2vC8wQ1",
        "API_KEY=<b>Xj4kL9mNb2vC8wQ1",
        "API_KEY=</b>Xj4kL9mNb2vC8wQ1",
        "API_KEY=<your-key>Xj4kL9mNb2vC8wQ1",
        "API_KEY=<code>Xj4kL9mNb2vC8wQ1</code>",
        # Inline-code wrapping is transparent: only clearly non-credential
        # content is downgraded, so wrapped credential shapes keep blocking.
        "key: <code>Xj4kL9mNb2vC8wQ1</code>",
        "key: `Xj4kL9mNb2vC8wQ1`",
        "password: <code>xmqbtrvlkzphwdsa</code>",  # app-password shape
        "password: <code>correct-horse-battery-staple</code>",  # diceware
        "secret: <code>sleep_score2</code>",  # digits: not a plain identifier
        "key: <code>sleep_score</code>Xj4kL9mNb2vC8wQ1",  # suffix after wrapper
        "key: <code>abc</code><code>Xj4kL9mNb2vC8wQ1</code>",  # second wrapper
        "key: <code>sleep_score</tt>",  # mismatched closing tag
        "key: <b>sleep_score</b>",  # not an inline-code wrapper
        # Tight NAME=value stays env/shell syntax even when wrapped.
        "API_KEY=<code>sleep_score</code>",
        "PASSWORD=`hunter2`",
        # Emphasis only unwraps to the money/tag/placeholder test: a
        # credential or crypt hash inside emphasis keeps blocking.
        "the token: **Xj4kL9mNb2vC8wQ1**",
        "PASSWORD=**$1$saltsalt$hashhashhash**",
        "API_KEY=**hunter2**",
        # Tight NAME=value is env/shell syntax: short values still block.
        "PASSWORD=hunter2",
        "TOKEN=x",
        "DATABASE_PASSWORD=x",
        # Long values after a spaced/colon separator are not prose-shaped.
        "the token: Xj4kL9mNb2vC8wQ1",
        # Status words and variable names only count after a spaced or colon
        # separator, and only as the whole value.
        "PASSWORD=confirmed",
        "API_KEY=OPENROUTER_API_KEY",
        "password: confirmedXj4kL9mN",
        "password: xmqbtrvlkzphwdsa",
        # Lower or mixed case, or no keyword segment, is not a variable name.
        "key: openrouter_api_key_Xj4kL9",
        "token: GHP_Xj4kL9MNB2VC8WQ1",
        "secret: ABCDEFGHIJ_KLMNOP",
        "key: KEYXj4kL9mNb2vC8wQ1",
    ],
)
def test_real_assignments_still_critical(text):
    result = redact(text, literals=[])
    assert result.blocked
    assert any(
        f.category == "secret_assignment" and f.severity == Severity.CRITICAL
        for f in result.findings
    )


@pytest.mark.parametrize(
    "text",
    [
        "drained key: the probe; COHERE_API_KEY=Xj4kL9mNb2vC8wQ1rT5yU7pA3sD6fG0hJ2kZ9xV",
        "COHERE_API_KEY=Xj4kL9mNb2vC8wQ1rT5yU7pA3sD6fG0hJ2kZ9xV; drained key: the probe",
    ],
)
def test_prose_hit_cannot_mask_a_later_critical_assignment(text):
    # Findings aggregate per category: the escalated severity must win
    # regardless of which hit came first.
    result = redact(text, literals=[])
    assert result.blocked
    (finding,) = (f for f in result.findings if f.category == "secret_assignment")
    assert finding.severity == Severity.CRITICAL
    assert finding.count == 2
    assert finding.preview == "****"


def test_short_value_overlapping_literal_stays_critical():
    # A Layer-1 literal is CRITICAL regardless of the assignment downgrade.
    result = redact("token: abc12", literals=["abc12"])
    assert result.blocked


@pytest.mark.parametrize(
    "text",
    [
        # A gptme PR title that blocked a weekly digest from being published.
        "refuse a secret file named behind key=, @ or <",
        "drop `token=`, keep the rest",
        "the flag (password=) is gone",
        "it reads api_key=.",
    ],
)
def test_punctuation_after_a_bare_name_does_not_block(text):
    result = redact(text, literals=[])
    assert not result.blocked
    assert {f.severity for f in result.findings} == {Severity.HIGH}


@pytest.mark.parametrize("text", ["token=,.", "password=;"])
def test_punctuation_only_value_is_masked_but_does_not_block(text):
    # Even a value that is nothing but one or two closing marks is found and
    # masked in the output; it only stops failing the whole post.
    result = redact(text, literals=[])
    assert not result.blocked
    assert {f.severity for f in result.findings} == {Severity.HIGH}
    assert result.redacted == text.split("=", 1)[0] + "=[REDACTED:secret_assignment]"


@pytest.mark.parametrize(
    "text",
    [
        "password=,x",
        "password=,;.",
        "password=!!",
        "TOKEN=x",
        'password=","',
        "key=,,,",
        "key=,,'",
        # The match ends at the quote; the rest of the value is right behind it.
        'DB_PASSWORD=)"]Zq8xK2mPv7Lw4RtY',
        "DB_PASSWORD=,'}Zq8xK2mPv7Lw4RtY",
    ],
)
def test_other_short_tight_values_still_block(text):
    assert redact(text, literals=[]).blocked


@pytest.mark.parametrize(
    "text",
    [
        # Exact trailing-punctuation examples from the review of this change.
        "api_key=q8Zp2Rt9x,",
        "password=Sup3rS3cret)",
        "password=Abc123.",
        "password=Abc123)",
    ],
)
@pytest.mark.parametrize("suffix", ["", " ", "\n"])
def test_credential_with_trailing_punctuation_still_blocks(
    text, suffix, tmp_path, capsys
):
    text += suffix
    result = redact(text, literals=[])
    assert result.blocked
    assert any(f.severity == Severity.CRITICAL for f in result.findings)
    name = text.split("=", 1)[0]
    assert result.redacted == name + "=[REDACTED:secret_assignment]" + suffix

    # Exercise the actual publication CLI too: blocked input emits no artifact.
    source = tmp_path / "input.txt"
    source.write_text(text)
    assert main([str(source), "--no-env-secrets"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "artifact blocked" in captured.err
