"""Small Redis list queue with a synchronous fallback.

Run a worker with python -m apps.core.jobs. Only handlers registered by the
application are executed; jobs never name arbitrary Python functions.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import threading
import time
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from apps.core.redis_cache import connect_redis, decode, redis_url

logger = logging.getLogger(__name__)

QUEUE_KEY = "puchoo:jobs"
Handler = Callable[[Any], Any]
_handlers: dict[str, Handler] = {}
_lock = threading.RLock()


def register(job_type: str, handler: Handler | None = None) -> Any:
    """Register a handler, either directly or as a decorator."""

    if not isinstance(job_type, str) or not job_type:
        raise ValueError("Job type must be a non-empty string.")

    def add(fn: Handler) -> Handler:
        with _lock:
            _handlers[job_type] = fn
        return fn

    return add(handler) if handler is not None else add


def get_handler(job_type: str) -> Handler | None:
    with _lock:
        return _handlers.get(job_type)


@register("ping")
def _ping(payload: Any) -> dict[str, Any]:
    """Harmless job used to check that a worker can process the queue."""

    return {"pong": True}


def _run_handler(job: dict[str, Any]) -> dict[str, Any]:
    job_id = job["id"]
    try:
        handler = get_handler(job["type"])
        if handler is None:
            raise LookupError("Unknown job type.")
        result = handler(job["payload"])
    except Exception as exc:
        logger.warning("job_failed id=%s type=%s", job_id, type(exc).__name__)
        return {"id": job_id, "status": "failed", "error": type(exc).__name__}
    return {"id": job_id, "status": "completed", "result": result}


def enqueue(job_type: str, payload: Any = None) -> dict[str, Any]:
    """Queue a registered job on Redis, or run it now when Redis is unavailable."""

    if get_handler(job_type) is None:
        raise ValueError("Unknown job type.")
    job = {"id": uuid4().hex, "type": job_type, "payload": payload, "created_at": time.time()}
    url = redis_url()
    if url:
        # Validate before touching Redis so an invalid payload is not mistaken
        # for a connection failure.
        encoded = json.dumps(job, ensure_ascii=False)
        client = None
        try:
            client = connect_redis(url)
            client.lpush(QUEUE_KEY, encoded)
            return {"id": job["id"], "status": "queued"}
        except Exception as exc:
            logger.warning("job_queue_unavailable type=%s; running job inline", type(exc).__name__)
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
    return _run_handler(job)


def _parse_job(raw: Any) -> dict[str, Any]:
    job = json.loads(decode(raw))
    if (
        not isinstance(job, dict)
        or not isinstance(job.get("id"), str)
        or not isinstance(job.get("type"), str)
        or "payload" not in job
    ):
        raise ValueError("Invalid job.")
    return job


def work_once(client: Any, *, timeout: int = 1) -> dict[str, Any] | None:
    """Take and run one job. Return None when the queue wait times out."""

    item = client.brpop([QUEUE_KEY], timeout=max(1, int(timeout)))
    if not item:
        return None
    try:
        job = _parse_job(item[1])
    except (ValueError, TypeError, IndexError, RecursionError) as exc:
        logger.warning("job_discarded type=%s", type(exc).__name__)
        return {"id": None, "status": "failed", "error": type(exc).__name__}
    result = _run_handler(job)
    if result["status"] == "completed":
        logger.info("job_completed id=%s", job["id"])
    return result


def run_worker(
    client: Any = None,
    *,
    stop_event: threading.Event | None = None,
    burst: bool = False,
) -> int:
    """Process jobs until stopped. In burst mode, exit when the queue is empty."""

    url = redis_url()
    if client is None and not url:
        logger.error("job_worker_not_configured; set PUCHOO_REDIS_URL or REDIS_URL")
        return 2
    stop = stop_event or threading.Event()
    logger.info("job_worker_started")
    try:
        while not stop.is_set():
            try:
                if client is None:
                    # The blocking pop waits one second; allow the socket a
                    # little longer so an empty queue is not a timeout error.
                    client = connect_redis(url, socket_timeout=3.0)
                result = work_once(client, timeout=1)
                if burst and result is None:
                    return 0
            except Exception as exc:
                logger.warning("job_worker_redis_error type=%s", type(exc).__name__)
                if burst:
                    return 1
                stop.wait(2.0)
        return 0
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        logger.info("job_worker_stopped")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Puchoo.si Redis job worker.")
    parser.add_argument("--burst", action="store_true", help="Exit when the queue is empty.")
    parser.add_argument("--ping", action="store_true", help="Send a harmless ping job and exit.")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    from apps.core.data_privacy import install_log_redaction

    install_log_redaction()

    # Load the same root and backend .env files as the API.
    from dotenv import dotenv_values

    root = Path(__file__).resolve().parents[2]
    merged: dict[str, str] = {}
    for env_path in (root / ".env", root / "backend" / ".env"):
        for key, value in dotenv_values(env_path).items():
            if value is not None:
                merged[key] = value
    for key, value in merged.items():
        os.environ.setdefault(key, value)

    if args.ping:
        result = enqueue("ping", {})
        print(json.dumps(result))
        return 0 if result["status"] != "failed" else 1

    stop = threading.Event()

    def request_stop(signum: int, frame: Any) -> None:
        stop.set()

    previous = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        previous[sig] = signal.signal(sig, request_stop)
    try:
        return run_worker(stop_event=stop, burst=args.burst)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    raise SystemExit(main())
