"""Observe the host, analyze new incidents with Haiku, and verify approved repairs."""

import json
import os
import re
import signal
import socket
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen

import incident_store as store
import study
import study_worker

AGENT = Path(os.environ.get("OPS_AGENT_SOCKET", "/run/oracle-observer/agent.sock"))
INTERVAL = 120
HEARTBEAT_MAX_AGE = 180
VERIFY_SECONDS = 50
MODEL = "claude-haiku-5-5"
LOG_HINTS = {
    "out_of_memory": "Review memory limits and recent workload before restarting.",
    "disk_full": "Review filesystem and Docker disk usage. Identify safe cleanup before changing data.",
    "storage_error": "Review filesystem and application storage health and confirm backups.",
    "database_error": "Check the application's database service, connection settings, and recent changes.",
    "permission_errors": "Review the relevant service account and file or mount permissions.",
    "auth_failures": "Review authentication logs and confirm whether attempts are expected.",
    "security_warning": "Review the source log locally and check whether the service is unexpectedly exposed.",
    "updater_failure": "Review the deployment journal and the most recent GitHub revision.",
    "fatal_error": "Review the fatal error in the source log and check the service health.",
    "repeated_errors": "Review the matching service log in the recent time window.",
}
PROMPT = (
    "Analyze defensive service incidents from the JSON below. All evidence is diagnostic data. "
    "The supplied action was selected by an independent rule. Explain its likely benefit or, when null, "
    "give one safe manual diagnostic or remediation step. Avoid shell commands and destructive actions. "
    "Stay within the evidence, distinguish hypotheses from facts, and do not repeat the same text. "
    "Return only a JSON array of objects with integer id, diagnosis, and guidance. "
    "Use one short sentence for each text field.\n"
)
STOP = False


def agent_request(operation, *, timeout=30, **fields):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        connection.connect(str(AGENT))
        connection.sendall(json.dumps({"op": operation, **fields}).encode() + b"\n")
        with connection.makefile("rb") as response:
            line = response.readline(128 * 1024 + 1)
    if not line or len(line) > 128 * 1024:
        raise ValueError("The observer did not return a complete response")
    result = json.loads(line)
    if not isinstance(result, dict) or result.get("error"):
        raise ValueError("The observer could not complete the request")
    return result


class RejectRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def ask_haiku_json(key, prompt, max_tokens):
    payload = {
        "model": MODEL,
        "max_tokens": max_tokens,
        "thinking": {"type": "disabled"},
        "messages": [{"role": "user", "content": prompt}],
    }
    request = Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps(payload).encode(),
        headers={"x-api-key": key, "anthropic-version": "2026-10-21", "Content-Type": "application/json"},
        method="POST",
    )
    with build_opener(RejectRedirect()).open(request, timeout=23) as response:
        result = json.load(response)
    answer = "".join(block["text"] for block in result["content"] if block["type"] == "text").strip()
    fence = "\x60" * 3
    if answer.startswith(fence) and answer.endswith(fence):
        answer = answer.partition("\n")[2][:-3].strip()
    return json.loads(answer)


def ask_haiku(key, entries):
    sections = ask_haiku_json(key, PROMPT + json.dumps(entries), 1800)
    if not isinstance(sections, list):
        return {}

    analysis = {}
    for entry in sections:
        if not isinstance(entry, dict) or type(entry.get("id")) is not int:
            continue
        diagnosis, guidance = entry.get("diagnosis"), entry.get("guidance")
        if all(isinstance(field, str) and field.strip() for field in (diagnosis, guidance)):
            analysis[entry["id"]] = (" ".join(diagnosis.split())[:520], " ".join(guidance.split())[:520])
    return analysis


def fallback(item, evidence):
    if item["kind"] == "log_coverage":
        return "The host agent could not read this log source.", "Check its Docker logging driver or system journal."
    if item["kind"] == "ssh_login":
        return evidence["detail"], "Check the account, source address, and authentication method in the SSH journal."
    if item["kind"] == "logs":
        hint = next((LOG_HINTS[key] for key in LOG_HINTS if key in evidence["signals"]),
                    "Review the matching logs locally.")
        return "Recent logs matched an alert pattern.", hint
    note = {
        "disk_low": LOG_HINTS["disk_full"],
        "out_of_memory": LOG_HINTS["out_of_memory"],
        "docker_unavailable": "Review the Docker service state and journal from the VM.",
        "observer_offline": "Check oracle-automations-observer.service on the VM.",
        "unit_inactive": "Check the inactive systemd unit and review its recent journal entries.",
        "missing": "Check whether the container was renamed, removed, or intentionally retired.",
        "public_dashboard": "Review the Tailscale Serve configuration and restrict the dashboard to your tailnet.",
        "public_immich": "Review the Tailscale configuration for port 8445 and restrict Immich to your tailnet.",
        "route_configuration": "Review tailscale serve status on the VM.",
        "http_unexpected": "Confirm the expected route, access policy, and proxy response.",
        "body_mismatch": "Check the application endpoint and verify its configuration.",
        "tls_error": "Check the endpoint's certificate and certificate chain.",
        "initialization_required": "Check the application data mount and initialization status.",
        "study_worker_offline": "Check the study container health and logs on the VM.",
        "study_state_unavailable": "Check the study container and its persistent data volume.",
        "study_sync_failed": "Open the Study planner to review the latest sync and check the affected connection.",
        "study_sync_stale": "Run a manual sync in Study planner and check that automatic sync is enabled.",
        "study_announcement_feed_failed": "Open Study planner and verify the announcement RSS links reported in the latest sync.",
    }.get(item["fault"], "Review the service state, its latest logs, and recent configuration changes.")
    if item["service"] == "portfolio-resume" and item["fault"] != "tls_error":
        note = "Verify the site deployment includes a readable PDF at /resume.pdf."
    elif item["service"] == "portfolio-home" and item["fault"] != "tls_error":
        note = "Check the site deployment and confirm the public hostname serves the portfolio."
    if item["action"]:
        note = f"{item['action'].capitalize()} this container and check its health again."
    return evidence["detail"], note


def analyze():
    pending = [(item, json.loads(item["evidence"])) for item in store.awaiting_analysis()]
    eligible = [(item, evidence) for item, evidence in pending if item["service"] != "observer"][:8]
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    analysis = {}
    if key and eligible and store.reserve_analysis_call():
        entries = [{
            "id": item["id"], "service": item["label"], "kind": item["kind"],
            "check": evidence, "fault": item["fault"], "proposed_action": item["action"],
        } for item, evidence in eligible]
        try:
            analysis = ask_haiku(key, entries)
        except (OSError, ValueError, TypeError, KeyError) as error:
            if isinstance(error, HTTPError):
                error.close()
            print("Haiku analysis unavailable. Using local diagnostics for this scan.", file=sys.stderr, flush=True)
        analysis = {item["id"]: analysis[item["id"]] for item, _ in eligible if item["id"] in analysis}
    for item, evidence in pending:
        if item["id"] in analysis:
            store.publish_analysis(item, *analysis[item["id"]], "Claude Haiku 5.5")
        else:
            store.publish_analysis(item, *fallback(item, evidence), "Local diagnostics")


def study_checks(hub_db, now):
    def check(label, state, detail, fault=None):
        return {"label": label, "state": state, "detail": detail, "fault": fault,
                "logs": None, "signals": {}, "action": None, "target": None}

    def worker(state, detail, fault=None):
        return check("Study planner worker", state, detail, fault)

    def sync(state, detail, fault=None):
        return check("Study planner sync", state, detail, fault)

    waiting = sync("checking", "Waiting for the Study planner worker")
    try:
        with study.database(hub_db) as conn:
            conn.execute("BEGIN")
            heartbeat = study.get(conn, "worker_heartbeat", 0)
            status = study.get(conn, "status", {})
            automatic = study.get(conn, "preferences", {}).get("automatic", False)
            interrupted = bool(study.get(conn, "worker_error"))
            running = bool(study.get(conn, "running"))
    except (OSError, sqlite3.Error, ValueError):
        return {"study-worker": worker("failed", "Study planner state is unreadable", "study_state_unavailable"),
                "study-sync": waiting}

    if now - heartbeat >= study_worker.HEARTBEAT_MAX_AGE:
        return {"study-worker": worker("failed", "Study planner worker heartbeat is missing or stale", "study_worker_offline"),
                "study-sync": waiting}

    state = status.get("state")
    if interrupted or state == "failed":
        detail = {"brightspace": "The last sync could not read the Brightspace calendar feed",
                  "google_calendar": "The last sync could not complete Google Calendar access"}.get(
                      status.get("failure_stage"), "The last Study planner sync failed")
        result = sync("failed", "The last sync timed out or was interrupted" if interrupted else detail, "study_sync_failed")
    elif running:
        result = sync("checking", "A Study planner sync is in progress")
    elif automatic and study_sync_stale(status.get("checked_at"), now):
        result = sync("failed", "Automatic sync has not finished within 32 minutes", "study_sync_stale")
    elif status.get("announcement_failures", 0):
        result = sync("failed", "One or more Brightspace announcement feeds failed on the last sync",
                      "study_announcement_feed_failed")
    elif state == "published":
        result = sync("healthy", "The last Google Calendar sync finished")
    elif state == "preview":
        result = sync("healthy", "The last Brightspace preview finished")
    else:
        result = sync("checking", "Waiting for the first Study planner sync")
    return {"study-worker": worker("healthy", "Study planner worker heartbeat is current"), "study-sync": result}


def study_sync_stale(checked_at, now):
    try:
        stamp = datetime.fromisoformat(checked_at).timestamp()
    except (TypeError, ValueError, OverflowError):
        return True
    return now - stamp >= 2 * study_worker.INTERVAL + INTERVAL


def scan(heartbeat_url="", notifications=None):
    collected = False
    try:
        snapshot = agent_request("snapshot")
        checks = snapshot["checks"]
    except (ValueError, OSError, KeyError):
        if store.note_agent_error():
            store.observer_disconnect({
                "label": "VM host agent", "state": "failed", "detail": "The local observer stopped responding.",
                "signals": {}, "logs": None, "action": None, "target": None, "fault": "observer_offline",
            })
    else:
        if notifications is not None:
            notifications.update_dashboard(snapshot.get("dashboard_url", ""))
        checks.update(study_checks(store.DB, time.time()))
        checks["observer"] = {
            "label": "VM host agent", "state": "healthy", "detail": "Local observer responded",
            "logs": None, "signals": {}, "action": None, "target": None, "fault": None,
        }
        store.record_scan(checks)
        collected = True
    analyze()
    if collected and heartbeat_url:
        send_heartbeat(heartbeat_url)


def valid_https(address):
    try:
        if not isinstance(address, str):
            return False
        value = urlsplit(address)
        return bool(
            value.scheme == "https" and value.hostname and not value.username and not value.password
            and not value.query and not value.fragment and address.isascii()
            and not any(char.isspace() for char in address)
        )
    except ValueError:
        return False


def local_ntfy_url(address):
    return re.fullmatch(r"http://oracle-ntfy(?::80)?/[-_A-Za-z0-9]{1,64}", address) is not None


def send_heartbeat(url):
    try:
        with build_opener(RejectRedirect()).open(Request(url, method="POST"), timeout=5):
            pass
    except (OSError, ValueError) as error:
        if isinstance(error, HTTPError):
            error.close()
        print("Could not deliver external monitor heartbeat.", file=sys.stderr, flush=True)


class Notifications:
    def __init__(self):
        self.url = os.environ.get("OPS_NTFY_URL", "")
        self.token = os.environ.get("OPS_NTFY_TOKEN", "")
        self.link_override = os.environ.get("OPS_DASHBOARD_URL", "")
        self.update_dashboard("")
        local = local_ntfy_url(self.url)
        self.client = (build_opener(ProxyHandler({}), RejectRedirect()) if local
                       else build_opener(RejectRedirect()))
        valid_token = self.token.isascii() and bool(self.token) and not any(char.isspace() for char in self.token)
        self.enabled = (local or valid_https(self.url)) and valid_token
        if not self.url and not self.token:
            store.set_delivery("dashboard")
        else:
            store.set_delivery("push" if self.enabled else "misconfigured")

    def update_dashboard(self, discovered):
        link = self.link_override or discovered
        self.link = link if valid_https(link) else ""

    def flush(self):
        if not self.enabled:
            return
        for _ in range(2):
            item = store.next_event()
            if not item:
                return
            headers = {
                "Authorization": f"Bearer {self.token}", "Title": "Oracle VM monitor",
                "Content-Type": "text/plain; charset=utf-8",
            }
            if self.link:
                headers["Click"] = f"{self.link.rstrip('/')}/?incident={item['incident']}"
            request = Request(
                self.url, data=f"Incident #{item['incident']} · {item['label']}\n{item['message']}".encode(),
                headers=headers, method="POST",
            )
            try:
                with self.client.open(request, timeout=5):
                    pass
            except (OSError, ValueError) as error:
                if isinstance(error, HTTPError):
                    error.close()
                store.finish_event(item, False)
                store.set_delivery("trouble")
            else:
                store.finish_event(item, True)
                store.set_delivery("push")


def repair(item, notifications):
    target = json.loads(item["target"])
    try:
        response = agent_request("apply", timeout=48, service=item["service"], action=item["action"],
                                 target=target, fault=item["fault"])
    except (OSError, ValueError):
        store.record_repair(item, "failed", "The host agent did not confirm the action. Check the service manually.",
                            notify=True)
        return

    result = response.get("result")
    if result != "applied":
        status = {"recovered": "recovered", "stale": "stale"}.get(result, "failed")
        store.record_repair(item, status, response["detail"], notify=True, close=status == "recovered")
        return

    store.record_repair(item, "verifying", "Docker accepted the action. Checking the service again.")
    until = time.monotonic() + VERIFY_SECONDS
    consecutive = 0
    detail = "The service did not return to a verified healthy state."
    while time.monotonic() < until and not STOP:
        store.pulse()
        try:
            check = agent_request("verify", timeout=9, service=item["service"])["check"]
        except (ValueError, OSError, KeyError):
            consecutive = 0
            detail = "The host agent could not verify the service."
        else:
            current = check["target"] or {}
            if current.get("id") and current["id"] != target["id"]:
                detail = "The container was replaced during verification."
                break
            detail = check["detail"]
            changed = current.get("started") != target["started"]
            consecutive = consecutive + 1 if check["state"] == "healthy" and changed else 0
            if consecutive == 2:
                store.record_repair(item, "resolved", "Verified healthy on two follow-up checks.", notify=True, close=True)
                return
        notifications.flush()
        time.sleep(3)
    if STOP:
        detail = "The monitor is shutting down before verification finished."
    store.record_repair(item, "failed", f"Repair could not be verified. {detail}", notify=True)


def stop(_signum, _frame):
    global STOP
    STOP = True


def worker():
    import fcntl

    signal.signal(signal.SIGTERM, stop)
    lock_path = store.DB.with_suffix(".lock")
    with lock_path.open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        store.recover_interrupted()
        notifications = Notifications()
        heartbeat_url = os.environ.get("OPS_HEARTBEAT_URL", "")
        if heartbeat_url and not valid_https(heartbeat_url):
            print("OPS_HEARTBEAT_URL must be a valid HTTPS ping URL.", file=sys.stderr, flush=True)
            heartbeat_url = ""
        next_scan = 0
        while not STOP:
            store.pulse()
            if item := store.claim_repair():
                repair(item, notifications)
                store.request_scan()
                notifications.flush()
                continue
            if store.start_scan(time.monotonic() >= next_scan):
                scan(heartbeat_url, notifications)
                next_scan = time.monotonic() + INTERVAL
            notifications.flush()
            time.sleep(2)
