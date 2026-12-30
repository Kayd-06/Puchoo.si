"""Small in-memory stand-in for redis-py used by unit tests (no server needed)."""

from __future__ import annotations

import importlib.util
import re


class FakeRedisClient:
    def __init__(self) -> None:
        self.data: dict[str, object] = {}
        self.expires: dict[str, float] = {}
        self.now = 0.0
        self.commands: list[tuple] = []
        self.broken = False

    def _check(self, name: str, *args: object) -> None:
        self.commands.append((name, *args))
        if self.broken:
            raise ConnectionError("synthetic Redis failure")

    def advance(self, seconds: float) -> None:
        self.now += seconds
        for key, deadline in list(self.expires.items()):
            if deadline <= self.now:
                self.data.pop(key, None)
                self.expires.pop(key, None)

    def _alive(self, key: str) -> bool:
        if key in self.expires and self.expires[key] <= self.now:
            self.data.pop(key, None)
            self.expires.pop(key, None)
        return key in self.data

    def ping(self) -> bool:
        self._check("ping")
        return True

    def close(self) -> None:
        pass

    def get(self, key: str):
        self._check("get", key)
        return self.data.get(key) if self._alive(key) else None

    def set(self, key: str, value: object, ex: int | None = None):
        self._check("set", key, value, ex)
        self.data[key] = str(value)
        self.expires.pop(key, None)
        if ex is not None:
            self.expires[key] = self.now + ex
        return True

    def setex(self, key: str, seconds: int, value: object):
        self._check("setex", key, seconds, value)
        if not isinstance(seconds, int) or seconds < 1:
            raise ValueError("invalid expire time")
        self.data[key] = str(value)
        self.expires[key] = self.now + seconds
        return True

    def expire(self, key: str, seconds: int) -> bool:
        self._check("expire", key, seconds)
        if not self._alive(key):
            return False
        self.expires[key] = self.now + seconds
        return True

    def ttl(self, key: str) -> int:
        if not self._alive(key):
            return -2
        if key not in self.expires:
            return -1
        return int(self.expires[key] - self.now)

    def delete(self, *keys: str) -> int:
        self._check("delete", *keys)
        count = 0
        for key in keys:
            if self._alive(key):
                self.data.pop(key, None)
                count += 1
            self.expires.pop(key, None)
        return count

    def scan_iter(self, match: str = "*", count: int | None = None):
        self._check("scan_iter", match)
        regex = []
        i = 0
        while i < len(match):
            char = match[i]
            if char == chr(92) and i + 1 < len(match):
                i += 1
                regex.append(re.escape(match[i]))
            elif char == "*":
                regex.append(".*")
            elif char == "?":
                regex.append(".")
            elif char == "[":
                end = match.find("]", i + 1)
                if end == -1:
                    regex.append(re.escape(char))
                else:
                    regex.append(match[i:end + 1])
                    i = end
            else:
                regex.append(re.escape(char))
            i += 1
        compiled = re.compile("".join(regex), re.DOTALL)
        for key in list(self.data):
            if self._alive(key) and compiled.fullmatch(key):
                yield key

    def keys(self, *args, **kwargs):
        raise AssertionError("KEYS must never be used")

    def flushdb(self, *args, **kwargs):
        raise AssertionError("FLUSHDB must never be used")

    def flushall(self, *args, **kwargs):
        raise AssertionError("FLUSHALL must never be used")

    def incr(self, key: str) -> int:
        self._check("incr", key)
        value = int(self.data[key]) + 1 if self._alive(key) else 1
        self.data[key] = str(value)
        return value

    def lpush(self, key: str, *values: str) -> int:
        self._check("lpush", key, *values)
        items = self.data.setdefault(key, [])
        assert isinstance(items, list)
        for value in values:
            items.insert(0, value)
        return len(items)

    def brpop(self, keys, timeout: int = 0):
        if isinstance(keys, str):
            keys = [keys]
        self._check("brpop", tuple(keys), timeout)
        for key in keys:
            if self._alive(key):
                items = self.data[key]
                assert isinstance(items, list)
                if items:
                    value = items.pop()
                    if not items:
                        self.data.pop(key, None)
                    return key, value
        return None

    def llen(self, key: str) -> int:
        self._check("llen", key)
        if not self._alive(key):
            return 0
        items = self.data[key]
        assert isinstance(items, list)
        return len(items)


HAS_FAKEREDIS = importlib.util.find_spec("fakeredis") is not None
CLIENT_KINDS = ["fake", "fakeredis"]


def make_client(kind: str):
    if kind == "fakeredis":
        import pytest

        fakeredis = pytest.importorskip("fakeredis")
        return fakeredis.FakeRedis(decode_responses=True)
    return FakeRedisClient()
