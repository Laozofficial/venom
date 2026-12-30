"""The Session object and the places it can live."""

from __future__ import annotations

import random
import secrets
import os
import threading
import time
from pathlib import Path
from typing import Any

from venom.http.cookies import Signer
from venom.session.values import fromText, toText
from venom.support.asynchronous import isAsync, runSync
from venom.support.awaitable import awaitable, syncCode
from venom.support.files import whenFree


_sweeping = threading.Lock()


@awaitable
class Session:
    def __init__(this, store: "SessionStore", identifier: str | None = None) -> None:
        this.store = store
        this.identifier = identifier if identifier and this.isValidId(identifier) else this.generateId()
        this.attributes: dict[str, Any] = {}
        this.started = False

    # Lifecycle ----------------------------------------------------------------------------------

    def start(this) -> "Session":
        return this._startWith(this.store.read(this.identifier))

    def _startWith(this, data: dict[str, Any] | None) -> "Session":
        this.attributes = data or {}
        if "_token" not in this.attributes:
            this.regenerateToken()
        this.started = True
        return this

    def save(this) -> None:
        this.ageFlashData()
        this.store.write(this.identifier, this.attributes)

    # Async: load and save without holding up the event loop. Reading and writing the attributes
    # in between (get, put, flash...) is in memory, so it stays sync in async code too.

    async def _startAsync(this) -> "Session":
        return this._startWith(await _storeCall(this.store, "read", this.identifier))

    async def _saveAsync(this) -> None:
        this.ageFlashData()
        await _storeCall(this.store, "write", this.identifier, this.attributes)

    async def _regenerateAsync(this, destroy: bool = False) -> bool:
        return await this._migrateAsync(destroy)

    async def _migrateAsync(this, destroy: bool = False) -> bool:
        if destroy:
            await _storeCall(this.store, "destroy", this.identifier)
        this.identifier = this.generateId()
        return True

    async def _invalidateAsync(this) -> bool:
        with syncCode():  # the store answers in place
            this.flush()
        return await this._migrateAsync(True)

    def getId(this) -> str:
        return this.identifier

    def setId(this, identifier: str) -> None:
        this.identifier = identifier if this.isValidId(identifier) else this.generateId()

    def isStarted(this) -> bool:
        return this.started

    @staticmethod
    def isValidId(identifier: Any) -> bool:
        return isinstance(identifier, str) and len(identifier) == 40 and identifier.isalnum()

    @staticmethod
    def generateId() -> str:
        return secrets.token_hex(20)

    def regenerate(this, destroy: bool = False) -> bool:
        """A new id for the same data; Laravel does this on login to stop session fixation."""
        return this.migrate(destroy)

    def migrate(this, destroy: bool = False) -> bool:
        if destroy:
            this.store.destroy(this.identifier)
        this.identifier = this.generateId()
        return True

    def invalidate(this) -> bool:
        this.flush()
        return this.migrate(True)

    # Reading and writing -------------------------------------------------------------------------

    def all(this) -> dict[str, Any]:
        return dict(this.attributes)

    def has(this, key: str) -> bool:
        return this.attributes.get(key) is not None

    def exists(this, key: str) -> bool:
        return key in this.attributes

    def missing(this, key: str) -> bool:
        return not this.exists(key)

    def get(this, key: str, default: Any = None) -> Any:
        return this.attributes.get(key, default)

    def put(this, key: str | dict[str, Any], value: Any = None) -> None:
        if isinstance(key, dict):
            this.attributes.update(key)
        else:
            this.attributes[key] = value

    def push(this, key: str, value: Any) -> None:
        items = list(this.attributes.get(key) or [])
        items.append(value)
        this.attributes[key] = items

    def increment(this, key: str, amount: int = 1) -> int:
        this.attributes[key] = int(this.attributes.get(key) or 0) + amount
        return this.attributes[key]

    def decrement(this, key: str, amount: int = 1) -> int:
        return this.increment(key, -amount)

    def pull(this, key: str, default: Any = None) -> Any:
        return this.attributes.pop(key, default)

    def forget(this, keys: str | list[str]) -> None:
        for key in ([keys] if isinstance(keys, str) else keys):
            this.attributes.pop(key, None)

    remove = pull

    def flush(this) -> None:
        this.attributes = {}

    def only(this, keys: list[str]) -> dict[str, Any]:
        return {key: this.attributes[key] for key in keys if key in this.attributes}

    def remember(this, key: str, callback: Any) -> Any:
        if key not in this.attributes:
            this.attributes[key] = callback()
        return this.attributes[key]

    # Flash data --------------------------------------------------------------------------------

    def flash(this, key: str, value: Any = True) -> None:
        this.put(key, value)
        this.push("_flash.new", key)
        this.removeFromOldFlashData([key])

    def now(this, key: str, value: Any) -> None:
        this.put(key, value)
        this.push("_flash.old", key)

    def reflash(this) -> None:
        this.mergeNewFlashes(this.get("_flash.old", []))
        this.put("_flash.old", [])

    def keep(this, keys: str | list[str]) -> None:
        keys = [keys] if isinstance(keys, str) else list(keys)
        this.mergeNewFlashes(keys)
        this.removeFromOldFlashData(keys)

    def mergeNewFlashes(this, keys: list[str]) -> None:
        current = list(this.get("_flash.new", []))
        this.put("_flash.new", current + [key for key in keys if key not in current])

    def removeFromOldFlashData(this, keys: list[str]) -> None:
        this.put("_flash.old", [key for key in this.get("_flash.old", []) if key not in keys])

    def ageFlashData(this) -> None:
        this.forget(this.get("_flash.old", []))
        this.put("_flash.old", this.get("_flash.new", []))
        this.put("_flash.new", [])

    def hasOldInput(this, key: str | None = None) -> bool:
        old = this.get("_old_input", {})
        return bool(old) if key is None else key in old

    def getOldInput(this, key: str | None = None, default: Any = None) -> Any:
        old = this.get("_old_input", {})
        return old if key is None else old.get(key, default)

    def flashInput(this, values: dict[str, Any]) -> None:
        this.flash("_old_input", values)

    # CSRF token ---------------------------------------------------------------------------------

    def token(this) -> str:
        if not this.attributes.get("_token"):
            this.regenerateToken()
        return this.attributes["_token"]

    def regenerateToken(this) -> None:
        this.attributes["_token"] = secrets.token_hex(20)

    # URLs ----------------------------------------------------------------------------------------

    def previousUrl(this) -> str | None:
        return this.get("_previous.url")

    def setPreviousUrl(this, url: str) -> None:
        this.put("_previous.url", url)

    def __contains__(this, key: str) -> bool:
        return key in this.attributes

    def __getitem__(this, key: str) -> Any:
        return this.attributes[key]

    def __setitem__(this, key: str, value: Any) -> None:
        this.attributes[key] = value


async def _storeCall(store: Any, method: str, *args: Any) -> Any:
    """store._<method>Async(*args), or the sync method on a worker thread for a store of your own."""
    asyncMethod = getattr(store, "_" + method + "Async", None)
    if asyncMethod is not None:
        return await asyncMethod(*args)
    plain = getattr(store, method)
    if isAsync(plain):                        # one of your own written as `async def`
        return await plain(*args)
    return await runSync(plain, *args)


@awaitable
class SessionStore:
    def read(this, identifier: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def write(this, identifier: str, data: dict[str, Any]) -> None:
        raise NotImplementedError

    def destroy(this, identifier: str) -> None:
        raise NotImplementedError

    def gc(this, lifetimeMinutes: int) -> None:
        pass

    # Async: a store with no async library (file, database) runs the sync method on a worker thread.

    async def _readAsync(this, identifier: str) -> dict[str, Any] | None:
        return await runSync(this.read, identifier)

    async def _writeAsync(this, identifier: str, data: dict[str, Any]) -> None:
        await runSync(this.write, identifier, data)

    async def _destroyAsync(this, identifier: str) -> None:
        await runSync(this.destroy, identifier)

    async def _gcAsync(this, lifetimeMinutes: int) -> None:
        await runSync(this.gc, lifetimeMinutes)


@awaitable
class _InMemorySessionStore(SessionStore):
    """For a store that keeps its sessions in memory (array, cookie): async calls answer in place."""

    async def _readAsync(this, identifier: str) -> dict[str, Any] | None:
        with syncCode():  # the store answers in place
            return this.read(identifier)

    async def _writeAsync(this, identifier: str, data: dict[str, Any]) -> None:
        with syncCode():  # the store answers in place
            this.write(identifier, data)

    async def _destroyAsync(this, identifier: str) -> None:
        with syncCode():  # the store answers in place
            this.destroy(identifier)

    async def _gcAsync(this, lifetimeMinutes: int) -> None:
        with syncCode():  # the store answers in place
            this.gc(lifetimeMinutes)


class ArraySessionStore(_InMemorySessionStore):
    def __init__(this) -> None:
        this.sessions: dict[str, str] = {}

    def read(this, identifier: str) -> dict[str, Any] | None:
        stored = this.sessions.get(identifier)
        return (fromText(stored) or None) if stored else None

    def write(this, identifier: str, data: dict[str, Any]) -> None:
        this.sessions[identifier] = toText(data)

    def destroy(this, identifier: str) -> None:
        this.sessions.pop(identifier, None)


class FileSessionStore(SessionStore):
    def __init__(this, folder: Path, lifetimeMinutes: int = 120) -> None:
        this.folder = Path(folder)
        this.lifetime = lifetimeMinutes

    def _path(this, identifier: str) -> Path:
        return this.folder / identifier

    def read(this, identifier: str) -> dict[str, Any] | None:
        path = this._path(identifier)
        if not path.is_file():
            return None
        try:
            if path.stat().st_mtime < time.time() - this.lifetime * 60:
                whenFree(lambda: path.unlink(missing_ok=True), path)
                return None
            return fromText(whenFree(lambda: path.read_text(encoding="utf-8"), path))
        except (FileNotFoundError, ValueError):
            return None  # another request logged out at this moment, or the file is not a session

    def write(this, identifier: str, data: dict[str, Any]) -> None:
        payload = toText(data).encode("utf-8")
        path = this._path(identifier)
        # Written beside the session and then swapped in, so a request reading it never finds half a file
        temporary = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
        try:
            temporary.write_bytes(payload)
        except FileNotFoundError:
            # The folder is made on the first write, not asked about on every one
            this.folder.mkdir(parents=True, exist_ok=True)
            temporary.write_bytes(payload)
        try:
            whenFree(lambda: os.replace(temporary, path), path)
        except OSError:
            temporary.unlink(missing_ok=True)
            raise

    def destroy(this, identifier: str) -> None:
        path = this._path(identifier)
        whenFree(lambda: path.unlink(missing_ok=True), path)

    def gc(this, lifetimeMinutes: int) -> None:
        if not this.folder.is_dir():
            return
        # One sweep at a time: on a busy site a second request must not walk the folder while
        # the first is still at it. The one that finds a sweep running skips its turn.
        if not _sweeping.acquire(blocking=False):
            return
        try:
            limit = time.time() - lifetimeMinutes * 60
            with os.scandir(this.folder) as entries:
                for entry in entries:
                    if entry.name.startswith("."):
                        continue
                    try:
                        if entry.is_file() and entry.stat().st_mtime < limit:
                            os.unlink(entry.path)
                    except FileNotFoundError:
                        continue  # another worker removed it first
        finally:
            _sweeping.release()


class DatabaseSessionStore(SessionStore):
    """A `sessions` table: id (string, primary), user_id, ip_address, user_agent, payload (text),
    last_activity (integer). Same columns as Laravel's."""

    def __init__(this, connection: Any, table: str = "sessions", lifetimeMinutes: int = 120) -> None:
        this.connection = connection
        this.table = table
        this.lifetime = lifetimeMinutes
        this.request: Any = None

    def _query(this):
        return this.connection.table(this.table)

    def read(this, identifier: str) -> dict[str, Any] | None:
        row = this._query().where("id", identifier).first()
        if not row:
            return None
        if int(row.get("last_activity") or 0) < time.time() - this.lifetime * 60:
            this.destroy(identifier)
            return None
        try:
            return fromText(row["payload"])
        except (ValueError, TypeError):
            return None

    def write(this, identifier: str, data: dict[str, Any]) -> None:
        payload = {"payload": toText(data), "last_activity": int(time.time()),
                   "user_id": _userIdIn(data), "ip_address": _ip(this.request), "user_agent": _userAgent(this.request)}
        if this._query().where("id", identifier).exists():
            this._query().where("id", identifier).update(payload)
            return
        try:
            this._query().insert({"id": identifier, **payload})
        except Exception:  # noqa: BLE001  (another request of the same browser saved this session first)
            if not this._query().where("id", identifier).exists():
                raise
            this._query().where("id", identifier).update(payload)

    def destroy(this, identifier: str) -> None:
        this._query().where("id", identifier).delete()

    def gc(this, lifetimeMinutes: int) -> None:
        this._query().where("last_activity", "<", int(time.time() - lifetimeMinutes * 60)).delete()


class CookieSessionStore(_InMemorySessionStore):
    """The whole session rides in an encrypted cookie: the visitor can neither read nor change it.
    The store keeps the loaded payload per id for the length of a request; the StartSession
    middleware writes the cookie."""

    def __init__(this, signer: Signer, lifetimeMinutes: int = 120) -> None:
        this.signer = signer
        this.lifetime = lifetimeMinutes
        this.incoming: dict[str, dict[str, Any]] = {}
        this.outgoing: dict[str, str] = {}

    def load(this, identifier: str, cookieValue: str | None) -> None:
        # A cookie from before 1.0 is signed but readable. It is taken once more, and written back encrypted.
        payload = this.signer.decrypt(cookieValue, identifier) or this.signer.unsign(cookieValue)
        if payload is None:
            return
        try:
            data = fromText(payload)
        except ValueError:
            return
        if isinstance(data, dict) and data.get("_expires", 0) > time.time():
            this.incoming[identifier] = data.get("data", {})

    def read(this, identifier: str) -> dict[str, Any] | None:
        return this.incoming.get(identifier)

    def write(this, identifier: str, data: dict[str, Any]) -> None:
        payload = toText({"data": data, "_expires": time.time() + this.lifetime * 60})
        this.outgoing[identifier] = this.signer.encrypt(payload, identifier)

    def destroy(this, identifier: str) -> None:
        this.incoming.pop(identifier, None)
        this.outgoing.pop(identifier, None)


@awaitable
class RedisSessionStore(SessionStore):
    """Sessions in Redis, each under its own key that expires with the session lifetime. Uses the
    connection named by the session config's `connection` (config/database.py, under `redis`)."""

    def __init__(this, client: Any, lifetimeMinutes: int = 120, prefix: str = "venom_session:") -> None:
        this.client = client
        this.lifetimeMinutes = lifetimeMinutes
        this.prefix = prefix

    def _key(this, identifier: str) -> str:
        return this.prefix + identifier

    def read(this, identifier: str) -> dict[str, Any] | None:
        return this._decoded(this.client.get(this._key(identifier)))

    @staticmethod
    def _decoded(raw: Any) -> dict[str, Any] | None:
        if not raw:
            return None
        try:
            return fromText(raw)
        except ValueError:
            return None

    def _seconds(this) -> int:
        return max(60, this.lifetimeMinutes * 60)

    def write(this, identifier: str, data: dict[str, Any]) -> None:
        this.client.set(this._key(identifier), toText(data), ex=this._seconds())

    def destroy(this, identifier: str) -> None:
        this.client.delete(this._key(identifier))

    def gc(this, lifetimeMinutes: int) -> None:
        """Redis expires the keys itself."""

    # Async, on redis.asyncio. A client without an async twin (a test double) runs on a worker thread.

    def _asyncRedis(this) -> Any:
        makeAsync = getattr(this.client, "asyncClient", None)
        return makeAsync() if makeAsync is not None else None

    async def _readAsync(this, identifier: str) -> dict[str, Any] | None:
        redis = this._asyncRedis()
        if redis is None:
            return await super()._readAsync(identifier)
        return this._decoded(await redis.get(this._key(identifier)))

    async def _writeAsync(this, identifier: str, data: dict[str, Any]) -> None:
        redis = this._asyncRedis()
        if redis is None:
            return await super()._writeAsync(identifier, data)
        await redis.set(this._key(identifier), toText(data), ex=this._seconds())

    async def _destroyAsync(this, identifier: str) -> None:
        redis = this._asyncRedis()
        if redis is None:
            return await super()._destroyAsync(identifier)
        await redis.delete(this._key(identifier))

    async def _gcAsync(this, lifetimeMinutes: int) -> None:
        """Redis expires the keys itself."""


@awaitable
class SessionManager:
    """Reads config/session.py and hands out Session objects for the chosen driver."""

    def __init__(this, settings: dict[str, Any] | None, appName: str = "venom", basePath: Path | None = None,
                 appKey: str = "", connectionResolver: Any = None, previousKeys: Any = ()) -> None:
        settings = dict(settings or {})
        this.driver = settings.get("driver", "file")
        this.lifetime = int(settings.get("lifetime", 120))
        this.expireOnClose = bool(settings.get("expire_on_close", False))
        this.cookieName = settings.get("cookie") or f"{_slug(appName)}_session"
        this.path = settings.get("path", "/")
        this.domain = settings.get("domain")
        # None (the default) means: secure when the request came over HTTPS. True or False always win.
        secure = settings.get("secure")
        this.secure = None if secure is None or str(secure).lower() in ("", "auto", "null") else bool(secure)
        this.httpOnly = bool(settings.get("http_only", True))
        this.sameSite = settings.get("same_site", "lax")
        this.lottery = settings.get("lottery", [2, 100])
        this.table = settings.get("table", "sessions")
        this.connection = settings.get("connection")
        folder = Path(settings.get("files") or "storage/framework/sessions")
        if not folder.is_absolute() and basePath:
            folder = Path(basePath) / folder
        this.folder = folder
        this.signer = Signer(appKey, previousKeys)
        this.connectionResolver = connectionResolver
        this._array = ArraySessionStore()
        this._file: FileSessionStore | None = None
        this._redis: RedisSessionStore | None = None
        this.redisPrefix = str(settings.get("prefix") or f"{_slug(appName)}_session:")
        this._customDrivers: dict[str, Any] = {}

    def extend(this, driver: str, factory: Any) -> "SessionManager":
        this._customDrivers[driver] = factory
        return this

    def store(this) -> SessionStore:
        if this.driver in this._customDrivers:
            return this._customDrivers[this.driver](this)
        if this.driver == "array":
            return this._array
        if this.driver == "cookie":
            return CookieSessionStore(this.signer, this.lifetime)
        if this.driver == "database":
            if this.connectionResolver is None:
                raise ValueError("The database session driver needs a database connection.")
            return DatabaseSessionStore(this.connectionResolver(this.connection), this.table, this.lifetime)
        if this.driver == "file":
            if this._file is None:
                this._file = FileSessionStore(this.folder, this.lifetime)
            return this._file
        if this.driver == "redis":
            if this._redis is None:
                from venom.support.redis import redisConnection

                this._redis = RedisSessionStore(redisConnection(this.connection), this.lifetime, this.redisPrefix)
            return this._redis
        raise ValueError(f"Session driver [{this.driver}] is not supported. Use file, cookie, database, redis or array.")

    def fromRequest(this, request: Any) -> Session:
        return this._sessionFor(request).start()

    async def _fromRequestAsync(this, request: Any) -> Session:
        """fromRequest for async code: the session is read without holding up the event loop."""
        return await this._sessionFor(request)._startAsync()

    def _sessionFor(this, request: Any) -> Session:
        """The session the request's cookie names, not yet read from its store."""
        session = this.fromCookie(request.cookie(this.cookieName) if request is not None else None)
        if isinstance(session.store, DatabaseSessionStore):
            session.store.request = request
        return session

    def fromCookie(this, raw: str | None) -> Session:
        """The session a cookie value names, not yet read from its store: a new one when it names none."""
        store = this.store()
        if isinstance(store, CookieSessionStore):
            identifier = raw[:40] if raw else None
            if identifier and raw and len(raw) > 41:
                store.load(identifier, raw[41:])
        else:
            identifier = this.signer.unsign(raw)
        return Session(store, identifier)

    # Around a request: what the StartSession middleware does, in one place for sync and async.

    def startRequest(this, request: Any) -> Session:
        """Load the request's session, make it the current one, and now and then sweep old ones."""
        session = this.fromRequest(request)
        this._makeCurrent(session)
        if this.shouldCollectGarbage():
            session.store.gc(this.lifetime)
        return session

    async def startRequestAsync(this, request: Any) -> Session:
        """startRequest for a request whose action is async: nothing here blocks the event loop."""
        session = await this._fromRequestAsync(request)
        this._makeCurrent(session)
        if this.shouldCollectGarbage():
            await _storeCall(session.store, "gc", this.lifetime)
        return session

    def finishRequest(this, request: Any, session: Session) -> None:
        """Save the session and queue its cookie, whether or not the action returned."""
        this._rememberPreviousUrl(request, session)
        session.save()
        this._queueCookie(session, request)

    async def finishRequestAsync(this, request: Any, session: Session) -> None:
        this._rememberPreviousUrl(request, session)
        await session._saveAsync()
        this._queueCookie(session, request)

    def _makeCurrent(this, session: Session) -> None:
        from venom.foundation.context import context

        requestContext = context()
        requestContext.set("session", session)
        auth = requestContext.get("auth")
        if auth is not None:
            auth.session = session

    @staticmethod
    def _rememberPreviousUrl(request: Any, session: Session) -> None:
        if request.isMethod("GET") and not request.ajax() and not request.wantsJson():
            session.setPreviousUrl(request.fullUrl())

    def secureFor(this, request: Any) -> bool:
        """Whether this request's session cookies get the Secure flag: the `secure` setting when it is
        set, else whether the visitor is on HTTPS (through a trusted proxy counts)."""
        if this.secure is not None:
            return this.secure
        return bool(request is not None and hasattr(request, "secure") and request.secure())

    def _queueCookie(this, session: Session, request: Any = None) -> None:
        from venom.foundation.context import context

        cookies = context().get("cookies")
        if cookies is not None:
            cookies.queue(this.cookieName, this.cookieValue(session), None if this.expireOnClose else this.lifetime,
                          path=this.path, domain=this.domain, secure=this.secureFor(request), httpOnly=this.httpOnly,
                          sameSite=this.sameSite)

    def cookieValue(this, session: Session) -> str:
        store = session.store
        if isinstance(store, CookieSessionStore):
            return f"{session.getId()}.{store.outgoing.get(session.getId(), '')}"
        return this.signer.sign(session.getId())

    def shouldCollectGarbage(this) -> bool:
        chances, outOf = (list(this.lottery) + [2, 100])[:2]
        return random.randint(1, int(outOf)) <= int(chances)


def _slug(name: str) -> str:
    return "".join(char.lower() if char.isalnum() else "_" for char in name).strip("_") or "venom"


def _userIdIn(data: dict[str, Any]) -> Any:
    for key, value in data.items():
        if key.startswith("login_"):
            return value
    return None


def _ip(request: Any) -> str | None:
    return request.ip() if request is not None and hasattr(request, "ip") else None


def _userAgent(request: Any) -> str | None:
    return (request.header("user-agent") or "")[:500] if request is not None and hasattr(request, "header") else None
