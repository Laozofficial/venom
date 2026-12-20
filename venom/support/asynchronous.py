"""Async support: what the framework and VenomORM share for async code.

An app is set up for async with `venom install:async`. Sync code keeps working either way: a sync
controller still runs on a worker thread, and an `async def` one is awaited on the event loop.

    from venom.support.asynchronous import runSync, runAsync, isAsync, asyncEnabled

    rows = await runSync(legacyReport, year)      # sync work from async code, on a worker thread
    total = runAsync(lambda: Order.count())  # a call on its async path, from sync code (a test)

    isAsync(handler)                              # True for an async def function or method
    asyncEnabled()                                # True once install:async has run for this app

runSync keeps the caller's context (the request, the user, the database connection in use), so code
on the worker thread sees what the async code saw.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
from typing import Any, Awaitable, Callable


class AsyncNotInstalled(RuntimeError):
    """An async method was called but the package it needs is missing."""

    def __init__(this, feature: str, package: str) -> None:
        super().__init__(
            f"{feature} needs the {package} package for async. Run `venom install:async`, "
            f"or install {package} yourself.")
        this.feature = feature
        this.package = package


def isAsync(target: Any) -> bool:
    """True when calling target gives an awaitable: an async def function, method or callable object."""
    while isinstance(target, functools.partial):
        target = target.func
    if inspect.iscoroutinefunction(target):
        return True
    call = getattr(target, "__call__", None)
    return call is not None and not inspect.isfunction(target) and inspect.iscoroutinefunction(call)


async def runSync(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run sync work on a worker thread from async code, and wait for what it returns.

    The worker thread sees a copy of the caller's context, so the request, the user and the
    database connection in use are the same there."""
    context = contextvars.copy_context()
    call = functools.partial(context.run, function, *args, **kwargs)
    try:
        from starlette.concurrency import run_in_threadpool
    except ImportError:                       # outside a web app the standard library is enough
        return await asyncio.get_running_loop().run_in_executor(None, call)
    return await run_in_threadpool(call)


async def awaitCall(callback: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Call a callback from async code, whatever kind it is: an async def one is awaited, a sync one
    runs on a worker thread (so a query or a file read inside it does not hold up the event loop).
    A sync callback that hands back an awaitable has it awaited too."""
    if isAsync(callback):
        return await callback(*args, **kwargs)
    result = await runSync(callback, *args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


def runAsync(work: Awaitable[Any] | Callable[[], Any]) -> Any:
    """Run async work from sync code and return its result: a console command, a test, a queued job.

    Give it a coroutine, or a callable whose calls are then made inside async code, so they take
    their async path: `runAsync(lambda: Storage.get("report.csv"))`.

    From inside async code, await the work instead: this raises there, because waiting here would
    stop the very event loop the work needs."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_awaited(work))
    if inspect.iscoroutine(work):
        work.close()
    raise RuntimeError("runAsync() was called inside async code. Use `await` there instead.")


async def _awaited(work: Any) -> Any:
    if callable(work) and not inspect.isawaitable(work):
        work = work()
    return await work if inspect.isawaitable(work) else work


def asyncEnabled() -> bool:
    """True once `venom install:async` has set this app up (config/async.py says enabled)."""
    try:
        from venom.support.config import config

        return bool(config("async.enabled", False))
    except Exception:                         # noqa: BLE001 - no application booted
        return False


def requirePackage(module: str, feature: str, package: str | None = None) -> Any:
    """Import the module an async driver needs, or raise AsyncNotInstalled naming what to install."""
    try:
        return __import__(module, fromlist=["_"])
    except ImportError as missing:
        raise AsyncNotInstalled(feature, package or module) from missing
