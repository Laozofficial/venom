"""Async events: dispatchAsync awaits async listeners and runs sync ones on a thread; dispatch() copes with async listeners."""

import asyncio
import threading

import pytest

from venom.events import Dispatchable, Dispatcher, Event, eventAsync


class OrderShipped(Dispatchable):
    def __init__(this, order):
        this.order = order


@pytest.fixture(autouse=True)
def freshDispatcher(monkeypatch):
    monkeypatch.setattr(Event, "dispatcher", Dispatcher())


def test_dispatch_async_runs_async_and_sync_listeners_in_order():
    seen = []

    class SendEmail:
        async def handle(this, event: OrderShipped):
            await asyncio.sleep(0)
            seen.append(("email", event.order))
            return "emailed"

    def logIt(event: OrderShipped):
        seen.append(("log", event.order, threading.get_ident() != mainThread))
        return "logged"

    async def wildcard(name, event):
        seen.append(("wildcard", name.rsplit(".", 1)[-1]))

    mainThread = threading.get_ident()
    Event.listen(OrderShipped, SendEmail)
    Event.listen(logIt)
    Event.listen("*OrderShipped", wildcard)

    responses = asyncio.run(OrderShipped.dispatchAsync(7))
    assert responses == ["emailed", "logged", None]
    assert seen == [("email", 7), ("log", 7, True), ("wildcard", "OrderShipped")]


def test_halting_and_false_stop_the_rest_in_async_dispatch():
    async def first(event: OrderShipped):
        return None

    async def answer(event: OrderShipped):
        return "answer"

    Event.listen(OrderShipped, first)
    Event.listen(OrderShipped, answer)
    Event.listen(OrderShipped, lambda event: pytest.fail("never reached"))
    assert asyncio.run(Event.untilAsync(OrderShipped(1))) == "answer"

    Event.forgetAll()
    Event.listen("order.placed", lambda order: False)
    Event.listen("order.placed", lambda order: pytest.fail("never reached"))
    assert asyncio.run(Event.dispatchAsync("order.placed", [1])) == []
    assert asyncio.run(Event.dispatchIfAsync(False, "order.placed")) is None


def test_plain_dispatch_runs_an_async_listener_outside_async_code():
    seen = []

    async def listener(event: OrderShipped):
        seen.append(event.order)
        return "done"

    Event.listen(listener)
    assert OrderShipped.dispatch(3) == ["done"] and seen == [3]


def test_plain_dispatch_inside_async_code_points_at_dispatch_async():
    async def listener(event: OrderShipped):
        return "done"

    Event.listen(listener)

    async def scenario():
        OrderShipped.dispatch(3)

    with pytest.raises(RuntimeError) as raised:
        asyncio.run(scenario())
    assert "Event.dispatchAsync" in str(raised.value) and "listener" in str(raised.value)


def test_event_fake_records_async_dispatches():
    Event.listen(OrderShipped, lambda event: pytest.fail("faked events run no listeners"))
    Event.fake()

    async def scenario():
        await OrderShipped.dispatchAsync(9)
        await eventAsync("user.login", ["ada"])

    asyncio.run(scenario())
    Event.assertDispatched(OrderShipped, lambda event: event.order == 9)
    Event.assertDispatched("user.login", lambda name: name == "ada")
    Event.assertDispatchedTimes(OrderShipped, 1)


def test_dispatch_if_and_unless_async_run_the_listeners_only_when_the_condition_says_so():
    heard = []

    async def listener(event):
        heard.append(event.order)

    Event.listen(OrderShipped, listener)

    async def scenario():
        return [await OrderShipped.dispatchIfAsync(True, "yes"), await OrderShipped.dispatchIfAsync(False, "no"),
                await OrderShipped.dispatchUnlessAsync(True, "no"), await OrderShipped.dispatchUnlessAsync(False, "also yes")]

    results = asyncio.run(scenario())
    assert heard == ["yes", "also yes"]
    assert results[1] is None and results[2] is None


def test_broadcast_async_sends_when_awaited():
    from venom.broadcasting import Broadcast, PrivateChannel, broadcastAsync

    class Shipped(Dispatchable):
        def __init__(this, order):
            this.order = order

        def broadcastOn(this):
            return [PrivateChannel("orders." + str(this.order))]

    fake = Broadcast.fake()
    try:
        async def scenario():
            await Shipped.broadcastAsync(7)
            await broadcastAsync(Shipped(8)).toOthers()

        asyncio.run(scenario())
        fake.assertBroadcastedOn("private-orders.7", Shipped)
        fake.assertBroadcastedOn("private-orders.8", Shipped)
    finally:
        Broadcast.restore()
