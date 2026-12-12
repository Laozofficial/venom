"""install:starter-kit: login, registration, a dashboard and a profile page, styled with Tailwind."""

import json

import pytest

from tests.test_auth import client, csrfTokenFrom, run, useSqlite, write
from venom import Vite


@pytest.fixture(autouse=True)
def freshVite():
    Vite.flush()
    yield
    Vite.flush()


def install(project, console):
    useSqlite(project)
    code, out, err = run(console, "install:starter-kit")
    assert code == 0, err
    assert run(console, "migrate")[0] == 0
    write(project, ".env", (project / ".env").read_text(encoding="utf-8") + "PBKDF2_ITERATIONS=1000\n")
    return out


def register(http, name="Ada", email="ada@example.com", password="secret-pass"):
    page = http.get("/register")
    assert page.status_code == 200
    return http.post("/register", data={
        "_token": csrfTokenFrom(page.text), "name": name, "email": email,
        "password": password, "password_confirmation": password,
    }, follow_redirects=False)


def test_the_kit_writes_its_files_and_sets_tailwind_up(project, console):
    write(project, "resources/css/app.css", "h1 { color: teal; }\n")
    out = install(project, console)
    for relativePath in (
            "app/Models/User.py", "app/Http/Controllers/Auth/LoginController.py", "app/Http/Controllers/ProfileController.py",
            "resources/views/layouts/app.fang.html", "resources/views/layouts/guest.fang.html",
            "resources/views/auth/login.fang.html", "resources/views/dashboard.fang.html",
            "resources/views/profile/edit.fang.html", "resources/views/components/text-input.fang.html",
            "package.json", "vite.config.js"):
        assert (project / relativePath).exists(), relativePath
    assert "redirectTo = '/dashboard'" in (project / "app/Http/Controllers/Auth/LoginController.py").read_text(encoding="utf-8")
    routes = (project / "routes/web.py").read_text(encoding="utf-8")
    assert "Auth.routes()" in routes and "[ProfileController, 'destroy']" in routes
    assert "Route.view('/dashboard', 'dashboard').name('dashboard')" in routes and "lambda" not in routes

    package = json.loads((project / "package.json").read_text(encoding="utf-8"))
    assert {"vite", "tailwindcss", "@tailwindcss/vite"} <= set(package["devDependencies"])
    viteConfig = (project / "vite.config.js").read_text(encoding="utf-8")
    assert "import tailwindcss from '@tailwindcss/vite'" in viteConfig
    assert viteConfig.index("venom({") < viteConfig.index("        tailwindcss(),")
    stylesheet = (project / "resources/css/app.css").read_text(encoding="utf-8")
    assert stylesheet.startswith("@import 'tailwindcss';") and "h1 { color: teal; }" in stylesheet
    assert "npm install" in out

    # A second run leaves Tailwind set up once
    assert run(console, "install:starter-kit")[0] == 0
    assert (project / "vite.config.js").read_text(encoding="utf-8").count("tailwindcss()") == 1
    assert (project / "resources/css/app.css").read_text(encoding="utf-8").count("@import 'tailwindcss'") == 1


def test_the_vite_config_matches_the_one_venom_new_writes():
    from venom.console.commands.make.generator import stubPath
    from venom_console.commands.new import PACKAGE_JSON, VITE_CONFIG

    assert stubPath("kit/vite.config.js.stub").read_text(encoding="utf-8") == VITE_CONFIG
    assert stubPath("kit/package.json.stub").read_text(encoding="utf-8") == PACKAGE_JSON


def test_register_dashboard_profile_password_and_delete(project, console):
    install(project, console)
    Vite.withoutVite()
    http = client(project)

    registered = register(http)
    assert registered.status_code == 302 and registered.headers["location"].endswith("/dashboard")
    dashboard = http.get("/dashboard")
    assert dashboard.status_code == 200 and "You are logged in, Ada." in dashboard.text
    # A logged-in user who opens a guest page goes to the dashboard
    assert http.get("/login", follow_redirects=False).headers["location"].endswith("/dashboard")

    profile = http.get("/profile")
    assert profile.status_code == 200
    assert 'value="ada@example.com"' in profile.text and 'name="delete_password"' in profile.text
    token = csrfTokenFrom(profile.text)

    saved = http.post("/profile", data={"_token": token, "_method": "patch", "name": "Ada Lovelace",
                                        "email": "ada@example.com"}, follow_redirects=False)
    assert saved.status_code == 302 and saved.headers["location"].endswith("/profile")
    afterSave = http.get("/profile").text
    assert "Your profile was saved." in afterSave and 'value="Ada Lovelace"' in afterSave

    invalid = http.post("/profile", data={"_token": token, "_method": "patch", "name": "", "email": "nope"},
                        follow_redirects=False)
    assert invalid.status_code == 302
    assert "The name field is required." in http.get("/profile").text

    wrongCurrent = http.post("/password", data={
        "_token": token, "_method": "put", "current_password": "not-it",
        "new_password": "another-pass", "new_password_confirmation": "another-pass"}, follow_redirects=False)
    assert wrongCurrent.status_code == 302
    assert "The password is incorrect." in http.get("/profile").text

    changed = http.post("/password", data={
        "_token": token, "_method": "put", "current_password": "secret-pass",
        "new_password": "another-pass", "new_password_confirmation": "another-pass"}, follow_redirects=False)
    assert changed.status_code == 302
    assert "Your password was changed." in http.get("/profile").text

    http.post("/logout", data={"_token": token}, follow_redirects=False)
    assert http.get("/dashboard", follow_redirects=False).headers["location"].endswith("/login")
    loginPage = http.get("/login")
    assert loginPage.status_code == 200
    loggedIn = http.post("/login", data={"_token": csrfTokenFrom(loginPage.text), "email": "ada@example.com",
                                         "password": "another-pass"}, follow_redirects=False)
    assert loggedIn.headers["location"].endswith("/dashboard")

    token = csrfTokenFrom(http.get("/profile").text)
    refused = http.post("/profile", data={"_token": token, "_method": "delete", "delete_password": "wrong"},
                        follow_redirects=False)
    assert refused.headers["location"].endswith("/profile")
    deleted = http.post("/profile", data={"_token": token, "_method": "delete", "delete_password": "another-pass"},
                        follow_redirects=False)
    assert deleted.status_code == 302 and deleted.headers["location"] == "/"
    assert http.get("/dashboard", follow_redirects=False).headers["location"].endswith("/login")


def test_the_guest_pages_render_with_their_components(project, console):
    install(project, console)
    Vite.withoutVite()
    http = client(project)
    for path, expected in (("/login", 'autocomplete="current-password"'), ("/register", 'name="password_confirmation"'),
                           ("/forgot-password", "Email the reset link")):
        page = http.get(path)
        assert page.status_code == 200, path
        assert expected in page.text and 'class="mt-1 block w-full rounded-md' in page.text, path


def test_no_second_sessions_migration_when_the_project_already_creates_the_table(project, console):
    useSqlite(project)
    write(project, "database/migrations/0001_01_01_000000_create_users_table.py", """
from venomorm import Migration, Schema


class CreateUsersTable(Migration):
    def up(this):
        with Schema.create('users') as table:
            table.id()
            table.string('name')
            table.string('email').unique()
            table.timestamp('email_verified_at').nullable()
            table.string('password')
            table.rememberToken()
            table.timestamps()
        with Schema.create('sessions') as table:
            table.string('id').primary()
            table.foreignId('user_id').nullable().index()
            table.string('ip_address', 45).nullable()
            table.text('user_agent').nullable()
            table.longText('payload')
            table.integer('last_activity').index()

    def down(this):
        Schema.dropIfExists('users')
        Schema.dropIfExists('sessions')
""")
    assert run(console, "install:starter-kit")[0] == 0
    assert not list((project / "database/migrations").glob("*_create_sessions_table.py"))
    code, out, err = run(console, "migrate")
    assert code == 0, err
