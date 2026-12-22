"""Benchmark: how long does this take?

    Benchmark.measure(lambda: User.find(1))                      # 0.1 (milliseconds)
    Benchmark.measure(lambda: User.find(1), iterations=10)       # the average of ten runs
    Benchmark.measure({'find': lambda: User.find(1), 'all': lambda: User.all()})
    user, milliseconds = Benchmark.value(lambda: User.find(1))
    Benchmark.dd(lambda: User.find(1))                           # print it and stop
"""

from __future__ import annotations

import time
from typing import Any, Callable, NoReturn


class Benchmark:
    @staticmethod
    def _time(callback: Callable[[], Any], iterations: int) -> float:
        iterations = max(1, int(iterations))
        total = 0.0
        for _ in range(iterations):
            started = time.perf_counter()
            callback()
            total += time.perf_counter() - started
        return round(total / iterations * 1000, 3)

    @classmethod
    def measure(cls, benchmarkables: Any, iterations: int = 1) -> Any:
        """Milliseconds a callback takes, averaged over the iterations. A list of callbacks gives
        a list of times, and a dict gives a dict with the same keys."""
        if callable(benchmarkables):
            return cls._time(benchmarkables, iterations)
        if isinstance(benchmarkables, dict):
            return {name: cls._time(callback, iterations) for name, callback in benchmarkables.items()}
        return [cls._time(callback, iterations) for callback in benchmarkables]

    @staticmethod
    def value(callback: Callable[[], Any]) -> tuple[Any, float]:
        """What the callback returned, and the milliseconds it took."""
        started = time.perf_counter()
        result = callback()
        return result, round((time.perf_counter() - started) * 1000, 3)

    @classmethod
    def dd(cls, benchmarkables: Any, iterations: int = 1) -> NoReturn:
        """Print the times and stop the program, for a quick look while developing."""
        measured = cls.measure(benchmarkables, iterations)
        if isinstance(measured, dict):
            for name, milliseconds in measured.items():
                print(f"{name}: {milliseconds:,.3f}ms")
        elif isinstance(measured, list):
            for milliseconds in measured:
                print(f"{milliseconds:,.3f}ms")
        else:
            print(f"{measured:,.3f}ms")
        raise SystemExit(1)
