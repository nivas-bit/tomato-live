"""Background worker, a separate process. Run with: python -m app.worker"""
import logging
import time

from app.db import pool
from app.dispatch import run_due_jobs, sweep
from app.redis_client import WORKER_HEARTBEAT_KEY, redis_client

log = logging.getLogger("worker")

LOOP_SECONDS = 0.2
SWEEP_SECONDS = 10
HEARTBEAT_TTL_SECONDS = 15


def heartbeat() -> None:
    redis_client.set(WORKER_HEARTBEAT_KEY, int(time.time()), ex=HEARTBEAT_TTL_SECONDS)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    log.info("Worker started")
    next_sweep = 0.0  # so the first sweep happens right away
    with pool:
        while True:
            try:
                heartbeat()
                if time.monotonic() >= next_sweep:
                    sweep()
                    next_sweep = time.monotonic() + SWEEP_SECONDS
                run_due_jobs()
            except Exception as exc:
                # A short Redis or database outage must not kill the worker.
                log.warning("Worker loop failed, retrying: %s", exc)
                time.sleep(1)
            time.sleep(LOOP_SECONDS)


if __name__ == "__main__":
    main()
