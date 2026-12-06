import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from study import database, get, put, runtime, settings


ROOT = Path(__file__).resolve().parent
INTERVAL = 15 * 60
HEARTBEAT_MAX_AGE = 25
STOP = False


def _stop(*_):
    global STOP
    STOP = True


def _launch(hub_db):
    env = dict(os.environ, OPS_DB=str(hub_db))
    with subprocess.Popen([sys.executable, str(ROOT / "study_run.py")], env=env) as job:
        deadline = time.monotonic() + 120
        while not STOP and deadline > time.monotonic():
            with database(hub_db) as conn:
                put(conn, "worker_heartbeat", time.time())
            try:
                return job.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
        job.kill()
    return -1


def worker(hub_db):
    signal.signal(signal.SIGTERM, _stop)
    with database(hub_db) as conn:
        if get(conn, "running"):
            put(conn, "running", False)
            put(conn, "worker_error", "The previous run was interrupted. Run sync again to finish.")
    while not STOP:
        now = time.time()
        with database(hub_db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            put(conn, "worker_heartbeat", now)
            config = settings(conn, runtime(hub_db))
            requested = get(conn, "requested", False)
            due = now >= get(conn, "last_start", 0) + INTERVAL
            run = requested or (due and config["automatic"] and config["calendar"])
            if run:
                put(conn, "requested", False)
                put(conn, "running", True)
                put(conn, "last_start", now)
                put(conn, "worker_error", "")
        if not run:
            time.sleep(3)
            continue
        code = _launch(hub_db)
        with database(hub_db) as conn:
            put(conn, "running", False)
            if code == -1:
                put(conn, "worker_error", "The sync timed out or was interrupted. Run sync again to finish.")


def healthy(hub_db):
    with database(hub_db) as conn:
        return time.time() - get(conn, "worker_heartbeat", 0) < HEARTBEAT_MAX_AGE
