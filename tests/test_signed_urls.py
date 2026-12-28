"""Signed URLs (URL.signedRoute, temporarySignedRoute, the `signed` middleware), URL.defaults and url()."""

from urllib.parse import parse_qs, urlparse

from starlette.testclient import TestClient

from venom import URL, url
from venom.foundation.application import Application
from venom.routing import Route
from venom.support.helpers import route


def write(project, relativePath, content):
    path = project / relativePath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


ROUTES = """
from venom import Route, URL


def make():
    return {
        'signed': URL.signedRoute('unsubscribe', {'user': 5}),
        'temporary': URL.temporarySignedRoute('unsubscribe', 60, {'user': 5}),
        'expired': URL.temporarySignedRoute('unsubscribe', -10, {'user': 5}),
        'relative': URL.signedRoute('relative', {'user': 5}, absolute=False),
        'check': URL.hasValidSignature(),
    }


def checkInAction(request):
    return {'valid': request.hasValidSignature()}


Route.get('/make', make)
Route.get('/unsubscribe/{user}', lambda user: f'bye {user}').name('unsubscribe').middleware('signed')
Route.get('/relative/{user}', lambda user: f'relative {user}').name('relative').middleware('signed:relative')
Route.get('/check', checkInAction).name('check')
"""


def test_signed_and_temporary_urls_pass_the_signed_middleware(project):
    write(project, "routes/web.py", ROUTES)
    http = TestClient(Application(project).asgi())
    made = http.get("/make").json()
    assert made["check"] is False

    signed = made["signed"]
    assert signed.startswith("http://testserver/unsubscribe/5?signature=")
    assert http.get(signed).text == "bye 5"
    tampered = signed.replace("/unsubscribe/5", "/unsubscribe/6")
    assert http.get(tampered).status_code == 403
    assert http.get("/unsubscribe/5").status_code == 403

    temporary = made["temporary"]
    query = parse_qs(urlparse(temporary).query)
    assert "expires" in query and "signature" in query
    assert http.get(temporary).text == "bye 5"
    assert http.get(made["expired"]).status_code == 403

    relative = made["relative"]
    assert relative.startswith("/relative/5?signature=")
    assert http.get(relative).text == "relative 5"
    assert http.get(made["signed"].replace("unsubscribe", "relative")).status_code == 403


def test_request_and_facade_validate_signatures(project):
    write(project, "routes/web.py", ROUTES)
    application = Application(project)
    http = TestClient(application.asgi())
    signedCheck = URL.signedRoute("check", absolute=False)
    assert http.get(signedCheck).json() == {"valid": False}
    absolute = URL.signedRoute("check")
    assert absolute.startswith("http://localhost/check?signature=")
    localhost = TestClient(application.asgi(), base_url="http://localhost")
    assert localhost.get(absolute).json() == {"valid": True}
    assert localhost.get(absolute + "&extra=1").json() == {"valid": False}


def test_signed_middleware_can_ignore_query_parameters(project):
    write(project, "routes/web.py", ROUTES)
    application = Application.configure(project).withMiddleware(
        lambda middleware: middleware.validateSignatures(exclude=["utm_source"])).create()
    http = TestClient(application.asgi())
    signed = http.get("/make").json()["signed"]
    assert http.get(signed + "&utm_source=mail").text == "bye 5"
    assert http.get(signed + "&other=1").status_code == 403


def test_reserved_parameters_are_refused():
    Route.router.reset()
    Route.get("/a/{id}", lambda id: id).name("a")
    import pytest

    with pytest.raises(ValueError, match="reserved"):
        URL.signedRoute("a", {"id": 1, "signature": "x"})


def test_url_defaults_and_the_url_helper(project):
    Application(project).boot()
    Route.router.reset()
    Route.get("/{locale}/docs", lambda locale: locale).name("docs")
    URL.defaults({"locale": "en"})
    assert route("docs") == "http://localhost/en/docs" and route("docs", None, False) == "/en/docs"
    assert route("docs", {"locale": "fr"}, absolute=False) == "/fr/docs"
    assert url(route("docs")) == route("docs")  # already a whole URL
    base = url()
    assert isinstance(base, str) and base == "http://localhost"
    assert url().previous("/home") == "http://localhost/home"
    assert url().to("posts") == "http://localhost/posts"
    assert url("posts") == "http://localhost/posts"
