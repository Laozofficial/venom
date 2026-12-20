"""Authentication in a Venom app: venom-auth wired to the request, the session and the routes.

    from venom import Auth, Gate, Hash, Password

    Auth.attempt(request.only('email', 'password'))
    Auth.user()
    Route.get('/dashboard', ...).middleware('auth')
    Route.post('/posts/{post}', ...).middleware('can:update,post')

config/auth.py, config/hashing.py and config/services.py have Laravel's shape; a project
without them gets a `web` session guard over app.Models.User.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from venom_auth import Auth as BaseAuth
from venom_auth import Hash, Socialite
from venom_auth.manager import AuthManager, RequestAuth, manager
from venom_auth.socialite import socialite

from venom.foundation.context import context
from venom.support.config import config

if TYPE_CHECKING:
    from venom.auth.user_type import CurrentUser, TypedAuthScope


def currentAuth() -> RequestAuth:
    """This request's auth scope. Outside a request, one that knows no request."""
    requestContext = context()
    scope = requestContext.get("auth")
    if scope is None:
        scope = RequestAuth(manager, requestContext.request, requestContext.get("session"), requestContext.get("cookies"))
        requestContext.set("auth", scope)
    return scope


def bootAuth(app: Any) -> AuthManager:
    """Called by the application at boot."""
    from venom.database import connectionResolver

    Hash.configure(config("hashing") or {})
    settings = config("auth")
    if not isinstance(settings, dict) or not settings.get("guards"):
        settings = defaultConfig(app)
    manager.configure(settings)
    manager.useResolver(currentAuth)
    manager.modelResolver = importModel
    manager.connectionResolver = connectionResolver("The database user provider and password resets")
    manager.passwords.connectionResolver = manager.connectionResolver
    manager.gate.guessPolicyNamesUsing(guessPolicy)
    manager.gate.userResolver = lambda: currentAuth().user()
    BaseAuth.resolver = staticmethod(currentAuth)

    services = config("services")
    socialite.configure(services if isinstance(services, dict) else {})
    socialite.requestResolver = lambda: (context().request, context().get("session"))
    socialite.urlResolver = absoluteUrl

    configurePassport()
    return manager


def configurePassport() -> None:
    """Passport signs with the app key and finds users through the auth config. It keeps its
    tokens through VenomORM models, so an app without venomorm has no Passport to configure."""
    try:
        from venom_auth import Passport
    except ImportError:
        return
    import venom.auth.passport_routes  # noqa: F401  (adds Passport.routes())

    appKey = config("app.key")
    if appKey:
        Passport.useKey(appKey)
    Passport.usersResolver = lambda: manager.createUserProvider()


def defaultConfig(app: Any) -> dict[str, Any]:
    hasUserModel = app.pathFor("models", "User.py").is_file()
    provider = {"driver": "model", "model": app.moduleFor("models", "User")} if hasUserModel else {"driver": "array", "users": []}
    return {
        "defaults": {"guard": "web", "passwords": "users"},
        "guards": {"web": {"driver": "session", "provider": "users"}},
        "providers": {"users": provider},
        "passwords": {"users": {"provider": "users", "table": "password_reset_tokens", "expire": 60, "throttle": 60}},
    }


def importModel(path: str) -> type:
    className = path.rsplit(".", 1)[-1]
    try:
        module = importlib.import_module(path)
        found = getattr(module, className, None)
    except ModuleNotFoundError:
        module = importlib.import_module(path.rsplit(".", 1)[0])
        found = getattr(module, className, None)
    if found is None:
        raise ImportError(f"config/auth.py names the model {path}, but no class {className} was found. "
                          f"Expected {path.replace('.', '/')}.py to define it.")
    return found


def _kindModule(kind: str) -> str:
    """The app's module for a kind of class, or Laravel's when no project is around."""
    from venom.support.paths import DEFAULT_PATHS, moduleFor
    from venom.support.project import NotAProject

    try:
        return moduleFor(kind)
    except NotAProject:
        return DEFAULT_PATHS[kind].replace("/", ".")


def guessPolicy(modelClass: type) -> type | None:
    """app.Models.Post is checked by app.Policies.PostPolicy, as in Laravel. The policies folder
    comes from [tool.venom.paths], so a moved folder is still found."""
    name = f"{modelClass.__name__}Policy"
    policies = _kindModule("policies")
    for modulePath in (f"{policies}.{name}", policies):
        try:
            module = importlib.import_module(modulePath)
        except ModuleNotFoundError:
            continue
        found = getattr(module, name, None)
        if found is not None:
            return found
    return None


def absoluteUrl(url: str) -> str:
    if not url or "://" in url:
        return url
    base = str(config("app.url") or "").rstrip("/")
    return f"{base}/{url.lstrip('/')}"


class Auth(BaseAuth):
    """The facade, plus `Auth.routes()` for the login scaffolding `make:auth` writes."""

    resolver = staticmethod(currentAuth)

    if TYPE_CHECKING:
        # Seen by type checkers only: the facade forwards these at run time.
        @classmethod
        def user(cls) -> CurrentUser | None: ...

        @classmethod
        def id(cls) -> Any: ...

        @classmethod
        def check(cls) -> bool: ...

        @classmethod
        def guard(cls, name: str | None = None) -> TypedAuthScope: ...

    @classmethod
    def routes(cls, register: bool = True, reset: bool = True, verify: bool = False, logout: bool = True,
               confirm: bool = False, twoFactor: bool = False) -> None:
        from venom.routing import Route

        controllers = _kindModule("controllers") + ".Auth"
        Route.get("/login", f"{controllers}.LoginController@showLoginForm").name("login").middleware("guest")
        Route.post("/login", f"{controllers}.LoginController@login").middleware("guest")
        if logout:
            Route.post("/logout", f"{controllers}.LoginController@logout").name("logout")
        if register:
            Route.get("/register", f"{controllers}.RegisterController@showRegistrationForm").name("register").middleware("guest")
            Route.post("/register", f"{controllers}.RegisterController@register").middleware("guest")
        if reset:
            Route.get("/forgot-password", f"{controllers}.ForgotPasswordController@showLinkRequestForm").name("password.request").middleware("guest")
            Route.post("/forgot-password", f"{controllers}.ForgotPasswordController@sendResetLinkEmail").name("password.email").middleware("guest")
            Route.get("/reset-password/{token}", f"{controllers}.ResetPasswordController@showResetForm").name("password.reset").middleware("guest")
            Route.post("/reset-password", f"{controllers}.ResetPasswordController@reset").name("password.update").middleware("guest")
        if confirm:
            cls.confirmPasswordRoutes()
        if twoFactor:
            cls.twoFactorRoutes()
        if verify:
            Route.get("/email/verify", f"{controllers}.VerificationController@show").name("verification.notice").middleware("auth")
            Route.get("/email/verify/{id}/{hash}", f"{controllers}.VerificationController@verify").name("verification.verify").middleware("auth")
            Route.post("/email/verification-notification", f"{controllers}.VerificationController@resend").name("verification.send").middleware("auth")


    @classmethod
    def confirmPasswordRoutes(cls) -> None:
        """The page that asks for the password again, for the password.confirm middleware."""
        from venom.routing import Route

        controller = _kindModule("controllers") + ".Auth.ConfirmPasswordController"
        Route.get("/confirm-password", f"{controller}@show").name("password.confirm").middleware("auth")
        Route.post("/confirm-password", f"{controller}@store").middleware("auth", "throttle:6,1")

    @classmethod
    def twoFactorRoutes(cls) -> None:
        """The code form at login, and the settings page where a user turns two-factor on and off."""
        from venom.routing import Route

        controllers = _kindModule("controllers") + ".Auth"
        challenge = f"{controllers}.TwoFactorChallengeController"
        settings = f"{controllers}.TwoFactorController"
        Route.get("/two-factor-challenge", f"{challenge}@show").name("two-factor.login").middleware("guest")
        Route.post("/two-factor-challenge", f"{challenge}@store").middleware("guest", "throttle:5,1")
        Route.get("/user/two-factor", f"{settings}@show").name("two-factor.settings").middleware("auth")
        Route.post("/user/two-factor", f"{settings}@store").name("two-factor.enable").middleware("auth", "password.confirm")
        Route.post("/user/two-factor/confirm", f"{settings}@confirm").name("two-factor.confirm").middleware("auth")
        Route.post("/user/two-factor/recovery-codes", f"{settings}@regenerate").name("two-factor.recovery-codes").middleware("auth", "password.confirm")
        Route.delete("/user/two-factor", f"{settings}@destroy").name("two-factor.disable").middleware("auth", "password.confirm")


# Async: the auth calls that reach the database, the session or a password hash have awaited versions,
# `await Auth.attemptAsync(credentials)`, `await Gate.authorizeAsync('update', post)`,
# `await Hash.makeAsync(password)`. Each runs its sync call on a worker thread, which sees this request's
# context, so the event loop never waits for a query, a policy or a slow hash.

def _onWorkerThread(name: str) -> Any:
    async def method(this: Any, *args: Any, **kwargs: Any) -> Any:
        from venom.support.asynchronous import runSync

        return await runSync(getattr(this, name), *args, **kwargs)

    method.__name__ = method.__qualname__ = name + "Async"
    method.__doc__ = f"{name}() for async code, on a worker thread."
    return method


def _teachAsync() -> None:
    from venom_auth.access import Gate as GateClass
    from venom_auth.authenticatable import Authorizable
    from venom_auth.guards import Guard, StatefulGuard
    from venom_auth.hashing import Hasher, HashManager
    from venom_auth.passwords import PasswordBroker

    signIn = ["attempt", "attemptWhen", "once", "login", "loginUsingId", "onceUsingId", "logout",
              "logoutCurrentDevice", "logoutOtherDevices"]
    taught = {
        GateClass: ["allows", "denies", "check", "any", "none", "authorize", "inspect", "raw"],
        Authorizable: ["can", "canAny", "cant", "cannot"],
        Guard: ["user", "check", "guest", "id", "authenticate", "validate"],
        StatefulGuard: signIn,
        RequestAuth: ["user", "check", "guest", "id", "validate"] + signIn,
        Hasher: ["make", "check", "needsRehash"],
        HashManager: ["make", "check", "needsRehash"],
        PasswordBroker: ["sendResetLink", "reset"],
    }
    for owner, names in taught.items():
        for name in names:
            if hasattr(owner, name) and not hasattr(owner, name + "Async"):
                setattr(owner, name + "Async", _onWorkerThread(name))


_teachAsync()


__all__ = ["Auth", "bootAuth", "currentAuth", "defaultConfig", "guessPolicy", "importModel"]
