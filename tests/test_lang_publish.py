"""lang:publish and the framework's own language lines: auth, pagination, passwords, validation."""

import io

import pytest
from starlette.testclient import TestClient
from venom_console import Application as ConsoleApplication
from venom_console.output import Output
from venom_validator import Validator
from venom_validator.messages import MESSAGES

from venom import validation
from venom.console.commands.publish import LangPublishCommand
from venom.foundation.application import Application
from venom.translation import Lang, __

FILES = ["auth.py", "pagination.py", "passwords.py", "validation.py"]


@pytest.fixture(autouse=True)
def cleanValidatorMessages(monkeypatch):
    monkeypatch.setattr(Validator, "_messageOverrides", {})
    monkeypatch.setattr(validation, "_translatedRules", set())


def write(project, relativePath, content):
    path = project / relativePath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def publish(*options):
    stdout = io.StringIO()
    console = ConsoleApplication("Test", "0", Output(stdout, io.StringIO(), color=False))
    console._discovered = True
    console.add(LangPublishCommand)
    return console.run(["lang:publish", *options]), stdout.getvalue()


def test_the_framework_lines_are_there_before_anything_is_published(project):
    Application(project).boot()

    assert __("auth.failed") == "These credentials do not match our records."
    assert __("auth.throttle", {"seconds": 30}) == "Too many login attempts. Please try again in 30 seconds."
    assert __("passwords.sent") == "We have emailed your password reset link."
    assert __("pagination.next") == "Next &raquo;"
    assert __("validation.required") == MESSAGES["required"]
    assert __("validation.min.string") == MESSAGES["min"]["string"]
    assert not (project / "lang").exists()


def test_lang_publish_writes_every_file_and_keeps_edits(project):
    code, out = publish()
    assert code == 0 and "Language files published successfully." in out
    assert sorted(file.name for file in (project / "lang/en").iterdir()) == FILES

    published = {}
    exec((project / "lang/en/validation.py").read_text(encoding="utf-8"), published)
    assert published["translations"] == MESSAGES

    write(project, "lang/en/auth.py", "translations = {'failed': 'Wrong email or password.'}\n")
    assert publish()[0] == 0
    assert "Wrong email or password." in (project / "lang/en/auth.py").read_text(encoding="utf-8")
    assert publish("--force")[0] == 0
    assert "These credentials do not match our records." in (project / "lang/en/auth.py").read_text(encoding="utf-8")


def test_existing_republishes_only_what_was_published_before(project):
    write(project, "lang/en/passwords.py", "translations = {'sent': 'Check your inbox.'}\n")

    assert publish("--existing")[0] == 0
    assert [file.name for file in (project / "lang/en").iterdir()] == ["passwords.py"]
    assert "We have emailed your password reset link." in (project / "lang/en/passwords.py").read_text(encoding="utf-8")


def test_a_project_that_keeps_resources_lang_is_published_there(project):
    (project / "resources/lang").mkdir(parents=True)

    assert publish()[0] == 0
    assert (project / "resources/lang/en/auth.py").exists() and not (project / "lang").exists()


def test_published_lines_win_and_the_rest_fall_back_to_the_framework(project):
    write(project, "lang/en/auth.py", "translations = {'failed': 'Wrong email or password.', 'locked': 'Account locked.'}\n")
    write(project, "lang/fr/auth.py", "translations = {'failed': 'Identifiants incorrects.'}\n")
    app = Application(project).boot()

    assert __("auth.failed") == "Wrong email or password."
    assert __("auth.locked") == "Account locked."
    assert __("auth.password") == "The provided password is incorrect."
    app.setLocale("fr")
    assert __("auth.failed") == "Identifiants incorrects."
    assert __("auth.password") == "The provided password is incorrect."


def test_the_validator_speaks_the_published_validation_file(project):
    write(project, "lang/en/validation.py",
          "translations = {'required': 'Please fill in :attribute.', 'min': {'string': ':attribute is too short.'}}\n")
    write(project, "lang/fr/validation.py", "translations = {'required': 'Le champ :attribute est obligatoire.'}\n")
    write(project, "routes/api.py", """
from venom import Lang, Route

def store(request):
    if request.query('lang'):
        Lang.setLocale(request.query('lang'))
    return request.validate({'name': 'required', 'title': 'required|min:5', 'age': 'numeric|min:18', 'email': 'email'})

Route.post('/people', store)
""")
    http = TestClient(Application(project).asgi(), raise_server_exceptions=False)

    errors = http.post("/api/people", json={"title": "Hey", "age": 9, "email": "nope"}).json()["errors"]
    assert errors == {"name": ["Please fill in name."], "title": ["title is too short."],
                      "age": [MESSAGES["min"]["numeric"].replace(":attribute", "age").replace(":min", "18")],
                      "email": ["The email field must be a valid email address."]}

    french = http.post("/api/people?lang=fr", json={"title": "Hey"}).json()["errors"]
    assert french == {"name": ["Le champ name est obligatoire."], "title": ["title is too short."]}

    # A locale with no validation file of its own gets the fallback locale's lines back
    german = http.post("/api/people?lang=de", json={"title": "Hello"}).json()["errors"]
    assert german == {"name": ["Please fill in name."]}


def test_translated_rules_return_to_the_built_in_line(project):
    write(project, "lang/fr/validation.py", "translations = {'required': 'Obligatoire.', 'attributes': {'name': 'nom'}}\n")
    app = Application(project).boot()
    assert Validator({}, {"name": "required"}).errors().first("name") == "The name field is required."

    app.setLocale("fr")
    assert Validator({}, {"name": "required"}).errors().first("name") == "Obligatoire."
    assert "attributes" not in Validator._messageOverrides
    Lang.setLocale("en")
    assert Validator({}, {"name": "required"}).errors().first("name") == "The name field is required."


def test_the_auth_controllers_read_their_messages_from_the_language_files(project, console):
    app, _stdout, stderr = console
    assert app.run(["make:auth"]) == 0, stderr.getvalue()

    login = (project / "app/Http/Controllers/Auth/LoginController.py").read_text(encoding="utf-8")
    assert "withErrors({'email': __('auth.failed')})" in login
    forgot = (project / "app/Http/Controllers/Auth/ForgotPasswordController.py").read_text(encoding="utf-8")
    assert "with_('status', __(status))" in forgot and "Password.message" not in forgot
    reset = (project / "app/Http/Controllers/Auth/ResetPasswordController.py").read_text(encoding="utf-8")
    assert "withErrors({'email': __(status)})" in reset
