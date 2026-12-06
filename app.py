"""HTTP dashboard and container checks for the Oracle VM monitor."""

import base64
import binascii
import hmac
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen

import incident_store as store
import service_monitor
import study
import study_worker
from study_google import validate_credentials

ROOT = Path(__file__).resolve().parent
REVISION = os.environ.get("HUB_REVISION", "local")
PORT = int(os.environ.get("HUB_PORT", "8740"))
BIND = os.environ.get("HUB_BIND", "127.0.0.1")
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
    "/study": ("study.html", "text/html; charset=utf-8"),
    "/study.js": ("study.js", "text/javascript; charset=utf-8"),
    "/study.css": ("study.css", "text/css; charset=utf-8"),
}


class Handler(BaseHTTPRequestHandler):
    credential = b""

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, format, *args):
        pass

    def respond(self, status, data, content_type="application/json; charset=utf-8", extra_headers=None):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'",
        )
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        scheme, _, encoded = self.headers.get("Authorization", "").partition(" ")
        if scheme.lower() == "basic":
            try:
                if hmac.compare_digest(base64.b64decode(encoded, validate=True), self.credential):
                    return True
            except (ValueError, binascii.Error):
                pass
        self.respond(
            401, {"error": "Sign in as admin with your dashboard password."},
            extra_headers={"WWW-Authenticate": 'Basic realm="Automation Hub", charset="UTF-8"'},
        )
        return False

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/healthz":
            try:
                with store.database() as conn:
                    conn.execute("SELECT id FROM monitor WHERE id = 1").fetchone()
            except sqlite3.Error:
                self.respond(503, {"status": "unavailable"})
            else:
                self.respond(200, {"status": "ok", "revision": REVISION})
            return
        if not self.authorized():
            return
        if path in STATIC:
            filename, content_type = STATIC[path]
            self.respond(200, (ROOT / "web" / filename).read_bytes(), content_type)
        elif path == "/api/monitor":
            self.respond(200, store.dashboard() | {"revision": REVISION})
        elif path == "/api/study":
            with study.database(store.DB) as conn:
                self.respond(200, study.dashboard(conn, store.DB) | {
                    "running": bool(study.get(conn, "running")), "queued": bool(study.get(conn, "requested")),
                    "worker_error": study.get(conn, "worker_error", ""),
                    "worker_online": time.time() - study.get(conn, "worker_heartbeat", 0) < study_worker.HEARTBEAT_MAX_AGE,
                })
        elif match := re.fullmatch(r"/api/incidents/([1-9][0-9]{0,17})", path):
            incident = store.incident_detail(int(match[1]))
            self.respond(200 if incident else 404, incident or {"error": "Incident not found."})
        else:
            self.respond(404, {"error": "Not found."})

    def do_POST(self):
        if not self.authorized():
            return
        if self.headers.get("X-Automation-Hub") != "1" or self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
            self.respond(403, {"error": "This action must be requested from the dashboard."})
            return
        path = urlsplit(self.path).path
        if path.startswith("/api/study/"):
            self.study_post(path.removeprefix("/api/study/"))
            return
        if self.headers.get("Content-Length", "0") != "0" or self.headers.get("Transfer-Encoding"):
            self.respond(400, {"error": "Unexpected request body."})
            return
        if path == "/api/monitor/check":
            self.respond(202, {"queued": store.request_scan()})
        elif match := re.fullmatch(r"/api/incidents/([1-9][0-9]{0,17})/(approve|decline|acknowledge)", path):
            status = store.decide(int(match[1]), match[2])
            responses = {
                200: {"status": "recorded"}, 404: {"error": "Incident not found."},
                409: {"error": "This incident no longer accepts that decision. Refresh the dashboard."},
            }
            self.respond(status, responses[status])
        elif match := re.fullmatch(r"/api/notifications/read/([1-9][0-9]{0,17})", path):
            store.mark_read(int(match[1]))
            self.respond(200, {"status": "recorded"})
        else:
            self.respond(404, {"error": "Not found."})

    def study_post(self, action):
        if action not in {"setup", "google", "run", "add", "item"}:
            self.respond(404, {"error": "Not found."})
            return
        header = self.headers.get("Content-Length", "0")
        if (self.headers.get("Transfer-Encoding") or not re.fullmatch(r"[0-9]{1,6}", header)
                or not 2 <= int(header) <= 32000 or self.headers.get_content_type() != "application/json"):
            self.respond(400, {"error": "Send a JSON object under 32 KB."})
            return
        now = datetime.now(timezone.utc)
        try:
            payload = json.loads(self.rfile.read(int(header)))
            if not isinstance(payload, dict):
                raise ValueError("Send a JSON object.")
        except (ValueError, OSError):
            self.respond(400, {"error": "Could not read the setup request."})
            return
        try:
            with study.database(store.DB) as conn:
                conn.execute("BEGIN IMMEDIATE")
                if action == "setup":
                    study.save_preferences(conn, store.DB, payload)
                elif action == "google":
                    secrets = study.runtime(store.DB)
                    study.save_runtime(store.DB, secrets | {"google": validate_credentials(payload)})
                elif action == "add":
                    study.add_item(conn, payload, now)
                elif action == "item":
                    study.edit_item(conn, payload, now)
                if action in {"run", "add", "item"}:
                    study.put(conn, "requested", True)
        except ValueError as error:
            self.respond(400, {"error": str(error)})
            return
        except (sqlite3.Error, OSError):
            self.respond(503, {"error": "Study planner storage is temporarily unavailable."})
            return
        self.respond(202 if action == "run" else 200, {"saved": True})


def web():
    password = os.environ.get("DASHBOARD_PASSWORD", "")
    if len(password) < 16:
        raise ValueError("Set DASHBOARD_PASSWORD to at least 16 characters")
    Handler.credential = f"admin:{password}".encode()
    with ThreadingHTTPServer((BIND, PORT), Handler) as server:
        print(f"Dashboard listening on port {PORT} ({REVISION})", flush=True)
        server.serve_forever()


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else "validate"
    if command == "validate":
        from icalendar import Calendar

        Calendar.from_ical("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n")
        for filename, _ in STATIC.values():
            if not (ROOT / "web" / filename).is_file():
                raise ValueError(f"Missing dashboard asset: {filename}")
        print("Validated the incident monitor, study planner, and dashboard.")
        return
    if command == "web-health":
        with urlopen(f"http://127.0.0.1:{PORT}/healthz", timeout=2):
            return
    if command == "worker-health":
        if not store.DB.is_file():
            raise SystemExit(1)
        with store.database() as conn:
            beat = conn.execute("SELECT heartbeat FROM monitor WHERE id = 1").fetchone()
        healthy = beat and beat[0] and time.time() - beat[0] < service_monitor.HEARTBEAT_MAX_AGE
        raise SystemExit(0 if healthy else 1)
    if command == "study-health":
        raise SystemExit(0 if study_worker.healthy(store.DB) else 1)
    if command not in {"web", "worker", "study-worker"}:
        raise ValueError("Use validate, web, worker, study-worker, or a health check command")
    if command in {"web", "study-worker"}:
        study.initialize(store.DB)
    if command == "study-worker":
        study_worker.worker(store.DB)
        return
    store.initialize()
    if command == "web":
        web()
    else:
        service_monitor.worker()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, sqlite3.Error) as error:
        print(error, file=sys.stderr)
        raise SystemExit(1) from None
