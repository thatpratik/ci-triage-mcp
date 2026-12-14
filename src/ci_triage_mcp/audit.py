from __future__ import annotations

import functools
import inspect
import json
import logging
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

try:
    from opentelemetry import trace

    _tracer = trace.get_tracer("ci_triage_mcp")
except ImportError:
    _tracer = None

LOGGER = logging.getLogger("ci_triage_mcp.audit")
LOGGED_ARGS = ("repo", "run_id", "branch", "status", "state", "limit", "include_logs")


LOGGER.setLevel(logging.INFO)
LOGGER.propagate = False


def configure_audit_log(path: Path | None) -> None:
    if any(getattr(h, "ci_triage_audit", False) for h in LOGGER.handlers):
        return
    handler: logging.Handler = logging.FileHandler(path, encoding="utf-8") if path else logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.ci_triage_audit = True
    LOGGER.addHandler(handler)


def summarise(result: Any) -> dict[str, Any]:
    data = result.model_dump() if isinstance(result, BaseModel) else {}
    unavailable = data.get("unavailable") or []
    entry: dict[str, Any] = {
        "outcome": data.get("outcome") or ("partial" if unavailable else "ok"),
        "unavailable": sorted({f"{u['source']}:{u['reason']}" for u in unavailable}),
    }
    if data.get("idempotency_key"):
        entry["idempotency_key"] = data["idempotency_key"]
    return entry


def audited(
    tool: str,
    fn: Callable[..., Any],
    caller: Callable[[], str],
    scopes: Callable[[], frozenset[str]],
) -> Callable[..., Any]:
    signature = inspect.signature(fn)

    def record(started: float, bound: dict[str, Any], result: Any, error: BaseException | None) -> None:
        entry: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "event": "tool_call",
            "tool": tool,
            "caller": caller(),
            "scopes": sorted(scopes()),
            "args": {k: bound[k] for k in LOGGED_ARGS if bound.get(k) is not None},
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        }
        if error is not None:
            entry.update(outcome="error", error=type(error).__name__)
        else:
            entry.update(summarise(result))
        LOGGER.info(json.dumps(entry, sort_keys=True))

    def bind(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        bound = signature.bind_partial(*args, **kwargs)
        bound.apply_defaults()
        return dict(bound.arguments)

    def span(bound: dict[str, Any]) -> Any:
        if _tracer is None:
            return None
        attrs = {f"ci_triage.{k}": bound[k] for k in ("repo", "run_id") if bound.get(k) is not None}
        return _tracer.start_as_current_span(f"tool {tool}", attributes={"ci_triage.tool": tool, **attrs})

    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            bound = bind(args, kwargs)
            started = time.perf_counter()
            context = span(bound)
            if context is not None:
                context.__enter__()
            result: Any = None
            error: BaseException | None = None
            try:
                result = await fn(*args, **kwargs)
                return result
            except BaseException as exc:
                error = exc
                raise
            finally:
                record(started, bound, result, error)
                if context is not None:
                    context.__exit__(None, None, None)

        return async_wrapper

    @functools.wraps(fn)
    def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
        bound = bind(args, kwargs)
        started = time.perf_counter()
        result: Any = None
        error: BaseException | None = None
        try:
            result = fn(*args, **kwargs)
            return result
        except BaseException as exc:
            error = exc
            raise
        finally:
            record(started, bound, result, error)

    return sync_wrapper
