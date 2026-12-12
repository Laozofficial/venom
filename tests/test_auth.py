"""Sessions, CSRF and authentication through the kernel: make:auth, login, guards, tokens."""

import os
import re

from starlette.testclient import TestClient

from venom.foundation.application import Application


def run(console, *argv):
    app, stdout, stderr = console
    code = app.run(list(argv))
    return code, stdout.getvalue(), stderr.getvalue()


def write(project, relativePath, content):
    path = project / relativePath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def client(project, **options):
    return TestClient(Application(project).asgi(), **options)


def useSqlite(project):
    write(project, "config/database.py", """
config = {
    'default': 'sqlite',
    'connections': {'sqlite': {'driver': 'sqlite', 'database': 'database/database.sqlite'}},
}
""")
    write(project, "database/__init__.py", "")
    write(project, "database/migrations/__init__.py", "")


def csrfTokenFrom(html):
    return re.search(r'name="_token" value="([^"]+)"', html).group(1)


def test_make_auth_scaffolds_a_working_login_flow(project, console):
    useSqlite(project)
    code, out, err = run(console, "make:auth")
    assert code == 0, err
    for relativePath in ("app/Models/User.py", "app/Http/Controllers/Auth/LoginController.py",
                         "app/Http/Controllers/Auth/RegisterController.py", "config/auth.py", "config/session.py",
                         "config/hashing.py", "resources/views/auth/login.fang.html", "resources/views/home.fang.html"):
        assert (project / relativePath).exists(), relativePath
    routes = (project / "routes/web.py").read_text(encoding="utf-8")
    assert "Auth.routes()" in routes
    assert "Route.view('/home', 'home').middleware('auth').name('home')" in routes
    assert routes.startswith("from venom import Auth, Route\n")
    assert run(console, "migrate")[0] == 0
    write(project, ".env", (project / ".env").read_text(encoding="utf-8").replace("PBKDF2", "PBKDF2") + "PBKDF2_ITERATIONS=1000\n")

    http = client(project)

    registerPage = http.get("/register")
    assert registerPage.status_code == 200
    token = csrfTokenFrom(registerPage.text)
    registered = http.post("/register", data={
        "_token": token, "name": "Ada", "email": "ada@example.com",
        "password": "secret-pass", "password_confirmation": "secret-pass",
    }, follow_redirects=False)
    assert registered.status_code == 302 and registered.headers["location"].endswith("/home")

    home = http.get("/home")
    assert home.status_code == 200
    assert "Welcome, Ada." in home.text

    loggedOut = http.post("/logout", data={"_token": csrfTokenFrom(home.text)}, follow_redirects=False)
    assert loggedOut.status_code == 302
    assert http.get("/home", follow_redirects=False).status_code == 302

    loginPage = http.get("/login")
    wrong = http.post("/login", data={"_token": csrfTokenFrom(loginPage.text), "email": "ada@example.com",
                                      "password": "nope"}, follow_redirects=False)
    assert wrong.status_code == 302 and wrong.headers["location"].endswith("/login")
    assert "These credentials do not match our records." in http.get("/login").text

    right = http.post("/login", data={"_token": csrfTokenFrom(http.get("/login").text), "email": "ada@example.com",
                                      "password": "secret-pass", "remember": "1"}, follow_redirects=False)
    assert right.status_code == 302
    assert any(name.startswith("remember_") for name in http.cookies.keys())
    assert "Welcome, Ada." in http.get("/home").text


def test_sessions_keep_state_and_flash_data_between_requests(project):
    write(project, "routes/web.py", """
from venom import Route, session, redirect

Route.get('/count', lambda: {'count': session().increment('count')})
Route.get('/flash', lambda: redirect('/read').with_('status', 'Saved!'))
Route.get('/read', lambda: {'status': session('status'), 'count': session('count')})
""")
    http = client(project)
    assert http.get("/count").json() == {"count": 1}
    assert http.get("/count").json() == {"count": 2}
    assert http.get("/flash", follow_redirects=True).json() == {"status": "Saved!", "count": 2}
    assert http.get("/read").json() == {"status": None, "count": 2}


def test_csrf_protects_state_changing_requests_outside_testing(project, monkeypatch):
    write(project, ".env", "APP_NAME=Testbed\nAPP_ENV=local\nAPP_KEY=base64:dGVzdGtleXRlc3RrZXl0ZXN0a2V5dGVzdGtleTEyMzQ=\n")
    write(project, "routes/web.py", """
from venom import Route, csrf_token

Route.get('/form', lambda: {'token': csrf_token()})
Route.post('/save', lambda: {'saved': True})
Route.post('/hook', lambda: {'hooked': True})
""")
    write(project, "routes/api.py", "from venom import Route\nRoute.post('/open', lambda: {'open': True})\n")
    http = client(project, raise_server_exceptions=False)

    blocked = http.post("/save", json={})
    assert blocked.status_code == 419
    assert blocked.json()["message"] == "CSRF token mismatch."

    token = http.get("/form").json()["token"]
    assert http.post("/save", data={"_token": token}).json() == {"saved": True}
    assert http.post("/save", json={}, headers={"X-CSRF-TOKEN": token}).json() == {"saved": True}
    assert http.post("/api/open", json={}).json() == {"open": True}


def test_auth_and_guest_middleware_redirect_browsers_and_reject_json(project):
    write(project, "routes/web.py", """
from venom import Route

Route.get('/dashboard', lambda: {'secret': True}).middleware('auth')
Route.get('/login', lambda: 'login page').name('login').middleware('guest')
""")
    http = client(project, raise_server_exceptions=False)

    browser = http.get("/dashboard", follow_redirects=False)
    assert browser.status_code == 302 and browser.headers["location"].endswith("/login")

    api = http.get("/dashboard", headers={"Accept": "application/json"})
    assert api.status_code == 401
    assert api.json() == {"message": "Unauthenticated."}
    assert http.get("/login").text == "login page"


def test_key_generate_writes_the_app_key(project, console):
    write(project, ".env", "APP_NAME=Testbed\nAPP_ENV=testing\nAPP_KEY=\n")
    code, out, err = run(console, "key:generate")
    assert code == 0, err
    env = (project / ".env").read_text(encoding="utf-8")
    assert re.search(r"^APP_KEY=base64:[A-Za-z0-9+/=]{40,}$", env, re.MULTILINE)
    assert "Application key set successfully" in out


def test_install_api_issues_sanctum_tokens_for_the_api_guard(project, console):
    useSqlite(project)
    assert run(console, "make:auth", "--no-views")[0] == 0
    code, out, err = run(console, "install:api")
    assert code == 0, err
    assert "'api': {'driver': 'sanctum'" in (project / "config/auth.py").read_text(encoding="utf-8")
    assert run(console, "migrate")[0] == 0
    write(project, "routes/api.py", """
from venom import Route, ctx

Route.get('/me', lambda request: {'name': request.user().name}).middleware('auth:api')
Route.post('/posts', lambda request: {'ok': True}).middleware('auth:api', 'ability:posts:write')
""")
    write(project, "routes/web.py", """
from venom import Route, Hash
from app.Models import User

def issue():
    user = User.create({'name': 'Ada', 'email': 'ada@example.com', 'password': Hash.make('secret-pass')})
    return {'read': user.createToken('reader', ['posts:read']).plainTextToken}

Route.get('/issue', issue)
""")
    http = client(project, raise_server_exceptions=False)
    token = http.get("/issue").json()["read"]
    asJson = {"Accept": "application/json"}
    assert http.get("/api/me", headers=asJson).status_code == 401
    assert http.get("/api/me", headers={**asJson, "Authorization": f"Bearer {token}"}).json() == {"name": "Ada"}
    forbidden = http.post("/api/posts", json={}, headers={**asJson, "Authorization": f"Bearer {token}"})
    assert forbidden.status_code == 403


def test_passport_install_serves_the_token_endpoint(project, console):
    useSqlite(project)
    assert run(console, "make:auth", "--no-views")[0] == 0
    code, out, err = run(console, "passport:install")
    assert code == 0, err
    assert "'api': {'driver': 'passport'" in (project / "config/auth.py").read_text(encoding="utf-8")
    assert run(console, "migrate")[0] == 0
    code, out, err = run(console, "passport:install")
    assert code == 0, err
    passwordClientId = re.search(r"Password grant client created:\s*(\S+)", out).group(1)
    passwordClientSecret = re.search(r"Client secret \(shown once\):\s*(\S+)", out).group(1)
    code, out, err = run(console, "passport:client", "--name=Robot", "--redirect=http://localhost/callback")
    assert code == 0, err
    robotId = re.search(r"Client ID:\s*(\S+)", out).group(1)
    robotSecret = re.findall(r"Client secret \(shown once\):\s*(\S+)", out)[-1]  # the console output accumulates

    write(project, "routes/web.py", """
from venom import Hash, Passport, Route
from app.Models import User

Passport.routes()
Route.get('/seed', lambda: {'id': User.create({'name': 'Ada', 'email': 'ada@example.com',
                                               'password': Hash.make('secret-pass')}).id})
""")
    write(project, "routes/api.py", """
from venom import Route
Route.get('/me', lambda request: {'name': request.user().name}).middleware('auth:api')
""")
    http = client(project, raise_server_exceptions=False)
    assert http.get("/seed").status_code == 200

    machine = http.post("/oauth/token", data={"grant_type": "client_credentials", "client_id": robotId,
                                              "client_secret": robotSecret, "scope": ""})
    assert machine.status_code == 200, machine.text
    assert machine.json()["token_type"] == "Bearer"

    issued = http.post("/oauth/token", data={"grant_type": "password", "client_id": passwordClientId,
                                             "client_secret": passwordClientSecret, "username": "ada@example.com",
                                             "password": "secret-pass", "scope": ""})
    assert issued.status_code == 200, issued.text
    accessToken = issued.json()["access_token"]
    asJson = {"Accept": "application/json"}
    assert http.get("/api/me", headers=asJson).status_code == 401
    assert http.get("/api/me", headers={**asJson, "Authorization": f"Bearer {accessToken}"}).json() == {"name": "Ada"}
    # a machine token carries no user, so the user guard turns it away, as Laravel's does
    assert http.get("/api/me", headers={**asJson, "Authorization": f"Bearer {machine.json()['access_token']}"}).status_code == 401
