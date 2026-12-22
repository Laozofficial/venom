"""Type-checked by Pyright in CI, never run: `dd()`, `throw()` and `Benchmark.dd()` end a guard as `abort()` does."""

from venom.support.benchmark import Benchmark
from venom.support.helpers import dd, throw


def dumped(name: str | None) -> str:
    if name is None:
        dd(name)
    return name.upper()


def thrown(name: str | None) -> str:
    if name is None:
        throw(ValueError("No name."))
    return name.upper()


def measured(name: str | None) -> str:
    if name is None:
        Benchmark.dd(lambda: 1)
    return name.upper()
