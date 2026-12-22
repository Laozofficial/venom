"""Security review, sessions and CSRF: each test here is a hole the review found, kept closed."""

import hashlib
import hmac
import json
import time
from http.cookies import _quote

import pytest
from starlette.testclient import TestClient

from venom.encryption import EncryptException
from venom.foundation.application import Application
from venom.http import core_middleware
from venom.http.cookies import Signer


def write(project, relativePath, content):
    path = project / relativePath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_the_session_signer_refuses_to_sign_without_an_app_key():
    # With an empty key anyone can compute the signature, so a session cookie could be forged
    with pytest.raises(EncryptException, match="venom key:generate"):
        Signer("").sign("a-session-id")
    with pytest.raises(EncryptException):
        Signer(None).unsign("value.signature")
    assert Signer("base64:dGVzdGtleXRlc3RrZXl0ZXN0a2V5dGVzdGtleTEyMzQ=").unsign(
        Signer("base64:dGVzdGtleXRlc3RrZXl0ZXN0a2V5dGVzdGtleTEyMzQ=").sign("id")) == "id"


def test_a_forged_cookie_session_does_not_log_anyone_in_when_the_app_key_is_missing(project):
    write(project, ".env", "APP_NAME=Testbed\nAPP_ENV=local\nAPP_DEBUG=false\n")
    write(project, "config/session.py", "config = {'driver': 'cookie'}\n")
    write(project, "routes/web.py", """
from venom import Route, session

Route.get('/whoami', lambda: {'user': session().get('user_id')})
""")
    # What an attacker would send: a session payload signed with the empty key
    payload = json.dumps({"data": {"user_id": 1, "_token": "x"}, "_expires": time.time() + 3600})
    signature = hmac.new(b"", payload.encode("utf-8"), hashlib.sha256).hexdigest()
    forged = _quote("a" * 40 + "." + payload + "." + signature)
    http = TestClient(Application(project).asgi(), raise_server_exceptions=False)

    response = http.get("/whoami", headers={"Cookie": f"testbed_session={forged}"})

    assert response.status_code == 500
    assert "user_id" not in response.text and '{"user":1}' not in response.text


def test_csrf_is_checked_when_app_env_says_testing_but_no_test_runner_is_running(project, monkeypatch):
    # A staging server left on APP_ENV=testing must still check CSRF tokens
    monkeypatch.setattr(core_middleware, "testRunnerIsActive", lambda: False)
    write(project, "routes/web.py", "from venom import Route\nRoute.post('/save', lambda: {'saved': True})\n")
    http = TestClient(Application(project).asgi(), raise_server_exceptions=False)

    assert http.post("/save", json={}).status_code == 419


def test_csrf_stays_off_for_the_test_suite(project):
    write(project, "routes/web.py", "from venom import Route\nRoute.post('/save', lambda: {'saved': True})\n")
    http = TestClient(Application(project).asgi(), raise_server_exceptions=False)

    assert http.post("/save", json={}).json() == {"saved": True}


def test_csrf_fails_closed_when_there_is_no_session():
    class NoSessionRequest:
        method = "POST"
        path = "/save"

        def input(this, name):
            return None

        def header(this, name):
            return None

    middleware = core_middleware.VerifyCsrfToken()
    assert middleware.tokensMatch(NoSessionRequest()) is False
