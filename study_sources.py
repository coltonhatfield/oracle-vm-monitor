import re
from datetime import date, datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html import unescape
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree
from zoneinfo import ZoneInfo


HOST = "purdue.brightspace.com"
CALENDAR_PATH = "/d2l/le/calendar/feed/user/feed.ics"
ZONE = "America/New_York"
UTC = timezone.utc
URLS = re.compile(r"https?://[^\s<>\"\]\)]+", re.I)
DEADLINE = re.compile(r"\s*[-–—:]\s*(due(?: date)?|ends?|closes?)\s*$", re.I)
AVAILABILITY = re.compile(r"\s*[-–—:]\s*(?:available|opens?|starts?)\s*$", re.I)


class SourceError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        if tag in {"p", "br", "li", "div", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self.hidden:
            self.hidden -= 1
        if tag in {"p", "li", "div", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def text_of(value):
    value = str(value or "")
    if re.search(r"<[a-zA-Z/][^>]*>", value):
        parser = PlainText()
        parser.feed(value)
        value = "".join(parser.parts)
    return "\n".join(line.strip() for line in unescape(value).splitlines() if line.strip())


def identity(*parts):
    return sha256("\0".join(parts).encode()).hexdigest()


def validate_feed(url, calendar=False):
    try:
        parts = urlsplit(url)
        valid = parts.scheme == "https" and parts.netloc == HOST and not parts.fragment
        if calendar:
            valid = valid and parts.path == CALENDAR_PATH and any(
                name == "token" and value for name, value in parse_qsl(parts.query)
            )
        else:
            valid = valid and parts.path.startswith("/d2l/") and bool(
                re.search(r"rss|atom|news.*feed|announcement.*feed", parts.path, re.I)
            )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Use the Purdue Brightspace calendar subscription URL." if calendar else
                         "Use an Announcements RSS URL from Purdue Brightspace.")
    return url


def source_link(url):
    try:
        parts = urlsplit(unescape(url))
        forbidden = ("token", "code", "key", "signature", "auth", "password", "session")
        if (parts.scheme == "https" and parts.netloc == HOST and parts.path.startswith("/d2l/")
                and not re.search(r"/feed/|rss|/login", parts.path, re.I)
                and not any(any(word in key.lower() for word in forbidden) for key, _ in parse_qsl(parts.query))):
            return parts._replace(fragment="").geturl()
    except ValueError:
        pass
    return ""


def read_feed(url, calendar=False):
    validate_feed(url, calendar)
    request = Request(url, headers={"User-Agent": "AutomationHubStudyPlanner/1.0"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=7) as response:
            data = response.read(4_000_001)
    except HTTPError as error:
        if 300 <= error.code < 400 or error.code in {401, 403}:
            raise SourceError("Brightspace requires sign-in or the subscription has expired.") from None
        raise SourceError(f"Brightspace returned HTTP {error.code}.") from None
    except (URLError, TimeoutError, OSError):
        raise SourceError("Could not reach the Brightspace feed.") from None
    if len(data) > 4_000_000:
        raise SourceError("The Brightspace feed exceeded the size limit.")
    return data


def iso(value):
    return value.astimezone(UTC).isoformat() if isinstance(value, datetime) else value.isoformat()


def from_ical(value):
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=ZoneInfo(ZONE))
    return value


def _event_times(component, raw, cutoff):
    start = from_ical(raw("DTSTART"))
    due = from_ical(raw("DUE"))
    end = from_ical(raw("DTEND"))
    mark = due or start
    if not mark or (mark.date() if isinstance(mark, datetime) else mark) < cutoff:
        return None
    if end and (type(end) is not type(mark) or end <= mark):
        end = None
    if not end:
        end = mark + (timedelta(minutes=5) if isinstance(mark, datetime) else timedelta(days=1))
    return start, due, mark, end


def parse_calendar(data, cutoff):
    from icalendar import Calendar

    if not data.lstrip(b"\xef\xbb\xbf\r\n \t").startswith(b"BEGIN:VCALENDAR"):
        raise SourceError("Brightspace did not return an iCalendar feed.")
    try:
        calendar = Calendar.from_ical(data)
        components = [*calendar.walk("VEVENT"), *calendar.walk("VTODO")]
        records = []
        for component in components:
            raw = component.decoded
            get = component.get
            uid = str(get("UID", ""))
            if (not uid or get("STATUS") == "CANCELLED" or get("RRULE") or get("RDATE")
                    or get("RECURRENCE-ID")):
                continue
            times = _event_times(component, lambda key: raw(key, None), cutoff)
            if times is None:
                continue
            start, due, mark, end = times
            title = text_of(get("SUMMARY"))[:300] or "Brightspace event"
            description = str(get("DESCRIPTION", ""))
            course = text_of(get("LOCATION"))[:160]
            match = DEADLINE.search(title) if component.name == "VEVENT" else None
            kind = "event"
            if due or match:
                kind = "deadline" if due or match.group(1).lower().startswith("due") else "closes"
            elif AVAILABILITY.search(title):
                kind = "opens"
            link = next(filter(None, map(source_link, [str(get("URL", "")), *URLS.findall(description)])), "")
            records.append({
                "id": identity("calendar", uid), "kind": kind, "title": title, "course": course,
                "details": text_of(URLS.sub("", description))[:8000], "link": link,
                "start": iso(mark), "end": iso(end),
                "available": iso(start) if due and start and start < due else "",
            })
        return records, len(components)
    except (ValueError, TypeError, UnicodeError, KeyError, IndexError) as error:
        raise SourceError("The Brightspace calendar contained invalid event data.") from error


def _children(element):
    return {child.tag.rsplit("}", 1)[-1].lower(): child for child in element}


def _stamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
    return parsed.replace(tzinfo=parsed.tzinfo or UTC)


def parse_announcements(data, feed_url, now):
    if re.search(br"<!\s*(?:DOCTYPE|ENTITY)", data, re.I):
        raise SourceError("The announcement feed uses an unsupported XML declaration.")
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        raise SourceError("Brightspace did not return an RSS or Atom announcement feed.") from None
    if root.tag.rsplit("}", 1)[-1].lower() not in {"rss", "feed", "rdf"}:
        raise SourceError("Brightspace did not return an RSS or Atom announcement feed.")
    container = root.find("channel")
    if container is None:
        container = root
    course = text_of(container.findtext("{*}title", ""))[:160]
    for suffix in (" - Announcements", " Announcements", " - News", " News"):
        if course.endswith(suffix):
            course = course[:-len(suffix)]
            break
    items = list(container.findall("{*}item")) + list(container.findall("{*}entry"))
    records = []
    for item in items:
        fields = _children(item)

        def value(*names):
            return next(("".join(fields[name].itertext()) for name in names if name in fields), "")

        title = text_of(value("title"))[:300] or "Course announcement"
        details = value("encoded", "content", "description", "summary")
        href = value("link") or (fields["link"].get("href", "") if "link" in fields else "")
        link = source_link(urljoin(feed_url, href)) if href else ""
        published = _stamp(value("pubdate", "published", "date", "updated"))
        key = value("guid", "id") or link or title
        specific_course = text_of(value("category"))[:160] if not course else course
        records.append({
            "id": identity("announcement", urlsplit(feed_url).path, specific_course, key),
            "kind": "announcement", "title": title, "course": specific_course,
            "details": text_of(URLS.sub("", details))[:8000], "link": link,
            "start": iso(published or now), "end": "", "available": "",
            "dated": published is not None,
        })
    return records
