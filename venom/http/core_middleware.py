"""The middleware the framework ships in the `web` group: sessions and CSRF."""

from __future__ import annotations

import fnmatch
from typing import Any, Callable

from venom.foundation.context import context
from venom.http.exceptions import TokenMismatchException
from venom.http.middleware import Middleware


class StartSession(Middleware):
    """Load the session named by the cookie before the route, save it and set the cookie after."""

    def handle(this, request: Any, next: Callable[[Any], Any]) -> Any:
        session = this.startSession(request)
        try:
            response = next(request)
        finally:
            # Validation and authorization failures leave the pipeline as exceptions, and the
            # errors they flashed must still reach the next request, so the session is saved
            # and its cookie queued whether or not the action returned.
            this.saveSession(request, session)
        return response

    async def handleAsync(this, request: Any, next: Callable[[Any], Any]) -> Any:
        """The same for an async route: the session store is read and written on a worker thread,
        and the event loop is free while the action runs."""
        from venom.support.asynchronous import runSync

        session = await runSync(this.startSession, request)
        try:
            response = await next(request)
        finally:
            await runSync(this.saveSession, request, session)
        return response

    def startSession(this, request: Any) -> Any:
        from venom.foundation.application import Application

        sessions = Application.current().sessions
        session = sessions.fromRequest(request)
        requestContext = context()
        requestContext.set("session", session)
        auth = requestContext.get("auth")
        if auth is not None:
            auth.session = session
        if sessions.shouldCollectGarbage():
            session.store.gc(sessions.lifetime)
        return session

    def saveSession(this, request: Any, session: Any) -> None:
        from venom.foundation.application import Application

        sessions = Application.current().sessions
        if request.isMethod("GET") and not request.ajax() and not request.wantsJson():
            session.setPreviousUrl(request.fullUrl())
        session.save()
        cookies = context().get("cookies")
        if cookies is not None:
            cookies.queue(sessions.cookieName, sessions.cookieValue(session),
                          None if sessions.expireOnClose else sessions.lifetime,
                          path=sessions.path, domain=sessions.domain, secure=sessions.secure,
                          httpOnly=sessions.httpOnly, sameSite=sessions.sameSite)


class VerifyCsrfToken(Middleware):
    """Every state-changing form post must carry the session's token: `@csrf` in the form, or the
    X-CSRF-TOKEN / X-XSRF-TOKEN header for JavaScript. URIs in `exclude` are skipped."""

    exclude: list[str] = []
    addHttpCookie = True

    def handle(this, request: Any, next: Callable[[Any], Any]) -> Any:
        if this.isReading(request) or this.runningUnitTests() or this.inExceptArray(request) or this.tokensMatch(request):
            response = next(request)
            if this.addHttpCookie:
                this.addCookieToResponse(request)
            return response
        raise TokenMismatchException()

    async def handleAsync(this, request: Any, next: Callable[[Any], Any]) -> Any:
        if this.isReading(request) or this.runningUnitTests() or this.inExceptArray(request) or this.tokensMatch(request):
            response = await next(request)
            if this.addHttpCookie:
                this.addCookieToResponse(request)
            return response
        raise TokenMismatchException()

    def runningUnitTests(this) -> bool:
        """Laravel skips CSRF checks under phpunit; Venom skips them when APP_ENV is testing."""
        from venom.support.config import config

        return str(config("app.env")) == "testing"

    def isReading(this, request: Any) -> bool:
        return request.method in ("HEAD", "GET", "OPTIONS")

    def inExceptArray(this, request: Any) -> bool:
        from venom.http.middleware import registeredExclusions

        path = request.path.strip("/")
        patterns = list(this.exclude) + registeredExclusions("validateCsrfTokens")
        return any(fnmatch.fnmatch(path, pattern.strip("/")) for pattern in patterns)

    def tokensMatch(this, request: Any) -> bool:
        import hmac

        session = context().get("session")
        if session is None:
            return True
        token = this.getTokenFromRequest(request)
        return bool(token) and hmac.compare_digest(str(session.token()), str(token))

    def getTokenFromRequest(this, request: Any) -> str | None:
        token = request.input("_token") or request.header("x-csrf-token")
        if not token:
            token = request.header("x-xsrf-token")
        return token

    def addCookieToResponse(this, request: Any) -> None:
        session = context().get("session")
        cookies = context().get("cookies")
        if session is None or cookies is None:
            return
        from venom.foundation.application import Application

        sessions = Application.current().sessions
        cookies.queue("XSRF-TOKEN", session.token(), sessions.lifetime, path=sessions.path, domain=sessions.domain,
                      secure=sessions.secure, httpOnly=False, sameSite=sessions.sameSite)


class EncryptCookies(Middleware):
    """Every cookie is encrypted with the app key on the way out and decrypted on the way in, as
    Laravel's EncryptCookies does. A cookie that does not decrypt (written before encryption was on,
    or tampered with) is treated as absent. Names in `exclude` stay plain text.

    The session cookie and XSRF-TOKEN are left plain: the session id is already signed with the
    app key, and XSRF-TOKEN must be readable by JavaScript.

        app.middleware.encryptCookies(exclude=['theme'])
    """

    exclude: list[str] = []

    def handle(this, request: Any, next: Callable[[Any], Any]) -> Any:
        encrypter = this._encrypter()
        if encrypter is None:
            return next(request)
        key = this.decryptRequestCookies(request, encrypter)
        response = next(request)
        return this.encryptResponseCookies(response, encrypter, key)

    async def handleAsync(this, request: Any, next: Callable[[Any], Any]) -> Any:
        encrypter = this._encrypter()
        if encrypter is None:
            return await next(request)
        key = this.decryptRequestCookies(request, encrypter)
        response = await next(request)
        return this.encryptResponseCookies(response, encrypter, key)

    def decryptRequestCookies(this, request: Any, encrypter: Any) -> bytes:
        """Decrypt the request's cookies in place, and have the jar encrypt the ones it queues."""
        key = encrypter.getKey()
        for name, value in list(request.cookies.items()):
            if this.isDisabled(name):
                continue
            decrypted = this.decryptValue(name, value, encrypter, key)
            if decrypted is None:
                del request.cookies[name]
            else:
                request.cookies[name] = decrypted
        cookies = context().get("cookies")
        if cookies is not None:
            cookies.encrypter = lambda name, value: value if this.isDisabled(name) else this.encryptValue(name, value, encrypter, key)
        return key

    def isDisabled(this, name: str) -> bool:
        from venom.foundation.application import Application

        from venom.http.middleware import registeredExclusions

        if name in this.exclude or name == "XSRF-TOKEN" or name in registeredExclusions("encryptCookies"):
            return True
        try:
            sessions = Application.current().sessions
        except RuntimeError:
            sessions = None
        return sessions is not None and name == sessions.cookieName

    @staticmethod
    def _encrypter() -> Any:
        from venom.encryption import Crypt
        from venom.support.config import config

        if not config("app.key"):
            return None
        try:
            return Crypt.encrypter()
        except Exception:  # noqa: BLE001  (an unusable key leaves cookies as they are, like the signer)
            return None

    @staticmethod
    def encryptValue(name: str, value: str, encrypter: Any, key: bytes) -> str:
        from venom.http.cookies import cookieValuePrefix

        return encrypter.encryptString(cookieValuePrefix(name, key) + str(value))

    @staticmethod
    def decryptValue(name: str, value: str, encrypter: Any, key: bytes) -> str | None:
        from venom.http.cookies import cookieValuePrefix

        try:
            plain = encrypter.decryptString(value)
        except Exception:  # noqa: BLE001  (undecryptable means absent, as in Laravel)
            return None
        prefix = cookieValuePrefix(name, key)
        if not plain.startswith(prefix):
            return None
        return plain[len(prefix):]

    def encryptResponseCookies(this, response: Any, encrypter: Any, key: bytes) -> Any:
        """Cookies the action set on the response itself, not through the jar."""
        rawHeaders = getattr(response, "raw_headers", None)
        if not rawHeaders:
            return response
        from http.cookies import SimpleCookie

        changed = []
        for headerName, headerValue in rawHeaders:
            if headerName.lower() != b"set-cookie":
                changed.append((headerName, headerValue))
                continue
            parsed = SimpleCookie()
            try:
                parsed.load(headerValue.decode("latin-1"))
            except Exception:  # noqa: BLE001
                changed.append((headerName, headerValue))
                continue
            for name, morsel in parsed.items():
                if morsel.value and not this.isDisabled(name):
                    encrypted = this.encryptValue(name, morsel.value, encrypter, key)
                    morsel.set(name, encrypted, encrypted)
                changed.append((headerName, morsel.OutputString().encode("latin-1")))
        response.raw_headers = changed
        return response


class ValidateSignature(Middleware):
    """The `signed` middleware: a 403 unless the URL carries a valid signature (and has not expired).
    `signed:relative` checks a signature made with absolute=False."""

    exclude: list[str] = []

    def handle(this, request: Any, next: Callable[[Any], Any], *parameters: str) -> Any:
        from venom.http.exceptions import InvalidSignatureException
        from venom.routing.url_generator import UrlGenerator

        from venom.http.middleware import registeredExclusions

        relative = "relative" in parameters
        ignored = list(this.exclude) + registeredExclusions("validateSignatures")
        if UrlGenerator().hasValidSignature(request, absolute=not relative, ignoreQuery=ignored):
            return next(request)
        raise InvalidSignatureException()
