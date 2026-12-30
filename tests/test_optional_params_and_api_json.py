"""Optional route parameters ({name?}) and API routes that always answer in JSON."""

from starlette.testclient import TestClient

from venom.foundation.application import Application

WEB = """
from venom import Route, abort, route


def greet(name='guest'):
    return {'name': name}


def page(post, page=None):
    return {'post': post, 'page': page}


Route.get('/users/{name?}', greet).name('users.show')
Route.get('/posts/{post}/{page:int?}', page).name('posts.page')
Route.get('/links', lambda: {
    'with': route('users.show', {'name': 'ada'}),
    'without': route('users.show'),
    'extra': route('users.show', {'name': 'ada', 'tab': 'posts'}),
})
Route.get('/web-abort', lambda: abort(403))
Route.get('/dump', lambda: __import__('venom').dd({'dumped': 'yes'}))
"""

API = """
from venom import Route, abort, ctx


def store(request: ctx.Request):
    return request.validate({'email': 'required|email'})


Route.post('/users', store)
Route.get('/forbidden', lambda: abort(403, 'Not yours.'))
Route.get('/private', lambda: {'ok': True}).middleware('auth')
Route.get('/boom', lambda: 1 / 0)
"""


def client(project) -> TestClient:
    (project / "routes/web.py").write_text(WEB, encoding="utf-8")
    (project / "routes/api.py").write_text(API, encoding="utf-8")
    return TestClient(Application(project).asgi(), raise_server_exceptions=False)


def test_an_optional_parameter_may_be_left_off(project):
    app = client(project)
    assert app.get("/users/ada").json() == {"name": "ada"}
    assert app.get("/users").json() == {"name": "guest"}
    assert app.get("/posts/7/2").json() == {"post": "7", "page": 2}
    assert app.get("/posts/7").json() == {"post": "7", "page": None}


def test_route_urls_leave_missing_optional_parameters_off(project):
    assert client(project).get("/links").json() == {
        "with": "http://testserver/users/ada", "without": "http://testserver/users",
        "extra": "http://testserver/users/ada?tab=posts"}


def test_api_validation_errors_are_json_without_an_accept_header(project):
    response = client(project).post("/api/users", data={"email": "nope"})
    assert response.status_code == 422
    assert "email" in response.json()["errors"]


def test_api_aborts_auth_404_and_500_are_json(project):
    app = client(project)
    forbidden = app.get("/api/forbidden")
    assert forbidden.status_code == 403 and forbidden.json() == {"message": "Not yours."}
    private = app.get("/api/private")
    assert private.status_code == 401 and "message" in private.json()
    missing = app.get("/api/nothing-here")
    assert missing.status_code == 404 and missing.json()["message"]
    boom = app.get("/api/boom")
    assert boom.status_code == 500 and boom.headers["content-type"].startswith("application/json")


def test_web_routes_keep_answering_html(project):
    response = client(project).get("/web-abort")
    assert response.status_code == 403 and response.headers["content-type"].startswith("text/html")


def test_dd_in_a_request_shows_the_values(project):
    app = client(project)
    page = app.get("/dump")
    assert page.status_code == 500 and "dumped" in page.text
    assert app.get("/dump", headers={"Accept": "application/json"}).json() == {"dumped": "yes"}
