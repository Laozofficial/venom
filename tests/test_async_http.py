"""Async routes: an `async def` action or middleware is awaited on the event loop, a sync one keeps
running on a worker thread, and the two mix in one chain."""

from starlette.testclient import TestClient

from venom.foundation.application import Application

CONTROLLER = """
import asyncio
import threading

from venom import ctx, public
from app.Http.Controllers.Controller import Controller


class ReportController(Controller):
    @public
    async def index(this, request: ctx.Request):
        await asyncio.sleep(0)
        return {'async': True, 'thread': threading.current_thread().name, 'name': request.query('name')}

    @public
    def legacy(this, request: ctx.Request):
        return {'async': False, 'thread': threading.current_thread().name}


class SummaryController(Controller):
    @public
    async def __call__(this, request: ctx.Request):
        return 'summary for ' + request.query('year', 'all')
"""

MIDDLEWARE = """
import threading

from venom import Middleware, auth
from venom.foundation.context import context


class Member:
    def __init__(this, identifier):
        this.id = identifier

    def getAuthIdentifier(this):
        return this.id


class SyncStamp(Middleware):
    def handle(this, request, next):
        context().set('trail', [*(context().get('trail') or []), 'sync in'])
        response = next(request)
        response.headers['x-sync'] = threading.current_thread().name
        return response


class AsyncStamp(Middleware):
    async def handle(this, request, next):
        context().set('trail', [*(context().get('trail') or []), 'async in'])
        response = await next(request)
        response.headers['x-async'] = threading.current_thread().name
        return response


class AsyncWithParameters(Middleware):
    async def handle(this, request, next, role):
        context().set('role', role)
        return await next(request)


class LogsIn(Middleware):
    def handle(this, request, next):
        auth().setUser(Member(42))
        return next(request)


class Remembers(Middleware):
    def handle(this, request, next):
        return next(request)

    async def terminate(this, request, response):
        open('terminated.log', 'a').write('async terminate ' + str(response.status_code) + '\\n')
"""

ROUTES = """
import asyncio
import threading

from venom import Route, abort, auth, ctx
from venom.foundation.context import context
from venom.support.asynchronous import runSync
from app.Http.Controllers.ReportController import ReportController, SummaryController
from app.Http.Middleware.Stamps import AsyncStamp, AsyncWithParameters, LogsIn, Remembers, SyncStamp


class Order:
    def __init__(this, number):
        this.number = number

    @classmethod
    def resolveRouteBinding(cls, value, field=None):
        return None if value == '404' else cls(int(value))


def sync(request: ctx.Request):
    return {'thread': threading.current_thread().name}


async def closure(request: ctx.Request):
    return {'loop': threading.current_thread().name}


async def trail(request: ctx.Request):
    return {'trail': context().get('trail'), 'role': context().get('role')}


def syncTrail(request: ctx.Request):
    return {'trail': context().get('trail'), 'thread': threading.current_thread().name}


async def showOrder(order: Order, request: ctx.Request, page: int = 1):
    return {'order': order.number, 'page': page}


async def validated(request: ctx.Request):
    data = await request.validate({'title': 'required|min:3'})
    return {'saved': data}


async def validatedOnAThread(request: ctx.Request):
    data = await request.validate({'title': 'required|min:3'})
    return {'saved': data, 'thread': threading.current_thread().name}


async def aborts(request: ctx.Request):
    abort(403, 'Not yours')


async def fails(request: ctx.Request):
    raise LookupError('broken on purpose')


async def whoAmI(request: ctx.Request):
    return {'id': await auth().id(), 'check': await auth().check()}


def readContext():
    return context().get('marker')


async def contextOnThread(request: ctx.Request):
    context().set('marker', 'seen on the thread')
    return {'marker': await runSync(readContext), 'thread': threading.current_thread().name}


async def stream(request: ctx.Request):
    yield 'first,'
    await asyncio.sleep(0)
    yield 'second,'
    yield 'by ' + str(await auth().id())


async def blocks(request: ctx.Request):
    import time
    time.sleep(0.08)
    return 'done'


async def awaitsPolitely(request: ctx.Request):
    await asyncio.sleep(0.08)
    return 'done'


Route.get('/sync', sync)
Route.get('/closure', closure)
Route.get('/reports', [ReportController, 'index'])
Route.get('/legacy', [ReportController, 'legacy'])
Route.get('/summary', SummaryController)
Route.get('/async-around-sync', syncTrail).middleware(AsyncStamp)
Route.get('/sync-around-async', trail).middleware(SyncStamp)
Route.get('/mixed', trail).middleware(SyncStamp, AsyncStamp, 'app.Http.Middleware.Stamps.AsyncWithParameters:editor')
Route.get('/mixed-sync', syncTrail).middleware(AsyncStamp, SyncStamp, 'app.Http.Middleware.Stamps.AsyncWithParameters:editor')
Route.get('/orders/{order}', showOrder)
Route.post('/validated', validated)
Route.post('/validated-async', validatedOnAThread)
Route.get('/aborts', aborts)
Route.get('/fails', fails)
Route.get('/me', whoAmI).middleware(LogsIn)
Route.get('/context', contextOnThread)
Route.get('/stream', stream).middleware(LogsIn)
Route.get('/blocks', blocks)
Route.get('/awaits', awaitsPolitely)
Route.get('/terminates', closure).middleware(Remembers)
"""


def asyncApp(project, extraRoutes: str = "", config: str | None = None) -> Application:
    (project / "app/Http/Middleware").mkdir(parents=True, exist_ok=True)
    (project / "app/Http/Middleware/__init__.py").write_text("", encoding="utf-8")
    (project / "app/Http/Middleware/Stamps.py").write_text(MIDDLEWARE, encoding="utf-8")
    (project / "app/Http/Controllers/ReportController.py").write_text(CONTROLLER, encoding="utf-8")
    (project / "routes/web.py").write_text(ROUTES + extraRoutes, encoding="utf-8")
    if config is not None:
        (project / "config/async.py").write_text(config, encoding="utf-8")
    return Application(project)


def clientFor(project, **options) -> TestClient:
    return TestClient(asyncApp(project, **options).asgi(), raise_server_exceptions=False)


def onTheLoop(threadName: str) -> bool:
    """The test client runs the app on an event loop in a thread named asyncio-portal-...;
    sync code goes to anyio's worker threads."""
    return threadName.startswith("asyncio-portal")


def test_sync_routes_still_run_on_a_worker_thread(project):
    client = clientFor(project)
    assert onTheLoop(client.get("/closure").json()["loop"])
    assert not onTheLoop(client.get("/sync").json()["thread"])
    legacy = client.get("/legacy").json()
    assert legacy["async"] is False and not onTheLoop(legacy["thread"])


def test_an_async_controller_method_is_awaited_on_the_event_loop(project):
    response = clientFor(project).get("/reports?name=june")
    assert response.status_code == 200
    assert response.json()["async"] is True and response.json()["name"] == "june"
    assert onTheLoop(response.json()["thread"])


def test_an_async_invokable_controller(project):
    response = clientFor(project).get("/summary?year=2026")
    assert response.status_code == 200 and response.text == "summary for 2026"


def test_async_middleware_around_a_sync_action(project):
    response = clientFor(project).get("/async-around-sync")
    assert response.json()["trail"] == ["async in"]
    assert not onTheLoop(response.json()["thread"])
    assert onTheLoop(response.headers["x-async"])


def test_sync_middleware_around_an_async_action(project):
    response = clientFor(project).get("/sync-around-async")
    assert response.json() == {"trail": ["sync in"], "role": None}
    assert not onTheLoop(response.headers["x-sync"])


def test_a_mixed_chain_runs_in_order_with_parameters(project):
    client = clientFor(project)
    response = client.get("/mixed")
    assert response.json() == {"trail": ["sync in", "async in"], "role": "editor"}
    assert onTheLoop(response.headers["x-async"]) and not onTheLoop(response.headers["x-sync"])
    response = client.get("/mixed-sync")
    assert response.json()["trail"] == ["async in", "sync in"]
    assert not onTheLoop(response.json()["thread"])


def test_dependency_injection_and_route_model_binding(project):
    client = clientFor(project)
    assert client.get("/orders/7").json() == {"order": 7, "page": 1}
    assert client.get("/orders/404").status_code == 404


def test_validate_async_checks_on_a_worker_thread_with_the_same_errors(project):
    client = clientFor(project)
    response = client.post("/validated-async", json={"title": "x"})
    assert response.status_code == 422
    assert "title" in response.json()["errors"]
    saved = client.post("/validated-async", json={"title": "long enough"}).json()
    assert saved["saved"] == {"title": "long enough"}
    redirected = client.post("/validated-async", data={"title": "x"}, headers={"referer": "http://testserver/form"},
                             follow_redirects=False)
    assert redirected.status_code == 302


def test_a_validation_error_is_a_422_or_a_redirect(project):
    client = clientFor(project)
    response = client.post("/validated", json={"title": "x"})
    assert response.status_code == 422
    assert "title" in response.json()["errors"]
    assert client.post("/validated", json={"title": "long enough"}).json() == {"saved": {"title": "long enough"}}
    redirected = client.post("/validated", data={"title": "x"}, headers={"referer": "http://testserver/form"},
                             follow_redirects=False)
    assert redirected.status_code == 302


def test_abort_gives_its_status(project):
    response = clientFor(project).get("/aborts")
    assert response.status_code == 403


def test_exceptions_go_through_render_and_respond_callbacks(project):
    from starlette.responses import PlainTextResponse

    app = asyncApp(project)
    app.withExceptions(lambda exceptions: exceptions.render(
        lambda error: PlainTextResponse("rendered " + str(error), status_code=409) if isinstance(error, LookupError) else None))
    seen = []
    app.withExceptions(lambda exceptions: exceptions.respond(lambda response: (seen.append(response.status_code), response)[1]))
    client = TestClient(app.asgi(), raise_server_exceptions=False)
    response = client.get("/fails")
    assert response.status_code == 409 and response.text == "rendered broken on purpose"
    assert seen == [409]


def test_an_unhandled_exception_is_a_500(project):
    response = clientFor(project).get("/fails")
    assert response.status_code == 500


def test_the_user_a_sync_middleware_logs_in_is_visible_to_the_async_action(project):
    assert clientFor(project).get("/me").json() == {"id": 42, "check": True}


def test_context_is_visible_inside_run_sync(project):
    response = clientFor(project).get("/context").json()
    assert response["marker"] == "seen on the thread" and onTheLoop(response["thread"])


def test_an_async_generator_streams_with_the_request_context(project):
    response = clientFor(project).get("/stream")
    assert response.status_code == 200
    assert response.text == "first,second,by 42"
    assert response.headers["content-type"].startswith("text/html")


def test_response_stream_and_event_stream(project):
    extra = """
from venom import response


async def prices():
    yield {'price': 1}
    yield 'two'


def rows():
    yield 'a,'
    yield 'b'


@Route.get('/events')
async def events():
    return response().eventStream(prices())


@Route.get('/rows')
def syncRows():
    return response().stream(rows(), headers={'x-kind': 'csv'}, mediaType='text/csv')


@Route.get('/plain-generator')
def plainGenerator():
    return rows()
"""
    client = clientFor(project, extraRoutes=extra)
    events = client.get("/events")
    assert events.headers["content-type"].startswith("text/event-stream")
    assert events.text == ('event: update\ndata: {"price": 1}\n\n'
                           "event: update\ndata: two\n\n"
                           "event: update\ndata: </stream>\n\n")
    rowsResponse = client.get("/rows")
    assert rowsResponse.text == "a,b" and rowsResponse.headers["x-kind"] == "csv"
    assert rowsResponse.headers["content-type"].startswith("text/csv")
    # A sync generator returned on its own is not streamed: that behaviour is unchanged
    assert client.get("/plain-generator").text.startswith("<generator object")


def test_async_terminate_runs_after_the_response(project, monkeypatch):
    monkeypatch.chdir(project)
    response = clientFor(project).get("/terminates")
    assert response.status_code == 200
    assert (project / "terminated.log").read_text(encoding="utf-8") == "async terminate 200\n"


def test_the_blocking_warning_names_the_route_and_action(project):
    from venom.log import Log

    config = "config = {'enabled': True, 'warnBlockingMs': 50}\n"
    client = clientFor(project, config=config)
    fake = Log.fake()
    try:
        assert client.get("/awaits").text == "done"
        fake.assertNotLogged("warning", "held the event loop")
        assert client.get("/blocks").text == "done"
        fake.assertLogged("warning", "Route GET /blocks (blocks) held the event loop")
    finally:
        Log.restore()


def test_the_blocking_warning_is_off_by_default(project):
    from venom.log import Log

    client = clientFor(project)
    fake = Log.fake()
    try:
        assert client.get("/blocks").text == "done"
        fake.assertNotLogged("warning", "held the event loop")
    finally:
        Log.restore()


def test_the_thread_pool_size_comes_from_config(project):
    extra = """

@Route.get('/limit')
async def limit():
    import anyio.to_thread
    return {'threads': anyio.to_thread.current_default_thread_limiter().total_tokens}
"""
    client = clientFor(project, extraRoutes=extra, config="config = {'enabled': True, 'threads': 7}\n")
    assert client.get("/limit").json() == {"threads": 7}


def test_the_thread_pool_is_left_alone_without_config(project):
    extra = """

@Route.get('/limit')
async def limit():
    import anyio.to_thread
    return {'threads': anyio.to_thread.current_default_thread_limiter().total_tokens}
"""
    assert clientFor(project, extraRoutes=extra).get("/limit").json() == {"threads": 40}


def test_web_routes_with_sessions_and_csrf_work_async(project):
    extra = """
from venom import session


@Route.get('/counter')
async def counter():
    session().put('count', (session().get('count') or 0) + 1)
    return {'count': session().get('count')}
"""
    project.joinpath("config/session.py").write_text("config = {'driver': 'file'}\n", encoding="utf-8")
    client = clientFor(project, extraRoutes=extra)
    assert client.get("/counter").json() == {"count": 1}
    assert client.get("/counter").json() == {"count": 2}


def test_a_precognitive_request_to_an_async_action_does_not_run_it(project):
    extra = """

@Route.post('/precognitive').middleware('precognitive')
async def precognitive(request: ctx.Request):
    await request.validate({'name': 'required'})
    open('ran.log', 'a').write('ran')
    return 'stored'
"""
    client = clientFor(project, extraRoutes=extra)
    passed = client.post("/precognitive", json={"name": "Ada"}, headers={"Precognition": "true"})
    assert passed.status_code == 204 and passed.headers["Precognition-Success"] == "true"
    failed = client.post("/precognitive", json={}, headers={"Precognition": "true"})
    assert failed.status_code == 422
    assert not (project / "ran.log").exists()


def test_maintenance_mode_covers_async_routes(project):
    app = asyncApp(project)
    app.maintenanceMode().activate({"status": 503})
    response = TestClient(app.asgi(), raise_server_exceptions=False).get("/closure")
    assert response.status_code == 503
