"""Async queues: dispatchAsync and pushAsync never block the loop, and a job whose handle() is async def runs."""

import asyncio
import json
import sys
import threading

import pytest

from tests.async_fakes import installFakeRedis
from venom.queue import Bus, Job, Queue, QueueConnection, QueuedJob, RedisQueue, dispatchAsync
from venom.support.redis import RedisClient

RAN: list = []


class AsyncReport(Job):
    def __init__(this, name):
        this.name = name

    async def handle(this):
        await asyncio.sleep(0)
        RAN.append(("async", this.name))


class PlainReport(Job):
    def __init__(this, name):
        this.name = name

    def handle(this):
        RAN.append(("plain", this.name, threading.current_thread().name))


def remember(name):
    RAN.append(("closure", name))


THIS_MODULE = sys.modules[__name__]


@pytest.fixture(autouse=True)
def keepThisModule(monkeypatch):
    """Booting a test app forgets cached tests.* modules. Jobs are pickled by module path, so the
    module that defines them must stay the one in sys.modules."""
    monkeypatch.setitem(sys.modules, __name__, THIS_MODULE)


@pytest.fixture(autouse=True)
def syncQueue():
    manager = Queue.manager
    saved = dict(manager.__dict__)
    busFake = Bus.dispatcher._fake
    manager.configure({"default": "sync", "connections": {"sync": {"driver": "sync"}}, "failed": {"driver": "array"}}, None)
    RAN.clear()
    yield manager
    manager.__dict__.clear()
    manager.__dict__.update(saved)
    Bus.dispatcher._fake = busFake


def test_an_async_handle_runs_when_dispatched_from_sync_code():
    AsyncReport.dispatchSync("sync-code")
    PlainReport.dispatch("plain").dispatch()
    assert RAN[0] == ("async", "sync-code") and RAN[1][:2] == ("plain", "plain")


def test_dispatch_async_on_the_sync_connection_runs_the_job_on_a_worker_thread():
    async def scenario():
        await AsyncReport.dispatchAsync("awaited")
        await PlainReport.dispatch("chained").onQueue("high").dispatchAsync()
        await dispatchAsync(AsyncReport("helper"))

    asyncio.run(scenario())
    assert RAN[0] == ("async", "awaited") and RAN[2] == ("async", "helper")
    assert RAN[1][:2] == ("plain", "chained") and RAN[1][2] != threading.main_thread().name


def test_bus_fake_and_queue_fake_record_async_dispatches():
    Bus.fake()

    async def busScenario():
        await AsyncReport.dispatchAsync("faked").onQueue("reports")
        await Bus.dispatchAsync(PlainReport("also faked"))

    asyncio.run(busScenario())
    Bus.assertDispatched(AsyncReport, lambda job: job.name == "faked" and job.queue == "reports")
    Bus.assertDispatched(PlainReport)
    assert RAN == []

    Bus.dispatcher._fake = None
    Queue.fake()

    async def queueScenario():
        await AsyncReport.dispatchAsync("queued").onQueue("reports")
        await Queue.pushAsync(PlainReport("pushed"), None, "other")
        await Queue.laterAsync(60, PlainReport("later"))

    asyncio.run(queueScenario())
    Queue.assertPushed(AsyncReport)
    Queue.assertPushedOn("other", PlainReport)
    assert RAN == []


def test_the_redis_queue_pushes_through_redis_asyncio_and_the_worker_runs_async_jobs(monkeypatch):
    server = installFakeRedis(monkeypatch)
    connection = RedisQueue({"queue": "default"}, "redis", client=RedisClient("127.0.0.1", 6399))

    async def scenario():
        first = await connection.pushAsync(AsyncReport("from redis"))
        later = await connection.laterAsync(30, PlainReport("delayed"), None, "slow")
        return first, later

    first, later = asyncio.run(scenario())
    stored = server.values[b"queues:default"]
    assert len(stored) == 1 and json.loads(stored[0])["uuid"] == first
    assert list(server.values[b"queues:slow:delayed"]) and later
    QueuedJob(connection, "default", stored[0].decode(), first, 1).fire()
    assert RAN == [("async", "from redis")]


def test_a_connection_without_an_async_client_pushes_on_a_worker_thread():
    pushes = []

    class Recording(QueueConnection):
        def pushRaw(this, payload, queue, options=None):
            pushes.append((queue, json.loads(payload)["displayName"], threading.get_ident()))
            return "id-1"

    connection = Recording({"queue": "default"}, "recording")
    assert asyncio.run(connection.pushAsync(PlainReport("x"))) == "id-1"
    assert pushes[0][:2] == ("default", "tests.test_async_queue.PlainReport") and pushes[0][2] != threading.get_ident()


def test_a_queued_closure_and_listener_may_be_async():
    from venom.queue import CallQueuedClosure, CallQueuedListener

    async def closure():
        RAN.append("closure ran")

    job = CallQueuedClosure(closure)
    assert queuedJobFor(job).fire() is None and RAN == ["closure ran"]

    listener = CallQueuedListener("tests.test_async_queue.AsyncListener", "handle", "the event", None)
    queuedJobFor(listener).fire()
    assert RAN[-1] == ("listener", "the event")


class AsyncListener:
    async def handle(this, event):
        RAN.append(("listener", event))


def queuedJobFor(job):
    queued = QueuedJob(Queue.manager.connection(), "default", json.dumps({"uuid": "u", "data": {"command": ""}}), None, 1)
    queued.instance = job
    return queued


def test_dispatch_if_and_unless_async_send_only_when_the_condition_says_so():
    async def scenario():
        await AsyncReport.dispatchIfAsync(True, "if yes")
        await AsyncReport.dispatchIfAsync(False, "if no").onQueue("reports")
        await PlainReport.dispatchUnlessAsync(True, "unless yes")
        await PlainReport.dispatchUnlessAsync(False, "unless no")

    asyncio.run(scenario())
    assert [entry[:2] for entry in RAN] == [("async", "if yes"), ("plain", "unless no")]


def test_a_skipped_dispatch_never_builds_the_job():
    built = []

    class Counted(Job):
        def __init__(this):
            built.append(this)

        def handle(this):
            pass

    async def scenario():
        await Counted.dispatchIfAsync(False).onQueue("x").delay(5)

    asyncio.run(scenario())
    assert built == []


def test_dispatch_sync_async_runs_the_job_now_and_the_fake_records_it():
    from venom.queue import dispatchSyncAsync

    async def scenario():
        await AsyncReport.dispatchSyncAsync("now")
        await dispatchSyncAsync(PlainReport("helper"))
        await Bus.dispatchNowAsync(AsyncReport("bus now"))

    asyncio.run(scenario())
    assert [entry[:2] for entry in RAN] == [("async", "now"), ("plain", "helper"), ("async", "bus now")]

    Bus.fake()
    asyncio.run(Bus.dispatchSyncAsync(PlainReport("faked")))
    Bus.assertDispatchedSync(PlainReport)
    assert len(RAN) == 3


def test_a_chain_dispatched_from_async_code_runs_every_job_in_order():
    async def scenario():
        await Bus.chain([AsyncReport("first"), PlainReport("second"), AsyncReport("third")]).dispatchAsync()
        await AsyncReport.withChain([PlainReport("chained")]).dispatchAsync("lead")

    asyncio.run(scenario())
    assert [entry[:2] for entry in RAN] == [("async", "first"), ("plain", "second"), ("async", "third"),
                                            ("async", "lead"), ("plain", "chained")]


def test_a_batch_dispatched_from_async_code_runs_and_can_be_found_again():
    finished = []

    async def scenario():
        batch = await Bus.batch([PlainReport("one"), AsyncReport("two")]).then(lambda done: finished.append(done.id)).dispatchAsync()
        found = await Bus.findBatchAsync(batch.id)
        fresh = await batch.freshAsync()
        skipped = await Bus.batch([PlainReport("never")]).dispatchIfAsync(False)
        return batch, found, fresh, skipped

    batch, found, fresh, skipped = asyncio.run(scenario())
    assert sorted(entry[1] for entry in RAN) == ["one", "two"]
    assert found.id == batch.id and fresh.finished() and fresh.totalJobs == 2
    assert finished == [batch.id] and skipped is None


def test_queue_size_and_clear_async_ask_the_connection():
    Queue.fake()

    async def scenario():
        await Queue.pushAsync(PlainReport("waiting"))
        await Queue.pushAsync(PlainReport("waiting too"))
        before = await Queue.sizeAsync()
        cleared = await Queue.clearAsync()
        return before, cleared, await Queue.sizeAsync()

    assert asyncio.run(scenario()) == (2, 2, 0)


def test_the_redis_queue_counts_and_clears_on_its_async_client(monkeypatch):
    installFakeRedis(monkeypatch)
    connection = RedisQueue({"queue": "default"}, "redis", client=RedisClient("127.0.0.1", 6399))

    async def scenario():
        await connection.pushAsync(PlainReport("a"))
        await connection.laterAsync(60, PlainReport("b"))
        size = await connection.sizeAsync()
        cleared = await connection.clearAsync()
        return size, cleared, await connection.sizeAsync()

    assert asyncio.run(scenario()) == (2, 2, 0)
