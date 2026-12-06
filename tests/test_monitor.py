import io
import os
import ssl
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy import observer_agent as host
import incident_store as store
import service_monitor as monitor
import study

TARGET = {"id": "a" * 64, "started": "2026-10-01T17:00:00Z"}
UPDATED_TARGET = TARGET | {"started": "2026-10-01T18:00:00Z"}


def healthy(target=TARGET):
    return host.check("Audiobookshelf", "healthy", "Application response OK", logs="read", target=target)


def failed(target=TARGET):
    return host.check("Audiobookshelf", "failed", "Health endpoint did not respond",
                      logs="read", action="restart", target=target, fault="unreachable")


class IncidentFlow(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(store, "DB", Path(directory) / "monitor.sqlite3"))
        self.enterContext(patch.dict(os.environ, {"ANTHROPIC_API_KEY": "fixture-key"}))
        self.enterContext(patch.object(monitor, "STOP", False))
        store.initialize()

    def observe(self, state):
        store.record_scan({"audiobookshelf": state})

    def proposal(self):
        self.observe(failed())
        with patch.object(monitor, "ask_haiku", return_value={1: ("Likely startup failure.", "Check health after restart.")}):
            monitor.analyze()
        self.assertEqual(store.incident_detail(1)["status"], "pending")
        return 1

    def test_healthy_scan_and_duplicate_incident(self):
        with patch.object(monitor, "ask_haiku", return_value={}) as model:
            self.observe(healthy())
            monitor.analyze()
            model.assert_not_called()
            self.assertEqual(store.dashboard()["unread"], 0)
            self.observe(failed())
            monitor.analyze()
            self.observe(failed())
            monitor.analyze()
            model.assert_called_once()
            self.assertEqual(len(store.dashboard()["incidents"]), 1)
            self.assertIsNone(store.claim_repair())

    def test_log_alert_is_manual_and_new_episode_requires_clear(self):
        with patch.object(monitor, "ask_haiku", return_value={}):
            signal = healthy() | {"signals": {"auth_failures": 6}}
            self.observe(signal)
            monitor.analyze()
            self.assertEqual(store.incident_detail(1)["status"], "review")
            self.assertEqual(store.decide(1, "approve"), 409)
            self.assertEqual(store.decide(1, "acknowledge"), 200)
            self.observe(signal)
            monitor.analyze()
            self.assertEqual(len(store.dashboard()["incidents"]), 1)
            self.observe(healthy())
            self.observe(signal)
            monitor.analyze()
            self.assertEqual(len(store.dashboard()["incidents"]), 2)

    def test_unexpected_ssh_login_alerts_even_with_a_legacy_ssh_incident(self):
        alert = host.check("SSH authentication log", "healthy",
                           "SSH login accepted for an account other than ubuntu",
                           logs="read", signals={"unexpected_ssh_login": 1})
        legacy = alert | {"detail": "System journal checked", "signals": {"auth_failures": 6}}
        healthy_ssh = alert | {"detail": "SSH journal checked", "signals": {}}
        store.record_scan({"ssh": legacy})
        with patch.object(monitor, "ask_haiku", return_value={}):
            monitor.analyze()
            store.record_scan({"ssh": alert})
            monitor.analyze()
            store.record_scan({"ssh": alert})
        self.assertFalse(store.incident_detail(1)["active"])
        incident = store.incident_detail(2)
        self.assertEqual(incident["kind"], "ssh_login")
        self.assertEqual(incident["status"], "review")
        self.assertIsNone(incident["action"])
        self.assertTrue(incident["active"])
        self.assertEqual(len(store.dashboard()["incidents"]), 2)
        self.assertIn("account other than ubuntu", store.dashboard()["notifications"][0]["message"])
        store.record_scan({"ssh": healthy_ssh})
        self.assertFalse(store.incident_detail(2)["active"])

    def test_duplicate_approvals_run_one_action_and_verify_twice(self):
        incident = self.proposal()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: store.decide(incident, "approve"), range(2)))
        self.assertCountEqual(results, [200, 409])
        item = store.claim_repair()
        self.assertIsNone(store.claim_repair())
        with patch.object(monitor, "agent_request", side_effect=[
            {"result": "applied", "detail": "Docker accepted the action."},
            {"check": healthy(UPDATED_TARGET)}, {"check": healthy(UPDATED_TARGET)},
        ]) as bridge, patch.object(monitor.time, "sleep"):
            monitor.repair(item, Mock())
        self.assertEqual([call.args[0] for call in bridge.call_args_list], ["apply", "verify", "verify"])
        self.assertEqual(bridge.call_args_list[0].kwargs["target"], TARGET)
        self.assertEqual(store.incident_detail(incident)["status"], "resolved")
        self.assertEqual(store.dashboard()["unread"], 2)
        self.assertEqual(store.dashboard()["notifications"][0]["message"], "Verified healthy on two follow-up checks.")

    def test_failed_verification_never_reapplies(self):
        incident = self.proposal()
        self.assertEqual(store.decide(incident, "approve"), 200)
        item = store.claim_repair()
        with (
            patch.object(monitor.time, "monotonic", side_effect=[0, 2, 52]),
            patch.object(monitor.time, "sleep"),
            patch.object(monitor, "agent_request", side_effect=[
                {"result": "applied", "detail": "Docker accepted the action."},
                {"check": failed(UPDATED_TARGET)},
            ]) as bridge,
        ):
            monitor.repair(item, Mock())
        self.assertEqual([call.args[0] for call in bridge.call_args_list], ["apply", "verify"])
        self.assertEqual(store.incident_detail(incident)["status"], "failed")
        self.assertIn("could not be verified", store.dashboard()["notifications"][0]["message"])
        self.observe(failed(UPDATED_TARGET))
        self.assertIsNone(store.claim_repair())
        self.assertEqual(len(store.dashboard()["incidents"]), 1)

    def test_expired_declined_and_changed_proposals(self):
        incident = self.proposal()
        with store.database(write=True) as conn:
            conn.execute("UPDATE incidents SET expires = 0 WHERE id = ?", (incident,))
        self.assertEqual(store.decide(incident, "approve"), 409)
        self.assertIsNone(store.claim_repair())
        self.observe(healthy())
        self.reopen_incident()
        self.assertEqual(store.decide(2, "decline"), 200)
        self.observe(failed())
        self.assertIsNone(store.claim_repair())
        self.observe(healthy())
        self.reopen_incident()
        self.observe(failed(UPDATED_TARGET))
        self.assertEqual(store.decide(3, "approve"), 409)
        self.assertEqual(store.incident_detail(3)["status"], "review")

    def reopen_incident(self):
        self.observe(failed())
        with patch.object(monitor, "ask_haiku", return_value={}):
            monitor.analyze()

    def test_interrupted_action_requires_manual_check(self):
        incident = self.proposal()
        self.assertEqual(store.decide(incident, "approve"), 200)
        self.assertIsNotNone(store.claim_repair())
        store.recover_interrupted()
        self.assertIsNone(store.claim_repair())
        self.assertEqual(store.incident_detail(incident)["status"], "failed")

    def test_model_budget_and_unavailable_api_keep_local_guidance(self):
        self.observe(failed())
        with store.database(write=True) as conn:
            conn.executemany("INSERT INTO analysis_calls VALUES (?)", [(time.time(),)] * 8)
        with patch.object(monitor, "ask_haiku") as model:
            monitor.analyze()
        model.assert_not_called()
        self.assertEqual(store.incident_detail(1)["analysis_source"], "Local diagnostics")

    def test_notification_outbox_and_read_state(self):
        with patch.dict(os.environ, {"OPS_NTFY_URL": "https://push.example.invalid/private",
                                     "OPS_NTFY_TOKEN": "tk_fixture", "OPS_DASHBOARD_URL": ""}):
            notifications = monitor.Notifications()
        notifications.update_dashboard("https://monitor.example.invalid/")
        self.proposal()
        event = store.next_event()
        self.assertIn("Approve restart", event["message"])
        with patch.object(notifications.client, "open", side_effect=OSError("fixture")):
            notifications.flush()
        self.assertEqual(store.dashboard()["monitor"]["delivery"], "trouble")
        self.assertIsNone(store.next_event())
        with store.database(write=True) as conn:
            conn.execute("UPDATE events SET due = 0 WHERE id = ?", (event["id"],))
        with patch.object(notifications.client, "open") as push:
            notifications.flush()
        request = push.call_args.args[0]
        self.assertIn(b"Approve restart", request.data)
        self.assertEqual(request.headers["Click"], "https://monitor.example.invalid/?incident=1")
        self.assertEqual(store.dashboard()["notifications"][0]["delivery"], "sent")
        store.mark_read(event["id"])
        self.assertEqual(store.dashboard()["unread"], 0)
        self.assertEqual(len(store.dashboard()["notifications"]), 1)


class HostBoundary(unittest.TestCase):
    def setUp(self):
        self.agent = host.HostAgent()
        self.request = {"op": "apply", "service": "audiobookshelf", "action": "restart",
                        "target": TARGET, "fault": "unreachable"}

    def test_unknown_service_or_command_is_rejected(self):
        with patch.object(host, "command") as command:
            for request in (
                self.request | {"service": "hub-worker"},
                self.request | {"action": "exec"},
                self.request | {"extra": ["sh", "-c", "echo ignored"]},
            ):
                with self.assertRaises(ValueError):
                    self.agent.contact(request)
            command.assert_not_called()

    def test_preflight_checks_exact_instance_condition_and_disk(self):
        with patch.object(host, "container_check", return_value=healthy()), patch.object(host, "command") as command:
            self.assertEqual(self.agent.contact(self.request)["result"], "recovered")
            command.assert_not_called()
        with patch.object(host, "container_check", return_value=failed(UPDATED_TARGET)), patch.object(host, "command") as command:
            self.assertEqual(self.agent.contact(self.request)["result"], "stale")
            command.assert_not_called()
        with (
            patch.object(host, "container_check", return_value=failed()),
            patch.object(host, "filesystem_check", return_value={"state": "failed"}),
            patch.object(host, "command") as command,
        ):
            self.assertEqual(self.agent.contact(self.request)["result"], "stale")
            command.assert_not_called()

    def test_executes_validated_argv_once(self):
        with (
            patch.object(host, "container_check", return_value=failed()),
            patch.object(host, "filesystem_check", return_value={"state": "healthy"}),
            patch.object(host, "command", return_value=(True, "")) as command,
        ):
            self.assertEqual(self.agent.contact(self.request)["result"], "applied")
            self.assertEqual(self.agent.contact(self.request)["result"], "stale")
        command.assert_called_once_with([host.DOCKER, "container", "restart", "--timeout", "12", TARGET["id"]], timeout=30)

    def test_log_categories_have_thresholds_and_block_unsafe_restart(self):
        self.assertNotIn("auth_failures", host.signal_counts("Failed password for sample"))
        self.assertEqual(host.signal_counts("Failed password for sample\n" * 5)["auth_failures"], 5)
        self.assertIn("fatal_error", host.signal_counts("FATAL: sample"))
        interactive = {"id": TARGET["id"], "started": TARGET["started"], "status": "exited", "oom": False}
        with (
            patch.object(host, "inspect", return_value=(interactive, None)),
            patch.object(host, "log_summary", return_value={"disk_full": 1}),
        ):
            result = host.container_check("audiobookshelf")
        self.assertIsNone(result["action"])
        self.assertEqual(result["signals"], {"disk_full": 1})


class SSHChecks(unittest.TestCase):
    def test_ssh_check_ignores_probes_and_expected_login(self):
        logs = "\n".join([
            "Invalid user test from 192.0.2.12 port 60436",
            "Connection closed by invalid user test 192.0.2.12 port 60436 [preauth]",
            "Failed password for root from 192.0.2.13 port 39200 ssh2",
        ] * 5 + [
            "Partial publickey for admin from 192.0.2.15 port 4444 ssh2",
            "Accepted publickey for ubuntu from 192.0.2.11 port 53685 ssh2: RSA SHA256:fixture",
            "pam_unix(sshd:session): session opened for user ubuntu(uid=1001) by ubuntu(uid=0)",
            "Invalid user Accepted password for root from 192.0.2.12 port 60436 ssh2",
        ])
        with patch.object(host, "command", return_value=(True, logs)) as command:
            result = host.ssh_check()
        self.assertEqual(result["signals"], {})
        self.assertEqual(result["logs"], "read")
        args = command.call_args.args[0]
        self.assertIn("ssh.service", args)
        self.assertIn("sshd.service", args)
        self.assertIn("--output=cat", args)

    def test_ssh_check_reports_accepted_logins_for_other_accounts(self):
        logs = "\n".join([
            "Accepted publickey for admin from 192.0.2.12 port 60436 ssh2: RSA SHA256:fixture",
            "Accepted keyboard-interactive/pam for root from 2001:db8::1 port 60437 ssh2",
            "Accepted password for ubuntu-backup from 192.0.2.13 port 60438 ssh2",
        ])
        with patch.object(host, "command", return_value=(True, logs)):
            result = host.ssh_check()
        self.assertEqual(result["signals"], {"unexpected_ssh_login": 3})
        self.assertIsNone(result["action"])
        self.assertNotIn("192.0.2.12", str(result))
        self.assertNotIn("ubuntu-backup", str(result))

    def test_ssh_journal_failure_remains_visible(self):
        with patch.object(host, "command", return_value=(False, "")):
            result = host.ssh_check()
        self.assertEqual(result["logs"], "unavailable")
        self.assertEqual(result["signals"], {})


class TailscaleChecks(unittest.TestCase):
    def test_hostname_comes_from_this_machine_and_excludes_peers(self):
        output = '{"Self":{"DNSName":"monitor.example.ts.net."}}'
        with patch.object(host, "command", return_value=(True, output)) as command:
            self.assertEqual(host.tailscale_hostname(), "monitor.example.ts.net")
        command.assert_called_once_with(
            ["/usr/bin/tailscale", "status", "--json", "--peers=false"], timeout=4,
        )

    def test_missing_or_invalid_hostname_skips_network_probe(self):
        for output in ('{}', '{"Self":null}', '{"Self":{"DNSName":"example.org/anything"}}'):
            with self.subTest(output=output), patch.object(host, "command", return_value=(True, output)):
                self.assertEqual(host.tailscale_hostname(), "")
        with patch.object(host, "http_check") as ping:
            route = host.immich_route({}, "", healthy())
        self.assertEqual(route["state"], "unknown")
        ping.assert_not_called()


class ImmichChecks(unittest.TestCase):
    hostname = "monitor.example.ts.net"
    endpoint = f"{hostname}:8445"

    def serve_config(self, *, proxy=host.IMMICH_BACKEND, funnel=False):
        return {
            "Web": {self.endpoint: {"Handlers": {"/": {"Proxy": proxy}}}},
            "AllowFunnel": {self.endpoint: funnel},
        }

    def test_ping_checks_the_expected_immich_response(self):
        for payload, status, fault in (
            (b'{"res":"pong"}', 200, None),
            (b'{"res":"pong"}', 201, "body_mismatch"),
            (b'{"status":"ok"}', 200, "body_mismatch"),
            (b"<html>Gateway</html>", 200, "body_mismatch"),
        ):
            with self.subTest(payload=payload, status=status), patch.object(host, "build_opener") as opener:
                reply = opener.return_value.open.return_value.__enter__.return_value
                reply.read = io.BytesIO(payload).read
                reply.status = status
                result = host.http_check(host.IMMICH_BACKEND + host.IMMICH_PING, "immich")
                self.assertEqual(result[0], fault)

    def test_server_uses_local_api_and_keeps_failures_manual(self):
        info = TARGET | {"status": "running", "oom": False, "health": "healthy"}
        with (
            patch.object(host, "inspect", return_value=(info, None)) as inspect,
            patch.object(host, "log_summary", return_value={"database_error": 2}),
            patch.object(host, "http_check", return_value=("unreachable", "No response")) as ping,
        ):
            result = host.container_check("immich", check_startup=False)
        inspect.assert_called_once_with("immich_server", timeout=6)
        ping.assert_called_once_with("http://127.0.0.1:2283/api/server/ping", "immich")
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["signals"], {"database_error": 2})
        self.assertIsNone(result["action"])

    def test_private_route_checks_https_api_when_backend_is_healthy(self):
        with patch.object(host, "http_check", return_value=(None, "Application response OK")) as ping:
            result = host.immich_route(self.serve_config(), self.hostname, healthy())
        ping.assert_called_once_with(f"https://{self.endpoint}/api/server/ping", "immich")
        self.assertEqual(result["state"], "healthy")

    def test_route_detects_funnel_or_wrong_proxy_with_backend_down(self):
        with patch.object(host, "http_check") as ping:
            public = host.immich_route(self.serve_config(funnel=True), self.hostname, failed())
            wrong_proxy = host.immich_route(self.serve_config(proxy="http://127.0.0.1:13378"), self.hostname, failed())
            waiting = host.immich_route(self.serve_config(), self.hostname, failed())
        ping.assert_not_called()
        self.assertEqual(public["fault"], "public_immich")
        self.assertEqual(wrong_proxy["fault"], "route_configuration")
        self.assertEqual(waiting["state"], "checking")
        self.assertIsNone(waiting["fault"])


class PortfolioChecks(unittest.TestCase):
    def test_checks_verify_homepage_and_pdf_contents(self):
        fixtures = (
            ("portfolio-home", b"<title>Colton Hatfield - Portfolio</title>", "healthy"),
            ("portfolio-home", b"<title>Parked domain</title>", "failed"),
            ("portfolio-resume", b"%PDF-1.7", "healthy"),
            ("portfolio-resume", b"<html>Portfolio fallback</html>", "failed"),
        )
        for kind, payload, expected in fixtures:
            with self.subTest(kind=kind, expected=expected), patch.object(host, "build_opener") as opener:
                reply = opener.return_value.open.return_value.__enter__.return_value
                reply.read = io.BytesIO(payload).read
                reply.status = 200
                result = host.portfolio_check("Portfolio", host.PORTFOLIO, kind)
                self.assertEqual(result["state"], expected)
                self.assertIsNone(result["action"])

    def test_tls_failure_is_a_manual_incident(self):
        with patch.object(host, "build_opener") as opener:
            opener.return_value.open.side_effect = URLError(ssl.SSLCertVerificationError("fixture"))
            result = host.portfolio_check("Portfolio", host.PORTFOLIO, "portfolio-home")
        self.assertEqual(result["fault"], "tls_error")
        self.assertEqual(result["state"], "failed")
        self.assertIsNone(result["action"])


class PhoneAlerts(unittest.TestCase):
    def test_local_ntfy_publishes_with_token_and_without_proxy(self):
        item = {"incident": 1, "label": "Test", "message": "Test notification"}
        with patch.dict(os.environ, {
            "OPS_NTFY_URL": "http://oracle-ntfy/oracle-alerts",
            "OPS_NTFY_TOKEN": "tk_test",
            "OPS_DASHBOARD_URL": "",
        }), patch.object(monitor, "build_opener") as opener, patch.object(monitor, "store") as delivery:
            delivery.next_event.side_effect = [item, None]
            notifications = monitor.Notifications()
            self.assertTrue(notifications.enabled)
            proxy, redirects = opener.call_args.args
            self.assertEqual(proxy.proxies, {})
            self.assertIsInstance(redirects, monitor.RejectRedirect)
            notifications.flush()
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, "http://oracle-ntfy/oracle-alerts")
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(request.get_header("Authorization"), "Bearer tk_test")
            self.assertIsNone(request.get_header("Click"))
            delivery.finish_event.assert_called_once_with(item, True)

    def test_untrusted_plain_http_urls_remain_disabled(self):
        urls = [
            "http://example.com/oracle-alerts",
            "http://oracle-ntfy.example.com/oracle-alerts",
            "http://oracle-ntfy@outside.example/oracle-alerts",
            "http://oracle-ntfy:8080/oracle-alerts",
            "http://oracle-ntfy/a/b",
            "http://oracle-ntfy/oracle-alerts?redirect=example.com",
        ]
        for url in urls:
            with self.subTest(url=url), patch.dict(os.environ, {
                "OPS_NTFY_URL": url, "OPS_NTFY_TOKEN": "tk_test", "OPS_DASHBOARD_URL": "",
            }), patch.object(monitor, "store") as delivery:
                self.assertFalse(monitor.Notifications().enabled)
                delivery.set_delivery.assert_called_once_with("misconfigured")


class StudyPlannerChecks(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.hub_db = Path(folder) / "monitor.sqlite3"
        self.now = 1_796_429_000
        study.initialize(self.hub_db)

    def update(self, **values):
        with study.database(self.hub_db) as conn:
            for key, value in values.items():
                study.put(conn, key, value)

    def stamp(self, seconds_ago):
        return datetime.fromtimestamp(self.now - seconds_ago, tz=timezone.utc).isoformat()

    def test_stale_worker_reports_one_incident(self):
        self.update(worker_heartbeat=self.now - 30, status={"state": "failed"})
        checks = monitor.study_checks(self.hub_db, self.now)
        self.assertEqual(checks["study-sync"]["state"], "checking")
        incidents = list(store.findings(checks))
        self.assertEqual([(item[0], item[1], item[2]["action"]) for item in incidents],
                         [("study-worker", "availability", None)])

    def test_sync_failures_are_reported_without_private_details(self):
        for values, fault in (
            ({"status": {"state": "failed", "failure_stage": "google_calendar", "warnings": ["PRIVATE"]}}, "study_sync_failed"),
            ({"status": {"state": "published", "announcement_failures": 1, "warnings": ["PRIVATE"]}}, "study_announcement_feed_failed"),
            ({"status": {"state": "published"}, "worker_error": "PRIVATE"}, "study_sync_failed"),
        ):
            with self.subTest(fault=fault):
                self.update(**({"worker_heartbeat": self.now, "worker_error": ""} | values))
                checks = monitor.study_checks(self.hub_db, self.now)
                self.assertEqual(checks["study-worker"]["state"], "healthy")
                self.assertEqual(checks["study-sync"]["fault"], fault)
                self.assertNotIn("PRIVATE", str(checks))

    def test_overdue_sync_only_alerts_when_scheduled(self):
        self.update(worker_heartbeat=self.now, status={"state": "published", "checked_at": self.stamp(1930)})
        self.assertEqual(monitor.study_checks(self.hub_db, self.now)["study-sync"]["state"], "healthy")
        self.update(preferences={"automatic": True})
        self.assertEqual(monitor.study_checks(self.hub_db, self.now)["study-sync"]["fault"], "study_sync_stale")
        self.update(running=True)
        self.assertEqual(monitor.study_checks(self.hub_db, self.now)["study-sync"]["state"], "checking")
        self.update(running=False, status={"state": "published", "checked_at": self.stamp(10)})
        self.assertEqual(monitor.study_checks(self.hub_db, self.now)["study-sync"]["state"], "healthy")


class ExternalHeartbeat(unittest.TestCase):
    def test_completed_scan_checks_in_even_when_a_service_is_down(self):
        url = "https://hc-ping.com/fixture"
        with (
            patch.object(monitor, "agent_request", return_value={"checks": {"portfolio-home": failed()}}),
            patch.object(store, "record_scan") as record,
            patch.object(monitor, "analyze") as analyze,
            patch.object(monitor, "send_heartbeat") as send,
        ):
            monitor.scan(url)
            record.assert_called_once()
            analyze.assert_called_once()
            send.assert_called_once_with(url)
            send.reset_mock()
            monitor.scan()
            send.assert_not_called()

    def test_observer_failure_leaves_the_external_check_unpinged(self):
        with (
            patch.object(monitor, "agent_request", side_effect=OSError("fixture")),
            patch.object(store, "note_agent_error", return_value=False),
            patch.object(monitor, "analyze"),
            patch.object(monitor, "send_heartbeat") as send,
        ):
            monitor.scan("https://hc-ping.com/fixture")
        send.assert_not_called()

    def test_ping_sends_no_data_and_hides_url_on_error(self):
        url = "https://hc-ping.com/fixture"
        with patch.object(monitor, "build_opener") as opener, patch("sys.stderr", new_callable=io.StringIO) as log:
            opener.return_value.open.side_effect = OSError(url)
            monitor.send_heartbeat(url)
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.get_method(), "POST")
            self.assertIsNone(request.data)
            self.assertNotIn(url, log.getvalue())


if __name__ == "__main__":
    unittest.main()
