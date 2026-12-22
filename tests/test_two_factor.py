"""Two-factor authentication and password confirmation: install:two-factor and the login flow."""

import re
import time

import pytest

from tests.test_auth import client, csrfTokenFrom, run, useSqlite, write
from venom import Totp, Vite


@pytest.fixture(autouse=True)
def freshVite():
    Vite.flush()
    yield
    Vite.flush()


def install(project, console, kit=False):
    useSqlite(project)
    assert run(console, "install:starter-kit" if kit else "make:auth")[0] == 0
    code, out, err = run(console, "install:two-factor")
    assert code == 0, err
    assert run(console, "migrate")[0] == 0
    write(project, ".env", (project / ".env").read_text(encoding="utf-8") + "PBKDF2_ITERATIONS=1000\nCACHE_STORE=array\n")
    return out


def register(http, password="secret-pass"):
    page = http.get("/register")
    http.post("/register", data={"_token": csrfTokenFrom(page.text), "name": "Ada", "email": "ada@example.com",
                                 "password": password, "password_confirmation": password}, follow_redirects=False)
    return csrfTokenFrom(http.get("/user/two-factor").text)


def confirmPassword(http, token, password="secret-pass"):
    return http.post("/confirm-password", data={"_token": token, "password": password}, follow_redirects=False)


def secretKeyFrom(html):
    return re.search(r"<code[^>]*>([A-Z2-7]{32})</code>", html).group(1)


# The code generator -------------------------------------------------------------------------------

def test_totp_matches_the_rfc_6238_test_values():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"        # '12345678901234567890' in base32
    assert Totp.codeAt(secret, 59) == "287082"
    assert Totp.codeAt(secret, 1111111109) == "081804"
    assert Totp.codeAt(secret, 1234567890) == "005924"


def test_totp_accepts_the_window_and_refuses_the_rest():
    secret = Totp.generateSecretKey()
    moment = 1_700_000_000
    assert len(secret) == 32 and Totp.verify(secret, Totp.codeAt(secret, moment), moment)
    assert Totp.verify(secret, Totp.codeAt(secret, moment - 30), moment)
    assert Totp.verify(secret, " ".join(Totp.codeAt(secret, moment)), moment)        # '1 2 3 4 5 6'
    assert not Totp.verify(secret, Totp.codeAt(secret, moment - 120), moment)
    assert not Totp.verify(secret, "12345", moment) and not Totp.verify(secret, None, moment)
    assert not Totp.verify("", "123456", moment)
    url = Totp.qrCodeUrl("My Shop", "ada@example.com", secret)
    assert url.startswith("otpauth://totp/My%20Shop%3Aada%40example.com?secret=" + secret) and "issuer=My%20Shop" in url


# The scaffolding ----------------------------------------------------------------------------------

def test_install_writes_the_files_and_wires_the_app(project, console):
    out = install(project, console)
    for relativePath in ("app/Http/Controllers/Auth/ConfirmPasswordController.py",
                         "app/Http/Controllers/Auth/TwoFactorChallengeController.py",
                         "app/Http/Controllers/Auth/TwoFactorController.py",
                         "resources/views/auth/confirm-password.fang.html",
                         "resources/views/auth/two-factor-challenge.fang.html",
                         "resources/views/auth/two-factor.fang.html"):
        assert (project / relativePath).exists(), relativePath
    assert list((project / "database/migrations").glob("*_add_two_factor_columns_to_users_table.py"))
    user = (project / "app/Models/User.py").read_text(encoding="utf-8")
    assert "TwoFactorAuthenticatable):" in user and "import Authenticatable, HasApiTokens" in user
    routes = (project / "routes/web.py").read_text(encoding="utf-8")
    assert "Auth.confirmPasswordRoutes()" in routes and "Auth.twoFactorRoutes()" in routes
    assert "redirectTo = '/home'" in (project / "app/Http/Controllers/Auth/TwoFactorChallengeController.py").read_text(encoding="utf-8")
    assert "venom migrate" in out
    # A second run changes nothing
    assert run(console, "install:two-factor")[0] == 0
    assert (project / "routes/web.py").read_text(encoding="utf-8").count("Auth.twoFactorRoutes()") == 1
    assert (project / "app/Models/User.py").read_text(encoding="utf-8").count("TwoFactorAuthenticatable") == 2


def test_an_older_login_controller_gets_the_challenge_added(project, console):
    useSqlite(project)
    assert run(console, "make:auth")[0] == 0
    login = project / "app/Http/Controllers/Auth/LoginController.py"
    older = login.read_text(encoding="utf-8").replace("from venom import Auth, TwoFactor, __, ctx", "from venom import Auth, __, ctx")
    older = older.replace("        if TwoFactor.required(credentials):\n"
                          "            return TwoFactor.challenge(request, remember=request.boolean('remember'))\n", "")
    assert "TwoFactor" not in older
    login.write_text(older, encoding="utf-8")
    assert run(console, "install:two-factor")[0] == 0
    patched = login.read_text(encoding="utf-8")
    assert "from venom import Auth, TwoFactor, __, ctx" in patched
    assert patched.index("if TwoFactor.required(credentials):") < patched.index("if Auth.attempt(")


# The flow -----------------------------------------------------------------------------------------

def test_turning_it_on_then_logging_in_with_a_code(project, console, monkeypatch):
    install(project, console)
    http = client(project)
    token = register(http)

    # Turning it on asks for the password first
    asked = http.post("/user/two-factor", data={"_token": token}, follow_redirects=False)
    assert asked.status_code == 302 and asked.headers["location"].endswith("/confirm-password")
    wrong = confirmPassword(http, token, "not-it")
    assert wrong.status_code == 302 and "The password is incorrect." in http.get("/confirm-password").text
    confirmed = confirmPassword(http, token)
    assert confirmed.status_code == 302 and confirmed.headers["location"].endswith("/user/two-factor")

    http.post("/user/two-factor", data={"_token": token}, follow_redirects=False)
    pending = http.get("/user/two-factor").text
    secret = secretKeyFrom(pending)
    assert "Scan this QR code" in pending

    refused = http.post("/user/two-factor/confirm", data={"_token": token, "code": "000000"}, follow_redirects=False)
    assert refused.status_code == 302 and "That code is not valid." in http.get("/user/two-factor").text
    http.post("/user/two-factor/confirm", data={"_token": token, "code": Totp.currentCode(secret)}, follow_redirects=False)
    enabled = http.get("/user/two-factor").text
    assert "Two-factor authentication is on." in enabled
    recoveryCodes = re.findall(r"[A-Za-z0-9]{10}-[A-Za-z0-9]{10}", enabled)
    assert len(recoveryCodes) == 8
    assert not re.findall(r"[A-Za-z0-9]{10}-[A-Za-z0-9]{10}", http.get("/user/two-factor").text)   # shown once

    # Logging in now stops at the code form
    http.post("/logout", data={"_token": token}, follow_redirects=False)
    loginToken = csrfTokenFrom(http.get("/login").text)
    stopped = http.post("/login", data={"_token": loginToken, "email": "ada@example.com", "password": "secret-pass"},
                        follow_redirects=False)
    assert stopped.headers["location"].endswith("/two-factor-challenge")
    assert http.get("/home", follow_redirects=False).headers["location"].endswith("/login")
    challenge = http.get("/two-factor-challenge")
    assert challenge.status_code == 200 and 'name="code"' in challenge.text
    token = csrfTokenFrom(challenge.text)

    bad = http.post("/two-factor-challenge", data={"_token": token, "code": "123123"}, follow_redirects=False)
    assert bad.headers["location"].endswith("/two-factor-challenge")
    assert "That code is not valid." in http.get("/two-factor-challenge").text
    # Hold the clock still, so the app shows the same code for both logins below
    monkeypatch.setattr(time, "time", lambda moment=time.time(): moment)
    good = http.post("/two-factor-challenge", data={"_token": token, "code": Totp.currentCode(secret)},
                     follow_redirects=False)
    assert good.status_code == 302 and good.headers["location"].endswith("/home")
    assert http.get("/home").status_code == 200

    # The same code does not work a second time, and the page says to wait for the next one
    token = csrfTokenFrom(http.get("/home").text)
    http.post("/logout", data={"_token": token}, follow_redirects=False)
    loginToken = csrfTokenFrom(http.get("/login").text)
    http.post("/login", data={"_token": loginToken, "email": "ada@example.com", "password": "secret-pass"},
              follow_redirects=False)
    token = csrfTokenFrom(http.get("/two-factor-challenge").text)
    reused = http.post("/two-factor-challenge", data={"_token": token, "code": Totp.currentCode(secret)},
                       follow_redirects=False)
    assert reused.headers["location"].endswith("/two-factor-challenge")
    said = http.get("/two-factor-challenge").text
    assert "You have already used that code. Wait for the next one in your app" in said
    assert "That code is not valid." not in said

    # A recovery code logs in once
    byRecovery = http.post("/two-factor-challenge", data={"_token": token, "recovery_code": recoveryCodes[0]},
                           follow_redirects=False)
    assert byRecovery.headers["location"].endswith("/home")
    token = csrfTokenFrom(http.get("/home").text)
    http.post("/logout", data={"_token": token}, follow_redirects=False)
    loginToken = csrfTokenFrom(http.get("/login").text)
    http.post("/login", data={"_token": loginToken, "email": "ada@example.com", "password": "secret-pass"},
              follow_redirects=False)
    token = csrfTokenFrom(http.get("/two-factor-challenge").text)
    again = http.post("/two-factor-challenge", data={"_token": token, "recovery_code": recoveryCodes[0]},
                      follow_redirects=False)
    assert again.headers["location"].endswith("/two-factor-challenge")


def test_wrong_password_never_reaches_the_challenge_and_turning_off_works(project, console):
    install(project, console)
    http = client(project)
    token = register(http)
    confirmPassword(http, token)
    http.post("/user/two-factor", data={"_token": token}, follow_redirects=False)
    secret = secretKeyFrom(http.get("/user/two-factor").text)
    http.post("/user/two-factor/confirm", data={"_token": token, "code": Totp.currentCode(secret)}, follow_redirects=False)

    regenerated = http.post("/user/two-factor/recovery-codes", data={"_token": token}, follow_redirects=False)
    assert regenerated.status_code == 302
    assert "New recovery codes were made." in http.get("/user/two-factor").text

    turnedOff = http.post("/user/two-factor", data={"_token": token, "_method": "delete"}, follow_redirects=False)
    assert turnedOff.status_code == 302
    assert "Two-factor authentication is off." in http.get("/user/two-factor").text

    http.post("/logout", data={"_token": token}, follow_redirects=False)
    assert http.get("/two-factor-challenge", follow_redirects=False).headers["location"].endswith("/login")
    loginToken = csrfTokenFrom(http.get("/login").text)
    wrong = http.post("/login", data={"_token": loginToken, "email": "ada@example.com", "password": "nope"},
                      follow_redirects=False)
    assert wrong.headers["location"].endswith("/login")
    straightIn = http.post("/login", data={"_token": csrfTokenFrom(http.get("/login").text), "email": "ada@example.com",
                                           "password": "secret-pass"}, follow_redirects=False)
    assert straightIn.headers["location"].endswith("/home")


def test_password_confirmation_expires_and_answers_json(project, console):
    install(project, console)
    write(project, "routes/web.py", (project / "routes/web.py").read_text(encoding="utf-8")
          + "\nRoute.get('/vault', lambda: 'the vault').middleware('auth', 'password.confirm')\n"
          + "Route.get('/quick', lambda: 'quick').middleware('auth', 'password.confirm:password.confirm,1')\n")
    http = client(project)
    token = register(http)
    assert http.get("/vault", follow_redirects=False).headers["location"].endswith("/confirm-password")
    assert http.get("/vault", headers={"Accept": "application/json"}).status_code == 423
    confirmed = confirmPassword(http, token)
    assert confirmed.headers["location"].endswith("/vault")
    assert http.get("/vault").text == "the vault" and http.get("/quick").text == "quick"
    time.sleep(2.1)
    assert http.get("/vault").text == "the vault"
    assert http.get("/quick", follow_redirects=False).headers["location"].endswith("/confirm-password")


def test_the_starter_kit_gets_tailwind_pages(project, console):
    install(project, console, kit=True)
    Vite.withoutVite()
    http = client(project)
    token = register(http)
    page = http.get("/user/two-factor")
    assert page.status_code == 200 and "Two-factor authentication is off" in page.text and "rounded-lg" in page.text
    challengeController = (project / "app/Http/Controllers/Auth/TwoFactorChallengeController.py").read_text(encoding="utf-8")
    assert "redirectTo = '/dashboard'" in challengeController
    asked = http.post("/user/two-factor", data={"_token": token}, follow_redirects=False)
    assert asked.headers["location"].endswith("/confirm-password")
    assert 'class="mt-1 block w-full rounded-md' in http.get("/confirm-password").text


def test_a_password_confirmed_late_in_a_second_keeps_its_whole_window(monkeypatch):
    from types import SimpleNamespace

    from venom.auth.middleware import RequirePassword

    session = {"auth.password_confirmed_at": 100}  # confirmed at 100.99, stored as whole seconds
    request = SimpleNamespace(session=lambda: SimpleNamespace(get=session.get))
    monkeypatch.setattr(time, "time", lambda: 101.5)
    assert RequirePassword().handle(request, lambda passed: "through", None, 1) == "through"
