"""One name per call: `await Storage.get(...)` in async code, `Storage.get(...)` everywhere else, and a
forgotten await is an error rather than a silent bug."""

import asyncio

import pytest

from tests.async_fakes import installFakeAiofiles
from tests.test_async_http import clientFor
from venom.cache import Cache
from venom.storage import Storage
from venom.support.asynchronous import runAsync
from venom.support.awaitable import MissingAwait, awaitable, inAsyncCode, missedAwaits, syncCode


def test_the_same_call_is_plain_in_sync_code_and_awaited_in_async_code(monkeypatch):
    installFakeAiofiles(monkeypatch)
    Storage.fake("local")
    Storage.put("notes/a.txt", "hello")
    assert Storage.get("notes/a.txt") == b"hello"

    async def work():
        await Storage.put("notes/b.txt", "world")
        return await Storage.get("notes/b.txt"), await Storage.exists("notes/a.txt")

    assert asyncio.run(work()) == (b"world", True)
    assert Storage.get("notes/b.txt") == b"world"


def test_using_a_result_that_was_not_awaited_names_the_call():
    Storage.fake("local")
    Storage.put("a.txt", "x")

    async def work():
        contents = Storage.get("a.txt")
        with pytest.raises(MissingAwait, match=r"\.get\(\) was called in async code without await"):
            contents.decode()
        with pytest.raises(MissingAwait):
            if Storage.exists("a.txt"):
                pass
        with pytest.raises(MissingAwait):
            f"{Storage.size('a.txt')}"

    asyncio.run(work())


def test_a_dropped_call_is_remembered_and_raised_at_the_next_await():
    Storage.fake("local")

    async def work():
        Storage.put("lost.txt", "never written")
        assert len(missedAwaits()) == 1 and missedAwaits()[0].endswith(".put")
        with pytest.raises(MissingAwait, match=r"\.put\(\) was called in async code without await"):
            await Storage.exists("lost.txt")
        return await Storage.exists("lost.txt")

    assert asyncio.run(work()) is False


def test_an_async_action_that_forgets_an_await_fails_the_request(project):
    extra = """

@Route.get('/forgets')
async def forgets(request: ctx.Request):
    Cache.put('greeting', 'hello', 60)
    return 'stored'


@Route.get('/remembers')
async def remembers(request: ctx.Request):
    await Cache.put('greeting', 'hello', 60)
    return await Cache.get('greeting')
"""
    client = clientFor(project, extraRoutes="from venom.cache import Cache\n" + extra)
    assert client.get("/remembers").text == "hello"
    failed = client.get("/forgets")
    assert failed.status_code == 500


def test_sync_code_on_a_worker_thread_and_inside_sync_code_gets_plain_results():
    Cache.flush()

    def onTheThread():
        assert not inAsyncCode()
        Cache.put("k", "v", 60)
        return Cache.get("k")

    async def work():
        with syncCode():
            Cache.put("inPlace", 1, 60)
        return await asyncio.to_thread(onTheThread), await Cache.get("inPlace")

    assert asyncio.run(work()) == ("v", 1)


def test_run_async_takes_a_callable_so_its_calls_take_the_async_path(monkeypatch):
    installFakeAiofiles(monkeypatch)
    Storage.fake("local")
    runAsync(lambda: Storage.put("from-sync.txt", "ok"))
    assert Storage.get("from-sync.txt") == b"ok"


def test_a_subclass_can_write_the_method_as_async_def():
    @awaitable
    class Sender:
        def send(this, text):
            return "sync " + text

        async def _sendAsync(this, text):
            return "async " + text

    class Mine(Sender):
        async def send(this, text):
            await asyncio.sleep(0)
            return "mine " + text

    assert Mine().send("hi") == "mine hi"              # sync code runs it to the end

    async def work():
        return await Mine().send("there")

    assert asyncio.run(work()) == "mine there"


def test_request_user_is_awaited_in_async_code_and_a_resource_reads_it_plainly(project):
    extra = """

class Profile(JsonResource):
    def toArray(this, request):
        return {'name': this.resource['name'], 'guest': request.user() is None}


@Route.get('/whoami')
async def whoami(request: ctx.Request):
    return {'user': await request.user()}


@Route.get('/profile')
async def profile(request: ctx.Request):
    return Profile({'name': 'Ada'})


@Route.get('/forgot-user')
async def forgotUser(request: ctx.Request):
    return {'guest': request.user() is None}
"""
    client = clientFor(project, extraRoutes="from venom.http.resources import JsonResource\n" + extra)
    assert client.get("/whoami").json() == {"user": None}
    assert client.get("/profile").json()["data"] == {"name": "Ada", "guest": True}
    assert client.get("/forgot-user").status_code == 500


def test_a_form_request_reads_its_validated_data_in_place_in_an_async_action(project):
    extra = """

class StoreNote(FormRequest):
    def rules(this):
        return {'title': 'required'}


@Route.post('/notes')
async def storeNote(request: StoreNote):
    return {'title': request.validated('title'), 'all': request.validated(), 'safe': dict(request.safe())}
"""
    client = clientFor(project, extraRoutes="from venom import FormRequest\n" + extra)
    response = client.post("/notes", json={"title": "Hello"})
    assert response.status_code == 200, response.text
    assert response.json() == {"title": "Hello", "all": {"title": "Hello"}, "safe": {"title": "Hello"}}
