from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

from .redact import redact

KEPT_HEADERS = ("content-type", "retry-after", "x-ratelimit-remaining", "x-ratelimit-reset")
DROPPED_KEYS = frozenset({"email", "node_id", "gravatar_id", "avatar_url"})
MAX_LOG_LINES = 3000
EMAIL = re.compile(
    r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9\-]{1,63}(?:\.[A-Za-z0-9\-]{1,63}){0,8}\.[A-Za-z]{2,24}\b"
)
SECRET = re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat|ctm)_[A-Za-z0-9_]{10,}")


def scrub_text(text: str) -> str:
    return redact(SECRET.sub("<redacted-token>", EMAIL.sub("<email>", text)))[0]


def request_key(request: httpx.Request) -> str:
    params = sorted(request.url.params.multi_items())
    query = f"?{urlencode(params)}" if params else ""
    return f"{request.method} {request.url.path}{query}"


def scrub(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items() if k not in DROPPED_KEYS}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    if isinstance(value, str):
        return scrub_text(value)
    return value


class RecordingTransport(httpx.AsyncBaseTransport):
    def __init__(self, api_host: str, inner: httpx.AsyncBaseTransport | None = None) -> None:
        self.api_host = api_host
        self.inner = inner or httpx.AsyncHTTPTransport()
        self.entries: dict[str, dict[str, Any]] = {}
        self._redirects: dict[str, str] = {}
        self._pending: set[str] = set()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        pending = request_key(request) if request.url.host == self.api_host else self._redirects.get(str(request.url))
        if pending:
            self._pending.add(pending)
        response = await self.inner.handle_async_request(request)
        body = await response.aread()
        if pending:
            self._pending.discard(pending)
        if request.url.host == self.api_host:
            key = request_key(request)
            if response.status_code in (301, 302, 303, 307, 308) and "location" in response.headers:
                self._redirects[response.headers["location"]] = key
            else:
                self.entries[key] = self._entry(response, body)
        else:
            key = self._redirects.pop(str(request.url), None)
            if key is not None:
                self.entries[key] = self._entry(response, body)
        headers = [(k, v) for k, v in response.headers.multi_items() if k.lower() not in ("content-encoding", "content-length")]
        return httpx.Response(response.status_code, headers=headers, content=body, request=request)

    @staticmethod
    def _entry(response: httpx.Response, body: bytes) -> dict[str, Any]:
        headers = {k: response.headers[k] for k in KEPT_HEADERS if k in response.headers}
        content_type = response.headers.get("content-type", "")
        if "json" in content_type:
            return {"status": response.status_code, "headers": headers, "json": json.loads(body or b"null")}
        text = body.decode("utf-8", errors="replace")
        lines = text.splitlines()
        if len(lines) > MAX_LOG_LINES:
            text = "\n".join(lines[-MAX_LOG_LINES:]) + "\n"
        return {"status": response.status_code, "headers": headers, "text": text}

    def save(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        manifest: dict[str, dict[str, Any]] = {key: {"timeout": True} for key in sorted(self._pending)}
        for index, (key, entry) in enumerate(sorted(self.entries.items())):
            name = f"{index:02d}.{'json' if 'json' in entry else 'log'}"
            payload = json.dumps(scrub(entry["json"]), indent=2) + "\n" if "json" in entry else scrub_text(entry["text"])
            (directory / name).write_text(payload, encoding="utf-8")
            manifest[key] = {"status": entry["status"], "headers": entry["headers"], "file": name}
        (directory / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def replay_responses(directory: Path) -> dict[str, httpx.Response]:
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    responses: dict[str, httpx.Response] = {}
    for key, meta in manifest.items():
        if meta.get("timeout"):
            continue
        content = (directory / meta["file"]).read_bytes()
        responses[key] = httpx.Response(meta["status"], headers=meta["headers"], content=content)
    return responses


def recorded_timeouts(directory: Path) -> set[str]:
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    return {key for key, meta in manifest.items() if meta.get("timeout")}


class ReplayTransport(httpx.AsyncBaseTransport):
    def __init__(self, directory: Path) -> None:
        self.responses = replay_responses(directory)
        self.timeouts = recorded_timeouts(directory)
        self.unmatched: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        key = request_key(request)
        if key in self.timeouts:
            raise httpx.ReadTimeout("recorded timeout", request=request)
        recorded = self.responses.get(key)
        if recorded is None:
            self.unmatched.append(key)
            return httpx.Response(599, json={"message": f"not recorded: {key}"}, request=request)
        return httpx.Response(recorded.status_code, headers=recorded.headers, content=recorded.content, request=request)
