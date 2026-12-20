"""`view('posts.index', {'posts': posts})`, rendered by Fang.

Templates live in resources/views as <name>.fang.html and are compiled to Python by
venom-fang (https://github.com/Laozofficial/venom-fang), Venom's illuminate/view.
Compiled templates are cached in storage/framework/views when that folder exists.

    from venom import Fang
    Fang.directive('money', lambda expression: f"__e(f'NGN {{{expression}:,.2f}}')")
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from starlette.responses import HTMLResponse

from fang import Fang as FangFactory
from fang import View as FangView

from venom.support.config import config
from venom.support.awaitable import syncCode

Fang = FangFactory()
Fang.environment = lambda: str(config("app.env", "production"))
Fang.errors = lambda: _errorsFromContext()
Fang.csrfToken = lambda: _tokenFromContext()
Fang.authCheck = lambda *guard: _userFromContext() is not None
Fang.gateCheck = lambda method, abilities, arguments: _gateCheck(method, abilities, arguments)
Fang.sessionValue = lambda key: _sessionValue(key)
Fang.translate = lambda key, replace=None, locale=None: _translate(key, replace, locale)
Fang.translateChoice = lambda key, number, replace=None, locale=None: _translateChoice(key, number, replace, locale)
Fang.vite = lambda entryPoints=None, buildDirectory=None: _vite()(entryPoints, buildDirectory)
Fang.viteReactRefresh = lambda: _vite().reactRefresh()


def _gateCheck(method: str, abilities: Any, arguments: list) -> bool:
    """@can / @cannot / @canany ask the Gate, about the logged-in user, as Blade does."""
    from venom_auth import Gate

    return bool(getattr(Gate, method)(abilities, arguments))


def _sessionValue(key: str) -> Any:
    """@session('status'): the value the session holds, None when it has none."""
    current = _context()
    session = current.get("session") if current is not None else None
    return session.get(key) if session is not None else None


def _translate(key: str, replace: dict[str, Any] | None, locale: str | None) -> Any:
    from venom.translation import __

    return __(key, replace or {}, locale)


def _translateChoice(key: str, number: Any, replace: dict[str, Any] | None, locale: str | None) -> Any:
    from venom.translation import trans_choice

    return trans_choice(key, number, replace or {}, locale)


def _vite() -> Any:
    from venom.foundation.vite import Vite

    return Vite


def _shareHelpers() -> None:
    """Templates call the same helpers controllers do: session('status'), old('email'), auth().user(), route('home')."""
    from venom.support import helpers

    Fang.share({name: getattr(helpers, name) for name in (
        "session", "auth", "old", "csrf_token", "csrf_field", "method_field", "route", "url",
        "asset", "class_basename", "blank", "filled", "optional")})
    Fang.share("config", config)
    from venom.translation import __, trans, trans_choice

    Fang.share({"__": __, "trans": trans, "trans_choice": trans_choice})
    # {{ Vite.asset('resources/images/logo.png') }} in any view, as Laravel's Vite::asset()
    Fang.share("Vite", _vite())


_shareHelpers()


def setViewPaths(paths: list[Path], cachePath: Path | None = None) -> None:
    Fang.paths = [Path(path) for path in paths]
    Fang.cachePath = cachePath if cachePath and cachePath.parent.exists() else None
    # Forget what was compiled for the previous paths; the files on disk stay until view:clear
    Fang._compiled.clear()
    Fang._strings.clear()
    Fang._byName.clear()
    Fang.watchFiles = _watchesViewFiles(cachePath)


VIEWS_CACHED_MARKER = '.cached'


def _watchesViewFiles(cachePath: Path | None) -> bool:
    """Whether a template is checked for changes on every render. `venom view:cache` (part of
    `venom optimize`) leaves a marker; while it is there templates are read once per process and
    served from memory, as cached config and routes are. `venom view:clear` removes the marker.
    With APP_DEBUG on, templates are always checked, so an edit shows at once while developing.
    config('view.check_timestamps') overrides all of it, both ways."""
    explicit = config('view.check_timestamps')
    if explicit is not None:
        return bool(explicit)
    if config('app.debug'):
        return True
    return not (cachePath is not None and (Path(cachePath) / VIEWS_CACHED_MARKER).exists())


def viewPath(name: str) -> Path:
    return Fang.find(name)


def viewExists(name: str) -> bool:
    return Fang.exists(name)


class View:
    """What view() returns: renders on demand, answers as an HTML response, chains with_()."""

    # Tests set a list here to collect the views that became responses (assertViewIs, assertViewHas)
    recorded: list["View"] | None = None

    def __init__(this, inner: FangView) -> None:
        this.inner = inner
        this.name = inner.name

    def with_(this, key: str | dict[str, Any], value: Any = None) -> "View":
        this.inner.with_(key, value)
        return this

    def render(this) -> str:
        # A template is sync code: `auth().user()` inside it answers in place, in async actions too
        with syncCode():
            return this.inner.render()

    def toResponse(this, status: int = 200, headers: dict[str, str] | None = None) -> HTMLResponse:
        if View.recorded is not None:
            View.recorded.append(this)
        return HTMLResponse(this.render(), status_code=status, headers=headers)

    @property
    def data(this) -> dict[str, Any]:
        return this.inner.data

    def __str__(this) -> str:
        return this.render()

    def __html__(this) -> str:
        return this.render()

    def __contains__(this, text: str) -> bool:
        return text in this.render()


def view(name: str, data: dict[str, Any] | None = None) -> View:
    merged = {"appName": config("app.name"), "errors": _errorsFromContext(), **(data or {})}
    return View(Fang.make(name, merged))


def _context():
    from venom.foundation.context import context

    try:
        return context()
    except LookupError:
        return None


def _errorsFromContext() -> Any:
    """$errors in a view: a MessageBag of the errors flashed to the session by redirect().withErrors(),
    so templates read $errors->any(), $errors->first('email') and @error('email') like Laravel's."""
    from venom_validator import MessageBag

    current = _context()
    if current is None:
        return MessageBag()
    errors = current.get("errors")
    if not errors:
        session = current.get("session")
        errors = session.get("errors") if session is not None else None
    if not errors:
        return MessageBag()
    if isinstance(errors, MessageBag):
        return errors
    if hasattr(errors, "toDict"):
        errors = errors.toDict()
    return MessageBag({field: (messages if isinstance(messages, list) else [str(messages)])
                       for field, messages in dict(errors).items()})


def _tokenFromContext() -> str:
    """@csrf: the session's token."""
    current = _context()
    if current is None:
        return ""
    session = current.get("session")
    if session is not None:
        return str(session.token())
    return str(current.get("csrfToken") or "")


def _userFromContext() -> Any:
    """@auth / @guest: the logged-in user of the default guard."""
    current = _context()
    if current is None:
        return None
    if current.has("user"):
        return current.get("user")
    from venom.auth import currentAuth

    try:
        return currentAuth().user()
    except Exception:
        return None
