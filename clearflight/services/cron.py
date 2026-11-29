"""Minimal cron parser: 5 fields (minute hour day month weekday).

No third-party library (croniter): only "validate + compute the next time" is needed, and a
subset of standard syntax covers scheduled releases well enough while sparing a dependency.

Supported:
    5 * * * *        number
    */15 * * * *     step
    0 2 * * 1-5      range
    0 0 1,15 * *     list
    0 0 * * 1-5/2    range + step

Weekday: both 0 and 7 mean Sunday. When day and weekday are **both restricted** they are ORed
(as Vixie cron does): `0 0 1 * 1` = the 1st of the month **or** every Monday.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import List, Optional, Set

MAX_SEARCH_DAYS = 366 * 5      # even a once-every-four-years case like 2/29 must be solvable

_FIELDS = ("minute", "hour", "day", "month", "weekday")
_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


class CronError(ValueError):
    """Invalid expression. The message is user-facing and shown as-is."""


@dataclass(frozen=True)
class CronSpec:
    expr: str
    minutes: Set[int]
    hours: Set[int]
    days: Set[int]
    months: Set[int]
    weekdays: Set[int]
    dom_restricted: bool
    dow_restricted: bool

    def day_ok(self, dt: datetime) -> bool:
        """Combined semantics of day / weekday.

        Note that checking only "dt.day in self.days" does not work: after expanding `*` the
        days set is 1..31 and always looks satisfied, which would break an expression like
        `* * 1-5` that restricts only the weekday. Whether it is restricted depends on whether
        the **original text is `*`**.
        """
        dom_ok = dt.day in self.days
        dow_ok = ((dt.isoweekday() % 7) in self.weekdays)   # Monday=1 -> 1; Sunday=7 -> 0
        if self.dom_restricted and self.dow_restricted:
            return dom_ok or dow_ok
        if self.dom_restricted:
            return dom_ok
        if self.dow_restricted:
            return dow_ok
        return True

    def matches(self, dt: datetime) -> bool:
        return (dt.minute in self.minutes and dt.hour in self.hours
                and dt.month in self.months and self.day_ok(dt))


def _parse_field(text: str, idx: int) -> Set[int]:
    lo, hi = _RANGES[idx]
    out: Set[int] = set()
    name = _FIELDS[idx]
    for part in text.split(","):
        part = part.strip()
        if not part:
            raise CronError(f"{name} field has an empty value (extra comma?)")
        step = 1
        if "/" in part:
            base, _, raw_step = part.partition("/")
            if not raw_step.isdigit() or int(raw_step) == 0:
                raise CronError(f"{name} field step must be a positive integer: {part!r}")
            step = int(raw_step)
            part = base or "*"
        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            a, _, b = part.partition("-")
            if not a.isdigit() or not b.isdigit():
                raise CronError(f"{name} field range must be numeric: {part!r}")
            start, end = int(a), int(b)
        elif part.isdigit():
            start = end = int(part)
        else:
            raise CronError(f"{name} field cannot be parsed: {part!r} (only * number */n "
                            f"a-b a,b are supported)")

        # 7 and 0 are synonymous in the weekday field, but they must **not** be normalized
        # early here: `0-7` would become `0-0` (Sunday only) and `5-7` would become `5-0`
        # ("start greater than end"). Expand the original values first and fold them in the
        # loop.
        if start > end:
            raise CronError(f"{name} field range start is greater than end: {start}-{end}")
        if start < lo or end > hi:
            raise CronError(f"{name} field out of range {lo}-{hi}: {start}-{end}")
        for value in range(start, end + 1, step):
            out.add(0 if (idx == 4 and value == 7) else value)
    if idx == 4 and 7 in out:
        out.discard(7)
        out.add(0)
    return out


def parse(expr: str) -> CronSpec:
    raw = " ".join((expr or "").split())
    if not raw:
        raise CronError("cron expression cannot be empty")
    parts = raw.split(" ")
    if len(parts) != 5:
        raise CronError(f"cron requires 5 fields (minute hour day month weekday), "
                        f"got {len(parts)}")
    sets = [_parse_field(p, i) for i, p in enumerate(parts)]
    spec = CronSpec(raw, sets[0], sets[1], sets[2], sets[3], sets[4],
                    dom_restricted=parts[2] != "*", dow_restricted=parts[4] != "*")
    # Safety net: reject combinations that never happen, like `0 0 31 2 *`, otherwise
    # next_after would scan 5 years before returning None and the user would think "it saved
    # but never runs"
    if next_after(spec, datetime.now().astimezone()) is None:
        raise CronError("This expression never fires (e.g. February 31), choose another one")
    return spec


def next_after(spec: CronSpec, after: datetime) -> Optional[datetime]:
    """The next trigger time strictly after `after`; None when it cannot be computed.

    Jump level by level instead of scanning every minute: month -> day -> hour -> minute, each
    round advancing at least a minute, yet usually hitting within a few rounds (`0 2 * * *`
    computed from the afternoon takes only 4 rounds).
    """
    dt = (after + timedelta(minutes=1)).replace(second=0, microsecond=0)
    limit = dt + timedelta(days=MAX_SEARCH_DAYS)
    while dt <= limit:
        if dt.month not in spec.months:
            month = dt.month + 1
            year = dt.year + (1 if month > 12 else 0)
            month = 1 if month > 12 else month
            dt = dt.replace(year=year, month=month, day=1, hour=0, minute=0)
            continue
        if not spec.day_ok(dt):
            dt = (dt + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if dt.hour not in spec.hours:
            dt = (dt + timedelta(hours=1)).replace(minute=0)
            continue
        if dt.minute not in spec.minutes:
            dt = dt + timedelta(minutes=1)
            continue
        return dt
    return None


# ---------------------------------------------------------------- human-readable description

_WEEK_EN = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]

_MONTH_EN = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
             "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _span(hours: List[int]) -> str:
    """A single hour as `hour 02`, a contiguous block as `hours 02–05`, else `hours 02, 04`."""
    if len(hours) == 1:
        return f"hour {hours[0]:02d}"
    if hours == list(range(hours[0], hours[-1] + 1)):
        return f"hours {hours[0]:02d}–{hours[-1]:02d}"
    return "hours " + ", ".join(f"{h:02d}" for h in hours)


def _minute_step(minutes: List[int]) -> int:
    """Whether the minute set is "every N minutes": an arithmetic sequence with a step > 1."""
    vals = sorted(minutes)
    if len(vals) < 2:
        return 0
    step = vals[1] - vals[0]
    if step <= 1:
        return 0
    return step if all(b - a == step for a, b in zip(vals, vals[1:])) else 0


def describe(expr: str) -> str:
    """One sentence for the UI. Returned as-is when it cannot be parsed."""
    try:
        spec = parse(expr)
    except CronError:
        return expr

    minute = sorted(spec.minutes)
    hour = sorted(spec.hours)
    every_hour = spec.hours == set(range(24))
    every_minute = spec.minutes == set(range(60))

    if every_hour and every_minute:
        head = "every minute"
    elif every_hour:
        head = (f"at minute{'s' if len(minute) > 1 else ''} "
                + ", ".join(str(m) for m in minute) + " of every hour")
    elif every_minute:
        head = f"every minute during {_span(hour)}"
    elif len(minute) == 1 and len(hour) == 1:
        head = f"at {hour[0]:02d}:{minute[0]:02d}"
    elif len(hour) == 1:
        head = (f"at minute{'s' if len(minute) > 1 else ''} "
                + ", ".join(str(m) for m in minute) + f" of hour {hour[0]:02d}")
    elif len(minute) == 1 and len(hour) <= 4:
        head = "at " + ", ".join(f"{hh:02d}:{minute[0]:02d}" for hh in hour)
    elif _minute_step(minute):
        step = _minute_step(minute)
        head = f"every {step} minutes during {_span(hour)}"
    else:
        head = (f"at minute{'s' if len(minute) > 1 else ''} "
                + ", ".join(str(m) for m in minute) + f" during {_span(hour)}")

    all_weekdays = spec.weekdays == set(range(7))

    def weekdays() -> str:
        # Every entry carries its own short name (prefixing only the first produced the
        # ambiguous "Monday, six"), and Monday comes first so ranges read naturally
        order = [1, 2, 3, 4, 5, 6, 0]
        return ", ".join(_WEEK_EN[w] for w in order if w in spec.weekdays)

    if spec.months != set(range(1, 13)):
        months = ", ".join(_MONTH_EN[m - 1] for m in sorted(spec.months))
        days = ", ".join(str(d) for d in sorted(spec.days))
        # Day-of-month and day-of-week are ORed (Vixie cron), so both must be described --
        # leaving the weekday out made "0 0 * 6 1" read as "every day in June".
        if spec.dom_restricted and spec.dow_restricted:
            return f"Every year on {months} {days} or every {weekdays()} {head}"
        if spec.dom_restricted:
            return f"Every year on {months} {days} {head}"
        if spec.dow_restricted:
            return f"Every day in {months} {head}" if all_weekdays \
                else f"Every {weekdays()} in {months} {head}"
        return f"Every year in {months} {head}"
    if spec.dow_restricted and spec.dom_restricted:
        days = ", ".join(str(d) for d in sorted(spec.days))
        return f"Every month on day {days} or every {weekdays()} {head}"
    if spec.dow_restricted:
        # 0-7 covers all seven days; enumerating them reads like a special case
        return f"Every day {head}" if all_weekdays else f"Every {weekdays()} {head}"
    if spec.dom_restricted:
        if spec.days == set(range(1, 32)):
            return head[0].upper() + head[1:]

        if spec.days == {1}:
            return f"Every month on day 1 {head}"
        days = ", ".join(str(d) for d in sorted(spec.days))
        return f"Every month on days {days} {head}"
    if every_hour or head.startswith("every"):
        # "every minute during hours 02–05" already implies a daily cadence
        return head[0].upper() + head[1:]
    return f"Every day {head}"
