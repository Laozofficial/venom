"""A small Redis client over a socket: the RESP protocol and nothing else, so the cache, queue
and session layers can use Redis without a dependency.

    client = RedisClient(host='127.0.0.1', port=6379, password=None, database=0)
    client.set('key', b'value', ex=60, nx=True)
    client.get('key')
    client.command('LPUSH', 'queue', payload)

config/database.py carries the connections the Laravel way, under `redis`:
    'redis': {'default': {'host': env('REDIS_HOST', '127.0.0.1'), 'port': env('REDIS_PORT', 6379),
                          'password': env('REDIS_PASSWORD'), 'database': env('REDIS_DB', 0)}}
"""

from __future__ import annotations

import asyncio
import socket
import threading
import weakref
from typing import Any
from urllib.parse import urlparse


class RedisError(RuntimeError):
    pass


class RedisClient:
    def __init__(this, host: str = "127.0.0.1", port: int = 6379, password: str | None = None, database: int = 0,
                 username: str | None = None, timeout: float = 5.0, url: str | None = None) -> None:
        if url:
            parsed = urlparse(url)
            host = parsed.hostname or host
            port = parsed.port or port
            password = parsed.password or password
            username = parsed.username or username
            if parsed.path and parsed.path.strip("/").isdigit():
                database = int(parsed.path.strip("/"))
        this.host = host
        this.port = int(port)
        this.password = password
        this.username = username
        this.database = int(database or 0)
        this.timeout = timeout
        this._socket: socket.socket | None = None
        this._buffer = b""
        this._lock = threading.RLock()
        this._asyncClient: AsyncRedisClient | None = None

    @classmethod
    def fromConfig(cls, config: dict[str, Any] | None) -> "RedisClient":
        config = config or {}
        return cls(host=str(config.get("host") or "127.0.0.1"), port=int(config.get("port") or 6379),
                   password=config.get("password") or None, database=int(config.get("database") or 0),
                   username=config.get("username") or None, timeout=float(config.get("timeout") or 5), url=config.get("url"))

    # Connection -------------------------------------------------------------------------------------

    def connect(this) -> None:
        if this._socket is not None:
            return
        try:
            this._socket = socket.create_connection((this.host, this.port), timeout=this.timeout)
        except OSError as error:
            raise RedisError(f"Could not connect to Redis at {this.host}:{this.port}: {error}") from error
        if this.password:
            if this.username:
                this._send(["AUTH", this.username, this.password])
            else:
                this._send(["AUTH", this.password])
            this._read()
        if this.database:
            this._send(["SELECT", str(this.database)])
            this._read()

    def close(this) -> None:
        if this._socket is not None:
            try:
                this._socket.close()
            finally:
                this._socket = None
                this._buffer = b""

    def command(this, *parts: Any) -> Any:
        """Any Redis command: command('SET', 'k', 'v', 'EX', 60). Bytes and str are both fine."""
        with this._lock:
            this.connect()
            try:
                this._send(list(parts))
                return this._read()
            except OSError as error:
                this.close()
                raise RedisError(f"Redis connection lost: {error}") from error

    def pipeline(this, commands: list[list[Any]]) -> list[Any]:
        with this._lock:
            this.connect()
            for parts in commands:
                this._send(parts)
            return [this._read() for _ in commands]

    # Protocol ---------------------------------------------------------------------------------------

    def _send(this, parts: list[Any]) -> None:
        pieces = [f"*{len(parts)}\r\n".encode()]
        for part in parts:
            data = part if isinstance(part, bytes) else str(part).encode("utf-8")
            pieces.append(f"${len(data)}\r\n".encode() + data + b"\r\n")
        assert this._socket is not None
        this._socket.sendall(b"".join(pieces))

    def _readLine(this) -> bytes:
        while b"\r\n" not in this._buffer:
            chunk = this._socket.recv(65536)  # type: ignore[union-attr]
            if not chunk:
                raise OSError("connection closed")
            this._buffer += chunk
        line, _separator, this._buffer = this._buffer.partition(b"\r\n")
        return line

    def _readExactly(this, length: int) -> bytes:
        while len(this._buffer) < length + 2:
            chunk = this._socket.recv(65536)  # type: ignore[union-attr]
            if not chunk:
                raise OSError("connection closed")
            this._buffer += chunk
        data, this._buffer = this._buffer[:length], this._buffer[length + 2:]
        return data

    def _read(this) -> Any:
        line = this._readLine()
        kind, payload = line[:1], line[1:]
        if kind == b"+":
            return payload.decode("utf-8")
        if kind == b"-":
            raise RedisError(payload.decode("utf-8"))
        if kind == b":":
            return int(payload)
        if kind == b"$":
            length = int(payload)
            return None if length < 0 else this._readExactly(length)
        if kind == b"*":
            count = int(payload)
            return None if count < 0 else [this._read() for _ in range(count)]
        if kind == b"_":
            return None
        if kind == b",":
            return float(payload)
        if kind == b"#":
            return payload == b"t"
        raise RedisError(f"Unexpected Redis reply: {line!r}")

    # Helpers ----------------------------------------------------------------------------------------

    def get(this, key: str) -> bytes | None:
        return this.command("GET", key)

    def set(this, key: str, value: bytes | str, ex: int | None = None, px: int | None = None, nx: bool = False, xx: bool = False) -> bool:
        return this.command(*_setParts(key, value, ex, px, nx, xx)) == "OK"

    def delete(this, *keys: str) -> int:
        return int(this.command("DEL", *keys)) if keys else 0

    def exists(this, key: str) -> bool:
        return bool(this.command("EXISTS", key))

    def incrby(this, key: str, amount: int = 1) -> int:
        return int(this.command("INCRBY", key, amount))

    def expire(this, key: str, seconds: int) -> bool:
        return bool(this.command("EXPIRE", key, int(seconds)))

    def ttl(this, key: str) -> int:
        return int(this.command("TTL", key))

    def flushdb(this) -> None:
        this.command("FLUSHDB")

    def keys(this, pattern: str) -> list[str]:
        return [key.decode("utf-8") for key in this.command("KEYS", pattern) or []]

    def eval(this, script: str, keys: list[str], arguments: list[Any]) -> Any:
        return this.command("EVAL", script, len(keys), *keys, *arguments)

    def asyncClient(this) -> "AsyncRedisClient":
        """The async twin of this client, on the same server and database. Made once and kept."""
        if this._asyncClient is None:
            this._asyncClient = AsyncRedisClient(this)
        return this._asyncClient


class AsyncRedisClient:
    """RedisClient for async code: the same helpers, awaited, on redis.asyncio (the `redis` package,
    which `venom install:async` installs). Replies are bytes, as RedisClient's are.

        client = redisConnection('cache').asyncClient()
        await client.set('key', b'value', ex=60, nx=True)
        await client.get('key')

    A redis.asyncio connection belongs to the event loop that opened it, so one is kept per loop."""

    def __init__(this, source: RedisClient) -> None:
        this.source = source
        this._clients: "weakref.WeakKeyDictionary[Any, Any]" = weakref.WeakKeyDictionary()

    def _driver(this) -> Any:
        from venom.support.asynchronous import requirePackage

        return requirePackage("redis.asyncio", "Async Redis", "redis")

    def connection(this) -> Any:
        """The redis.asyncio client for the running event loop."""
        loop = asyncio.get_running_loop()
        client = this._clients.get(loop)
        if client is None:
            source = this.source
            client = this._driver().Redis(host=source.host, port=source.port, password=source.password, username=source.username,
                                          db=source.database, socket_timeout=source.timeout)
            # Raw replies, as Venom's own client gives them: no parsing of OK into True and the like
            callbacks = getattr(client, "response_callbacks", None)
            if callbacks is not None:
                callbacks.clear()
            this._clients[loop] = client
        return client

    async def command(this, *parts: Any) -> Any:
        """Any Redis command: await command('SET', 'k', 'v', 'EX', 60)."""
        try:
            return await this.connection().execute_command(*parts)
        except Exception as error:  # noqa: BLE001 - redis.exceptions.* becomes RedisError, as with the sync client
            raise this._redisError(error) from error

    async def pipeline(this, commands: list[list[Any]], transaction: bool = False) -> list[Any]:
        try:
            pipe = this.connection().pipeline(transaction=transaction)
            for parts in commands:
                pipe.execute_command(*parts)
            return list(await pipe.execute())
        except Exception as error:  # noqa: BLE001
            raise this._redisError(error) from error

    def _redisError(this, error: Exception) -> Exception:
        if isinstance(error, RedisError) or type(error).__module__.split(".")[0] != "redis":
            return error
        return RedisError(str(error))

    async def close(this) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        client = this._clients.pop(loop, None)
        if client is not None:
            closing = getattr(client, "aclose", None) or getattr(client, "close")
            await closing()

    # Helpers, as on RedisClient -------------------------------------------------------------------

    async def get(this, key: str) -> bytes | None:
        return await this.command("GET", key)

    async def set(this, key: str, value: bytes | str, ex: int | None = None, px: int | None = None, nx: bool = False, xx: bool = False) -> bool:
        return _isOk(await this.command(*_setParts(key, value, ex, px, nx, xx)))

    async def delete(this, *keys: str) -> int:
        return int(await this.command("DEL", *keys)) if keys else 0

    async def exists(this, key: str) -> bool:
        return bool(await this.command("EXISTS", key))

    async def incrby(this, key: str, amount: int = 1) -> int:
        return int(await this.command("INCRBY", key, amount))

    async def expire(this, key: str, seconds: int) -> bool:
        return bool(await this.command("EXPIRE", key, int(seconds)))

    async def ttl(this, key: str) -> int:
        return int(await this.command("TTL", key))

    async def flushdb(this) -> None:
        await this.command("FLUSHDB")

    async def keys(this, pattern: str) -> list[str]:
        return [key.decode("utf-8") if isinstance(key, bytes) else key for key in await this.command("KEYS", pattern) or []]

    async def eval(this, script: str, keys: list[str], arguments: list[Any]) -> Any:
        return await this.command("EVAL", script, len(keys), *keys, *arguments)


def _setParts(key: str, value: bytes | str, ex: int | None, px: int | None, nx: bool, xx: bool) -> list[Any]:
    parts: list[Any] = ["SET", key, value]
    if ex is not None:
        parts += ["EX", int(ex)]
    if px is not None:
        parts += ["PX", int(px)]
    if nx:
        parts.append("NX")
    if xx:
        parts.append("XX")
    return parts


def _isOk(reply: Any) -> bool:
    return reply is True or reply in ("OK", b"OK")


def redisConnection(name: str | None = None) -> RedisClient:
    """The client for a connection named in config/database.py under `redis`, or REDIS_* from the env."""
    from venom.support.config import config
    from venom.support.env import env

    connections = config("database.redis") or {}
    settings = connections.get(name or "default") if isinstance(connections, dict) else None
    if not isinstance(settings, dict):
        settings = {"host": env("REDIS_HOST", "127.0.0.1"), "port": env("REDIS_PORT", 6379), "password": env("REDIS_PASSWORD"),
                    "database": env("REDIS_DB", 0), "url": env("REDIS_URL")}
    return RedisClient.fromConfig(settings)


# The Redis facade -------------------------------------------------------------------------------------
#
#     Redis.set('name', 'Ada')
#     Redis.get('name')                          # 'Ada'
#     Redis.lrange('names', 0, -1)               # any Redis command, by its name
#     Redis.command('lrange', ['names', 0, -1])
#     Redis.connection('cache').incr('visits')
#     Redis.pipeline(lambda pipe: [pipe.set('a', 1), pipe.incr('a')])
#     Redis.transaction(lambda redis: [redis.incr('visits'), redis.incr('total')])
#     Redis.publish('orders', 'shipped')
#     Redis.subscribe(['orders'], lambda message, channel: print(message))
#
#     await Redis.async_().get('name')            # async code, on redis.asyncio (venom install:async)
#     await Redis.connection('cache').async_().incr('visits')

def _decodeReply(reply: Any) -> Any:
    """Redis answers in bytes. The facade hands back text, and keeps bytes that are not text."""
    if isinstance(reply, bytes):
        try:
            return reply.decode("utf-8")
        except UnicodeDecodeError:
            return reply
    if isinstance(reply, list):
        return [_decodeReply(item) for item in reply]
    return reply


def _commandParts(name: str, arguments: Any) -> list[Any]:
    """'incrBy' with (key, 5) becomes ['INCRBY', key, 5]; 'del_' is DEL, 'config_get' is CONFIG GET."""
    words = name.rstrip("_").replace("_", " ").upper().split()
    if words == ["DELETE"]:
        words = ["DEL"]
    flattened: list[Any] = []
    for argument in arguments:
        if isinstance(argument, (list, tuple)):
            flattened.extend(argument)
        elif isinstance(argument, dict):
            for key, value in argument.items():
                flattened.extend([key, value])
        elif isinstance(argument, bool):
            flattened.append(int(argument))
        else:
            flattened.append(argument)
    return words + flattened


class RedisCommandBuffer:
    """What the callback of pipeline() and transaction() receives: commands are kept, not sent."""

    def __init__(this) -> None:
        this.commands: list[list[Any]] = []

    def command(this, method: str, parameters: Any = ()) -> "RedisCommandBuffer":
        this.commands.append(_commandParts(method, list(parameters)))
        return this

    def __getattr__(this, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)

        def queue(*arguments: Any) -> "RedisCommandBuffer":
            this.commands.append(_commandParts(name, arguments))
            return this

        return queue


class RedisConnection:
    """One Redis connection of the facade. Any Redis command is a method: connection.zadd(...)."""

    def __init__(this, client: RedisClient, name: str = "default") -> None:
        this._client = client
        this._name = name

    def client(this) -> RedisClient:
        """The low-level client, which answers in bytes."""
        return this._client

    def getName(this) -> str:
        return this._name

    def command(this, method: str, parameters: Any = ()) -> Any:
        return _decodeReply(this._client.command(*_commandParts(method, list(parameters))))

    def __getattr__(this, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)

        def run(*arguments: Any) -> Any:
            return _decodeReply(this._client.command(*_commandParts(name, arguments)))

        return run

    def pipeline(this, callback: Any) -> list[Any]:
        """Send many commands in one trip to the server and get all the answers back."""
        buffer = RedisCommandBuffer()
        callback(buffer)
        if not buffer.commands:
            return []
        return _decodeReply(this._client.pipeline(buffer.commands))

    def transaction(this, callback: Any) -> list[Any]:
        """MULTI ... EXEC: the commands run together, with no other client's command in between."""
        buffer = RedisCommandBuffer()
        callback(buffer)
        if not buffer.commands:
            return []
        replies = this._client.pipeline([["MULTI"], *buffer.commands, ["EXEC"]])
        return _decodeReply(replies[-1]) or []

    def async_(this) -> "AsyncRedisConnection":
        """This connection for async code: await Redis.connection('cache').async_().get('name')."""
        return AsyncRedisConnection(this._client.asyncClient(), this._name)

    def subscribe(this, channels: Any, callback: Any) -> None:
        """Listen on channels until the callback returns False. This blocks: run it in a command
        or a worker, not in a web request. The callback receives (message, channel)."""
        this._listen("SUBSCRIBE", channels, callback)

    def psubscribe(this, patterns: Any, callback: Any) -> None:
        """Like subscribe, for patterns such as 'orders.*'."""
        this._listen("PSUBSCRIBE", patterns, callback)

    def _listen(this, verb: str, channels: Any, callback: Any) -> None:
        names = [channels] if isinstance(channels, str) else list(channels)
        source = this._client
        # A subscribed connection can do nothing else, so listening gets a connection of its own
        listener = RedisClient(host=source.host, port=source.port, password=source.password,
                               database=source.database, username=source.username, timeout=source.timeout)
        listener.connect()
        assert listener._socket is not None
        listener._socket.settimeout(None)
        try:
            listener._send([verb, *names])
            while True:
                reply = listener._read()
                if not isinstance(reply, list) or not reply:
                    continue
                kind = _decodeReply(reply[0])
                if kind == "message":
                    carryOn = callback(_decodeReply(reply[2]), _decodeReply(reply[1]))
                elif kind == "pmessage":
                    carryOn = callback(_decodeReply(reply[3]), _decodeReply(reply[2]))
                else:
                    continue
                if carryOn is False:
                    return
        finally:
            listener.close()


class AsyncRedisConnection:
    """A connection of the facade for async code. Every Redis command is an awaitable method, and the
    replies are text, as with RedisConnection:

        redis = Redis.connection().async_()
        await redis.set('name', 'Ada')
        await redis.get('name')                               # 'Ada'
        await redis.pipeline(lambda pipe: [pipe.set('a', 1), pipe.incr('a')])
    """

    def __init__(this, client: AsyncRedisClient, name: str = "default") -> None:
        this._client = client
        this._name = name

    def client(this) -> AsyncRedisClient:
        return this._client

    def getName(this) -> str:
        return this._name

    async def command(this, method: str, parameters: Any = ()) -> Any:
        return _decodeReply(await this._client.command(*_commandParts(method, list(parameters))))

    def __getattr__(this, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)

        async def run(*arguments: Any) -> Any:
            return _decodeReply(await this._client.command(*_commandParts(name, arguments)))

        return run

    async def pipeline(this, callback: Any) -> list[Any]:
        buffer = RedisCommandBuffer()
        callback(buffer)
        if not buffer.commands:
            return []
        return _decodeReply(await this._client.pipeline(buffer.commands))

    async def transaction(this, callback: Any) -> list[Any]:
        buffer = RedisCommandBuffer()
        callback(buffer)
        if not buffer.commands:
            return []
        return _decodeReply(await this._client.pipeline(buffer.commands, transaction=True)) or []


class RedisManager:
    """The object behind `Redis`. Connections are named in config/database.py under `redis`."""

    def __init__(this) -> None:
        this._connections: dict[str, RedisConnection] = {}

    def connection(this, name: str | None = None) -> RedisConnection:
        key = name or "default"
        if key not in this._connections:
            this._connections[key] = RedisConnection(redisConnection(name), key)
        return this._connections[key]

    def purge(this, name: str | None = None) -> None:
        """Close a connection; the next use opens a fresh one."""
        connection = this._connections.pop(name or "default", None)
        if connection is not None:
            connection.client().close()

    def flushConnections(this) -> None:
        for name in list(this._connections):
            this.purge(name)

    def command(this, method: str, parameters: Any = ()) -> Any:
        return this.connection().command(method, parameters)

    def async_(this, name: str | None = None) -> AsyncRedisConnection:
        """A connection for async code: await Redis.async_().get('name'), or Redis.async_('cache')."""
        return this.connection(name).async_()

    def pipeline(this, callback: Any) -> list[Any]:
        return this.connection().pipeline(callback)

    def transaction(this, callback: Any) -> list[Any]:
        return this.connection().transaction(callback)

    def subscribe(this, channels: Any, callback: Any) -> None:
        this.connection().subscribe(channels, callback)

    def psubscribe(this, patterns: Any, callback: Any) -> None:
        this.connection().psubscribe(patterns, callback)

    def __getattr__(this, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        return getattr(this.connection(), name)


Redis = RedisManager()

__all__ = ["AsyncRedisClient", "AsyncRedisConnection", "Redis", "RedisClient", "RedisConnection", "RedisError", "RedisManager",
           "redisConnection"]
