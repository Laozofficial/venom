"""The TestCase helpers: JSON, view, cookie, session, redirect and download assertions, request
builders, auth assertions, artisan expectations, mocking, time travel, database assertions and
Exceptions.fake. Each case runs through unittest, as a generated tests/Feature file would."""

import sys
import unittest

ROUTES = """
from starlette.responses import JSONResponse, Response
from venom import Route, redirect, session, view
from venom.support.helpers import report
from app import Billing


def flavour():
    reply = JSONResponse({'ok': True})
    reply.set_cookie('flavour', 'mint', max_age=600)
    return reply


Route.get('/home', lambda: view('welcome', {'message': 'Hi', 'user': {'name': 'Ada'}})).name('home')
Route.get('/go-home', lambda: redirect().route('home'))
Route.get('/api/users', lambda: {'data': [{'id': 1, 'name': 'Ada', 'tags': ['a']}, {'id': 2, 'name': 'Linus', 'tags': []}],
                                 'meta': {'total': 2}})
Route.get('/flavour', flavour)
Route.get('/remember', lambda: (session().put('seen', 'yes'), {'ok': True})[1])
Route.get('/whoami', lambda request: {'agent': request.header('x-agent'), 'from': request.header('referer'),
                                       'cookie': request.cookie('pref'), 'step': session('step')})
Route.get('/report', lambda: Response('a,b', headers={'content-disposition': 'attachment; filename="report.csv"'}))
Route.get('/charge', lambda: {'charged': Billing.charge(500)})
Route.get('/explode', lambda: 1 / 0)
Route.get('/reported', lambda: (report(ValueError('soft')), 'ok')[1])
"""

GATEWAY = """
class Gateway:
    def charge(this, amount):
        return f'real:{amount}'

    def refund(this, amount):
        return f'refund:{amount}'
"""

BILLING = """
from app.Gateway import Gateway


def charge(amount):
    return Gateway().charge(amount)
"""

CONSOLE = """
from venom import Artisan

@Artisan.command('greet')
def greet(command):
    name = command.ask('What is your name?')
    if command.confirm('Shout?'):
        name = name.upper()
    command.line(f'Hello {name}')
    return 0
"""

MIGRATION = """
from venomorm import Migration
from venomorm.schema import id, string, timestamps, softDeletes


class CreatePostsTable(Migration):
    create = 'posts'
    columns = [id(), string('title'), timestamps(), softDeletes()]
"""

SEEDER = """
from venomorm import DB, Seeder


class PostSeeder(Seeder):
    def run(this):
        DB.table('posts').insert({'title': 'seeded'})
"""


def write(project, relativePath, content):
    path = project / relativePath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def runCase(case):
    result = unittest.TextTestRunner(stream=open("nul" if sys.platform == "win32" else "/dev/null", "w")).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(case))
    assert result.wasSuccessful(), result.errors + result.failures


def prepare(project, monkeypatch):
    write(project, "app/__init__.py", "")
    write(project, "app/Gateway.py", GATEWAY)
    write(project, "app/Billing.py", BILLING)
    write(project, "routes/web.py", ROUTES)
    write(project, "routes/console.py", CONSOLE)
    monkeypatch.chdir(project)
    monkeypatch.syspath_prepend(str(project))
    for name in [module for module in sys.modules if module in ("app", "database") or module.startswith(("app.", "database."))]:
        monkeypatch.delitem(sys.modules, name)


def test_response_assertions_and_request_builders(project, monkeypatch):
    prepare(project, monkeypatch)
    from venom.testing import TestCase

    class ResponsesTest(TestCase):
        def test_json(this):
            response = this.getJson("/api/users")
            response.assertSuccessful().assertJsonCount(2, "data").assertJsonFragment({"name": "Linus"})
            response.assertJsonMissing({"name": "Grace"}).assertJsonMissingPath("meta.page")
            response.assertJsonStructure({"data": {"*": ["id", "name", "tags"]}, "meta": ["total"]})
            this.getJson("/flavour").assertExactJson({"ok": True})
            with this.assertRaises(AssertionError):
                response.assertJsonFragment({"name": "Grace"})

        def test_views_redirects_downloads_and_cookies(this):
            this.get("/home").assertViewIs("welcome").assertViewHas("message", "Hi").assertViewHas("user.name", "Ada") \
                .assertViewHasAll({"message": "Hi"}).assertViewMissing("secret")
            this.get("/go-home").assertRedirectToRoute("home")
            this.get("/report").assertDownload("report.csv")
            this.get("/flavour").assertCookie("flavour", "mint").assertCookieMissing("other")
            this.get("/remember").assertSessionHas("seen", "yes").assertSessionMissing("other")

        def test_request_builders(this):
            data = this.withHeaders({"x-agent": "suite"}).withCookie("pref", "dark").withSession({"step": 2}) \
                .from_("/previous").getJson("/whoami").json()
            assert data == {"agent": "suite", "from": "/previous", "cookie": "dark", "step": 2}

    runCase(ResponsesTest)


def test_auth_artisan_mocks_time_and_exceptions(project, monkeypatch):
    prepare(project, monkeypatch)
    from venom.testing import Exceptions, TestCase
    from venom_auth.authenticatable import Authenticatable

    class Member(Authenticatable):
        def __init__(this, id):
            this.id = id

    clocks = []

    class HelpersTest(TestCase):
        def test_auth(this):
            this.assertGuest()
            this.actingAs(Member(7)).assertAuthenticated().assertAuthenticatedAs(Member(7))
            with this.assertRaises(AssertionError):
                this.assertAuthenticatedAs(Member(8))

        def test_switching_users_after_a_request(this):
            # A response sets the session cookie again. Signing in as someone else afterwards,
            # or adding to the session, must keep working with one session cookie
            this.actingAs(Member(7))
            this.get("/remember").assertSessionHas("seen", "yes")
            this.actingAs(Member(8)).assertAuthenticatedAs(Member(8))
            this.get("/remember").assertSessionHas("seen", "yes")
            this.withSession({"step": 3}).actingAs(Member(9)).assertAuthenticatedAs(Member(9))
            this.get("/remember").assertSessionHas("step", 3)
            names = [cookie.name for cookie in this.client.cookies.jar]
            assert names.count(this.app.sessions.cookieName) == 1

        def test_artisan(this):
            this.artisan("greet").expectsQuestion("What is your name?", "ada").expectsConfirmation("Shout?", "yes") \
                .expectsOutput("Hello ADA").doesntExpectOutput("Hello ada").assertExitCode(0)
            output = this.artisan("greet").expectsQuestion("What is your name?", "Bo") \
                .expectsQuestion("Shout?", False).output()
            assert "Hello Bo" in output
            this.artisan("no-such-command").assertFailed()

        def test_mocks(this):
            from app.Gateway import Gateway

            this.mock(Gateway, lambda mock: setattr(mock.charge, "return_value", "mocked"))
            this.getJson("/charge").assertJson({"charged": "mocked"})

        def test_partial_mock_and_spy(this):
            partial = this.partialMock("app.Gateway.Gateway")
            partial.charge.return_value = "partial"
            assert partial.refund(3) == "refund:3"
            this.getJson("/charge").assertJson({"charged": "partial"})
            partial.charge.assert_called_once_with(500)

        def test_time(this):
            from venom.support.carbon import Carbon

            this.travelTo(Carbon.parse("2026-01-01 10:00:00"))
            this.travel(5).minutes()
            clocks.append(Carbon.now().format("H:i"))
            clocks.append(this.travelTo(Carbon.parse("2030-06-01"), lambda now: now.year))
            this.travel(-1).days()
            clocks.append(Carbon.now().format("Y-m-d"))
            frozen = this.freezeTime(lambda: Carbon.now())
            assert frozen is not None

        def test_exceptions_fake(this):
            Exceptions.fake()
            this.get("/reported").assertOk()
            Exceptions.assertReported(ValueError)
            Exceptions.assertReported(lambda error: str(error) == "soft")
            Exceptions.assertNotReported(KeyError)
            this.get("/explode").assertStatus(500)
            Exceptions.assertReported(ZeroDivisionError)
            Exceptions.assertReportedCount(2)

    runCase(HelpersTest)
    assert clocks == ["10:05", 2030, "2025-12-31"]


def test_database_assertions_seed_and_transactions(project, monkeypatch):
    prepare(project, monkeypatch)
    write(project, "database/__init__.py", "")
    write(project, "database/migrations/2026_01_01_000000_create_posts_table.py", MIGRATION)
    write(project, "database/seeders/__init__.py", "")
    write(project, "database/seeders/PostSeeder.py", SEEDER)
    monkeypatch.delenv("DB_CONNECTION", raising=False)
    monkeypatch.delenv("DB_DATABASE", raising=False)
    from venom.testing import DatabaseMigrations, TestCase
    from venomorm import DB

    class PostsTest(TestCase, DatabaseMigrations):
        def test_assertions(this):
            this.assertDatabaseEmpty("posts")
            this.seed("PostSeeder")
            this.assertDatabaseHas("posts", {"title": "seeded"}).assertDatabaseCount("posts", 1)
            this.assertDatabaseMissing("posts", {"title": "draft"})
            this.assertNotSoftDeleted("posts", {"title": "seeded"})
            DB.table("posts").where("title", "seeded").update({"deleted_at": "2026-01-01 00:00:00"})
            this.assertSoftDeleted("posts", {"title": "seeded"})
            with this.assertRaises(AssertionError):
                this.assertDatabaseHas("posts", {"title": "draft"})
            with this.assertRaises(ValueError):
                this.assertDatabaseHas("posts; drop table posts", {"title": "x"})

    runCase(PostsTest)


def test_the_exported_exceptions_class_also_fakes():
    from venom import Exceptions
    from venom.support.helpers import report

    Exceptions.fake()
    try:
        report(KeyError("missing"))
        Exceptions.assertReported(KeyError)
        Exceptions.assertReportedCount(1)
    finally:
        Exceptions.restore()
