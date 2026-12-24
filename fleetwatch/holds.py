"""Local fallback holds and status-file decisions for to-dos."""
import calendar
import re
from datetime import date, datetime, time as time_cls, timedelta

from . import config, data
from .data import LOCAL_TZ

SNOOZED, DONE = "snoozed", "done"


def day_start(day):
    """Epoch of local midnight at the start of a date."""
    return datetime.combine(day, time_cls(0), tzinfo=LOCAL_TZ).timestamp()


def tomorrow(now):
    return datetime.fromtimestamp(now, LOCAL_TZ).date() + timedelta(days=1)


def next_monday(now):
    """The Monday after today; a Monday itself gives the one a week on."""
    today = datetime.fromtimestamp(now, LOCAL_TZ).date()
    return today + timedelta(days=7 - today.weekday())


def parse_date(text, now):
    """Read a snooze date, which must still be in the future."""
    return parse_picker_date(text, now, allow_today=False)


def parse_picker_date(text, now, *, allow_today):
    """Read a local date. A bare day clamps in a short next month."""
    today = datetime.fromtimestamp(now, LOCAL_TZ).date()
    value = text.strip().lower()
    guidance = ("use " + ("today, " if allow_today else "") +
                "tomorrow, YYYY-MM-DD, YYYYMMDD, 3d, 2w, fri, dec 15, 15 dec, 12/15 (US), or 15")
    day = None
    try:
        if value == "today":
            day = today
        elif value == "tomorrow":
            day = today + timedelta(days=1)
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}|\d{8}", value):
            day = date.fromisoformat(value)
        elif match := re.fullmatch(r"(\d+)([dw])", value):
            day = today + timedelta(days=int(match[1]) * (7 if match[2] == "w" else 1))
        elif value in {name.lower(): i for i, name in enumerate(calendar.day_name)} or value in {
                name.lower(): i for i, name in enumerate(calendar.day_abbr)}:
            weekdays = {name.lower(): i for i, name in enumerate(calendar.day_name)}
            weekdays.update({name.lower(): i for i, name in enumerate(calendar.day_abbr)})
            day = today + timedelta(days=(weekdays[value] - today.weekday() - 1) % 7 + 1)
        elif match := re.fullmatch(r"(\d{1,2})/(\d{1,2})", value):
            day = _next_month_day(today, int(match[1]), int(match[2]))
        elif match := re.fullmatch(r"(\d{1,2})", value):
            number = int(match[1])
            if not 1 <= number <= 31:
                raise ValueError(guidance)
            month, year = today.month, today.year
            candidate = date(year, month, min(number, calendar.monthrange(year, month)[1]))
            if candidate <= today:
                month, year = (1, year + 1) if month == 12 else (month + 1, year)
            day = date(year, month, min(number, calendar.monthrange(year, month)[1]))
        else:
            months = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
            months.update({name.lower(): i for i, name in enumerate(calendar.month_abbr) if name})
            match = re.fullmatch(r"([a-z]+)\s+(\d{1,2})|(\d{1,2})\s+([a-z]+)", value)
            if match:
                name, number = (match[1], match[2]) if match[1] else (match[4], match[3])
                if name in months:
                    day = _next_month_day(today, months[name], int(number))
        if day is None:
            raise ValueError(guidance)
    except (ValueError, OverflowError):
        raise ValueError(guidance) from None
    if allow_today and day < today:
        raise ValueError("pick today or a later day; " + guidance)
    if not allow_today and day <= today:
        raise ValueError("pick a day after today; " + guidance)
    return day


def _next_month_day(today, month, number):
    """Find the next valid month/day, including a leap year for February 29."""
    if not 1 <= month <= 12 or not 1 <= number <= 31:
        raise ValueError("invalid month or day")
    for year in range(today.year, min(today.year + 9, 10000)):
        try:
            day = date(year, month, number)
        except ValueError:
            continue
        if day > today:
            return day
    raise ValueError("invalid month or day")


class Holds:
    """{key: {"until": epoch}} for snoozed items and {key: {"done": true}} for done ones."""

    def __init__(self, raw=None):
        self.items = {}
        self.reported = {}
        self.aliases = {}
        self.owners = {}
        for key, val in (raw or {}).items():
            if not isinstance(key, str) or not isinstance(val, dict):
                continue
            until = val.get("until")
            if isinstance(until, (int, float)) and not isinstance(until, bool):
                self.items[key] = {"until": float(until)}
            elif val.get("done") is True:
                self.items[key] = {"done": True}

    def as_dict(self):
        return {k: dict(v) for k, v in self.items.items()}

    def register(self, item, name, now):
        """Give one parsed status item, which already has its legacy_key, its hold key, and take up the
        decision its status file records. `name` is the session name its file or record gives it."""
        key = item["key"] = data.hold_key(name, item) if item.get("id") else item["legacy_key"]
        self.aliases[key] = item["legacy_key"]
        decision = data.status_item_hold(item, now)
        if decision:
            self.reported[key] = decision
        return key

    def status(self, key, now):
        """None (visible), (SNOOZED, until) or (DONE, None)."""
        if key in self.reported:
            return self.reported[key]
        h = self.items.get(key) or self.items.get(self.aliases.get(key))
        if h is None:
            return None
        if "done" in h:
            return DONE, None
        return (SNOOZED, h["until"]) if h["until"] > now else None

    def row_status(self, keys, now):
        """The hold shared by every key of a merged row, or None when any of them is visible."""
        found = [self.status(k, now) for k in keys]
        return found[0] if keys and all(found) else None

    def snooze(self, keys, until):
        for k in keys:
            self.items[k] = {"until": float(until)}

    def done(self, keys):
        for k in keys:
            self.items[k] = {"done": True}

    def clear(self, keys):
        for k in keys:
            self.items.pop(k, None)

    def prune(self, present, now):
        """Forget holds that no longer apply: a snooze whose date has passed, and a hold on an item the
        sessions no longer report. True when anything was dropped."""
        gone = [k for k, h in self.items.items()
                if ("until" in h and h["until"] <= now) or k not in present]
        for k in gone:
            del self.items[k]
        return bool(gone)

    def counts(self, rows, now):
        """(snoozed, done) over the held rows."""
        c = [self.row_status(r["keys"], now) for r in rows]
        return sum(1 for s in c if s and s[0] == SNOOZED), sum(1 for s in c if s and s[0] == DONE)


def open_todos(doc, now):
    """(entry, item, snooze) for each `upcoming` entry of one status file that the board counts as not done:
    `item` is the entry as the board reads it, `snooze` is None or (SNOOZED, until)."""
    upcoming = doc.get("upcoming")
    if not isinstance(upcoming, list) or not upcoming:
        return
    local = Holds(config.load_state()[0].get("holds"))
    name, sid = doc.get("session"), doc.get("sessionId")
    for entry in upcoming:
        for item in data.session_upcoming({"upcoming": [entry]}, name, []):
            item["legacy_key"] = data.item_key(sid or "name-%s" % data.clean(name), item)
            hold = local.status(local.register(item, name, now), now)
            if hold != (DONE, None):
                yield entry, item, hold
