"""Global helpers, the Venom equivalent of Laravel's helpers.php."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NoReturn

if TYPE_CHECKING:
    from venom.auth.user_type import TypedAuthScope


def throw(exception: BaseException) -> NoReturn:
    """`throw(NotFound('...'))`, so a beginner never has to meet `raise`."""
    raise exception


def session(key: str | dict | None = None, default: Any = None) -> Any:
    """session() is the Session; session('key') reads; session({'key': value}) writes."""
    from venom.foundation.context import context

    current = context().get("session")
    if current is None:
        raise RuntimeError("No session on this request. Sessions run in the `web` middleware group.")
    if key is None:
        return current
    if isinstance(key, dict):
        current.put(key)
        return None
    return current.get(key, default)


def auth(guard: str | None = None) -> "TypedAuthScope":
    """auth() is the request's Auth; auth('api') is one guard. Typed so auth().user() is the app's User."""
    from venom.auth import currentAuth

    scope = currentAuth()
    return scope.guard(guard) if guard else scope


def cookie(name: str | None = None, value: str | None = None, minutes: int | None = None) -> Any:
    from venom.foundation.context import context
    from venom.http.cookies import CookieJar

    jar = context().get("cookies")
    if jar is None:
        jar = CookieJar(context().request)
        context().set("cookies", jar)
    if name is None:
        return jar
    if value is None:
        return jar.get(name)
    return jar.make(name, value, minutes)


def csrf_token() -> str:
    from venom.foundation.context import context

    current = context().get("session")
    return current.token() if current is not None else ""


def csrf_field() -> str:
    return f'<input type="hidden" name="_token" value="{csrf_token()}">'


def method_field(method: str) -> str:
    return f'<input type="hidden" name="_method" value="{method.upper()}">'


def old(key: str | None = None, default: Any = None) -> Any:
    from venom.foundation.context import context

    current = context().get("session")
    return current.getOldInput(key, default) if current is not None else default


def bcrypt(value: str) -> str:
    """Laravel's bcrypt() helper: a hash with the configured driver."""
    from venom_auth import Hash

    return Hash.make(value)


def back(fallback: str = "/", status: int = 302) -> Any:
    from venom.http.response import back as redirectBack

    return redirectBack(fallback, status)


def route(name: str, params: dict | Any = None, absolute: bool = True) -> str:
    """The URL of a named route: https://example.com/posts/1, on the host the visitor is on, or APP_URL
    outside a request. route(name, params, False) is the path only: /posts/1."""
    from venom.routing import Route
    from venom.routing.url_generator import UrlGenerator

    if params is not None and not isinstance(params, dict):
        from venom.routing.route import parameterNames

        definition = Route.router.byName(name)
        names = parameterNames(definition.uri) if definition else []
        # The model itself, so a {post:slug} route fills in the slug rather than the id
        params = {names[0]: params} if names else {}
    path = Route.router.url(name, params)
    if not absolute or path.startswith(("http://", "https://")):
        return path
    return UrlGenerator().root().rstrip("/") + path


def url(path: str = "") -> str:
    """url('posts') is an absolute URL; url() is the base URL, and url().previous(), url().current()
    and the rest of the URL generator work on it."""
    from venom.routing.url_generator import UrlString
    from venom.support.config import config

    if path.startswith(("http://", "https://", "//", "mailto:", "tel:")):
        return path
    base = str(config("app.url") or "").rstrip("/")
    return f"{base}/{path.lstrip('/')}" if path else UrlString(base)


def class_basename(value: Any) -> str:
    """The class name without its module: class_basename(comment.commentable) is 'Post'."""
    target = value if isinstance(value, type) else type(value)
    return target.__name__


# URLs ------------------------------------------------------------------------------------------------

def asset(path: str) -> str:
    """The URL of a file in public/. ASSET_URL (app.asset_url) wins when set, so assets can come from a CDN."""
    from venom.support.config import config

    base = str(config("app.asset_url") or config("app.url") or "").rstrip("/")
    return f"{base}/{path.lstrip('/')}"


def to_route(name: str, params: dict | Any = None, status: int = 302) -> Any:
    """A redirect to a named route: `return to_route('posts.show', {'post': post.id})`."""
    from venom.http.response import Redirector

    return Redirector().route(name, params, status)


# Paths -----------------------------------------------------------------------------------------------

def _application() -> Any:
    from venom.foundation.application import Application

    return Application.current()


def base_path(path: str = "") -> str:
    """The project's root folder, or a path inside it."""
    return str(_application().path(path) if path else _application().basePath)


def app_path(path: str = "") -> str:
    return str(_application().appPath(path) if path else _application().appPath())


def config_path(path: str = "") -> str:
    return str(_application().configPath(path) if path else _application().configPath())


def database_path(path: str = "") -> str:
    return str(_application().databasePath(path) if path else _application().databasePath())


def lang_path(path: str = "") -> str:
    return str(_application().path("lang", path) if path else _application().path("lang"))


def public_path(path: str = "") -> str:
    return str(_application().publicPath(path) if path else _application().publicPath())


def resource_path(path: str = "") -> str:
    return str(_application().resourcePath(path) if path else _application().resourcePath())


def storage_path(path: str = "") -> str:
    return str(_application().storagePath(path) if path else _application().storagePath())


# The application and the request ---------------------------------------------------------------------

def app() -> Any:
    """The Application: app().storagePath('logs'), app().basePath, app().isLocale('en')."""
    return _application()


def request(key: str | None = None, default: Any = None) -> Any:
    """request() is the current request; request('email') reads one input."""
    from venom.foundation.context import context

    current = context().request
    if key is None:
        return current
    return current.input(key, default) if current is not None else default


# Values ----------------------------------------------------------------------------------------------

def blank(value: Any) -> bool:
    """True for None, a string of only whitespace and an empty collection. 0 and False are not blank."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, (bool, int, float)):
        return False
    if hasattr(value, "isEmpty"):
        return bool(value.isEmpty())
    try:
        return len(value) == 0
    except TypeError:
        return False


def filled(value: Any) -> bool:
    """The opposite of blank."""
    return not blank(value)


def value(target: Any, *arguments: Any) -> Any:
    """The value itself, or what it returns when it is callable."""
    return target(*arguments) if callable(target) else target


def with_(target: Any, callback: Any = None) -> Any:
    """The value, or what the callback returns when given it. Named with_ because `with` is a keyword."""
    return callback(target) if callback is not None else target


class _Optional:
    """What optional() wraps None in: every attribute, call and item of it is None too."""

    def __init__(this, target: Any) -> None:
        this._target = target

    def __getattr__(this, name: str) -> Any:
        return None if this._target is None else getattr(this._target, name, None)

    def __getitem__(this, key: Any) -> Any:
        if this._target is None:
            return None
        try:
            return this._target[key]
        except (KeyError, IndexError, TypeError):
            return None

    def __bool__(this) -> bool:
        return this._target is not None


def optional(target: Any, callback: Any = None) -> Any:
    """optional(user).address reads an attribute without failing when user is None.
    With a callback, it runs only when the value is not None."""
    if callback is not None:
        return None if target is None else callback(target)
    return _Optional(target)


class _HigherOrderTap:
    """tap(value) without a callback: call any method on it and get the value back, not the method's result."""

    def __init__(this, target: Any) -> None:
        this._target = target

    def __getattr__(this, name: str) -> Any:
        method = getattr(this._target, name)

        def call(*arguments: Any, **keywords: Any) -> Any:
            method(*arguments, **keywords)
            return this._target

        return call


def tap(target: Any, callback: Any = None) -> Any:
    """Run the callback with the value, then return the value: `return tap(user, lambda user: user.save())`."""
    if callback is None:
        return _HigherOrderTap(target)
    callback(target)
    return target


def retry(times: int | list[int], callback: Any, sleepMilliseconds: int | Any = 0, when: Any = None) -> Any:
    """Run the callback until it stops raising, at most `times` attempts, and return what it returns.

    The callback receives the attempt number, from 1. `times` may be a list of waits in
    milliseconds, one per retry. `sleepMilliseconds` may be a function of the attempt. `when`
    decides from the exception whether to try again; the last exception is raised."""
    import time

    waits = list(times) if isinstance(times, (list, tuple)) else None
    attempts = len(waits) + 1 if waits is not None else int(times)
    attempt = 0
    while True:
        attempt += 1
        try:
            return callback(attempt)
        except Exception as error:  # noqa: BLE001  (any exception may be worth another try)
            if attempt >= attempts or (when is not None and not when(error)):
                raise
            if waits is not None:
                wait = waits[attempt - 1]
            else:
                wait = sleepMilliseconds(attempt, error) if callable(sleepMilliseconds) else sleepMilliseconds
            if wait:
                time.sleep(wait / 1000)


def rescue(callback: Any, rescueValue: Any = None, report: Any = True) -> Any:
    """Run the callback; when it raises, report the exception and return the rescue value instead.
    The rescue value may be a function of the exception. `report` may be a function of it too."""
    try:
        return callback()
    except Exception as error:  # noqa: BLE001  (rescue is for catching anything)
        shouldReport = report(error) if callable(report) else report
        if shouldReport:
            globals()["report"](error)
        return rescueValue(error) if callable(rescueValue) else rescueValue


def report(exception: BaseException | str) -> None:
    """Send an exception to the exception handler, as an unhandled one would be, and carry on.
    The handler's dontReport list, report callbacks and levels apply (bootstrap/app.py withExceptions)."""
    from venom.log import Log

    if isinstance(exception, str):
        Log.error(exception)
        return
    from venom.foundation.exceptions import currentExceptions

    handler = currentExceptions()
    if handler is not None:
        handler.reportException(exception)
        return
    Log.error(f"{type(exception).__name__}: {exception}", {"exception": exception})


def report_if(condition: Any, exception: BaseException | str) -> None:
    """report() when the condition holds."""
    if value(condition):
        report(exception)


def report_unless(condition: Any, exception: BaseException | str) -> None:
    """report() unless the condition holds."""
    if not value(condition):
        report(exception)


def info(message: Any, context: dict[str, Any] | None = None) -> None:
    """Write an info message to the log."""
    from venom.log import Log

    Log.info(message, context)


def logger(message: Any = None, context: dict[str, Any] | None = None) -> Any:
    """logger('message') writes a debug message; logger() returns the Log facade."""
    from venom.log import Log

    if message is None:
        return Log
    Log.debug(message, context)
    return None


# More of Laravel's helpers ---------------------------------------------------------------------------

def e(value: Any, doubleEncode: bool = True) -> str:
    """HTML-escape a value, as {{ }} does in a Fang view."""
    import html

    if hasattr(value, "toHtml"):
        return value.toHtml()
    text = "" if value is None else str(value)
    if not doubleEncode:
        text = html.unescape(text)
    return html.escape(text, quote=True)


def throw_if(condition: Any, exception: BaseException | type, *arguments: Any) -> Any:
    """Raise the exception when the condition is truthy; otherwise return the condition."""
    if value(condition):
        raise exception(*arguments) if isinstance(exception, type) else exception
    return condition


def throw_unless(condition: Any, exception: BaseException | type, *arguments: Any) -> Any:
    """Raise the exception when the condition is falsy; otherwise return the condition."""
    if not value(condition):
        raise exception(*arguments) if isinstance(exception, type) else exception
    return condition


def transform(target: Any, callback: Any, default: Any = None) -> Any:
    """Run the callback on a filled value; a blank one gives the default (called when callable)."""
    if filled(target):
        return callback(target)
    return default(target) if callable(default) else default


def when(condition: Any, result: Any, default: Any = None) -> Any:
    """The result when the condition holds, otherwise the default; either may be a callable."""
    condition = value(condition)
    if condition:
        return result(condition) if callable(result) else result
    return default(condition) if callable(default) else default


def literal(**values: Any) -> Any:
    """An object from keyword arguments: literal(name='Venom', version=1).name"""
    from types import SimpleNamespace

    return SimpleNamespace(**values)


def once(callback: Any) -> Any:
    """Run the callback once per call site and remember the result, as Laravel's once() does:

        def currentTeam():
            return once(lambda: Team.find(auth().user().team_id))

    Inside a request the memory lasts for that request; outside one it lasts for the process."""
    import inspect

    caller = inspect.stack()[1]
    callSite = (caller.filename, caller.lineno)
    store = _onceStore()
    if callSite not in store:
        store[callSite] = callback()
    return store[callSite]


def _onceStore() -> dict[Any, Any]:
    from venom.foundation.context import context

    current = context()
    store = current.get("once")
    if store is None:
        store = {}
        current.set("once", store)
    return store


def object_get(target: Any, key: str | None, default: Any = None) -> Any:
    """Read a dotted path of attributes: object_get(order, 'customer.address.city')."""
    if key is None or key == "":
        return target
    for segment in key.split("."):
        if target is None or not hasattr(target, segment):
            return value(default)
        target = getattr(target, segment)
    return target


def secure_url(path: str = "") -> str:
    """url(), always on https."""
    built = url(path)
    return "https://" + built.split("://", 1)[1] if "://" in built else built


def secure_asset(path: str) -> str:
    """asset(), always on https."""
    built = asset(path)
    return "https://" + built.split("://", 1)[1] if "://" in built else built


def windows_os() -> bool:
    import os

    return os.name == "nt"


def policy(target: Any) -> Any:
    """The policy registered for a model, or for its class."""
    from venom_auth.manager import manager

    return manager.gate.getPolicyFor(target)


def dump(*values: Any) -> Any:
    """Print the values, readable, and carry on. Returns the first value, so it can wrap an expression."""
    import pprint

    for item in values:
        pprint.pprint(_dumpable(item), width=110, sort_dicts=False)
    return values[0] if values else None


def dd(*values: Any) -> NoReturn:
    """Dump the values and stop. In a request the response shows them; elsewhere the process exits."""
    from venom.foundation.context import context

    if context().request is not None:
        raise DumpAndDie(values)
    dump(*values)
    raise SystemExit(1)


class DumpAndDie(Exception):
    """Raised by dd() inside a request; the framework answers with the dumped values."""

    def __init__(this, values: tuple[Any, ...]) -> None:
        super().__init__("dd()")
        this.values = values

    def render(this, request: Any) -> Any:
        import html
        import pprint

        from starlette.responses import HTMLResponse, JSONResponse

        dumped = [_dumpable(item) for item in this.values]
        if request is not None and request.expectsJson():
            return JSONResponse(dumped if len(dumped) != 1 else dumped[0], status_code=500)
        blocks = "".join(f"<pre style=\"background:#18171b;color:#ff8400;padding:12px;border-radius:6px;"
                         f"white-space:pre-wrap;font:13px/1.5 monospace\">{html.escape(pprint.pformat(item, width=110, sort_dicts=False))}</pre>"
                         for item in dumped)
        return HTMLResponse(f"<!doctype html><html><body style=\"margin:16px\">{blocks}</body></html>", status_code=500)


def _dumpable(item: Any) -> Any:
    """Models, collections and resources show their data, not their object address."""
    for method in ("toArray", "toDict", "all"):
        if hasattr(item, method) and not isinstance(item, (dict, list, str)):
            try:
                return getattr(item, method)()
            except TypeError:
                continue
    return item
