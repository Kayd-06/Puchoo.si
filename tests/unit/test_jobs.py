"""Background job queue tests with synthetic data and no Redis server."""

from __future__ import annotations

import json
import logging
import subprocess
import sys

import pytest

from apps.core import jobs
from tests.unit.redis_fakes import CLIENT_KINDS, FakeRedisClient, make_client


@pytest.fixture(autouse=True)
def isolated_jobs(monkeypatch):
    monkeypatch.delenv("PUCHOO_REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setattr(jobs, "_handlers", dict(jobs._handlers))


@pytest.fixture(params=CLIENT_KINDS)
def client(request, monkeypatch):
    instance = make_client(request.param)
    monkeypatch.setenv("PUCHOO_REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setattr(jobs, "connect_redis", lambda url, **kwargs: instance)
    return instance


def test_runs_inline_when_redis_is_not_configured(monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("Redis should not be contacted")

    monkeypatch.setattr(jobs, "connect_redis", unexpected)
    seen = []

    @jobs.register("double")
    def double(payload):
        seen.append(payload)
        return payload["n"] * 2

    result = jobs.enqueue("double", {"n": 3})
    assert result["status"] == "completed"
    assert result["id"]
    assert result["result"] == 6
    assert seen == [{"n": 3}]


def test_queues_job_and_worker_processes_it(client):
    seen = []
    jobs.register("record", lambda payload: seen.append(payload) or "done")

    first = jobs.enqueue("record", {"text": "नमस्ते"})
    second = jobs.enqueue("ping", {})
    assert first["status"] == "queued"
    assert first["id"] != second["id"]
    assert seen == []
    assert client.llen(jobs.QUEUE_KEY) == 2

    result = jobs.work_once(client)
    assert result == {"id": first["id"], "status": "completed", "result": "done"}
    assert seen == [{"text": "नमस्ते"}]

    assert jobs.run_worker(client, burst=True) == 0
    assert client.llen(jobs.QUEUE_KEY) == 0


def test_unreachable_redis_runs_inline(monkeypatch, caplog):
    monkeypatch.setenv("REDIS_URL", "redis://:synthetic-password@localhost:6379/0")

    def fail(url, **kwargs):
        raise ConnectionError(url)

    monkeypatch.setattr(jobs, "connect_redis", fail)
    with caplog.at_level(logging.WARNING):
        result = jobs.enqueue("ping", {})
    assert result["status"] == "completed"
    assert result["result"] == {"pong": True}
    assert "ConnectionError" in caplog.text
    assert "synthetic-password" not in caplog.text


def test_handler_failure_is_logged_without_payload(client, caplog):
    def fail(payload):
        raise RuntimeError("private synthetic detail")

    jobs.register("fail", fail)
    queued = jobs.enqueue("fail", {"value": "private synthetic payload"})
    with caplog.at_level(logging.WARNING):
        result = jobs.work_once(client)
    assert result == {"id": queued["id"], "status": "failed", "error": "RuntimeError"}
    assert "RuntimeError" in caplog.text
    assert "private synthetic" not in caplog.text


def test_inline_failure_is_not_retried():
    calls = []

    def fail(payload):
        calls.append(1)
        raise ValueError("synthetic")

    jobs.register("fail", fail)
    assert jobs.enqueue("fail")["status"] == "failed"
    assert calls == [1]


def test_bad_jobs_are_discarded_and_worker_continues():
    client = FakeRedisClient()
    client.lpush(jobs.QUEUE_KEY, "not json")
    client.lpush(jobs.QUEUE_KEY, json.dumps({"id": "x", "type": "unknown", "payload": None}))
    client.lpush(jobs.QUEUE_KEY, json.dumps({"id": "y", "type": "ping", "payload": None}))

    assert jobs.work_once(client)["status"] == "failed"
    assert jobs.work_once(client)["error"] == "LookupError"
    assert jobs.work_once(client)["status"] == "completed"
    assert jobs.work_once(client) is None
    with pytest.raises(ValueError):
        jobs.enqueue("unknown", {})


def test_worker_rejects_invalid_queued_payload(client):
    with pytest.raises(TypeError):
        jobs.enqueue("ping", object())
    assert client.llen(jobs.QUEUE_KEY) == 0


def test_worker_requires_redis_configuration():
    assert jobs.run_worker(burst=True) == 2


def test_worker_module_entrypoint():
    result = subprocess.run(
        [sys.executable, "-m", "apps.core.jobs", "--help"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0
    assert "--burst" in result.stdout
