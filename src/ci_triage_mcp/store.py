from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Protocol

import anyio


class Store(Protocol):
    async def get(self, key: str) -> dict[str, Any] | None: ...

    async def put(self, key: str, value: dict[str, Any], ttl_s: int | None = None) -> None: ...

    def lock(self, name: str) -> AsyncIterator[None]: ...

    async def aclose(self) -> None: ...


class MemoryStore:
    def __init__(self) -> None:
        self._data: dict[str, tuple[dict[str, Any], float | None]] = {}
        self._locks: dict[str, anyio.Lock] = {}

    async def get(self, key: str) -> dict[str, Any] | None:
        item = self._data.get(key)
        if item is None:
            return None
        value, expires = item
        if expires is not None and expires < time.time():
            self._data.pop(key, None)
            return None
        return value

    async def put(self, key: str, value: dict[str, Any], ttl_s: int | None = None) -> None:
        self._data[key] = (value, time.time() + ttl_s if ttl_s else None)

    @asynccontextmanager
    async def lock(self, name: str) -> AsyncIterator[None]:
        lock = self._locks.setdefault(name, anyio.Lock())
        async with lock:
            yield

    async def aclose(self) -> None:
        return None


class FileStore(MemoryStore):
    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
            self._data = {k: (v["value"], v.get("expires")) for k, v in raw.items()}

    async def put(self, key: str, value: dict[str, Any], ttl_s: int | None = None) -> None:
        await super().put(key, value, ttl_s)
        now = time.time()
        live = {k: {"value": v, "expires": e} for k, (v, e) in self._data.items() if e is None or e >= now}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(live, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(self.path)


class RedisStore:
    def __init__(self, client: Any, prefix: str = "ci-triage:", lock_timeout_s: float = 30, wait_s: float = 15) -> None:
        self.redis = client
        self.prefix = prefix
        self.lock_timeout_s = lock_timeout_s
        self.wait_s = wait_s

    @classmethod
    def from_url(cls, url: str, **kwargs: Any) -> RedisStore:
        import redis.asyncio

        return cls(redis.asyncio.Redis.from_url(url), **kwargs)

    async def get(self, key: str) -> dict[str, Any] | None:
        raw = await self.redis.get(self.prefix + key)
        return json.loads(raw) if raw else None

    async def put(self, key: str, value: dict[str, Any], ttl_s: int | None = None) -> None:
        await self.redis.set(self.prefix + key, json.dumps(value), ex=ttl_s)

    @asynccontextmanager
    async def lock(self, name: str) -> AsyncIterator[None]:
        lock = self.redis.lock(
            self.prefix + "lock:" + name,
            timeout=self.lock_timeout_s,
            blocking_timeout=self.wait_s,
            thread_local=False,
        )
        if not await lock.acquire():
            raise TimeoutError(f"could not take the lock for {name} within {self.wait_s:.0f}s")
        try:
            yield
        finally:
            await lock.release()

    async def aclose(self) -> None:
        await self.redis.aclose()


def build_store(kind: str, state_dir: Path, redis_url: str | None) -> Store:
    if kind == "redis":
        if not redis_url:
            raise ValueError("CI_TRIAGE_STORE=redis needs CI_TRIAGE_REDIS_URL")
        return RedisStore.from_url(redis_url)
    if kind == "memory":
        return MemoryStore()
    return FileStore(state_dir / "store.json")
