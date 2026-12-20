"""Async sessions: the session is read and saved without blocking the event loop, on every driver."""

import asyncio
import threading

from tests.async_fakes import installFakeRedis
from venom.foundation.context import Context
from venom.http.core_middleware import StartSession
from venom.session import ArraySessionStore, FileSessionStore, RedisSessionStore, Session, SessionManager
from venom.support.redis import RedisClient


class FakeRequest:
    def __init__(this, cookies=None, method="GET"):
        this.cookies = dict(cookies or {})
        this.method = method

    def cookie(this, name, default=None):
        return this.cookies.get(name, default)

    def isMethod(this, method):
        return this.method == method

    def ajax(this):
        return False

    def wantsJson(this):
        return False

    def fullUrl(this):
        return "http://localhost/dashboard"


class FakeCookies:
    def __init__(this):
        this.queued = {}

    def queue(this, name, value, minutes=None, **options):
        this.queued[name] = value


async def roundTrip(store) -> tuple:
    session = await Session(store).startAsync()
    session.put("cart", ["apple"])
    session.flash("status", "Saved!")
    await session.saveAsync()
    again = await Session(store, session.getId()).startAsync()
    oldId = again.getId()
    await again.regenerateAsync(destroy=True)
    gone = await store.readAsync(oldId)
    return again.get("cart"), again.get("status"), again.has("_token"), gone, again.getId() != oldId


def test_array_and_file_sessions_load_and_save_async(tmp_path):
    expected = (["apple"], "Saved!", True, None, True)
    assert asyncio.run(roundTrip(ArraySessionStore())) == expected

    store = FileSessionStore(tmp_path / "sessions")
    threads = set()
    original = store.read

    def recordingRead(identifier):
        threads.add(threading.get_ident())
        return original(identifier)

    store.read = recordingRead
    assert asyncio.run(roundTrip(store)) == expected
    assert threads and threading.get_ident() not in threads


def test_redis_sessions_use_redis_asyncio(monkeypatch):
    server = installFakeRedis(monkeypatch)
    store = RedisSessionStore(RedisClient("127.0.0.1", 6399), lifetimeMinutes=30, prefix="app_session:")
    assert asyncio.run(roundTrip(store)) == (["apple"], "Saved!", True, None, True)
    sets = [command for command in server.commands if command[0] == "SET"]
    assert sets and all(command[1].startswith("app_session:") and command[3:] == ("EX", 1800) for command in sets)


def test_the_manager_starts_and_finishes_a_request_async():
    manager = SessionManager({"driver": "array", "lottery": [1, 1]}, "Shop", appKey="base64:dGVzdGtleXRlc3RrZXl0ZXN0a2V5dGVzdGtleTEyMzQ=")
    gcCalls = []
    manager._array.gcAsync = lambda minutes: _record(gcCalls, minutes)

    async def firstVisit():
        with Context(FakeRequest()) as requestContext:
            cookies = FakeCookies()
            requestContext.set("cookies", cookies)
            session = await manager.startRequestAsync(FakeRequest())
            assert requestContext.get("session") is session
            session.put("name", "Ada")
            await manager.finishRequestAsync(FakeRequest(), session)
            return cookies.queued[manager.cookieName], session

    cookie, session = asyncio.run(firstVisit())
    assert session.previousUrl() == "http://localhost/dashboard" and gcCalls == [120]

    async def secondVisit():
        with Context(FakeRequest()):
            return await manager.fromRequestAsync(FakeRequest({manager.cookieName: cookie}))

    assert asyncio.run(secondVisit()).get("name") == "Ada"


async def _record(calls, value):
    calls.append(value)


def test_start_session_handle_async_wraps_an_async_action(monkeypatch):
    from venom.foundation.application import Application

    manager = SessionManager({"driver": "array", "lottery": [0, 100]}, "Shop", appKey="base64:dGVzdGtleXRlc3RrZXl0ZXN0a2V5dGVzdGtleTEyMzQ=")

    class CurrentApp:
        sessions = manager

    monkeypatch.setattr(Application, "current", classmethod(lambda cls: CurrentApp()))

    async def action(request):
        from venom.foundation.context import context

        context().get("session").put("visited", True)
        return "page"

    async def scenario():
        with Context(FakeRequest()) as requestContext:
            requestContext.set("cookies", FakeCookies())
            response = await StartSession().handleAsync(FakeRequest(), action)
            return response, requestContext.get("session")

    response, session = asyncio.run(scenario())
    assert response == "page" and manager._array.read(session.getId())["visited"] is True
