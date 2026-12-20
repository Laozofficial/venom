"""Events and listeners: Laravel's dispatcher, in the core.

    class OrderShipped(Dispatchable):
        def __init__(this, order):
            this.order = order

    class SendShipmentNotification:
        def handle(this, event: OrderShipped):
            ...

    OrderShipped.dispatch(order)                       # or event(OrderShipped(order)) or Event.dispatch(...)
    Event.listen(OrderShipped, SendShipmentNotification)
    Event.listen('order.*', lambda name, payload: ...)  # string events and wildcards

Listeners in app/Listeners are discovered from the type hint on handle(); a provider's `listen`
dict registers more; a listener that inherits ShouldQueue runs on the queue. Model events reach
the dispatcher as `eloquent.created: app.Models.Order` and through the model's `dispatchesEvents`.
`Event.fake()` records dispatches with assertDispatched and friends.

A listener may be `async def`. Async code dispatches with `await Event.dispatchAsync(event)` (or
`await OrderShipped.dispatchAsync(order)`): async listeners are awaited, sync ones run on a worker
thread. Plain dispatch() still runs an async listener when no event loop is running (a command, a
queued job); inside async code it raises and points at dispatchAsync, as waiting there would stall
the loop.
"""

from __future__ import annotations

import fnmatch
import importlib
import inspect
import re
from pathlib import Path
from typing import Any, Callable

from venom.contracts import ShouldBroadcast, ShouldQueue
from venom.support.asynchronous import isAsync, runAsync, runSync

Listener = Callable[..., Any] | type


class Dispatchable:
    """`OrderShipped.dispatch(order)` builds the event and dispatches it."""

    @classmethod
    def dispatch(cls, *args: Any, **kwargs: Any) -> list[Any]:
        return Event.dispatch(cls(*args, **kwargs))

    @classmethod
    async def dispatchAsync(cls, *args: Any, **kwargs: Any) -> list[Any]:
        return await Event.dispatchAsync(cls(*args, **kwargs))

    @classmethod
    def dispatchIf(cls, condition: Any, *args: Any, **kwargs: Any) -> list[Any] | None:
        return Event.dispatch(cls(*args, **kwargs)) if condition else None

    @classmethod
    def dispatchUnless(cls, condition: Any, *args: Any, **kwargs: Any) -> list[Any] | None:
        return None if condition else Event.dispatch(cls(*args, **kwargs))

    @classmethod
    async def dispatchIfAsync(cls, condition: Any, *args: Any, **kwargs: Any) -> list[Any] | None:
        return await Event.dispatchAsync(cls(*args, **kwargs)) if condition else None

    @classmethod
    async def dispatchUnlessAsync(cls, condition: Any, *args: Any, **kwargs: Any) -> list[Any] | None:
        return None if condition else await Event.dispatchAsync(cls(*args, **kwargs))

    @classmethod
    def broadcast(cls, *args: Any, **kwargs: Any) -> Any:
        """OrderShipped.broadcast(order).toOthers(): broadcast only, without running the listeners."""
        from venom.broadcasting import broadcast

        return broadcast(cls(*args, **kwargs))

    @classmethod
    def broadcastAsync(cls, *args: Any, **kwargs: Any) -> Any:
        """`await OrderShipped.broadcastAsync(order).toOthers()`: awaiting sends it."""
        from venom.broadcasting import broadcastAsync

        return broadcastAsync(cls(*args, **kwargs))


class Dispatcher:
    def __init__(this) -> None:
        this.listeners: dict[str, list[Listener]] = {}
        this.wildcards: dict[str, list[Listener]] = {}
        this.queueResolver: Callable[[type, Any, Any], Any] | None = None
        this._fake: "EventFake | None" = None

    def reset(this) -> None:
        this.listeners = {}
        this.wildcards = {}
        this._fake = None

    # Registering ------------------------------------------------------------------------------------

    def listen(this, events: Any, listener: Listener | None = None) -> None:
        """listen(OrderShipped, SendNotification), listen('order.shipped', callable), listen([A, B], L),
        or listen(callable) where the callable's first parameter is type hinted with the event."""
        if listener is None:
            if not callable(events):
                raise ValueError("Event.listen needs a listener, or a callable whose first parameter names the event.")
            hinted = _eventFromSignature(events)
            if hinted is None:
                raise ValueError("Type hint the first parameter of the listener with the event it handles.")
            events, listener = hinted, events
        for event in events if isinstance(events, (list, tuple, set)) else [events]:
            name = eventName(event)
            bucket = this.wildcards if "*" in name else this.listeners
            registered = bucket.setdefault(name, [])
            # A listener class discovered from app/Listeners and named again in a provider runs once
            if isinstance(listener, type) and listener in registered:
                continue
            registered.append(listener)

    def subscribe(this, subscriber: Any) -> None:
        """A subscriber's subscribe(events) registers its own listeners, or returns {event: method} pairs."""
        instance = subscriber() if isinstance(subscriber, type) else subscriber
        returned = instance.subscribe(this)
        if isinstance(returned, dict):
            for event, methods in returned.items():
                for method in methods if isinstance(methods, (list, tuple)) else [methods]:
                    this.listen(event, getattr(instance, method) if isinstance(method, str) else method)

    def forget(this, event: Any) -> None:
        name = eventName(event)
        this.listeners.pop(name, None)
        this.wildcards.pop(name, None)

    def forgetAll(this) -> None:
        this.listeners = {}
        this.wildcards = {}

    def hasListeners(this, event: Any) -> bool:
        return bool(this.getListeners(event))

    def getListeners(this, event: Any) -> list[Listener]:
        return [listener for listener, _wildcard in this._listenersWithKind(event)]

    def _listenersWithKind(this, event: Any) -> list[tuple[Listener, bool]]:
        """(listener, isWildcard) pairs: a wildcard listener is called with the event name first."""
        name = eventName(event)
        found: list[tuple[Listener, bool]] = [(listener, False) for listener in this.listeners.get(name, [])]
        if not isinstance(event, str):
            # Listeners on a parent class fire for the subclass, as Laravel's do for interfaces
            eventClass = event if isinstance(event, type) else type(event)
            for base in eventClass.__mro__[1:]:
                if base is object:
                    continue
                found.extend((listener, False) for listener in this.listeners.get(eventName(base), []))
        for pattern, listeners in this.wildcards.items():
            if fnmatch.fnmatchcase(name, pattern):
                found.extend((listener, True) for listener in listeners)
        return found

    # Dispatching ------------------------------------------------------------------------------------

    def dispatch(this, event: Any, payload: Any = None, halt: bool = False) -> Any:
        if this._faked(event, payload):
            return None if halt else []
        name = eventName(event)
        if isinstance(event, ShouldBroadcast):
            # Laravel broadcasts before the listeners run, so a listener that fails does not stop it
            this._broadcast(event)
        responses = _Responses(halt)
        for listener, wildcard in this._listenersWithKind(event):
            response = this._call(listener, name, event, payload, wildcard)
            if inspect.isawaitable(response):
                response = _awaitFromSyncCode(response, name, listener)
            if responses.stopAfter(response):
                break
        return responses.result()

    async def dispatchAsync(this, event: Any, payload: Any = None, halt: bool = False) -> Any:
        """dispatch() for async code: async listeners are awaited, sync ones run on a worker thread,
        in the order they were registered. Fakes, halting and a False that stops the rest work the same."""
        if this._faked(event, payload):
            return None if halt else []
        name = eventName(event)
        if isinstance(event, ShouldBroadcast):
            await runSync(this._broadcast, event)
        responses = _Responses(halt)
        for listener, wildcard in this._listenersWithKind(event):
            if _isAsyncListener(listener):
                response = this._call(listener, name, event, payload, wildcard)
            else:
                response = await runSync(this._call, listener, name, event, payload, wildcard)
            if inspect.isawaitable(response):
                response = await response
            if responses.stopAfter(response):
                break
        return responses.result()

    def _faked(this, event: Any, payload: Any) -> bool:
        if this._fake is not None and this._fake.shouldFake(event):
            this._fake.record(event, payload)
            return True
        return False

    @staticmethod
    def _broadcast(event: Any) -> None:
        from venom.broadcasting import manager as broadcaster

        broadcaster.queue(event)

    async def untilAsync(this, event: Any, payload: Any = None) -> Any:
        return await this.dispatchAsync(event, payload, halt=True)

    async def dispatchIfAsync(this, condition: Any, event: Any, payload: Any = None) -> Any:
        return await this.dispatchAsync(event, payload) if condition else None

    async def dispatchUnlessAsync(this, condition: Any, event: Any, payload: Any = None) -> Any:
        return None if condition else await this.dispatchAsync(event, payload)

    def until(this, event: Any, payload: Any = None) -> Any:
        return this.dispatch(event, payload, halt=True)

    def dispatchIf(this, condition: Any, event: Any, payload: Any = None) -> Any:
        return this.dispatch(event, payload) if condition else None

    def dispatchUnless(this, condition: Any, event: Any, payload: Any = None) -> Any:
        return None if condition else this.dispatch(event, payload)

    def _call(this, listener: Listener, name: str, event: Any, payload: Any, wildcard: bool = False) -> Any:
        arguments = this._arguments(event, payload, wildcard)
        if isinstance(listener, type):
            if issubclass(listener, ShouldQueue) and this.queueResolver is not None:
                return this.queueResolver(listener, event, payload)
            instance = listener()
            handler = getattr(instance, "handle", None) or getattr(instance, "__call__")
            return _invoke(handler, arguments)
        if isinstance(listener, str):
            return this._call(_importListener(listener), name, event, payload, wildcard)
        return _invoke(listener, arguments)

    def _arguments(this, event: Any, payload: Any, wildcard: bool) -> list[Any]:
        """A class event is handed over as it is. A string event spreads a list payload into the
        arguments. A wildcard listener gets the event name first, then the payload as given."""
        if wildcard:
            return [eventName(event), event if not isinstance(event, str) else payload]
        if isinstance(event, str):
            if payload is None:
                return []
            return list(payload) if isinstance(payload, (list, tuple)) else [payload]
        return [event]

    # Faking -----------------------------------------------------------------------------------------

    def fake(this, only: Any = None, exclude: Any = None) -> "EventFake":
        this._fake = EventFake(this, only, exclude)
        return this._fake

    def fakeExcept(this, exclude: Any) -> "EventFake":
        return this.fake(None, exclude)

    def restore(this) -> None:
        this._fake = None


class _Responses:
    """What the listeners answered: the list dispatch() returns, or with halt the first answer that is not None."""

    _nothing = object()

    def __init__(this, halt: bool) -> None:
        this.halt = halt
        this.items: list[Any] = []
        this.halted: Any = this._nothing

    def stopAfter(this, response: Any) -> bool:
        """Take one listener's answer; True when the rest must not run."""
        if this.halt and response is not None:
            this.halted = response
            return True
        if response is False:
            return True
        this.items.append(response)
        return False

    def result(this) -> Any:
        if this.halted is not this._nothing:
            return this.halted
        return None if this.halt else this.items


def _isAsyncListener(listener: Listener) -> bool:
    """An async def function, or a class whose handle() is async def. A queued listener is pushed, not run."""
    if isinstance(listener, str):
        try:
            listener = _importListener(listener)
        except Exception:  # noqa: BLE001 - the dispatch reports the import error itself
            return False
    if isinstance(listener, type):
        if issubclass(listener, ShouldQueue):
            return False
        return isAsync(getattr(listener, "handle", None) or getattr(listener, "__call__", None))
    return isAsync(listener)


def _awaitFromSyncCode(awaitable: Any, name: str, listener: Listener) -> Any:
    """An async listener reached by a plain dispatch(): run it when no event loop is running, and say
    what to do instead when one is (waiting here would stall it)."""
    try:
        return runAsync(awaitable)
    except RuntimeError as error:
        if "inside async code" not in str(error):
            raise
        listenerName = getattr(listener, "__qualname__", None) or type(listener).__name__
        raise RuntimeError(f"The [{name}] event has an async listener ({listenerName}), and it was dispatched with dispatch() "
                           f"inside async code. Use `await Event.dispatchAsync(event)` there instead.") from None


def _invoke(handler: Callable, arguments: list[Any]) -> Any:
    """Call with as many of the arguments as the handler accepts, so handle(event) and
    handle(event, extra=None) both work."""
    try:
        parameters = list(inspect.signature(handler).parameters.values())
    except (TypeError, ValueError):
        return handler(*arguments)
    if any(parameter.kind == parameter.VAR_POSITIONAL for parameter in parameters):
        return handler(*arguments)
    positional = [parameter for parameter in parameters if parameter.kind in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD)]
    return handler(*arguments[:len(positional)])


def eventName(event: Any) -> str:
    if isinstance(event, str):
        return event
    eventClass = event if isinstance(event, type) else type(event)
    return f"{eventClass.__module__}.{eventClass.__qualname__}"


def _eventFromSignature(listener: Callable) -> type | None:
    try:
        parameters = list(inspect.signature(listener).parameters.values())
        hints = _typeHints(listener)
    except (TypeError, ValueError):
        return None
    for parameter in parameters:
        if parameter.name in ("self", "this"):
            continue
        hint = hints.get(parameter.name, parameter.annotation)
        if isinstance(hint, type) and hint is not inspect.Parameter.empty:
            return hint
        if isinstance(hint, str):
            resolved = _resolveHint(hint, listener)
            if resolved is not None:
                return resolved
        return None
    return None


def _typeHints(target: Callable) -> dict[str, Any]:
    import typing

    try:
        return typing.get_type_hints(target)
    except Exception:  # noqa: BLE001
        return {}


def _resolveHint(hint: str, target: Callable) -> type | None:
    module = inspect.getmodule(target)
    namespace = vars(module) if module else {}
    value = namespace.get(hint.split(".")[0])
    for piece in hint.split(".")[1:]:
        value = getattr(value, piece, None)
    return value if isinstance(value, type) else None


def _importListener(dotted: str) -> type:
    modulePath, _dot, className = dotted.replace(":", ".").rpartition(".")
    module = importlib.import_module(modulePath)
    return getattr(module, className)


class EventFake:
    def __init__(this, dispatcher: Dispatcher, only: Any = None, exclude: Any = None) -> None:
        this.dispatcher = dispatcher
        this.only = [eventName(item) for item in _asList(only)] if only else None
        this.exclude = [eventName(item) for item in _asList(exclude)]
        this.events: list[tuple[Any, Any]] = []

    def shouldFake(this, event: Any) -> bool:
        name = eventName(event)
        if name in this.exclude:
            return False
        return this.only is None or name in this.only

    def record(this, event: Any, payload: Any) -> None:
        this.events.append((event, payload))

    def dispatched(this, event: Any, callback: Callable[..., bool] | None = None) -> list[Any]:
        name = eventName(event)
        found = []
        for recorded, payload in this.events:
            if eventName(recorded) != name:
                continue
            if callback is None:
                found.append(recorded)
            elif isinstance(recorded, str):
                if callback(*(payload if isinstance(payload, (list, tuple)) else [payload])):
                    found.append(recorded)
            elif callback(recorded):
                found.append(recorded)
        return found

    def hasDispatched(this, event: Any) -> bool:
        return bool(this.dispatched(event))

    def assertDispatched(this, event: Any, callback: Callable[..., bool] | int | None = None) -> None:
        if isinstance(callback, int):
            count = len(this.dispatched(event))
            assert count == callback, f"The expected [{eventName(event)}] event was dispatched {count} times instead of {callback} times."
            return
        assert this.dispatched(event, callback), f"The expected [{eventName(event)}] event was not dispatched."

    def assertDispatchedTimes(this, event: Any, times: int = 1) -> None:
        this.assertDispatched(event, times)

    def assertNotDispatched(this, event: Any, callback: Callable[..., bool] | None = None) -> None:
        assert not this.dispatched(event, callback), f"The unexpected [{eventName(event)}] event was dispatched."

    def assertNothingDispatched(this) -> None:
        names = ", ".join(eventName(recorded) for recorded, _payload in this.events)
        assert not this.events, f"{len(this.events)} unexpected events were dispatched: {names}"

    def assertListening(this, event: Any, listener: Any) -> None:
        listeners = this.dispatcher.getListeners(event)
        wanted = listener if not isinstance(listener, str) else _importListener(listener)
        assert any(item is wanted or item == wanted for item in listeners), \
            f"Event [{eventName(event)}] does not have the [{getattr(wanted, '__name__', wanted)}] listener attached to it."


def _asList(value: Any) -> list[Any]:
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple, set)) else [value]


class EventFacade:
    dispatcher = Dispatcher()

    @classmethod
    def listen(cls, events: Any, listener: Listener | None = None) -> None:
        cls.dispatcher.listen(events, listener)

    @classmethod
    def subscribe(cls, subscriber: Any) -> None:
        cls.dispatcher.subscribe(subscriber)

    @classmethod
    def dispatch(cls, event: Any, payload: Any = None) -> Any:
        return cls.dispatcher.dispatch(event, payload)

    @classmethod
    async def dispatchAsync(cls, event: Any, payload: Any = None) -> Any:
        return await cls.dispatcher.dispatchAsync(event, payload)

    @classmethod
    def until(cls, event: Any, payload: Any = None) -> Any:
        return cls.dispatcher.until(event, payload)

    @classmethod
    async def untilAsync(cls, event: Any, payload: Any = None) -> Any:
        return await cls.dispatcher.untilAsync(event, payload)

    @classmethod
    async def dispatchIfAsync(cls, condition: Any, event: Any, payload: Any = None) -> Any:
        return await cls.dispatcher.dispatchIfAsync(condition, event, payload)

    @classmethod
    async def dispatchUnlessAsync(cls, condition: Any, event: Any, payload: Any = None) -> Any:
        return await cls.dispatcher.dispatchUnlessAsync(condition, event, payload)

    @classmethod
    def dispatchIf(cls, condition: Any, event: Any, payload: Any = None) -> Any:
        return cls.dispatcher.dispatchIf(condition, event, payload)

    @classmethod
    def dispatchUnless(cls, condition: Any, event: Any, payload: Any = None) -> Any:
        return cls.dispatcher.dispatchUnless(condition, event, payload)

    @classmethod
    def hasListeners(cls, event: Any) -> bool:
        return cls.dispatcher.hasListeners(event)

    @classmethod
    def getListeners(cls, event: Any) -> list[Listener]:
        return cls.dispatcher.getListeners(event)

    @classmethod
    def forget(cls, event: Any) -> None:
        cls.dispatcher.forget(event)

    @classmethod
    def forgetAll(cls) -> None:
        cls.dispatcher.forgetAll()

    @classmethod
    def fake(cls, only: Any = None, exclude: Any = None) -> EventFake:
        return cls.dispatcher.fake(only, exclude)

    @classmethod
    def fakeExcept(cls, exclude: Any) -> EventFake:
        return cls.dispatcher.fakeExcept(exclude)

    @classmethod
    def fakeFor(cls, callback: Callable[[], Any], only: Any = None) -> Any:
        fake = cls.dispatcher.fake(only)
        try:
            return callback()
        finally:
            cls.dispatcher.restore()
        return fake

    @classmethod
    def restore(cls) -> None:
        cls.dispatcher.restore()

    @classmethod
    def _fakeOrFail(cls) -> EventFake:
        if cls.dispatcher._fake is None:
            raise RuntimeError("Call Event.fake() before asserting what was dispatched.")
        return cls.dispatcher._fake

    @classmethod
    def assertDispatched(cls, event: Any, callback: Any = None) -> None:
        cls._fakeOrFail().assertDispatched(event, callback)

    @classmethod
    def assertDispatchedTimes(cls, event: Any, times: int = 1) -> None:
        cls._fakeOrFail().assertDispatchedTimes(event, times)

    @classmethod
    def assertNotDispatched(cls, event: Any, callback: Any = None) -> None:
        cls._fakeOrFail().assertNotDispatched(event, callback)

    @classmethod
    def assertNothingDispatched(cls) -> None:
        cls._fakeOrFail().assertNothingDispatched()

    @classmethod
    def assertListening(cls, event: Any, listener: Any) -> None:
        cls._fakeOrFail().assertListening(event, listener)

    @classmethod
    def dispatched(cls, event: Any, callback: Any = None) -> list[Any]:
        return cls._fakeOrFail().dispatched(event, callback)


Event = EventFacade


def event(target: Any, payload: Any = None) -> Any:
    """`event(OrderShipped(order))`, Laravel's helper."""
    return Event.dispatch(target, payload)


async def eventAsync(target: Any, payload: Any = None) -> Any:
    """`await eventAsync(OrderShipped(order))`: the helper for async code."""
    return await Event.dispatchAsync(target, payload)


# Discovery and boot -------------------------------------------------------------------------------------

def discoverListeners(folder: Path, packageName: str = "app.Listeners") -> int:
    """Every class in app/Listeners whose handle() hints its event is registered, as Laravel 11 does."""
    if not folder.is_dir():
        return 0
    registered = 0
    for file in sorted(folder.rglob("*.py")):
        if file.name.startswith("_"):
            continue
        relative = file.relative_to(folder).with_suffix("")
        moduleName = ".".join([packageName, *relative.parts])
        try:
            module = importlib.import_module(moduleName)
        except Exception as error:  # noqa: BLE001
            raise ImportError(f"Could not import listener module {moduleName}: {error}") from error
        for _name, candidate in inspect.getmembers(module, inspect.isclass):
            if candidate.__module__ != module.__name__ or not hasattr(candidate, "handle"):
                continue
            eventClass = _eventFromSignature(candidate.handle)
            if eventClass is not None:
                Event.listen(eventClass, candidate)
                registered += 1
    return registered


def registerProviderListeners(providers: list[Any]) -> None:
    """A provider may carry `listen = {OrderShipped: [SendShipmentNotification]}` and `subscribe = [...]`."""
    for provider in providers:
        for eventClass, listeners in (getattr(provider, "listen", None) or {}).items():
            for listener in listeners if isinstance(listeners, (list, tuple)) else [listeners]:
                Event.listen(eventClass, listener)
        for subscriber in getattr(provider, "subscribe", None) or []:
            Event.subscribe(subscriber)


def bootEvents(app: Any) -> Dispatcher:
    Event.dispatcher.reset()
    return Event.dispatcher


def discoverForApplication(app: Any) -> None:
    discoverListeners(app.pathFor("listeners"), app.moduleFor("listeners"))
    registerProviderListeners(getattr(app, "providers", []) or [])


__all__ = ["Dispatchable", "Dispatcher", "Event", "EventFacade", "EventFake", "bootEvents",
           "discoverForApplication", "discoverListeners", "event", "eventAsync", "eventName", "registerProviderListeners"]
