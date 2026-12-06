const byId = id => document.getElementById(id);
const setup = byId("study-setup");
const taskDialog = byId("assignment-dialog");
const setupForm = byId("setup-form");
const assignmentForm = byId("assignment-form");
const timeForm = byId("time-form");
const eastern = new Intl.DateTimeFormat(undefined, {dateStyle: "medium", timeStyle: "short", timeZone: "America/New_York"});
const dayOnly = new Intl.DateTimeFormat(undefined, {dateStyle: "medium", timeZone: "UTC"});
const localInputDate = new Intl.DateTimeFormat("sv-SE", {dateStyle: "short", timeStyle: "short", timeZone: "America/New_York"});
let snapshot;
let selectedTask;
let fetching = false;

function make(tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function message(id, text, error = false) {
  const notice = byId(id);
  notice.textContent = text;
  notice.hidden = !text;
  notice.classList.toggle("error", error);
}

function dateLabel(value) {
  if (!value) return "";
  return value.length === 10 ? dayOnly.format(new Date(value + "T12:00:00Z")) + " · time unspecified" : eastern.format(new Date(value));
}

function duration(value) {
  if (value < 60) return `${value} min`;
  const minutes = value % 60;
  return `${Math.floor(value / 60)} hr${minutes ? ` ${minutes} min` : ""}`;
}

async function api(path = "", body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json", "X-Automation-Hub": "1"},
    body: JSON.stringify(body),
  };
  const response = await fetch("/api/study" + path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "The study planner could not load.");
  return data;
}

function records(id, rows, empty) {
  byId(id).replaceChildren(...(rows.length ? rows : [make("li", empty, "study-row empty")]));
}

function assignmentRow(item) {
  const row = make("li", "", "study-row");
  const details = make("div");
  details.append(make("strong", item.title));
  const label = item.kind === "closes" ? "Closes" : "Due";
  details.append(make("p", [item.course, `${label} ${dateLabel(item.start)} ET`].filter(Boolean).join(" · "), "meta"));
  const plan = item.planning;
  if (item.done) {
    details.append(make("p", `Completed · ${duration(item.actual)} logged`, "meta"));
  } else if (plan) {
    let line = `${duration(plan.minutes)} estimated`;
    if (plan.samples) line += ` · based on ${plan.samples} similar completed ${plan.samples === 1 ? "assignment" : "assignments"}`;
    if (item.actual) line += ` · ${duration(item.actual)} logged`;
    if (plan.planned) line += ` · ${duration(plan.planned)} scheduled`;
    details.append(make("p", line, "meta"));
    if (plan.in_window && plan.unplaced) details.append(make("p", `${duration(plan.unplaced)} could not fit before the deadline.`, "study-shortfall"));
  }
  const open = make("button", item.done ? "View time" : "Details & time", "button secondary");
  open.type = "button";
  open.addEventListener("click", () => openTask(item));
  row.append(details, open);
  return row;
}

function render() {
  const state = snapshot;
  const last = state.status.checked_at ? ` · ${dateLabel(state.status.checked_at)} ET` : "";
  const syncing = state.running || state.queued;
  const label = state.status.state === "failed" ? "Last sync failed" :
    state.status.state === "published" ? "Calendar sync finished" :
    state.status.state === "preview" ? "Preview ready" : "Connect your Brightspace calendar in Setup";
  byId("sync-status").textContent = syncing ? (state.running ? "Sync in progress…" : "Sync queued…") : label + last;
  byId("run-study").disabled = syncing || !state.has_calendar || !state.worker_online;
  byId("setup-open").disabled = false;
  byId("add-open").disabled = false;
  const warnings = [...(state.status.warnings || [])];
  if (state.worker_error) warnings.push(state.worker_error);
  if (!state.worker_online) warnings.push("The Study planner worker is offline. Try again shortly.");
  const warningList = byId("sync-warnings");
  warningList.replaceChildren(...warnings.map(warning => make("li", warning)));
  warningList.hidden = !warnings.length;
  const items = state.items.filter(item => !item.done || byId("show-completed").checked);
  records("assignments", items.map(assignmentRow), "No assignments to show. Add one or run a Brightspace sync.");
  records("blocks", state.blocks.filter(block => Date.parse(block.end) > Date.now()).slice(0, 20).map(block => {
    const row = make("li", "", "study-row");
    const details = make("div");
    details.append(make("strong", block.title), make("p", `${dateLabel(block.start)} ET · ${duration((Date.parse(block.end) - Date.parse(block.start)) / 60000)}`, "meta"));
    row.append(details);
    return row;
  }), "No upcoming study blocks.");
  records("announcements", state.announcements.map(announcement => {
    const row = make("li", "", "study-row");
    const details = make("div");
    details.append(make("strong", announcement.title), make("p", [announcement.course, dateLabel(announcement.start)].filter(Boolean).join(" · "), "meta"));
    if (announcement.details) {
      const disclosure = make("details");
      disclosure.append(make("summary", "Read announcement"), make("p", announcement.details, "study-description"));
      details.append(disclosure);
    }
    if (announcement.link) {
      const link = make("a", "Open in Brightspace", "meta");
      link.href = announcement.link;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      details.append(link);
    }
    row.append(details);
    return row;
  }), state.announcement_count ? "No announcements imported yet." : "Add course RSS feeds in Setup.");
}

async function refresh() {
  if (fetching) return;
  fetching = true;
  try {
    const data = await api();
    const changed = JSON.stringify(snapshot) !== JSON.stringify(data);
    snapshot = data;
    if (changed) render();
  } catch (error) {
    message("notice", error.message, true);
  } finally {
    fetching = false;
  }
}

function openSetup() {
  setupForm.reset();
  byId("google-form").reset();
  message("setup-message", "");
  const config = snapshot.preferences;
  for (const key of ["day_start", "day_end", "daily_minutes"]) setupForm.elements[key].value = config[key];
  setupForm.elements.busy_calendars.value = config.busy_calendars.filter(id => id !== "primary").join("\n");
  setupForm.elements.automatic.checked = config.automatic;
  setupForm.elements.automatic.disabled = !snapshot.published;
  setupForm.elements.allow_ai.checked = config.allow_ai;
  byId("automatic-hint").hidden = snapshot.published;
  byId("source-summary").textContent = `${snapshot.has_calendar ? "Calendar feed saved." : "No calendar feed saved."} ${snapshot.announcement_count} course announcement feeds saved.`;
  byId("google-summary").textContent = snapshot.google ? "Connection saved. Run sync to verify access." : "Connect Google to publish events and use your busy times.";
  setup.showModal();
}

function openTask(item) {
  selectedTask = item;
  assignmentForm.reset();
  timeForm.reset();
  const manual = !item;
  const editable = manual || item.source === "manual";
  byId("manual-fields").hidden = !editable;
  assignmentForm.elements.title.required = editable;
  assignmentForm.elements.due.required = editable;
  assignmentForm.elements.title.value = editable ? item?.title || "" : "";
  assignmentForm.elements.course.value = editable ? item?.course || "" : "";
  assignmentForm.elements.link.value = editable ? item?.link || "" : "";
  assignmentForm.elements.due.value = editable && item ? localInputDate.format(new Date(item.start)).replace(" ", "T") : "";
  timeForm.hidden = manual;
  byId("task-heading").textContent = item?.title || "Add assignment";
  byId("task-meta").textContent = item ? [item.course, dateLabel(item.start)].filter(Boolean).join(" · ") : "";
  assignmentForm.elements.notes.value = item?.notes || "";
  assignmentForm.elements.estimate.value = item?.estimate ?? "";
  timeForm.elements.actual.value = item?.actual ?? "";
  timeForm.querySelector('[value="progress"]').hidden = !!item?.done;
  timeForm.querySelector('[value="complete"]').textContent = item?.done ? "Update logged time" : "Mark done";
  byId("reopen").hidden = !item?.done;
  const details = [item?.details, item?.ai?.plan].filter(Boolean).join("\n\n");
  byId("task-details").textContent = details;
  byId("task-details").hidden = !details;
  byId("task-link").hidden = !item?.link;
  if (item?.link) byId("task-link").href = item.link;
  message("task-message", "");
  taskDialog.showModal();
}

async function submit(button, path, body, status, success) {
  button.disabled = true;
  try {
    await api(path, body);
    success();
    await refresh();
  } catch (error) {
    message(status, error.message, true);
  } finally {
    button.disabled = false;
  }
}

document.querySelectorAll(".close-dialog").forEach(button => button.addEventListener("click", () => button.closest("dialog").close()));
byId("setup-open").addEventListener("click", openSetup);
byId("add-open").addEventListener("click", () => openTask(null));
byId("show-completed").addEventListener("change", () => snapshot && render());
byId("run-study").addEventListener("click", event => submit(event.currentTarget, "/run", {}, "notice", () => message("notice", "")));
setupForm.addEventListener("submit", event => {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(setupForm));
  for (const key of ["automatic", "allow_ai", "clear_announcements"]) data[key] = setupForm.elements[key].checked;
  submit(event.submitter, "/setup", data, "setup-message", () => {
    setupForm.elements.calendar.value = "";
    setupForm.elements.announcements.value = "";
    setupForm.elements.clear_announcements.checked = false;
    setup.close();
    message("notice", "Setup saved. Run sync to apply the changes.");
  });
});
byId("google-form").addEventListener("submit", async event => {
  event.preventDefault();
  const file = byId("google-credentials").files[0];
  let credentials;
  try {
    if (!file || file.size > 12000) throw new Error();
    credentials = JSON.parse(await file.text());
  } catch {
    message("setup-message", "Select the JSON connection file created by the Google authorization script.", true);
    return;
  }
  submit(event.submitter, "/google", credentials, "setup-message", () => {
    byId("google-form").reset();
    setup.close();
    message("notice", "Google connection saved. Run sync to verify access and publish the plan.");
  });
});
assignmentForm.addEventListener("submit", event => {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(assignmentForm));
  const path = selectedTask ? "/item" : "/add";
  if (selectedTask) Object.assign(data, {id: selectedTask.id, action: "save"});
  submit(event.submitter, path, data, "task-message", () => taskDialog.close());
});
timeForm.addEventListener("submit", event => {
  event.preventDefault();
  const data = {id: selectedTask.id, action: event.submitter.value, actual: timeForm.elements.actual.value};
  submit(event.submitter, "/item", data, "task-message", () => taskDialog.close());
});
byId("reopen").addEventListener("click", event => {
  submit(event.currentTarget, "/item", {id: selectedTask.id, action: "reopen"}, "task-message", () => taskDialog.close());
});

refresh();
setInterval(refresh, 5000);
