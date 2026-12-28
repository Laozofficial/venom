"""Sleep: pause the program, and test code that pauses without waiting.

    Sleep.for_(2).seconds()
    Sleep.for_(1).second().and_(500).milliseconds()
    Sleep.sleep(2)                      # seconds
    Sleep.usleep(5000)                  # microseconds
    Sleep.until(now().addMinute())

In a test, nothing waits and every pause is recorded:

    Sleep.fake()
    runTheJob()
    Sleep.assertSleptTimes(3)
    Sleep.assertSequence([Sleep.for_(1).second(), Sleep.for_(2).seconds()])
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Callable

_UNIT_SECONDS = {
    "microseconds": 0.000001,
    "milliseconds": 0.001,
    "seconds": 1.0,
    "minutes": 60.0,
}


class Sleep:
    _fake = False
    _recorded: list["Sleep"] = []
    _fakeCallbacks: list[Callable[[float], Any]] = []

    def __init__(this, amount: float = 0) -> None:
        this.duration = 0.0          # seconds decided so far
        this._pending: float | None = amount
        this._slept = False
        this._served = 0.0           # seconds already waited (or recorded)
        this._shouldSleep = True

    # Building a pause ---------------------------------------------------------------------------

    @classmethod
    def for_(cls, amount: float) -> "Sleep":
        return cls(amount)

    @classmethod
    def sleep(cls, seconds: float) -> "Sleep":
        return cls(seconds).seconds()

    @classmethod
    def usleep(cls, microseconds: float) -> "Sleep":
        return cls(microseconds).microseconds()

    @classmethod
    def until(cls, moment: Any) -> "Sleep":
        """Sleep until a moment: a datetime, a Carbon, or a Unix timestamp."""
        from venom.support.carbon import momentOf

        if isinstance(moment, (int, float)):
            target = float(moment)
        elif isinstance(moment, datetime):
            target = momentOf(moment)
        else:
            target = float(moment.timestamp() if callable(getattr(moment, "timestamp", None)) else moment.timestamp)
        return cls(max(0.0, target - time.time())).seconds()

    def _add(this, unit: str) -> "Sleep":
        if this._pending is None:
            raise RuntimeError("No duration given. Write Sleep.for_(2).seconds() or .and_(500).milliseconds().")
        this.duration += float(this._pending) * _UNIT_SECONDS[unit]
        this._pending = None
        return this._go()

    def minutes(this) -> "Sleep":
        return this._add("minutes")

    def minute(this) -> "Sleep":
        return this._add("minutes")

    def seconds(this) -> "Sleep":
        return this._add("seconds")

    def second(this) -> "Sleep":
        return this._add("seconds")

    def milliseconds(this) -> "Sleep":
        return this._add("milliseconds")

    def millisecond(this) -> "Sleep":
        return this._add("milliseconds")

    def microseconds(this) -> "Sleep":
        return this._add("microseconds")

    def microsecond(this) -> "Sleep":
        return this._add("microseconds")

    def and_(this, amount: float) -> "Sleep":
        """Add to the pause: Sleep.for_(1).second().and_(500).milliseconds()."""
        this._pending = amount
        return this

    def when(this, condition: Any) -> "Sleep":
        """Only sleep when the condition is true. Put it before the unit:
        Sleep.for_(2).when(busy).seconds()."""
        this._shouldSleep = bool(condition() if callable(condition) else condition)
        return this

    def unless(this, condition: Any) -> "Sleep":
        this._shouldSleep = not bool(condition() if callable(condition) else condition)
        return this

    # Sleeping -----------------------------------------------------------------------------------
    #
    # The pause is served as soon as a unit is named, because Python has no dependable moment at
    # which a finished chain could run by itself. A later .and_(...) serves only the extra time.

    def _go(this) -> "Sleep":
        if not this._shouldSleep:
            return this
        if Sleep._fake:
            if not this._slept:
                Sleep._recorded.append(this)
            this._slept = True
            for callback in Sleep._fakeCallbacks:
                callback(this.duration - this._served)
            this._served = this.duration
            return this
        remaining = this.duration - this._served
        if remaining > 0:
            time.sleep(remaining)
        this._served = this.duration
        this._slept = True
        return this

    def __eq__(this, other: object) -> bool:
        return isinstance(other, Sleep) and abs(this.duration - other.duration) < 1e-9

    def __hash__(this) -> int:
        return hash(round(this.duration, 9))

    def __repr__(this) -> str:
        return f"Sleep({this.duration:g}s)"

    # Testing ------------------------------------------------------------------------------------

    @classmethod
    def fake(cls, value: bool = True) -> None:
        """Record pauses and wait for none of them."""
        cls._fake = value
        cls._recorded = []
        cls._fakeCallbacks = []

    @classmethod
    def whenFakingSleep(cls, callback: Callable[[float], Any]) -> None:
        """Run a callback with the seconds of every faked pause, to move a fake clock for example."""
        cls._fakeCallbacks.append(callback)

    @classmethod
    def recorded(cls) -> list[float]:
        return [pause.duration for pause in cls._recorded if pause.duration > 0]

    @classmethod
    def assertSlept(cls, expected: Callable[[float], bool], times: int = 1) -> None:
        matching = [seconds for seconds in cls.recorded() if expected(seconds)]
        assert len(matching) == times, f"Expected {times} matching pause(s), found {len(matching)}: {cls.recorded()}"

    @classmethod
    def assertSleptTimes(cls, times: int) -> None:
        assert len(cls.recorded()) == times, f"Expected {times} pause(s), slept {len(cls.recorded())} time(s)."

    @classmethod
    def assertSequence(cls, sequence: list[Any]) -> None:
        expected = [pause.duration if isinstance(pause, Sleep) else float(pause) for pause in sequence]
        # Building the expected pauses recorded them too: take those back out first
        for pause in sequence:
            if isinstance(pause, Sleep) and pause in cls._recorded:
                position = max(index for index, recorded in enumerate(cls._recorded) if recorded is pause)
                del cls._recorded[position]
        actual = cls.recorded()
        assert [round(seconds, 9) for seconds in actual] == [round(seconds, 9) for seconds in expected], \
            f"Expected the pauses {expected}, slept {actual}."

    @classmethod
    def assertNeverSlept(cls) -> None:
        cls.assertSleptTimes(0)

    @classmethod
    def assertInsomniac(cls) -> None:
        """No pause, or only pauses of zero length."""
        assert not cls.recorded(), f"Expected no sleeping, slept {cls.recorded()}."
