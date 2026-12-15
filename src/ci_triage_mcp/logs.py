from __future__ import annotations

import re

from .models import LogExcerpt
from .redact import redact

TIMESTAMP = re.compile(r"^﻿?\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z ")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
ERROR_MARK = re.compile(r"^##\[error\]")
BOILERPLATE = re.compile(r"^Process completed with exit code \d+\.?$")
EXCEPTION = re.compile(r"\b\w*(?:Error|Exception)\b:?")
EXCEPTION_WITH_MESSAGE = re.compile(r"\b\w*(?:Error|Exception|ERROR|Error)\b:\s+\S")
RAISE = re.compile(r"^\s*raise\b")
ADDRESS = re.compile(r"\b0x[0-9a-fA-F]+\b")
ERROR_HINT = re.compile(
    r"(?:^\(fail\) |^error: |^\s*\u25cf |\bERROR\b|\bFAILED\b|\b\w*(?:Error|Exception)\b|Traceback \(most recent call last\)|npm ERR!|exit code [1-9])"
)
STEP_START = re.compile(r"^##\[group\]Run (.*)$")
HEX = re.compile(r"\b[0-9a-f]{7,40}\b")
NUMBER = re.compile(r"(?<![\w\-])\d+(?:\.\d+)?(?![\w\-])")
PATHISH = re.compile(r"(?:/[\w.\-]+){2,}")
DECORATION = re.compile(r"^[_=\-*\s]{3,}|[_=\-*\s]{3,}$")
PYTEST_PREFIX = re.compile(r"^(?:E\s+|FAILED\s+\S+\s+-\s+|ERROR\s+\S+\s+-\s+|\(fail\)\s+|\u25cf\s+)")
DURATION = re.compile(r"\s*\[\d+(?:\.\d+)?\s*m?s\]$")
TEST_NAME = re.compile(r"^(?:\(fail\) |\s*\u25cf )")


def clean_line(line: str) -> str:
    return ANSI.sub("", TIMESTAMP.sub("", line)).rstrip()


def _error_lines(lines: list[str], marked: list[int], start: int, end: int) -> list[str]:
    out: list[str] = []
    for i in marked:
        text = ERROR_MARK.sub("", lines[i]).strip()
        if text and not BOILERPLATE.match(text):
            out.append(text)
    for i in range(start, end):
        text = DECORATION.sub("", lines[i]).strip()
        if text and not ERROR_MARK.match(text) and ERROR_HINT.search(text):
            out.append(text)
    for i in marked:
        text = ERROR_MARK.sub("", lines[i]).strip()
        if BOILERPLATE.match(text):
            out.append(text)
    seen: set[str] = set()
    unique = [t for t in out if not (t in seen or seen.add(t))]
    return unique[:10]


def trim_log(
    raw_lines: list[str],
    total_lines: int | None = None,
    already_truncated: bool = False,
    total_bytes: int | None = None,
    context_before: int = 40,
    context_after: int = 10,
    max_chars: int = 12_000,
) -> LogExcerpt:
    lines = [clean_line(line) for line in raw_lines]
    marked = [i for i, line in enumerate(lines) if ERROR_MARK.match(line)]
    anchors = marked or [i for i, line in enumerate(lines) if ERROR_HINT.search(line)]
    if anchors:
        first = anchors[0]
        step_start = next((i for i in range(first, -1, -1) if STEP_START.match(lines[i])), None)
        start = max(0, first - context_before)
        if step_start is not None and first - step_start <= context_before * 3:
            start = min(start, step_start)
        end = min(len(lines), anchors[-1] + context_after + 1)
    else:
        start, end = max(0, len(lines) - (context_before + context_after)), len(lines)
    window = lines[start:end]
    excerpt = "\n".join(window)
    truncated = already_truncated or len(window) < len(lines)
    if len(excerpt) > max_chars:
        excerpt = "...\n" + excerpt[-max_chars:]
        truncated = True
    excerpt, kinds = redact(excerpt)
    errors = [redact(line)[0] for line in (_error_lines(lines, marked, start, end) if anchors else [])]
    return LogExcerpt(
        error_lines=errors,
        excerpt=excerpt,
        redactions=len(kinds),
        total_bytes=total_bytes,
        total_lines=total_lines if total_lines is not None else len(raw_lines),
        truncated=truncated,
    )


def _normalise(text: str) -> str:
    text = DURATION.sub("", PYTEST_PREFIX.sub("", text.strip()))
    text = ADDRESS.sub(" ", text)
    text = PATHISH.sub(" ", text)
    text = HEX.sub(" ", text)
    text = NUMBER.sub(" ", text)
    text = re.sub(r"[^\w\s.:'\-]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def error_signature(error_lines: list[str]) -> str | None:
    candidates = [line for line in error_lines if line.strip() and not BOILERPLATE.match(line.strip())]
    def rank(line: str) -> int:
        if TEST_NAME.match(line):
            return -1
        if RAISE.match(line):
            return 3
        if EXCEPTION_WITH_MESSAGE.search(line):
            return 0
        if EXCEPTION.search(line):
            return 1
        return 2

    candidates.sort(key=rank)
    for line in candidates:
        text = _normalise(line)
        if len(text) >= 8:
            return text[:120].rstrip()
    return None


def shorten(excerpt: LogExcerpt, max_chars: int, max_error_lines: int = 10) -> LogExcerpt:
    text = excerpt.excerpt
    cut = len(text) > max_chars
    if cut:
        text = "...\n" + text[-max_chars:].split("\n", 1)[-1]
    return excerpt.model_copy(
        update={"excerpt": text, "truncated": excerpt.truncated or cut, "error_lines": excerpt.error_lines[:max_error_lines]}
    )
