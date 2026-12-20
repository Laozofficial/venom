"""What the kernel needs for `async def` routes: the blocking warning, the thread pool size, and
keeping the request's Context while a streamed response is sent.

Nothing here runs for an app that has no async route and no config/async.py.
"""

from __future__ import annotations

import time
from typing import Any, AsyncIterator, Awaitable, Callable


class BlockingWatch:
    """Times each stretch an async action holds the event loop, and logs a warning when one is
    longer than config('async.warnBlockingMs'). Only the time between two awaits counts, so a slow
    database or HTTP call that is awaited is not blocking; a sync call that is not awaited is."""

    def __init__(this, limitMs: int, label: str) -> None:
        this.limitSeconds = limitMs / 1000
        this.label = label

    def __call__(this, awaitable: Awaitable[Any]) -> Awaitable[Any]:
        return _Watched(awaitable, this)

    def held(this, seconds: float) -> None:
        if seconds < this.limitSeconds:
            return
        milliseconds = round(seconds * 1000)
        message = (f"{this.label} held the event loop for {milliseconds} ms without awaiting. Every other "
                   f"request waits meanwhile. Await the call that waits (`await User.find(1)`) or move the "
                   f"sync work to a thread with `await runSync(...)`.")
        try:
            from venom.log import Log

            Log.warning(message, {"heldMs": milliseconds, "limitMs": round(this.limitSeconds * 1000)})
        except Exception:  # noqa: BLE001  (a broken log channel must not fail the request)
            pass


class _Watched:
    """Drives the awaitable one step at a time, timing each step. A step is what runs on the loop
    between two suspensions, which is exactly the time nothing else can run."""

    def __init__(this, awaitable: Awaitable[Any], watch: BlockingWatch) -> None:
        this.awaitable = awaitable
        this.watch = watch

    def __await__(this):
        steps = this.awaitable.__await__()
        sendValue: Any = None
        thrown: BaseException | None = None
        while True:
            started = time.perf_counter()
            try:
                signal = steps.send(sendValue) if thrown is None else steps.throw(thrown)
            except StopIteration as finished:
                this.watch.held(time.perf_counter() - started)
                return finished.value
            except BaseException:
                this.watch.held(time.perf_counter() - started)
                raise
            this.watch.held(time.perf_counter() - started)
            try:
                sendValue, thrown = (yield signal), None
            except GeneratorExit:
                steps.close()
                raise
            except BaseException as error:  # noqa: BLE001  (cancellation is passed on to the awaitable)
                sendValue, thrown = None, error


def blockingWatchFor(route: Any, handler: Any) -> Callable[[Awaitable[Any]], Awaitable[Any]] | None:
    """The watch for one route, or None when config('async.warnBlockingMs') is 0 or not set."""
    from venom.support.config import config

    try:
        limit = int(config("async.warnBlockingMs", 0) or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0:
        return None
    methods = ",".join(method for method in getattr(route, "methods", []) if method != "HEAD")
    return BlockingWatch(limit, f"Route {methods} {getattr(route, 'uri', '?')} ({actionName(handler)})")


def actionName(handler: Any) -> str:
    """App.Http.Controllers.ReportController.index, or the function's own name."""
    function = getattr(handler, "__func__", handler)
    if not hasattr(function, "__qualname__"):
        function = type(handler)
    module = getattr(function, "__module__", "") or ""
    name = getattr(function, "__qualname__", repr(handler))
    return f"{module}.{name}" if module and not module.startswith("routes.") else name


class ThreadLimit:
    """config('async.threads'): how many worker threads sync code may use at once. anyio keeps one
    limiter per event loop, so it is set the first time a request runs on each loop."""

    def __init__(this, threads: Any) -> None:
        try:
            this.threads = int(threads or 0)
        except (TypeError, ValueError):
            this.threads = 0
        this._appliedTo: Any = None

    def apply(this) -> None:
        if this.threads <= 0:
            return
        import asyncio

        loop = asyncio.get_running_loop()
        if loop is this._appliedTo:
            return
        import anyio.to_thread

        anyio.to_thread.current_default_thread_limiter().total_tokens = this.threads
        this._appliedTo = loop


async def keepingContext(iterator: AsyncIterator[Any], requestContext: Any) -> AsyncIterator[Any]:
    """The chunks of a streamed response, each produced with the request's Context current, so
    context(), auth() and the session still work after the action has returned."""
    from venom.foundation.context import _current

    source = iterator.__aiter__()
    try:
        while True:
            token = _current.set(requestContext)
            try:
                chunk = await source.__anext__()
            except StopAsyncIteration:
                return
            finally:
                _current.reset(token)
            yield chunk
    finally:
        closer = getattr(source, "aclose", None)
        if closer is not None:
            await closer()
