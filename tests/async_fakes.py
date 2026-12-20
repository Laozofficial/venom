"""Fakes for the async tests: an in-memory stand-in for the `redis` package's redis.asyncio, and for
aiosmtplib and aiofiles, installed into sys.modules for one test so nothing touches the network.

    def test_something(fakeAsyncRedis):          # the fixtures are in tests/conftest_async.py style below
        ...
"""

import fnmatch
import sys
import time
import types
from pathlib import Path


class FakeRedisServer:
    """What every fake redis.asyncio.Redis talks to: one dict of keys, with expiry, lists and sorted sets."""

    def __init__(this) -> None:
        this.values: dict[bytes, object] = {}
        this.expiries: dict[bytes, float] = {}
        this.commands: list[tuple] = []

    @staticmethod
    def _bytes(value) -> bytes:
        return value if isinstance(value, bytes) else str(value).encode("utf-8")

    def _alive(this, key: bytes) -> bool:
        expiry = this.expiries.get(key)
        if expiry is not None and expiry <= time.time():
            this.values.pop(key, None)
            this.expiries.pop(key, None)
        return key in this.values

    def run(this, *parts):
        this.commands.append(parts)
        name = str(parts[0]).upper()
        arguments = [this._bytes(part) for part in parts[1:]]
        if name == "GET":
            return this.values.get(arguments[0]) if this._alive(arguments[0]) else None
        if name == "SET":
            key, value, options = arguments[0], arguments[1], [option.upper() for option in arguments[2:]]
            if b"NX" in options and this._alive(key):
                return None
            this.values[key] = value
            this.expiries.pop(key, None)
            if b"EX" in options:
                this.expiries[key] = time.time() + int(options[options.index(b"EX") + 1])
            return b"OK"
        if name == "DEL":
            removed = 0
            for key in arguments:
                if this._alive(key):
                    removed += 1
                this.values.pop(key, None)
                this.expiries.pop(key, None)
            return removed
        if name == "EXISTS":
            return int(this._alive(arguments[0]))
        if name in ("INCRBY", "INCR"):
            amount = int(arguments[1]) if name == "INCRBY" else 1
            current = int(this.values.get(arguments[0], b"0")) if this._alive(arguments[0]) else 0
            this.values[arguments[0]] = str(current + amount).encode()
            return current + amount
        if name == "TTL":
            if not this._alive(arguments[0]):
                return -2
            expiry = this.expiries.get(arguments[0])
            return -1 if expiry is None else int(expiry - time.time())
        if name == "FLUSHDB":
            this.values.clear()
            this.expiries.clear()
            return b"OK"
        if name == "KEYS":
            pattern = arguments[0].decode()
            return [key for key in list(this.values) if this._alive(key) and fnmatch.fnmatchcase(key.decode(), pattern)]
        if name == "EVAL":                          # only the lock release script: delete when the owner matches
            key, owner = arguments[2], arguments[3]
            if this._alive(key) and this.values[key] == owner:
                return this.run("DEL", key)
            return 0
        if name in ("RPUSH", "LPUSH"):
            items = this.values.setdefault(arguments[0], [])
            for item in arguments[1:]:
                items.append(item) if name == "RPUSH" else items.insert(0, item)
            return len(items)
        if name == "LPOP":
            items = this.values.get(arguments[0]) or []
            return items.pop(0) if items else None
        if name == "LLEN":
            return len(this.values.get(arguments[0]) or [])
        if name == "ZADD":
            members = this.values.setdefault(arguments[0], {})
            members[arguments[2]] = float(arguments[1])
            return 1
        if name == "ZCARD":
            return len(this.values.get(arguments[0]) or {})
        if name == "ZREM":
            return int((this.values.get(arguments[0]) or {}).pop(arguments[1], None) is not None)
        if name == "ZRANGEBYSCORE":
            highest = float(arguments[2])
            return [member for member, score in (this.values.get(arguments[0]) or {}).items() if score <= highest]
        if name == "PING":
            return b"PONG"
        raise RuntimeError(f"The fake Redis does not know {name}")


def makeFakeRedisModules(server: FakeRedisServer) -> dict[str, types.ModuleType]:
    exceptions = types.ModuleType("redis.exceptions")

    class RedisError(Exception):
        pass

    exceptions.RedisError = RedisError

    class FakePipeline:
        def __init__(this, transaction: bool) -> None:
            this.transaction = transaction
            this.queued: list[tuple] = []

        def execute_command(this, *parts):
            this.queued.append(parts)
            return this

        async def execute(this):
            return [server.run(*parts) for parts in this.queued]

    class Redis:
        instances: list["Redis"] = []

        def __init__(this, **options) -> None:
            this.options = options
            this.response_callbacks = {"SET": "parses OK into True"}
            this.closed = False
            Redis.instances.append(this)

        async def execute_command(this, *parts):
            return server.run(*parts)

        def pipeline(this, transaction: bool = True):
            return FakePipeline(transaction)

        async def aclose(this):
            this.closed = True

    asyncio = types.ModuleType("redis.asyncio")
    asyncio.Redis = Redis
    asyncio.RedisError = RedisError
    package = types.ModuleType("redis")
    package.asyncio = asyncio
    package.exceptions = exceptions
    package.__path__ = []
    return {"redis": package, "redis.asyncio": asyncio, "redis.exceptions": exceptions}


def installFakeRedis(monkeypatch) -> FakeRedisServer:
    server = FakeRedisServer()
    for name, module in makeFakeRedisModules(server).items():
        monkeypatch.setitem(sys.modules, name, module)
    return server


def hidePackage(monkeypatch, name: str) -> None:
    """Make `import name` fail for one test, as if the package were not installed."""
    for loaded in [module for module in sys.modules if module == name or module.startswith(name + ".")]:
        monkeypatch.delitem(sys.modules, loaded)
    monkeypatch.setitem(sys.modules, name, None)


class _FakeAsyncFile:
    def __init__(this, path: str, mode: str) -> None:
        this.path = Path(path)
        this.mode = mode

    async def __aenter__(this):
        this.handle = open(this.path, this.mode)
        return this

    async def __aexit__(this, *_info):
        this.handle.close()

    async def read(this, *args):
        return this.handle.read(*args)

    async def write(this, data):
        return this.handle.write(data)


def installFakeAiofiles(monkeypatch) -> list[tuple[str, str]]:
    """aiofiles.open over plain files, recording every (path, mode) it was asked for."""
    opened: list[tuple[str, str]] = []
    module = types.ModuleType("aiofiles")

    def fakeOpen(path, mode="r", **_options):
        opened.append((str(path), mode))
        return _FakeAsyncFile(str(path), mode)

    module.open = fakeOpen
    monkeypatch.setitem(sys.modules, "aiofiles", module)
    return opened


def installFakeAiosmtplib(monkeypatch) -> list[dict]:
    """aiosmtplib.send, recording what it was handed instead of talking to a server."""
    sent: list[dict] = []
    module = types.ModuleType("aiosmtplib")

    async def send(message, **options):
        sent.append({"message": message, **options})
        return ({}, "OK")

    module.send = send
    monkeypatch.setitem(sys.modules, "aiosmtplib", module)
    return sent
