"""The URL generator: what `ctx.Url` hands an action, and what Laravel's `url()` returns with no
arguments. `url()` itself keeps returning the base URL as a string, so code written for 0.0.1
still works.

    def show(this, urls: ctx.Url):
        urls.to('/posts')          # 'https://example.com/posts'
        urls.route('posts.show', {'post': 1})
        urls.current()             # 'https://example.com/posts/1', without the query string
        urls.previous('/')         # the last page this visitor saw, or the fallback

Signed URLs, as Laravel makes them: an HMAC-SHA256 of the URL under the app key, in a
`signature` query parameter, plus `expires` (a Unix time) for a temporary one.

    URL.signedRoute('unsubscribe', {'user': 1})
    URL.temporarySignedRoute('unsubscribe', 30 * 60, {'user': 1})   # seconds, a timedelta or a datetime
    Route.post('/unsubscribe/{user}', ...).name('unsubscribe').middleware('signed')
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode


class UrlGenerator:
    def to(this, path: str = "") -> str:
        """An absolute URL for a path, built from APP_URL."""
        from venom.support.helpers import url

        return url(path)

    def route(this, name: str, params: dict | Any = None, absolute: bool = True) -> str:
        """The URL of a named route, with the host the visitor is on. absolute=False gives the path only."""
        from venom.support.helpers import route

        return route(name, params, absolute)

    def asset(this, path: str) -> str:
        """The URL of a file in public/: ASSET_URL when set (a CDN), else APP_URL."""
        from venom.support.helpers import asset

        return asset(path)

    def current(this) -> str:
        """The current URL without its query string, as the visitor sent it."""
        request = this._request()
        return request.url() if request is not None else this.to()

    def full(this) -> str:
        """The current URL with its query string."""
        request = this._request()
        return request.fullUrl() if request is not None else this.to()

    def previous(this, fallback: str | None = None) -> str:
        """The last page this visitor saw with GET (web routes remember it), or the fallback."""
        from venom.foundation.context import context

        session = context().get("session")
        previousUrl = session.previousUrl() if session is not None else None
        if previousUrl:
            return previousUrl
        request = this._request()
        referer = request.header("referer") if request is not None else None
        if referer:
            return referer
        return this.to(fallback) if fallback is not None else this.to()

    def root(this) -> str:
        """The scheme and host the request came in on, or APP_URL outside a request."""
        request = this._request()
        return request.root() if request is not None else this.to()

    # Signed URLs ------------------------------------------------------------------------------------

    def signedRoute(this, name: str, parameters: dict | Any = None, expiration: Any = None,
                    absolute: bool = True) -> str:
        """The named route's URL with a signature, so a visitor cannot change any of it."""
        from venom.routing import Route

        if parameters is not None and not isinstance(parameters, dict):
            definition = Route.router.byName(name)
            names = definition.parameterNames() if definition else []
            parameters = {names[0]: parameters} if names else {}
        values = dict(parameters or {})
        for reserved in ("signature", "expires"):
            if reserved in values:
                raise ValueError(f'"{reserved}" is a reserved parameter when generating a signed route URL.')
        if expiration is not None:
            values["expires"] = expiresAt(expiration)
        values = dict(sorted(values.items()))
        target = this.route(name, values, absolute)
        separator = "&" if "?" in target else "?"
        return f"{target}{separator}signature={signUrl(target)}"

    def temporarySignedRoute(this, name: str, expiration: Any, parameters: dict | Any = None,
                             absolute: bool = True) -> str:
        return this.signedRoute(name, parameters, expiration, absolute)

    def hasValidSignature(this, request: Any = None, absolute: bool = True, ignoreQuery: list[str] | None = None) -> bool:
        request = request if request is not None else this._request()
        if request is None:
            return False
        return this.hasCorrectSignature(request, absolute, ignoreQuery) and this.signatureHasNotExpired(request)

    def hasValidRelativeSignature(this, request: Any = None, ignoreQuery: list[str] | None = None) -> bool:
        return this.hasValidSignature(request, False, ignoreQuery)

    def hasCorrectSignature(this, request: Any, absolute: bool = True, ignoreQuery: list[str] | None = None) -> bool:
        ignored = {"signature", *(ignoreQuery or [])}
        pairs = [(key, value) for key, value in parse_qsl(request.scope.get("query_string", b"").decode("utf-8"),
                                                          keep_blank_values=True) if key not in ignored]
        base = request.url() if absolute else request.path
        original = base + (f"?{urlencode(pairs)}" if pairs else "")
        given = str(request.query("signature") or "")
        return bool(given) and any(hmac.compare_digest(signature.encode(), given.encode()) for signature in _signatures(original))

    def signatureHasNotExpired(this, request: Any) -> bool:
        expires = request.query("expires")
        if expires in (None, ""):
            return True
        try:
            return time.time() <= int(expires)
        except (TypeError, ValueError):
            return False

    # Defaults ---------------------------------------------------------------------------------------

    def defaults(this, values: dict[str, Any]) -> None:
        """Values every generated route URL uses for a parameter it was not given: {'locale': 'en'}."""
        from venom.routing import Route

        Route.router.defaultParameters.update(values)

    def getDefaultParameters(this) -> dict[str, Any]:
        from venom.routing import Route

        return dict(Route.router.defaultParameters)

    @staticmethod
    def _request() -> Any:
        from venom.foundation.context import context

        return context().request


def expiresAt(expiration: Any) -> int:
    """A Unix time from seconds from now, a timedelta, or a datetime."""
    if isinstance(expiration, dt.datetime):
        from venom.support.carbon import momentOf

        return int(momentOf(expiration))
    if isinstance(expiration, dt.timedelta):
        return int(time.time() + expiration.total_seconds())
    return int(time.time() + float(expiration))


def signUrl(url: str) -> str:
    from venom.encryption import EncryptException

    signatures = _signatures(url)
    if not signatures:
        raise EncryptException("No application encryption key has been specified. Run `venom key:generate`.")
    return signatures[0]


def _signatures(url: str) -> list[str]:
    """The URL's signature with APP_KEY, then with each of APP_PREVIOUS_KEYS, so links already sent keep working."""
    from venom.support.sealed import applicationKeys

    return [hmac.new(key, url.encode("utf-8"), hashlib.sha256).hexdigest() for key in applicationKeys()]


class URL:
    """The URL facade: URL.to(), URL.route(), URL.signedRoute(), URL.defaults(), URL.previous()."""

    @staticmethod
    def generator() -> UrlGenerator:
        return UrlGenerator()

    @classmethod
    def to(cls, path: str = "") -> str:
        return cls.generator().to(path)

    @classmethod
    def route(cls, name: str, params: dict | Any = None, absolute: bool = True) -> str:
        return cls.generator().route(name, params, absolute)

    @classmethod
    def asset(cls, path: str) -> str:
        return cls.generator().asset(path)

    @classmethod
    def current(cls) -> str:
        return cls.generator().current()

    @classmethod
    def full(cls) -> str:
        return cls.generator().full()

    @classmethod
    def previous(cls, fallback: str | None = None) -> str:
        return cls.generator().previous(fallback)

    @classmethod
    def signedRoute(cls, name: str, parameters: dict | Any = None, expiration: Any = None, absolute: bool = True) -> str:
        return cls.generator().signedRoute(name, parameters, expiration, absolute)

    @classmethod
    def temporarySignedRoute(cls, name: str, expiration: Any, parameters: dict | Any = None, absolute: bool = True) -> str:
        return cls.generator().temporarySignedRoute(name, expiration, parameters, absolute)

    @classmethod
    def hasValidSignature(cls, request: Any = None, absolute: bool = True, ignoreQuery: list[str] | None = None) -> bool:
        return cls.generator().hasValidSignature(request, absolute, ignoreQuery)

    @classmethod
    def hasValidRelativeSignature(cls, request: Any = None, ignoreQuery: list[str] | None = None) -> bool:
        return cls.generator().hasValidRelativeSignature(request, ignoreQuery)

    @classmethod
    def defaults(cls, values: dict[str, Any]) -> None:
        cls.generator().defaults(values)


class UrlString(str):
    """What url() returns: still the base URL string, but url().previous(), url().current() and the
    rest of the generator work on it, as Laravel's url() with no arguments does."""

    def __getattr__(this, name: str) -> Any:
        return getattr(UrlGenerator(), name)
