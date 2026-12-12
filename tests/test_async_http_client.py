"""The async HTTP client: getAsync and friends share the fakes, retries, middleware and pool with the sync verbs."""

import asyncio
import json

import httpx
import pytest

from venom import Http
from venom.http.client import ConnectionException, RequestException, StrayRequestException


@pytest.fixture(autouse=True)
def freshHttp():
    Http.newFactory()
    yield
    Http.newFactory()


def test_async_verbs_go_through_an_httpx_async_transport():
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"method": request.method, "url": str(request.url),
                                         "body": request.content.decode(), "auth": request.headers.get("authorization")},
                              headers={"Set-Cookie": "session=abc; Path=/"})

    transport = httpx.MockTransport(answer)

    async def scenario():
        client = Http.withOptions({"transport": transport})
        fetched = await client.withToken("secret").timeout(5).getAsync("https://api.test/users", {"page": 2})
        posted = await Http.withOptions({"transport": transport}).postAsync("https://api.test/users", {"name": "Ada"})
        removed = await Http.withOptions({"transport": transport}).deleteAsync("https://api.test/users/1")
        return fetched, posted, removed

    fetched, posted, removed = asyncio.run(scenario())
    assert fetched.ok() and fetched.json("method") == "GET" and fetched.json("url") == "https://api.test/users?page=2"
    assert fetched.json("auth") == "Bearer secret" and fetched.cookies() == {"session": "abc"}
    assert posted.json("method") == "POST" and json.loads(posted.json("body")) == {"name": "Ada"}
    assert removed.json("method") == "DELETE"


def test_async_connection_errors_become_connection_exceptions():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ConnectionException):
        asyncio.run(Http.withOptions({"transport": httpx.MockTransport(refuse)}).getAsync("https://down.test/"))


def test_fakes_and_assertions_see_async_requests():
    Http.fake({
        "github.com/*": Http.response({"login": "ada"}),
        "flaky.test/*": Http.sequence().push({"try": 1}, 503).push({"try": 2}),
        "down.test/*": Http.failedConnection(),
    })

    async def scenario():
        user = await Http.withToken("t").getAsync("https://github.com/users/ada")
        first = await Http.getAsync("https://flaky.test/x")
        second = await Http.getAsync("https://flaky.test/x")
        with pytest.raises(ConnectionException):
            await Http.getAsync("https://down.test/x")
        return user, first, second

    user, first, second = asyncio.run(scenario())
    assert user.json("login") == "ada" and first.status() == 503 and second.json("try") == 2
    Http.assertSent(lambda request: request.url() == "https://github.com/users/ada" and request.hasHeader("Authorization", "Bearer t"))
    Http.assertSentCount(4)

    Http.newFactory()
    Http.fake({"echo.test/*": Http.response("ok")}).preventStrayRequests()
    with pytest.raises(StrayRequestException):
        asyncio.run(Http.getAsync("https://stray.test/"))


def test_async_retries_and_throw():
    Http.disableSleep()
    attempts = {"count": 0}

    def unstable(request):
        attempts["count"] += 1
        return Http.response("busy", 503) if attempts["count"] < 3 else Http.response({"ok": True})

    Http.fake({"retry.test/*": unstable, "never.test/*": Http.response("down", 500), "conn.test/*": Http.failedConnection()})

    async def scenario():
        response = await Http.retry(3, 100).getAsync("https://retry.test/x")
        with pytest.raises(RequestException):
            await Http.retry(2, 0).getAsync("https://never.test/x")
        kept = await Http.retry(2, 0, throw=False).getAsync("https://never.test/x")
        with pytest.raises(ConnectionException):
            await Http.retry(2, 0).getAsync("https://conn.test/x")
        with pytest.raises(RequestException):
            await Http.throw_().getAsync("https://never.test/y")
        return response, kept

    response, kept = asyncio.run(scenario())
    assert response.json("ok") is True and attempts["count"] == 3 and kept.status() == 500
    assert len(Http.recorded(lambda request: "conn.test" in request.url())) == 2


def test_async_retry_waits_without_blocking_the_loop():
    Http.fake({"slow.test/*": Http.sequence().push("busy", 503).push("ok")})
    ticks = []

    async def ticker():
        for _ in range(3):
            ticks.append("tick")
            await asyncio.sleep(0.01)

    async def scenario():
        request = Http.retry(2, 50).getAsync("https://slow.test/")
        response, _ = await asyncio.gather(request, ticker())
        return response

    assert asyncio.run(scenario()).body() == "ok" and len(ticks) == 3


def test_middleware_sync_async_and_global_all_run_for_async_requests():
    Http.fake({"mw.test/*": lambda request: Http.response({"signed": request.header("X-Signed"), "async": request.header("X-Async")})})
    seen = []

    async def asyncLayer(request, nextHandler):
        request.headersMap["X-Async"] = "yes"
        response = await nextHandler(request)
        seen.append("async after")
        return response

    def plainLayer(request, nextHandler):
        seen.append("plain before")
        response = nextHandler(request)
        seen.append("plain after")
        return response

    Http.globalRequestMiddleware(lambda request: request.headersMap.update({"X-Global": "1"}) or request)

    async def scenario():
        return await (Http.withRequestMiddleware(lambda request: request.headersMap.update({"X-Signed": "yes"}) or request)
                      .withResponseMiddleware(lambda response: seen.append(response.status()) or response)
                      .withMiddleware(plainLayer)
                      .withMiddleware(asyncLayer)
                      .beforeSending(lambda request, options: seen.append("before sending"))
                      .getAsync("https://mw.test/x"))

    response = asyncio.run(scenario())
    assert response.json() == {"signed": "yes", "async": "yes"}
    assert seen == ["plain before", "before sending", "async after", "plain after", 200]
    Http.assertSent(lambda request: request.header("X-Global") == "1")


def test_pool_async_sends_every_request_together():
    Http.fake({"pool.test/*": lambda request: Http.response({"url": request.url()}), "down.test/*": Http.failedConnection()})

    async def scenario():
        return await Http.poolAsync(lambda pool: [
            pool.as_("first").get("https://pool.test/1"),
            pool.as_("second").withToken("x").getAsync("https://pool.test/2"),
            pool.get("https://pool.test/3"),
            pool.as_("broken").get("https://down.test/"),
        ])

    responses = asyncio.run(scenario())
    assert responses["first"].json("url") == "https://pool.test/1" and responses["second"].json("url") == "https://pool.test/2"
    assert responses[2].ok() and isinstance(responses["broken"], ConnectionException)
    Http.assertSent(lambda request: request.url().endswith("/2") and request.hasHeader("Authorization", "Bearer x"))


def test_a_sync_transport_on_the_factory_still_serves_async_requests():
    from venom.http.client import Response

    Http.factory.transport = lambda pending, request: Response(201, b"made", {}, request)
    assert asyncio.run(Http.postAsync("https://custom.test/", {"a": 1})).created()
