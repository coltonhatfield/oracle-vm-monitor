import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from statistics import median
from tempfile import NamedTemporaryFile
from uuid import uuid4
from zoneinfo import ZoneInfo

from study_sources import AVAILABILITY, DEADLINE, URLS, UTC, ZONE, identity, iso, source_link, text_of, validate_feed


DEFAULTS = {
    "calendar": "", "announcements": [], "busy_calendars": ["primary"],
    "day_start": "17:00", "day_end": "22:00", "daily_minutes": 180,
    "automatic": False, "allow_ai": False,
}
WORK_TYPES = {"exam": 150, "project": 180, "paper": 150, "lab": 90, "quiz": 35,
              "discussion": 35, "reading": 45, "assignment": 75}


def eastern():
    return ZoneInfo(ZONE)


def unpack(raw):
    return json.loads(raw) if raw else {}


@contextmanager
def database(hub_db):
    conn = sqlite3.connect(hub_db.with_name("study.sqlite3"), timeout=8)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def initialize(hub_db):
    with database(hub_db) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS items (
                id TEXT PRIMARY KEY, source TEXT NOT NULL, data TEXT NOT NULL,
                missing INTEGER NOT NULL DEFAULT 0, notes TEXT NOT NULL DEFAULT '',
                estimate INTEGER, actual INTEGER, done INTEGER NOT NULL DEFAULT 0,
                completed_at TEXT, base_at_completion INTEGER, type_at_completion TEXT,
                ai TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS entries (
                calendar TEXT NOT NULL, key TEXT NOT NULL, id TEXT NOT NULL,
                PRIMARY KEY (calendar, key)
            );
        """)


def runtime(hub_db):
    path = hub_db.with_name("study-runtime.json")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def save_runtime(hub_db, values):
    path = hub_db.with_name("study-runtime.json")
    with NamedTemporaryFile(dir=path.parent, prefix=".study-runtime-", delete=False, mode="w", encoding="utf-8") as dest:
        temporary = dest.name
        try:
            json.dump(values, dest)
            dest.flush()
            os.fsync(dest.fileno())
        except BaseException:
            dest.close()
            os.unlink(temporary)
            raise
    try:
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def get(conn, key, default=None):
    value = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return json.loads(value[0]) if value else default


def put(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, json.dumps(value)))


def settings(conn, secrets):
    return DEFAULTS | get(conn, "preferences", {}) | {
        "calendar": os.environ.get("STUDY_BRIGHTSPACE_ICS") or secrets.get("calendar", ""),
        "announcements": secrets.get("announcements", []),
    }


def save_preferences(conn, hub_db, payload):
    secrets = runtime(hub_db)
    old = settings(conn, secrets)
    clean = old.copy()
    calendar = str(payload.get("calendar", "")).strip()
    if len(calendar) > 2400:
        raise ValueError("The calendar URL is too long.")
    if calendar:
        clean["calendar"] = validate_feed(calendar, calendar=True)
    if payload.get("clear_calendar") is True:
        clean.update(calendar="", automatic=False)
    new_urls = payload.get("announcements", "")
    if not isinstance(new_urls, str) or len(new_urls) > 24000:
        raise ValueError("Enter up to 12 announcement feeds, one link per line.")
    rss = [validate_feed(url.strip()) for url in new_urls.splitlines() if url.strip()]
    if payload.get("clear_announcements") is True:
        clean["announcements"] = []
    clean["announcements"] = list(dict.fromkeys(clean["announcements"] + rss))
    if len(clean["announcements"]) > 12:
        raise ValueError("Enter up to 12 announcement feeds.")
    busy = str(payload.get("busy_calendars", "primary"))
    if len(busy) > 1600:
        raise ValueError("Enter up to 15 calendar IDs, one per line.")
    clean["busy_calendars"] = list(dict.fromkeys(["primary", *(part.strip() for part in busy.splitlines() if part.strip())]))
    if len(clean["busy_calendars"]) > 15:
        raise ValueError("Enter up to 15 calendar IDs, one per line.")
    for key in ("day_start", "day_end"):
        value = str(payload.get(key, old[key]))
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):(?:00|15|30|45)", value):
            raise ValueError("Use 15-minute increments for study hours.")
        clean[key] = value
    if clean["day_start"] >= clean["day_end"]:
        raise ValueError("Study hours must end after they start on the same day.")
    clean["daily_minutes"] = minutes(payload.get("daily_minutes"), 15, 720, "Daily study limit")
    if payload.get("automatic") is True:
        if not clean["calendar"] or not secrets.get("google") or not get(conn, "calendar_published"):
            raise ValueError("Publish one successful manual sync before enabling automatic sync.")
        clean["automatic"] = True
    else:
        clean["automatic"] = False
    clean["allow_ai"] = payload.get("allow_ai") is True
    # Credentials stay in the private VM runtime file, outside the state database.
    save_runtime(hub_db, secrets | {"calendar": clean.pop("calendar"), "announcements": clean.pop("announcements")})
    put(conn, "preferences", clean)


def minutes(raw, low=1, high=10000, label="Minutes"):
    if not isinstance(raw, (str, int)) or isinstance(raw, bool) or not re.fullmatch(r"[0-9]{1,5}", str(raw)):
        raise ValueError(f"{label} must be a whole number from {low} to {high}.")
    value = int(raw)
    if not low <= value <= high:
        raise ValueError(f"{label} must be a whole number from {low} to {high}.")
    return value


def local_due(value):
    try:
        if len(value) == 10:
            return date.fromisoformat(value).isoformat()
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=eastern())
        return iso(parsed)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Enter a valid assignment due date and time.") from None


def upsert_source(conn, source, records):
    for raw in records:
        record = raw.copy()
        old = conn.execute("SELECT data FROM items WHERE id = ?", (record["id"],)).fetchone()
        if old and record.get("dated") is False:
            record["start"] = unpack(old["data"])["start"]
        conn.execute("""
            INSERT INTO items (id, source, data) VALUES (?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET data = excluded.data, missing = 0
        """, (record["id"], source, json.dumps(record)))


def mark_missing(conn, seen, cutoff):
    rows = conn.execute("SELECT id, data FROM items WHERE source = 'calendar' AND missing < 2").fetchall()
    missing = [(row["id"],) for row in rows if row["id"] not in seen and unpack(row["data"])["start"][:10] >= cutoff]
    conn.executemany("UPDATE items SET missing = missing + 1 WHERE id = ?", missing)


def add_item(conn, payload, now):
    title = text_of(str(payload.get("title", "")))[:300]
    if not title:
        raise ValueError("Enter an assignment title.")
    due = local_due(payload.get("due", ""))
    course = text_of(str(payload.get("course", "")))[:160]
    link = source_link(str(payload.get("link", "")))
    record = {"id": uuid4().hex, "kind": "deadline", "title": title, "course": course,
              "details": "", "link": link, "start": due, "end": "", "available": ""}
    upsert_source(conn, "manual", [record])
    edit_item(conn, payload | {"id": record["id"], "action": "save"}, now)


def edit_item(conn, payload, now):
    key = payload.get("id", "")
    if not isinstance(key, str):
        raise ValueError("Assignment not found.")
    row = conn.execute("SELECT * FROM items WHERE id = ?", (key,)).fetchone()
    if not row or unpack(row["data"])["kind"] not in {"deadline", "closes"}:
        raise ValueError("Assignment not found.")
    item = as_item(row)
    action = payload.get("action")
    if action == "save":
        if row["source"] == "manual" and payload.get("title"):
            record = unpack(row["data"])
            record.update(title=text_of(payload["title"])[:300], course=text_of(payload.get("course"))[:160],
                          link=source_link(str(payload.get("link", ""))), start=local_due(payload.get("due", "")))
            if not record["title"]:
                raise ValueError("Enter an assignment title.")
            conn.execute("UPDATE items SET data = ? WHERE id = ?", (json.dumps(record), key))
        notes = text_of(URLS.sub("[link]", str(payload.get("notes", ""))))[:3500]
        estimate = payload.get("estimate")
        estimate = None if estimate in ("", None) else minutes(estimate, 15, 1440, "Estimate")
        conn.execute("UPDATE items SET notes = ?, estimate = ? WHERE id = ?", (notes, estimate, key))
    elif action == "complete" or action == "progress":
        actual = minutes(payload.get("actual"), 1, 10000, "Actual time")
        if action == "complete":
            conn.execute("""UPDATE items SET done = 1, actual = ?, completed_at = ?,
                         base_at_completion = ?, type_at_completion = ? WHERE id = ?""",
                         (actual, iso(now), item["base_at_completion"] if item["done"] else baseline(item),
                          item["type_at_completion"] if item["done"] else work_type(item), key))
        else:
            conn.execute("UPDATE items SET actual = ? WHERE id = ?", (actual, key))
    elif action == "reopen":
        conn.execute("UPDATE items SET done = 0, completed_at = NULL WHERE id = ?", (key,))
    else:
        raise ValueError("Unknown assignment action.")


def as_item(row):
    return unpack(row["data"]) | {key: row[key] for key in (
        "source", "notes", "estimate", "actual", "done", "completed_at", "base_at_completion", "type_at_completion"
    )} | {"ai": unpack(row["ai"])}


def load_items(conn):
    return [as_item(row) for row in conn.execute("SELECT * FROM items WHERE missing < 2")]


def completed_items(conn):
    return [as_item(row) for row in conn.execute("SELECT * FROM items WHERE done = 1 ORDER BY completed_at")]


def work_type(item):
    words = item["title"].lower()
    types = {
        "exam": r"\b(exam|midterm|final exam|test)\b", "project": r"\b(project|presentation)\b",
        "paper": r"\b(essay|paper|report)\b", "lab": r"\blab\b", "quiz": r"\bquiz\b",
        "discussion": r"\b(discussion|forum)\b", "reading": r"\b(reading|read|chapter)\b",
    }
    return next((name for name, pattern in types.items() if re.search(pattern, words)), "assignment")


def ai_key(item):
    return identity(item["title"], item["course"], item["details"], item["notes"])


def current_ai(item):
    result = item["ai"]
    return result if result.get("key") == ai_key(item) else {}


def baseline(item):
    return item["estimate"] or current_ai(item).get("minutes") or WORK_TYPES[work_type(item)]


def estimate_for(item, history):
    base = baseline(item)
    if item["estimate"]:
        return base, 0
    comparable = [row for row in history if row["done"] and row["actual"] and row["base_at_completion"]
                  and row["type_at_completion"] == work_type(item) and row["id"] != item["id"]]
    same_course = [row for row in comparable if row["course"] == item["course"] and item["course"]]
    samples = (same_course if len(same_course) >= 3 else comparable)[-20:]
    ratios = [max(0.4, min(3, row["actual"] / row["base_at_completion"])) for row in samples]
    weight = len(ratios) / (len(ratios) + 4)
    adjusted = base * (1 + weight * (median(ratios) - 1)) if ratios else base
    return max(15, min(1440, round(adjusted / 15) * 15)), len(ratios)


def effective_due(item):
    value = item["start"]
    if len(value) == 10:
        # An unspecified time stays all-day in Calendar. Plan to finish before that day.
        return datetime.combine(date.fromisoformat(value), time.min, eastern()).astimezone(UTC)
    return datetime.fromisoformat(value).astimezone(UTC)


def task_key(item):
    return item["course"].casefold(), AVAILABILITY.sub("", DEADLINE.sub("", item["title"])).strip().casefold()


def assignment_items(items):
    due_keys = {task_key(item) for item in items if item["kind"] == "deadline"}
    return [item for item in items if item["kind"] == "deadline" or
            (item["kind"] == "closes" and task_key(item) not in due_keys)]


def work_windows(config, limit, busy, now):
    start = time.fromisoformat(config["day_start"])
    end = time.fromisoformat(config["day_end"])
    eastern_today = now.astimezone(eastern()).date()
    for index in range(21):
        day = eastern_today + timedelta(days=index)
        left = datetime.combine(day, start, eastern()).astimezone(UTC)
        right = datetime.combine(day, end, eastern()).astimezone(UTC)
        while left + timedelta(minutes=15) <= min(limit, right):
            next_slot = left + timedelta(minutes=15)
            if left >= now and not any(a < next_slot and b > left for a, b in busy):
                yield day, left, next_slot
            left = next_slot


def plan(items, config, busy, now, history):
    horizon = now + timedelta(days=21)
    slots = list(work_windows(config, horizon, busy, now))
    remaining_slots = {start for _, start, _ in slots}
    daily = {}
    blocks, results = [], {}
    opened = {task_key(item): effective_due(item) for item in items if item["kind"] == "opens"}
    closes = {task_key(item): effective_due(item) for item in items if item["kind"] == "closes"}
    for item in sorted(assignment_items(items), key=effective_due):
        estimate, samples = estimate_for(item, history)
        remaining = 0 if item["done"] else max(15, estimate - (item["actual"] or 0))
        due = effective_due(item)
        if cutoff := closes.get(task_key(item)):
            due = min(due, cutoff)
        available = item.get("available")
        release = effective_due({"start": available}) if available else opened.get(task_key(item), now)
        item_blocks = []
        if due <= horizon and remaining and due >= now:
            for day, start, end in slots:
                if start < release or end > due or start not in remaining_slots or daily.get(day, 0) + 15 > config["daily_minutes"]:
                    continue
                remaining_slots.remove(start)
                daily[day] = daily.get(day, 0) + 15
                if item_blocks and item_blocks[-1]["end"] == start and start - item_blocks[-1]["start"] < timedelta(minutes=75):
                    item_blocks[-1]["end"] = end
                else:
                    item_blocks.append({"id": item["id"], "start": start, "end": end})
                remaining = max(0, remaining - 15)
                if not remaining:
                    break
        blocks.extend(item_blocks)
        results[item["id"]] = {"minutes": estimate, "samples": samples, "unplaced": remaining,
                               "planned": sum(int((b["end"] - b["start"]).total_seconds() / 60) for b in item_blocks),
                               "in_window": now <= due <= horizon}
    return blocks, results


def dashboard(conn, hub_db):
    secrets = runtime(hub_db)
    config = settings(conn, secrets)
    now = datetime.now(UTC)
    cutoff = (now - timedelta(days=21)).date().isoformat()
    items = load_items(conn)
    results = get(conn, "plan", {})
    active = sorted((item for item in assignment_items(items) if item["start"][:10] >= cutoff), key=effective_due)
    announcement_sources = {"rss:" + identity(url) for url in config["announcements"]}
    return {
        "preferences": {key: config[key] for key in DEFAULTS if key not in {"calendar", "announcements"}},
        "has_calendar": bool(config["calendar"]), "announcement_count": len(config["announcements"]),
        "google": bool(secrets.get("google")), "calendar_ids": get(conn, "calendar_ids", {}),
        "published": bool(get(conn, "calendar_published")), "status": get(conn, "status", {}),
        "items": [item | {"ai": current_ai(item) if config["allow_ai"] else {},
                          "planning": results.get(item["id"], {})} for item in active],
        "announcements": sorted((item for item in items if item["kind"] == "announcement"
                                 and item["source"] in announcement_sources),
                                key=lambda item: item["start"], reverse=True)[:30],
        "blocks": get(conn, "blocks", []),
    }
