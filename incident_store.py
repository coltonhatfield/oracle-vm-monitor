"""Persist service observations, decisions, and notification delivery."""

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

DB = Path(os.environ.get("OPS_DB", "/data/monitor.sqlite3"))
APPROVAL_TTL = 24 * 3600


@contextmanager
def database(write=False):
    conn = sqlite3.connect(DB, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


def initialize():
    DB.parent.mkdir(parents=True, exist_ok=True)
    with database() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS monitor (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                heartbeat REAL, scanned REAL, started REAL, requested INTEGER DEFAULT 0,
                checks TEXT DEFAULT '{}', observer_error TEXT DEFAULT '', delivery TEXT DEFAULT 'dashboard'
            );
            INSERT OR IGNORE INTO monitor (id) VALUES (1);
            CREATE TABLE IF NOT EXISTS incidents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT NOT NULL, service TEXT NOT NULL, label TEXT NOT NULL, kind TEXT NOT NULL,
                status TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, opened REAL NOT NULL,
                updated REAL NOT NULL, expires REAL, evidence TEXT NOT NULL, action TEXT, target TEXT, fault TEXT,
                diagnosis TEXT, guidance TEXT, analysis_source TEXT, result TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS active_incident ON incidents (fingerprint) WHERE active = 1;
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, incident INTEGER NOT NULL,
                label TEXT NOT NULL, message TEXT NOT NULL, created REAL NOT NULL, unread INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, due REAL, delivery TEXT, notification INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS analysis_calls (at REAL NOT NULL);
        """)


def event(conn, item, message, *, notify=False):
    now = time.time()
    push = notify and conn.execute("SELECT delivery FROM monitor WHERE id = 1").fetchone()[0] in ("push", "trouble")
    conn.execute(
        "INSERT INTO events (incident, label, message, created, unread, due, notification) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (item["id"], item["label"], message, now, int(notify), now if push else None, int(notify)),
    )


def transition(conn, item, status, message, *, notify=False, close=False):
    conn.execute(
        "UPDATE incidents SET status = ?, result = ?, updated = ?, active = ? WHERE id = ?",
        (status, message, time.time(), 0 if close else item["active"], item["id"]),
    )
    event(conn, item, message, notify=notify)


def pulse():
    with database(write=True) as conn:
        conn.execute("UPDATE monitor SET heartbeat = ? WHERE id = 1", (time.time(),))


def start_scan(due):
    with database(write=True) as conn:
        meta = conn.execute("SELECT requested FROM monitor WHERE id = 1").fetchone()
        if not due and not meta["requested"]:
            return False
        conn.execute("UPDATE monitor SET started = ?, requested = 0 WHERE id = 1", (time.time(),))
        return True


def request_scan():
    with database(write=True) as conn:
        return conn.execute("UPDATE monitor SET requested = 1 WHERE id = 1 AND requested = 0").rowcount > 0


def note_agent_error():
    with database(write=True) as conn:
        meta = conn.execute("SELECT scanned FROM monitor WHERE id = 1").fetchone()
        conn.execute(
            "UPDATE monitor SET started = NULL, observer_error = 'Cannot connect to the VM host agent.' WHERE id = 1",
        )
        return meta["scanned"] is not None


def findings(checks):
    for service, details in checks.items():
        if details["fault"]:
            yield service, "availability", details
        signals = details["signals"]
        if "unexpected_ssh_login" in signals:
            yield service, "ssh_login", details
        elif signals and (details["state"] != "failed"
                          or {"auth_failures", "security_warning"}.intersection(signals)):
            yield service, "logs", details
        if details["logs"] == "unavailable":
            yield service, "log_coverage", details


def create_incidents(conn, candidates, existing, now):
    for service, kind, data in candidates:
        fingerprint = f"{service}:{kind}"
        if fingerprint in existing:
            row = existing[fingerprint]
            if row["status"] == "pending" and (
                row["target"] != json.dumps(data["target"], sort_keys=True)
                or row["fault"] != data["fault"] or row["action"] != data["action"]
            ):
                transition(conn, row, "review", "The proposed action no longer matches the service state. Review the latest checks.",
                           notify=True)
            continue
        evidence = {"state": data["state"], "detail": data["detail"], "signals": data["signals"]}
        action = data["action"] if kind == "availability" else None
        conn.execute("""
            INSERT INTO incidents
                (fingerprint, service, label, kind, status, opened, updated, evidence, action, target, fault)
            VALUES (?, ?, ?, ?, 'analyzing', ?, ?, ?, ?, ?, ?)
        """, (fingerprint, service, data["label"], kind, now, now, json.dumps(evidence), action,
              json.dumps(data["target"], sort_keys=True) if action else None, data["fault"]))


def record_scan(checks):
    now = time.time()
    candidates = list(findings(checks))
    visible = {
        key: {field: data[field] for field in ("label", "state", "detail", "logs", "signals")}
        for key, data in checks.items()
    }
    present = {f"{service}:{kind}" for service, kind, _ in candidates}
    with database(write=True) as conn:
        existing = {row["fingerprint"]: row for row in conn.execute("SELECT * FROM incidents WHERE active = 1")}
        create_incidents(conn, candidates, existing, now)
        for key, item in existing.items():
            data = checks.get(item["service"])
            if key in present or not data or data["state"] in ("unknown", "checking"):
                continue
            clear = {
                "availability": data["state"] == "healthy",
                "logs": data["logs"] == "read" and (
                    not data["signals"] or "unexpected_ssh_login" in data["signals"]
                ),
                "ssh_login": data["logs"] == "read",
                "log_coverage": data["logs"] == "read",
            }[item["kind"]]
            if not clear:
                continue
            if item["status"] in ("analyzing", "pending", "approved", "review"):
                transition(conn, item, "recovered", "The original condition cleared during monitoring.", close=True)
            else:
                conn.execute("UPDATE incidents SET active = 0 WHERE id = ?", (item["id"],))
        conn.execute(
            "UPDATE monitor SET scanned = ?, started = NULL, observer_error = '', checks = ? WHERE id = 1",
            (now, json.dumps(visible)),
        )
        # Keep the audit for active incidents plus the latest 500 inactive incidents.
        conn.execute("""
            DELETE FROM incidents WHERE id IN (
                SELECT id FROM incidents WHERE active = 0 ORDER BY id DESC LIMIT -1 OFFSET 500
            )
        """)
        conn.execute("DELETE FROM events WHERE incident NOT IN (SELECT id FROM incidents)")
        conn.execute("DELETE FROM analysis_calls WHERE at < ?", (now - 86400,))


def observer_disconnect(details):
    now = time.time()
    with database(write=True) as conn:
        existing = {row["fingerprint"]: row for row in conn.execute("SELECT * FROM incidents WHERE active = 1")}
        create_incidents(conn, [("observer", "availability", details)], existing, now)


def awaiting_analysis():
    with database() as conn:
        return conn.execute("SELECT * FROM incidents WHERE status = 'analyzing' ORDER BY id").fetchall()


def reserve_analysis_call():
    with database(write=True) as conn:
        now = time.time()
        count = conn.execute("SELECT COUNT(*) FROM analysis_calls WHERE at >= ?", (now - 86400,)).fetchone()[0]
        if count >= 8:
            return False
        conn.execute("INSERT INTO analysis_calls VALUES (?)", (now,))
        return True


def publish_analysis(item, diagnosis, guidance, source):
    planned = bool(item["action"])
    status = "pending" if planned else "review"
    if item["kind"] == "logs":
        summary = "Recent logs matched an alert pattern."
    elif item["kind"] == "log_coverage":
        summary = "This log source is unavailable."
    else:
        summary = json.loads(item["evidence"])["detail"]
    follow_up = f"Approve {item['action']} in the dashboard?" if planned else "Manual review needed."
    message = f"{summary.rstrip('.')}. {follow_up}"
    now = time.time()
    with database(write=True) as conn:
        updated = conn.execute("""
            UPDATE incidents SET status = ?, diagnosis = ?, guidance = ?, analysis_source = ?, updated = ?, expires = ?
            WHERE id = ? AND status = 'analyzing'
        """, (status, diagnosis, guidance, source, now, now + APPROVAL_TTL if planned else None, item["id"]))
        if updated.rowcount:
            event(conn, item, message, notify=True)


def decide(incident, decision):
    with database(write=True) as conn:
        item = conn.execute("SELECT * FROM incidents WHERE id = ?", (incident,)).fetchone()
        if item is None:
            return 404
        if not item["active"]:
            return 409
        if decision == "acknowledge" and item["status"] == "review":
            transition(conn, item, "acknowledged", "Manual review acknowledged.")
            return 200
        if item["status"] != "pending" or not item["action"]:
            return 409
        if item["expires"] <= time.time():
            transition(conn, item, "expired", "Approval expired before a decision was made.")
            return 409
        if decision == "approve":
            transition(conn, item, "approved", f"{item['action'].capitalize()} approved in the dashboard.")
        elif decision == "decline":
            transition(conn, item, "declined", "Repair declined in the dashboard.")
        else:
            return 409
        return 200


def claim_repair():
    with database(write=True) as conn:
        now = time.time()
        expired = conn.execute(
            "SELECT * FROM incidents WHERE status IN ('pending', 'approved') AND expires <= ?", (now,),
        ).fetchall()
        for item in expired:
            transition(conn, item, "expired", "Approval window expired.")
        item = conn.execute(
            "SELECT * FROM incidents WHERE active = 1 AND status = 'approved' ORDER BY id LIMIT 1",
        ).fetchone()
        if item:
            transition(conn, item, "applying", "Running the preflight check for the approved action.")
        return item


def record_repair(item, status, message, *, notify=False, close=False):
    with database(write=True) as conn:
        transition(conn, item, status, message, notify=notify, close=close)


def recover_interrupted():
    with database(write=True) as conn:
        for item in conn.execute("SELECT * FROM incidents WHERE status IN ('applying', 'verifying')").fetchall():
            transition(conn, item, "failed",
                       "The monitor stopped during the repair. Verify the service manually before trying another action.",
                       notify=True)
        conn.execute("UPDATE monitor SET started = NULL WHERE id = 1")


def set_delivery(status):
    with database(write=True) as conn:
        conn.execute("UPDATE monitor SET delivery = ? WHERE id = 1", (status,))


def next_event():
    with database() as conn:
        return conn.execute("SELECT * FROM events WHERE due <= ? ORDER BY id LIMIT 1", (time.time(),)).fetchone()


def finish_event(item, delivered):
    attempts = item["attempts"] + 1
    due = None if delivered or attempts >= 3 else time.time() + 60 * attempts
    state = "sent" if delivered else "retrying" if due else "failed"
    with database(write=True) as conn:
        conn.execute(
            "UPDATE events SET attempts = ?, due = ?, delivery = ? WHERE id = ?",
            (attempts, due, state, item["id"]),
        )


def mark_read(through):
    with database(write=True) as conn:
        conn.execute("UPDATE events SET unread = 0 WHERE id <= ?", (through,))


def incident_view(row):
    return {
        key: row[key] for key in ("id", "label", "kind", "status", "active", "opened", "updated", "expires",
                                  "action", "diagnosis", "guidance", "analysis_source", "result")
    } | {"evidence": json.loads(row["evidence"])}


def dashboard():
    with database() as conn:
        conn.execute("BEGIN")
        meta = dict(conn.execute("SELECT * FROM monitor WHERE id = 1").fetchone())
        incidents = conn.execute("""
            SELECT * FROM incidents
            ORDER BY CASE WHEN status IN ('pending', 'review', 'approved', 'applying', 'verifying', 'analyzing')
                          THEN 0 ELSE 1 END, id DESC LIMIT 100
        """).fetchall()
        events = conn.execute("""
            SELECT id, incident, label, message, created, unread, delivery FROM events
            WHERE notification = 1
            ORDER BY id DESC LIMIT 20
        """).fetchall()
        unread = conn.execute("SELECT COUNT(*) FROM events WHERE unread = 1").fetchone()[0]
    meta["checks"] = json.loads(meta["checks"])
    return {"monitor": meta, "incidents": [incident_view(row) for row in incidents],
            "notifications": [dict(row) for row in events], "unread": unread}


def incident_detail(incident):
    with database() as conn:
        item = conn.execute("SELECT * FROM incidents WHERE id = ?", (incident,)).fetchone()
        if not item:
            return None
        events = conn.execute("""
            SELECT message, created FROM events WHERE incident = ? ORDER BY id DESC
        """, (incident,)).fetchall()
    return incident_view(item) | {"history": [dict(row) for row in events]}
