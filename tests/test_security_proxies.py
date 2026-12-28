"""Forwarded headers count only when they come from a trusted proxy, and session cookies are
secure on HTTPS unless the app says otherwise."""

import pytest
from starlette.testclient import TestClient

from venom.foundation.application import Application
from venom.http import proxies
from venom.http.request import Request


def requestFrom(client, headers, scheme="http"):
    return Request({"type": "http", "method": "GET", "path": "/", "scheme": scheme, "client": (client, 50000),
                    "server": ("app.internal", 8000),
                    "headers": [(name.lower().encode(), value.encode()) for name, value in headers.items()]})


SPOOFED = {"X-Forwarded-For": "6.6.6.6", "X-Forwarded-Host": "evil.test", "X-Forwarded-Proto": "https", "Host": "shop.test"}


@pytest.fixture(autouse=True)
def defaultTrust(monkeypatch):
    monkeypatch.setattr(proxies, "configuredProxies", lambda: None)


def test_a_visitor_on_the_internet_cannot_pick_their_ip_or_host_with_forwarded_headers():
    request = requestFrom("203.0.113.9", SPOOFED)

    assert request.ip() == "203.0.113.9"
    assert request.root() == "http://shop.test"
    assert not request.secure()


@pytest.mark.parametrize("proxy", ["127.0.0.1", "10.0.0.5", "172.18.0.2", "192.168.1.10", "::1"])
def test_a_proxy_on_the_same_machine_or_a_private_network_is_trusted_by_default(proxy):
    # The host stays the one in Host: a proxy nobody named may have passed X-Forwarded-Host on as the visitor wrote it
    request = requestFrom(proxy, {"X-Forwarded-For": "198.51.100.7", "X-Forwarded-Host": "evil.test",
                                  "X-Forwarded-Proto": "https", "Host": "shop.test"})

    assert request.ip() == "198.51.100.7"
    assert request.root() == "https://shop.test"
    assert request.secure()


def test_the_forwarded_host_counts_when_the_app_names_its_proxy(monkeypatch):
    headers = {"X-Forwarded-Host": "shop.test", "X-Forwarded-Proto": "https", "Host": "app.internal"}
    for setting in ("10.0.0.0/8", ["10.0.0.5"], "*"):
        monkeypatch.setattr(proxies, "configuredProxies", lambda setting=setting: setting)
        assert requestFrom("10.0.0.5", headers).url() == "https://shop.test/"
    monkeypatch.setattr(proxies, "configuredProxies", lambda: "192.168.0.0/16")
    assert requestFrom("10.0.0.5", headers).url() == "http://app.internal/"


def test_the_client_ip_is_the_last_address_no_trusted_proxy_added():
    # nginx appends the address it saw, so anything in front of it was written by the visitor
    request = requestFrom("127.0.0.1", {"X-Forwarded-For": "6.6.6.6, 198.51.100.7, 10.0.0.3"})

    assert request.ip() == "198.51.100.7"


def test_trusted_proxies_can_be_listed_or_turned_off(monkeypatch):
    monkeypatch.setattr(proxies, "configuredProxies", lambda: "203.0.113.0/24, 2001:db8::1")
    assert requestFrom("203.0.113.9", SPOOFED).ip() == "6.6.6.6"
    assert requestFrom("10.0.0.5", SPOOFED).ip() == "10.0.0.5"

    monkeypatch.setattr(proxies, "configuredProxies", lambda: "*")
    assert requestFrom("203.0.113.9", SPOOFED).root() == "https://evil.test"

    monkeypatch.setattr(proxies, "configuredProxies", lambda: "none")
    assert requestFrom("127.0.0.1", SPOOFED).ip() == "127.0.0.1"


def write(project, relativePath, content):
    path = project / relativePath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def sessionCookieHeaders(project, base_url):
    write(project, "routes/web.py", "from venom import Route, session\nRoute.get('/', lambda: (session().put('a', 1), {'ok': 1})[1])\n")
    response = TestClient(Application(project).asgi(), base_url=base_url).get("/")
    return [value for name, value in response.headers.multi_items() if name == "set-cookie"]


def test_session_and_xsrf_cookies_are_secure_on_https_by_default(project):
    cookies = sessionCookieHeaders(project, "https://testserver")

    assert len(cookies) >= 2 and all("secure" in cookie.lower() for cookie in cookies)


def test_session_cookies_stay_usable_on_plain_http_by_default(project):
    cookies = sessionCookieHeaders(project, "http://testserver")

    assert cookies and not any("secure" in cookie.lower() for cookie in cookies)


def test_an_explicit_secure_setting_wins(project):
    write(project, "config/session.py", "config = {'secure': True}\n")
    assert all("secure" in cookie.lower() for cookie in sessionCookieHeaders(project, "http://testserver"))

    write(project, "config/session.py", "config = {'secure': False}\n")
    assert not any("secure" in cookie.lower() for cookie in sessionCookieHeaders(project, "https://testserver"))
