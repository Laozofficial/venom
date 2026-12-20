"""The async cache: getAsync, rememberAsync and friends on every store, tags, locks, events, and the async Redis client."""

import asyncio
import datetime as dt
import threading

import pytest

from tests.async_fakes import hidePackage, installFakeRedis
from venom.cache import ArrayStore, Cache, CacheManager, FileStore, NullStore, RedisStore, Repository
from venom.cache.stores import LockTimeoutException
from venom.support.asynchronous import AsyncNotInstalled
from venom.support.redis import AsyncRedisConnection, RedisClient, RedisConnection, RedisManager


async def exercise(store: Repository) -> dict:
    await store.flushAsync()
    out = {}
    await store.putAsync("name", "Ada", 60)
    out["get"] = await store.getAsync("name")
    out["default"] = await store.getAsync("missing", "fallback")
    out["callable_default"] = await store.getAsync("missing", lambda: "computed")
    out["has"] = [await store.hasAsync("name"), await store.missingAsync("missing")]
    await store.putAsync("expired", "x", dt.datetime.now() - dt.timedelta(seconds=5))
    out["expired"] = await store.getAsync("expired")
    out["add"] = [await store.addAsync("name", "Grace", 60), await store.addAsync("fresh", "yes", 60)]

    async def computed():
        return 40 + 2

    out["remember"] = [await store.rememberAsync("calc", 60, computed), await store.rememberAsync("calc", 60, lambda: 0),
                       await store.rememberForeverAsync("sync", lambda: "from a sync callback")]
    await store.foreverAsync("pi", 3.14)
    out["forever"] = await store.getAsync("pi")
    await store.putAsync("count", 5, 60)
    out["inc"] = [await store.incrementAsync("count"), await store.incrementAsync("count", 10), await store.decrementAsync("count", 3)]
    out["pull"] = [await store.pullAsync("name"), await store.getAsync("name")]
    await store.putAsync({"a": 1, "b": 2}, 60)
    out["many"] = await store.manyAsync(["a", "b", "c"])
    out["forget"] = [await store.forgetAsync("a"), await store.getAsync("a")]
    await store.tags(["people", "authors"]).putAsync("john", "John", 60)
    await store.tags(["people", "artists"]).putAsync("anne", "Anne", 60)
    out["tagged"] = [await store.tags(["people", "authors"]).getAsync("john"), await store.tags(["people", "artists"]).getAsync("anne")]
    await store.tags(["authors"]).flushAsync()
    out["after_flush"] = [await store.tags(["people", "authors"]).getAsync("john"), await store.tags(["people", "artists"]).getAsync("anne")]
    lock = store.lock("report", 10)

    async def ran():
        return "ran"

    out["lock"] = [await lock.getAsync(), await store.lock("report", 10).getAsync(), await lock.releaseAsync(),
                   await store.lock("report", 10).getAsync(ran)]
    async with store.lock("ctx", 5):
        out["ctx"] = await store.lock("ctx", 5).getAsync()
    out["ctx_after"] = await store.lock("ctx", 5).getAsync(lambda: "sync callback")
    return out


def checkExercise(out):
    assert out["get"] == "Ada" and out["default"] == "fallback" and out["callable_default"] == "computed"
    assert out["has"] == [True, True] and out["expired"] is None and out["add"] == [False, True]
    assert out["remember"] == [42, 42, "from a sync callback"] and out["forever"] == 3.14
    assert out["inc"] == [6, 16, 13]
    assert out["pull"] == ["Ada", None] and out["many"] == {"a": 1, "b": 2, "c": None} and out["forget"] == [True, None]
    assert out["tagged"] == ["John", "Anne"] and out["after_flush"] == [None, "Anne"]
    assert out["lock"] == [True, False, True, "ran"] and out["ctx"] is False and out["ctx_after"] == "sync callback"


def test_the_array_store_answers_async_calls_in_place():
    store = Repository(ArrayStore(), "array")
    checkExercise(asyncio.run(exercise(store)))
    assert store.get("count") == 13 and store.get("pi") == 3.14


def test_the_file_store_runs_on_a_worker_thread(tmp_path):
    store = FileStore({"path": str(tmp_path / "cache")}, tmp_path)
    threads = set()
    original = store.get

    def recordingGet(key):
        threads.add(threading.get_ident())
        return original(key)

    store.get = recordingGet
    checkExercise(asyncio.run(exercise(Repository(store, "file"))))
    assert threads and threading.get_ident() not in threads


def test_the_redis_store_uses_redis_asyncio(monkeypatch):
    server = installFakeRedis(monkeypatch)
    store = RedisStore({"prefix": "app_"}, RedisClient("127.0.0.1", 6399, password="secret", database=3))
    checkExercise(asyncio.run(exercise(Repository(store, "redis"))))
    names = {str(command[0]).upper() for command in server.commands}
    assert {"GET", "SET", "EVAL", "TTL"} <= names
    assert all(key.startswith(b"app_") for key in server.values)
    created = __import__("redis.asyncio", fromlist=["_"]).Redis.instances[0]
    assert created.options["db"] == 3 and created.options["password"] == "secret" and created.response_callbacks == {}


def test_a_redis_store_with_a_plain_client_falls_back_to_a_thread():
    class PlainClient:
        def __init__(this):
            this.data = {}

        def get(this, key):
            return this.data.get(key)

        def set(this, key, value, ex=None, nx=False):
            if nx and key in this.data:
                return False
            this.data[key] = value
            return True

        def delete(this, *keys):
            return sum(this.data.pop(key, None) is not None for key in keys)

    store = Repository(RedisStore({}, PlainClient()), "redis")

    async def scenario():
        await store.putAsync("a", 1, 60)
        return [await store.getAsync("a"), await store.addAsync("a", 2, 60), await store.forgetAsync("a"), await store.getAsync("a")]

    assert asyncio.run(scenario()) == [1, False, True, None]


def test_async_redis_without_the_package_names_it(monkeypatch):
    hidePackage(monkeypatch, "redis")
    store = Repository(RedisStore({}, RedisClient("127.0.0.1", 6399)), "redis")
    with pytest.raises(AsyncNotInstalled) as raised:
        asyncio.run(store.getAsync("anything"))
    assert raised.value.package == "redis" and "venom install:async" in str(raised.value)


def test_cache_facade_forwards_async_calls_and_fires_events(monkeypatch):
    manager = CacheManager()
    manager.config = {"default": "array", "stores": {"array": {"driver": "array"}}}
    events = []
    manager.listeners.append(lambda kind, store, key, value, seconds: events.append([kind, key]))
    monkeypatch.setattr(Cache, "manager", manager)

    async def scenario():
        await Cache.getAsync("nothing")
        await Cache.putAsync("x", 1, 10)
        found = await Cache.getAsync("x")
        await Cache.forgetAsync("x")
        return found

    assert asyncio.run(scenario()) == 1
    assert events == [["miss", "nothing"], ["write", "x"], ["hit", "x"], ["forget", "x"]]


def test_null_store_and_a_custom_store_without_async_methods():
    assert asyncio.run(Repository(NullStore(), "null").rememberAsync("k", 60, lambda: "fresh")) == "fresh"

    class Bare:
        """A store of your own that knows nothing about async."""

        def __init__(this):
            this.items = {}

        def get(this, key):
            return this.items.get(key)

        def put(this, key, value, seconds):
            this.items[key] = value
            return True

    repository = Repository(Bare(), "bare")

    async def scenario():
        await repository.putAsync("k", "v", 60)
        return await repository.getAsync("k")

    assert asyncio.run(scenario()) == "v"


def test_block_async_waits_without_holding_the_loop():
    store = Repository(ArrayStore(), "array")
    holder = store.lock("busy", 10)
    holder.get()
    ticks = []

    async def releaseSoon():
        for _ in range(3):
            ticks.append("tick")
            await asyncio.sleep(0.01)
        await holder.releaseAsync()

    async def scenario():
        waiter = store.lock("busy", 10).betweenBlockedAttemptsSleepFor(5)
        result, _ = await asyncio.gather(waiter.blockAsync(2, lambda: "got it"), releaseSoon())
        await store.lock("taken", 10).getAsync()
        with pytest.raises(LockTimeoutException):
            await store.lock("taken", 10).betweenBlockedAttemptsSleepFor(5).blockAsync(0.02)
        return result

    assert asyncio.run(scenario()) == "got it" and len(ticks) == 3


def test_the_redis_facade_has_an_async_connection(monkeypatch):
    installFakeRedis(monkeypatch)
    connection = RedisConnection(RedisClient("127.0.0.1", 6399))
    redis = connection.async_()
    assert isinstance(redis, AsyncRedisConnection) and redis.getName() == "default"

    async def scenario():
        await redis.set("name", "Ada")
        name = await redis.get("name")
        piped = await redis.pipeline(lambda pipe: [pipe.set("a", 1), pipe.incrBy("a", 4)])
        together = await redis.transaction(lambda pipe: [pipe.incr("visits"), pipe.incr("visits")])
        counted = await redis.command("get", ["a"])
        await redis.client().close()
        return name, piped, together, counted

    assert asyncio.run(scenario()) == ("Ada", ["OK", 5], [1, 2], "5")

    manager = RedisManager()
    manager._connections["default"] = connection
    assert manager.async_().client() is connection.client().asyncClient()
