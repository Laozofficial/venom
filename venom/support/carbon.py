"""Carbon: Venom's own date and time class, written in Python on top of datetime. No outside package.

    now()                                  # Carbon, in the app timezone
    now().addDays(7).startOfDay()
    Carbon.parse('2026-12-09 14:30')
    Carbon.setTestNow('2026-01-01')        # freeze time in tests
    created.diffForHumans()                # "3 hours ago"
    created.format('Y-m-d H:i')            # PHP format characters
"""

from __future__ import annotations

import calendar
import datetime as dt
import re
from typing import Any, Callable
from zoneinfo import ZoneInfo

SUNDAY, MONDAY, TUESDAY, WEDNESDAY, THURSDAY, FRIDAY, SATURDAY = range(7)


def _zone(name: Any) -> dt.tzinfo | None:
    if name is None:
        return None
    if isinstance(name, dt.tzinfo):
        return name
    if str(name).upper() == "UTC":
        return dt.timezone.utc
    return ZoneInfo(str(name))


def _defaultZone() -> dt.tzinfo:
    try:
        from venom.support.config import config

        return _zone(config("app.timezone") or "UTC") or dt.timezone.utc
    except Exception:  # noqa: BLE001
        return dt.timezone.utc


class Carbon(dt.datetime):
    _testNow: "Carbon | Callable[[], Carbon] | None" = None
    _weekStartsAt: int = MONDAY
    _weekEndsAt: int = SUNDAY
    _abbreviatedDiffForHumans: bool = False

    # Creating ---------------------------------------------------------------------------------------

    @classmethod
    def now(cls, tz: Any = None) -> "Carbon":  # type: ignore[override]
        zone = _zone(tz) or _defaultZone()
        if cls._testNow is not None:
            frozen = cls._testNow() if callable(cls._testNow) else cls._testNow
            return frozen.setTimezone(zone) if frozen.tzinfo else frozen
        return cls.fromDateTime(dt.datetime.now(zone))

    @classmethod
    def today(cls, tz: Any = None) -> "Carbon":
        return cls.now(tz).startOfDay()

    @classmethod
    def tomorrow(cls, tz: Any = None) -> "Carbon":
        return cls.today(tz).addDay()

    @classmethod
    def yesterday(cls, tz: Any = None) -> "Carbon":
        return cls.today(tz).subDay()

    @classmethod
    def fromDateTime(cls, value: dt.datetime) -> "Carbon":
        if isinstance(value, Carbon):
            return value
        return cls(value.year, value.month, value.day, value.hour, value.minute, value.second, value.microsecond, value.tzinfo)

    @classmethod
    def instance(cls, value: dt.datetime) -> "Carbon":
        return cls.fromDateTime(value)

    @classmethod
    def parse(cls, value: Any, tz: Any = None) -> "Carbon":
        zone = _zone(tz)
        if value is None or value == "" or (isinstance(value, str) and value.strip().lower() == "now"):
            return cls.now(zone)
        if isinstance(value, dt.datetime):
            parsed = cls.fromDateTime(value)
        elif isinstance(value, dt.date):
            parsed = cls(value.year, value.month, value.day)
        elif isinstance(value, (int, float)):
            parsed = cls.createFromTimestamp(value, zone)
        else:
            text = str(value).strip()
            lowered = text.lower()
            if lowered in {"today", "tomorrow", "yesterday"}:
                return getattr(cls, lowered)(zone)
            relative = re.fullmatch(r"([+-]?\d+)\s*(second|minute|hour|day|week|month|year)s?(\s+ago)?", lowered)
            if relative:
                amount = int(relative.group(1)) * (-1 if relative.group(3) else 1)
                return cls.now(zone).add(amount, relative.group(2))
            parsed = cls._parseText(text)
        if zone is not None:
            parsed = parsed.replace(tzinfo=zone) if parsed.tzinfo is None else parsed.setTimezone(zone)
        elif parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_defaultZone())
        return parsed

    @classmethod
    def _parseText(cls, text: str) -> "Carbon":
        normalised = text.replace("Z", "+00:00") if text.endswith("Z") else text
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", normalised):
            normalised += "T00:00:00"
        try:
            return cls.fromDateTime(dt.datetime.fromisoformat(normalised))
        except ValueError:
            pass
        for pattern in ("%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d", "%d-%m-%Y", "%m/%d/%Y", "%d/%m/%Y", "%Y-%m-%dT%H:%M:%S.%f",
                        "%a, %d %b %Y %H:%M:%S %z", "%d %b %Y", "%B %d, %Y", "%b %d, %Y", "%d %B %Y"):
            try:
                return cls.fromDateTime(dt.datetime.strptime(text, pattern))
            except ValueError:
                continue
        raise ValueError(f"Could not parse [{text}] as a date.")

    @classmethod
    def create(cls, year: int, month: int = 1, day: int = 1, hour: int = 0, minute: int = 0, second: int = 0, tz: Any = None) -> "Carbon":
        return cls(year, month, day, hour, minute, second, tzinfo=_zone(tz) or _defaultZone())

    @classmethod
    def createFromDate(cls, year: int, month: int = 1, day: int = 1, tz: Any = None) -> "Carbon":
        return cls.create(year, month, day, tz=tz)

    @classmethod
    def createFromTime(cls, hour: int = 0, minute: int = 0, second: int = 0, tz: Any = None) -> "Carbon":
        return cls.now(tz).setTime(hour, minute, second)

    @classmethod
    def createFromFormat(cls, phpFormat: str, value: str, tz: Any = None) -> "Carbon":
        parsed = dt.datetime.strptime(value, _toStrftime(phpFormat))
        result = cls.fromDateTime(parsed)
        zone = _zone(tz) or _defaultZone()
        return result.replace(tzinfo=zone) if result.tzinfo is None else result

    @classmethod
    def createFromTimestamp(cls, timestamp: float, tz: Any = None) -> "Carbon":
        return cls.fromDateTime(dt.datetime.fromtimestamp(timestamp, _zone(tz) or _defaultZone()))

    @classmethod
    def createFromTimestampMs(cls, timestamp: float, tz: Any = None) -> "Carbon":
        return cls.createFromTimestamp(timestamp / 1000, tz)

    @classmethod
    def make(cls, value: Any) -> "Carbon | None":
        try:
            return cls.parse(value)
        except ValueError:
            return None

    # Testing ----------------------------------------------------------------------------------------

    @classmethod
    def setTestNow(cls, value: Any = None) -> None:
        cls._testNow = None if value is None else (value if callable(value) and not isinstance(value, dt.datetime) else cls.parse(value))

    @classmethod
    def getTestNow(cls) -> "Carbon | None":
        return cls._testNow() if callable(cls._testNow) else cls._testNow

    @classmethod
    def hasTestNow(cls) -> bool:
        return cls._testNow is not None

    @classmethod
    def withTestNow(cls, value: Any, callback: Callable[[], Any]) -> Any:
        saved = cls._testNow
        cls.setTestNow(value)
        try:
            return callback()
        finally:
            cls._testNow = saved

    @classmethod
    def setWeekStartsAt(cls, day: int) -> None:
        cls._weekStartsAt = day
        cls._weekEndsAt = (day + 6) % 7

    # Copying and mutating ----------------------------------------------------------------------------

    def copy(this) -> "Carbon":
        return Carbon.fromDateTime(this)

    def clone(this) -> "Carbon":
        return this.copy()

    def setTimezone(this, tz: Any) -> "Carbon":
        zone = _zone(tz) or _defaultZone()
        base = this if this.tzinfo else this.replace(tzinfo=_defaultZone())
        return Carbon.fromDateTime(base.astimezone(zone))

    def tz(this, tz: Any) -> "Carbon":
        return this.setTimezone(tz)

    def utc(this) -> "Carbon":
        return this.setTimezone("UTC")

    def shiftTimezone(this, tz: Any) -> "Carbon":
        return Carbon.fromDateTime(this.replace(tzinfo=_zone(tz)))

    def setTime(this, hour: int, minute: int = 0, second: int = 0, microsecond: int = 0) -> "Carbon":
        return Carbon.fromDateTime(this.replace(hour=hour, minute=minute, second=second, microsecond=microsecond))

    def setDate(this, year: int, month: int, day: int) -> "Carbon":
        return Carbon.fromDateTime(this.replace(year=year, month=month, day=day))

    def setTimeFromTimeString(this, timeString: str) -> "Carbon":
        parts = [int(part) for part in timeString.split(":")]
        while len(parts) < 3:
            parts.append(0)
        return this.setTime(*parts[:3])

    def setYear(this, year: int) -> "Carbon":
        return Carbon.fromDateTime(this.replace(year=year))

    def setMonth(this, month: int) -> "Carbon":
        return Carbon.fromDateTime(this.replace(month=month, day=min(this.day, calendar.monthrange(this.year, month)[1])))

    def setDay(this, day: int) -> "Carbon":
        return Carbon.fromDateTime(this.replace(day=day))

    def setHour(this, hour: int) -> "Carbon":
        return Carbon.fromDateTime(this.replace(hour=hour))

    def setMinute(this, minute: int) -> "Carbon":
        return Carbon.fromDateTime(this.replace(minute=minute))

    def setSecond(this, second: int) -> "Carbon":
        return Carbon.fromDateTime(this.replace(second=second))

    def add(this, amount: int | float, unit: str) -> "Carbon":
        unit = _singularUnit(unit)
        if unit in {"second", "minute", "hour", "day", "week"}:
            seconds = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800}[unit]
            return Carbon.fromDateTime(dt.datetime.__add__(this, dt.timedelta(seconds=amount * seconds)))
        if unit in {"millisecond", "microsecond"}:
            return Carbon.fromDateTime(dt.datetime.__add__(this, dt.timedelta(**{unit + "s": amount})))
        if unit == "month":
            return this._addMonths(int(amount), overflow=True)
        if unit == "quarter":
            return this._addMonths(int(amount) * 3, overflow=True)
        if unit == "year":
            return this._addMonths(int(amount) * 12, overflow=True)
        if unit == "decade":
            return this._addMonths(int(amount) * 120, overflow=True)
        if unit == "century":
            return this._addMonths(int(amount) * 1200, overflow=True)
        raise ValueError(f"Unknown unit [{unit}].")

    def sub(this, amount: int | float, unit: str) -> "Carbon":
        return this.add(-amount, unit)

    def _addMonths(this, months: int, overflow: bool) -> "Carbon":
        total = this.year * 12 + (this.month - 1) + months
        year, month = divmod(total, 12)
        month += 1
        lastDay = calendar.monthrange(year, month)[1]
        if this.day <= lastDay:
            return Carbon.fromDateTime(this.replace(year=year, month=month))
        if not overflow:
            return Carbon.fromDateTime(this.replace(year=year, month=month, day=lastDay))
        spill = this.day - lastDay
        return Carbon.fromDateTime(dt.datetime.__add__(this.replace(year=year, month=month, day=lastDay), dt.timedelta(days=spill)))

    def addMonthsNoOverflow(this, months: int = 1) -> "Carbon":
        return this._addMonths(months, overflow=False)

    def subMonthsNoOverflow(this, months: int = 1) -> "Carbon":
        return this._addMonths(-months, overflow=False)

    def addMonthNoOverflow(this) -> "Carbon":
        return this.addMonthsNoOverflow(1)

    def subMonthNoOverflow(this) -> "Carbon":
        return this.subMonthsNoOverflow(1)

    def __add__(this, other: Any) -> Any:  # type: ignore[override]
        result = dt.datetime.__add__(this, other)
        return Carbon.fromDateTime(result) if isinstance(result, dt.datetime) else result

    def __sub__(this, other: Any) -> Any:  # type: ignore[override]
        result = dt.datetime.__sub__(this, other)
        return Carbon.fromDateTime(result) if isinstance(result, dt.datetime) else result

    # Start and end of ---------------------------------------------------------------------------------

    def startOfSecond(this) -> "Carbon":
        return Carbon.fromDateTime(this.replace(microsecond=0))

    def startOfMinute(this) -> "Carbon":
        return Carbon.fromDateTime(this.replace(second=0, microsecond=0))

    def startOfHour(this) -> "Carbon":
        return Carbon.fromDateTime(this.replace(minute=0, second=0, microsecond=0))

    def startOfDay(this) -> "Carbon":
        return Carbon.fromDateTime(this.replace(hour=0, minute=0, second=0, microsecond=0))

    def endOfDay(this) -> "Carbon":
        return Carbon.fromDateTime(this.replace(hour=23, minute=59, second=59, microsecond=999999))

    def startOfWeek(this, weekStartsAt: int | None = None) -> "Carbon":
        start = this._weekStartsAt if weekStartsAt is None else weekStartsAt
        delta = (this.dayOfWeek - start) % 7
        return this.subDays(delta).startOfDay()

    def endOfWeek(this, weekEndsAt: int | None = None) -> "Carbon":
        end = this._weekEndsAt if weekEndsAt is None else weekEndsAt
        delta = (end - this.dayOfWeek) % 7
        return this.addDays(delta).endOfDay()

    def startOfMonth(this) -> "Carbon":
        return this.setDay(1).startOfDay()

    def endOfMonth(this) -> "Carbon":
        return this.setDay(this.daysInMonth).endOfDay()

    def startOfQuarter(this) -> "Carbon":
        return this.setMonth((this.quarter - 1) * 3 + 1).startOfMonth()

    def endOfQuarter(this) -> "Carbon":
        return this.setMonth(this.quarter * 3).endOfMonth()

    def startOfYear(this) -> "Carbon":
        return this.setMonth(1).startOfMonth()

    def endOfYear(this) -> "Carbon":
        return this.setMonth(12).endOfMonth()

    def startOfDecade(this) -> "Carbon":
        return this.setYear(this.year - this.year % 10).startOfYear()

    def endOfDecade(this) -> "Carbon":
        return this.setYear(this.year - this.year % 10 + 9).endOfYear()

    def startOfCentury(this) -> "Carbon":
        return this.setYear(this.year - (this.year - 1) % 100).startOfYear()

    def endOfCentury(this) -> "Carbon":
        return this.setYear(this.year - (this.year - 1) % 100 + 99).endOfYear()

    def startOf(this, unit: str) -> "Carbon":
        unit = _singularUnit(unit)
        return getattr(this, "startOf" + unit[:1].upper() + unit[1:])()

    def endOf(this, unit: str) -> "Carbon":
        unit = _singularUnit(unit)
        return getattr(this, "endOf" + unit[:1].upper() + unit[1:])()

    def next(this, dayOfWeek: int | None = None) -> "Carbon":
        target = this.dayOfWeek if dayOfWeek is None else dayOfWeek
        delta = (target - this.dayOfWeek) % 7 or 7
        return this.addDays(delta).startOfDay()

    def previous(this, dayOfWeek: int | None = None) -> "Carbon":
        target = this.dayOfWeek if dayOfWeek is None else dayOfWeek
        delta = (this.dayOfWeek - target) % 7 or 7
        return this.subDays(delta).startOfDay()

    def firstOfMonth(this, dayOfWeek: int | None = None) -> "Carbon":
        first = this.startOfMonth()
        if dayOfWeek is None:
            return first
        return first.addDays((dayOfWeek - first.dayOfWeek) % 7)

    def lastOfMonth(this, dayOfWeek: int | None = None) -> "Carbon":
        lastDay = this.endOfMonth().startOfDay()
        if dayOfWeek is None:
            return lastDay
        return lastDay.subDays((lastDay.dayOfWeek - dayOfWeek) % 7)

    # Properties ---------------------------------------------------------------------------------------

    @property
    def dayOfWeek(this) -> int:
        """0 for Sunday through 6 for Saturday, as Carbon counts."""
        return this.isoweekday() % 7

    @property
    def dayOfWeekIso(this) -> int:
        return this.isoweekday()

    @property
    def dayOfYear(this) -> int:
        return this.timetuple().tm_yday

    @property
    def weekOfYear(this) -> int:
        return this.isocalendar()[1]

    @property
    def weekOfMonth(this) -> int:
        return (this.day - 1 + this.startOfMonth().dayOfWeek) // 7 + 1

    @property
    def daysInMonth(this) -> int:
        return calendar.monthrange(this.year, this.month)[1]

    @property
    def quarter(this) -> int:
        return (this.month - 1) // 3 + 1

    @property
    def age(this) -> int:
        return this.diffInYears(Carbon.now(this.tzinfo))

    @property
    def millisecond(this) -> int:
        return this.microsecond // 1000

    @property
    def timestamp(this) -> int:
        return int(this.timestampValue())

    def timestampValue(this) -> float:
        base = this if this.tzinfo else this.replace(tzinfo=_defaultZone())
        return dt.datetime.timestamp(base)

    @property
    def timezoneName(this) -> str:
        return str(this.tzinfo) if this.tzinfo else str(_defaultZone())

    def getTimestamp(this) -> int:
        return this.timestamp

    def getTimestampMs(this) -> int:
        return int(this.timestampValue() * 1000)

    def unix(this) -> int:
        return this.timestamp

    # Comparing ----------------------------------------------------------------------------------------

    def _other(this, other: Any) -> "Carbon":
        candidate = Carbon.parse(other) if not isinstance(other, dt.datetime) else Carbon.fromDateTime(other)
        if this.tzinfo and candidate.tzinfo is None:
            candidate = candidate.replace(tzinfo=this.tzinfo)
        if this.tzinfo is None and candidate.tzinfo is not None:
            candidate = candidate.replace(tzinfo=None)
        return candidate

    def eq(this, other: Any) -> bool:
        return this == this._other(other)

    def equalTo(this, other: Any) -> bool:
        return this.eq(other)

    def ne(this, other: Any) -> bool:
        return not this.eq(other)

    def gt(this, other: Any) -> bool:
        return this > this._other(other)

    def greaterThan(this, other: Any) -> bool:
        return this.gt(other)

    def isAfter(this, other: Any) -> bool:
        return this.gt(other)

    def gte(this, other: Any) -> bool:
        return this >= this._other(other)

    def lt(this, other: Any) -> bool:
        return this < this._other(other)

    def lessThan(this, other: Any) -> bool:
        return this.lt(other)

    def isBefore(this, other: Any) -> bool:
        return this.lt(other)

    def lte(this, other: Any) -> bool:
        return this <= this._other(other)

    def between(this, start: Any, end: Any, equal: bool = True) -> bool:
        low, high = this._other(start), this._other(end)
        if low > high:
            low, high = high, low
        return low <= this <= high if equal else low < this < high

    def isBetween(this, start: Any, end: Any, equal: bool = True) -> bool:
        return this.between(start, end, equal)

    def min(this, other: Any = None) -> "Carbon":  # type: ignore[override]
        candidate = this._other(other if other is not None else Carbon.now(this.tzinfo))
        return this if this <= candidate else candidate

    def max(this, other: Any = None) -> "Carbon":  # type: ignore[override]
        candidate = this._other(other if other is not None else Carbon.now(this.tzinfo))
        return this if this >= candidate else candidate

    def closest(this, first: Any, second: Any) -> "Carbon":
        one, two = this._other(first), this._other(second)
        return one if abs(this - one) <= abs(this - two) else two

    def farthest(this, first: Any, second: Any) -> "Carbon":
        one, two = this._other(first), this._other(second)
        return one if abs(this - one) >= abs(this - two) else two

    def isWeekday(this) -> bool:
        return this.dayOfWeek not in (SATURDAY, SUNDAY)

    def isWeekend(this) -> bool:
        return not this.isWeekday()

    def isYesterday(this) -> bool:
        return this.toDateString() == Carbon.yesterday(this.tzinfo).toDateString()

    def isToday(this) -> bool:
        return this.toDateString() == Carbon.today(this.tzinfo).toDateString()

    def isTomorrow(this) -> bool:
        return this.toDateString() == Carbon.tomorrow(this.tzinfo).toDateString()

    def isFuture(this) -> bool:
        return this > Carbon.now(this.tzinfo) if this.tzinfo else this > Carbon.now().replace(tzinfo=None)

    def isPast(this) -> bool:
        return this < Carbon.now(this.tzinfo) if this.tzinfo else this < Carbon.now().replace(tzinfo=None)

    def isLeapYear(this) -> bool:
        return calendar.isleap(this.year)

    def isSameDay(this, other: Any) -> bool:
        return this.toDateString() == this._other(other).toDateString()

    def isSameMonth(this, other: Any, ofSameYear: bool = True) -> bool:
        candidate = this._other(other)
        return this.month == candidate.month and (not ofSameYear or this.year == candidate.year)

    def isSameYear(this, other: Any) -> bool:
        return this.year == this._other(other).year

    def isSameHour(this, other: Any) -> bool:
        return this.format("Y-m-d H") == this._other(other).format("Y-m-d H")

    def isSameMinute(this, other: Any) -> bool:
        return this.format("Y-m-d H:i") == this._other(other).format("Y-m-d H:i")

    def isCurrentYear(this) -> bool:
        return this.year == Carbon.now(this.tzinfo).year

    def isCurrentMonth(this) -> bool:
        return this.isSameMonth(Carbon.now(this.tzinfo))

    def isStartOfDay(this) -> bool:
        return this.hour == 0 and this.minute == 0 and this.second == 0

    def isEndOfDay(this) -> bool:
        return this.hour == 23 and this.minute == 59 and this.second == 59

    def isDayOfWeek(this, dayOfWeek: int) -> bool:
        return this.dayOfWeek == dayOfWeek

    def isMonday(this) -> bool:
        return this.dayOfWeek == MONDAY

    def isTuesday(this) -> bool:
        return this.dayOfWeek == TUESDAY

    def isWednesday(this) -> bool:
        return this.dayOfWeek == WEDNESDAY

    def isThursday(this) -> bool:
        return this.dayOfWeek == THURSDAY

    def isFriday(this) -> bool:
        return this.dayOfWeek == FRIDAY

    def isSaturday(this) -> bool:
        return this.dayOfWeek == SATURDAY

    def isSunday(this) -> bool:
        return this.dayOfWeek == SUNDAY

    def isBirthday(this, other: Any = None) -> bool:
        candidate = this._other(other) if other is not None else Carbon.now(this.tzinfo)
        return this.month == candidate.month and this.day == candidate.day

    # Differences --------------------------------------------------------------------------------------

    def _delta(this, other: Any, absolute: bool) -> dt.timedelta:
        candidate = this._other(other if other is not None else Carbon.now(this.tzinfo))
        difference = candidate - this
        return abs(difference) if absolute else difference

    def diffInSeconds(this, other: Any = None, absolute: bool = True) -> int:
        delta = this._delta(other, absolute)
        return int(delta.total_seconds())

    def diffInMinutes(this, other: Any = None, absolute: bool = True) -> int:
        return int(this._delta(other, absolute).total_seconds() // 60) if absolute else int(this._delta(other, absolute).total_seconds() / 60)

    def diffInHours(this, other: Any = None, absolute: bool = True) -> int:
        return int(this._delta(other, absolute).total_seconds() / 3600)

    def diffInDays(this, other: Any = None, absolute: bool = True) -> int:
        return int(this._delta(other, absolute).total_seconds() / 86400)

    def diffInWeeks(this, other: Any = None, absolute: bool = True) -> int:
        return int(this.diffInDays(other, absolute) / 7)

    def diffInMonths(this, other: Any = None, absolute: bool = True) -> int:
        candidate = this._other(other if other is not None else Carbon.now(this.tzinfo))
        start, end = (this, candidate) if candidate >= this else (candidate, this)
        months = (end.year - start.year) * 12 + end.month - start.month
        if (end.day, end.hour, end.minute, end.second) < (start.day, start.hour, start.minute, start.second):
            months -= 1
        return months if absolute or candidate >= this else -months

    def diffInYears(this, other: Any = None, absolute: bool = True) -> int:
        months = this.diffInMonths(other, absolute)
        return int(months / 12)

    def diffInMilliseconds(this, other: Any = None, absolute: bool = True) -> int:
        return int(this._delta(other, absolute).total_seconds() * 1000)

    def diffForHumans(this, other: Any = None, syntax: Any = None, short: bool = False, parts: int = 1,
                      abbreviated: bool | None = None) -> str:
        """"3 hours ago", "in 2 days", or against another date "3 hours before" / "3 hours after".

        abbreviated=True gives "1 min ago", "3 hrs ago", "2 days ago"; short=True gives "1m ago".
        Carbon.useAbbreviatedDiffForHumans() makes the abbreviated style the default for the app."""
        if abbreviated is None:
            abbreviated = Carbon._abbreviatedDiffForHumans and not short
        relativeToNow = other is None
        candidate = Carbon.now(this.tzinfo) if other is None else this._other(other)
        seconds = int((candidate - this).total_seconds())
        future = seconds < 0
        seconds = abs(seconds)
        units = [("year", 31536000, "y", "yr"), ("month", 2592000, "mo", "mo"), ("week", 604800, "w", "wk"),
                 ("day", 86400, "d", "day"), ("hour", 3600, "h", "hr"), ("minute", 60, "m", "min"),
                 ("second", 1, "s", "sec")]
        pieces: list[str] = []
        remaining = seconds
        for name, size, letter, word in units:
            if remaining >= size and len(pieces) < parts:
                count = remaining // size
                remaining -= count * size
                pieces.append(_humanUnit(count, name, letter, word, short, abbreviated))
        if not pieces:
            pieces.append(_humanUnit(0, "second", "s", "sec", short, abbreviated))
        text = " ".join(pieces)
        if syntax == "absolute" or syntax is True:
            return text
        if relativeToNow:
            return f"in {text}" if future and abbreviated else (f"{text} from now" if future else f"{text} ago")
        return f"{text} after" if future else f"{text} before"

    @classmethod
    def useAbbreviatedDiffForHumans(cls, enabled: bool = True) -> None:
        """Make diffForHumans() say "1 min ago" instead of "1 minute ago" everywhere, templates included."""
        Carbon._abbreviatedDiffForHumans = enabled

    def abbreviatedDiffForHumans(this, other: Any = None, parts: int = 1) -> str:
        """"1 min ago", "3 hrs ago", "2 days ago", "in 5 mins"."""
        return this.diffForHumans(other, None, False, parts, abbreviated=True)

    def longAbsoluteDiffForHumans(this, other: Any = None, parts: int = 1) -> str:
        return this.diffForHumans(other, "absolute", False, parts)

    def shortAbsoluteDiffForHumans(this, other: Any = None, parts: int = 1) -> str:
        return this.diffForHumans(other, "absolute", True, parts)

    def secondsSinceMidnight(this) -> int:
        return this.hour * 3600 + this.minute * 60 + this.second

    def secondsUntilEndOfDay(this) -> int:
        return 86399 - this.secondsSinceMidnight()

    # Formatting ---------------------------------------------------------------------------------------

    def format(this, phpFormat: str) -> str:
        return _formatPhp(this, phpFormat)

    def strftime(this, pattern: str) -> str:
        return dt.datetime.strftime(this, pattern)

    def isoFormat(this, pattern: str) -> str:
        return _formatIso(this, pattern)

    def toDateString(this) -> str:
        return this.format("Y-m-d")

    def toTimeString(this) -> str:
        return this.format("H:i:s")

    def toDateTimeString(this) -> str:
        # Printed on every {{ $model->created_at }}, so it is built directly instead of going
        # through the format reader one character at a time.
        return (f"{this.year:04d}-{this.month:02d}-{this.day:02d} "
                f"{this.hour:02d}:{this.minute:02d}:{this.second:02d}")

    def toDateTimeLocalString(this) -> str:
        return this.format("Y-m-d\\TH:i:s")

    def toDayDateTimeString(this) -> str:
        return this.format("D, M j, Y g:i A")

    def toFormattedDateString(this) -> str:
        return this.format("M j, Y")

    def toFormattedDayDateString(this) -> str:
        return this.format("D, M j, Y")

    def toAtomString(this) -> str:
        return this.format("Y-m-d\\TH:i:sP")

    def toIso8601String(this) -> str:
        return this.toAtomString()

    def toIso8601ZuluString(this) -> str:
        return this.utc().format("Y-m-d\\TH:i:s\\Z")

    def toRfc2822String(this) -> str:
        return this.format("D, d M Y H:i:s O")

    def toRfc3339String(this) -> str:
        return this.toAtomString()

    def toCookieString(this) -> str:
        return this.format("l, d-M-Y H:i:s T")

    def toJSON(this) -> str:
        return this.utc().format("Y-m-d\\TH:i:s.u\\Z")[:-4] + "Z" if this.tzinfo else this.format("Y-m-d\\TH:i:s.u")[:-3] + "Z"

    def toJson(this) -> str:
        return this.toJSON()

    def toDateTime(this) -> dt.datetime:
        return dt.datetime(this.year, this.month, this.day, this.hour, this.minute, this.second, this.microsecond, this.tzinfo)

    def toDate(this) -> dt.date:
        return dt.date(this.year, this.month, this.day)

    def toArray(this) -> dict[str, Any]:
        return {"year": this.year, "month": this.month, "day": this.day, "dayOfWeek": this.dayOfWeek, "dayOfYear": this.dayOfYear,
                "hour": this.hour, "minute": this.minute, "second": this.second, "micro": this.microsecond,
                "timestamp": this.timestamp, "formatted": this.toDateTimeString(), "timezone": this.timezoneName}

    def __str__(this) -> str:
        return this.toDateTimeString()

    def __repr__(this) -> str:
        return f"Carbon({this.toDateTimeString()} {this.timezoneName})"

    # Adding and subtracting, one method per unit so editors can list them ----------------------------

    def addSeconds(this, amount: int | float = 1) -> "Carbon":
        return this.add(amount, "second")

    def addSecond(this) -> "Carbon":
        return this.add(1, "second")

    def subSeconds(this, amount: int | float = 1) -> "Carbon":
        return this.sub(amount, "second")

    def subSecond(this) -> "Carbon":
        return this.sub(1, "second")

    def addMinutes(this, amount: int | float = 1) -> "Carbon":
        return this.add(amount, "minute")

    def addMinute(this) -> "Carbon":
        return this.add(1, "minute")

    def subMinutes(this, amount: int | float = 1) -> "Carbon":
        return this.sub(amount, "minute")

    def subMinute(this) -> "Carbon":
        return this.sub(1, "minute")

    def addHours(this, amount: int | float = 1) -> "Carbon":
        return this.add(amount, "hour")

    def addHour(this) -> "Carbon":
        return this.add(1, "hour")

    def subHours(this, amount: int | float = 1) -> "Carbon":
        return this.sub(amount, "hour")

    def subHour(this) -> "Carbon":
        return this.sub(1, "hour")

    def addDays(this, amount: int | float = 1) -> "Carbon":
        return this.add(amount, "day")

    def addDay(this) -> "Carbon":
        return this.add(1, "day")

    def subDays(this, amount: int | float = 1) -> "Carbon":
        return this.sub(amount, "day")

    def subDay(this) -> "Carbon":
        return this.sub(1, "day")

    def addWeeks(this, amount: int | float = 1) -> "Carbon":
        return this.add(amount, "week")

    def addWeek(this) -> "Carbon":
        return this.add(1, "week")

    def subWeeks(this, amount: int | float = 1) -> "Carbon":
        return this.sub(amount, "week")

    def subWeek(this) -> "Carbon":
        return this.sub(1, "week")

    def addMonths(this, amount: int | float = 1) -> "Carbon":
        return this.add(amount, "month")

    def addMonth(this) -> "Carbon":
        return this.add(1, "month")

    def subMonths(this, amount: int | float = 1) -> "Carbon":
        return this.sub(amount, "month")

    def subMonth(this) -> "Carbon":
        return this.sub(1, "month")

    def addQuarters(this, amount: int | float = 1) -> "Carbon":
        return this.add(amount, "quarter")

    def addQuarter(this) -> "Carbon":
        return this.add(1, "quarter")

    def subQuarters(this, amount: int | float = 1) -> "Carbon":
        return this.sub(amount, "quarter")

    def subQuarter(this) -> "Carbon":
        return this.sub(1, "quarter")

    def addYears(this, amount: int | float = 1) -> "Carbon":
        return this.add(amount, "year")

    def addYear(this) -> "Carbon":
        return this.add(1, "year")

    def subYears(this, amount: int | float = 1) -> "Carbon":
        return this.sub(amount, "year")

    def subYear(this) -> "Carbon":
        return this.sub(1, "year")

    def addDecades(this, amount: int | float = 1) -> "Carbon":
        return this.add(amount, "decade")

    def addDecade(this) -> "Carbon":
        return this.add(1, "decade")

    def subDecades(this, amount: int | float = 1) -> "Carbon":
        return this.sub(amount, "decade")

    def subDecade(this) -> "Carbon":
        return this.sub(1, "decade")

    def addCenturies(this, amount: int | float = 1) -> "Carbon":
        return this.add(amount, "century")

    def addCentury(this) -> "Carbon":
        return this.add(1, "century")

    def subCenturies(this, amount: int | float = 1) -> "Carbon":
        return this.sub(amount, "century")

    def subCentury(this) -> "Carbon":
        return this.sub(1, "century")

    def addMilliseconds(this, amount: int | float = 1) -> "Carbon":
        return this.add(amount, "millisecond")

    def addMillisecond(this) -> "Carbon":
        return this.add(1, "millisecond")

    def subMilliseconds(this, amount: int | float = 1) -> "Carbon":
        return this.sub(amount, "millisecond")

    def subMillisecond(this) -> "Carbon":
        return this.sub(1, "millisecond")

    def addMicroseconds(this, amount: int | float = 1) -> "Carbon":
        return this.add(amount, "microsecond")

    def addMicrosecond(this) -> "Carbon":
        return this.add(1, "microsecond")

    def subMicroseconds(this, amount: int | float = 1) -> "Carbon":
        return this.sub(amount, "microsecond")

    def subMicrosecond(this) -> "Carbon":
        return this.sub(1, "microsecond")

    def addMonthsWithOverflow(this, amount: int = 1) -> "Carbon":
        return this.add(amount, "month")

    def subMonthsWithOverflow(this, amount: int = 1) -> "Carbon":
        return this.sub(amount, "month")

    def addYearsWithOverflow(this, amount: int = 1) -> "Carbon":
        return this.add(amount, "year")

    def subYearsWithOverflow(this, amount: int = 1) -> "Carbon":
        return this.sub(amount, "year")

    def addYearsNoOverflow(this, years: int = 1) -> "Carbon":
        return this._addMonths(years * 12, overflow=False)

    def subYearsNoOverflow(this, years: int = 1) -> "Carbon":
        return this._addMonths(-years * 12, overflow=False)

    def addWeekdays(this, days: int = 1) -> "Carbon":
        """Move by working days, skipping Saturdays and Sundays."""
        step = 1 if days >= 0 else -1
        moment = this
        remaining = abs(days)
        while remaining:
            moment = moment.add(step, "day")
            if moment.isWeekday():
                remaining -= 1
        return moment

    def subWeekdays(this, days: int = 1) -> "Carbon":
        return this.addWeekdays(-days)

    def addWeekday(this) -> "Carbon":
        return this.addWeekdays(1)

    def subWeekday(this) -> "Carbon":
        return this.addWeekdays(-1)

    # More starts and ends ------------------------------------------------------------------------------

    def endOfSecond(this) -> "Carbon":
        return Carbon.fromDateTime(this.replace(microsecond=999999))

    def endOfMinute(this) -> "Carbon":
        return Carbon.fromDateTime(this.replace(second=59, microsecond=999999))

    def endOfHour(this) -> "Carbon":
        return Carbon.fromDateTime(this.replace(minute=59, second=59, microsecond=999999))

    def firstOfQuarter(this, dayOfWeek: int | None = None) -> "Carbon":
        return this.startOfQuarter().firstOfMonth(dayOfWeek)

    def lastOfQuarter(this, dayOfWeek: int | None = None) -> "Carbon":
        return this.endOfQuarter().lastOfMonth(dayOfWeek)

    def firstOfYear(this, dayOfWeek: int | None = None) -> "Carbon":
        return this.startOfYear().firstOfMonth(dayOfWeek)

    def lastOfYear(this, dayOfWeek: int | None = None) -> "Carbon":
        return this.endOfYear().lastOfMonth(dayOfWeek)

    def nthOfMonth(this, nth: int, dayOfWeek: int) -> "Carbon | None":
        """The nth given weekday of the month, or None when the month has no such day:
        now().nthOfMonth(2, TUESDAY) is the second Tuesday."""
        moment = this.firstOfMonth(dayOfWeek).addWeeks(nth - 1)
        return moment if moment.month == this.month else None

    def nthOfQuarter(this, nth: int, dayOfWeek: int) -> "Carbon | None":
        start = this.startOfQuarter()
        moment = start.firstOfMonth(dayOfWeek).addWeeks(nth - 1)
        return moment if moment.quarter == this.quarter and moment.year == this.year else None

    def nthOfYear(this, nth: int, dayOfWeek: int) -> "Carbon | None":
        moment = this.firstOfYear(dayOfWeek).addWeeks(nth - 1)
        return moment if moment.year == this.year else None

    # Rounding -------------------------------------------------------------------------------------------

    def floorUnit(this, unit: str) -> "Carbon":
        """The start of the unit the moment is in: floorUnit('hour') is startOfHour()."""
        return this.startOf(unit)

    def ceilUnit(this, unit: str) -> "Carbon":
        """The start of the next unit, unless the moment is already at the start of one."""
        floor = this.startOf(unit)
        return floor if floor == this else floor.add(1, unit)

    def roundUnit(this, unit: str) -> "Carbon":
        """The nearer of floorUnit and ceilUnit; a tie rounds up."""
        floor = this.startOf(unit)
        ceiling = floor.add(1, unit)
        return floor if (this - floor) < (ceiling - this) else ceiling

    def floorDay(this) -> "Carbon":
        return this.floorUnit("day")

    def ceilDay(this) -> "Carbon":
        return this.ceilUnit("day")

    def roundDay(this) -> "Carbon":
        return this.roundUnit("day")

    def floorHour(this) -> "Carbon":
        return this.floorUnit("hour")

    def ceilHour(this) -> "Carbon":
        return this.ceilUnit("hour")

    def roundHour(this) -> "Carbon":
        return this.roundUnit("hour")

    def floorMinute(this) -> "Carbon":
        return this.floorUnit("minute")

    def ceilMinute(this) -> "Carbon":
        return this.ceilUnit("minute")

    def roundMinute(this) -> "Carbon":
        return this.roundUnit("minute")

    def average(this, other: Any = None) -> "Carbon":
        """The moment halfway between this one and another (now by default)."""
        candidate = this._other(other if other is not None else Carbon.now(this.tzinfo))
        return Carbon.fromDateTime(dt.datetime.__add__(this, (candidate - this) / 2))

    # More comparisons -----------------------------------------------------------------------------------

    def notEqualTo(this, other: Any) -> bool:
        return this.ne(other)

    def greaterThanOrEqualTo(this, other: Any) -> bool:
        return this.gte(other)

    def lessThanOrEqualTo(this, other: Any) -> bool:
        return this.lte(other)

    def betweenIncluded(this, start: Any, end: Any) -> bool:
        return this.between(start, end, True)

    def betweenExcluded(this, start: Any, end: Any) -> bool:
        return this.between(start, end, False)

    def isSameWeek(this, other: Any) -> bool:
        return this.startOfWeek() == this._other(other).setTimezone(this.tzinfo).startOfWeek()

    def isSameQuarter(this, other: Any, ofSameYear: bool = True) -> bool:
        candidate = this._other(other)
        return this.quarter == candidate.quarter and (not ofSameYear or this.year == candidate.year)

    def isCurrentDay(this) -> bool:
        return this.isToday()

    def isCurrentWeek(this) -> bool:
        return this.isSameWeek(Carbon.now(this.tzinfo))

    def isCurrentHour(this) -> bool:
        return this.isSameHour(Carbon.now(this.tzinfo))

    def isCurrentMinute(this) -> bool:
        return this.isSameMinute(Carbon.now(this.tzinfo))

    def isNextYear(this) -> bool:
        return this.year == Carbon.now(this.tzinfo).year + 1

    def isLastYear(this) -> bool:
        return this.year == Carbon.now(this.tzinfo).year - 1

    def isMidnight(this) -> bool:
        return (this.hour, this.minute, this.second, this.microsecond) == (0, 0, 0, 0)

    def isNoon(this) -> bool:
        return (this.hour, this.minute, this.second, this.microsecond) == (12, 0, 0, 0)

    def isLastOfMonth(this) -> bool:
        return this.day == this.daysInMonth

    def isFirstOfMonth(this) -> bool:
        return this.day == 1

    # More differences -----------------------------------------------------------------------------------

    def diffInWeekdays(this, other: Any = None, absolute: bool = True) -> int:
        """Working days between the two moments, Saturdays and Sundays left out."""
        return this._countDays(other, absolute, lambda moment: moment.isWeekday())

    def diffInWeekendDays(this, other: Any = None, absolute: bool = True) -> int:
        return this._countDays(other, absolute, lambda moment: moment.isWeekend())

    def diffInDaysFiltered(this, callback: Callable[["Carbon"], bool], other: Any = None, absolute: bool = True) -> int:
        """Days between the two moments for which the callback returns True."""
        return this._countDays(other, absolute, callback)

    def _countDays(this, other: Any, absolute: bool, keep: Callable[["Carbon"], bool]) -> int:
        candidate = this._other(other if other is not None else Carbon.now(this.tzinfo))
        start, end = (this, candidate) if candidate >= this else (candidate, this)
        count = 0
        moment = start.startOfDay()
        last = end.startOfDay()
        while moment < last:
            if keep(moment):
                count += 1
            moment = moment.addDay()
        return count if absolute or candidate >= this else -count

    def ago(this, parts: int = 1, short: bool = False, abbreviated: bool | None = None) -> str:
        """Always relative to now: "3 hours ago" or "3 hours from now"."""
        return this.diffForHumans(None, None, short, parts, abbreviated)

    def fromNow(this, parts: int = 1, short: bool = False, abbreviated: bool | None = None) -> str:
        return this.diffForHumans(None, None, short, parts, abbreviated)

    def longRelativeDiffForHumans(this, other: Any = None, parts: int = 1) -> str:
        return this.diffForHumans(other, None, False, parts)

    def shortRelativeDiffForHumans(this, other: Any = None, parts: int = 1) -> str:
        return this.diffForHumans(other, None, True, parts)

    # More setters and formats ---------------------------------------------------------------------------

    def setDateTime(this, year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0,
                    microsecond: int = 0) -> "Carbon":
        return Carbon.fromDateTime(this.replace(year=year, month=month, day=day, hour=hour, minute=minute,
                                                second=second, microsecond=microsecond))

    def timezone(this, tz: Any) -> "Carbon":
        """The same moment in another timezone, like setTimezone."""
        return this.setTimezone(tz)

    def toRssString(this) -> str:
        return this.format("D, d M Y H:i:s O")

    def toW3cString(this) -> str:
        return this.format(r"Y-m-d\TH:i:sP")

    def toRfc7231String(this) -> str:
        return this.utc().format("D, d M Y H:i:s") + " GMT"

    @classmethod
    def createMidnightDate(cls, year: int, month: int = 1, day: int = 1, tz: Any = None) -> "Carbon":
        return cls.create(year, month, day, 0, 0, 0, tz)

    @staticmethod
    def getDays() -> list[str]:
        """The day names, Sunday first, matching the SUNDAY..SATURDAY constants."""
        return ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]



_PHP_TO_STRFTIME = {"d": "%d", "D": "%a", "j": "%-d", "l": "%A", "N": "%u", "S": "", "w": "%w", "z": "%j", "W": "%V", "F": "%B", "m": "%m",
                    "M": "%b", "n": "%-m", "t": "", "L": "", "Y": "%Y", "y": "%y", "a": "%p", "A": "%p", "g": "%-I", "G": "%-H", "h": "%I",
                    "H": "%H", "i": "%M", "s": "%S", "u": "%f", "v": "%f", "e": "%Z", "O": "%z", "P": "%z", "T": "%Z", "U": "%s", "c": "%Y-%m-%dT%H:%M:%S%z"}


def _toStrftime(phpFormat: str) -> str:
    """Enough of PHP's format characters for createFromFormat (strptime has no day-suffix or no-pad variants)."""
    out = []
    escaped = False
    for character in phpFormat:
        if escaped:
            out.append(character)
            escaped = False
        elif character == "\\":
            escaped = True
        elif character in _PHP_TO_STRFTIME:
            token = _PHP_TO_STRFTIME[character].replace("%-", "%")
            out.append(token or character)
        else:
            out.append(character)
    return "".join(out)


def _formatPhp(moment: dt.datetime, phpFormat: str) -> str:
    out: list[str] = []
    escaped = False
    hour12 = moment.hour % 12 or 12
    offset = moment.utcoffset()
    for character in phpFormat:
        if escaped:
            out.append(character)
            escaped = False
            continue
        if character == "\\":
            escaped = True
            continue
        if character == "d":
            out.append(f"{moment.day:02d}")
        elif character == "D":
            out.append(moment.strftime("%a"))
        elif character == "j":
            out.append(str(moment.day))
        elif character == "l":
            out.append(moment.strftime("%A"))
        elif character == "N":
            out.append(str(moment.isoweekday()))
        elif character == "S":
            out.append(_ordinalSuffix(moment.day))
        elif character == "w":
            out.append(str(moment.isoweekday() % 7))
        elif character == "z":
            out.append(str(moment.timetuple().tm_yday - 1))
        elif character == "W":
            out.append(f"{moment.isocalendar()[1]:02d}")
        elif character == "F":
            out.append(moment.strftime("%B"))
        elif character == "m":
            out.append(f"{moment.month:02d}")
        elif character == "M":
            out.append(moment.strftime("%b"))
        elif character == "n":
            out.append(str(moment.month))
        elif character == "t":
            out.append(str(calendar.monthrange(moment.year, moment.month)[1]))
        elif character == "L":
            out.append("1" if calendar.isleap(moment.year) else "0")
        elif character == "Y":
            out.append(f"{moment.year:04d}")
        elif character == "y":
            out.append(f"{moment.year % 100:02d}")
        elif character == "a":
            out.append("am" if moment.hour < 12 else "pm")
        elif character == "A":
            out.append("AM" if moment.hour < 12 else "PM")
        elif character == "g":
            out.append(str(hour12))
        elif character == "G":
            out.append(str(moment.hour))
        elif character == "h":
            out.append(f"{hour12:02d}")
        elif character == "H":
            out.append(f"{moment.hour:02d}")
        elif character == "i":
            out.append(f"{moment.minute:02d}")
        elif character == "s":
            out.append(f"{moment.second:02d}")
        elif character == "u":
            out.append(f"{moment.microsecond:06d}")
        elif character == "v":
            out.append(f"{moment.microsecond // 1000:03d}")
        elif character in "eT":
            out.append(_zoneAbbreviation(moment) if character == "T" else (str(moment.tzinfo) if moment.tzinfo else "UTC"))
        elif character in "OP":
            if offset is None:
                out.append("+0000" if character == "O" else "+00:00")
            else:
                total = int(offset.total_seconds())
                sign = "+" if total >= 0 else "-"
                hours, minutes = divmod(abs(total) // 60, 60)
                out.append(f"{sign}{hours:02d}{'' if character == 'O' else ':'}{minutes:02d}")
        elif character == "U":
            out.append(str(int(dt.datetime.timestamp(moment if moment.tzinfo else moment.replace(tzinfo=dt.timezone.utc)))))
        elif character == "c":
            out.append(_formatPhp(moment, "Y-m-d\\TH:i:sP"))
        elif character == "r":
            out.append(_formatPhp(moment, "D, d M Y H:i:s O"))
        else:
            out.append(character)
    return "".join(out)


def _zoneAbbreviation(moment: dt.datetime) -> str:
    name = moment.tzname() if moment.tzinfo else None
    return name or "UTC"


def _ordinalSuffix(day: int) -> str:
    if 11 <= day % 100 <= 13:
        return "th"
    return {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")


_ISO_TOKENS = [("YYYY", "Y"), ("YY", "y"), ("MMMM", "F"), ("MMM", "M"), ("MM", "m"), ("M", "n"), ("DDDD", None), ("dddd", "l"), ("ddd", "D"),
               ("DD", "d"), ("Do", "jS"), ("D", "j"), ("HH", "H"), ("H", "G"), ("hh", "h"), ("h", "g"), ("mm", "i"), ("m", None), ("ss", "s"),
               ("s", None), ("SSS", "v"), ("A", "A"), ("a", "a"), ("ZZ", "O"), ("Z", "P"), ("X", "U")]


def _formatIso(moment: dt.datetime, pattern: str) -> str:
    out = []
    index = 0
    while index < len(pattern):
        if pattern[index] == "[":
            end = pattern.find("]", index)
            out.append(pattern[index + 1 : end if end > 0 else len(pattern)])
            index = (end if end > 0 else len(pattern)) + 1
            continue
        for token, php in _ISO_TOKENS:
            if pattern.startswith(token, index):
                if token == "m":
                    out.append(str(moment.minute))
                elif token == "s":
                    out.append(str(moment.second))
                elif token == "DDDD":
                    out.append(f"{moment.timetuple().tm_yday:03d}")
                else:
                    out.append(_formatPhp(moment, php or ""))
                index += len(token)
                break
        else:
            out.append(pattern[index])
            index += 1
    return "".join(out)


def now(tz: Any = None) -> Carbon:
    return Carbon.now(tz)


def today(tz: Any = None) -> Carbon:
    return Carbon.today(tz)


__all__ = ["Carbon", "now", "today", "SUNDAY", "MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY"]


def fromStorage(value: dt.datetime) -> Carbon:
    """A date read from the database as a Carbon. Stored dates carry no zone (Laravel writes
    `Y-m-d H:i:s` in the app timezone), so a naive one is read in config('app.timezone')."""
    return Carbon.instance(value if value.tzinfo else value.replace(tzinfo=_defaultZone()))


def momentOf(value: dt.datetime) -> float:
    """The Unix time of a date. One without a zone is in the app's timezone, as dates read from a model
    are, so it means the same on a server set to another one."""
    return dt.datetime.timestamp(value if value.tzinfo else value.replace(tzinfo=_defaultZone()))


def _singularUnit(unit: str) -> str:
    """'Days', 'day' and 'DAYS' are 'day'; 'centuries' is 'century'."""
    unit = unit.lower().strip()
    if unit.endswith("ies"):
        return unit[:-3] + "y"
    return unit[:-1] if unit.endswith("s") else unit


def _humanUnit(count: int, name: str, letter: str, word: str, short: bool, abbreviated: bool) -> str:
    """3 hours, 3h, or 3 hrs. "day" and "mo" have no shorter plural, so 2 days and 2 mos."""
    if short:
        return f"{count}{letter}"
    if abbreviated:
        return f"{count} {word}{'' if count == 1 else 's'}"
    return f"{count} {name}{'' if count == 1 else 's'}"
