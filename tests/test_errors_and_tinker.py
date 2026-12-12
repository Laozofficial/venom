"""The error page that teaches, its JSON twin, the plain production page, and venom tinker."""

from starlette.testclient import TestClient

from venom.foundation.application import Application
from venom.foundation.errors import Solutions, errorPayload


def run(console, *argv):
    app, stdout, stderr = console
    code = app.run(list(argv))
    return code, stdout.getvalue(), stderr.getvalue()


def write(project, relativePath, content):
    path = project / relativePath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


ROUTES = """
from venom import Route
from venomorm import DB

def missingTable():
    return DB.table('posts').get()

def custom():
    from app.Errors import PaymentDeclined
    raise PaymentDeclined('Card ending 4242 was declined')

def plain():
    raise ValueError('<script>alert(1)</script>')

Route.get('/missing-table', missingTable)
Route.get('/custom', custom)
Route.get('/plain', plain)
"""

ERRORS = """
class PaymentDeclined(Exception):
    title = 'The payment was declined'
    explanation = 'The card issuer refused the charge.'
    solution = 'Ask for another card.'
"""


def useProject(project):
    write(project, "config/database.py", "config = {'default': 'sqlite', 'connections': {'sqlite': {'driver': 'sqlite', 'database': 'database/database.sqlite'}}}\n")
    write(project, "database/__init__.py", "")
    write(project, "routes/web.py", ROUTES)
    write(project, "app/Errors.py", ERRORS)
    return TestClient(Application(project).asgi(), raise_server_exceptions=False)


def test_debug_page_explains_the_error_and_shows_the_users_code(project):
    client = useProject(project)

    page = client.get("/missing-table")
    assert page.status_code == 500 and page.headers["content-type"].startswith("text/html")
    text = page.text
    assert "The table does not exist yet" in text and "venom migrate" in text and "How to fix it:" in text
    assert "routes/web.py" in text and "return DB.table(&#x27;posts&#x27;).get()" in text
    assert "framework frame" in text and "APP_DEBUG is on" in text
    assert "family=Outfit" in text and "font:15px/1.6 Outfit," in text

    custom = client.get("/custom").text
    assert "The payment was declined" in custom and "Ask for another card." in custom

    escaped = client.get("/plain").text
    assert "<script>alert(1)</script>" not in escaped and "&lt;script&gt;alert(1)&lt;/script&gt;" in escaped

    json = client.get("/missing-table", headers={"Accept": "application/json"}).json()
    assert json["exception"] == "venomorm.exceptions.QueryException" and json["solution"]["command"] == "venom migrate"
    assert json["file"] == "routes/web.py" and any(frame["application"] for frame in json["trace"])
    withCookie = client.get("/plain", headers={"Cookie": "secret=1", "Authorization": "Bearer abc"}).text
    assert "secret=1" not in withCookie and "Bearer abc" not in withCookie and "(hidden)" in withCookie


def test_production_shows_a_plain_page(project, monkeypatch):
    write(project, ".env", "APP_NAME=Testbed\nAPP_ENV=production\nAPP_DEBUG=false\nAPP_KEY=base64:dGVzdGtleXRlc3RrZXl0ZXN0a2V5dGVzdGtleTEyMzQ=\n")
    client = useProject(project)
    page = client.get("/missing-table")
    assert page.status_code == 500 and "posts" not in page.text and "Server Error" in page.text
    assert client.get("/missing-table", headers={"Accept": "application/json"}).json() == {"message": "Server Error"}


def test_solutions_can_be_registered_and_payloads_built():
    class Teapot(Exception):
        pass

    Solutions.register(lambda error: isinstance(error, Teapot), "Short and stout.", "Tip it over and pour.", title="A teapot")
    try:
        raise Teapot("I am a teapot")
    except Teapot as error:
        payload = errorPayload(error)
    assert payload["solution"] == {"title": "A teapot", "explanation": "Short and stout.", "fix": "Tip it over and pour.", "command": None, "docs": None}
    assert payload["message"] == "I am a teapot"


MORE_ROUTES = """
from venom import Route, abort, view

def noMember():
    member = None
    return {'name': member.name}

Route.get('/tags', lambda: view('tags', {'tags': ['a', 'b']}))
Route.get('/no-member', noMember)
Route.get('/secret', lambda: 1 / 0)
Route.get('/forbidden', lambda: abort(403))
"""


def useMoreRoutes(project, debug=True):
    if not debug:
        write(project, ".env", "APP_NAME=Testbed\nAPP_ENV=production\nAPP_DEBUG=false\nAPP_KEY=base64:dGVzdGtleXRlc3RrZXl0ZXN0a2V5dGVzdGtleTEyMzQ=\n")
    write(project, "routes/web.py", MORE_ROUTES)
    write(project, "resources/views/tags.fang.html", "<h1>Tags</h1>\n<p>{{ implode(', ', $tags) }}</p>\n")
    return TestClient(Application(project).asgi(), raise_server_exceptions=False)


def test_debug_page_names_the_likely_problem_for_everyday_mistakes(project):
    client = useMoreRoutes(project)

    # A PHP function in a template: the page says what to write, and shows the template's own line
    tags = client.get("/tags").text
    assert "Likely problem" in tags and "implode() is a PHP function" in tags and "&#x27;, &#x27;.join(items)" in tags
    assert "resources/views/tags.fang.html" in tags and "{{ implode(&#x27;, &#x27;, $tags) }}" in tags
    payload = client.get("/tags", headers={"Accept": "application/json"}).json()
    assert payload["solution"]["title"] == "implode() is a PHP function" and payload["file"] == "resources/views/tags.fang.html"

    member = client.get("/no-member").text
    assert "Something that was expected is None" in member and "findOrFail()" in member
    assert "return {&#x27;name&#x27;: member.name}" in member

    # Every frame can be opened, the framework's too, and the error can be copied as Markdown
    assert 'data-frame="0"' in member and "Copy as Markdown" in member and "# AttributeError" in member

    # An error with no advice of its own still gets a place to start
    assert "A number was divided by zero" in client.get("/secret").text


def test_debug_page_hides_secrets_in_the_address(project):
    client = useMoreRoutes(project)
    page = client.get("/no-member?page=2&api_token=abc123&password=hunter2").text
    assert "abc123" not in page and "hunter2" not in page
    assert "api_token=(hidden)" in page and "page=2" in page


def test_production_pages_say_the_status_and_nothing_else(project):
    client = useMoreRoutes(project, debug=False)

    failed = client.get("/secret")
    assert failed.status_code == 500 and '<div class="code">500</div>' in failed.text and "Server Error" in failed.text
    assert "division" not in failed.text and "routes/web.py" not in failed.text and "Likely problem" not in failed.text

    missing = client.get("/nothing-here")
    assert missing.status_code == 404 and '<div class="code">404</div>' in missing.text and "Not Found" in missing.text
    assert "family=Outfit" in missing.text and "font-family:Outfit," in missing.text
    forbidden = client.get("/forbidden")
    assert forbidden.status_code == 403 and '<div class="code">403</div>' in forbidden.text


def test_an_apps_own_error_views_are_used(project):
    write(project, "resources/views/errors/404.fang.html", "<h1>Lost</h1><p>{{ $status }} {{ $title }}</p>\n")
    write(project, "resources/views/errors/500.fang.html", "<h1>Our fault</h1><p>{{ $message }}</p>\n")
    write(project, "resources/views/errors/403.fang.html", "{{ $nothing->here }}\n")
    client = useMoreRoutes(project, debug=False)

    missing = client.get("/nothing-here")
    assert missing.status_code == 404 and "<h1>Lost</h1>" in missing.text and "404 Not Found" in missing.text
    failed = client.get("/secret")
    assert failed.status_code == 500 and "<h1>Our fault</h1>" in failed.text and "Server Error" in failed.text
    # A broken error view falls back to the framework's page: one error never becomes another
    forbidden = client.get("/forbidden")
    assert forbidden.status_code == 403 and '<div class="code">403</div>' in forbidden.text
    # JSON clients are not sent a page
    assert client.get("/nothing-here", headers={"Accept": "application/json"}).json() == {"message": "Not Found"}


def test_the_log_names_the_likely_problem(project):
    client = useMoreRoutes(project, debug=False)
    client.get("/no-member")
    logged = "".join(path.read_text(encoding="utf-8") for path in (project / "storage" / "logs").glob("*.log"))
    assert "NoneType" in logged and "Something that was expected is None" in logged


def test_tinker_runs_code_inside_the_application(project, console):
    write(project, "config/database.py", "config = {'default': 'sqlite', 'connections': {'sqlite': {'driver': 'sqlite', 'database': 'database/database.sqlite'}}}\n")
    write(project, "app/Models/Note.py", "from venomorm import Model\n\nclass Note(Model):\n    table = 'notes'\n    fillable = ['body']\n")
    code, out, err = run(console, "tinker", "--execute=Str.slug('Hello Tinker')")
    assert code == 0, out + err
    assert "'hello-tinker'" in out
    code, out, err = run(console, "tinker", "--execute=print(Note.__name__, config('app.name'))")
    assert code == 0 and "Note Testbed" in out
    code, out, err = run(console, "tinker", "--execute=Note.query().count()")
    assert code == 1 and "QueryException" in out + err and "venom migrate" in out + err
