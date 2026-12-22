"""The auth middleware, under Laravel's aliases.

    auth            somebody must be logged in (auth:api, auth:web,api try guards in order)
    auth.basic      HTTP Basic against the users table
    guest           nobody may be logged in (redirects to home)
    verified        the user's email must be verified
    can             can:update,post runs Gate.authorize('update', post)
    abilities       abilities:orders:read,orders:write    the token needs every ability
    ability         ability:orders:read,orders:write      the token needs one of them
    scopes / scope  the same two for Passport scopes
"""

from __future__ import annotations

from typing import Any, Callable

from venom_auth import AuthenticationException, AuthorizationException

from venom.auth import currentAuth
from venom.foundation.context import context
from venom.http.middleware import Middleware
from venom.http.response import redirect

HOME = "/home"


class Authenticate(Middleware):
    def handle(this, request: Any, next: Callable[[Any], Any], *guards: str) -> Any:
        this.authenticate(request, list(guards))
        return next(request)

    def authenticate(this, request: Any, guards: list[str]) -> None:
        auth = currentAuth()
        if not guards:
            guards = [None]
        for guardName in guards:
            if auth.guard(guardName).check():
                auth.shouldUse(guardName or auth.manager.getDefaultDriver())
                return
        this.unauthenticated(request, guards)

    def unauthenticated(this, request: Any, guards: list[str]) -> None:
        raise AuthenticationException("Unauthenticated.", [name or "web" for name in guards],
                                      None if request.expectsJson() else this.redirectTo(request))

    def redirectTo(this, request: Any) -> str | None:
        from venom.routing import Route

        login = Route.router.byName("login")
        return login.uri if login else "/login"


class AuthenticateWithBasicAuth(Middleware):
    def handle(this, request: Any, next: Callable[[Any], Any], guard: str | None = None, field: str = "email") -> Any:
        currentAuth().guard(guard or None).basic(field)
        return next(request)


class RedirectIfAuthenticated(Middleware):
    redirectTo = HOME

    def handle(this, request: Any, next: Callable[[Any], Any], *guards: str) -> Any:
        auth = currentAuth()
        for guardName in (list(guards) or [None]):
            if auth.guard(guardName or None).check():
                return redirect(this.homePath())
        return next(request)

    def homePath(this) -> str:
        """Where a logged-in user goes instead of a guest page: redirectTo when a subclass sets it,
        otherwise the route named dashboard or home."""
        if this.redirectTo != HOME:
            return this.redirectTo
        from venom.routing import Route

        for name in ("dashboard", "home"):
            route = Route.router.byName(name)
            if route is not None:
                return route.uri if route.uri.startswith("/") else "/" + route.uri
        return HOME


class EnsureEmailIsVerified(Middleware):
    def handle(this, request: Any, next: Callable[[Any], Any], redirectToRoute: str | None = None) -> Any:
        user = currentAuth().user()
        verified = user is not None and (not hasattr(user, "hasVerifiedEmail") or user.hasVerifiedEmail())
        if verified:
            return next(request)
        if request.expectsJson():
            raise AuthorizationException("Your email address is not verified.", status=403)
        from venom.routing import Route

        route = Route.router.byName(redirectToRoute or "verification.notice")
        return redirect(route.uri if route else "/email/verify")


class RequirePassword(Middleware):
    """password.confirm: ask for the password again before a sensitive page, unless the user
    typed it within auth.password_timeout seconds (three hours by default).

        Route.get('/billing', ...).middleware('auth', 'password.confirm')
        password.confirm:route.name,600     another confirm route, another timeout in seconds
    """

    def handle(this, request: Any, next: Callable[[Any], Any], redirectToRoute: str | None = None,
               passwordTimeoutSeconds: str | int | None = None) -> Any:
        import time

        from venom.auth.two_factor import passwordConfirmedAt
        from venom.support.config import config

        timeout = int(passwordTimeoutSeconds or config("auth.password_timeout") or 10800)
        # Whole seconds on both sides, as the confirmation is stored: a fractional now against a truncated
        # confirmation time ended the window up to a second early
        if int(time.time()) - passwordConfirmedAt(request) <= timeout:
            return next(request)
        if request.expectsJson():
            raise AuthorizationException("Password confirmation required.", status=423)
        from venom.routing import Route

        request.session().put("url.intended", request.fullUrl())
        route = Route.router.byName(redirectToRoute or "password.confirm")
        uri = route.uri if route else "/confirm-password"
        return redirect(uri if uri.startswith("/") else "/" + uri)


class Authorize(Middleware):
    """can:update,post   the second part names a route parameter (a bound model) or a class."""

    def handle(this, request: Any, next: Callable[[Any], Any], ability: str, *models: str) -> Any:
        arguments = [this.getModel(request, name) for name in models]
        currentAuth().gate().authorize(ability, arguments)
        return next(request)

    def getModel(this, request: Any, name: str) -> Any:
        bound = context().get("boundModels", {})
        if name in bound:
            return bound[name]
        if name in request.routeParams:
            return request.routeParams[name]
        return _importClass(name)


class CheckAbilities(Middleware):
    """abilities:a,b   every ability; the token comes from Sanctum or Passport."""

    needAll = True

    def handle(this, request: Any, next: Callable[[Any], Any], *abilities: str) -> Any:
        user = currentAuth().user()
        if user is None:
            raise AuthenticationException()
        token = _tokenOf(user)
        if token is None:
            raise AuthorizationException("This action needs an API token.")
        wanted = list(abilities)
        if this.needAll:
            missing = [ability for ability in wanted if not token.can(ability)]
            if missing:
                raise AuthorizationException(f"The token is missing the ability {missing[0]}.")
        elif wanted and not any(token.can(ability) for ability in wanted):
            raise AuthorizationException("The token has none of the required abilities.")
        return next(request)


class CheckForAnyAbility(CheckAbilities):
    needAll = False


def _tokenOf(user: Any) -> Any:
    for name in ("currentAccessToken", "token"):
        getter = getattr(user, name, None)
        if callable(getter):
            try:
                token = getter()
            except TypeError:
                continue
            if token is not None and hasattr(token, "can"):
                return token
    return None


def _importClass(path: str) -> Any:
    import importlib

    if "." not in path:
        from venom.auth import _kindModule

        for prefix in (_kindModule("models"),):
            try:
                module = importlib.import_module(f"{prefix}.{path}")
                return getattr(module, path)
            except (ModuleNotFoundError, AttributeError):
                continue
        return path
    modulePath, className = path.rsplit(".", 1)
    module = importlib.import_module(modulePath)
    return getattr(module, className)


ALIASES = {
    "auth": Authenticate,
    "auth.basic": AuthenticateWithBasicAuth,
    "guest": RedirectIfAuthenticated,
    "verified": EnsureEmailIsVerified,
    "password.confirm": RequirePassword,
    "can": Authorize,
    "abilities": CheckAbilities,
    "ability": CheckForAnyAbility,
    "scopes": CheckAbilities,
    "scope": CheckForAnyAbility,
}
