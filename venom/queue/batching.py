"""Job batches, Laravel's Bus::batch:

    batch = Bus.batch([ImportCsv(1), ImportCsv(2)]) \\
        .then(lambda batch: ...) \\
        .catch(lambda batch, error: ...) \\
        .finally_(lambda batch: ...) \\
        .name('Import CSV').onQueue('imports').dispatch()

    Bus.findBatch(batch.id).progress()      # 0 to 100

A job joins a batch by inheriting Batchable, which gives it this.batch() and this.batching().
Batches live in the job_batches table (venom queue:batches-table), or in memory when the app has
no database or config/queue.py sets 'batching': {'driver': 'array'}.

Callbacks are pickled with the batch so a worker in another process can run them. A lambda
cannot be pickled: it is kept in this process only, which suits the sync queue and tests.
"""

from __future__ import annotations

from venom.support.asynchronous import runSync

import base64
import json
import pickle
import threading
import time
import uuid as uuidLibrary
from typing import Any, Callable
from venom.support.awaitable import awaitable


def _now() -> int:
    return int(time.time())


# Callbacks a worker in this process can still run, when they could not be pickled
_localCallbacks: dict[str, dict[str, list[Callable]]] = {}


@awaitable
class Batch:
    """One batch as stored: counts, options and the actions on it."""

    def __init__(this, repository: "BatchRepository", row: dict[str, Any]) -> None:
        this.repository = repository
        this.id = str(row["id"])
        this.name = row.get("name") or ""
        this.totalJobs = int(row.get("total_jobs") or 0)
        this.pendingJobs = int(row.get("pending_jobs") or 0)
        this.failedJobs = int(row.get("failed_jobs") or 0)
        failedIds = row.get("failed_job_ids") or "[]"
        this.failedJobIds = json.loads(failedIds) if isinstance(failedIds, str) else list(failedIds)
        options = row.get("options") or "{}"
        this.options = json.loads(options) if isinstance(options, str) else dict(options)
        this.createdAt = row.get("created_at")
        this.cancelledAt = row.get("cancelled_at")
        this.finishedAt = row.get("finished_at")

    def fresh(this) -> "Batch | None":
        return this.repository.find(this.id)

    async def _freshAsync(this) -> "Batch | None":
        return await runSync(this.fresh)

    def processedJobs(this) -> int:
        return this.totalJobs - this.pendingJobs

    def progress(this) -> int:
        """Percent of the jobs that have run, successfully or not."""
        return round(this.processedJobs() / this.totalJobs * 100) if this.totalJobs > 0 else 0

    def finished(this) -> bool:
        return this.finishedAt is not None

    def hasFailures(this) -> bool:
        return this.failedJobs > 0

    def cancelled(this) -> bool:
        return this.cancelledAt is not None

    def allowsFailures(this) -> bool:
        return bool(this.options.get("allowFailures", False))

    def cancel(this) -> None:
        this.repository.cancel(this.id)
        this.cancelledAt = _now()

    async def _cancelAsync(this) -> None:
        await runSync(this.cancel)

    def delete(this) -> None:
        this.repository.delete(this.id)
        _localCallbacks.pop(this.id, None)

    async def _deleteAsync(this) -> None:
        await runSync(this.delete)

    def add(this, jobs: list[Any]) -> "Batch":
        """Add jobs to a batch that is already running, from one of its own jobs for example."""
        jobs = list(jobs)
        this.repository.incrementTotalJobs(this.id, len(jobs))
        _pushJobs(this.id, jobs, this.options)
        return this.fresh() or this

    async def _addAsync(this, jobs: list[Any]) -> "Batch":
        """add() from async code: the batch store and the queue are written on a worker thread."""
        return await runSync(this.add, jobs)

    def toArray(this) -> dict[str, Any]:
        return {"id": this.id, "name": this.name, "totalJobs": this.totalJobs, "pendingJobs": this.pendingJobs,
                "processedJobs": this.processedJobs(), "progress": this.progress(), "failedJobs": this.failedJobs,
                "createdAt": this.createdAt, "cancelledAt": this.cancelledAt, "finishedAt": this.finishedAt}

    # What the worker reports ----------------------------------------------------------------------------

    def recordSuccessfulJob(this, jobUuid: str | None) -> None:
        counts = this.repository.decrementPendingJobs(this.id, jobUuid)
        this._refresh(counts)
        this._run("progress")
        if counts["pending_jobs"] == 0:
            this.repository.markAsFinished(this.id)
            this.finishedAt = _now()
            this._run("then")
        if counts["pending_jobs"] - counts["failed_jobs"] == 0:
            this._run("finally")

    def recordFailedJob(this, jobUuid: str | None, error: BaseException) -> None:
        counts = this.repository.incrementFailedJobs(this.id, jobUuid)
        this._refresh(counts)
        if counts["failed_jobs"] == 1 and not this.allowsFailures():
            this.cancel()
        this._run("progress")
        if counts["failed_jobs"] == 1:
            this._run("catch", error)
        if counts["pending_jobs"] - counts["failed_jobs"] == 0:
            this._run("finally")

    def _refresh(this, counts: dict[str, int]) -> None:
        this.pendingJobs = counts["pending_jobs"]
        this.failedJobs = counts["failed_jobs"]

    def _run(this, kind: str, error: BaseException | None = None) -> None:
        for callback in _callbacksFor(this.id, this.options, kind):
            if kind == "catch":
                callback(this, error)
            else:
                callback(this)



def _callbacksFor(batchId: str, options: dict[str, Any], kind: str) -> list[Callable]:
    stored = options.get("callbacks")
    callbacks: dict[str, list[Callable]] = {}
    if stored:
        try:
            callbacks = pickle.loads(base64.b64decode(stored.encode("ascii")))
        except Exception:  # noqa: BLE001  (a callback that no longer imports must not break the worker)
            callbacks = {}
    return list(callbacks.get(kind, [])) + list((_localCallbacks.get(batchId) or {}).get(kind, []))


def _pushJobs(batchId: str, jobs: list[Any], options: dict[str, Any]) -> None:
    from venom.queue import Bus, PendingChain

    for job in jobs:
        if isinstance(job, (list, tuple)):
            # A list inside a batch is a chain that runs as one entry of the batch
            first, *rest = job
            first.batchId = batchId
            for item in rest:
                item.batchId = batchId
            chain = PendingChain(first, rest)
            chain.onConnection(options.get("connection")).onQueue(options.get("queue"))
            chain.dispatch().dispatch()
            continue
        job.batchId = batchId
        if options.get("connection") and getattr(job, "connection", None) is None:
            job.connection = options["connection"]
        if options.get("queue") and getattr(job, "queue", None) is None:
            job.queue = options["queue"]
        Bus.dispatcher.dispatchToQueue(job)


@awaitable
class PendingBatch:
    """What Bus.batch() returns: set the callbacks and options, then dispatch()."""

    def __init__(this, jobs: list[Any]) -> None:
        this.jobs = list(jobs)
        this.batchName = ""
        this.options: dict[str, Any] = {"allowFailures": False, "queue": None, "connection": None}
        this.callbacks: dict[str, list[Callable]] = {"then": [], "catch": [], "finally": [], "progress": []}

    def then(this, callback: Callable) -> "PendingBatch":
        this.callbacks["then"].append(callback)
        return this

    def catch(this, callback: Callable) -> "PendingBatch":
        this.callbacks["catch"].append(callback)
        return this

    def finally_(this, callback: Callable) -> "PendingBatch":
        """Laravel's finally(): `finally` is a Python keyword, hence the underscore."""
        this.callbacks["finally"].append(callback)
        return this

    def progress(this, callback: Callable) -> "PendingBatch":
        this.callbacks["progress"].append(callback)
        return this

    def allowFailures(this, allow: bool = True) -> "PendingBatch":
        this.options["allowFailures"] = bool(allow)
        return this

    def name(this, name: str) -> "PendingBatch":
        this.batchName = name
        return this

    def onQueue(this, queue: str | None) -> "PendingBatch":
        this.options["queue"] = queue
        return this

    def onConnection(this, connection: str | None) -> "PendingBatch":
        this.options["connection"] = connection
        return this

    def add(this, jobs: Any) -> "PendingBatch":
        this.jobs.extend(jobs if isinstance(jobs, list) else [jobs])
        return this

    def dispatch(this) -> Batch:
        from venom.queue import Bus

        fake = Bus.dispatcher._fake
        if fake is not None and hasattr(fake, "recordBatch"):
            return fake.recordBatch(this)
        repository = batchRepository()
        options = dict(this.options)
        local: dict[str, list[Callable]] = {}
        try:
            options["callbacks"] = base64.b64encode(pickle.dumps(this.callbacks)).decode("ascii")
        except Exception:  # noqa: BLE001  (lambdas and closures do not pickle)
            local = this.callbacks
        batch = repository.store(this.batchName, len(this.jobs), options)
        if local:
            _localCallbacks[batch.id] = local
        if not this.jobs:
            repository.markAsFinished(batch.id)
            finished = repository.find(batch.id) or batch
            finished._run("then")
            finished._run("finally")
            return finished
        _pushJobs(batch.id, this.jobs, options)
        return repository.find(batch.id) or batch

    def dispatchIf(this, condition: Any) -> Batch | None:
        return this.dispatch() if condition else None

    async def _dispatchAsync(this) -> Batch:
        """`batch = await Bus.batch([...]).dispatch()`: the batch is stored and its jobs queued on a
        worker thread, so the event loop never waits for them."""
        return await runSync(this.dispatch)

    async def _dispatchIfAsync(this, condition: Any) -> Batch | None:
        return await this._dispatchAsync() if condition else None


class Batchable:
    """Mix into a job that runs in a batch: this.batch() and this.batching()."""

    batchId: str | None = None

    def batch(this) -> Batch | None:
        return batchRepository().find(this.batchId) if this.batchId else None

    def batching(this) -> bool:
        """True while the batch is still going, so a job can stop early once it was cancelled."""
        current = this.batch()
        return current is not None and not current.cancelled()

    def withBatchId(this, batchId: str) -> "Batchable":
        this.batchId = batchId
        return this


# Where batches are kept ------------------------------------------------------------------------------------


class BatchRepository:
    def store(this, name: str, totalJobs: int, options: dict[str, Any]) -> Batch:
        raise NotImplementedError

    def find(this, batchId: str | None) -> Batch | None:
        raise NotImplementedError

    def get(this, limit: int = 50) -> list[Batch]:
        raise NotImplementedError

    def incrementTotalJobs(this, batchId: str, amount: int) -> None:
        raise NotImplementedError

    def decrementPendingJobs(this, batchId: str, jobUuid: str | None) -> dict[str, int]:
        raise NotImplementedError

    def incrementFailedJobs(this, batchId: str, jobUuid: str | None) -> dict[str, int]:
        raise NotImplementedError

    def markAsFinished(this, batchId: str) -> None:
        raise NotImplementedError

    def cancel(this, batchId: str) -> None:
        raise NotImplementedError

    def delete(this, batchId: str) -> None:
        raise NotImplementedError

    def prune(this, before: int, unfinished: bool = False, cancelled: bool = False) -> int:
        """Delete finished batches created before the timestamp, or unfinished or cancelled ones when asked."""
        raise NotImplementedError


def _newRow(name: str, totalJobs: int, options: dict[str, Any]) -> dict[str, Any]:
    return {"id": str(uuidLibrary.uuid4()), "name": name, "total_jobs": totalJobs, "pending_jobs": totalJobs,
            "failed_jobs": 0, "failed_job_ids": "[]", "options": json.dumps(options), "created_at": _now(),
            "cancelled_at": None, "finished_at": None}


def _withoutFailedId(row: dict[str, Any], jobUuid: str | None) -> str:
    ids = json.loads(row.get("failed_job_ids") or "[]")
    return json.dumps([item for item in ids if item != jobUuid])


class MemoryBatchRepository(BatchRepository):
    def __init__(this) -> None:
        this.rows: dict[str, dict[str, Any]] = {}
        this._lock = threading.Lock()

    def store(this, name: str, totalJobs: int, options: dict[str, Any]) -> Batch:
        row = _newRow(name, totalJobs, options)
        this.rows[row["id"]] = row
        return Batch(this, dict(row))

    def find(this, batchId: str | None) -> Batch | None:
        row = this.rows.get(str(batchId)) if batchId else None
        return Batch(this, dict(row)) if row else None

    def get(this, limit: int = 50) -> list[Batch]:
        rows = sorted(this.rows.values(), key=lambda row: row["created_at"], reverse=True)[:limit]
        return [Batch(this, dict(row)) for row in rows]

    def incrementTotalJobs(this, batchId: str, amount: int) -> None:
        with this._lock:
            row = this.rows[batchId]
            row["total_jobs"] += amount
            row["pending_jobs"] += amount
            row["finished_at"] = None

    def decrementPendingJobs(this, batchId: str, jobUuid: str | None) -> dict[str, int]:
        with this._lock:
            row = this.rows[batchId]
            row["pending_jobs"] -= 1
            row["failed_job_ids"] = _withoutFailedId(row, jobUuid)
            return {"pending_jobs": row["pending_jobs"], "failed_jobs": row["failed_jobs"]}

    def incrementFailedJobs(this, batchId: str, jobUuid: str | None) -> dict[str, int]:
        with this._lock:
            row = this.rows[batchId]
            row["failed_jobs"] += 1
            ids = json.loads(row["failed_job_ids"])
            row["failed_job_ids"] = json.dumps(ids + [jobUuid])
            return {"pending_jobs": row["pending_jobs"], "failed_jobs": row["failed_jobs"]}

    def markAsFinished(this, batchId: str) -> None:
        this.rows[batchId]["finished_at"] = _now()

    def cancel(this, batchId: str) -> None:
        row = this.rows[batchId]
        row["cancelled_at"] = _now()
        row["finished_at"] = row["finished_at"] or _now()

    def delete(this, batchId: str) -> None:
        this.rows.pop(batchId, None)

    def prune(this, before: int, unfinished: bool = False, cancelled: bool = False) -> int:
        doomed = [key for key, row in this.rows.items() if row["created_at"] < before and _prunable(row, unfinished, cancelled)]
        for key in doomed:
            del this.rows[key]
        return len(doomed)


def _prunable(row: dict[str, Any], unfinished: bool, cancelled: bool) -> bool:
    if cancelled:
        return row.get("cancelled_at") is not None
    if unfinished:
        return row.get("finished_at") is None
    return row.get("finished_at") is not None


class DatabaseBatchRepository(BatchRepository):
    """The job_batches table. Counters change inside a transaction so two workers never lose an update."""

    def __init__(this, connectionResolver: Callable[[str | None], Any], table: str = "job_batches", connection: str | None = None) -> None:
        this._resolve = connectionResolver
        this.table = table
        this.connectionName = connection

    def _database(this) -> Any:
        return this._resolve(this.connectionName)

    def _query(this) -> Any:
        return this._database().table(this.table)

    def store(this, name: str, totalJobs: int, options: dict[str, Any]) -> Batch:
        row = _newRow(name, totalJobs, options)
        this._query().insert(row)
        return Batch(this, row)

    def find(this, batchId: str | None) -> Batch | None:
        if not batchId:
            return None
        row = this._query().where("id", str(batchId)).first()
        return Batch(this, dict(row)) if row else None

    def get(this, limit: int = 50) -> list[Batch]:
        return [Batch(this, dict(row)) for row in this._query().orderBy("created_at", "desc").limit(limit).get()]

    def _change(this, batchId: str, change: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, int]:
        database = this._database()

        def apply(*_ignored: Any) -> dict[str, int]:
            query = database.table(this.table).where("id", batchId)
            if hasattr(query, "lockForUpdate"):
                query = query.lockForUpdate()
            row = dict(query.first())
            values = change(row)
            database.table(this.table).where("id", batchId).update(values)
            row.update(values)
            return {"pending_jobs": int(row["pending_jobs"]), "failed_jobs": int(row["failed_jobs"])}

        return database.transaction(apply)

    def incrementTotalJobs(this, batchId: str, amount: int) -> None:
        this._change(batchId, lambda row: {"total_jobs": int(row["total_jobs"]) + amount,
                                           "pending_jobs": int(row["pending_jobs"]) + amount, "finished_at": None})

    def decrementPendingJobs(this, batchId: str, jobUuid: str | None) -> dict[str, int]:
        return this._change(batchId, lambda row: {"pending_jobs": int(row["pending_jobs"]) - 1,
                                                  "failed_job_ids": _withoutFailedId(row, jobUuid)})

    def incrementFailedJobs(this, batchId: str, jobUuid: str | None) -> dict[str, int]:
        return this._change(batchId, lambda row: {"failed_jobs": int(row["failed_jobs"]) + 1,
                                                  "failed_job_ids": json.dumps(json.loads(row.get("failed_job_ids") or "[]") + [jobUuid])})

    def markAsFinished(this, batchId: str) -> None:
        this._query().where("id", batchId).update({"finished_at": _now()})

    def cancel(this, batchId: str) -> None:
        row = this._query().where("id", batchId).first()
        finished = (row or {}).get("finished_at") or _now()
        this._query().where("id", batchId).update({"cancelled_at": _now(), "finished_at": finished})

    def delete(this, batchId: str) -> None:
        this._query().where("id", batchId).delete()

    def prune(this, before: int, unfinished: bool = False, cancelled: bool = False) -> int:
        query = this._query().where("created_at", "<", before)
        if cancelled:
            query = query.whereNotNull("cancelled_at")
        elif unfinished:
            query = query.whereNull("finished_at")
        else:
            query = query.whereNotNull("finished_at")
        return int(query.delete() or 0)


_memoryRepository = MemoryBatchRepository()
_repositoryOverride: BatchRepository | None = None


def batchRepository() -> BatchRepository:
    """The database table when the app has a database, memory otherwise (or when config says 'array')."""
    from venom.database import Database
    from venom.queue import Queue

    if _repositoryOverride is not None:
        return _repositoryOverride
    settings = Queue.manager.config.get("batching") or {}
    driver = str(settings.get("driver") or "database")
    resolver = Queue.manager.connectionResolver
    if driver == "database" and resolver is not None and Database.hasConnections():
        return DatabaseBatchRepository(resolver, str(settings.get("table") or "job_batches"), settings.get("database"))
    return _memoryRepository


def useBatchRepository(repository: BatchRepository | None) -> None:
    """Swap where batches are kept: tests, or a store of your own."""
    global _repositoryOverride
    _repositoryOverride = repository


def recordJobSucceeded(instance: Any, jobUuid: str | None) -> None:
    batchId = getattr(instance, "batchId", None)
    if not batchId:
        return
    batch = batchRepository().find(batchId)
    if batch is not None:
        batch.recordSuccessfulJob(jobUuid)


def recordJobFailed(instance: Any, jobUuid: str | None, error: BaseException) -> None:
    batchId = getattr(instance, "batchId", None)
    if not batchId:
        return
    batch = batchRepository().find(batchId)
    if batch is not None:
        batch.recordFailedJob(jobUuid, error)


def pruneBatches(hours: int = 24, unfinished: int | None = None, cancelled: int | None = None) -> int:
    repository = batchRepository()
    count = repository.prune(_now() - hours * 3600)
    if unfinished is not None:
        count += repository.prune(_now() - unfinished * 3600, unfinished=True)
    if cancelled is not None:
        count += repository.prune(_now() - cancelled * 3600, cancelled=True)
    return count


__all__ = ["Batch", "BatchRepository", "Batchable", "DatabaseBatchRepository", "MemoryBatchRepository", "PendingBatch",
           "batchRepository", "pruneBatches", "recordJobFailed", "recordJobSucceeded", "useBatchRepository"]
