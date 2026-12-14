from __future__ import annotations

import re
from collections.abc import Callable

PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "private_key",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S),
    ),
    ("github_token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("api_key", re.compile(r"\b(?:sk-ant-[A-Za-z0-9_-]{20,}|sk-(?:proj-)?[A-Za-z0-9_-]{32,}|gsk_[A-Za-z0-9]{32,}|AIza[0-9A-Za-z_-]{35})")),
    ("url_credentials", re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)")),
]

PAIR = re.compile(
    r"(?i)\b((?:aws_secret_access_key|[a-z0-9_]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|auth))"
    r"[\"']?\s*[:=]\s*[\"']?)((?![<$*\[])[^\s\"',;]{4,})"
)
MASKED = re.compile(r"^(?:\*+|\[REDACTED:[a-z_]+\]|<[^>]*>|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|true|false|null|none)$", re.I)


def redact(text: str) -> tuple[str, list[str]]:
    kinds: list[str] = []

    def sub(kind: str) -> Callable[[re.Match[str]], str]:
        def replace(_: re.Match[str]) -> str:
            kinds.append(kind)
            return f"[REDACTED:{kind}]"

        return replace

    for kind, pattern in PATTERNS:
        text = pattern.sub(sub(kind), text)

    def pair(match: re.Match[str]) -> str:
        if MASKED.match(match.group(2)):
            return match.group(0)
        kinds.append("secret_value")
        return f"{match.group(1)}[REDACTED:secret_value]"

    text = PAIR.sub(pair, text)
    return text, kinds
