"""Session values come back as they went in, cookie sessions are unreadable, and a new APP_KEY logs nobody out."""

import datetime as dt
import json
import time
from decimal import Decimal

import pytest
from starlette.testclient import TestClient

from tests.test_queue import write
from venom.foundation.application import Application
from venom.http.cookies import Signer
from venom.session import SessionManager
from venom.session.store import ArraySessionStore, CookieSessionStore, FileSessionStore
from venom.support import sealed
from venom.support.carbon import Carbon

VALUES = {"when": dt.datetime(2026, 1, 2, 3, 4, 5, 6), "utc": dt.datetime(2026, 1, 2, tzinfo=dt.timezone.utc),
          "day": dt.date(2026, 1, 2), "at": dt.time(9, 30), "price": Decimal("10.50"), "carbon": Carbon(2026, 1, 2, 3, 4),
          "plain": {"a": [1, None, True, "x"]}, "looksLikeOurs": {"__type": "date", "value": "not a date"}}


@pytest.fixture(params=["array", "file", "cookie"])
def store(request, tmp_path):
    return {"array": ArraySessionStore, "file": lambda: FileSessionStore(tmp_path),
            "cookie": lambda: CookieSessionStore(Signer("key"))}[request.param]()


def test_every_driver_gives_back_the_types_it_was_given(store):
    name = "a" * 40
    store.write(name, VALUES)
    if isinstance(store, CookieSessionStore):
        store.load(name, store.outgoing[name])
    read = store.read(name)
    assert read == VALUES and {key: type(value) for key, value in read.items()} == {key: type(value) for key, value in VALUES.items()}


def test_changing_a_value_after_it_was_saved_changes_nothing_stored():
    store = ArraySessionStore()
    cart = ["a"]
    store.write("id", {"cart": cart})
    cart.append("b")
    assert store.read("id") == {"cart": ["a"]}


def test_a_cookie_session_cannot_be_read_moved_or_changed():
    store = CookieSessionStore(Signer("key"))
    mine, theirs = "a" * 40, "b" * 40
    store.write(mine, {"card": "secret-value"})
    cookie = store.outgoing[mine]
    assert "secret" not in cookie and all(character not in cookie for character in ' ",;\\')
    for identifier, value in ((theirs, cookie), (mine, cookie[:-6] + "AAAAAA"), (mine, "e1.x"), (mine, "e1."), (mine, "junk")):
        store.load(identifier, value)
        assert store.read(identifier) is None
    store.load(mine, cookie)
    assert store.read(mine) == {"card": "secret-value"}


def test_a_cookie_from_before_1_0_is_still_read():
    signer = Signer("key")
    store = CookieSessionStore(signer)
    store.load("a" * 40, signer.sign(json.dumps({"data": {"user": 1}, "_expires": time.time() + 60})))
    assert store.read("a" * 40) == {"user": 1}


@pytest.mark.parametrize("driver", ["file", "cookie"])
def test_a_new_app_key_logs_nobody_out_when_the_old_one_is_listed(driver, tmp_path):
    settings = {"driver": driver, "files": str(tmp_path)}
    before = SessionManager(settings, appKey="old")
    session = before.fromCookie(None).start()
    session.put("user", 7)
    session.save()
    cookie = before.cookieValue(session)
    assert SessionManager(settings, appKey="new", previousKeys=["old"]).fromCookie(cookie).start().get("user") == 7
    assert SessionManager(settings, appKey="new").fromCookie(cookie).start().get("user") is None


def test_signed_links_already_sent_survive_a_new_key(project, monkeypatch):
    routes = "from venom import Route, URL\nRoute.get('/join', lambda: 'in').name('join').middleware('signed')\n" \
             "Route.get('/link', lambda: URL.signedRoute('join'))\n"
    write(project, "routes/web.py", routes)
    link = TestClient(Application(project).asgi()).get("/link").text
    assert link.startswith("http://testserver/join?signature=")
    app = TestClient(Application(project).asgi())
    old = sealed._setting("app.key", "APP_KEY")
    settings = {"app.key": "a-new-key"}
    monkeypatch.setattr(sealed, "_setting", lambda name, variable: settings.get(name))
    assert app.get(link).status_code == 403
    settings["app.previous_keys"] = old
    assert app.get(link).status_code == 200


def test_the_request_and_route_urls_are_whole(project):
    write(project, "routes/web.py", """
from venom import Route, URL, redirect, route, url

def show(request, id):
    return {'url': request.url(), 'full': request.fullUrl(), 'path': request.path, 'current': url().current(),
            'route': route('posts.show', {'id': 2}), 'short': route('posts.show', {'id': 2}, False),
            'relative': URL.signedRoute('posts.show', {'id': 2}, None, False)}

Route.get('/posts/{id}', show).name('posts.show')
Route.get('/go', lambda: redirect().route('posts.show', {'id': 2}))
Route.get('/back', lambda: redirect().back())
""")
    http = TestClient(Application(project).asgi(), follow_redirects=False)
    answer = http.get("/posts/1?page=3").json()
    assert answer["url"] == answer["current"] == "http://testserver/posts/1"
    assert answer["full"] == "http://testserver/posts/1?page=3" and answer["path"] == "/posts/1"
    assert answer["route"] == "http://testserver/posts/2" and answer["short"] == "/posts/2"
    assert answer["relative"].startswith("/posts/2?signature=")
