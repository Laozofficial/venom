"""Cookies: reading the request's, queueing the response's.

    cookies: ctx.Cookies

    cookies.get('theme')
    cookies.queue('theme', 'dark', minutes=60 * 24 * 30)
    cookies.forget('theme')

Queued cookies are written onto whatever response the action returns. Values the framework
itself relies on (the session id) are signed with APP_KEY so they cannot be forged.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from http.cookies import SimpleCookie
from typing import Any, Callable


class Cookie:
    def __init__(this, name: str, value: str, minutes: int | None = None, path: str = "/", domain: str | None = None,
                 secure: bool = False, httpOnly: bool = True, sameSite: str | None = "lax") -> None:
        this.name = name
        this.value = value
        this.minutes = minutes
        this.path = path
        this.domain = domain
        this.secure = secure
        this.httpOnly = httpOnly
        this.sameSite = sameSite

    def applyTo(this, response: Any, encrypter: Callable[[str, str], str] | None = None) -> None:
        value = encrypter(this.name, this.value) if encrypter is not None and this.value else this.value
        response.set_cookie(this.name, value, max_age=None if this.minutes is None else this.minutes * 60,
                            path=this.path, domain=this.domain, secure=this.secure, httponly=this.httpOnly,
                            samesite=this.sameSite)

    # The Cookie facade: Laravel's Cookie::queue, Cookie::queued, Cookie::forget on the current request.

    @classmethod
    def jar(cls) -> "CookieJar":
        from venom.support.helpers import cookie

        return cookie()

    @classmethod
    def queue(cls, name: "str | Cookie", value: str = "", minutes: int | None = None, **options: Any) -> "CookieJar":
        """Send a cookie with whatever response this request returns."""
        return cls.jar().queue(name, value, minutes, **options)

    @classmethod
    def queued(cls, name: str, default: Any = None) -> "Cookie | None":
        """The cookie queued under this name, not yet sent."""
        return cls.jar().queued.get(name, default)

    @classmethod
    def hasQueued(cls, name: str) -> bool:
        return cls.jar().hasQueued(name)

    @classmethod
    def unqueue(cls, name: str) -> "CookieJar":
        return cls.jar().unqueue(name)

    @classmethod
    def forget(cls, name: str, **options: Any) -> "CookieJar":
        """Expire the cookie in the browser."""
        return cls.jar().forget(name, **options)

    @classmethod
    def get(cls, name: str, default: Any = None) -> Any:
        return cls.jar().get(name, default)

    @classmethod
    def has(cls, name: str) -> bool:
        return cls.jar().has(name)

    @classmethod
    def make(cls, name: str, value: str, minutes: int | None = None, **options: Any) -> "Cookie":
        return cls.jar().make(name, value, minutes, **options)

    @classmethod
    def forever(cls, name: str, value: str, **options: Any) -> "Cookie":
        return cls.jar().forever(name, value, **options)


class CookieJar:
    def __init__(this, request: Any = None, defaults: dict[str, Any] | None = None) -> None:
        this.request = request
        this.defaults = {"path": "/", "domain": None, "secure": False, "httpOnly": True, "sameSite": "lax", **(defaults or {})}
        this.queued: dict[str, Cookie] = {}
        this.forgotten: list[Cookie] = []
        # Set by EncryptCookies: encrypts a queued value as it is written onto the response
        this.encrypter: Callable[[str, str], str] | None = None

    def get(this, name: str, default: Any = None) -> Any:
        if name in this.queued:
            return this.queued[name].value
        if this.request is None:
            return default
        return this.request.cookie(name, default)

    def has(this, name: str) -> bool:
        return this.get(name) is not None

    def make(this, name: str, value: str, minutes: int | None = None, **options: Any) -> Cookie:
        settings = {**this.defaults, **options}
        return Cookie(name, value, minutes, settings["path"], settings["domain"], settings["secure"],
                      settings["httpOnly"], settings["sameSite"])

    def forever(this, name: str, value: str, **options: Any) -> Cookie:
        return this.make(name, value, 60 * 24 * 365 * 5, **options)

    def queue(this, name: str | Cookie, value: str = "", minutes: int | None = None, **options: Any) -> "CookieJar":
        cookie = name if isinstance(name, Cookie) else this.make(name, value, minutes, **options)
        this.queued[cookie.name] = cookie
        return this

    def unqueue(this, name: str) -> "CookieJar":
        this.queued.pop(name, None)
        return this

    def forget(this, name: str, **options: Any) -> "CookieJar":
        this.queued.pop(name, None)
        this.forgotten.append(this.make(name, "", -2628000, **options))
        return this

    def hasQueued(this, name: str) -> bool:
        return name in this.queued

    def applyTo(this, response: Any) -> None:
        for cookie in list(this.forgotten) + list(this.queued.values()):
            cookie.applyTo(response, this.encrypter)


def cookieValuePrefix(name: str, key: bytes) -> str:
    """Laravel's CookieValuePrefix: ties an encrypted value to its cookie name, so one cookie's
    value cannot be replayed under another name."""
    return hmac.new(key, (name + "v2").encode("utf-8"), hashlib.sha1).hexdigest() + "|"


def parseCookieHeader(header: str | None) -> dict[str, str]:
    if not header:
        return {}
    jar = SimpleCookie()
    try:
        jar.load(header)
    except Exception:
        return {}
    return {name: morsel.value for name, morsel in jar.items()}


class Signer:
    """Sign a value with the app key so a client cannot forge it: value.signature."""

    def __init__(this, key: str) -> None:
        raw = key or ""
        if raw.startswith("base64:"):
            raw = base64.b64decode(raw[7:]).decode("latin-1")
        this.key = raw.encode("utf-8")

    def sign(this, value: str) -> str:
        return f"{value}.{this.signature(value)}"

    def signature(this, value: str) -> str:
        if not this.key:
            # A signature under an empty key is one anyone can compute: with the cookie session
            # driver that would let a visitor write their own session, logged-in user included.
            from venom.encryption import EncryptException

            raise EncryptException("No application encryption key has been specified. Run `venom key:generate`.")
        return hmac.new(this.key, value.encode("utf-8"), hashlib.sha256).hexdigest()

    def unsign(this, signed: str | None) -> str | None:
        if not signed or "." not in signed:
            return None
        value, _dot, signature = signed.rpartition(".")
        return value if hmac.compare_digest(this.signature(value), signature) else None
