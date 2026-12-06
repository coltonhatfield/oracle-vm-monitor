import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

from study import DEFAULTS, database, estimate_for, initialize, load_items, mark_missing, plan, upsert_source
from study_google import GoogleError, reconcile, source_event
from study_sources import UTC, parse_announcements, parse_calendar, validate_feed


NOW = datetime(2026, 12, 4, 21, 0, tzinfo=UTC)
START = "2026-12-06T23:55:00+00:00"


def calendar(stamp="20261206T235500Z"):
    return "\r\n".join((
        "BEGIN:VCALENDAR", "VERSION:2.0", "BEGIN:VEVENT", "UID:585-121@purdue.brightspace.com",
        f"DTSTART:{stamp}", "DTEND:20261207T000000Z", "SUMMARY:Homework 01 - Due", "LOCATION:Course A",
        "DESCRIPTION:Instructions\\nhttps://purdue.brightspace.com/d2l/lms/dropbox/user/folders_list.d2l?ou=7",
        "END:VEVENT", "BEGIN:VEVENT", "UID:585-122@purdue.brightspace.com", "DTSTART;VALUE=DATE:20261205",
        "SUMMARY:Homework 01 - Available", "LOCATION:Course A", "END:VEVENT",
        "BEGIN:VTODO", "UID:585-123@purdue.brightspace.com", "DUE:20261207T230000Z", "SUMMARY:Read Chapter Three",
        "END:VTODO", "END:VCALENDAR", "",
    )).encode()


class StudyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hub_db = Path(self.tmp.name) / "monitor.sqlite3"
        initialize(self.hub_db)

    def test_deadlines_preserve_time_and_id_across_update(self):
        records, count = parse_calendar(calendar(), date(2026, 12, 4))
        changed, _ = parse_calendar(calendar("20261206T225500Z"), date(2026, 12, 4))
        self.assertEqual(count, 3)
        self.assertEqual([item["kind"] for item in records], ["deadline", "opens", "deadline"])
        self.assertEqual(records[0]["id"], changed[0]["id"])
        self.assertEqual(records[0]["start"], START)
        self.assertEqual(records[1]["start"], "2026-12-05")
        self.assertNotIn("https://", records[0]["details"])
        self.assertIn("folders_list.d2l", records[0]["link"])
        with database(self.hub_db) as conn:
            upsert_source(conn, "calendar", records)
            upsert_source(conn, "calendar", changed)
            self.assertEqual(len(load_items(conn)), 3)
            mark_missing(conn, {changed[2]["id"]}, "2026-12-04")
            self.assertEqual(len(load_items(conn)), 3)
            mark_missing(conn, {changed[2]["id"]}, "2026-12-04")
            self.assertEqual(len(load_items(conn)), 1)

    def test_rss_updates_same_announcement_and_uses_safe_links(self):
        url = "https://purdue.brightspace.com/d2l/le/news/rss/123?source=course"
        template = ('<rss><channel><title>Course A - Announcements</title><item><guid>a</guid>'
                    '<title>Update</title><description><![CDATA[<p>{}</p>]]></description>'
                    '<link>https://purdue.brightspace.com/d2l/news?token=example</link></item></channel></rss>')
        original = parse_announcements(template.format("First update").encode(), url, NOW)[0]
        changed = parse_announcements(template.format("Changed update").encode(), url, NOW + timedelta(days=1))[0]
        with database(self.hub_db) as conn:
            upsert_source(conn, "rss:test", [original])
            upsert_source(conn, "rss:test", [changed])
            items = load_items(conn)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["start"], original["start"])
        self.assertEqual(items[0]["details"], "Changed update")
        self.assertEqual(items[0]["course"], "Course A")
        self.assertEqual(items[0]["link"], "")
        with self.assertRaises(ValueError):
            validate_feed("https://purdue.brightspace.com@unrelated.example/d2l/rss")

    def test_schedule_respects_availability_and_learns_from_logged_work(self):
        raw, _ = parse_calendar(calendar(), date(2026, 12, 4))
        with database(self.hub_db) as conn:
            upsert_source(conn, "calendar", raw)
            items = load_items(conn)
        task = items[0]
        history = [task | {"id": str(i), "done": 1, "actual": 150, "base_at_completion": 75,
                           "type_at_completion": "assignment"} for i in range(5)]
        self.assertGreater(estimate_for(task, history)[0], estimate_for(task, [])[0])
        busy_start = datetime(2026, 12, 5, 22, 0, tzinfo=UTC)
        busy_end = busy_start + timedelta(hours=1)
        blocks, results = plan(items, DEFAULTS | {"daily_minutes": 60}, [(busy_start, busy_end)], NOW, history)
        task_blocks = [block for block in blocks if block["id"] == task["id"]]
        self.assertTrue(task_blocks)
        self.assertTrue(all(block["start"] >= busy_end for block in task_blocks))
        self.assertTrue(all(block["end"] <= datetime.fromisoformat(START) for block in task_blocks))
        self.assertEqual(results[task["id"]]["samples"], 5)

    def test_calendar_retry_patches_existing_event_after_lost_response(self):
        events = {}

        class FakeCalendar:
            def call(self, path, method="GET", body=None):
                if method == "POST":
                    event_id = body["id"]
                    if event_id in events:
                        raise GoogleError("fixture conflict", 409)
                    events[event_id] = body
                    raise GoogleError("response lost after insert")
                event_id = path.split("/")[-1]
                if method == "PATCH":
                    events[event_id].update(body)
                return events[event_id]

        raw, _ = parse_calendar(calendar(), date(2026, 12, 4))
        event = source_event(raw[0] | {"notes": "", "done": False})
        desired = {raw[0]["id"]: event}
        client = FakeCalendar()
        with self.assertRaises(GoogleError):
            reconcile(client, self.hub_db, "test", ("/events", {}), desired, NOW)
        count, pending = reconcile(client, self.hub_db, "test", ("/events", {}), desired, NOW)
        self.assertEqual((count, pending), (1, False))
        self.assertEqual(len(events), 1)
        self.assertEqual(next(iter(events.values()))["start"]["dateTime"], START)
