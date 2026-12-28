"""The request a controller action receives as `request: ctx.Request`.

It wraps the ASGI request after the body has been read, so every method here is
synchronous and an action never sees `await`.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl
from venom.support.awaitable import awaitable


if TYPE_CHECKING:
    from venom.auth.user_type import CurrentUser


@awaitable
class Request:
    def __init__(this, scope: dict, body: bytes = b"", routeParams: dict | None = None) -> None:
        this.scope = scope
        this.body = body
        this.routeParams = dict(routeParams or {})
        this.method: str = scope.get("method", "GET").upper()
        this.path: str = scope.get("path", "/")
        this.headers: dict[str, str] = {
            name.decode("latin-1").lower(): value.decode("latin-1") for name, value in scope.get("headers", [])
        }
        from venom.http.multipart import parseFormPairs

        this._query = parseFormPairs(parse_qsl(scope.get("query_string", b"").decode("utf-8"), keep_blank_values=True))
        this._body: dict[str, Any] | None = None
        this._files: dict[str, Any] | None = None
        this.attributes: dict[str, Any] = {}
        from venom.http.cookies import parseCookieHeader

        this.cookies: dict[str, str] = parseCookieHeader(this.headers.get("cookie"))


    def isMethod(this, method: str) -> bool:
        return this.method == method.upper()

    def isJson(this) -> bool:
        return "application/json" in this.header("content-type", "")

    def wantsJson(this) -> bool:
        return this.isApi() or "application/json" in this.header("accept", "") or this.isJson()

    def expectsJson(this) -> bool:
        return this.wantsJson() or this.ajax() or this.isPrecognitive()

    def isApi(this) -> bool:
        """True for a route from routes/api.py: its errors, redirects and validation failures answer in JSON."""
        return bool(this.scope.get("venom.api"))

    def ajax(this) -> bool:
        return this.header("x-requested-with", "").lower() == "xmlhttprequest"

    def isAttemptingPrecognition(this) -> bool:
        return this.header("precognition") == "true"

    def isPrecognitive(this) -> bool:
        """True on a route with the `precognitive` middleware when the request only asks to be validated."""
        return bool(this.attributes.get("precognitive"))

    def is_(this, pattern: str) -> bool:
        """Laravel's is(); `is` is a Python keyword."""
        import fnmatch

        return fnmatch.fnmatch(this.path.strip("/"), pattern.strip("/"))


    def _parsedBody(this) -> dict[str, Any]:
        if this._body is None:
            this._body = {}
            if this.body:
                if this.isJson():
                    try:
                        data = json.loads(this.body)
                        this._body = data if isinstance(data, dict) else {"_json": data}
                    except ValueError:
                        this._body = {}
                elif "application/x-www-form-urlencoded" in this.header("content-type", ""):
                    from venom.http.multipart import parseFormPairs

                    this._body = parseFormPairs(parse_qsl(this.body.decode("utf-8"), keep_blank_values=True))
                elif "multipart/form-data" in this.header("content-type", ""):
                    from venom.http.multipart import parseMultipart

                    this._body, this._files = parseMultipart(this.body, this.header("content-type", ""))
        return this._body

    def allFiles(this) -> dict[str, Any]:
        this._parsedBody()
        return dict(this._files or {})

    def file(this, key: str, default: Any = None) -> Any:
        """The upload under `key`: an UploadedFile, a list of them for `key[]`, or default."""
        this._parsedBody()
        return (this._files or {}).get(key, default)

    def hasFile(this, key: str) -> bool:
        upload = this.file(key)
        if isinstance(upload, list):
            return any(item.isValid() for item in upload)
        return upload is not None and upload.isValid()

    def all(this) -> dict[str, Any]:
        """Query, body and uploaded files together, the way Laravel's all() reads."""
        return {**this._query, **this._parsedBody(), **(this._files or {})}

    def input(this, key: str | None = None, default: Any = None) -> Any:
        data = this.all()
        if key is None:
            return data
        return data.get(key, default)

    def query(this, key: str | None = None, default: Any = None) -> Any:
        return dict(this._query) if key is None else this._query.get(key, default)

    def post(this, key: str | None = None, default: Any = None) -> Any:
        data = this._parsedBody()
        return dict(data) if key is None else data.get(key, default)

    def json(this, key: str | None = None, default: Any = None) -> Any:
        data = this._parsedBody()
        return data if key is None else data.get(key, default)

    def has(this, *keys: str) -> bool:
        data = this.all()
        return all(key in data for key in keys)

    def filled(this, *keys: str) -> bool:
        data = this.all()
        return all(key in data and data[key] not in (None, "", []) for key in keys)

    def missing(this, *keys: str) -> bool:
        return not this.has(*keys)

    def only(this, *keys: str) -> dict[str, Any]:
        data = this.all()
        return {key: data[key] for key in keys if key in data}

    def exclude(this, *keys: str) -> dict[str, Any]:
        """Laravel's except(); `except` is a Python keyword."""
        return {key: value for key, value in this.all().items() if key not in keys}

    def integer(this, key: str, default: int = 0) -> int:
        try:
            return int(this.input(key, default))
        except (TypeError, ValueError):
            return default

    def boolean(this, key: str, default: bool = False) -> bool:
        value = this.input(key, default)
        if isinstance(value, bool):
            return value
        return str(value).lower() in {"1", "true", "on", "yes"}

    def string(this, key: str, default: str = "") -> str:
        value = this.input(key, default)
        return "" if value is None else str(value)


    def route(this, key: str | None = None, default: Any = None) -> Any:
        return dict(this.routeParams) if key is None else this.routeParams.get(key, default)

    def header(this, key: str, default: Any = None) -> Any:
        return this.headers.get(key.lower(), default)

    def bearerToken(this) -> str | None:
        auth = this.header("authorization", "")
        return auth[7:] if auth.lower().startswith("bearer ") else None

    def ip(this) -> str | None:
        """The visitor's address. X-Forwarded-For counts only from a trusted proxy (venom.http.proxies)."""
        from venom.http.proxies import clientAddress

        return clientAddress(this._peer(), this.header("x-forwarded-for"))

    def _peer(this) -> str | None:
        client = this.scope.get("client")
        return client[0] if client else None

    def _forwarded(this, name: str) -> str | None:
        """An X-Forwarded-* header, or None when it did not come from a trusted proxy."""
        from venom.http.proxies import isTrusted

        value = this.headers.get(name)
        if not value or not isTrusted(this._peer()):
            return None
        return value.split(",")[0].strip()

    def scheme(this) -> str:
        return (this._forwarded("x-forwarded-proto") or this.scope.get("scheme") or "http").lower()

    def secure(this) -> bool:
        """True when the visitor reached the app over HTTPS, directly or through a trusted proxy."""
        return this.scheme() in ("https", "wss")

    def url(this) -> str:
        """The URL without its query string: https://example.com/posts. `request.path` is the path alone."""
        return this.root() + this.path

    def root(this) -> str:
        """Scheme and host of the request: https://example.com. Behind a trusted proxy, X-Forwarded-Proto
        wins, and X-Forwarded-Host when TRUSTED_PROXIES names the proxy; from anyone else they are ignored."""
        from venom.http.proxies import believesForwardedHost

        scheme = this.scheme()
        forwardedHost = this._forwarded("x-forwarded-host") if believesForwardedHost() else None
        host = (forwardedHost or this.headers.get("host") or "").split(",")[0].strip()
        if not host:
            server = this.scope.get("server")
            if server:
                hostName, port = server[0], server[1]
                defaultPort = {"http": 80, "https": 443}.get(scheme)
                host = hostName if port in (None, defaultPort) else f"{hostName}:{port}"
            else:
                return ""
        return f"{scheme}://{host}"

    def schemeAndHttpHost(this) -> str:
        return this.root()

    def fullUrl(this) -> str:
        """The URL with its query string."""
        qs = this.scope.get("query_string", b"").decode()
        return this.url() + (f"?{qs}" if qs else "")

    def cookie(this, name: str, default: Any = None) -> Any:
        return this.cookies.get(name, default)

    def hasCookie(this, name: str) -> bool:
        return name in this.cookies

    def session(this) -> Any:
        """The session, started by the `web` middleware group."""
        from venom.foundation.context import context

        session = context().get("session")
        if session is None:
            raise RuntimeError("This request has no session. Sessions run in the `web` middleware group; "
                               "routes/api.py has none.")
        return session

    def hasSession(this) -> bool:
        from venom.foundation.context import context

        return context().get("session") is not None

    def user(this, guard: str | None = None) -> "CurrentUser | None":
        """The logged-in user, from the default guard or the one named."""
        if "user" in this.attributes:
            return this.attributes["user"]
        from venom.auth import currentAuth

        return currentAuth().guard(guard).user()

    async def _userAsync(this, guard: str | None = None) -> "CurrentUser | None":
        if "user" in this.attributes:
            return this.attributes["user"]
        from venom.auth import currentAuth

        return await currentAuth().guard(guard).user()

    def hasValidSignature(this, absolute: bool = True, ignoreQuery: list[str] | None = None) -> bool:
        """True when this URL came from URL.signedRoute and has not expired."""
        from venom.routing.url_generator import UrlGenerator

        return UrlGenerator().hasValidSignature(this, absolute, ignoreQuery)

    def hasValidRelativeSignature(this, ignoreQuery: list[str] | None = None) -> bool:
        return this.hasValidSignature(False, ignoreQuery)

    def old(this, key: str | None = None, default: Any = None) -> Any:
        return this.session().getOldInput(key, default) if this.hasSession() else default

    def flash(this) -> None:
        this.session().flashInput(this.all())

    def flashOnly(this, *keys: str) -> None:
        this.session().flashInput(this.only(*keys))

    def flashExcept(this, *keys: str) -> None:
        this.session().flashInput(this.exclude(*keys))

    def userAgent(this) -> str | None:
        return this.header("user-agent")

    def route_(this) -> Any:
        from venom.foundation.context import context

        return context().get("route")

    def validate(this, rules: dict[str, Any], messages: dict[str, str] | None = None,
                 attributes: dict[str, str] | None = None) -> dict[str, Any]:
        """Validate the input against Laravel's rules. Returns only the validated fields; raises
        ValidationException, which becomes 422 JSON or a redirect back with the errors."""
        from venom_validator import Validator

        if this.isPrecognitive():
            from venom.http.precognition import PrecognitionPassed, precognitiveRules

            Validator(this.all(), precognitiveRules(this, rules), messages, attributes).validate()
            raise PrecognitionPassed()
        return Validator(this.all(), rules, messages, attributes).validate()

    async def _validateAsync(this, rules: dict[str, Any], messages: dict[str, str] | None = None,
                            attributes: dict[str, str] | None = None) -> dict[str, Any]:
        """validate() for an async action. Rules such as exists and unique query the database, so the
        check runs on a worker thread and the event loop stays free."""
        from venom.support.asynchronous import runSync

        return await runSync(this.validate, rules, messages, attributes)

    async def _validateWithBagAsync(this, errorBag: str, rules: dict[str, Any], messages: dict[str, str] | None = None,
                                   attributes: dict[str, str] | None = None) -> dict[str, Any]:
        """validateWithBag() for an async action, on a worker thread."""
        from venom.support.asynchronous import runSync

        return await runSync(this.validateWithBag, errorBag, rules, messages, attributes)

    def validateWithBag(this, errorBag: str, rules: dict[str, Any], messages: dict[str, str] | None = None,
                        attributes: dict[str, str] | None = None) -> dict[str, Any]:
        from venom_validator import Validator

        if this.isPrecognitive():
            from venom.http.precognition import PrecognitionPassed, precognitiveRules

            Validator(this.all(), precognitiveRules(this, rules), messages, attributes).validateWithBag(errorBag)
            raise PrecognitionPassed()
        return Validator(this.all(), rules, messages, attributes).validateWithBag(errorBag)
