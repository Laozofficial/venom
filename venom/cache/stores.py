"""Cache stores: array, file, database, redis, null. Each one keeps (value, expiry) by key and
hands out locks. Values are pickled, so anything Python can pickle goes in.

Expiry is a UNIX timestamp, None for forever. The store's methods take seconds, already
normalised by the repository.
"""

from __future__ import annotations

import hashlib
import math
import os
import secrets
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from venom.support.asynchronous import awaitCall, runSync
from venom.support.awaitable import awaitable, syncCode
from venom.support.files import whenFree
from venom.support.sealed import InvalidPayload, dumps, loads


@awaitable
class Store:
    prefix = ""

    def get(this, key: str) -> Any:
        raise NotImplementedError

    def put(this, key: str, value: Any, seconds: int | None) -> bool:
        raise NotImplementedError

    def add(this, key: str, value: Any, seconds: int | None) -> bool:
        if this.get(key) is not None:
            return False
        return this.put(key, value, seconds)

    def increment(this, key: str, amount: int = 1) -> int:
        current = this.get(key)
        value = int(current or 0) + amount
        this.put(key, value, this.remainingSeconds(key))
        return value

    def decrement(this, key: str, amount: int = 1) -> int:
        return this.increment(key, -amount)

    def forever(this, key: str, value: Any) -> bool:
        return this.put(key, value, None)

    def forget(this, key: str) -> bool:
        raise NotImplementedError

    def flush(this) -> bool:
        raise NotImplementedError

    def many(this, keys: list[str]) -> dict[str, Any]:
        return {key: this.get(key) for key in keys}

    def putMany(this, values: dict[str, Any], seconds: int | None) -> bool:
        return all(this.put(key, value, seconds) for key, value in values.items())

    def remainingSeconds(this, key: str) -> int | None:
        """How long the key still lives, None when forever or unknown. Used to keep the TTL on increment."""
        return None

    def lock(this, name: str, seconds: int = 0, owner: str | None = None) -> "Lock":
        """A lock kept in the store itself. Between processes it is as safe as the store's add(): override
        add() with one step of your backend (SET NX, INSERT) when more than one process takes locks."""
        return _StoreLock(this, name, seconds, owner)

    def restoreLock(this, name: str, owner: str) -> "Lock":
        return this.lock(name, 0, owner)

    # Async: the same operations for async code. A store with no async library (file, database,
    # memcached, DynamoDB, your own) runs its sync method on a worker thread, so the event loop is
    # never held up; the redis store talks to Redis natively and the array store answers in place.

    async def _getAsync(this, key: str) -> Any:
        return await runSync(this.get, key)

    async def _putAsync(this, key: str, value: Any, seconds: int | None) -> bool:
        return await runSync(this.put, key, value, seconds)

    async def _addAsync(this, key: str, value: Any, seconds: int | None) -> bool:
        return await runSync(this.add, key, value, seconds)

    async def _incrementAsync(this, key: str, amount: int = 1) -> int:
        return await runSync(this.increment, key, amount)

    async def _decrementAsync(this, key: str, amount: int = 1) -> int:
        return await runSync(this.decrement, key, amount)

    async def _foreverAsync(this, key: str, value: Any) -> bool:
        return await runSync(this.forever, key, value)

    async def _forgetAsync(this, key: str) -> bool:
        return await runSync(this.forget, key)

    async def _flushAsync(this) -> bool:
        return await runSync(this.flush)

    async def _manyAsync(this, keys: list[str]) -> dict[str, Any]:
        return await runSync(this.many, keys)

    async def _putManyAsync(this, values: dict[str, Any], seconds: int | None) -> bool:
        return await runSync(this.putMany, values, seconds)


@awaitable
class _AnswersInPlace:
    """For a store that does no I/O (array, null): its async methods call the sync ones directly,
    as a thread would only slow them down."""

    async def _getAsync(this, key: str) -> Any:
        with syncCode():  # the store answers in place
            return this.get(key)  # type: ignore[attr-defined]

    async def _putAsync(this, key: str, value: Any, seconds: int | None) -> bool:
        with syncCode():  # the store answers in place
            return this.put(key, value, seconds)  # type: ignore[attr-defined]

    async def _addAsync(this, key: str, value: Any, seconds: int | None) -> bool:
        with syncCode():  # the store answers in place
            return this.add(key, value, seconds)  # type: ignore[attr-defined]

    async def _incrementAsync(this, key: str, amount: int = 1) -> int:
        with syncCode():  # the store answers in place
            return this.increment(key, amount)  # type: ignore[attr-defined]

    async def _decrementAsync(this, key: str, amount: int = 1) -> int:
        with syncCode():  # the store answers in place
            return this.decrement(key, amount)  # type: ignore[attr-defined]

    async def _foreverAsync(this, key: str, value: Any) -> bool:
        with syncCode():  # the store answers in place
            return this.forever(key, value)  # type: ignore[attr-defined]

    async def _forgetAsync(this, key: str) -> bool:
        with syncCode():  # the store answers in place
            return this.forget(key)  # type: ignore[attr-defined]

    async def _flushAsync(this) -> bool:
        with syncCode():  # the store answers in place
            return this.flush()  # type: ignore[attr-defined]

    async def _manyAsync(this, keys: list[str]) -> dict[str, Any]:
        with syncCode():  # the store answers in place
            return this.many(keys)  # type: ignore[attr-defined]

    async def _putManyAsync(this, values: dict[str, Any], seconds: int | None) -> bool:
        with syncCode():  # the store answers in place
            return this.putMany(values, seconds)  # type: ignore[attr-defined]


def _serialize(value: Any) -> bytes:
    """Pickled and signed with APP_KEY. A cached model keeps its columns, as it was when it was cached."""
    return dumps(value, "cache", references=False)


def _unserialize(data: bytes) -> Any:
    """The value, or None when this app did not write it: a cache is there to be filled again."""
    try:
        return loads(data, "cache")
    except InvalidPayload:
        return None


def _expiryFrom(seconds: int | None) -> float | None:
    return None if seconds is None else time.time() + seconds


# Locks --------------------------------------------------------------------------------------------------

class LockTimeoutException(RuntimeError):
    pass


@awaitable
class Lock:
    """Laravel's atomic lock: get(), block(), release(), forceRelease(), owner()."""

    def __init__(this, name: str, seconds: int, owner: str | None = None) -> None:
        this.name = name
        this.seconds = seconds
        this.ownerToken = owner or secrets.token_hex(16)
        this.sleepMilliseconds = 250

    def acquire(this) -> bool:
        raise NotImplementedError

    def release(this) -> bool:
        raise NotImplementedError

    def forceRelease(this) -> None:
        raise NotImplementedError

    def currentOwner(this) -> str | None:
        raise NotImplementedError

    def owner(this) -> str:
        return this.ownerToken

    def isOwnedByCurrentProcess(this) -> bool:
        return this.currentOwner() == this.ownerToken

    def get(this, callback: Callable[[], Any] | None = None) -> Any:
        acquired = this.acquire()
        if acquired and callback is not None:
            try:
                return callback()
            finally:
                this.release()
        return acquired

    def block(this, seconds: float, callback: Callable[[], Any] | None = None) -> Any:
        deadline = time.monotonic() + seconds
        while not this.acquire():
            if time.monotonic() >= deadline:
                raise LockTimeoutException(f"Could not acquire lock [{this.name}] within {seconds} seconds.")
            time.sleep(this.sleepMilliseconds / 1000)
        if callback is None:
            return True
        try:
            return callback()
        finally:
            this.release()

    def betweenBlockedAttemptsSleepFor(this, milliseconds: int) -> "Lock":
        this.sleepMilliseconds = milliseconds
        return this

    # Async: get, block and release for async code. The callback may be sync or async def.

    async def _acquireAsync(this) -> bool:
        return await runSync(this.acquire)

    async def _releaseAsync(this) -> bool:
        return await runSync(this.release)

    async def _forceReleaseAsync(this) -> None:
        await runSync(this.forceRelease)

    async def _getAsync(this, callback: Callable[[], Any] | None = None) -> Any:
        acquired = await this._acquireAsync()
        if acquired and callback is not None:
            try:
                return await awaitCall(callback)
            finally:
                await this._releaseAsync()
        return acquired

    async def _blockAsync(this, seconds: float, callback: Callable[[], Any] | None = None) -> Any:
        """block() that waits with asyncio.sleep, so other requests carry on while it waits."""
        import asyncio

        deadline = time.monotonic() + seconds
        while not await this._acquireAsync():
            if time.monotonic() >= deadline:
                raise LockTimeoutException(f"Could not acquire lock [{this.name}] within {seconds} seconds.")
            await asyncio.sleep(this.sleepMilliseconds / 1000)
        if callback is None:
            return True
        try:
            return await awaitCall(callback)
        finally:
            await this._releaseAsync()

    async def __aenter__(this) -> "Lock":
        if not await this._acquireAsync():
            raise LockTimeoutException(f"Lock [{this.name}] is held by someone else.")
        return this

    async def __aexit__(this, *_info: object) -> None:
        await this._releaseAsync()

    def __enter__(this) -> "Lock":
        if not this.acquire():
            raise LockTimeoutException(f"Lock [{this.name}] is held by someone else.")
        return this

    def __exit__(this, *_info: object) -> None:
        this.release()


@awaitable
class _MemoryLock(Lock):
    def __init__(this, store: "ArrayStore", name: str, seconds: int, owner: str | None = None) -> None:
        super().__init__(name, seconds, owner)
        this.store = store

    def acquire(this) -> bool:
        with this.store.lockGuard:
            current = this.store.locks.get(this.name)
            now = time.time()
            if current is not None and (current[1] is None or current[1] > now) and current[0] != this.ownerToken:
                return False
            this.store.locks[this.name] = (this.ownerToken, None if this.seconds <= 0 else now + this.seconds)
            return True

    def release(this) -> bool:
        with this.store.lockGuard:
            if this.isOwnedByCurrentProcess():
                this.store.locks.pop(this.name, None)
                return True
            return False

    def forceRelease(this) -> None:
        with this.store.lockGuard:
            this.store.locks.pop(this.name, None)

    async def _acquireAsync(this) -> bool:
        with syncCode():  # the store answers in place
            return this.acquire()

    async def _releaseAsync(this) -> bool:
        with syncCode():  # the store answers in place
            return this.release()

    def currentOwner(this) -> str | None:
        current = this.store.locks.get(this.name)
        if current is None or (current[1] is not None and current[1] <= time.time()):
            return None
        return current[0]


# Array --------------------------------------------------------------------------------------------------

class ArrayStore(_AnswersInPlace, Store):
    def __init__(this, config: dict[str, Any] | None = None) -> None:
        this.items: dict[str, tuple[Any, float | None]] = {}
        this.locks: dict[str, tuple[str, float | None]] = {}
        this.lockGuard = threading.RLock()
        this.serializes = bool((config or {}).get("serialize", False))

    def get(this, key: str) -> Any:
        entry = this.items.get(key)
        if entry is None:
            return None
        value, expiry = entry
        if expiry is not None and expiry <= time.time():
            this.items.pop(key, None)
            return None
        return _unserialize(value) if this.serializes else value

    def put(this, key: str, value: Any, seconds: int | None) -> bool:
        this.items[key] = (_serialize(value) if this.serializes else value, _expiryFrom(seconds))
        return True

    def add(this, key: str, value: Any, seconds: int | None) -> bool:
        with this.lockGuard:
            return super().add(key, value, seconds)

    def increment(this, key: str, amount: int = 1) -> int:
        with this.lockGuard:
            value = int(this.get(key) or 0) + amount
            entry = this.items.get(key)
            # The exact expiry is kept: rounding what is left to whole seconds would end it early
            this.items[key] = (_serialize(value) if this.serializes else value, entry[1] if entry else None)
            return value

    def forget(this, key: str) -> bool:
        return this.items.pop(key, None) is not None

    def flush(this) -> bool:
        this.items.clear()
        return True

    def remainingSeconds(this, key: str) -> int | None:
        entry = this.items.get(key)
        if entry is None or entry[1] is None:
            return None
        return max(0, int(entry[1] - time.time()))

    def lock(this, name: str, seconds: int = 0, owner: str | None = None) -> Lock:
        return _MemoryLock(this, name, seconds, owner)


# File ---------------------------------------------------------------------------------------------------

_guardCount = 64
_guardPrefix = ".guard-"
_threadGuards = [threading.Lock() for _ in range(_guardCount)]


@contextmanager
def _alone(folder: Path, name: str) -> Iterator[None]:
    """One writer at a time for this name, among the threads of this process and among processes
    sharing the folder. Names share a small set of guard files, which are never deleted. The holder
    must not ask for a second guard."""
    number = int(hashlib.sha1(name.encode("utf-8")).hexdigest()[:8], 16) % _guardCount
    with _threadGuards[number]:
        folder.mkdir(parents=True, exist_ok=True)
        handle = os.open(str(folder / f"{_guardPrefix}{number}"), os.O_CREAT | os.O_RDWR)
        try:
            _lockFile(handle)
            yield
        finally:
            _unlockFile(handle)
            os.close(handle)


def _lockFile(handle: int) -> None:
    if os.name == "nt":
        import msvcrt

        while True:
            try:
                msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
                return
            except PermissionError:
                time.sleep(0.001)
            except OSError:
                return  # a drive without locks: the threads of this process still take turns
    import fcntl

    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
    except OSError:
        pass  # a file system without locks: the threads of this process still take turns


def _unlockFile(handle: int) -> None:
    if os.name == "nt":
        import msvcrt

        try:
            msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    # Elsewhere closing the file releases it


class _StoreLock(Lock):
    """For a store of your own that brings no lock: a value under a key of its own."""

    _turn = threading.RLock()

    def __init__(this, store: Store, name: str, seconds: int, owner: str | None = None) -> None:
        super().__init__(name, seconds, owner)
        this.store = store
        this.key = f"lock:{name}"

    def acquire(this) -> bool:
        with this._turn:
            return bool(this.store.add(this.key, this.ownerToken, this.seconds if this.seconds > 0 else None))

    def release(this) -> bool:
        with this._turn:
            if not this.isOwnedByCurrentProcess():
                return False
            this.store.forget(this.key)
            return True

    def forceRelease(this) -> None:
        this.store.forget(this.key)

    def currentOwner(this) -> str | None:
        return this.store.get(this.key)


class _FileLock(Lock):
    def __init__(this, store: "FileStore", name: str, seconds: int, owner: str | None = None) -> None:
        super().__init__(name, seconds, owner)
        this.store = store

    def _path(this) -> Path:
        return this.store.lockFolder / (hashlib.sha1((this.store.prefix + this.name).encode()).hexdigest() + ".lock")

    def _read(this) -> tuple[str, float | None] | None:
        path = this._path()
        try:
            owner, _comma, expiry = whenFree(lambda: path.read_text(encoding="utf-8"), path).partition(",")
        except OSError:
            return None
        return owner, (None if expiry in ("", "None") else float(expiry))

    def acquire(this) -> bool:
        with _alone(this.store.lockFolder, this.name):
            now = time.time()
            current = this._read()
            if current is not None and current[0] != this.ownerToken and (current[1] is None or current[1] > now):
                return False
            expiry = None if this.seconds <= 0 else now + this.seconds
            path = this._path()
            whenFree(lambda: path.write_text(f"{this.ownerToken},{expiry}", encoding="utf-8"), path)
            return True

    def release(this) -> bool:
        with _alone(this.store.lockFolder, this.name):
            if this.isOwnedByCurrentProcess():
                this._remove()
                return True
            return False

    def forceRelease(this) -> None:
        with _alone(this.store.lockFolder, this.name):
            this._remove()

    def _remove(this) -> None:
        try:
            path = this._path()
            whenFree(path.unlink, path)
        except OSError:
            pass

    def currentOwner(this) -> str | None:
        current = this._read()
        if current is None or (current[1] is not None and current[1] <= time.time()):
            return None
        return current[0]


class FileStore(Store):
    def __init__(this, config: dict[str, Any], basePath: Path | None) -> None:
        folder = Path(str(config.get("path") or "storage/framework/cache/data"))
        if not folder.is_absolute() and basePath is not None:
            folder = basePath / folder
        this.folder = folder
        lockFolder = config.get("lock_path")
        this.lockFolder = (Path(lockFolder) if Path(str(lockFolder)).is_absolute() else (basePath or Path(".")) / str(lockFolder)) \
            if lockFolder else folder
        this.permission = config.get("permission")

    def _path(this, key: str) -> Path:
        digest = hashlib.sha1((this.prefix + key).encode("utf-8")).hexdigest()
        return this.folder / digest[:2] / digest[2:4] / digest

    def _readEntry(this, key: str) -> tuple[Any, float | None] | None:
        path = this._path(key)
        try:
            raw = whenFree(path.read_bytes, path)
        except OSError:
            return None
        try:
            expiryText, payload = raw.split(b"\n", 1)
            expiry = None if expiryText == b"forever" else float(expiryText)
        except ValueError:
            return None
        if expiry is not None and expiry <= time.time():
            return None
        return _unserialize(payload), expiry

    def _writeEntry(this, key: str, value: Any, expiry: float | None) -> None:
        path = this._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        header = b"forever" if expiry is None else repr(expiry).encode()
        temporary = path.with_name(path.name + f".{secrets.token_hex(4)}.tmp")
        temporary.write_bytes(header + b"\n" + _serialize(value))
        try:
            whenFree(lambda: os.replace(temporary, path), path)
        except OSError:
            temporary.unlink(missing_ok=True)
            raise
        if this.permission:
            try:
                os.chmod(path, int(str(this.permission), 8))
            except OSError:
                pass

    def get(this, key: str) -> Any:
        entry = this._readEntry(key)
        if entry is None:
            this._removeExpired(key)
            return None
        return entry[0]

    def _removeExpired(this, key: str) -> None:
        if not this._path(key).exists():
            return
        with _alone(this.folder, key):
            # Read again now that nobody else can write: a new value may have arrived since
            if this._readEntry(key) is None:
                try:
                    this._path(key).unlink()
                except OSError:
                    pass

    def put(this, key: str, value: Any, seconds: int | None) -> bool:
        with _alone(this.folder, key):
            this._writeEntry(key, value, _expiryFrom(seconds))
        return True

    def add(this, key: str, value: Any, seconds: int | None) -> bool:
        with _alone(this.folder, key):
            if this._readEntry(key) is not None:
                return False
            this._writeEntry(key, value, _expiryFrom(seconds))
        return True

    def increment(this, key: str, amount: int = 1) -> int:
        with _alone(this.folder, key):
            current, expiry = this._readEntry(key) or (0, None)
            value = int(current or 0) + amount
            # The exact expiry is kept: rounding what is left to whole seconds would end it early
            this._writeEntry(key, value, expiry)
        return value

    def forget(this, key: str) -> bool:
        with _alone(this.folder, key):
            try:
                path = this._path(key)
                whenFree(path.unlink, path)
                return True
            except OSError:
                return False

    def flush(this) -> bool:
        if not this.folder.is_dir():
            return True
        for file in this.folder.rglob("*"):
            if file.is_file() and not file.name.startswith(_guardPrefix):
                try:
                    whenFree(file.unlink, file)
                except OSError:
                    pass
        return True

    def remainingSeconds(this, key: str) -> int | None:
        entry = this._readEntry(key)
        if entry is None or entry[1] is None:
            return None
        return max(0, int(entry[1] - time.time()))

    def lock(this, name: str, seconds: int = 0, owner: str | None = None) -> Lock:
        return _FileLock(this, name, seconds, owner)


# Database -----------------------------------------------------------------------------------------------

class _DatabaseLock(Lock):
    def __init__(this, store: "DatabaseStore", name: str, seconds: int, owner: str | None = None) -> None:
        super().__init__(name, seconds, owner)
        this.store = store

    def acquire(this) -> bool:
        table = this.store.connection().table(this.store.lockTable)
        now = int(time.time())
        expiry = _wholeExpiry(this.seconds if this.seconds > 0 else 86400)
        key = this.store.prefix + this.name
        row = table.where("key", key).first()
        if row is None:
            try:
                table.insert({"key": key, "owner": this.ownerToken, "expiration": expiry})
                return True
            except Exception:  # noqa: BLE001  (someone inserted first)
                return False
        updated = this.store.connection().table(this.store.lockTable).where("key", key) \
            .where(lambda query: query.where("owner", this.ownerToken).orWhere("expiration", "<=", now)) \
            .update({"owner": this.ownerToken, "expiration": expiry})
        return updated > 0

    def release(this) -> bool:
        if this.isOwnedByCurrentProcess():
            this.store.connection().table(this.store.lockTable).where("key", this.store.prefix + this.name) \
                .where("owner", this.ownerToken).delete()
            return True
        return False

    def forceRelease(this) -> None:
        this.store.connection().table(this.store.lockTable).where("key", this.store.prefix + this.name).delete()

    def currentOwner(this) -> str | None:
        row = this.store.connection().table(this.store.lockTable).where("key", this.store.prefix + this.name).first()
        if row is None or int(row["expiration"]) <= time.time():
            return None
        return row["owner"]


class DatabaseStore(Store):
    """The `cache` and `cache_locks` tables (venom cache:table). Values are pickled then base64 text."""

    def __init__(this, config: dict[str, Any], connectionResolver: Callable[[str | None], Any]) -> None:
        this.connectionName = config.get("connection")
        this.table = str(config.get("table") or "cache")
        this.lockTable = str(config.get("lock_table") or "cache_locks")
        this.prefix = str(config.get("prefix") or "")
        this._resolve = connectionResolver

    def connection(this) -> Any:
        return this._resolve(this.connectionName)

    def _query(this) -> Any:
        return this.connection().table(this.table)

    def get(this, key: str) -> Any:
        row = this._query().where("key", this.prefix + key).first()
        if row is None:
            return None
        if _rowExpired(row):
            # Only while it is still expired: another request may have written a new value since
            this._query().where("key", this.prefix + key).where("expiration", "<=", int(time.time())).delete()
            return None
        return _decodeText(row["value"])

    def put(this, key: str, value: Any, seconds: int | None) -> bool:
        fullKey = this.prefix + key
        written = {"value": _encodeText(value), "expiration": _wholeExpiry(seconds)}
        # No upsert: a cache table made before 0.0.31 may have no primary key for it to use
        if this._query().where("key", fullKey).update(written):
            return True
        if this._query().where("key", fullKey).lockForUpdate().first() is not None:
            return True  # MySQL answers 0 for a row that already held exactly this
        if not this._insertOrRevive(fullKey, value, seconds):
            this._query().where("key", fullKey).update(written)  # another request inserted it first
        return True

    def add(this, key: str, value: Any, seconds: int | None) -> bool:
        if this.get(key) is not None:
            return False
        return this._insertOrRevive(this.prefix + key, value, seconds)

    def _insertOrRevive(this, fullKey: str, value: Any, seconds: int | None) -> bool:
        """Write the row when there is none, or when the one there has expired. The database lets one
        request win: the primary key refuses a second insert, and the expired row is updated once."""
        written = {"value": _encodeText(value), "expiration": _wholeExpiry(seconds)}
        connection = this.connection()

        def insert() -> None:
            connection.table(this.table).insert({"key": fullKey, **written})

        try:
            if connection.transactionLevel():
                connection.transaction(insert)  # a savepoint, so a refused insert leaves the app's transaction usable
            else:
                insert()
            return True
        except Exception:  # noqa: BLE001  (each driver has its own error for a duplicate key)
            if this._query().where("key", fullKey).where("expiration", "<=", int(time.time())).update(written):
                return True
            if this._query().where("key", fullKey).lockForUpdate().first() is None:
                raise  # not a duplicate: something else is wrong with the table
            return False

    def increment(this, key: str, amount: int = 1) -> int:
        fullKey = this.prefix + key
        while True:
            # The locking read sees the newest row, also inside a transaction that began earlier
            row = this._query().where("key", fullKey).lockForUpdate().first()
            if row is None or _rowExpired(row):
                if this._insertOrRevive(fullKey, amount, None):
                    return amount
                continue
            current = int(_decodeText(row["value"]) or 0)
            if not amount:
                return current
            # Written only if nobody changed the value since it was read; otherwise read it again
            if this._query().where("key", fullKey).where("value", row["value"]) \
                    .update({"value": _encodeText(current + amount)}):
                return current + amount

    def forget(this, key: str) -> bool:
        return this._query().where("key", this.prefix + key).delete() > 0

    def flush(this) -> bool:
        this._query().delete()
        return True

    def remainingSeconds(this, key: str) -> int | None:
        row = this._query().where("key", this.prefix + key).first()
        if row is None or row["expiration"] is None:
            return None
        return max(0, int(int(row["expiration"]) - time.time()))

    def lock(this, name: str, seconds: int = 0, owner: str | None = None) -> Lock:
        return _DatabaseLock(this, name, seconds, owner)


def _wholeExpiry(seconds: int | None) -> int | None:
    """Rounded up, so a value lives at least as long as it was asked to."""
    return None if seconds is None else math.ceil(time.time() + seconds)


def _rowExpired(row: dict[str, Any]) -> bool:
    return row["expiration"] is not None and int(row["expiration"]) <= time.time()


def _encodeText(value: Any) -> str:
    import base64

    return base64.b64encode(_serialize(value)).decode("ascii")


def _decodeText(text: str) -> Any:
    import base64

    return _unserialize(base64.b64decode(text))


# Redis --------------------------------------------------------------------------------------------------

_RELEASE_SCRIPT = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"


@awaitable
class _RedisLock(Lock):
    def __init__(this, store: "RedisStore", name: str, seconds: int, owner: str | None = None) -> None:
        super().__init__(name, seconds, owner)
        this.store = store

    def acquire(this) -> bool:
        key = this.store.prefix + this.name
        if this.seconds > 0:
            return this.store.client.set(key, this.ownerToken, ex=this.seconds, nx=True)
        return this.store.client.set(key, this.ownerToken, nx=True)

    def release(this) -> bool:
        return bool(this.store.client.eval(_RELEASE_SCRIPT, [this.store.prefix + this.name], [this.ownerToken]))

    def forceRelease(this) -> None:
        this.store.client.delete(this.store.prefix + this.name)

    def currentOwner(this) -> str | None:
        value = this.store.client.get(this.store.prefix + this.name)
        return value.decode("utf-8") if value is not None else None

    async def _acquireAsync(this) -> bool:
        redis = this.store.asyncRedis()
        if redis is None:
            return await super()._acquireAsync()
        return await redis.set(this.store.prefix + this.name, this.ownerToken, ex=this.seconds if this.seconds > 0 else None, nx=True)

    async def _releaseAsync(this) -> bool:
        redis = this.store.asyncRedis()
        if redis is None:
            return await super()._releaseAsync()
        return bool(await redis.eval(_RELEASE_SCRIPT, [this.store.prefix + this.name], [this.ownerToken]))

    async def _forceReleaseAsync(this) -> None:
        redis = this.store.asyncRedis()
        if redis is None:
            return await super()._forceReleaseAsync()
        await redis.delete(this.store.prefix + this.name)


@awaitable
def _forRedis(value: Any) -> bytes:
    """Whole numbers are kept as plain text, which Redis can count on; everything else is pickled."""
    return str(value).encode("ascii") if type(value) is int else _serialize(value)


def _fromRedis(data: bytes) -> Any:
    try:
        return int(data)  # a pickle never reads as a number: neither it nor its signature starts with a digit
    except ValueError:
        return _unserialize(data)


class RedisStore(Store):
    def __init__(this, config: dict[str, Any], client: Any = None) -> None:
        from venom.support.redis import redisConnection

        this.client = client or redisConnection(config.get("connection"))
        this.prefix = str(config.get("prefix") or "")
        this.lockConnection = config.get("lock_connection")

    def get(this, key: str) -> Any:
        value = this.client.get(this.prefix + key)
        return None if value is None else _fromRedis(value)

    def put(this, key: str, value: Any, seconds: int | None) -> bool:
        return this.client.set(this.prefix + key, _forRedis(value), ex=seconds)

    def add(this, key: str, value: Any, seconds: int | None) -> bool:
        return this.client.set(this.prefix + key, _forRedis(value), ex=seconds, nx=True)

    def increment(this, key: str, amount: int = 1) -> int:
        try:
            return this.client.incrby(this.prefix + key, amount)  # one step on the server, and it keeps the expiry
        except Exception as error:  # noqa: BLE001  (each client has its own error)
            if "integer" not in str(error):
                raise
            # Not a plain number: a pickled one from before 0.0.31, or a float
            value = int(this.get(key) or 0) + amount
            ttl = this.client.ttl(this.prefix + key)
            this.put(key, value, ttl if ttl > 0 else None)
            return value

    def forget(this, key: str) -> bool:
        return this.client.delete(this.prefix + key) > 0

    def flush(this) -> bool:
        if this.prefix:
            keys = this.client.keys(this.prefix + "*")
            if keys:
                this.client.delete(*keys)
        else:
            this.client.flushdb()
        return True

    def remainingSeconds(this, key: str) -> int | None:
        ttl = this.client.ttl(this.prefix + key)
        return ttl if ttl > 0 else None

    def lock(this, name: str, seconds: int = 0, owner: str | None = None) -> Lock:
        return _RedisLock(this, name, seconds, owner)

    # Async, on redis.asyncio. A client handed in without an async twin (a test double) falls back
    # to the sync methods on a worker thread.

    def asyncRedis(this) -> Any:
        """The async client for this store's connection, None when the client has none."""
        makeAsync = getattr(this.client, "asyncClient", None)
        return makeAsync() if makeAsync is not None else None

    async def _getAsync(this, key: str) -> Any:
        redis = this.asyncRedis()
        if redis is None:
            return await super()._getAsync(key)
        value = await redis.get(this.prefix + key)
        return None if value is None else _fromRedis(value)

    async def _putAsync(this, key: str, value: Any, seconds: int | None) -> bool:
        redis = this.asyncRedis()
        if redis is None:
            return await super()._putAsync(key, value, seconds)
        return await redis.set(this.prefix + key, _forRedis(value), ex=seconds)

    async def _addAsync(this, key: str, value: Any, seconds: int | None) -> bool:
        redis = this.asyncRedis()
        if redis is None:
            return await super()._addAsync(key, value, seconds)
        return await redis.set(this.prefix + key, _forRedis(value), ex=seconds, nx=True)

    async def _foreverAsync(this, key: str, value: Any) -> bool:
        return await this._putAsync(key, value, None)

    async def _incrementAsync(this, key: str, amount: int = 1) -> int:
        redis = this.asyncRedis()
        if redis is None:
            return await super()._incrementAsync(key, amount)
        try:
            return await redis.incrby(this.prefix + key, amount)
        except Exception as error:  # noqa: BLE001  (each client has its own error)
            if "integer" not in str(error):
                raise
            value = int(await this._getAsync(key) or 0) + amount
            ttl = await redis.ttl(this.prefix + key)
            await this._putAsync(key, value, ttl if ttl > 0 else None)
            return value

    async def _decrementAsync(this, key: str, amount: int = 1) -> int:
        return await this._incrementAsync(key, -amount)

    async def _forgetAsync(this, key: str) -> bool:
        redis = this.asyncRedis()
        if redis is None:
            return await super()._forgetAsync(key)
        return await redis.delete(this.prefix + key) > 0

    async def _flushAsync(this) -> bool:
        redis = this.asyncRedis()
        if redis is None:
            return await super()._flushAsync()
        if this.prefix:
            keys = await redis.keys(this.prefix + "*")
            if keys:
                await redis.delete(*keys)
        else:
            await redis.flushdb()
        return True

    async def _manyAsync(this, keys: list[str]) -> dict[str, Any]:
        return {key: await this._getAsync(key) for key in keys}

    async def _putManyAsync(this, values: dict[str, Any], seconds: int | None) -> bool:
        results = [await this._putAsync(key, value, seconds) for key, value in values.items()]
        return all(results)


# Memcached ----------------------------------------------------------------------------------------------

_MEMCACHED_PICKLED = 1
_MEMCACHED_NUMBER = 2        # whole numbers are stored as digits, so memcached itself can count them


class _MemcachedLock(Lock):
    def __init__(this, store: "MemcachedStore", name: str, seconds: int, owner: str | None = None) -> None:
        super().__init__(name, seconds, owner)
        this.store = store

    def _key(this) -> str:
        return this.store.prefix + this.name

    def acquire(this) -> bool:
        return this.store.client.add(this._key(), this.ownerToken.encode("utf-8"), 0, this.seconds or None)

    def release(this) -> bool:
        if this.isOwnedByCurrentProcess():
            return this.store.client.delete(this._key())
        return False

    def forceRelease(this) -> None:
        this.store.client.delete(this._key())

    def currentOwner(this) -> str | None:
        found = this.store.client.get(this._key())
        return found[0].decode("utf-8") if found is not None else None


class MemcachedStore(Store):
    """A memcached server, or several. config/cache.py:

        'memcached': {'driver': 'memcached',
                      'servers': [{'host': env('MEMCACHED_HOST', '127.0.0.1'),
                                   'port': env('MEMCACHED_PORT', 11211), 'weight': 100}]}
    """

    def __init__(this, config: dict[str, Any], client: Any = None) -> None:
        from venom.support.memcached import MemcachedClient

        this.client = client or MemcachedClient.fromConfig(config)
        this.prefix = str(config.get("prefix") or "")

    @staticmethod
    def _encode(value: Any) -> tuple[bytes, int]:
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return str(value).encode("ascii"), _MEMCACHED_NUMBER
        return _serialize(value), _MEMCACHED_PICKLED

    def get(this, key: str) -> Any:
        found = this.client.get(this.prefix + key)
        if found is None:
            return None
        data, flags = found
        return int(data) if flags == _MEMCACHED_NUMBER else _unserialize(data)

    def put(this, key: str, value: Any, seconds: int | None) -> bool:
        data, flags = this._encode(value)
        return this.client.set(this.prefix + key, data, flags, seconds)

    def add(this, key: str, value: Any, seconds: int | None) -> bool:
        data, flags = this._encode(value)
        return this.client.add(this.prefix + key, data, flags, seconds)

    def increment(this, key: str, amount: int = 1) -> int:
        if amount < 0:
            return this.decrement(key, -amount)
        fullKey = this.prefix + key
        while True:
            counted = this.client.incr(fullKey, amount)
            if counted is not None:
                return counted
            if this.client.add(fullKey, str(amount).encode("ascii"), _MEMCACHED_NUMBER, None):
                return amount

    def decrement(this, key: str, amount: int = 1) -> int:
        """Memcached never counts below zero."""
        if amount < 0:
            return this.increment(key, -amount)
        fullKey = this.prefix + key
        counted = this.client.decr(fullKey, amount)
        if counted is not None:
            return counted
        this.client.add(fullKey, b"0", _MEMCACHED_NUMBER, None)
        return 0

    def forget(this, key: str) -> bool:
        return this.client.delete(this.prefix + key)

    def flush(this) -> bool:
        """Empties the whole server: memcached cannot remove only the keys with a prefix."""
        this.client.flushAll()
        return True

    def lock(this, name: str, seconds: int = 0, owner: str | None = None) -> Lock:
        return _MemcachedLock(this, name, seconds, owner)


# DynamoDB -----------------------------------------------------------------------------------------------

_DYNAMODB_FOREVER_SECONDS = 60 * 60 * 24 * 365 * 5


class _DynamoDbLock(Lock):
    def __init__(this, store: "DynamoDbStore", name: str, seconds: int, owner: str | None = None) -> None:
        super().__init__(name, seconds, owner)
        this.store = store

    def acquire(this) -> bool:
        return this.store.add(this.name, this.ownerToken, this.seconds or 86400)

    def release(this) -> bool:
        if this.isOwnedByCurrentProcess():
            return this.store.forget(this.name)
        return False

    def forceRelease(this) -> None:
        this.store.forget(this.name)

    def currentOwner(this) -> str | None:
        return this.store.get(this.name)


class DynamoDbStore(Store):
    """An Amazon DynamoDB table. Needs boto3 (pip install "venom-framework[dynamodb]").

        'dynamodb': {'driver': 'dynamodb', 'key': env('AWS_ACCESS_KEY_ID'), 'secret': env('AWS_SECRET_ACCESS_KEY'),
                     'region': env('AWS_DEFAULT_REGION', 'us-east-1'), 'table': env('DYNAMODB_CACHE_TABLE', 'cache'),
                     'endpoint': env('DYNAMODB_ENDPOINT')}

    The table needs a string partition key named `key`. Turn on its time-to-live on the
    `expires_at` attribute and DynamoDB removes old entries by itself.
    """

    def __init__(this, config: dict[str, Any], client: Any = None) -> None:
        this.table = str(config.get("table") or "cache")
        this.prefix = str(config.get("prefix") or "")
        attributes = config.get("attributes") or {}
        this.keyAttribute = str(attributes.get("key") or "key")
        this.valueAttribute = str(attributes.get("value") or "value")
        this.expirationAttribute = str(attributes.get("expiration") or "expires_at")
        this.client = client or this._makeClient(config)

    @staticmethod
    def _makeClient(config: dict[str, Any]) -> Any:
        try:
            import boto3
        except ImportError as missing:
            raise RuntimeError('The dynamodb cache store needs boto3: pip install "venom-framework[dynamodb]"') from missing
        options: dict[str, Any] = {"region_name": config.get("region") or "us-east-1"}
        if config.get("key") and config.get("secret"):
            options["aws_access_key_id"] = config["key"]
            options["aws_secret_access_key"] = config["secret"]
            if config.get("token"):
                options["aws_session_token"] = config["token"]
        if config.get("endpoint"):
            options["endpoint_url"] = config["endpoint"]
        return boto3.client("dynamodb", **options)

    # Values: a number is stored as a DynamoDB number, so the table itself can count it; anything
    # else is pickled and stored as text.

    @staticmethod
    def _isNumber(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool)

    def _encode(this, value: Any) -> dict[str, str]:
        return {"N": str(value)} if this._isNumber(value) else {"S": _encodeText(value)}

    @staticmethod
    def _decode(attribute: dict[str, Any]) -> Any:
        if "N" in attribute:
            number = float(attribute["N"])
            return int(number) if number.is_integer() else number
        return _decodeText(attribute["S"])

    def _key(this, key: str) -> dict[str, dict[str, str]]:
        return {this.keyAttribute: {"S": this.prefix + key}}

    def _expiresAt(this, seconds: int | None) -> str:
        return str(math.ceil(time.time() + (seconds if seconds is not None else _DYNAMODB_FOREVER_SECONDS)))

    def _isExpired(this, item: dict[str, Any]) -> bool:
        expiry = item.get(this.expirationAttribute)
        return expiry is not None and int(float(expiry["N"])) <= time.time()

    def get(this, key: str) -> Any:
        response = this.client.get_item(TableName=this.table, ConsistentRead=True, Key=this._key(key))
        item = response.get("Item")
        if not item or this._isExpired(item) or this.valueAttribute not in item:
            return None
        return this._decode(item[this.valueAttribute])

    def many(this, keys: list[str]) -> dict[str, Any]:
        if not keys:
            return {}
        found: dict[str, Any] = {key: None for key in keys}
        wanted = {this.prefix + key: key for key in keys}
        names = list(wanted)
        for start in range(0, len(names), 100):         # DynamoDB reads at most 100 items in one call
            batch = names[start:start + 100]
            response = this.client.batch_get_item(RequestItems={this.table: {
                "ConsistentRead": True, "Keys": [{this.keyAttribute: {"S": name}} for name in batch]}})
            for item in response.get("Responses", {}).get(this.table, []):
                if not this._isExpired(item) and this.valueAttribute in item:
                    found[wanted[item[this.keyAttribute]["S"]]] = this._decode(item[this.valueAttribute])
        return found

    def put(this, key: str, value: Any, seconds: int | None) -> bool:
        this.client.put_item(TableName=this.table, Item={
            **this._key(key),
            this.valueAttribute: this._encode(value),
            this.expirationAttribute: {"N": this._expiresAt(seconds)},
        })
        return True

    def add(this, key: str, value: Any, seconds: int | None) -> bool:
        """Store only when the key is missing or has expired. One step on the server."""
        try:
            this.client.put_item(
                TableName=this.table,
                Item={**this._key(key), this.valueAttribute: this._encode(value),
                      this.expirationAttribute: {"N": this._expiresAt(seconds)}},
                ConditionExpression="attribute_not_exists(#key) OR #expires_at < :now",
                ExpressionAttributeNames={"#key": this.keyAttribute, "#expires_at": this.expirationAttribute},
                ExpressionAttributeValues={":now": {"N": str(int(time.time()))}},
            )
            return True
        except Exception as problem:      # noqa: BLE001 - botocore's ClientError, read by its code
            if _dynamoErrorCode(problem) == "ConditionalCheckFailedException":
                return False
            raise

    def increment(this, key: str, amount: int = 1) -> int:
        try:
            response = this.client.update_item(
                TableName=this.table, Key=this._key(key),
                ConditionExpression="attribute_exists(#key) AND #expires_at > :now",
                UpdateExpression="SET #value = #value + :amount",
                ExpressionAttributeNames={"#key": this.keyAttribute, "#value": this.valueAttribute,
                                          "#expires_at": this.expirationAttribute},
                ExpressionAttributeValues={":now": {"N": str(int(time.time()))}, ":amount": {"N": str(amount)}},
                ReturnValues="UPDATED_NEW",
            )
            number = float(response["Attributes"][this.valueAttribute]["N"])
            return int(number) if number.is_integer() else number      # type: ignore[return-value]
        except Exception as problem:      # noqa: BLE001
            if _dynamoErrorCode(problem) != "ConditionalCheckFailedException":
                raise
        # Missing or expired: start counting from the amount
        if this.add(key, amount, None):
            return amount
        return this.increment(key, amount)

    def forever(this, key: str, value: Any) -> bool:
        return this.put(key, value, None)

    def forget(this, key: str) -> bool:
        this.client.delete_item(TableName=this.table, Key=this._key(key))
        return True

    def flush(this) -> bool:
        raise RuntimeError("DynamoDB cannot empty a whole table. Create a new table for the cache instead.")

    def remainingSeconds(this, key: str) -> int | None:
        response = this.client.get_item(TableName=this.table, ConsistentRead=True, Key=this._key(key))
        item = response.get("Item")
        if not item or this.expirationAttribute not in item:
            return None
        return max(0, int(float(item[this.expirationAttribute]["N"]) - time.time()))

    def lock(this, name: str, seconds: int = 0, owner: str | None = None) -> Lock:
        return _DynamoDbLock(this, name, seconds, owner)


def _dynamoErrorCode(problem: Exception) -> str:
    response = getattr(problem, "response", None)
    if isinstance(response, dict):
        return str(response.get("Error", {}).get("Code") or "")
    return ""


# Null ---------------------------------------------------------------------------------------------------

class NullStore(ArrayStore):
    def put(this, key: str, value: Any, seconds: int | None) -> bool:
        return False

    def get(this, key: str) -> Any:
        return None

    def increment(this, key: str, amount: int = 1) -> int:
        return amount


__all__ = ["ArrayStore", "DatabaseStore", "FileStore", "Lock", "LockTimeoutException", "NullStore", "RedisStore", "Store"]
