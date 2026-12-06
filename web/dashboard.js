const element = id => document.getElementById(id);
const dialog = element("incident-dialog");
const formatter = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
const labels = {
  healthy: "Healthy", failed: "Failed", limited: "Limited check", unknown: "Unknown",
  checking: "Checking", unconfigured: "Unconfigured", analyzing: "Analyzing",
  pending: "Awaiting approval", review: "Manual review", approved: "Approved", applying: "Applying",
  verifying: "Verifying", resolved: "Verified", recovered: "Recovered",
  stale: "Proposal outdated", expired: "Approval expired", declined: "Declined", acknowledged: "Acknowledged",
};
const signals = {
  out_of_memory: "Out of memory", disk_full: "Disk full", storage_error: "Storage error",
  database_error: "Database error", permission_errors: "Permission errors", auth_failures: "Authentication failures",
  unexpected_ssh_login: "Accepted SSH login for another account",
  security_warning: "Security warning", updater_failure: "Deployment error", fatal_error: "Fatal error",
  repeated_errors: "Repeated errors",
};
const delivery = {
  dashboard: "Dashboard alerts. Browser alerts work while this page is open.",
  push: "Private push notifications configured.",
  trouble: "Push delivery failed. Check the latest notification for its delivery status.",
  misconfigured: "Push settings are incomplete. Dashboard notifications remain available.",
};
const reviewStates = new Set(["review", "failed", "stale", "expired"]);
let snapshot;
let selected;
let incidentData;
let refreshInProgress = false;
let refreshAgain = false;
let deciding = false;
let lastAlertId = 0;

function node(tag, text, className) {
  const result = document.createElement(tag);
  if (text !== undefined) result.textContent = text;
  if (className) result.className = className;
  return result;
}

function pill(state, label = labels[state]) {
  return node("span", label, "pill " + state);
}

function reviewButton(id, label = "View incident") {
  const control = node("button", label, "button secondary");
  control.type = "button";
  control.addEventListener("click", () => openIncident(id));
  return control;
}

function date(value) {
  return value == null ? "—" : formatter.format(value * 1000);
}

function status(id, message, error = false) {
  const region = element(id);
  region.textContent = message;
  region.classList.toggle("error", error);
  region.hidden = !message;
}

async function request(path, method = "GET") {
  const response = await fetch(path, { method, headers: { "X-Automation-Hub": "1" }, cache: "no-store" });
  if (response.status === 401) throw new Error("Sign in to the dashboard again.");
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || "The request failed.");
  return body;
}

function renderIncidents() {
  const list = element("incident-list");
  const all = element("incident-filter").value === "all";
  const incidents = snapshot.incidents.filter(incident => all || incident.active);
  const rows = incidents.map(incident => {
    const row = node("li", undefined, "record");
    const group = node("div");
    const heading = node("div", undefined, "record-title");
    heading.append(node("strong", incident.label), pill(incident.status));
    const summary = incident.kind === "logs" ? "Recent logs matched an alert pattern."
      : incident.kind === "log_coverage" ? "Log source unavailable." : incident.evidence.detail;
    group.append(heading, node("p", summary, "record-summary"),
      node("p", "#" + incident.id + " · " + date(incident.opened), "meta"));
    row.append(group, reviewButton(incident.id, incident.status === "pending" ? "Review repair" : "View incident"));
    return row;
  });
  list.replaceChildren(...(rows.length ? rows : [node("li", all ? "No incident history yet." : "No open incidents.", "empty")]));
}

function renderChecks(checks) {
  const rows = Object.values(checks).map(check => {
    const row = node("li", undefined, "check");
    const title = node("div", undefined, "record-title");
    title.append(node("strong", check.label), pill(check.state));
    if (Object.keys(check.signals).length) title.append(pill("review", "Log alert"));
    row.append(title, node("p", check.detail, "record-summary"));
    if (check.logs === "unavailable") row.append(node("p", "Logs unavailable", "meta"));
    const found = Object.entries(check.signals);
    if (found.length) {
      row.append(node("p", found.map(([key, count]) => (signals[key] || key) + " (" + count + ")").join(" · "), "meta"));
    }
    return row;
  });
  element("check-list").replaceChildren(...(rows.length ? rows : [node("li", "Waiting for the first host scan.", "empty")]));
}

function showBrowserAlert(events, previous) {
  if (!("Notification" in window) || Notification.permission !== "granted") return;
  const event = events.find(item => item.unread && item.id > lastAlertId);
  if (!event || !previous) {
    lastAlertId = Math.max(lastAlertId, events[0]?.id || 0);
    return;
  }
  lastAlertId = event.id;
  try {
    const alert = new Notification(event.label, { body: event.message, tag: "oracle-incident-" + event.incident });
    alert.onclick = () => {
      window.focus();
      openIncident(event.incident);
      alert.close();
    };
  } catch {
    element("enable-alerts").hidden = true;
  }
}

function renderNotifications(previous) {
  const events = snapshot.notifications;
  const rows = events.map(event => {
    const row = node("li", undefined, "record" + (event.unread ? " unread" : ""));
    const group = node("div");
    const push = { sent: "Push sent", retrying: "Push retry pending", failed: "Push failed" }[event.delivery];
    group.append(node("strong", event.label), node("p", event.message, "record-summary"),
      node("p", [date(event.created), push].filter(Boolean).join(" · "), "meta"));
    row.append(group, reviewButton(event.incident));
    return row;
  });
  element("event-list").replaceChildren(...(rows.length ? rows : [node("li", "No notifications yet.", "empty")]));
  element("mark-read").disabled = !snapshot.unread;
  element("notification-link").textContent = snapshot.unread ? "Notifications (" + snapshot.unread + ")" : "Notifications";
  element("delivery-state").textContent = delivery[snapshot.monitor.delivery];
  showBrowserAlert(events, previous);
}

function renderMonitor(previous) {
  const { monitor, incidents, revision } = snapshot;
  const online = monitor.heartbeat != null && Date.now() / 1000 - monitor.heartbeat < 180;
  const current = online && !monitor.observer_error && monitor.scanned != null;
  const text = !online ? "Monitor offline" : monitor.observer_error ? "Host agent offline"
    : current ? "Monitor online" : "Waiting for host agent";
  const indicator = element("monitor-status");
  indicator.textContent = text;
  indicator.className = "pill " + (current ? "healthy" : online ? "checking" : "failed");
  element("last-scan").textContent = monitor.started ? "Checking services…" : monitor.scanned
    ? (current ? "Last checked " : "Last successful scan ") + date(monitor.scanned)
    : "Waiting for the first host scan";
  element("run-check").disabled = !online || Boolean(monitor.started || monitor.requested);
  element("revision").textContent = "Deployment " + revision.slice(0, 12);
  const checks = Object.values(monitor.checks);
  element("healthy-count").textContent = current ? checks.filter(check => check.state === "healthy" && check.logs !== "unavailable" && !Object.keys(check.signals).length).length + " / " + checks.length : "–";
  element("approval-count").textContent = incidents.filter(incident => incident.active && incident.status === "pending").length;
  element("review-count").textContent = incidents.filter(incident => incident.active && reviewStates.has(incident.status)).length;
  if (monitor.observer_error) {
    status("notice", "Host agent unavailable. The checks below show the last successful scan. See the deployment instructions.", true);
  } else if (!online) {
    status("notice", "The monitor has stopped reporting. Check the worker container on the VM.", true);
  } else if (previous?.monitor.observer_error || !previous?.monitor.heartbeat) {
    status("notice", "");
  }
  if (JSON.stringify(previous?.monitor.checks) !== JSON.stringify(monitor.checks)) renderChecks(monitor.checks);
  if (JSON.stringify(previous?.incidents) !== JSON.stringify(incidents)) renderIncidents();
  if (JSON.stringify(previous?.notifications) !== JSON.stringify(snapshot.notifications)
      || previous?.monitor.delivery !== monitor.delivery || previous?.unread !== snapshot.unread) {
    renderNotifications(previous);
  }
}

function renderIncident(incident) {
  if (JSON.stringify(incidentData) === JSON.stringify(incident)) return;
  incidentData = incident;
  element("incident-title").textContent = incident.label + " · #" + incident.id;
  element("incident-meta").textContent = [labels[incident.status], date(incident.opened), incident.analysis_source]
    .filter(Boolean).join(" · ");
  element("evidence").textContent = incident.evidence.detail;
  element("signal-list").replaceChildren(...Object.entries(incident.evidence.signals).map(([key, count]) =>
    node("li", (signals[key] || key) + " · " + count + " in recent logs")));
  element("diagnosis").textContent = incident.diagnosis || "Analysis pending.";
  element("guidance").textContent = incident.guidance || "Waiting for analysis.";
  const pending = incident.active && incident.status === "pending";
  element("repair-proposal").hidden = !pending;
  if (pending) {
    const action = incident.action === "start" ? "Start" : "Restart";
    element("proposal-title").textContent = action + " " + incident.label;
    element("proposal-impact").textContent = action === "Start"
      ? "Start the stopped container. The monitor will then recheck the service."
      : "Active sessions may briefly disconnect. The monitor will then recheck the service.";
    element("approval-expiry").textContent = "Approval expires " + date(incident.expires);
    element("approve").textContent = "Approve " + action.toLowerCase();
  }
  element("acknowledge").hidden = incident.status !== "review";
  element("repair-result").hidden = !incident.result;
  element("repair-result").textContent = incident.result || "";
  element("incident-history").hidden = !incident.history.length;
  element("history-list").replaceChildren(...incident.history.map(item => node("li", date(item.created) + " · " + item.message)));
}

async function openIncident(id) {
  selected = id;
  status("decision-error", "");
  try {
    const incident = await request("/api/incidents/" + id);
    if (selected !== id) return;
    renderIncident(incident);
    if (!dialog.open) dialog.showModal();
  } catch (error) {
    status("notice", error.message, true);
  }
}

async function decision(action) {
  if (deciding || !selected) return;
  deciding = true;
  const id = selected;
  const controls = [element("approve"), element("decline"), element("acknowledge")];
  controls.forEach(control => { control.disabled = true; });
  status("decision-error", "");
  try {
    await request("/api/incidents/" + id + "/" + action, "POST");
    await refresh();
  } catch (error) {
    status("decision-error", error.message, true);
  } finally {
    deciding = false;
    controls.forEach(control => { control.disabled = false; });
  }
}

async function refresh() {
  if (refreshInProgress) {
    refreshAgain = true;
    return;
  }
  refreshInProgress = true;
  try {
    const previous = snapshot;
    snapshot = await request("/api/monitor");
    renderMonitor(previous);
    if (dialog.open && selected) {
      const id = selected;
      const incident = await request("/api/incidents/" + id);
      if (selected === id && dialog.open) renderIncident(incident);
    }
  } catch (error) {
    status("notice", error.message, true);
  } finally {
    refreshInProgress = false;
    if (refreshAgain) {
      refreshAgain = false;
      refresh();
    }
  }
}

element("incident-filter").addEventListener("change", () => { if (snapshot) renderIncidents(); });
element("close-incident").addEventListener("click", () => dialog.close());
dialog.addEventListener("close", () => { selected = undefined; incidentData = undefined; });
for (const action of ["approve", "decline", "acknowledge"]) {
  element(action).addEventListener("click", () => decision(action));
}
element("run-check").addEventListener("click", async () => {
  element("run-check").disabled = true;
  try {
    await request("/api/monitor/check", "POST");
    await refresh();
  } catch (error) {
    status("notice", error.message, true);
    element("run-check").disabled = false;
  }
});
element("mark-read").addEventListener("click", async () => {
  const latest = snapshot.notifications[0]?.id;
  if (!latest) return;
  try {
    await request("/api/notifications/read/" + latest, "POST");
    await refresh();
  } catch (error) {
    status("notice", error.message, true);
  }
});
if ("Notification" in window && Notification.permission === "default") {
  element("enable-alerts").hidden = false;
  element("enable-alerts").addEventListener("click", async () => {
    try {
      const permission = await Notification.requestPermission();
      element("enable-alerts").hidden = permission !== "default";
      if (permission === "granted") status("notice", "Browser alerts enabled while this page is open.");
    } catch {
      status("notice", "This browser could not enable alerts.", true);
    }
  });
}
refresh();
const fromLink = new URLSearchParams(window.location.search).get("incident");
if (fromLink && /^[1-9][0-9]{0,17}$/.test(fromLink)) openIncident(fromLink);
setInterval(refresh, 5000);
