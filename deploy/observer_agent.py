"""Local observer for the Oracle VM. Serve only the Hub worker's Unix socket."""

import http.client
import json
import os
import re
import shutil
import socket
import socketserver
import ssl
import stat
import struct
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

SOCKET_PATH = Path("/opt/oracle-automations/observer/agent.sock")
WORKER_UID = 10001
LOG_WINDOW = "12m"
PORTFOLIO = "https://coltonhatfield.com"
IMMICH_BACKEND = "http://127.0.0.1:2283"
IMMICH_PING = "/api/server/ping"
DOCKER = "/usr/bin/docker"
SYSTEMCTL = "/usr/bin/systemctl"
JOURNALCTL = "/usr/bin/journalctl"
CONTAINERS = {
    "audiobookshelf": ("Audiobookshelf", "audiobookshelf", "http://127.0.0.1:13378/status", "abs"),
    "freshrss": ("FreshRSS", "freshrss", "http://127.0.0.1:18080/i/", "rss"),
    "immich": ("Immich", "immich_server", IMMICH_BACKEND + IMMICH_PING, "immich"),
    "open-webui": ("Open WebUI", "open-webui", None, "openwebui"),
    "hub-web": ("Automation Hub web", "oracle-automations-web-1", "http://127.0.0.1:18740/healthz", "hub"),
    "hub-worker": ("Automation Hub monitor", "oracle-automations-worker-1", None, None),
}
REPAIRABLE = {"audiobookshelf", "freshrss", "open-webui"}
INSPECT_FORMAT = (
    '{"id":{{json .Id}},"state":{{json .State}},'
    '"network":{{json .HostConfig.NetworkMode}},"ports":{{json .NetworkSettings.Ports}}}'
)
LOG_RULES = (
    ("out_of_memory", r"\bout of memory\b|\boom[- ]kill", 1),
    ("disk_full", r"no space left on device|\benospc\b", 1),
    ("storage_error", r"read-only file system|input/output error|database disk image is malformed|database corruption", 1),
    ("database_error", r"database is locked|database connection (?:failed|refused)|failed to connect to (?:the )?database", 2),
    ("permission_errors", r"permission denied|\beacces\b", 3),
    ("auth_failures", r"failed password|authentication failure|invalid user |invalid credentials|login failed", 5),
    ("security_warning", r"possible (?:intrusion|attack)|security (?:violation|alert)|potentially malicious|breach attempt", 1),
    ("updater_failure", r"deployment failed for |validation or build failed for |failed to start deploy automation hub", 1),
    ("fatal_error", r"\bpanic:|(?:^|[\s\[])fatal[\s:\]]", 1),
    ("repeated_errors", r"traceback \(most recent call last\)|(?:^|[\s\[])error[\s:\]]|(?:^|[\s\[])fatal[\s:\]]", 3),
)
COMPILED_RULES = [(code, re.compile(pattern, re.I), minimum) for code, pattern, minimum in LOG_RULES]
SSH_ACCEPTED = re.compile(r"^Accepted [^\s]+ for (?P<user>[^\s]+) from [^\s]+ port \d+ ssh2(?:$|:)")
UNSAFE_RESTART_SIGNALS = {"out_of_memory", "disk_full", "storage_error", "auth_failures", "security_warning"}


def command(args, timeout=6, limit=192 * 1024):
    """Keep CLI output bounded in memory and inside the agent."""
    with tempfile.TemporaryFile() as output:
        result = subprocess.run(
            args, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
            timeout=timeout, check=False,
        )
        output.seek(0)
        data = output.read(limit + 1)
    if len(data) > limit:
        return False, ""
    return result.returncode == 0, data.decode("utf-8", errors="replace")


def signal_counts(text):
    lines = text.splitlines()
    result = {}
    for code, pattern, minimum in COMPILED_RULES:
        count = sum(bool(pattern.search(line)) for line in lines)
        if count >= minimum:
            result[code] = count
    return result


def ssh_login_signals(text):
    count = 0
    for line in text.splitlines():
        accepted = SSH_ACCEPTED.match(line)
        if accepted and accepted["user"] != "ubuntu":
            count += 1
    return {"unexpected_ssh_login": count} if count else {}


def log_summary(args, summarize=signal_counts):
    try:
        ok, output = command(args)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return summarize(output) if ok else None


def journal_summary(*args, summarize=signal_counts, lines=100):
    return log_summary([
        JOURNALCTL, "--no-pager", "--output=cat", "--since=12 minutes ago", f"--lines={lines}", *args,
    ], summarize)


def check(label, state, detail, *, logs=None, signals=None, action=None, target=None, fault=None):
    return {
        "label": label, "state": state, "detail": detail, "logs": logs,
        "signals": signals or {}, "action": action, "target": target, "fault": fault,
    }


def docker_available():
    try:
        ok, _ = command([DOCKER, "info", "--format", "{{.ServerVersion}}"])
        return ok
    except (OSError, subprocess.TimeoutExpired):
        return False


def inspect(name, timeout=6):
    try:
        ok, output = command([DOCKER, "container", "inspect", "--format", INSPECT_FORMAT, name], timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None, "inspect_error"
    if not ok:
        missing = "no such container" in output.lower() or "no such object" in output.lower()
        return None, "missing" if missing else "inspect_error"
    try:
        result = json.loads(output)
        if not re.fullmatch(r"[0-9a-f]{64}", result["id"]):
            return None, "inspect_error"
        state = result.pop("state")
        health = state.get("Health") or {}
        return result | {
            "status": state["Status"], "oom": state["OOMKilled"], "started": state["StartedAt"],
            "health": health.get("Status"),
        }, None
    except (ValueError, KeyError, TypeError):
        return None, "inspect_error"


class KeepOrigin(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        origin = urlsplit(req.full_url)
        target = urlsplit(newurl)
        if (origin.scheme, origin.netloc) != (target.scheme, target.netloc):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def http_check(url, kind):
    opener = build_opener(ProxyHandler({}), KeepOrigin())
    try:
        with opener.open(Request(url, headers={"User-Agent": "OracleMonitor/1.0"}), timeout=4) as reply:
            if kind == "portfolio-resume":
                ready = reply.read(5) == b"%PDF-"
            elif kind in ("rss", "portfolio-home"):
                body = reply.read(64 * 1024).lower()
                marker = b"freshrss" if kind == "rss" else b"colton hatfield"
                ready = marker in body
            else:
                body = reply.read(4096)
                value = json.loads(body)
                if kind == "abs":
                    if value.get("isInit") is False:
                        return "initialization_required", "Audiobookshelf reports that it needs initialization"
                    ready = value.get("app", "audiobookshelf") == "audiobookshelf" and value.get("isInit") is True
                elif kind == "openwebui":
                    ready = value.get("status") is True
                elif kind == "immich":
                    ready = reply.status == 200 and value.get("res") == "pong"
                else:
                    ready = value.get("status") == "ok"
            return (None, f"Application response OK (HTTP {reply.status})") if ready else (
                "body_mismatch", "HTTP response did not match the application health check",
            )
    except HTTPError as error:
        code = error.code
        error.close()
        return ("http_server_error" if code >= 500 else "http_unexpected", f"Unexpected HTTP {code}")
    except (ValueError, AttributeError):
        return "body_mismatch", "Application returned an unexpected health response"
    except URLError as error:
        if isinstance(error.reason, ssl.SSLCertVerificationError):
            return "tls_error", "HTTPS certificate verification failed"
        return "unreachable", "Health endpoint did not respond"
    except (OSError, http.client.HTTPException):
        return "unreachable", "Health endpoint did not respond"


def open_webui_url(info):
    if info.get("network") == "host":
        return "http://127.0.0.1:8080/health"
    for binding in (info.get("ports") or {}).get("8080/tcp") or []:
        port = binding.get("HostPort", "")
        if binding.get("HostIp") in ("127.0.0.1", "0.0.0.0", "") and port.isascii() and port.isdigit():
            return f"http://127.0.0.1:{int(port)}/health"
    return None


def recently_started(when):
    try:
        started = datetime.fromisoformat(when)
        return (datetime.now(timezone.utc) - started).total_seconds() < 90
    except (ValueError, TypeError):
        return False


def container_check(service, *, read_logs=True, check_startup=True):
    label, name, url, kind = CONTAINERS[service]
    info, problem = inspect(name, timeout=6 if read_logs else 3)
    if info is None:
        if service == "open-webui" and problem == "missing":
            return check(label, "unconfigured", "Container not found")
        return check(label, "failed", "Container not found", fault=problem) if problem == "missing" else (
            check(label, "unknown", "Could not inspect container", fault=problem)
        )

    signals = None
    if read_logs:
        signals = {} if info["status"] == "created" else log_summary([
            DOCKER, "container", "logs", "--since", LOG_WINDOW, "--tail", "100", info["id"],
        ])
    log_state = ("read" if signals is not None else "unavailable") if read_logs else None
    status = info["status"]
    target = {"id": info["id"], "started": info["started"]}
    action = fault = None
    if info["oom"]:
        detail, fault = "Docker reports an out-of-memory kill", "out_of_memory"
    elif status in ("exited", "created"):
        detail, fault, action = "Container is stopped", "stopped", "start"
    elif status != "running":
        status_label = status if status in ("paused", "dead", "restarting", "removing") else "unexpected"
        detail, fault = f"Docker state is {status_label}", "container_state"
    elif info["health"] in ("unhealthy", "starting"):
        detail, fault, action = "Docker health check has not passed", "docker_health", "restart"
    else:
        if service == "open-webui":
            url = open_webui_url(info)
        if url:
            fault, detail = http_check(url, kind)
            if fault in ("http_server_error", "unreachable"):
                action = "restart"
        else:
            detail = "Docker health check passed" if info["health"] == "healthy" else "Container is running"
            if service == "open-webui" and info["health"] != "healthy":
                return check(label, "limited", "Running; no known local health endpoint",
                             logs=log_state, signals=signals)

    if fault and status == "running" and check_startup and recently_started(info["started"]):
        return check(label, "checking", "Waiting for the container to finish starting", logs=log_state, signals=signals)
    if service not in REPAIRABLE or not fault or (signals is None and read_logs):
        action = None
    if UNSAFE_RESTART_SIGNALS.intersection(signals or {}):
        action = None
    if service == "open-webui" and not (open_webui_url(info) or info["health"]):
        action = None
    return check(label, "failed" if fault else "healthy", detail, logs=log_state, signals=signals,
                 action=action, target=target, fault=fault)


def unit_active(unit):
    try:
        ok, _ = command([SYSTEMCTL, "is-active", "--quiet", unit], timeout=4)
        return ok
    except (OSError, subprocess.TimeoutExpired):
        return None


def journal_check(label, *args, active_unit=None):
    signals = journal_summary(*args)
    active = unit_active(active_unit) if active_unit else True
    log_state = "read" if signals is not None else "unavailable"
    if active is None:
        return check(label, "unknown", "Could not read systemd state", logs=log_state, signals=signals)
    if not active:
        return check(label, "failed", "systemd unit is inactive", logs=log_state, signals=signals, fault="unit_inactive")
    detail = "systemd unit is active" if active_unit else "System journal checked"
    return check(label, "healthy" if signals is not None else "limited", detail, logs=log_state, signals=signals)


def ssh_check():
    label = "SSH authentication log"
    signals = journal_summary("-u", "ssh.service", "-u", "sshd.service",
                              summarize=ssh_login_signals, lines=500)
    if signals is None:
        return check(label, "limited", "Could not read SSH journal", logs="unavailable")
    detail = "SSH login accepted for an account other than ubuntu" if signals else "SSH journal checked"
    return check(label, "healthy", detail, logs="read", signals=signals)


def filesystem_check():
    usage = shutil.disk_usage("/")
    free_gib = usage.free / (1024 ** 3)
    free_percent = 100 * usage.free / usage.total
    low = free_percent < 5 or free_gib < 2
    return check("VM disk space", "failed" if low else "healthy",
                 f"{free_percent:.1f}% free ({free_gib:.1f} GiB)", fault="disk_low" if low else None)


def route_check(label, url, kind, backend):
    if backend["state"] != "healthy":
        return check(label, "checking", "Waiting for the local backend check")
    fault, detail = http_check(url, kind)
    return check(label, "failed" if fault else "healthy", detail + " · tested from the VM", fault=fault)


def portfolio_check(label, url, kind):
    fault, detail = http_check(url, kind)
    return check(label, "failed" if fault else "healthy", detail + " · " + url, fault=fault)


def tailscale_hostname():
    try:
        ok, output = command(["/usr/bin/tailscale", "status", "--json", "--peers=false"], timeout=4)
        if ok:
            hostname = json.loads(output)["Self"]["DNSName"].removesuffix(".").lower()
            if re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+\.ts\.net", hostname):
                return hostname
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired):
        pass
    return ""


def serve_configuration():
    try:
        ok, output = command(["/usr/bin/tailscale", "serve", "status", "--json"], timeout=4)
        return json.loads(output) if ok else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def private_proxy_check(configuration, label, endpoint, target, public_fault):
    if not endpoint:
        return check(label, "unknown", "Could not determine this VM's Tailscale hostname", fault="route_configuration")
    if not isinstance(configuration, dict):
        return check(label, "unknown", "Could not read Tailscale route configuration", fault="route_configuration")
    if (configuration.get("AllowFunnel") or {}).get(endpoint):
        return check(label, "failed", "The route is enabled for public Funnel", fault=public_fault)
    web = (configuration.get("Web") or {}).get(endpoint) or {}
    handler = (web.get("Handlers") or {}).get("/") or {}
    if handler.get("Proxy", "").rstrip("/") != target:
        return check(label, "failed", "The expected private proxy is missing or points to a different backend",
                     fault="route_configuration")
    return check(label, "healthy", "Expected tailnet-only proxy is configured")


def immich_route(configuration, hostname, backend):
    label = "Immich Tailscale Serve"
    endpoint = f"{hostname}:8445" if hostname else ""
    proxy = private_proxy_check(configuration, label, endpoint, IMMICH_BACKEND, "public_immich")
    if proxy["fault"]:
        return proxy
    return route_check(label, f"https://{endpoint}{IMMICH_PING}", "immich", backend)


def funnel_route(label, hostname, port, path, kind, backend):
    if not hostname:
        return check(label, "unknown", "Could not determine this VM's Tailscale hostname")
    return route_check(label, f"https://{hostname}:{port}{path}", kind, backend)


def snapshot():
    docker_ok = docker_available()
    docker_logs = journal_summary("-u", "docker.service")
    results = {"docker": check(
        "Docker Engine", "healthy" if docker_ok else "failed",
        "Docker API responded" if docker_ok else "Docker API is unavailable",
        logs="read" if docker_logs is not None else "unavailable", signals=docker_logs,
        fault=None if docker_ok else "docker_unavailable",
    ), "disk": filesystem_check()}
    with ThreadPoolExecutor(max_workers=12) as pool:
        serve = pool.submit(serve_configuration)
        node_name = pool.submit(tailscale_hostname)
        tasks = {
            "portfolio-home": pool.submit(
                portfolio_check, "Portfolio website", PORTFOLIO + "/", "portfolio-home",
            ),
            "portfolio-resume": pool.submit(
                portfolio_check, "Portfolio résumé PDF", PORTFOLIO + "/resume.pdf", "portfolio-resume",
            ),
            "tailscale": pool.submit(journal_check, "Tailscale daemon", "-u", "tailscaled.service",
                                     active_unit="tailscaled.service"),
            "deployer": pool.submit(journal_check, "GitHub deployment timer", "-u", "oracle-automations-update.service",
                                    active_unit="oracle-automations-update.timer"),
            "kernel": pool.submit(journal_check, "Kernel log", "-k", "-p", "warning"),
            "ssh": pool.submit(ssh_check),
        }
        if docker_ok:
            for service in CONTAINERS:
                tasks[service] = pool.submit(container_check, service)
        else:
            for service, (label, _, _, _) in CONTAINERS.items():
                results[service] = check(label, "unknown", "Docker API is unavailable")
        for service, task in tasks.items():
            results[service] = task.result()
        configuration = serve.result()
        hostname = node_name.result()
        dashboard = f"{hostname}:9443" if hostname else ""
        results["dashboard-route"] = private_proxy_check(
            configuration, "Dashboard Tailscale Serve", dashboard,
            "http://127.0.0.1:18740", "public_dashboard",
        )
        routes = {
            "immich-route": pool.submit(immich_route, configuration, hostname, results["immich"]),
            "audiobookshelf-route": pool.submit(
                funnel_route, "Audiobookshelf Funnel", hostname, 10000, "/status", "abs",
                results["audiobookshelf"],
            ),
            "freshrss-route": pool.submit(
                funnel_route, "FreshRSS Funnel", hostname, 8443, "/i/", "rss", results["freshrss"],
            ),
        }
        for service, task in routes.items():
            results[service] = task.result()

    if results["disk"]["state"] == "failed":
        for service in REPAIRABLE:
            results[service]["action"] = None
    dashboard_url = f"https://{dashboard}/" if results["dashboard-route"]["state"] == "healthy" else ""
    return {"checks": results, "dashboard_url": dashboard_url}


class HostAgent:
    def __init__(self):
        self.recent_actions = {}

    def apply(self, service, action, target, fault):
        current = container_check(service)
        if current["state"] == "healthy":
            return {"result": "recovered", "detail": current["detail"]}
        if current["target"] != target or current["fault"] != fault or current["action"] != action:
            return {"result": "stale", "detail": "The current service state differs from the approved proposal."}
        if filesystem_check()["state"] != "healthy":
            return {"result": "stale", "detail": "The VM is low on disk space."}
        if time.monotonic() - self.recent_actions.get(service, float("-inf")) < 300:
            return {"result": "stale", "detail": "A repair was already attempted for this service within five minutes."}

        self.recent_actions[service] = time.monotonic()
        container_id = current["target"]["id"]
        args = [DOCKER, "container", action]
        if action == "restart":
            args += ["--timeout", "12"]
        try:
            ok, _ = command([*args, container_id], timeout=30)
        except subprocess.TimeoutExpired:
            return {"result": "failed", "detail": "Docker did not confirm the command before timing out."}
        except OSError:
            return {"result": "failed", "detail": "The host agent could not run the Docker command."}
        return {"result": "applied", "detail": "Docker accepted the approved action."} if ok else (
            {"result": "failed", "detail": "Docker reported that the action failed."}
        )

    def contact(self, request):
        if request == {"op": "snapshot"}:
            return snapshot()
        if not isinstance(request, dict):
            raise ValueError("Invalid request")
        service = request.get("service")
        if not isinstance(service, str) or service not in REPAIRABLE:
            raise ValueError("Service is outside the repair inventory")
        if request == {"op": "verify", "service": service}:
            return {"check": container_check(service, read_logs=False, check_startup=False)}
        if (
            set(request) == {"op", "service", "action", "target", "fault"}
            and request["op"] == "apply" and request["action"] in ("start", "restart")
            and isinstance(request["target"], dict) and isinstance(request["fault"], str)
        ):
            return self.apply(service, request["action"], request["target"], request["fault"])
        raise ValueError("Invalid request")


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(3)
        peer = self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        if struct.unpack("3i", peer)[1] not in (0, WORKER_UID):
            return
        try:
            line = self.rfile.readline(2049)
            if not line or len(line) > 2048:
                return
            result = self.server.agent.contact(json.loads(line))
        except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError):
            result = {"error": "The host agent could not complete this request."}
        try:
            self.wfile.write(json.dumps(result).encode("utf-8") + b"\n")
        except OSError:
            pass


def main():
    if SOCKET_PATH.exists():
        if not stat.S_ISSOCK(SOCKET_PATH.stat().st_mode):
            raise RuntimeError("Observer socket path is occupied by a regular file.")
        SOCKET_PATH.unlink()
    with socketserver.UnixStreamServer(str(SOCKET_PATH), Handler) as server:
        server.agent = HostAgent()
        os.chown(SOCKET_PATH, 0, WORKER_UID)
        SOCKET_PATH.chmod(0o660)
        print("Oracle observer listening on its local Unix socket.", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
