"""Broadcasting: Laravel's broadcasting, in Python.

    class OrderShipped(Dispatchable, ShouldBroadcast):
        def __init__(this, order):
            this.order = order

        def broadcastOn(this):
            return [PrivateChannel(f'orders.{this.order.id}')]

    OrderShipped.dispatch(order)          # listeners run, and the event goes out on its channels
    broadcast(OrderShipped(order)).toOthers()

routes/channels.py decides who may listen on a private or presence channel:

    Broadcast.channel('orders.{orderId}', lambda user, orderId: user.id == Order.findOrFail(orderId).user_id)
    Broadcast.channel(Order, lambda user, order: user.id == order.user_id)

A model that mixes in BroadcastsEvents broadcasts its own created, updated, deleted, trashed and
restored events (venom/broadcasting/models.py).

Drivers: `venom` (Venom's own websocket server, `venom broadcast:serve`), `pusher` (Pusher Channels),
`log` and `null`. The venom server speaks the Pusher protocol, so Laravel Echo and pusher-js connect
to it as they are, and the app publishes to it over the Pusher HTTP API, so any number of app
workers can broadcast to one server.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import inspect
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from venom.contracts import ShouldBroadcast, ShouldBroadcastNow
from venom.queue import Job
from venom.support.asynchronous import runSync
from venom.support.awaitable import awaitable, inAsyncCode, recordMissedAwait

__all__ = [
    "Broadcast", "BroadcastException", "BroadcastFake", "BroadcastManager", "BroadcastableModelEventOccurred",
    "BroadcastsEvents", "Channel", "InteractsWithSockets", "PendingBroadcast", "PresenceChannel", "PrivateChannel",
    "ShouldBroadcast", "ShouldBroadcastNow", "broadcast", "modelChannel", "modelChannelRoute", "pusherAuthSignature",
    "socketSignature",
]


class BroadcastException(RuntimeError):
    """The broadcast could not be delivered to the server."""


# Channels --------------------------------------------------------------------------------------------

class Channel:
    """A public channel: anyone may listen. Channel('orders'). Given a model, the channel is the
    model's own: PrivateChannel(order) is 'private-app.Models.Order.1'."""

    prefix = ""

    def __init__(this, name: Any) -> None:
        if not isinstance(name, str):
            name = modelChannel(name)
        this.name = this.prefix + name if not name.startswith(this.prefix) else name

    def __str__(this) -> str:
        return this.name

    def __repr__(this) -> str:
        return f"{type(this).__name__}({this.name!r})"

    def __eq__(this, other: Any) -> bool:
        return str(this) == str(other)

    def __hash__(this) -> int:
        return hash(this.name)


class PrivateChannel(Channel):
    """Only users routes/channels.py lets in. PrivateChannel('orders.1') is 'private-orders.1'."""

    prefix = "private-"


class PresenceChannel(Channel):
    """A private channel that also knows who is listening. 'presence-chat.1'."""

    prefix = "presence-"


def _channelName(channel: Any) -> str:
    if _isModel(channel):
        return str(PrivateChannel(channel))
    return str(channel)


# A model's own channel ---------------------------------------------------------------------------------

def _isModel(value: Any) -> bool:
    """A model row: asked of the class, because a model answers unknown attributes from its columns."""
    return not isinstance(value, (str, Channel, type)) and _classDefines(type(value), "getKey")


def _classDefines(cls: type, name: str) -> bool:
    return any(name in vars(base) for base in cls.__mro__)


def _modelPath(modelClass: type) -> str:
    """app.Models.Order for the Order class in app/Models/Order.py, as Laravel's App.Models.Order."""
    module = modelClass.__module__
    return module if module.endswith("." + modelClass.__name__) else f"{module}.{modelClass.__name__}"


def modelChannel(model: Any) -> str:
    """The channel a model row broadcasts on: 'app.Models.Order.1'."""
    if _classDefines(type(model), "broadcastChannel"):
        return str(model.broadcastChannel())
    return f"{_modelPath(type(model))}.{model.getKey()}"


def modelChannelRoute(model: Any) -> str:
    """The pattern that matches every row's channel: 'app.Models.Order.{order}'."""
    modelClass = model if isinstance(model, type) else type(model)
    if not isinstance(model, type) and _classDefines(modelClass, "broadcastChannelRoute"):
        return str(model.broadcastChannelRoute())
    name = modelClass.__name__
    return f"{_modelPath(modelClass)}.{{{name[:1].lower() + name[1:]}}}"


# Signatures (the Pusher protocol) ----------------------------------------------------------------------

def socketSignature(secret: str, socketId: str, channel: str, channelData: str | None = None) -> str:
    """What a private or presence subscription carries: HMAC-SHA256 of 'socket_id:channel[:channel_data]'."""
    text = f"{socketId}:{channel}" + (f":{channelData}" if channelData is not None else "")
    return hmac.new(secret.encode("utf-8"), text.encode("utf-8"), hashlib.sha256).hexdigest()


def pusherAuthSignature(secret: str, method: str, path: str, params: dict[str, Any]) -> str:
    """The signature on a Pusher HTTP API request: over the method, the path and the sorted query."""
    query = "&".join(f"{key}={params[key]}" for key in sorted(params) if key != "auth_signature")
    text = f"{method.upper()}\n{path}\n{query}"
    return hmac.new(secret.encode("utf-8"), text.encode("utf-8"), hashlib.sha256).hexdigest()


def signedQuery(key: str, secret: str, method: str, path: str, body: bytes, timestamp: int | None = None) -> dict[str, str]:
    params = {
        "auth_key": key,
        "auth_timestamp": str(timestamp or int(time.time())),
        "auth_version": "1.0",
        "body_md5": hashlib.md5(body).hexdigest(),  # noqa: S324  (the Pusher protocol asks for MD5 here)
    }
    params["auth_signature"] = pusherAuthSignature(secret, method, path, params)
    return params


# Drivers ------------------------------------------------------------------------------------------------

class Broadcaster:
    def __init__(this, config: dict[str, Any]) -> None:
        this.config = config

    def broadcast(this, channels: list[str], event: str, payload: dict[str, Any], socketId: str | None = None) -> None:
        raise NotImplementedError

    @property
    def key(this) -> str:
        return str(this.config.get("key") or "")

    @property
    def secret(this) -> str:
        return str(this.config.get("secret") or "")


class NullBroadcaster(Broadcaster):
    def broadcast(this, channels: list[str], event: str, payload: dict[str, Any], socketId: str | None = None) -> None:
        return None


class LogBroadcaster(Broadcaster):
    """Writes each broadcast to the log: for development without a websocket server."""

    def broadcast(this, channels: list[str], event: str, payload: dict[str, Any], socketId: str | None = None) -> None:
        from venom.log import Log

        Log.info(f"Broadcasting [{event}] on channels [{', '.join(channels)}] with payload:\n"
                 + json.dumps(payload, indent=4, default=_jsonDefault))


class PusherBroadcaster(Broadcaster):
    """Publishes over the Pusher HTTP API: to Pusher Channels, or to Venom's own server."""

    def endpoint(this) -> str:
        options = this.config.get("options") or {}
        scheme = options.get("scheme") or ("https" if options.get("useTLS", True) else "http")
        host = options.get("host") or f"api-{options.get('cluster', 'mt1')}.pusher.com"
        port = options.get("port")
        defaultPort = 443 if scheme == "https" else 80
        portText = f":{port}" if port and int(port) != defaultPort else ""
        return f"{scheme}://{host}{portText}"

    def broadcast(this, channels: list[str], event: str, payload: dict[str, Any], socketId: str | None = None) -> None:
        appId = str(this.config.get("app_id") or "")
        if not (appId and this.key and this.secret):
            raise BroadcastException("Broadcasting needs app_id, key and secret. Run `venom install:broadcasting`.")
        # Pusher accepts up to 100 channels per request
        for start in range(0, len(channels), 100):
            body = {"name": event, "channels": channels[start:start + 100],
                    "data": json.dumps(payload, default=_jsonDefault)}
            if socketId:
                body["socket_id"] = socketId
            this._post(f"/apps/{appId}/events", body)

    def _post(this, path: str, body: dict[str, Any]) -> dict[str, Any]:
        data = json.dumps(body, separators=(",", ":")).encode("utf-8")
        query = urllib.parse.urlencode(signedQuery(this.key, this.secret, "POST", path, data))
        request = urllib.request.Request(f"{this.endpoint()}{path}?{query}", data=data, method="POST",
                                         headers={"Content-Type": "application/json"})
        timeout = float((this.config.get("options") or {}).get("timeout", 5))
        try:
            with urllib.request.urlopen(request, timeout=timeout) as answer:  # noqa: S310
                text = answer.read().decode("utf-8") or "{}"
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace")
            raise BroadcastException(f"The broadcast server answered {error.code}: {detail}") from error
        except (urllib.error.URLError, OSError) as error:
            raise BroadcastException(f"Could not reach the broadcast server at {this.endpoint()}: {error}. "
                                     "Is `venom broadcast:serve` running?") from error
        try:
            return json.loads(text)
        except ValueError:
            return {}


class VenomBroadcaster(PusherBroadcaster):
    """Venom's own websocket server (`venom broadcast:serve`), on 127.0.0.1:8080 unless configured."""

    def endpoint(this) -> str:
        options = this.config.get("options") or {}
        scheme = options.get("scheme") or "http"
        host = options.get("host") or "127.0.0.1"
        port = options.get("port") or 8080
        return f"{scheme}://{host}:{port}"


# Channel authorization -----------------------------------------------------------------------------------

class ChannelRegistry:
    def __init__(this) -> None:
        this.channels: list[tuple[str, re.Pattern, Callable[..., Any], dict[str, Any]]] = []

    def channel(this, pattern: Any, callback: Callable[..., Any] | type, options: dict[str, Any] | None = None) -> None:
        """'orders.{orderId}' matches orders.7 and hands orderId='7' to the callback, after the user.
        A model class stands for its own channel, and the callback receives the row: channel(Order, ...)."""
        options = dict(options or {})
        if not isinstance(pattern, str):
            modelClass = pattern if isinstance(pattern, type) else type(pattern)
            pattern = modelChannelRoute(pattern)
            wildcard = re.search(r"\{(\w+)\}", pattern)
            if wildcard:
                options["bindings"] = {wildcard.group(1): modelClass}
        regex = re.escape(pattern)
        regex = re.sub(r"\\\{(\w+)\\\}", r"(?P<\1>[^.]+)", regex)
        this.channels.append((pattern, re.compile(f"^{regex}$"), callback, options))

    def match(this, name: str) -> tuple[Callable[..., Any], dict[str, str], dict[str, Any]] | None:
        for _pattern, regex, callback, options in this.channels:
            found = regex.match(name)
            if found:
                return callback, found.groupdict(), options
        return None

    def reset(this) -> None:
        this.channels = []


def _callChannel(callback: Callable[..., Any] | type, user: Any, parameters: dict[str, str],
                 bindings: dict[str, type] | None = None) -> Any:
    """Run a channel callback. A parameter type hinted with a model receives the model, looked up by
    key, and so does the parameter of a channel that was registered with a model class."""
    if isinstance(callback, type):
        callback = callback().join
    bindings = bindings or {}
    keys = list(parameters)
    try:
        signature = inspect.signature(callback)
        hints = _hints(callback)
    except (TypeError, ValueError):
        return callback(user, *parameters.values())
    names = [name for name in signature.parameters if name not in ("self", "this")]
    arguments: list[Any] = [user]
    values = list(parameters.values())
    for index, name in enumerate(names[1:]):
        value = parameters.get(name, values[index] if index < len(values) else None)
        placeholder = name if name in parameters else keys[index] if index < len(keys) else name
        hint = hints.get(name) or bindings.get(placeholder)
        if isinstance(hint, type) and hasattr(hint, "find") and value is not None:
            model = hint.find(value)
            if model is None:
                return False
            value = model
        arguments.append(value)
    return callback(*arguments)


def _hints(target: Callable[..., Any]) -> dict[str, Any]:
    import typing

    try:
        return typing.get_type_hints(target)
    except Exception:  # noqa: BLE001
        return {}


# The manager and the facade --------------------------------------------------------------------------------

@awaitable
class BroadcastManager:
    def __init__(this) -> None:
        this.registry = ChannelRegistry()
        this.drivers: dict[str, Broadcaster] = {}
        this.customCreators: dict[str, Callable[[dict[str, Any]], Broadcaster]] = {}
        this._fake: BroadcastFake | None = None

    # Configuration

    def config(this) -> dict[str, Any]:
        from venom.support.config import config

        settings = config("broadcasting") or {}
        return settings if isinstance(settings, dict) else {}

    def getDefaultDriver(this) -> str:
        from venom.support.env import env

        return str(this.config().get("default") or env("BROADCAST_CONNECTION", "log") or "log")

    def connection(this, name: str | None = None) -> Broadcaster:
        if this._fake is not None:
            return this._fake
        name = name or this.getDefaultDriver()
        if name not in this.drivers:
            settings = dict((this.config().get("connections") or {}).get(name) or {})
            driver = settings.get("driver", name)
            if driver in this.customCreators:
                this.drivers[name] = this.customCreators[driver](settings)
            elif driver in ("venom", "reverb"):
                this.drivers[name] = VenomBroadcaster(settings)
            elif driver == "pusher":
                this.drivers[name] = PusherBroadcaster(settings)
            elif driver == "log":
                this.drivers[name] = LogBroadcaster(settings)
            elif driver == "null":
                this.drivers[name] = NullBroadcaster(settings)
            else:
                raise BroadcastException(f"Broadcast connection [{name}] uses the unknown driver [{driver}].")
        return this.drivers[name]

    def driver(this, name: str | None = None) -> Broadcaster:
        return this.connection(name)

    def extend(this, driver: str, creator: Callable[[dict[str, Any]], Broadcaster]) -> None:
        this.customCreators[driver] = creator
        this.drivers.clear()

    def purge(this) -> None:
        this.drivers.clear()

    # Channels

    def channel(this, pattern: Any, callback: Callable[..., Any] | type, guards: list[str] | None = None) -> None:
        this.registry.channel(pattern, callback, {"guards": guards} if guards else None)

    def auth(this, request: Any) -> Any:
        """The /broadcasting/auth answer for a private or presence channel, or a 403."""
        from venom.http.response import response

        channelName = str(request.input("channel_name") or "")
        socketId = str(request.input("socket_id") or "")
        if not channelName or not re.fullmatch(r"\d+\.\d+", socketId):
            return response().json({"message": "channel_name and socket_id are required."}, 422)
        presence = channelName.startswith("presence-")
        if not (presence or channelName.startswith("private-")):
            return response().json({"message": "Only private and presence channels need authorization."}, 422)
        name = channelName.split("-", 1)[1]
        found = this.registry.match(name)
        if found is None:
            return response().json({"message": "Forbidden."}, 403)
        callback, parameters, options = found
        user = None
        for guard in options.get("guards") or [None]:
            user = request.user(guard)
            if user is not None:
                break
        if user is None:
            return response().json({"message": "Forbidden."}, 403)
        result = _callChannel(callback, user, parameters, options.get("bindings"))
        if not result:
            return response().json({"message": "Forbidden."}, 403)
        settings = this._authSettings()
        if presence:
            identifier = user.getAuthIdentifier() if hasattr(user, "getAuthIdentifier") else getattr(user, "id", None)
            info = result if isinstance(result, dict) else {}
            channelData = json.dumps({"user_id": identifier, "user_info": info}, default=_jsonDefault, separators=(",", ":"))
            signature = socketSignature(settings["secret"], socketId, channelName, channelData)
            return response().json({"auth": f"{settings['key']}:{signature}", "channel_data": channelData})
        signature = socketSignature(settings["secret"], socketId, channelName)
        return response().json({"auth": f"{settings['key']}:{signature}"})

    def _authSettings(this) -> dict[str, str]:
        name = this.getDefaultDriver()
        settings = (this.config().get("connections") or {}).get(name) or {}
        return {"key": str(settings.get("key") or ""), "secret": str(settings.get("secret") or "")}

    # Sending

    def event(this, event: Any, socketId: str | None = None, connection: str | None = None) -> None:
        """Broadcast an event now, on the connection the event or the call names."""
        if hasattr(event, "broadcastWhen") and not event.broadcastWhen():
            return
        channels = [_channelName(channel) for channel in _asList(event.broadcastOn())]
        if not channels:
            return
        name = event.broadcastAs() if hasattr(event, "broadcastAs") else type(event).__name__
        payload = event.broadcastWith() if hasattr(event, "broadcastWith") else _publicProperties(event)
        payload = json.loads(json.dumps(payload, default=_jsonDefault))
        socket = socketId if socketId is not None else getattr(event, "socket", None)
        target = connection or getattr(event, "broadcastConnection", None)
        if isinstance(target, (list, tuple)):
            for each in target:
                this.connection(each).broadcast(channels, name, payload, socket)
            return
        this.connection(target).broadcast(channels, name, payload, socket)

    def queue(this, event: Any, socketId: str | None = None) -> None:
        """Broadcast now (ShouldBroadcastNow, or a sync queue) or as a job on the queue."""
        if this._fake is not None or isinstance(event, ShouldBroadcastNow) or _broadcastsNow(event):
            this.event(event, socketId)
            return
        from venom.queue import Queue

        job = BroadcastEvent(event, socketId)
        connection = getattr(event, "connection", None)
        queue = getattr(event, "broadcastQueue", None) or getattr(event, "queue", None)
        Queue.connection(connection).push(job, None, queue)

    async def _eventAsync(this, event: Any, socketId: str | None = None, connection: str | None = None) -> None:
        """event() from async code: the request to the broadcasting service runs on a worker thread."""
        await runSync(this.event, event, socketId, connection)

    async def _queueAsync(this, event: Any, socketId: str | None = None) -> None:
        if this._fake is not None or isinstance(event, ShouldBroadcastNow) or _broadcastsNow(event):
            await this._eventAsync(event, socketId)
            return
        from venom.queue import Queue

        job = BroadcastEvent(event, socketId)
        connection = getattr(event, "connection", None)
        queue = getattr(event, "broadcastQueue", None) or getattr(event, "queue", None)
        await Queue.connection(connection)._pushAsync(job, None, queue)

    def fake(this) -> "BroadcastFake":
        this._fake = BroadcastFake()
        return this._fake

    def restore(this) -> None:
        this._fake = None


class BroadcastFake(Broadcaster):
    """Broadcast.fake(): broadcasts are recorded, not sent. assertBroadcasted and friends check them."""

    def __init__(this) -> None:
        super().__init__({})
        this.sent: list[dict[str, Any]] = []

    def broadcast(this, channels: list[str], event: str, payload: dict[str, Any], socketId: str | None = None) -> None:
        this.sent.append({"channels": list(channels), "event": event, "payload": payload, "socket": socketId})

    def broadcasted(this, event: Any) -> list[dict[str, Any]]:
        name = event if isinstance(event, str) else event.__name__
        return [item for item in this.sent if item["event"] == name]

    def assertBroadcasted(this, event: Any, callback: Callable[[dict[str, Any]], bool] | int | None = None) -> None:
        found = this.broadcasted(event)
        if isinstance(callback, int):
            assert len(found) == callback, f"Expected [{_label(event)}] to be broadcast {callback} times, but it was {len(found)} times."
            return
        if callback is not None:
            found = [item for item in found if callback(item)]
        assert found, f"The expected [{_label(event)}] broadcast was not sent."

    def assertNotBroadcasted(this, event: Any) -> None:
        assert not this.broadcasted(event), f"The unexpected [{_label(event)}] broadcast was sent."

    def assertBroadcastedOn(this, channel: Any, event: Any = None) -> None:
        name = _channelName(channel)
        found = [item for item in this.sent if name in item["channels"] and (event is None or item["event"] == _label(event))]
        assert found, f"Nothing was broadcast on [{name}]."

    def assertNothingBroadcasted(this) -> None:
        assert not this.sent, f"{len(this.sent)} unexpected broadcasts were sent."


def _label(event: Any) -> str:
    return event if isinstance(event, str) else event.__name__


def _broadcastsNow(event: Any) -> bool:
    """Laravel's shouldBroadcastNow(): an event may decide for itself to skip the queue."""
    decide = getattr(event, "shouldBroadcastNow", None)
    return bool(decide()) if callable(decide) else False


manager = BroadcastManager()


@awaitable
class _BroadcastFacade:
    """Broadcast.channel(...), Broadcast.connection('pusher'), Broadcast.fake(), Broadcast.event(e)."""

    def __getattr__(this, name: str) -> Any:
        return getattr(manager, name)

    def channel(this, pattern: Any, callback: Callable[..., Any] | type, guards: list[str] | None = None) -> None:
        manager.channel(pattern, callback, guards)

    def connection(this, name: str | None = None) -> Broadcaster:
        return manager.connection(name)

    def event(this, event: Any, socketId: str | None = None, connection: str | None = None) -> None:
        manager.event(event, socketId, connection)

    async def _eventAsync(this, event: Any, socketId: str | None = None, connection: str | None = None) -> None:
        await manager._eventAsync(event, socketId, connection)

    def fake(this) -> BroadcastFake:
        return manager.fake()

    def restore(this) -> None:
        manager.restore()

    def extend(this, driver: str, creator: Callable[[dict[str, Any]], Broadcaster]) -> None:
        manager.extend(driver, creator)


Broadcast = _BroadcastFacade()


# Events --------------------------------------------------------------------------------------------------

class InteractsWithSockets:
    """dontBroadcastToCurrentUser(): the browser that caused the event does not receive it."""

    socket: str | None = None

    def dontBroadcastToCurrentUser(this) -> "InteractsWithSockets":
        this.socket = currentSocketId()
        return this

    def broadcastToEveryone(this) -> "InteractsWithSockets":
        this.socket = None
        return this


def currentSocketId() -> str | None:
    """The X-Socket-ID header Laravel Echo sends with each request, when there is a request."""
    try:
        from venom.foundation.context import context

        request = context().request
    except Exception:  # noqa: BLE001
        return None
    if request is None:
        return None
    return request.header("x-socket-id") or None


@awaitable
class PendingBroadcast:
    """What broadcast(event) returns. It sends when the statement ends, after toOthers() or via()."""

    def __init__(this, event: Any) -> None:
        this.event = event
        this.socket: str | None = None
        this.connectionName: str | None = None
        this.sent = False
        this.waitingForCommit = False
        this._inAsyncCode = inAsyncCode()

    def toOthers(this) -> "PendingBroadcast":
        this.socket = currentSocketId()
        return this

    def via(this, connection: str) -> "PendingBroadcast":
        this.connectionName = connection
        return this

    def afterCommit(this, connection: Any) -> "PendingBroadcast":
        """Inside a transaction on this database connection, hold the broadcast until the commit.
        A rollback drops it. With no transaction open it sends as usual."""
        if not this.sent and connection.transactionLevel() > 0:
            this.waitingForCommit = True
            connection.afterCommit(this._committed)
        return this

    def _committed(this) -> None:
        this.waitingForCommit = False
        this.send()

    def send(this) -> None:
        if this.sent or this.waitingForCommit:
            return
        this.sent = True
        if this.connectionName:
            this.event.broadcastConnection = this.connectionName
        manager.queue(this.event, this.socket)

    async def _sendAsync(this) -> None:
        """Send it from async code: the queue push or the request to the service never blocks the event loop."""
        if this.sent or this.waitingForCommit:
            return
        this.sent = True
        if this.connectionName:
            this.event.broadcastConnection = this.connectionName
        await manager._queueAsync(this.event, this.socket)

    def __await__(this):
        """`await broadcast(OrderShipped(order)).toOthers()` in async code: awaiting sends it."""
        return this._sendAsync().__await__()

    def __del__(this) -> None:
        if not this.sent and not this.waitingForCommit and this._inAsyncCode:
            recordMissedAwait("broadcast")
            return
        try:
            this.send()
        except Exception as error:  # noqa: BLE001  (an exception in __del__ is lost; log it instead)
            try:
                from venom.log import Log

                Log.error(f"Broadcasting {type(this.event).__name__} failed: {error}")
            except Exception:  # noqa: BLE001
                pass


def broadcast(event: Any) -> PendingBroadcast:
    """broadcast(OrderShipped(order)).toOthers(): send to everyone but the current browser.
    In async code, await it: `await broadcast(OrderShipped(order)).toOthers()`."""
    return PendingBroadcast(event)


class BroadcastEvent(Job):
    """The queued job that broadcasts a ShouldBroadcast event."""

    def __init__(this, event: Any, socketId: str | None = None) -> None:
        this.event = event
        this.socketId = socketId
        for setting in ("tries", "timeout", "backoff", "maxExceptions"):
            if hasattr(event, setting):
                setattr(this, setting, getattr(event, setting))

    def displayName(this) -> str:
        return type(this.event).__name__

    def handle(this) -> None:
        manager.event(this.event, this.socketId)


# Serializing a payload ----------------------------------------------------------------------------------

_SKIPPED = {"socket", "connection", "queue", "broadcastQueue", "broadcastConnection", "afterCommit", "delay",
            "tries", "timeout", "backoff", "maxExceptions"}


def _publicProperties(event: Any) -> dict[str, Any]:
    return {key: value for key, value in vars(event).items() if not key.startswith("_") and key not in _SKIPPED}


def _jsonDefault(value: Any) -> Any:
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    for method in ("toArray", "toDict", "jsonSerialize"):
        found = getattr(value, method, None)
        if callable(found):
            return found()
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    if isinstance(value, (set, tuple)):
        return list(value)
    if hasattr(value, "__dict__"):
        return {key: item for key, item in vars(value).items() if not key.startswith("_")}
    return str(value)


def _asList(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


from venom.broadcasting.models import BroadcastableModelEventOccurred, BroadcastsEvents  # noqa: E402
