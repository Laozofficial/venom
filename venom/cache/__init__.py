"""Cache: Laravel's Cache facade, stores, tags, locks and the rate limiter, in the core.

    from venom import Cache, cache

    Cache.put('key', value, 600)                  # seconds, a timedelta, a datetime, or None forever
    Cache.remember('posts', 3600, lambda: Post.all())
    Cache.store('redis').increment('hits')
    Cache.tags(['people', 'authors']).put('john', john, 60)
    with Cache.lock('reports', 10):
        ...

    value = await Cache.get('key')            # async code: the same methods with Async
    posts = await Cache.remember('posts', 3600, loadPosts)
    await Cache.lock('reports', 10).get(buildReport)
    cache('key', 'default')

config/cache.py: a default store and `stores` with drivers array, file, database, redis and null,
plus a prefix. Your own store: Cache.extend('name', lambda config: MyStore()).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import time
from pathlib import Path
from typing import Any, Callable

from venom.cache.stores import (
    ArrayStore,
    DatabaseStore,
    DynamoDbStore,
    FileStore,
    Lock,
    LockTimeoutException,
    MemcachedStore,
    NullStore,
    RedisStore,
    Store,
)
from venom.support.asynchronous import isAsync, awaitCall, runSync
from venom.support.awaitable import awaitable


def secondsFrom(ttl: Any) -> int | None:
    """Laravel's ttl: an int of seconds, a timedelta, a datetime, or None for forever."""
    if ttl is None:
        return None
    if isinstance(ttl, dt.timedelta):
        return max(0, int(ttl.total_seconds()))
    if isinstance(ttl, dt.datetime):
        from venom.support.carbon import momentOf

        return max(0, int(momentOf(ttl) - time.time()))
    return max(0, int(ttl))


@awaitable
class Repository:
    """One store with Laravel's cache API on top."""

    def __init__(this, store: Store, name: str = "", defaultSeconds: int | None = None, events: Any = None) -> None:
        this.store = store
        this.name = name
        this.defaultSeconds = defaultSeconds
        this.events = events

    def getStore(this) -> Store:
        return this.store

    # Reading ----------------------------------------------------------------------------------------

    def get(this, key: str | list[str], default: Any = None) -> Any:
        if isinstance(key, list):
            return this.many(key)
        return this._answer(key, this.store.get(key), default)

    def _answer(this, key: str, value: Any, default: Any) -> Any:
        """What get() hands back for what the store found, firing hit or miss."""
        if value is None:
            this._fire("miss", key)
            return default() if callable(default) else default
        this._fire("hit", key, value)
        return value

    def many(this, keys: list[str] | dict[str, Any]) -> dict[str, Any]:
        defaults = keys if isinstance(keys, dict) else {key: None for key in keys}
        return this._withDefaults(defaults, this.store.many(list(defaults)))

    @staticmethod
    def _withDefaults(defaults: dict[str, Any], found: dict[str, Any]) -> dict[str, Any]:
        return {key: (found.get(key) if found.get(key) is not None else default) for key, default in defaults.items()}

    def has(this, key: str) -> bool:
        return this.store.get(key) is not None

    def missing(this, key: str) -> bool:
        return not this.has(key)

    def pull(this, key: str, default: Any = None) -> Any:
        value = this.get(key, default)
        this.forget(key)
        return value

    # Writing ----------------------------------------------------------------------------------------

    def put(this, key: str | dict[str, Any], value: Any = None, ttl: Any = "default") -> bool:
        if isinstance(key, dict):
            return this.putMany(key, value if value is not None else ttl)
        seconds = this._seconds(ttl)
        if seconds == 0:
            return this.forget(key)
        result = this.store.put(key, value, seconds)
        this._fire("write", key, value, seconds)
        return result

    def set(this, key: str, value: Any, ttl: Any = "default") -> bool:
        return this.put(key, value, ttl)

    def putMany(this, values: dict[str, Any], ttl: Any = "default") -> bool:
        return this.store.putMany(values, this._seconds(ttl))

    def add(this, key: str, value: Any, ttl: Any = "default") -> bool:
        seconds = this._seconds(ttl)
        if seconds == 0:
            return False
        return this.store.add(key, value, seconds)

    def forever(this, key: str, value: Any) -> bool:
        return this.store.forever(key, value)

    def remember(this, key: str, ttl: Any, callback: Callable[[], Any]) -> Any:
        value = this.store.get(key)
        if value is not None:
            return value
        value = callback()
        this.put(key, value, ttl)
        return value

    def rememberForever(this, key: str, callback: Callable[[], Any]) -> Any:
        return this.remember(key, None, callback)

    def sear(this, key: str, callback: Callable[[], Any]) -> Any:
        return this.rememberForever(key, callback)

    def increment(this, key: str, amount: int = 1) -> int:
        return this.store.increment(key, amount)

    def decrement(this, key: str, amount: int = 1) -> int:
        return this.store.decrement(key, amount)

    def forget(this, key: str) -> bool:
        result = this.store.forget(key)
        this._fire("forget", key)
        return result

    def delete(this, key: str) -> bool:
        return this.forget(key)

    def flush(this) -> bool:
        return this.store.flush()

    def clear(this) -> bool:
        return this.flush()

    # Async ------------------------------------------------------------------------------------------
    #
    # The same API for async code: await Cache.get('key'). Keys, TTLs, defaults and events are
    # worked out as above; only the trip to the store is awaited.

    async def _getAsync(this, key: str | list[str], default: Any = None) -> Any:
        if isinstance(key, list):
            return await this._manyAsync(key)
        return this._answer(key, await _storeCall(this.store, "get", key), default)

    async def _manyAsync(this, keys: list[str] | dict[str, Any]) -> dict[str, Any]:
        defaults = keys if isinstance(keys, dict) else {key: None for key in keys}
        return this._withDefaults(defaults, await _storeCall(this.store, "many", list(defaults)))

    async def _hasAsync(this, key: str) -> bool:
        return await _storeCall(this.store, "get", key) is not None

    async def _missingAsync(this, key: str) -> bool:
        return not await this._hasAsync(key)

    async def _pullAsync(this, key: str, default: Any = None) -> Any:
        value = await this._getAsync(key, default)
        await this._forgetAsync(key)
        return value

    async def _putAsync(this, key: str | dict[str, Any], value: Any = None, ttl: Any = "default") -> bool:
        if isinstance(key, dict):
            return await this._putManyAsync(key, value if value is not None else ttl)
        seconds = this._seconds(ttl)
        if seconds == 0:
            return await this._forgetAsync(key)
        result = await _storeCall(this.store, "put", key, value, seconds)
        this._fire("write", key, value, seconds)
        return result

    async def _setAsync(this, key: str, value: Any, ttl: Any = "default") -> bool:
        return await this._putAsync(key, value, ttl)

    async def _putManyAsync(this, values: dict[str, Any], ttl: Any = "default") -> bool:
        return await _storeCall(this.store, "putMany", values, this._seconds(ttl))

    async def _addAsync(this, key: str, value: Any, ttl: Any = "default") -> bool:
        seconds = this._seconds(ttl)
        if seconds == 0:
            return False
        return await _storeCall(this.store, "add", key, value, seconds)

    async def _foreverAsync(this, key: str, value: Any) -> bool:
        return await _storeCall(this.store, "forever", key, value)

    async def _rememberAsync(this, key: str, ttl: Any, callback: Callable[[], Any]) -> Any:
        """remember() for async code. The callback may be async def or sync (a sync one runs on a worker thread)."""
        value = await _storeCall(this.store, "get", key)
        if value is not None:
            return value
        value = await awaitCall(callback)
        await this._putAsync(key, value, ttl)
        return value

    async def _rememberForeverAsync(this, key: str, callback: Callable[[], Any]) -> Any:
        return await this._rememberAsync(key, None, callback)

    async def _searAsync(this, key: str, callback: Callable[[], Any]) -> Any:
        return await this._rememberForeverAsync(key, callback)

    async def _incrementAsync(this, key: str, amount: int = 1) -> int:
        return await _storeCall(this.store, "increment", key, amount)

    async def _decrementAsync(this, key: str, amount: int = 1) -> int:
        return await _storeCall(this.store, "decrement", key, amount)

    async def _forgetAsync(this, key: str) -> bool:
        result = await _storeCall(this.store, "forget", key)
        this._fire("forget", key)
        return result

    async def _deleteAsync(this, key: str) -> bool:
        return await this._forgetAsync(key)

    async def _flushAsync(this) -> bool:
        return await _storeCall(this.store, "flush")

    async def _clearAsync(this) -> bool:
        return await this._flushAsync()

    # Locks and tags ---------------------------------------------------------------------------------

    def lock(this, name: str, seconds: int = 0, owner: str | None = None) -> Lock:
        return this.store.lock(name, seconds, owner)

    def restoreLock(this, name: str, owner: str) -> Lock:
        return this.store.restoreLock(name, owner)

    def tags(this, *names: Any) -> "TaggedCache":
        flat: list[str] = []
        for name in names:
            flat.extend(name if isinstance(name, (list, tuple)) else [name])
        return TaggedCache(this, [str(name) for name in flat])

    def supportsTags(this) -> bool:
        return True

    # Dict style -------------------------------------------------------------------------------------

    def __getitem__(this, key: str) -> Any:
        return this.get(key)

    def __setitem__(this, key: str, value: Any) -> None:
        this.put(key, value)

    def __contains__(this, key: str) -> bool:
        return this.has(key)

    def __delitem__(this, key: str) -> None:
        this.forget(key)

    def _seconds(this, ttl: Any) -> int | None:
        if ttl == "default":
            return this.defaultSeconds
        return secondsFrom(ttl)

    def _fire(this, kind: str, key: str, value: Any = None, seconds: int | None = None) -> None:
        if this.events is not None:
            this.events(kind, this.name, key, value, seconds)


async def _storeCall(store: Any, method: str, *args: Any) -> Any:
    """store._<method>Async(*args), or for a store of your own without async methods, the sync method
    on a worker thread."""
    asyncMethod = getattr(store, "_" + method + "Async", None)
    if asyncMethod is not None:
        return await asyncMethod(*args)
    plain = getattr(store, method)
    if isAsync(plain):                        # one of your own written as `async def`
        return await plain(*args)
    return await runSync(plain, *args)


def _newTagVersion() -> str:
    import secrets

    return secrets.token_hex(8)


def _namespaced(versions: str, key: str) -> str:
    return hashlib.sha1(versions.encode()).hexdigest() + ":" + key


@awaitable
class TaggedCache:
    """Tags without a store that knows them: every tag owns a version id, and a tagged key is
    namespaced by its tags' versions, so flushing a tag renews its id and orphans the old keys."""

    def __init__(this, repository: Repository, tags: list[str]) -> None:
        this.repository = repository
        this.tagNames = tags

    def _versions(this) -> str:
        versions = []
        for tag in this.tagNames:
            tagKey = f"tag:{tag}:key"
            version = this.repository.store.get(tagKey)
            if version is None:
                version = _newTagVersion()
                this.repository.store.forever(tagKey, version)
            versions.append(str(version))
        return "|".join(versions)

    def taggedKey(this, key: str) -> str:
        return _namespaced(this._versions(), key)

    async def _versionsAsync(this) -> str:
        versions = []
        for tag in this.tagNames:
            tagKey = f"tag:{tag}:key"
            version = await _storeCall(this.repository.store, "get", tagKey)
            if version is None:
                version = _newTagVersion()
                await _storeCall(this.repository.store, "forever", tagKey, version)
            versions.append(str(version))
        return "|".join(versions)

    async def _taggedKeyAsync(this, key: str) -> str:
        return _namespaced(await this._versionsAsync(), key)

    async def _getAsync(this, key: str, default: Any = None) -> Any:
        return await this.repository._getAsync(await this._taggedKeyAsync(key), default)

    async def _putAsync(this, key: str, value: Any, ttl: Any = "default") -> bool:
        return await this.repository._putAsync(await this._taggedKeyAsync(key), value, ttl)

    async def _addAsync(this, key: str, value: Any, ttl: Any = "default") -> bool:
        return await this.repository._addAsync(await this._taggedKeyAsync(key), value, ttl)

    async def _foreverAsync(this, key: str, value: Any) -> bool:
        return await this.repository._foreverAsync(await this._taggedKeyAsync(key), value)

    async def _rememberAsync(this, key: str, ttl: Any, callback: Callable[[], Any]) -> Any:
        return await this.repository._rememberAsync(await this._taggedKeyAsync(key), ttl, callback)

    async def _rememberForeverAsync(this, key: str, callback: Callable[[], Any]) -> Any:
        return await this.repository._rememberForeverAsync(await this._taggedKeyAsync(key), callback)

    async def _hasAsync(this, key: str) -> bool:
        return await this.repository._hasAsync(await this._taggedKeyAsync(key))

    async def _pullAsync(this, key: str, default: Any = None) -> Any:
        return await this.repository._pullAsync(await this._taggedKeyAsync(key), default)

    async def _incrementAsync(this, key: str, amount: int = 1) -> int:
        return await this.repository._incrementAsync(await this._taggedKeyAsync(key), amount)

    async def _decrementAsync(this, key: str, amount: int = 1) -> int:
        return await this.repository._decrementAsync(await this._taggedKeyAsync(key), amount)

    async def _forgetAsync(this, key: str) -> bool:
        return await this.repository._forgetAsync(await this._taggedKeyAsync(key))

    async def _flushAsync(this) -> bool:
        for tag in this.tagNames:
            await _storeCall(this.repository.store, "forget", f"tag:{tag}:key")
        return True

    def get(this, key: str, default: Any = None) -> Any:
        return this.repository.get(this.taggedKey(key), default)

    def put(this, key: str, value: Any, ttl: Any = "default") -> bool:
        return this.repository.put(this.taggedKey(key), value, ttl)

    def add(this, key: str, value: Any, ttl: Any = "default") -> bool:
        return this.repository.add(this.taggedKey(key), value, ttl)

    def forever(this, key: str, value: Any) -> bool:
        return this.repository.forever(this.taggedKey(key), value)

    def remember(this, key: str, ttl: Any, callback: Callable[[], Any]) -> Any:
        return this.repository.remember(this.taggedKey(key), ttl, callback)

    def rememberForever(this, key: str, callback: Callable[[], Any]) -> Any:
        return this.repository.rememberForever(this.taggedKey(key), callback)

    def has(this, key: str) -> bool:
        return this.repository.has(this.taggedKey(key))

    def pull(this, key: str, default: Any = None) -> Any:
        return this.repository.pull(this.taggedKey(key), default)

    def increment(this, key: str, amount: int = 1) -> int:
        return this.repository.increment(this.taggedKey(key), amount)

    def decrement(this, key: str, amount: int = 1) -> int:
        return this.repository.decrement(this.taggedKey(key), amount)

    def forget(this, key: str) -> bool:
        return this.repository.forget(this.taggedKey(key))

    def flush(this) -> bool:
        for tag in this.tagNames:
            this.repository.store.forget(f"tag:{tag}:key")
        return True

    def lock(this, name: str, seconds: int = 0, owner: str | None = None) -> Lock:
        return this.repository.lock(this.taggedKey(name), seconds, owner)


class CacheManager:
    def __init__(this) -> None:
        this.config: dict[str, Any] = {}
        this.basePath: Path | None = None
        this.connectionResolver: Callable[[str | None], Any] | None = None
        this._stores: dict[str, Repository] = {}
        this._customCreators: dict[str, Callable[[dict[str, Any]], Store]] = {}
        this.listeners: list[Callable[..., Any]] = []

    def configure(this, settings: dict[str, Any] | None, basePath: Path | None, connectionResolver: Callable[[str | None], Any]) -> None:
        this.config = dict(settings) if isinstance(settings, dict) and settings.get("stores") else defaultConfig()
        this.basePath = basePath
        this.connectionResolver = connectionResolver
        this._stores = {}

    def getDefaultDriver(this) -> str:
        return str(this.config.get("default") or "file")

    def setDefaultDriver(this, name: str) -> None:
        this.config["default"] = name

    def store(this, name: str | None = None) -> Repository:
        name = name or this.getDefaultDriver()
        if name not in this._stores:
            this._stores[name] = this.resolve(name)
        return this._stores[name]

    def driver(this, name: str | None = None) -> Repository:
        return this.store(name)

    def resolve(this, name: str) -> Repository:
        stores = this.config.get("stores") or {}
        if name not in stores:
            if name in ("array", "null", "file"):
                settings = {"driver": name}
            else:
                raise ValueError(f"Cache store [{name}] is not defined. Add it to config/cache.py under 'stores'.")
        else:
            settings = dict(stores[name])
        return this.build(settings, name)

    def build(this, settings: dict[str, Any], name: str = "on-demand") -> Repository:
        store = this.createStore(settings)
        if not getattr(store, "prefix", None) and this.config.get("prefix") and not isinstance(store, (ArrayStore,)):
            store.prefix = str(this.config["prefix"])
        return Repository(store, name, secondsFrom(settings.get("ttl")), events=this._dispatch if this.listeners else None)

    def createStore(this, settings: dict[str, Any]) -> Store:
        driver = str(settings.get("driver") or "file").lower()
        if driver in this._customCreators:
            return this._customCreators[driver](settings)
        if driver == "array":
            return ArrayStore(settings)
        if driver == "file":
            return FileStore(settings, this.basePath)
        if driver == "database":
            if this.connectionResolver is None:
                raise RuntimeError("The database cache store needs a booted application.")
            return DatabaseStore({**settings, "prefix": settings.get("prefix") or this.config.get("prefix") or ""}, this.connectionResolver)
        if driver == "redis":
            return RedisStore({**settings, "prefix": settings.get("prefix") or this.config.get("prefix") or ""})
        if driver == "memcached":
            return MemcachedStore({**settings, "prefix": settings.get("prefix") or this.config.get("prefix") or ""})
        if driver == "dynamodb":
            return DynamoDbStore({**settings, "prefix": settings.get("prefix") or this.config.get("prefix") or ""})
        if driver == "null":
            return NullStore(settings)
        raise ValueError(f"Unsupported cache driver [{driver}]. Register it with Cache.extend('{driver}', factory).")

    def extend(this, driver: str, creator: Callable[[dict[str, Any]], Store]) -> None:
        this._customCreators[driver.lower()] = creator
        this._stores = {}

    def purge(this, name: str | None = None) -> None:
        if name is None:
            this._stores = {}
        else:
            this._stores.pop(name, None)

    def _dispatch(this, kind: str, store: str, key: str, value: Any, seconds: int | None) -> None:
        for listener in this.listeners:
            listener(kind, store, key, value, seconds)


def defaultConfig() -> dict[str, Any]:
    from venom.support.env import env

    return {
        "default": env("CACHE_STORE", "file"),
        "stores": {
            "array": {"driver": "array", "serialize": False},
            "database": {"driver": "database", "connection": env("DB_CACHE_CONNECTION"), "table": env("DB_CACHE_TABLE", "cache"),
                         "lock_connection": env("DB_CACHE_LOCK_CONNECTION"), "lock_table": env("DB_CACHE_LOCK_TABLE", "cache_locks")},
            "file": {"driver": "file", "path": "storage/framework/cache/data", "lock_path": "storage/framework/cache/data"},
            "redis": {"driver": "redis", "connection": env("REDIS_CACHE_CONNECTION", "cache"), "lock_connection": env("REDIS_CACHE_LOCK_CONNECTION", "default")},
            "null": {"driver": "null"},
        },
        "prefix": env("CACHE_PREFIX", ""),
    }


class CacheFacade:
    manager = CacheManager()

    @classmethod
    def store(cls, name: str | None = None) -> Repository:
        return cls.manager.store(name)

    @classmethod
    def driver(cls, name: str | None = None) -> Repository:
        return cls.manager.store(name)

    @classmethod
    def build(cls, settings: dict[str, Any]) -> Repository:
        return cls.manager.build(settings)

    @classmethod
    def extend(cls, driver: str, creator: Callable[[dict[str, Any]], Store]) -> None:
        cls.manager.extend(driver, creator)

    @classmethod
    def getDefaultDriver(cls) -> str:
        return cls.manager.getDefaultDriver()

    @classmethod
    def setDefaultDriver(cls, name: str) -> None:
        cls.manager.setDefaultDriver(name)

    @classmethod
    def purge(cls, name: str | None = None) -> None:
        cls.manager.purge(name)

    @classmethod
    def listen(cls, callback: Callable[..., Any]) -> None:
        """callback(kind, store, key, value, seconds) for hit, miss, write and forget."""
        cls.manager.listeners.append(callback)
        cls.manager.purge()

    # Everything else forwards to the default store ---------------------------------------------------

    @classmethod
    def get(cls, key: Any, default: Any = None) -> Any:
        return cls.manager.store().get(key, default)

    @classmethod
    def many(cls, keys: Any) -> dict[str, Any]:
        return cls.manager.store().many(keys)

    @classmethod
    def has(cls, key: str) -> bool:
        return cls.manager.store().has(key)

    @classmethod
    def missing(cls, key: str) -> bool:
        return cls.manager.store().missing(key)

    @classmethod
    def pull(cls, key: str, default: Any = None) -> Any:
        return cls.manager.store().pull(key, default)

    @classmethod
    def put(cls, key: Any, value: Any = None, ttl: Any = "default") -> bool:
        return cls.manager.store().put(key, value, ttl)

    @classmethod
    def set(cls, key: str, value: Any, ttl: Any = "default") -> bool:
        return cls.manager.store().put(key, value, ttl)

    @classmethod
    def putMany(cls, values: dict[str, Any], ttl: Any = "default") -> bool:
        return cls.manager.store().putMany(values, ttl)

    @classmethod
    def add(cls, key: str, value: Any, ttl: Any = "default") -> bool:
        return cls.manager.store().add(key, value, ttl)

    @classmethod
    def forever(cls, key: str, value: Any) -> bool:
        return cls.manager.store().forever(key, value)

    @classmethod
    def remember(cls, key: str, ttl: Any, callback: Callable[[], Any]) -> Any:
        return cls.manager.store().remember(key, ttl, callback)

    @classmethod
    def rememberForever(cls, key: str, callback: Callable[[], Any]) -> Any:
        return cls.manager.store().rememberForever(key, callback)

    @classmethod
    def sear(cls, key: str, callback: Callable[[], Any]) -> Any:
        return cls.manager.store().rememberForever(key, callback)

    @classmethod
    def increment(cls, key: str, amount: int = 1) -> int:
        return cls.manager.store().increment(key, amount)

    @classmethod
    def decrement(cls, key: str, amount: int = 1) -> int:
        return cls.manager.store().decrement(key, amount)

    @classmethod
    def forget(cls, key: str) -> bool:
        return cls.manager.store().forget(key)

    @classmethod
    def delete(cls, key: str) -> bool:
        return cls.manager.store().forget(key)

    @classmethod
    def flush(cls) -> bool:
        return cls.manager.store().flush()

    @classmethod
    def clear(cls) -> bool:
        return cls.manager.store().flush()

    @classmethod
    def lock(cls, name: str, seconds: int = 0, owner: str | None = None) -> Lock:
        return cls.manager.store().lock(name, seconds, owner)

    @classmethod
    def restoreLock(cls, name: str, owner: str) -> Lock:
        return cls.manager.store().restoreLock(name, owner)

    @classmethod
    def tags(cls, *names: Any) -> TaggedCache:
        return cls.manager.store().tags(*names)


def _forwardAsync(name: str) -> classmethod:
    async def method(cls: type[CacheFacade], *args: Any, **kwargs: Any) -> Any:
        return await getattr(cls.manager.store(), name)(*args, **kwargs)

    method.__name__ = name
    return classmethod(method)


# Cache.get(...) and the other async methods, on the default store
for _name in ("_getAsync", "_manyAsync", "_hasAsync", "_missingAsync", "_pullAsync", "_putAsync", "_setAsync", "_putManyAsync", "_addAsync",
              "_foreverAsync", "_rememberAsync", "_rememberForeverAsync", "_searAsync", "_incrementAsync", "_decrementAsync", "_forgetAsync",
              "_deleteAsync", "_flushAsync", "_clearAsync"):
    setattr(CacheFacade, _name, _forwardAsync(_name))

Cache = CacheFacade


def cache(key: Any = None, default: Any = None, ttl: Any = "default") -> Any:
    """cache() is the facade, cache('key') reads, cache({'key': value}, 60) writes."""
    if key is None:
        return Cache
    if isinstance(key, dict):
        return Cache.put(key, None, default if default is not None else ttl)
    return Cache.get(key, default)


def bootCache(app: Any) -> CacheManager:
    from venom.database import connectionResolver
    from venom.support.config import config

    Cache.manager.configure(config("cache"), app.basePath, connectionResolver("The database cache store"))
    return Cache.manager


__all__ = ["ArrayStore", "Cache", "CacheFacade", "CacheManager", "DatabaseStore", "FileStore", "Lock", "LockTimeoutException",
           "NullStore", "RedisStore", "Repository", "Store", "TaggedCache", "bootCache", "cache", "defaultConfig", "secondsFrom"]
