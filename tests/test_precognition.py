"""Precognition: a `Precognition: true` request is validated and answered without running the action."""

from starlette.testclient import TestClient

from venom.foundation.application import Application

PRECOGNITION = {"Precognition": "true"}

STORE_USER_REQUEST = """
from venom import FormRequest, public


class StoreUserRequest(FormRequest):
    @public
    def authorize(this):
        return this.header('x-role') != 'guest'

    @public
    def rules(this):
        return {'name': 'required|string|min:3', 'email': 'required|email', 'tags.*.label': 'required'}

    @public
    def passedValidation(this):
        open('passed.log', 'a').write('passed\\n')
"""

ROUTES = """
from venom import Route, ctx
from app.Http.Requests.StoreUserRequest import StoreUserRequest

def record(line):
    open('actions.log', 'a').write(line + '\\n')

def storeWithFormRequest(request: StoreUserRequest):
    record('form request action')
    return {'saved': request.validated()}

def storeInline(request: ctx.Request):
    data = request.validate({'name': 'required|min:3', 'email': 'required|email'})
    record('inline action')
    return {'saved': data}

def storeWithBag(request: ctx.Request):
    request.validateWithBag('profile', {'name': 'required'})
    record('bag action')
    return 'saved'

def storeWithoutValidation(request: ctx.Request):
    record('unvalidated action')
    return {'precognitive': request.isPrecognitive()}

def report(request: ctx.Request):
    return {'precognitive': request.isPrecognitive(), 'attempting': request.isAttemptingPrecognition()}

with Route.middleware('precognitive').group():
    Route.post('/users', storeWithFormRequest)
    Route.post('/inline', storeInline)
    Route.post('/bag', storeWithBag)
    Route.post('/plain', storeWithoutValidation)
    Route.view('/page', 'welcome', {'appName': 'Venom', 'message': 'hi'})
    Route.get('/report', report)

Route.post('/unguarded', storeInline)
Route.get('/unguarded-report', report)
"""


def write(project, relativePath, content):
    path = project / relativePath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def run(console, *argv):
    app, stdout, stderr = console
    code = app.run(list(argv))
    return code, stdout.getvalue(), stderr.getvalue()


def scaffold(project):
    write(project, "app/Http/Requests/__init__.py", "")
    write(project, "app/Http/Requests/StoreUserRequest.py", STORE_USER_REQUEST)
    write(project, "routes/web.py", ROUTES)


def client(project, monkeypatch):
    scaffold(project)
    monkeypatch.chdir(project)
    return TestClient(Application(project).asgi(), raise_server_exceptions=False)


def actions(project):
    log = project / "actions.log"
    return log.read_text(encoding="utf-8").split("\n")[:-1] if log.exists() else []


def test_a_form_request_is_validated_and_the_action_is_not_run(project, monkeypatch):
    http = client(project, monkeypatch)

    passed = http.post("/users", data={"name": "Ada Lovelace", "email": "ada@example.com"}, headers=PRECOGNITION)
    assert passed.status_code == 204 and passed.content == b""
    assert passed.headers["Precognition"] == "true" and passed.headers["Precognition-Success"] == "true"
    assert passed.headers["Vary"] == "Precognition"

    failed = http.post("/users", data={"name": "Al", "email": "nope"}, headers=PRECOGNITION)
    assert failed.status_code == 422 and failed.headers["content-type"].startswith("application/json")
    assert failed.json()["errors"] == {"name": ["The name field must be at least 3 characters."],
                                       "email": ["The email field must be a valid email address."]}
    assert failed.headers["Precognition"] == "true" and "Precognition-Success" not in failed.headers
    assert failed.headers["Vary"] == "Precognition"
    assert actions(project) == []

    forbidden = http.post("/users", data={"name": "Ada Lovelace"}, headers={**PRECOGNITION, "X-Role": "guest"})
    assert forbidden.status_code == 403

    saved = http.post("/users", data={"name": "Ada Lovelace", "email": "ada@example.com"},
                      headers={"Accept": "application/json"})
    assert saved.status_code == 200 and saved.json()["saved"]["name"] == "Ada Lovelace"
    assert "Precognition" not in saved.headers and saved.headers["Vary"] == "Precognition"
    assert actions(project) == ["form request action"]


def test_validate_only_checks_the_named_fields(project, monkeypatch):
    http = client(project, monkeypatch)

    onlyName = {**PRECOGNITION, "Precognition-Validate-Only": "name"}
    assert http.post("/users", data={"name": "Ada Lovelace", "email": "nope"}, headers=onlyName).status_code == 204
    failed = http.post("/users", data={"name": "Al", "email": "nope"}, headers=onlyName)
    assert failed.status_code == 422 and list(failed.json()["errors"]) == ["name"]

    both = {**PRECOGNITION, "Precognition-Validate-Only": "name, email"}
    assert list(http.post("/users", data={"name": "Al", "email": "nope"}, headers=both).json()["errors"]) == ["name", "email"]

    nested = {**PRECOGNITION, "Precognition-Validate-Only": "tags.0.label"}
    wildcard = http.post("/users", json={"name": "Al", "tags": [{"label": ""}]}, headers=nested)
    assert wildcard.status_code == 422 and list(wildcard.json()["errors"]) == ["tags.0.label"]

    # passedValidation() belongs to a full pass: a partial one stops before it
    assert not (project / "passed.log").exists()
    http.post("/users", data={"name": "Ada Lovelace", "email": "ada@example.com"}, headers=PRECOGNITION)
    assert (project / "passed.log").read_text(encoding="utf-8") == "passed\n"
    assert actions(project) == []


def test_request_validate_ends_the_action_on_a_precognitive_request(project, monkeypatch):
    http = client(project, monkeypatch)

    passed = http.post("/inline", data={"name": "Ada Lovelace", "email": "ada@example.com"}, headers=PRECOGNITION)
    assert passed.status_code == 204 and passed.headers["Precognition-Success"] == "true"
    failed = http.post("/inline", data={"name": "Al", "email": "ada@example.com"}, headers=PRECOGNITION)
    assert failed.status_code == 422 and list(failed.json()["errors"]) == ["name"]
    onlyEmail = {**PRECOGNITION, "Precognition-Validate-Only": "email"}
    assert http.post("/inline", data={"name": "Al", "email": "ada@example.com"}, headers=onlyEmail).status_code == 204

    assert http.post("/bag", data={"name": "Ada"}, headers=PRECOGNITION).status_code == 204
    assert http.post("/bag", data={}, headers=PRECOGNITION).status_code == 422
    assert actions(project) == []

    assert http.post("/inline", data={"name": "Ada Lovelace", "email": "ada@example.com"}).json()["saved"]["name"] == "Ada Lovelace"
    assert actions(project) == ["inline action"]


def test_an_action_that_never_validates_is_not_entered(project, monkeypatch):
    http = client(project, monkeypatch)

    answered = http.post("/plain", headers=PRECOGNITION)
    assert answered.status_code == 204 and answered.headers["Precognition-Success"] == "true"
    page = http.get("/page", headers=PRECOGNITION)
    assert page.status_code == 204 and page.content == b""
    assert actions(project) == []
    assert "<h1>Venom</h1>" in http.get("/page").text


def test_the_header_means_nothing_without_the_middleware(project, monkeypatch):
    http = client(project, monkeypatch)

    assert http.get("/report").json() == {"precognitive": False, "attempting": False}
    assert http.get("/unguarded-report", headers=PRECOGNITION).json() == {"precognitive": False, "attempting": True}
    saved = http.post("/unguarded", data={"name": "Ada Lovelace", "email": "ada@example.com"}, headers=PRECOGNITION)
    assert saved.status_code == 200 and "Vary" not in saved.headers
    assert actions(project) == ["inline action"]


def test_the_vary_header_keeps_what_the_response_already_varies_on():
    from starlette.responses import Response

    from venom.http.precognition import HandlePrecognitiveRequests

    varied = HandlePrecognitiveRequests().appendVaryHeader(Response(headers={"Vary": "Accept"}))
    assert varied.headers["Vary"] == "Accept, Precognition"
    assert HandlePrecognitiveRequests().appendVaryHeader(varied).headers["Vary"] == "Accept, Precognition"


def test_the_test_case_sends_and_asserts_precognition(project):
    scaffold(project)
    write(project, "tests/__init__.py", "")
    write(project, "tests/Feature/__init__.py", "")
    write(project, "tests/Feature/PrecognitionTest.py", """
from venom.testing import TestCase


class PrecognitionTest(TestCase):
    def test_live_validation(this):
        this.withPrecognition().post('/inline', {'name': 'Ada Lovelace', 'email': 'ada@example.com'}).assertSuccessfulPrecognition()
        this.withPrecognition().post('/inline', {'name': 'Al'}).assertUnprocessable().assertJsonValidationErrors(['name', 'email'])
""")
    import os
    import subprocess
    import sys

    completed = subprocess.run([sys.executable, "-m", "pytest", "-q", "tests/Feature/PrecognitionTest.py"], cwd=project,
                               capture_output=True, text=True, env={**os.environ, "VENOM_BASE_PATH": str(project)})
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_install_precognition_publishes_the_browser_helper(project):
    import io

    from venom_console import Application as ConsoleApplication
    from venom_console.output import Output

    from venom.console.commands.precognition import InstallPrecognitionCommand

    stdout = io.StringIO()
    console = ConsoleApplication("Test", "0", Output(stdout, io.StringIO(), color=False))
    console._discovered = True
    console.add(InstallPrecognitionCommand)

    assert console.run(["install:precognition"]) == 0
    script = project / "public/js/precognition.js"
    assert "global.Precognition = " in script.read_text(encoding="utf-8")
    assert not (project / "public/__init__.py").exists()

    script.write_text("// mine", encoding="utf-8")
    assert console.run(["install:precognition"]) == 0 and script.read_text(encoding="utf-8") == "// mine"
    assert console.run(["install:precognition", "--force"]) == 0
    assert "Precognition-Validate-Only" in script.read_text(encoding="utf-8")
