"""Queues, Laravel's way, inside the framework:

    class ProcessPodcast(Job):
        def __init__(this, podcast):
            this.podcast = podcast

        def handle(this):
            ...

    ProcessPodcast.dispatch(podcast)                      # onto the default connection and queue
    ProcessPodcast.dispatch(podcast).onQueue('audio').delay(60)
    dispatch(ProcessPodcast(podcast))                     # the helper does the same
    ProcessPodcast.dispatchSync(podcast)                  # right now, in this process
    Bus.chain([Step1(), Step2()]).dispatch()              # one after the other

    venom queue:work --queue=high,default --tries=3    # the worker

A job is pickled into the payload, so it must be importable (app/Jobs/...). Connections: sync,
database (queue:table), redis, sqs (pip install "venom-framework[sqs]") and null. Failed jobs land in failed_jobs (queue:failed-table), to
list with queue:failed and push back with queue:retry. Queue.fake() and Bus.fake() carry the
assertions tests use.

Async code pushes without blocking the event loop:

    await ProcessPodcast.dispatch(podcast)                 # or: await dispatch(ProcessPodcast(podcast))
    await ProcessPodcast.dispatch(podcast).onQueue('audio').dispatch()
    await Queue.push(job); await Bus.dispatch(job)

Redis is pushed to through redis.asyncio; the other connections push on a worker thread. A job's
handle() may be `async def`: the worker runs it to the end like any other job.
"""

from __future__ import annotations

import ctypes
import datetime as dt
import inspect
import json
import random
import threading
import time
import traceback
import uuid as uuidLibrary
from typing import Any, Callable

from venom.contracts import ShouldBeEncrypted, ShouldBeUnique, ShouldBeUniqueUntilProcessing, ShouldQueue
from venom.support.asynchronous import isAsync, runAsync, runSync
from venom.support.awaitable import awaitable, awaitableFunction, inAsyncCode, recordMissedAwait, syncCode
from venom.support.sealed import InvalidPayload, dumpsText, isMissingModel, loadsText


def _now() -> int:
    return int(time.time())


def _delaySeconds(delay: Any) -> int:
    """A delay as Laravel takes it: seconds, a timedelta, or a datetime to run at."""
    if delay is None:
        return 0
    if isinstance(delay, dt.timedelta):
        return max(0, int(delay.total_seconds()))
    if isinstance(delay, dt.datetime):
        from venom.support.carbon import momentOf

        return max(0, int(momentOf(delay) - time.time()))
    return max(0, int(delay))


def _stamp(hoursAgo: float = 0) -> str:
    """The time as it is stored: in the app's timezone."""
    from venom.support.carbon import Carbon

    return (Carbon.now() - dt.timedelta(hours=hoursAgo)).strftime("%Y-%m-%d %H:%M:%S")


def _untilTime(until: Any) -> Any:
    """retryUntil() as a Unix time: a datetime, or the number it already is."""
    if not isinstance(until, dt.datetime):
        return until
    from venom.support.carbon import momentOf

    return int(momentOf(until))


def _classPath(target: Any) -> str:
    cls = target if isinstance(target, type) else type(target)
    return f"{cls.__module__}.{cls.__qualname__}"


def _importPath(path: str) -> Any:
    import importlib

    module, _dot, name = path.rpartition(".")
    target = importlib.import_module(module)
    for part in name.split("."):
        target = getattr(target, part)
    return target


def serializeJob(job: Any) -> str:
    """The job as text, signed with APP_KEY. A saved model in it is stored as its class and key."""
    return dumpsText(job, "queue")


def unserializeJob(data: str) -> Any:
    return loadsText(data, "queue")


# Job building blocks ----------------------------------------------------------------------------------


class Queueable:
    """The queue options a job carries: onConnection, onQueue, delay, afterCommit, chain."""

    connection: str | None = None
    queue: str | None = None
    delay: Any = None
    afterCommit: bool = False
    tries: int | None = None
    maxExceptions: int | None = None
    timeout: int | None = None
    backoff: Any = None
    failOnTimeout: bool = False
    deleteWhenMissingModels: bool = False
    chained: list[str] | None = None
    chainConnection: str | None = None
    chainQueue: str | None = None

    def onConnection(this, connection: str | None) -> "Queueable":
        this.connection = connection
        return this

    def onQueue(this, queue: str | None) -> "Queueable":
        this.queue = queue
        return this

    def allOnConnection(this, connection: str | None) -> "Queueable":
        this.connection = connection
        this.chainConnection = connection
        return this

    def allOnQueue(this, queue: str | None) -> "Queueable":
        this.queue = queue
        this.chainQueue = queue
        return this

    def delay(this, delay: Any) -> "Queueable":  # type: ignore[override]
        this.__dict__["delay"] = delay
        return this

    def withoutDelay(this) -> "Queueable":
        this.__dict__["delay"] = None
        return this

    def afterCommit(this) -> "Queueable":  # type: ignore[override]
        this.__dict__["afterCommit"] = True
        return this

    def beforeCommit(this) -> "Queueable":
        this.__dict__["afterCommit"] = False
        return this

    def chain(this, jobs: list[Any]) -> "Queueable":
        this.chained = [serializeJob(job) for job in jobs]
        return this

    def delayValue(this) -> Any:
        return this.__dict__.get("delay", None)

    def afterCommitValue(this) -> bool:
        return bool(this.__dict__.get("afterCommit", type(this).afterCommit))

    def retryUntil(this) -> Any:
        return None

    def middleware(this) -> list[Any]:
        return []

    def displayName(this) -> str:
        return _classPath(this)


class InteractsWithQueue:
    """What a running job can do with itself: attempts(), release(), delete(), fail()."""

    job: "QueuedJob | None" = None

    def attempts(this) -> int:
        return this.job.attempts() if this.job is not None else 1

    def release(this, delay: Any = 0) -> None:
        if this.job is not None:
            this.job.release(delay)

    def delete(this) -> None:
        if this.job is not None:
            this.job.delete()

    def fail(this, exception: BaseException | str | None = None) -> None:
        if this.job is not None:
            if isinstance(exception, str):
                exception = RuntimeError(exception)
            this.job.fail(exception or RuntimeError(f"{_classPath(this)} failed."))

    def setJob(this, job: "QueuedJob") -> "InteractsWithQueue":
        this.job = job
        return this

    def __getstate__(this) -> dict[str, Any]:
        state = dict(this.__dict__)
        state.pop("job", None)
        return state


@awaitable
class PendingDispatch:
    """`ProcessPodcast.dispatch(podcast).onQueue('audio')`: the job goes onto the queue once the
    statement is done with it, as in Laravel, so every chained option is still applied."""

    def __init__(this, job: Any) -> None:
        this.job = job
        this._dispatched = False
        this._afterResponse = False
        # Made in async code, it is sent by awaiting it; dropping it there is a forgotten await
        this._inAsyncCode = inAsyncCode()

    def onConnection(this, connection: str | None) -> "PendingDispatch":
        this.job.onConnection(connection)
        return this

    def onQueue(this, queue: str | None) -> "PendingDispatch":
        this.job.onQueue(queue)
        return this

    def allOnConnection(this, connection: str | None) -> "PendingDispatch":
        this.job.allOnConnection(connection)
        return this

    def allOnQueue(this, queue: str | None) -> "PendingDispatch":
        this.job.allOnQueue(queue)
        return this

    def delay(this, delay: Any) -> "PendingDispatch":
        this.job.delay(delay)
        return this

    def withoutDelay(this) -> "PendingDispatch":
        this.job.withoutDelay()
        return this

    def afterCommit(this) -> "PendingDispatch":
        this.job.afterCommit()
        return this

    def beforeCommit(this) -> "PendingDispatch":
        this.job.beforeCommit()
        return this

    def chain(this, jobs: list[Any]) -> "PendingDispatch":
        this.job.chain(jobs)
        return this

    def afterResponse(this) -> "PendingDispatch":
        this.job.__dict__["_afterResponse"] = True
        return this

    def dispatch(this) -> Any:
        """Send it now rather than at the end of the statement."""
        if this._dispatched:
            return None
        this._dispatched = True
        return Bus.dispatcher.dispatch(this.job)

    now = dispatch

    async def _dispatchAsync(this) -> Any:
        """Send it from async code, without blocking the event loop."""
        if this._dispatched:
            return None
        this._dispatched = True
        return await Bus.dispatcher._dispatchAsync(this.job)

    def __await__(this):
        """`await ProcessPodcast.dispatch(podcast).onQueue('audio')` in async code: awaiting sends it."""
        return this._dispatchAsync().__await__()

    def __del__(this) -> None:
        if this._dispatched:
            return
        if this._inAsyncCode:
            recordMissedAwait(f"{type(this.job).__name__}.dispatch")
            return
        this.dispatch()


class SkippedDispatch:
    """What dispatchIf gives back when the condition says no: options can still be chained
    (`.onQueue('audio')`), and awaiting it sends nothing. The job is never built."""

    def __getattr__(this, name: str) -> Any:
        return lambda *args, **kwargs: this

    def __await__(this):
        return this._nothing().__await__()

    async def _nothing(this) -> None:
        return None


@awaitable
class Job(Queueable, InteractsWithQueue, ShouldQueue):
    """A queued job. Subclass, add __init__ and handle(). Add failed(exception) to hear about failure."""

    @classmethod
    def dispatch(cls, *args: Any, **kwargs: Any) -> PendingDispatch:
        return PendingDispatch(cls(*args, **kwargs))

    @classmethod
    def _dispatchAsync(cls, *args: Any, **kwargs: Any) -> PendingDispatch:
        """For async code: `await ProcessPodcast.dispatch(podcast)`, options may be chained before the await."""
        return PendingDispatch(cls(*args, **kwargs))

    @classmethod
    def dispatchIf(cls, condition: Any, *args: Any, **kwargs: Any) -> "PendingDispatch | SkippedDispatch":
        return PendingDispatch(cls(*args, **kwargs)) if condition else SkippedDispatch()

    @classmethod
    def dispatchUnless(cls, condition: Any, *args: Any, **kwargs: Any) -> "PendingDispatch | SkippedDispatch":
        return SkippedDispatch() if condition else PendingDispatch(cls(*args, **kwargs))

    @classmethod
    def _dispatchIfAsync(cls, condition: Any, *args: Any, **kwargs: Any) -> "PendingDispatch | SkippedDispatch":
        """`await ProcessPodcast.dispatchIf(podcast.ready, podcast)`: awaiting sends it when condition holds."""
        return PendingDispatch(cls(*args, **kwargs)) if condition else SkippedDispatch()

    @classmethod
    def _dispatchUnlessAsync(cls, condition: Any, *args: Any, **kwargs: Any) -> "PendingDispatch | SkippedDispatch":
        return SkippedDispatch() if condition else PendingDispatch(cls(*args, **kwargs))

    @classmethod
    def dispatchSync(cls, *args: Any, **kwargs: Any) -> Any:
        return Bus.dispatcher.dispatchSync(cls(*args, **kwargs))

    @classmethod
    async def _dispatchSyncAsync(cls, *args: Any, **kwargs: Any) -> Any:
        """Run the job now, in this process, from async code: an async handle() is awaited."""
        return await Bus.dispatcher._dispatchSyncAsync(cls(*args, **kwargs))

    @classmethod
    def dispatchAfterResponse(cls, *args: Any, **kwargs: Any) -> Any:
        return Bus.dispatcher.dispatchAfterResponse(cls(*args, **kwargs))

    @classmethod
    def withChain(cls, jobs: list[Any]) -> "PendingChain":
        return PendingChain(cls, jobs)

    def handle(this) -> Any:
        raise NotImplementedError(f"{_classPath(this)} needs a handle() method.")


@awaitable
class PendingChain:
    def __init__(this, first: Any, rest: list[Any]) -> None:
        this.first = first
        this.rest = rest
        this.connection: str | None = None
        this.queue: str | None = None
        this.delayValue: Any = None
        this.catchCallbacks: list[Callable] = []

    def onConnection(this, connection: str | None) -> "PendingChain":
        this.connection = connection
        return this

    def onQueue(this, queue: str | None) -> "PendingChain":
        this.queue = queue
        return this

    def delay(this, delay: Any) -> "PendingChain":
        this.delayValue = delay
        return this

    def catch(this, callback: Callable) -> "PendingChain":
        this.catchCallbacks.append(callback)
        return this

    def dispatch(this, *args: Any, **kwargs: Any) -> PendingDispatch:
        first = this.first(*args, **kwargs) if isinstance(this.first, type) else this.first
        first.chain(this.rest)
        first.allOnConnection(this.connection)
        first.allOnQueue(this.queue)
        if this.delayValue is not None:
            first.delay(this.delayValue)
        if this.catchCallbacks:
            first.__dict__["chainCatchCallbacks"] = list(this.catchCallbacks)
        # A pending dispatch: `await Bus.chain([...]).dispatch()` in async code sends the first job,
        # which carries the rest
        return PendingDispatch(first)


class CallQueuedListener(Job):
    """Runs an event listener on the queue, as Laravel's class of the same name does."""

    def __init__(this, listenerClass: str, method: str, event: Any, payload: Any) -> None:
        this.listenerClass = listenerClass
        this.method = method
        this.event = event
        this.payload = payload

    def displayName(this) -> str:
        return this.listenerClass

    def handle(this) -> Any:
        from venom.events import _invoke

        listener = _importPath(this.listenerClass)()
        handler = getattr(listener, this.method)
        arguments = [this.event] if this.payload is None else ([this.event, *this.payload] if isinstance(this.payload, (list, tuple)) else [this.event, this.payload])
        return _invoke(handler, arguments)

    def failed(this, exception: BaseException) -> None:
        listener = _importPath(this.listenerClass)()
        if hasattr(listener, "failed"):
            listener.failed(this.event, exception)


class SendQueuedMailable(Job):
    def __init__(this, mailable: Any) -> None:
        this.mailable = mailable
        this.tries = getattr(mailable, "tries", None)
        this.timeout = getattr(mailable, "timeout", None)

    def displayName(this) -> str:
        return _classPath(this.mailable)

    def handle(this) -> Any:
        from venom.mail import Mail

        return Mail.mailer(this.mailable.mailerName()).send(this.mailable)

    def failed(this, exception: BaseException) -> None:
        if hasattr(this.mailable, "failed"):
            this.mailable.failed(exception)


class CallQueuedClosure(Job):
    """`dispatch(lambda: ...)`: the callable must be importable (a module-level function)."""

    def __init__(this, callback: Callable[[], Any]) -> None:
        this.callback = callback

    def displayName(this) -> str:
        return getattr(this.callback, "__qualname__", "Closure")

    def handle(this) -> Any:
        return this.callback()


# Payloads and the job handle a connection hands the worker ----------------------------------------------


def createPayload(job: Any, queue: str | None) -> dict[str, Any]:
    if not isinstance(job, Queueable):
        job = CallQueuedClosure(job) if callable(job) else job
    retryUntil = job.retryUntil() if hasattr(job, "retryUntil") else None
    command = serializeJob(job)
    encrypted = isinstance(job, ShouldBeEncrypted)
    if encrypted:
        # The payload sits in a table or a broker, so a job holding secrets is stored encrypted
        from venom.encryption import Crypt

        command = Crypt.encryptString(command)
    return {
        "uuid": str(uuidLibrary.uuid4()),
        "displayName": job.displayName() if hasattr(job, "displayName") else _classPath(job),
        "job": _classPath(job),
        "maxTries": getattr(job, "tries", None),
        "maxExceptions": getattr(job, "maxExceptions", None),
        "failOnTimeout": bool(getattr(job, "failOnTimeout", False)),
        "backoff": getattr(job, "backoff", None),
        "timeout": getattr(job, "timeout", None),
        "retryUntil": _untilTime(retryUntil),
        "data": {"commandName": _classPath(job), "command": command},
        "encrypted": encrypted,
        # What the worker needs to know about a job it cannot load, because a row it needs is gone
        "deleteWhenMissingModels": bool(getattr(job, "deleteWhenMissingModels", False)),
        "batchId": getattr(job, "batchId", None),
        "uniqueLock": uniqueLockKey(job) if isinstance(job, ShouldBeUnique) else None,
        "pushedAt": _now(),
        "queue": queue,
    }


class QueuedJob:
    """One popped job: the connection gives it to the worker, the worker drives it."""

    def __init__(this, connection: "QueueConnection", queue: str, payloadJson: str, jobId: Any = None, attemptsSoFar: int = 0) -> None:
        this.connection = connection
        this.queue = queue
        this.raw = payloadJson
        this.jobId = jobId
        this._attempts = attemptsSoFar
        this._deleted = False
        this._released = False
        this._failed = False
        this.instance: Any = None

    def payload(this) -> dict[str, Any]:
        return json.loads(this.raw)

    def getRawBody(this) -> str:
        return this.raw

    def getJobId(this) -> Any:
        return this.jobId

    def uuid(this) -> str | None:
        return this.payload().get("uuid")

    def getName(this) -> str:
        return this.payload().get("job", "")

    def resolveName(this) -> str:
        return this.payload().get("displayName") or this.getName()

    def getQueue(this) -> str:
        return this.queue

    def getConnectionName(this) -> str:
        return this.connection.name

    def attempts(this) -> int:
        return this._attempts

    def maxTries(this) -> int | None:
        return this.payload().get("maxTries")

    def maxExceptions(this) -> int | None:
        return this.payload().get("maxExceptions")

    def retryUntil(this) -> int | None:
        return this.payload().get("retryUntil")

    def backoff(this) -> Any:
        return this.payload().get("backoff")

    def timeout(this) -> int | None:
        return this.payload().get("timeout")

    def resolve(this) -> Any:
        if this.instance is None:
            payload = this.payload()
            command = payload["data"]["command"]
            if payload.get("encrypted"):
                from venom.encryption import Crypt

                command = Crypt.decryptString(command)
            this.instance = unserializeJob(command)
            if isinstance(this.instance, InteractsWithQueue):
                this.instance.setJob(this)
        return this.instance

    def fire(this) -> Any:
        """Run the job's handle(). An `async def` handle is run to the end on an event loop of its own,
        so a worker (which has no loop running) treats it like any other job."""
        result = this.resolve().handle()
        if inspect.isawaitable(result):
            return runAsync(result)
        return result

    def delete(this) -> None:
        if not this._deleted:
            this._deleted = True
            this.connection.deleteReserved(this.queue, this)

    def release(this, delay: Any = 0) -> None:
        if this._released or this._deleted:
            return
        this._released = True
        this.connection.release(this.queue, this, _delaySeconds(delay))

    def isDeleted(this) -> bool:
        return this._deleted

    def isReleased(this) -> bool:
        return this._released

    def isDeletedOrReleased(this) -> bool:
        return this._deleted or this._released

    def hasFailed(this) -> bool:
        return this._failed

    def markAsFailed(this) -> None:
        this._failed = True

    def fail(this, exception: BaseException | None = None) -> None:
        """Mark it failed, drop it from the queue, record it, tell the job: Laravel's Job::fail()."""
        if this._failed:
            return
        this.markAsFailed()
        error = exception or RuntimeError(f"{this.resolveName()} has been marked as failed.")
        try:
            if not this.isDeleted():
                this.delete()
        finally:
            Queue.manager.failedProvider().log(this.connection.name, this.queue, this.raw, error)
            Queue.manager.fireFailed(this, error)
            from venom.queue.batching import recordJobFailed

            try:
                instance = this.resolve()
            except Exception:  # noqa: BLE001  (a job that cannot be loaded has no failed() to call)
                instance = None
            recordJobFailed(instance or UnloadableJob(this.payload()), this.uuid(), error)
            if hasattr(instance, "failed"):
                instance.failed(error)


class UnloadableJob:
    """Stands in for a job that could not be loaded, for the batch that counts it."""

    def __init__(this, payload: dict[str, Any]) -> None:
        this.batchId = payload.get("batchId")


# Connections ---------------------------------------------------------------------------------------------


@awaitable
class QueueConnection:
    """What every driver provides. Laravel calls these Queue implementations."""

    def __init__(this, config: dict[str, Any], name: str = "") -> None:
        this.config = config
        this.name = name
        this.defaultQueue = str(config.get("queue") or "default")
        this.connectionName = name

    def getConnectionName(this) -> str:
        return this.name

    def setConnectionName(this, name: str) -> "QueueConnection":
        this.name = name
        return this

    def queueName(this, queue: str | None) -> str:
        return queue or this.defaultQueue

    def push(this, job: Any, data: Any = None, queue: str | None = None) -> Any:
        payload = createPayload(job, this.queueName(queue))
        return this.pushRaw(json.dumps(payload), this.queueName(queue), {"job": job})

    def pushOn(this, queue: str | None, job: Any, data: Any = None) -> Any:
        return this.push(job, data, queue)

    def later(this, delay: Any, job: Any, data: Any = None, queue: str | None = None) -> Any:
        payload = createPayload(job, this.queueName(queue))
        return this.laterRaw(_delaySeconds(delay), json.dumps(payload), this.queueName(queue), {"job": job})

    def laterOn(this, queue: str | None, delay: Any, job: Any, data: Any = None) -> Any:
        return this.later(delay, job, data, queue)

    def bulk(this, jobs: list[Any], data: Any = None, queue: str | None = None) -> None:
        for job in jobs:
            this.push(job, data, queue)

    # Async: the payload is built as above; only handing it to the queue is awaited. A connection
    # without an async client (database, SQS, your own) pushes on a worker thread.

    async def _pushAsync(this, job: Any, data: Any = None, queue: str | None = None) -> Any:
        payload = createPayload(job, this.queueName(queue))
        return await this._pushRawAsync(json.dumps(payload), this.queueName(queue), {"job": job})

    async def _pushOnAsync(this, queue: str | None, job: Any, data: Any = None) -> Any:
        return await this._pushAsync(job, data, queue)

    async def _laterAsync(this, delay: Any, job: Any, data: Any = None, queue: str | None = None) -> Any:
        payload = createPayload(job, this.queueName(queue))
        return await this._laterRawAsync(_delaySeconds(delay), json.dumps(payload), this.queueName(queue), {"job": job})

    async def _laterOnAsync(this, queue: str | None, delay: Any, job: Any, data: Any = None) -> Any:
        return await this._laterAsync(delay, job, data, queue)

    async def _bulkAsync(this, jobs: list[Any], data: Any = None, queue: str | None = None) -> None:
        for job in jobs:
            await this._pushAsync(job, data, queue)

    async def _pushRawAsync(this, payload: str, queue: str, options: dict[str, Any] | None = None) -> Any:
        return await runSync(this.pushRaw, payload, queue, options)

    async def _laterRawAsync(this, delaySeconds: int, payload: str, queue: str, options: dict[str, Any] | None = None) -> Any:
        return await runSync(this.laterRaw, delaySeconds, payload, queue, options)

    def pushRaw(this, payload: str, queue: str, options: dict[str, Any] | None = None) -> Any:
        raise NotImplementedError

    def laterRaw(this, delaySeconds: int, payload: str, queue: str, options: dict[str, Any] | None = None) -> Any:
        raise NotImplementedError

    def pop(this, queue: str | None = None) -> QueuedJob | None:
        raise NotImplementedError

    def size(this, queue: str | None = None) -> int:
        raise NotImplementedError

    def clear(this, queue: str | None = None) -> int:
        raise NotImplementedError

    def deleteReserved(this, queue: str, job: QueuedJob) -> None:
        raise NotImplementedError

    def release(this, queue: str, job: QueuedJob, delaySeconds: int) -> None:
        raise NotImplementedError


@awaitable
class SyncQueue(QueueConnection):
    """Runs the job right away, in this process. A failure is recorded and raised again."""

    def push(this, job: Any, data: Any = None, queue: str | None = None) -> Any:
        payload = createPayload(job, this.queueName(queue))
        queued = QueuedJob(this, this.queueName(queue), json.dumps(payload), None, 1)
        queued.instance = job if isinstance(job, Queueable) else None
        if queued.instance is not None and isinstance(queued.instance, InteractsWithQueue):
            queued.instance.setJob(queued)
        return this._runNow(queued)

    async def _pushAsync(this, job: Any, data: Any = None, queue: str | None = None) -> Any:
        """The job runs now, as with push(), on a worker thread (where an async handle() can run too)."""
        return await runSync(this.push, job, data, queue)

    async def _laterAsync(this, delay: Any, job: Any, data: Any = None, queue: str | None = None) -> Any:
        return await this._pushAsync(job, data, queue)

    def _runNow(this, queued: QueuedJob) -> int:
        """A job that raises here has failed: there is no later attempt on the sync connection."""
        try:
            Queue.manager.worker().runJob(queued, WorkerOptions(maxTries=1), raise_=True)
        except BaseException as error:  # noqa: BLE001
            if not queued.hasFailed():
                queued.fail(error)
            raise
        return 0

    def later(this, delay: Any, job: Any, data: Any = None, queue: str | None = None) -> Any:
        return this.push(job, data, queue)

    def pushRaw(this, payload: str, queue: str, options: dict[str, Any] | None = None) -> Any:
        return this._runNow(QueuedJob(this, queue, payload, None, 1))

    def laterRaw(this, delaySeconds: int, payload: str, queue: str, options: dict[str, Any] | None = None) -> Any:
        return this.pushRaw(payload, queue, options)

    def pop(this, queue: str | None = None) -> QueuedJob | None:
        return None

    def size(this, queue: str | None = None) -> int:
        return 0

    def clear(this, queue: str | None = None) -> int:
        return 0

    def deleteReserved(this, queue: str, job: QueuedJob) -> None:
        pass

    def release(this, queue: str, job: QueuedJob, delaySeconds: int) -> None:
        pass


class NullQueue(QueueConnection):
    def pushRaw(this, payload: str, queue: str, options: dict[str, Any] | None = None) -> Any:
        return None

    def laterRaw(this, delaySeconds: int, payload: str, queue: str, options: dict[str, Any] | None = None) -> Any:
        return None

    def pop(this, queue: str | None = None) -> QueuedJob | None:
        return None

    def size(this, queue: str | None = None) -> int:
        return 0

    def clear(this, queue: str | None = None) -> int:
        return 0

    def deleteReserved(this, queue: str, job: QueuedJob) -> None:
        pass

    def release(this, queue: str, job: QueuedJob, delaySeconds: int) -> None:
        pass


class DatabaseQueue(QueueConnection):
    """The `jobs` table (venom queue:table). Reserving happens inside a transaction with a row lock."""

    def __init__(this, config: dict[str, Any], name: str, connectionResolver: Callable[[str | None], Any]) -> None:
        super().__init__(config, name)
        this.table = str(config.get("table") or "jobs")
        this.databaseConnection = config.get("connection")
        this.retryAfter = int(config.get("retry_after") or 90)
        this._resolve = connectionResolver

    def database(this) -> Any:
        return this._resolve(this.databaseConnection)

    def _query(this) -> Any:
        return this.database().table(this.table)

    def pushRaw(this, payload: str, queue: str, options: dict[str, Any] | None = None) -> Any:
        return this._insert(payload, queue, 0)

    def laterRaw(this, delaySeconds: int, payload: str, queue: str, options: dict[str, Any] | None = None) -> Any:
        return this._insert(payload, queue, delaySeconds)

    def _insert(this, payload: str, queue: str, delaySeconds: int, attempts: int = 0) -> Any:
        now = _now()
        return this._query().insertGetId({
            "queue": queue, "payload": payload, "attempts": attempts, "reserved_at": None,
            "available_at": now + delaySeconds, "created_at": now,
        })

    def size(this, queue: str | None = None) -> int:
        return int(this._query().where("queue", this.queueName(queue)).count())

    def clear(this, queue: str | None = None) -> int:
        return int(this._query().where("queue", this.queueName(queue)).delete())

    def pop(this, queue: str | None = None) -> QueuedJob | None:
        name = this.queueName(queue)
        database = this.database()

        def reserve(*_ignored: Any) -> QueuedJob | None:
            now = _now()
            candidates = (database.table(this.table).where("queue", name).lockForUpdate()
                          .orderBy("id").get())
            row = None
            for candidate in candidates:
                reservedAt = candidate.get("reserved_at")
                if reservedAt is None and int(candidate["available_at"]) <= now:
                    row = candidate
                    break
                if reservedAt is not None and int(reservedAt) + this.retryAfter <= now:
                    row = candidate
                    break
            if row is None:
                return None
            attempts = int(row["attempts"]) + 1
            database.table(this.table).where("id", row["id"]).update({"reserved_at": now, "attempts": attempts})
            return QueuedJob(this, name, row["payload"], row["id"], attempts)

        return database.transaction(reserve)

    def deleteReserved(this, queue: str, job: QueuedJob) -> None:
        this._query().where("id", job.getJobId()).delete()

    def release(this, queue: str, job: QueuedJob, delaySeconds: int) -> None:
        this._query().where("id", job.getJobId()).delete()
        this._insert(job.getRawBody(), queue, delaySeconds, job.attempts())

    def deleteAndRelease(this, queue: str, job: QueuedJob, delaySeconds: int) -> None:
        this.release(queue, job, delaySeconds)


@awaitable
class RedisQueue(QueueConnection):
    """Lists for ready jobs, sorted sets for delayed and reserved ones, as Laravel lays them out."""

    def __init__(this, config: dict[str, Any], name: str, client: Any = None) -> None:
        super().__init__(config, name)
        if client is None:
            from venom.support.redis import redisConnection

            client = redisConnection(config.get("connection"))
        this.client = client
        this.retryAfter = int(config.get("retry_after") or 90)
        this.blockFor = config.get("block_for")

    def key(this, queue: str | None) -> str:
        return f"queues:{this.queueName(queue)}"

    def pushRaw(this, payload: str, queue: str, options: dict[str, Any] | None = None) -> Any:
        this.client.command(*this._pushCommand(payload, queue))
        return json.loads(payload).get("uuid")

    def laterRaw(this, delaySeconds: int, payload: str, queue: str, options: dict[str, Any] | None = None) -> Any:
        this.client.command(*this._laterCommand(delaySeconds, payload, queue))
        return json.loads(payload).get("uuid")

    def _pushCommand(this, payload: str, queue: str) -> list[Any]:
        return ["RPUSH", this.key(queue), payload]

    def _laterCommand(this, delaySeconds: int, payload: str, queue: str) -> list[Any]:
        return ["ZADD", this.key(queue) + ":delayed", _now() + delaySeconds, payload]

    def _asyncRedis(this) -> Any:
        makeAsync = getattr(this.client, "asyncClient", None)
        return makeAsync() if makeAsync is not None else None

    async def _pushRawAsync(this, payload: str, queue: str, options: dict[str, Any] | None = None) -> Any:
        redis = this._asyncRedis()
        if redis is None:
            return await super()._pushRawAsync(payload, queue, options)
        await redis.command(*this._pushCommand(payload, queue))
        return json.loads(payload).get("uuid")

    async def _laterRawAsync(this, delaySeconds: int, payload: str, queue: str, options: dict[str, Any] | None = None) -> Any:
        redis = this._asyncRedis()
        if redis is None:
            return await super()._laterRawAsync(delaySeconds, payload, queue, options)
        await redis.command(*this._laterCommand(delaySeconds, payload, queue))
        return json.loads(payload).get("uuid")

    def size(this, queue: str | None = None) -> int:
        key = this.key(queue)
        return sum(int(this.client.command(command, target) or 0) for command, target in
                   (("LLEN", key), ("ZCARD", key + ":delayed"), ("ZCARD", key + ":reserved")))

    def clear(this, queue: str | None = None) -> int:
        key = this.key(queue)
        total = this.size(queue)
        this.client.command("DEL", key, key + ":delayed", key + ":reserved", key + ":notify")
        return total

    async def _sizeAsync(this, queue: str | None = None) -> int:
        redis = this._asyncRedis()
        if redis is None:
            return await runSync(this.size, queue)
        key = this.key(queue)
        total = 0
        for command, target in (("LLEN", key), ("ZCARD", key + ":delayed"), ("ZCARD", key + ":reserved")):
            total += int(await redis.command(command, target) or 0)
        return total

    async def _clearAsync(this, queue: str | None = None) -> int:
        redis = this._asyncRedis()
        if redis is None:
            return await runSync(this.clear, queue)
        key = this.key(queue)
        total = await this._sizeAsync(queue)
        await redis.command("DEL", key, key + ":delayed", key + ":reserved", key + ":notify")
        return total

    def _migrate(this, source: str, target: str) -> None:
        due = this.client.command("ZRANGEBYSCORE", source, "-inf", _now())
        for payload in due or []:
            this.client.command("ZREM", source, payload)
            this.client.command("RPUSH", target, payload)

    def pop(this, queue: str | None = None) -> QueuedJob | None:
        key = this.key(queue)
        this._migrate(key + ":delayed", key)
        this._migrate(key + ":reserved", key)
        raw = this.client.command("LPOP", key)
        if raw is None:
            return None
        payload = json.loads(raw)
        payload["attempts"] = int(payload.get("attempts", 0)) + 1
        reserved = json.dumps(payload)
        this.client.command("ZADD", key + ":reserved", _now() + this.retryAfter, reserved)
        return QueuedJob(this, this.queueName(queue), reserved, payload.get("uuid"), payload["attempts"])

    def deleteReserved(this, queue: str, job: QueuedJob) -> None:
        this.client.command("ZREM", this.key(queue) + ":reserved", job.getRawBody())

    def release(this, queue: str, job: QueuedJob, delaySeconds: int) -> None:
        key = this.key(queue)
        this.client.command("ZREM", key + ":reserved", job.getRawBody())
        this.client.command("ZADD", key + ":delayed", _now() + delaySeconds, job.getRawBody())


# Failed jobs ---------------------------------------------------------------------------------------------


class FailedJobProvider:
    def log(this, connection: str, queue: str, payload: str, exception: BaseException) -> Any:
        raise NotImplementedError

    def all(this) -> list[dict[str, Any]]:
        return []

    def find(this, id: Any) -> dict[str, Any] | None:
        return None

    def forget(this, id: Any) -> bool:
        return False

    def flush(this, hours: int | None = None) -> None:
        pass

    def ids(this, queue: str | None = None) -> list[Any]:
        return [row["id"] for row in this.all() if queue is None or row.get("queue") == queue]


class NullFailedJobProvider(FailedJobProvider):
    def log(this, connection: str, queue: str, payload: str, exception: BaseException) -> Any:
        return None


class MemoryFailedJobProvider(FailedJobProvider):
    def __init__(this) -> None:
        this.rows: list[dict[str, Any]] = []

    def log(this, connection: str, queue: str, payload: str, exception: BaseException) -> Any:
        row = {"id": len(this.rows) + 1, "uuid": json.loads(payload).get("uuid"), "connection": connection, "queue": queue,
               "payload": payload, "exception": "".join(traceback.format_exception(exception)), "failed_at": _stamp()}
        this.rows.append(row)
        return row["id"]

    def all(this) -> list[dict[str, Any]]:
        return list(this.rows)

    def find(this, id: Any) -> dict[str, Any] | None:
        return next((row for row in this.rows if str(row["id"]) == str(id) or row["uuid"] == id), None)

    def forget(this, id: Any) -> bool:
        before = len(this.rows)
        this.rows = [row for row in this.rows if not (str(row["id"]) == str(id) or row["uuid"] == id)]
        return len(this.rows) < before

    def flush(this, hours: int | None = None) -> None:
        if hours is None:
            this.rows = []
            return
        cutoff = _stamp(hours)
        this.rows = [row for row in this.rows if row["failed_at"] > cutoff]


class DatabaseFailedJobProvider(FailedJobProvider):
    """The failed_jobs table (venom queue:failed-table)."""

    def __init__(this, config: dict[str, Any], connectionResolver: Callable[[str | None], Any]) -> None:
        this.table = str(config.get("table") or "failed_jobs")
        this.connectionName = config.get("database")
        this._resolve = connectionResolver

    def _query(this) -> Any:
        return this._resolve(this.connectionName).table(this.table)

    def log(this, connection: str, queue: str, payload: str, exception: BaseException) -> Any:
        return this._query().insertGetId({
            "uuid": json.loads(payload).get("uuid"), "connection": connection, "queue": queue, "payload": payload,
            "exception": "".join(traceback.format_exception(exception)),
            "failed_at": _stamp(),
        })

    def all(this) -> list[dict[str, Any]]:
        return [dict(row) for row in this._query().orderByDesc("id").get()]

    def find(this, id: Any) -> dict[str, Any] | None:
        row = this._query().where("id", id).orWhere("uuid", str(id)).first()
        return dict(row) if row else None

    def forget(this, id: Any) -> bool:
        return this._query().where("id", id).orWhere("uuid", str(id)).delete() > 0

    def flush(this, hours: int | None = None) -> None:
        query = this._query()
        if hours is not None:
            cutoff = _stamp(hours)
            query = query.where("failed_at", "<=", cutoff)
        query.delete()


# The worker ----------------------------------------------------------------------------------------------


class WorkerOptions:
    def __init__(this, maxTries: int = 1, backoff: Any = 0, timeout: int = 60, sleep: float = 3, maxJobs: int = 0,
                 maxTime: int = 0, stopWhenEmpty: bool = False, force: bool = False, rest: float = 0) -> None:
        this.maxTries = maxTries
        this.backoff = backoff
        this.timeout = timeout
        this.sleep = sleep
        this.maxJobs = maxJobs
        this.maxTime = maxTime
        this.stopWhenEmpty = stopWhenEmpty
        this.force = force
        this.rest = rest


class MaxAttemptsExceededException(RuntimeError):
    pass


class TimeoutExceededException(RuntimeError):
    pass


class Worker:
    """queue:work: pops a job, runs it, deals with retries, backoff, failure and the chain."""

    def __init__(this, manager: "QueueManager") -> None:
        this.manager = manager
        this.shouldQuit = False
        this.paused = False
        this.jobsProcessed = 0

    def daemon(this, connectionName: str | None, queues: str | None, options: WorkerOptions, output: Callable[[str], None] | None = None) -> int:
        startedAt = time.time()
        restartSignature = this._restartSignature()
        this.jobsProcessed = 0
        while True:
            if this.paused:
                time.sleep(options.sleep)
                continue
            if not options.force and isDownForMaintenance():
                # While the app is down for maintenance the worker waits, unless started with --force
                if options.stopWhenEmpty or this.shouldQuit:
                    return 0
                time.sleep(options.sleep)
                if (options.maxTime and time.time() - startedAt >= options.maxTime) or restartSignature != this._restartSignature():
                    return 0
                continue
            job = this.getNextJob(this.manager.connection(connectionName), queues)
            if job is not None:
                this.runJob(job, options, output=output)
                this.jobsProcessed += 1
                if options.rest:
                    time.sleep(options.rest)
            elif options.stopWhenEmpty:
                return 0
            else:
                time.sleep(options.sleep)
            if this.shouldQuit:
                return 0
            if options.maxJobs and this.jobsProcessed >= options.maxJobs:
                return 0
            if options.maxTime and time.time() - startedAt >= options.maxTime:
                return 0
            if restartSignature != this._restartSignature():
                return 0

    def runNextJob(this, connectionName: str | None, queues: str | None, options: WorkerOptions, output: Callable[[str], None] | None = None) -> bool:
        if not options.force and isDownForMaintenance():
            return False
        job = this.getNextJob(this.manager.connection(connectionName), queues)
        if job is None:
            return False
        this.runJob(job, options, output=output)
        return True

    def getNextJob(this, connection: QueueConnection, queues: str | None) -> QueuedJob | None:
        names = [name.strip() for name in (queues or "").split(",") if name.strip()] or [None]
        for name in names:
            job = connection.pop(name)
            if job is not None:
                return job
        return None

    def _restartSignature(this) -> Any:
        try:
            from venom.cache import Cache

            return Cache.get("illuminate:queue:restart")
        except Exception:  # noqa: BLE001
            return None

    def runJob(this, job: QueuedJob, options: WorkerOptions, raise_: bool = False, output: Callable[[str], None] | None = None) -> None:
        startedAt = time.time()
        name = job.resolveName()
        if output:
            output(f"{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {name} .......... RUNNING")
        try:
            this.process(job, options)
        except BaseException as error:  # noqa: BLE001
            if output:
                output(f"{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {name} .......... FAIL  {type(error).__name__}: {error}")
            if raise_:
                raise
            return
        if output:
            state = "FAIL" if job.hasFailed() else ("RELEASED" if job.isReleased() else "DONE")
            output(f"{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {name} .......... {int((time.time() - startedAt) * 1000)}ms {state}")

    def process(this, job: QueuedJob, options: WorkerOptions) -> None:
        try:
            this._markJobAsFailedIfAlreadyExceedsMaxAttempts(job, options)
            if job.hasFailed():
                return
            this.manager.fireProcessing(job)
            try:
                instance = job.resolve()
            except Exception as error:  # noqa: BLE001
                if not isMissingModel(error) and not isinstance(error, InvalidPayload):
                    raise
                this._finishUnloadable(job, error)
                return
            if isinstance(instance, ShouldBeUniqueUntilProcessing):
                this._releaseUniqueLock(instance)
            try:
                timeout = this._timeoutFor(job, options)
                _runWithTimeout(lambda: this._runThroughMiddleware(instance, job, options), timeout, job.resolveName())
            finally:
                if isinstance(instance, ShouldBeUnique) and not isinstance(instance, ShouldBeUniqueUntilProcessing):
                    this._releaseUniqueLock(instance)
            if not job.isDeletedOrReleased() and not job.hasFailed():
                job.delete()
            this.manager.fireProcessed(job)
            if not job.hasFailed() and not job.isReleased():
                from venom.queue.batching import recordJobSucceeded

                this._forgetExceptionCount(job)
                recordJobSucceeded(instance, job.uuid())
                this._dispatchNextJobInChain(instance)
        except BaseException as error:  # noqa: BLE001
            this.handleJobException(job, options, error)
            raise

    def _finishUnloadable(this, job: QueuedJob, error: Exception) -> None:
        """A job whose model is gone will not work on a later attempt either: it fails now, or is
        dropped quietly when it says `deleteWhenMissingModels = True`."""
        payload = job.payload()
        if payload.get("uniqueLock"):
            from venom.cache import Cache

            Cache.lock(payload["uniqueLock"], 1).forceRelease()
        if isMissingModel(error) and payload.get("deleteWhenMissingModels"):
            from venom.queue.batching import recordJobSucceeded

            job.delete()
            recordJobSucceeded(UnloadableJob(payload), job.uuid())
            this.manager.fireProcessed(job)
            return
        job.fail(error)

    def _timeoutFor(this, job: QueuedJob, options: WorkerOptions) -> int:
        """The job's own timeout, else the worker's. The sync connection runs inside a request, so it has none."""
        if isinstance(job.connection, SyncQueue):
            return 0
        own = job.timeout()
        return int(own if own is not None else (options.timeout or 0))

    def _runThroughMiddleware(this, instance: Any, job: QueuedJob, options: WorkerOptions) -> None:
        middleware = list(instance.middleware()) if hasattr(instance, "middleware") else []
        if not middleware:
            job.fire()
            return

        def pipeline(index: int) -> Any:
            if index >= len(middleware):
                return job.fire()
            return middleware[index].handle(instance, lambda _job=None, index=index: pipeline(index + 1))

        pipeline(0)

    def _releaseUniqueLock(this, instance: Any) -> None:
        """The lock was taken when the job was dispatched, so another dispatch of it may go ahead now."""
        from venom.cache import Cache

        Cache.lock(uniqueLockKey(instance), 1).forceRelease()

    def _dispatchNextJobInChain(this, instance: Any) -> None:
        chained = getattr(instance, "chained", None)
        if not chained:
            return
        nextJob = unserializeJob(chained[0])
        nextJob.chained = list(chained[1:])
        nextJob.chainConnection = getattr(instance, "chainConnection", None)
        nextJob.chainQueue = getattr(instance, "chainQueue", None)
        if nextJob.connection is None:
            nextJob.connection = nextJob.chainConnection
        if nextJob.queue is None:
            nextJob.queue = nextJob.chainQueue
        if "chainCatchCallbacks" in instance.__dict__:
            nextJob.__dict__["chainCatchCallbacks"] = instance.__dict__["chainCatchCallbacks"]
        Bus.dispatcher.dispatch(nextJob)

    def _markJobAsFailedIfAlreadyExceedsMaxAttempts(this, job: QueuedJob, options: WorkerOptions) -> None:
        maxTries = job.maxTries() if job.maxTries() is not None else options.maxTries
        retryUntil = job.retryUntil()
        if retryUntil and _now() <= int(retryUntil):
            return
        if retryUntil and _now() > int(retryUntil):
            this._failJob(job, MaxAttemptsExceededException(f"{job.resolveName()} has been attempted too many times or run too long. The job may have previously timed out."))
            return
        if maxTries and maxTries > 0 and job.attempts() > maxTries:
            this._failJob(job, MaxAttemptsExceededException(f"{job.resolveName()} has been attempted too many times."))

    def handleJobException(this, job: QueuedJob, options: WorkerOptions, error: BaseException) -> None:
        try:
            if not job.hasFailed() and isinstance(error, TimeoutExceededException) and job.payload().get("failOnTimeout"):
                this._failJob(job, error)
            if not job.hasFailed():
                this._markJobAsFailedIfWillExceedMaxExceptions(job, error)
            if not job.hasFailed():
                this._markJobAsFailedIfWillExceedMaxAttempts(job, options, error)
            this.manager.fireExceptionOccurred(job, error)
        finally:
            if not job.isDeleted() and not job.isReleased() and not job.hasFailed():
                job.release(this._calculateBackoff(job, options))

    def _markJobAsFailedIfWillExceedMaxExceptions(this, job: QueuedJob, error: BaseException) -> None:
        """maxExceptions counts the attempts that raised, so a job may be released many times (tries)
        but fail after a few real errors. The count lives in the cache, keyed by the job's uuid."""
        maxExceptions = job.maxExceptions()
        uuid = job.uuid()
        if not maxExceptions or not uuid:
            return
        try:
            from venom.cache import Cache

            key = f"job-exceptions:{uuid}"
            if not Cache.get(key):
                Cache.put(key, 0, 86400)
            count = int(Cache.increment(key))
        except Exception:  # noqa: BLE001  (no cache, no count: tries still applies)
            return
        if count >= int(maxExceptions):
            this._forgetExceptionCount(job)
            this._failJob(job, error)

    def _forgetExceptionCount(this, job: QueuedJob) -> None:
        if not job.maxExceptions() or not job.uuid():
            return
        try:
            from venom.cache import Cache

            Cache.forget(f"job-exceptions:{job.uuid()}")
        except Exception:  # noqa: BLE001
            pass

    def _markJobAsFailedIfWillExceedMaxAttempts(this, job: QueuedJob, options: WorkerOptions, error: BaseException) -> None:
        maxTries = job.maxTries() if job.maxTries() is not None else options.maxTries
        retryUntil = job.retryUntil()
        if retryUntil and _now() <= int(retryUntil):
            return
        if (retryUntil and _now() > int(retryUntil)) or (maxTries and maxTries > 0 and job.attempts() >= maxTries):
            this._failJob(job, error)

    def _failJob(this, job: QueuedJob, error: BaseException) -> None:
        job.fail(error)
        instance = job.instance
        callbacks = instance.__dict__.get("chainCatchCallbacks", []) if instance is not None else []
        for callback in callbacks:
            callback(error)

    def _calculateBackoff(this, job: QueuedJob, options: WorkerOptions) -> int:
        backoff = job.backoff()
        if backoff is None and job.instance is not None and hasattr(job.instance, "backoff") and callable(getattr(job.instance, "backoff", None)):
            backoff = job.instance.backoff()
        if backoff is None:
            backoff = options.backoff
        if isinstance(backoff, (list, tuple)):
            return int(backoff[min(job.attempts() - 1, len(backoff) - 1)]) if backoff else 0
        if isinstance(backoff, str):
            parts = [part for part in backoff.split(",") if part.strip()]
            return int(parts[min(job.attempts() - 1, len(parts) - 1)]) if parts else 0
        return int(backoff or 0)


def isDownForMaintenance() -> bool:
    """Is the app in maintenance mode (venom down)? The file storage/framework/down says so."""
    try:
        from venom.foundation.application import Application

        application = Application.current()
    except Exception:  # noqa: BLE001  (no application yet: nothing is down)
        return False
    check = getattr(application, "isDownForMaintenance", None)
    if callable(check):
        return bool(check())
    return application.storagePath("framework", "down").exists()


def _runWithTimeout(callback: Callable[[], Any], seconds: int, name: str) -> Any:
    """Run the job, and if it is still running after `seconds`, raise TimeoutExceededException inside
    it. Python cannot kill a thread, so the exception is delivered to the job's own thread, the way a
    signal would interrupt it. Code blocked inside a C call notices when that call returns."""
    if not seconds or seconds <= 0:
        return callback()
    target = threading.get_ident()
    state = {"running": True}
    guard = threading.Lock()

    def expire() -> None:
        with guard:
            if not state["running"]:
                return
            ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(target), ctypes.py_object(TimeoutExceededException))

    timer = threading.Timer(seconds, expire)
    timer.daemon = True
    timer.start()
    try:
        return callback()
    except TimeoutExceededException:
        raise TimeoutExceededException(f"{name} has timed out.") from None
    finally:
        with guard:
            state["running"] = False
        timer.cancel()


class QueueBusy:
    """Fired by queue:monitor when a queue holds more jobs than --max."""

    def __init__(this, connection: str, queue: str, size: int) -> None:
        this.connection = connection
        this.queue = queue
        this.size = size


def uniqueLockKey(job: Any) -> str:
    uniqueId = job.uniqueId() if hasattr(job, "uniqueId") else ""
    if not uniqueId and hasattr(job, "uniqueId_"):
        uniqueId = str(job.uniqueId_)
    return f"laravel_unique_job:{_classPath(job)}:{uniqueId}"


# The command bus -----------------------------------------------------------------------------------------


async def _connectionCall(connection: Any, method: str, *args: Any) -> Any:
    """connection._<method>Async(*args), or for a connection of your own without it, the sync method on a worker thread."""
    asyncMethod = getattr(connection, "_" + method + "Async", None)
    if asyncMethod is not None:
        return await asyncMethod(*args)
    plain = getattr(connection, method)
    if isAsync(plain):                        # one of your own written as `async def`
        return await plain(*args)
    return await runSync(plain, *args)


@awaitable
class BusDispatcher:
    """Bus.dispatch(job): sync or onto the queue, after the transaction commits when asked."""

    def __init__(this, manager: "QueueManager") -> None:
        this.manager = manager
        this._fake: "BusFake | None" = None
        this.afterResponseJobs: list[Any] = []
        this.pipes: list[Callable] = []

    def dispatch(this, job: Any) -> Any:
        if this._fake is not None and this._fake.shouldFake(job):
            return this._fake.recordDispatched(job)
        if job.__dict__.pop("_afterResponse", False):
            return this.dispatchAfterResponse(job)
        if isinstance(job, ShouldBeUnique) and not this._acquireUniqueLock(job):
            return None
        if isinstance(job, ShouldQueue) or isinstance(job, Queueable):
            return this.dispatchToQueue(job)
        return this.dispatchNow(job)

    async def _dispatchAsync(this, job: Any) -> Any:
        """dispatch() for async code: the same rules (fakes, after response, unique, queue or now),
        and nothing blocks the event loop."""
        if this._fake is not None and this._fake.shouldFake(job):
            return this._fake.recordDispatched(job)
        if job.__dict__.pop("_afterResponse", False):
            return this.dispatchAfterResponse(job)
        if isinstance(job, ShouldBeUnique) and not await this._uniqueLock(job)._getAsync():
            return None
        if isinstance(job, ShouldQueue) or isinstance(job, Queueable):
            return await this._dispatchToQueueAsync(job)
        return await runSync(this.dispatchNow, job)

    def dispatchSync(this, job: Any) -> Any:
        if this._fake is not None and this._fake.shouldFake(job):
            return this._fake.recordDispatchedSync(job)
        return this.dispatchNow(job)

    async def _dispatchSyncAsync(this, job: Any) -> Any:
        if this._fake is not None and this._fake.shouldFake(job):
            return this._fake.recordDispatchedSync(job)
        return await this._dispatchNowAsync(job)

    def _acquireUniqueLock(this, job: Any) -> bool:
        return bool(this._uniqueLock(job).get())

    def _uniqueLock(this, job: Any) -> Any:
        from venom.cache import Cache

        return Cache.lock(uniqueLockKey(job), int(getattr(job, "uniqueFor", 3600) or 3600))

    def dispatchNow(this, job: Any) -> Any:
        connection = SyncQueue({"driver": "sync"}, "sync")
        connection.push(job)
        return None

    async def _dispatchNowAsync(this, job: Any) -> Any:
        connection = SyncQueue({"driver": "sync"}, "sync")
        await connection._pushAsync(job)
        return None

    def dispatchToQueue(this, job: Any) -> Any:
        placement = this._placement(job)
        if placement is None:
            return None
        connection, queue, delay = placement
        if delay:
            return connection.later(delay, job, None, queue)
        return connection.push(job, None, queue)

    async def _dispatchToQueueAsync(this, job: Any) -> Any:
        placement = this._placement(job)
        if placement is None:
            return None
        connection, queue, delay = placement
        if delay:
            return await _connectionCall(connection, "later", delay, job, None, queue)
        return await _connectionCall(connection, "push", job, None, queue)

    def _placement(this, job: Any) -> tuple[Any, str | None, Any] | None:
        """The connection, queue and delay a job goes onto, or None when it waits for the transaction to commit."""
        connection = this.manager.connection(getattr(job, "connection", None))
        queue = getattr(job, "queue", None)
        delay = job.delayValue() if hasattr(job, "delayValue") else getattr(job, "delay", None)
        afterCommit = job.afterCommitValue() if hasattr(job, "afterCommitValue") else False
        if afterCommit or this.manager.afterCommitByDefault(getattr(job, "connection", None)):
            pending = this.manager.pendingAfterCommit(getattr(job, "connection", None))
            if pending is not None:
                pending.append((connection, job, queue, delay))
                return None
        return connection, queue, delay

    def dispatchAfterResponse(this, job: Any) -> Any:
        if this._fake is not None and this._fake.shouldFake(job):
            return this._fake.recordDispatchedAfterResponse(job)
        this.afterResponseJobs.append(job)
        return None

    def runAfterResponseJobs(this) -> None:
        jobs, this.afterResponseJobs = this.afterResponseJobs, []
        for job in jobs:
            try:
                this.dispatchNow(job)
            except Exception:  # noqa: BLE001
                from venom.log import Log

                Log.error(f"After-response job {_classPath(job)} failed", {"exception": traceback.format_exc()})

    def chain(this, jobs: list[Any]) -> PendingChain:
        first, *rest = jobs
        return PendingChain(first, rest)

    def batch(this, jobs: list[Any]) -> Any:
        from venom.queue.batching import PendingBatch

        return PendingBatch(jobs if isinstance(jobs, list) else [jobs])

    def findBatch(this, batchId: str) -> Any:
        from venom.queue.batching import batchRepository

        return batchRepository().find(batchId)

    async def _findBatchAsync(this, batchId: str) -> Any:
        return await runSync(this.findBatch, batchId)

    def hasCommandHandler(this, job: Any) -> bool:
        return hasattr(job, "handle")


class BusFake:
    def __init__(this, dispatcher: BusDispatcher, only: list[Any] | None = None) -> None:
        this.dispatcher = dispatcher
        this.only = only or []
        this.dispatchedJobs: list[Any] = []
        this.syncJobs: list[Any] = []
        this.afterResponseJobs: list[Any] = []
        this.batches: list[Any] = []

    def shouldFake(this, job: Any) -> bool:
        return not this.only or any(_matches(job, wanted) for wanted in this.only)

    def recordDispatched(this, job: Any) -> None:
        this.dispatchedJobs.append(job)

    def recordDispatchedSync(this, job: Any) -> None:
        this.syncJobs.append(job)

    def recordDispatchedAfterResponse(this, job: Any) -> None:
        this.afterResponseJobs.append(job)

    def dispatched(this, job: Any, callback: Callable[[Any], bool] | None = None) -> list[Any]:
        return [item for item in this.dispatchedJobs if _matches(item, job) and (callback is None or callback(item))]

    def dispatchedSync(this, job: Any, callback: Callable[[Any], bool] | None = None) -> list[Any]:
        return [item for item in this.syncJobs if _matches(item, job) and (callback is None or callback(item))]

    def dispatchedAfterResponse(this, job: Any, callback: Callable[[Any], bool] | None = None) -> list[Any]:
        return [item for item in this.afterResponseJobs if _matches(item, job) and (callback is None or callback(item))]

    def assertDispatched(this, job: Any, callback: Any = None) -> None:
        if isinstance(callback, int):
            return this.assertDispatchedTimes(job, callback)
        assert this.dispatched(job, callback), f"The expected [{_wantedName(job)}] job was not dispatched."

    def assertDispatchedTimes(this, job: Any, times: int = 1) -> None:
        count = len(this.dispatched(job))
        assert count == times, f"The expected [{_wantedName(job)}] job was dispatched {count} times instead of {times} times."

    def assertNotDispatched(this, job: Any, callback: Callable[[Any], bool] | None = None) -> None:
        assert not this.dispatched(job, callback), f"The unexpected [{_wantedName(job)}] job was dispatched."

    def assertNothingDispatched(this) -> None:
        assert not this.dispatchedJobs, f"Jobs were dispatched unexpectedly: {[_classPath(job) for job in this.dispatchedJobs]}"

    def assertDispatchedSync(this, job: Any, callback: Any = None) -> None:
        if isinstance(callback, int):
            count = len(this.dispatchedSync(job))
            assert count == callback, f"The expected [{_wantedName(job)}] job was synchronously dispatched {count} times instead of {callback} times."
            return
        assert this.dispatchedSync(job, callback), f"The expected [{_wantedName(job)}] job was not dispatched synchronously."

    def assertNotDispatchedSync(this, job: Any, callback: Callable[[Any], bool] | None = None) -> None:
        assert not this.dispatchedSync(job, callback), f"The unexpected [{_wantedName(job)}] job was dispatched synchronously."

    def assertDispatchedAfterResponse(this, job: Any, callback: Any = None) -> None:
        if isinstance(callback, int):
            count = len(this.dispatchedAfterResponse(job))
            assert count == callback, f"The expected [{_wantedName(job)}] job was dispatched after response {count} times instead of {callback} times."
            return
        assert this.dispatchedAfterResponse(job, callback), f"The expected [{_wantedName(job)}] job was not dispatched after sending the response."

    def assertNotDispatchedAfterResponse(this, job: Any, callback: Callable[[Any], bool] | None = None) -> None:
        assert not this.dispatchedAfterResponse(job, callback), f"The unexpected [{_wantedName(job)}] job was dispatched after sending the response."

    def recordBatch(this, pending: Any) -> Any:
        """Bus.fake() keeps a dispatched batch instead of running it, for assertBatched."""
        from venom.queue.batching import MemoryBatchRepository

        this.batches.append(pending)
        return MemoryBatchRepository().store(pending.batchName, len(pending.jobs), dict(pending.options))

    def assertBatched(this, callback: Callable[[Any], bool] | None = None) -> None:
        """A batch was dispatched; the callback receives the PendingBatch (its jobs, name, options)."""
        found = [pending for pending in this.batches if callback is None or callback(pending)]
        assert found, "The expected batch was not dispatched."

    def assertBatchCount(this, count: int) -> None:
        assert len(this.batches) == count, f"{len(this.batches)} batches were dispatched instead of {count}."

    def assertNothingBatched(this) -> None:
        assert not this.batches, f"{len(this.batches)} batches were dispatched unexpectedly."

    def assertChained(this, expected: list[Any]) -> None:
        head, *rest = expected
        for item in this.dispatched(head):
            chained = [unserializeJob(serialized) for serialized in (item.chained or [])]
            if len(chained) == len(rest) and all(_matches(actual, wanted) for actual, wanted in zip(chained, rest)):
                return
        raise AssertionError(f"The expected chain was not dispatched: {[_wantedName(job) for job in expected]}")

    def assertDispatchedWithoutChain(this, job: Any, callback: Callable[[Any], bool] | None = None) -> None:
        assert any(not item.chained for item in this.dispatched(job, callback)), f"The expected [{_wantedName(job)}] job was not dispatched without a chain."


@awaitable
class BusFacade:
    dispatcher: BusDispatcher

    @classmethod
    def dispatch(cls, job: Any) -> Any:
        return cls.dispatcher.dispatch(job)

    @classmethod
    async def _dispatchAsync(cls, job: Any) -> Any:
        return await cls.dispatcher._dispatchAsync(job)

    @classmethod
    def dispatchSync(cls, job: Any) -> Any:
        return cls.dispatcher.dispatchSync(job)

    @classmethod
    async def _dispatchSyncAsync(cls, job: Any) -> Any:
        return await cls.dispatcher._dispatchSyncAsync(job)

    @classmethod
    def dispatchNow(cls, job: Any) -> Any:
        return cls.dispatcher.dispatchNow(job)

    @classmethod
    async def _dispatchNowAsync(cls, job: Any) -> Any:
        return await cls.dispatcher._dispatchNowAsync(job)

    @classmethod
    async def _dispatchToQueueAsync(cls, job: Any) -> Any:
        return await cls.dispatcher._dispatchToQueueAsync(job)

    @classmethod
    def dispatchToQueue(cls, job: Any) -> Any:
        return cls.dispatcher.dispatchToQueue(job)

    @classmethod
    def dispatchAfterResponse(cls, job: Any) -> Any:
        return cls.dispatcher.dispatchAfterResponse(job)

    @classmethod
    def chain(cls, jobs: list[Any]) -> PendingChain:
        return cls.dispatcher.chain(jobs)

    @classmethod
    def batch(cls, jobs: list[Any]) -> Any:
        return cls.dispatcher.batch(jobs)

    @classmethod
    def findBatch(cls, batchId: str) -> Any:
        return cls.dispatcher.findBatch(batchId)

    @classmethod
    async def _findBatchAsync(cls, batchId: str) -> Any:
        return await cls.dispatcher._findBatchAsync(batchId)

    @classmethod
    def fake(cls, only: list[Any] | None = None) -> BusFake:
        cls.dispatcher._fake = BusFake(cls.dispatcher, only)
        return cls.dispatcher._fake

    @classmethod
    def restore(cls) -> None:
        cls.dispatcher._fake = None

    @classmethod
    def assertBatched(cls, callback: Callable[[Any], bool] | None = None) -> None:
        cls._fakeOrFail().assertBatched(callback)

    @classmethod
    def assertBatchCount(cls, count: int) -> None:
        cls._fakeOrFail().assertBatchCount(count)

    @classmethod
    def assertNothingBatched(cls) -> None:
        cls._fakeOrFail().assertNothingBatched()

    # The assertions, forwarded to the fake so `Bus.assertDispatched(...)` reads as in Laravel
    @classmethod
    def _fakeOrFail(cls) -> BusFake:
        if cls.dispatcher._fake is None:
            raise RuntimeError("Call Bus.fake() before asserting on dispatched jobs.")
        return cls.dispatcher._fake

    @classmethod
    def assertDispatched(cls, job: Any, callback: Any = None) -> None:
        cls._fakeOrFail().assertDispatched(job, callback)

    @classmethod
    def assertDispatchedTimes(cls, job: Any, times: int = 1) -> None:
        cls._fakeOrFail().assertDispatchedTimes(job, times)

    @classmethod
    def assertNotDispatched(cls, job: Any, callback: Callable[[Any], bool] | None = None) -> None:
        cls._fakeOrFail().assertNotDispatched(job, callback)

    @classmethod
    def assertNothingDispatched(cls) -> None:
        cls._fakeOrFail().assertNothingDispatched()

    @classmethod
    def assertDispatchedSync(cls, job: Any, callback: Any = None) -> None:
        cls._fakeOrFail().assertDispatchedSync(job, callback)

    @classmethod
    def assertNotDispatchedSync(cls, job: Any, callback: Callable[[Any], bool] | None = None) -> None:
        cls._fakeOrFail().assertNotDispatchedSync(job, callback)

    @classmethod
    def assertDispatchedAfterResponse(cls, job: Any, callback: Any = None) -> None:
        cls._fakeOrFail().assertDispatchedAfterResponse(job, callback)

    @classmethod
    def assertNotDispatchedAfterResponse(cls, job: Any, callback: Callable[[Any], bool] | None = None) -> None:
        cls._fakeOrFail().assertNotDispatchedAfterResponse(job, callback)

    @classmethod
    def assertChained(cls, expected: list[Any]) -> None:
        cls._fakeOrFail().assertChained(expected)

    @classmethod
    def assertDispatchedWithoutChain(cls, job: Any, callback: Callable[[Any], bool] | None = None) -> None:
        cls._fakeOrFail().assertDispatchedWithoutChain(job, callback)

    @classmethod
    def dispatched(cls, job: Any, callback: Callable[[Any], bool] | None = None) -> list[Any]:
        return cls._fakeOrFail().dispatched(job, callback)


def _matches(item: Any, wanted: Any) -> bool:
    if isinstance(wanted, type):
        return isinstance(item, wanted)
    if isinstance(wanted, str):
        return type(item).__name__ == wanted or _classPath(item) == wanted
    return item is wanted or type(item) is type(wanted)


def _wantedName(wanted: Any) -> str:
    if isinstance(wanted, type):
        return wanted.__name__
    return str(wanted) if isinstance(wanted, str) else type(wanted).__name__


# The manager and the Queue facade ------------------------------------------------------------------------


class QueueManager:
    def __init__(this) -> None:
        this.config: dict[str, Any] = {}
        this.connections: dict[str, QueueConnection] = {}
        this.customCreators: dict[str, Callable[[dict[str, Any], str], QueueConnection]] = {}
        this.connectionResolver: Callable[[str | None], Any] | None = None
        this._worker: Worker | None = None
        this._failedProvider: FailedJobProvider | None = None
        this._fake: "QueueFake | None" = None
        this.beforeCallbacks: list[Callable] = []
        this.afterCallbacks: list[Callable] = []
        this.failingCallbacks: list[Callable] = []
        this.exceptionCallbacks: list[Callable] = []
        this.loopingCallbacks: list[Callable] = []
        this._afterCommitQueues: dict[str, list[tuple]] = {}

    def configure(this, settings: dict[str, Any] | None, connectionResolver: Callable[[str | None], Any]) -> None:
        this.config = settings if isinstance(settings, dict) else defaultConfig()
        this.connectionResolver = connectionResolver
        this.connections = {}
        this._failedProvider = None
        this._fake = None
        this._afterCommitQueues = {}

    def getDefaultDriver(this) -> str:
        return str(this.config.get("default") or "sync")

    def setDefaultDriver(this, name: str) -> None:
        this.config["default"] = name

    def connection(this, name: str | None = None) -> QueueConnection:
        if this._fake is not None:
            return this._fake
        name = name or this.getDefaultDriver()
        if name not in this.connections:
            this.connections[name] = this.resolve(name)
        return this.connections[name]

    def resolve(this, name: str) -> QueueConnection:
        settings = (this.config.get("connections") or {}).get(name)
        if settings is None:
            if name == "sync":
                settings = {"driver": "sync"}
            else:
                raise ValueError(f"Queue connection [{name}] is not defined in config/queue.py.")
        driver = str(settings.get("driver") or name)
        if driver in this.customCreators:
            connection = this.customCreators[driver](settings, name)
        elif driver == "sync":
            connection = SyncQueue(settings, name)
        elif driver == "null":
            connection = NullQueue(settings, name)
        elif driver == "database":
            if this.connectionResolver is None:
                raise RuntimeError("The database queue needs a database connection.")
            connection = DatabaseQueue(settings, name, this.connectionResolver)
        elif driver == "redis":
            connection = RedisQueue(settings, name)
        elif driver == "sqs":
            from venom.queue.sqs import SqsQueue

            connection = SqsQueue(settings, name)
        else:
            raise ValueError(f"Unsupported queue driver [{driver}].")
        connection.setConnectionName(name)
        return connection

    def extend(this, driver: str, creator: Callable[[dict[str, Any], str], QueueConnection]) -> None:
        this.customCreators[driver] = creator

    def addConnector(this, driver: str, creator: Callable[[dict[str, Any], str], QueueConnection]) -> None:
        this.extend(driver, creator)

    def purge(this, name: str | None = None) -> None:
        this.connections.pop(name or this.getDefaultDriver(), None)

    def worker(this) -> Worker:
        if this._worker is None:
            this._worker = Worker(this)
        return this._worker

    def failedProvider(this) -> FailedJobProvider:
        if this._failedProvider is None:
            settings = this.config.get("failed") or {}
            driver = str(settings.get("driver") or "database")
            if driver in ("database", "database-uuids") and this.connectionResolver is not None:
                this._failedProvider = DatabaseFailedJobProvider(settings, this.connectionResolver)
            elif driver in ("array", "memory"):
                this._failedProvider = MemoryFailedJobProvider()
            else:
                this._failedProvider = NullFailedJobProvider()
        return this._failedProvider

    def setFailedProvider(this, provider: FailedJobProvider) -> None:
        this._failedProvider = provider

    def afterCommitByDefault(this, connectionName: str | None) -> bool:
        settings = (this.config.get("connections") or {}).get(connectionName or this.getDefaultDriver()) or {}
        return bool(settings.get("after_commit", False))

    def pendingAfterCommit(this, connectionName: str | None) -> list[tuple] | None:
        """The list a job waits in while a transaction is open on the database, or None when none is."""
        if this.connectionResolver is None:
            return None
        try:
            database = this.connectionResolver(None)
            depth = database.transactionLevel() if hasattr(database, "transactionLevel") else 0
        except Exception:  # noqa: BLE001
            return None
        if depth <= 0 or not hasattr(database, "afterCommit"):
            # Without a commit hook on the connection there is nothing to wait for
            return None
        pending = this._afterCommitQueues.setdefault(id(database), [])
        if len(pending) == 0:
            database.afterCommit(lambda: this.flushAfterCommit(database))
        return pending

    def flushAfterCommit(this, database: Any) -> None:
        pending = this._afterCommitQueues.pop(id(database), [])
        for connection, job, queue, delay in pending:
            if delay:
                connection.later(delay, job, None, queue)
            else:
                connection.push(job, None, queue)

    # Hooks -------------------------------------------------------------------------------------

    def before(this, callback: Callable) -> None:
        this.beforeCallbacks.append(callback)

    def after(this, callback: Callable) -> None:
        this.afterCallbacks.append(callback)

    def failing(this, callback: Callable) -> None:
        this.failingCallbacks.append(callback)

    def exceptionOccurred(this, callback: Callable) -> None:
        this.exceptionCallbacks.append(callback)

    def looping(this, callback: Callable) -> None:
        this.loopingCallbacks.append(callback)

    def fireProcessing(this, job: QueuedJob) -> None:
        this._fire("JobProcessing", this.beforeCallbacks, job)

    def fireProcessed(this, job: QueuedJob) -> None:
        this._fire("JobProcessed", this.afterCallbacks, job)

    def fireFailed(this, job: QueuedJob, error: BaseException) -> None:
        this._fire("JobFailed", this.failingCallbacks, job, error)

    def fireExceptionOccurred(this, job: QueuedJob, error: BaseException) -> None:
        this._fire("JobExceptionOccurred", this.exceptionCallbacks, job, error)

    def _fire(this, eventName: str, callbacks: list[Callable], job: QueuedJob, error: BaseException | None = None) -> None:
        from venom.events import Event

        payload: list[Any] = [job.connection.name, job] + ([error] if error is not None else [])
        for callback in callbacks:
            callback(*payload[1:])
        try:
            Event.dispatch(f"queue.{eventName}", payload)
        except Exception:  # noqa: BLE001
            pass


@awaitable
class QueueFake(QueueConnection):
    """Queue.fake(): every push is recorded instead of sent."""

    def __init__(this, manager: QueueManager, only: list[Any] | None = None) -> None:
        super().__init__({"driver": "fake", "queue": "default"}, "fake")
        this.manager = manager
        this.only = only or []
        this.jobs: list[dict[str, Any]] = []
        this.jobsToBeQueued: list[Any] = []

    def shouldFake(this, job: Any) -> bool:
        return not this.only or any(_matches(job, wanted) for wanted in this.only)

    def push(this, job: Any, data: Any = None, queue: str | None = None) -> Any:
        if not this.shouldFake(job):
            return this.manager.resolve(this.manager.getDefaultDriver()).push(job, data, queue)
        this.jobs.append({"job": job, "queue": queue or getattr(job, "queue", None) or "default", "delay": None, "connection": getattr(job, "connection", None)})
        return len(this.jobs)

    def later(this, delay: Any, job: Any, data: Any = None, queue: str | None = None) -> Any:
        if not this.shouldFake(job):
            return this.manager.resolve(this.manager.getDefaultDriver()).later(delay, job, data, queue)
        this.jobs.append({"job": job, "queue": queue or getattr(job, "queue", None) or "default", "delay": delay, "connection": getattr(job, "connection", None)})
        return len(this.jobs)

    async def _pushAsync(this, job: Any, data: Any = None, queue: str | None = None) -> Any:
        if not this.shouldFake(job):
            return await _connectionCall(this.manager.resolve(this.manager.getDefaultDriver()), "push", job, data, queue)
        with syncCode():  # the store answers in place
            return this.push(job, data, queue)

    async def _laterAsync(this, delay: Any, job: Any, data: Any = None, queue: str | None = None) -> Any:
        if not this.shouldFake(job):
            return await _connectionCall(this.manager.resolve(this.manager.getDefaultDriver()), "later", delay, job, data, queue)
        with syncCode():  # the store answers in place
            return this.later(delay, job, data, queue)

    async def _pushRawAsync(this, payload: str, queue: str, options: dict[str, Any] | None = None) -> Any:
        with syncCode():  # the store answers in place
            return this.pushRaw(payload, queue, options)

    async def _laterRawAsync(this, delaySeconds: int, payload: str, queue: str, options: dict[str, Any] | None = None) -> Any:
        with syncCode():  # the store answers in place
            return this.laterRaw(delaySeconds, payload, queue, options)

    def pushRaw(this, payload: str, queue: str, options: dict[str, Any] | None = None) -> Any:
        this.jobs.append({"job": payload, "queue": queue, "delay": None, "connection": None})
        return len(this.jobs)

    def laterRaw(this, delaySeconds: int, payload: str, queue: str, options: dict[str, Any] | None = None) -> Any:
        this.jobs.append({"job": payload, "queue": queue, "delay": delaySeconds, "connection": None})
        return len(this.jobs)

    def pop(this, queue: str | None = None) -> QueuedJob | None:
        return None

    def size(this, queue: str | None = None) -> int:
        return len([entry for entry in this.jobs if queue is None or entry["queue"] == queue])

    def clear(this, queue: str | None = None) -> int:
        before = len(this.jobs)
        this.jobs = [entry for entry in this.jobs if queue is not None and entry["queue"] != queue]
        return before - len(this.jobs)

    def deleteReserved(this, queue: str, job: QueuedJob) -> None:
        pass

    def release(this, queue: str, job: QueuedJob, delaySeconds: int) -> None:
        pass

    def pushed(this, job: Any, callback: Callable[..., bool] | None = None) -> list[Any]:
        found = []
        for entry in this.jobs:
            if not _matches(entry["job"], job):
                continue
            if callback is None or _callWithQueue(callback, entry):
                found.append(entry["job"])
        return found

    def assertPushed(this, job: Any, callback: Any = None) -> None:
        if isinstance(callback, int):
            count = len(this.pushed(job))
            assert count == callback, f"The expected [{_wantedName(job)}] job was pushed {count} times instead of {callback} times."
            return
        assert this.pushed(job, callback), f"The expected [{_wantedName(job)}] job was not pushed."

    def assertPushedTimes(this, job: Any, times: int = 1) -> None:
        this.assertPushed(job, times)

    def assertPushedOn(this, queue: str, job: Any, callback: Callable[..., bool] | None = None) -> None:
        matches = [entry for entry in this.jobs if _matches(entry["job"], job) and entry["queue"] == queue and (callback is None or _callWithQueue(callback, entry))]
        assert matches, f"The expected [{_wantedName(job)}] job was not pushed onto the [{queue}] queue."

    def assertNotPushed(this, job: Any, callback: Callable[..., bool] | None = None) -> None:
        assert not this.pushed(job, callback), f"The unexpected [{_wantedName(job)}] job was pushed."

    def assertNothingPushed(this) -> None:
        assert not this.jobs, f"Jobs were pushed unexpectedly: {[_classPath(entry['job']) for entry in this.jobs]}"

    def assertCount(this, expected: int) -> None:
        assert len(this.jobs) == expected, f"Expected {expected} jobs to be pushed, but found {len(this.jobs)} instead."

    def assertPushedWithChain(this, job: Any, expected: list[Any], callback: Callable[..., bool] | None = None) -> None:
        for item in this.pushed(job, callback):
            chained = [unserializeJob(serialized) for serialized in (getattr(item, "chained", None) or [])]
            if len(chained) == len(expected) and all(_matches(actual, wanted) for actual, wanted in zip(chained, expected)):
                return
        raise AssertionError(f"The expected [{_wantedName(job)}] job was not pushed with the expected chain.")

    def assertPushedWithoutChain(this, job: Any, callback: Callable[..., bool] | None = None) -> None:
        assert any(not getattr(item, "chained", None) for item in this.pushed(job, callback)), f"The expected [{_wantedName(job)}] job was not pushed without a chain."

    def pushedJobs(this) -> list[dict[str, Any]]:
        return list(this.jobs)


def _callWithQueue(callback: Callable, entry: dict[str, Any]) -> bool:
    import inspect

    try:
        count = len([parameter for parameter in inspect.signature(callback).parameters.values()
                     if parameter.kind in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD)])
    except (TypeError, ValueError):
        count = 1
    if count >= 2:
        return bool(callback(entry["job"], entry["queue"]))
    return bool(callback(entry["job"]))


@awaitable
class QueueFacade:
    manager = QueueManager()

    @classmethod
    def connection(cls, name: str | None = None) -> QueueConnection:
        return cls.manager.connection(name)

    @classmethod
    def push(cls, job: Any, data: Any = None, queue: str | None = None) -> Any:
        return cls.manager.connection().push(job, data, queue)

    @classmethod
    def pushOn(cls, queue: str | None, job: Any, data: Any = None) -> Any:
        return cls.manager.connection().pushOn(queue, job, data)

    @classmethod
    def later(cls, delay: Any, job: Any, data: Any = None, queue: str | None = None) -> Any:
        return cls.manager.connection().later(delay, job, data, queue)

    @classmethod
    def laterOn(cls, queue: str | None, delay: Any, job: Any, data: Any = None) -> Any:
        return cls.manager.connection().laterOn(queue, delay, job, data)

    @classmethod
    def bulk(cls, jobs: list[Any], data: Any = None, queue: str | None = None) -> None:
        cls.manager.connection().bulk(jobs, data, queue)

    @classmethod
    async def _pushAsync(cls, job: Any, data: Any = None, queue: str | None = None) -> Any:
        return await _connectionCall(cls.manager.connection(), "push", job, data, queue)

    @classmethod
    async def _pushOnAsync(cls, queue: str | None, job: Any, data: Any = None) -> Any:
        return await _connectionCall(cls.manager.connection(), "push", job, data, queue)

    @classmethod
    async def _laterAsync(cls, delay: Any, job: Any, data: Any = None, queue: str | None = None) -> Any:
        return await _connectionCall(cls.manager.connection(), "later", delay, job, data, queue)

    @classmethod
    async def _laterOnAsync(cls, queue: str | None, delay: Any, job: Any, data: Any = None) -> Any:
        return await _connectionCall(cls.manager.connection(), "later", delay, job, data, queue)

    @classmethod
    async def _bulkAsync(cls, jobs: list[Any], data: Any = None, queue: str | None = None) -> None:
        for job in jobs:
            await _connectionCall(cls.manager.connection(), "push", job, data, queue)

    @classmethod
    def pop(cls, queue: str | None = None) -> QueuedJob | None:
        return cls.manager.connection().pop(queue)

    @classmethod
    def size(cls, queue: str | None = None) -> int:
        return cls.manager.connection().size(queue)

    @classmethod
    async def _sizeAsync(cls, queue: str | None = None) -> int:
        return await _connectionCall(cls.manager.connection(), "size", queue)

    @classmethod
    def clear(cls, queue: str | None = None) -> int:
        return cls.manager.connection().clear(queue)

    @classmethod
    async def _clearAsync(cls, queue: str | None = None) -> int:
        return await _connectionCall(cls.manager.connection(), "clear", queue)

    @classmethod
    def extend(cls, driver: str, creator: Callable[[dict[str, Any], str], QueueConnection]) -> None:
        cls.manager.extend(driver, creator)

    @classmethod
    def addConnector(cls, driver: str, creator: Callable[[dict[str, Any], str], QueueConnection]) -> None:
        cls.manager.extend(driver, creator)

    @classmethod
    def getDefaultDriver(cls) -> str:
        return cls.manager.getDefaultDriver()

    @classmethod
    def setDefaultDriver(cls, name: str) -> None:
        cls.manager.setDefaultDriver(name)

    @classmethod
    def before(cls, callback: Callable) -> None:
        cls.manager.before(callback)

    @classmethod
    def after(cls, callback: Callable) -> None:
        cls.manager.after(callback)

    @classmethod
    def failing(cls, callback: Callable) -> None:
        cls.manager.failing(callback)

    @classmethod
    def exceptionOccurred(cls, callback: Callable) -> None:
        cls.manager.exceptionOccurred(callback)

    @classmethod
    def looping(cls, callback: Callable) -> None:
        cls.manager.looping(callback)

    @classmethod
    def fake(cls, only: list[Any] | None = None) -> QueueFake:
        cls.manager._fake = QueueFake(cls.manager, only)
        return cls.manager._fake

    @classmethod
    def restore(cls) -> None:
        cls.manager._fake = None

    @classmethod
    def _fakeOrFail(cls) -> QueueFake:
        if cls.manager._fake is None:
            raise RuntimeError("Call Queue.fake() before asserting on pushed jobs.")
        return cls.manager._fake

    @classmethod
    def assertPushed(cls, job: Any, callback: Any = None) -> None:
        cls._fakeOrFail().assertPushed(job, callback)

    @classmethod
    def assertPushedTimes(cls, job: Any, times: int = 1) -> None:
        cls._fakeOrFail().assertPushedTimes(job, times)

    @classmethod
    def assertPushedOn(cls, queue: str, job: Any, callback: Callable[..., bool] | None = None) -> None:
        cls._fakeOrFail().assertPushedOn(queue, job, callback)

    @classmethod
    def assertNotPushed(cls, job: Any, callback: Callable[..., bool] | None = None) -> None:
        cls._fakeOrFail().assertNotPushed(job, callback)

    @classmethod
    def assertNothingPushed(cls) -> None:
        cls._fakeOrFail().assertNothingPushed()

    @classmethod
    def assertCount(cls, expected: int) -> None:
        cls._fakeOrFail().assertCount(expected)

    @classmethod
    def assertPushedWithChain(cls, job: Any, expected: list[Any], callback: Callable[..., bool] | None = None) -> None:
        cls._fakeOrFail().assertPushedWithChain(job, expected, callback)

    @classmethod
    def assertPushedWithoutChain(cls, job: Any, callback: Callable[..., bool] | None = None) -> None:
        cls._fakeOrFail().assertPushedWithoutChain(job, callback)

    @classmethod
    def pushed(cls, job: Any, callback: Callable[..., bool] | None = None) -> list[Any]:
        return cls._fakeOrFail().pushed(job, callback)

    @classmethod
    def pushedJobs(cls) -> list[dict[str, Any]]:
        return cls._fakeOrFail().pushedJobs()


Queue = QueueFacade
BusFacade.dispatcher = BusDispatcher(Queue.manager)
Bus = BusFacade


def dispatch(job: Any) -> PendingDispatch:
    """dispatch(ProcessPodcast(podcast)).onQueue('audio'), or dispatch(a_function) for a closure job.
    In async code, await it: `await dispatch(ProcessPodcast(podcast)).onQueue('audio')`."""
    if not isinstance(job, Queueable):
        job = CallQueuedClosure(job)
    return PendingDispatch(job)


async def _dispatchSyncAsync(job: Any) -> Any:
    return await Bus._dispatchSyncAsync(job)


@awaitableFunction(_dispatchSyncAsync)
def dispatchSync(job: Any) -> Any:
    """Run the job now. In async code, `await dispatchSync(ProcessPodcast(podcast))`: an async handle() is awaited."""
    return Bus.dispatchSync(job)


def queueListener(listenerClass: type, event: Any, payload: Any) -> Any:
    """What the event dispatcher calls for a ShouldQueue listener: push a CallQueuedListener job."""
    job = CallQueuedListener(_classPath(listenerClass), "handle", event, payload)
    job.connection = getattr(listenerClass, "connection", None)
    job.queue = getattr(listenerClass, "queue", None)
    job.tries = getattr(listenerClass, "tries", None)
    job.backoff = getattr(listenerClass, "backoff", None)
    job.timeout = getattr(listenerClass, "timeout", None)
    delay = getattr(listenerClass, "delay", None)
    if delay:
        job.delay(delay)
    if getattr(listenerClass, "afterCommit", False):
        job.afterCommit()
    for name in ("viaConnection", "viaQueue", "withDelay"):
        method = getattr(listenerClass, name, None)
        if method is not None and callable(method):
            try:
                value = method(listenerClass(), event)
            except TypeError:
                value = method(listenerClass())
            if name == "viaConnection":
                job.connection = value
            elif name == "viaQueue":
                job.queue = value
            else:
                job.delay(value)
    shouldQueue = getattr(listenerClass, "shouldQueue", None)
    if shouldQueue is not None and callable(shouldQueue) and not shouldQueue(listenerClass(), event):
        return None
    return Bus.dispatch(job)


def defaultConfig() -> dict[str, Any]:
    from venom.support.env import env

    return {
        "default": env("QUEUE_CONNECTION", "sync"),
        "connections": {
            "sync": {"driver": "sync"},
            "database": {"driver": "database", "connection": env("DB_QUEUE_CONNECTION"), "table": env("DB_QUEUE_TABLE", "jobs"),
                         "queue": env("DB_QUEUE", "default"), "retry_after": int(env("DB_QUEUE_RETRY_AFTER", 90)), "after_commit": False},
            "redis": {"driver": "redis", "connection": env("REDIS_QUEUE_CONNECTION", "default"), "queue": env("REDIS_QUEUE", "default"),
                      "retry_after": int(env("REDIS_QUEUE_RETRY_AFTER", 90)), "block_for": None, "after_commit": False},
            "null": {"driver": "null"},
        },
        "failed": {"driver": env("QUEUE_FAILED_DRIVER", "database"), "database": env("DB_CONNECTION"), "table": "failed_jobs"},
    }


def bootQueue(app: Any) -> QueueManager:
    from venom.database import connectionResolver
    from venom.events import Event
    from venom.support.config import config

    Queue.manager.configure(config("queue"), connectionResolver("The database queue and failed jobs"))
    Bus.dispatcher = BusDispatcher(Queue.manager)
    Event.dispatcher.queueResolver = queueListener
    return Queue.manager


__all__ = ["Bus", "BusDispatcher", "BusFake", "CallQueuedClosure", "CallQueuedListener", "DatabaseFailedJobProvider", "DatabaseQueue",
           "FailedJobProvider", "InteractsWithQueue", "Job", "MaxAttemptsExceededException", "MemoryFailedJobProvider", "NullQueue",
           "PendingChain", "PendingDispatch", "Queue", "QueueConnection", "QueueFake", "QueueManager", "Queueable", "QueuedJob",
           "QueueBusy", "RedisQueue", "SendQueuedMailable", "SkippedDispatch", "SyncQueue", "Worker", "WorkerOptions", "bootQueue", "createPayload", "defaultConfig",
           "dispatch", "dispatchSync", "isDownForMaintenance", "queueListener", "serializeJob", "uniqueLockKey", "unserializeJob"]
