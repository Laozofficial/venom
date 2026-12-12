"""Turn the exceptions auth and HTTP raise into responses, the way Laravel's Handler does."""

from __future__ import annotations

from typing import Any

from venom_auth import AuthenticationException, AuthorizationException, OAuthError, TokenException
from venom_validator import ValidationException
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from venom.foundation.context import context
from venom.http.exceptions import STATUS_TEXTS, HttpException


def renderException(request: Any, error: Exception) -> Response | None:
    """A response for the known exceptions, None for anything else."""
    from venom.support.helpers import DumpAndDie

    if isinstance(error, DumpAndDie):
        return error.render(request)
    if isinstance(error, AuthenticationException):
        if request.expectsJson() or not error.redirectTo:
            return JSONResponse({"message": str(error) or "Unauthenticated."}, status_code=401)
        session = context().get("session")
        if session is not None and request.isMethod("GET") and not request.ajax():
            session.put("url.intended", request.fullUrl())
        return RedirectResponse(error.redirectTo, status_code=302)
    if isinstance(error, AuthorizationException):
        status = error.status or 403
        return errorResponse(request, status, str(error) or STATUS_TEXTS.get(status, "Forbidden"))
    if isinstance(error, OAuthError):
        return JSONResponse(error.toDict(), status_code=error.status)
    if isinstance(error, TokenException):
        return errorResponse(request, 401, str(error))
    if isinstance(error, ValidationException):
        return validationResponse(request, error)
    if isinstance(error, HttpException):
        response = errorResponse(request, error.status, error.message)
        for name, value in error.headers.items():
            response.headers[name] = value
        return response
    return None


def errorResponse(request: Any, status: int, message: str) -> Response:
    if request.expectsJson():
        return JSONResponse({"message": message}, status_code=status)
    return statusResponse(status, message)


def statusResponse(status: int, message: str = "", error: Any = None) -> Response:
    """The HTML page for a status. The app's own resources/views/errors/<status>.fang.html is used
    when it exists, as in Laravel; otherwise the framework's plain page."""
    from venom.foundation.error_page import statusPage

    title = STATUS_TEXTS.get(status, "Error")
    try:
        from venom.view import view, viewExists

        if viewExists(f"errors.{status}"):
            page = view(f"errors.{status}", {"status": status, "title": title, "message": message or title, "exception": error})
            return HTMLResponse(str(page), status_code=status)
    except Exception:  # noqa: BLE001  (a broken error view must not turn one error into another)
        pass
    return HTMLResponse(statusPage(status, title, message if message != title else ""), status_code=status)



def validationResponse(request: Any, error: ValidationException) -> Response:
    """Laravel's answer to invalid input: 422 JSON for API clients, otherwise back to the form with
    the errors and the old input flashed to the session."""
    if error.response is not None:
        return error.response
    if request.expectsJson():
        return JSONResponse({"message": error.summary(), "errors": error.errors()}, status_code=error.status)
    session = context().get("session")
    if session is not None:
        errors = dict(session.get("errors") or {}) if error.errorBag == "default" else {}
        errors.update(error.errors())
        session.flash("errors", errors)
        if error.errorBag != "default":
            bags = dict(session.get("errorBags") or {})
            bags[error.errorBag] = error.errors()
            session.flash("errorBags", bags)
        session.flashInput(_flashableInput(request))
    target = error.redirectTo or _backUrl(request, session)
    return RedirectResponse(target, status_code=302)


def _flashableInput(request: Any) -> dict:
    from venom_validator.files import isUploadedFile

    from venom.foundation.exceptions import currentExceptions

    hidden = {"password", "password_confirmation", "current_password", "_token", "_method"}
    handler = currentExceptions()
    if handler is not None:
        hidden.update(handler.dontFlashKeys)
    return {key: value for key, value in request.all().items()
            if key not in hidden and not isUploadedFile(value) and not isinstance(value, (bytes, bytearray))}


def _backUrl(request: Any, session: Any) -> str:
    previous = session.previousUrl() if session is not None else None
    return previous or request.header("referer") or "/"
