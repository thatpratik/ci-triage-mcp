from __future__ import annotations

import pytest

from ci_triage_mcp.logs import trim_log
from ci_triage_mcp.redact import redact

GHP = "gh" + "p_" + "R8yq3vX2mT6pL0wZ9cN4bF7hJ1kD5sA3eQ8u"
PAT = "github" + "_pat_" + "11ABCDEFG0aBcDeFgHiJkL_" + "x" * 59
GHO = "gh" + "o_" + "16C7e42F292c6912E7710c838347Ae178B4a"
AWS_ID = "AKIA" + "IOSFODNN7EXAMPLE"
AWS_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCY" + "EXAMPLEKEY"
JWT = "eyJ" + "hbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJ" + "zdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
KEY_BLOCK = "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIEpAIBAAKCAQEA0Z3VS5JJcds3xfn\n/ygWyF8PbnGy0AHB7MaDl4R\n-----END RSA " + "PRIVATE KEY-----"


@pytest.mark.parametrize(
    ("line", "kind", "leak"),
    [
        (f"remote: Invalid username or password. token={GHP}", "github_token", GHP),
        (f"export GH_TOKEN={PAT}", "github_token", PAT),
        (f"Using {GHO} for checkout", "github_token", GHO),
        (f"aws configure set aws_access_key_id {AWS_ID}", "aws_access_key", AWS_ID),
        (f"AWS_SECRET_ACCESS_KEY={AWS_SECRET}", "secret_value", AWS_SECRET),
        (f"Authorization: Bearer {JWT}", "jwt", JWT),
        ("DB_PASSWORD=hunter2-prod-2026 psql -h db", "secret_value", "hunter2-prod-2026"),
        ('{"client_secret": "s3cr3t-value-123"}', "secret_value", "s3cr3t-value-123"),
        ("git clone https://deploy:Pa55word@git.example.com/repo.git", "url_credentials", "Pa55word"),
    ],
)
def test_secrets_are_redacted_with_their_kind(line: str, kind: str, leak: str) -> None:
    text, kinds = redact(line)
    assert leak not in text
    assert f"[REDACTED:{kind}]" in text
    assert kind in kinds


def test_private_key_block_is_redacted_whole_even_when_cut_off() -> None:
    text, kinds = redact(f"key:\n{KEY_BLOCK}\nafter")
    assert "MIIEpAIB" not in text and text.endswith("[REDACTED:private_key]\nafter")
    cut, _ = redact("-----BEGIN OPENSSH " + "PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA")
    assert cut == "[REDACTED:private_key]"


@pytest.mark.parametrize(
    "line",
    [
        "token: ***",
        "password=${{ secrets.DB_PASSWORD }}",
        "GITHUB_TOKEN=$GITHUB_TOKEN",
        "api_key: <your key>",
        "E   AssertionError: assert parse_token(value) is None",
        "secret_scanning: true",
    ],
)
def test_masked_or_harmless_text_is_left_alone(line: str) -> None:
    assert redact(line) == (line, [])


def test_trim_log_redacts_excerpt_and_error_lines() -> None:
    lines = ["##[group]Run ./deploy.sh", f"curl -H 'Authorization: token {GHP}' https://api.github.com", f"##[error]Bad credentials for {GHP}"]
    excerpt = trim_log(lines)
    assert GHP not in excerpt.excerpt and GHP not in " ".join(excerpt.error_lines)
    assert excerpt.redactions == 2
    assert excerpt.error_lines == ["Bad credentials for [REDACTED:github_token]"]
