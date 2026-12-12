"""How the application reports and renders exceptions, configured the Laravel 11 way:

    app = Application.configure(basePath).withExceptions(lambda exceptions: (
        exceptions.report(lambda error: notifyOps(error)),
        exceptions.render(renderPaymentDeclined),
        exceptions.dontReport([PaymentDeclined]),
        exceptions.level(DatabaseDown, 'critical'),
    )).create()

A report or render callback handles the exception types its first parameter is annotated with
(no annotation means every exception). An exception class may also carry its own report() and
render(request) methods; those run first, as they do in Laravel.
"""

from __future__ import annotations

import inspect
import random
import typing
from typing import Any, Callable

from venom.http.exceptions import HttpException


class ReportableCallback:
    """One report() callback. stop() keeps the exception out of the log once this callback ran."""

    def __init__(this, callback: Callable[..., Any]) -> None:
        this.callback = callback
        this.types = handledTypes(callback)
        this.stopsPropagation = False

    def stop(this) -> "ReportableCallback":
        this.stopsPropagation = True
        return this

    def handles(this, error: BaseException) -> bool:
        return not this.types or isinstance(error, this.types)


class Exceptions:
    """The exception handler's settings. app.exceptions is the one the application uses."""

    # Laravel's Exceptions facade also fakes in tests: Exceptions.fake(), then
    # Exceptions.assertReported(ValueError). These hand over to venom.testing.Exceptions.

    @classmethod
    def fake(cls) -> Any:
        from venom.testing import Exceptions as TestingExceptions

        return TestingExceptions.fake()

    @classmethod
    def restore(cls) -> None:
        from venom.testing import Exceptions as TestingExceptions

        TestingExceptions.restore()

    @classmethod
    def assertReported(cls, exception: Any) -> None:
        from venom.testing import Exceptions as TestingExceptions

        TestingExceptions._fakeOrFail().assertReported(exception)

    @classmethod
    def assertNotReported(cls, exception: Any) -> None:
        from venom.testing import Exceptions as TestingExceptions

        TestingExceptions._fakeOrFail().assertNotReported(exception)

    @classmethod
    def assertReportedCount(cls, count: int) -> None:
        from venom.testing import Exceptions as TestingExceptions

        TestingExceptions._fakeOrFail().assertReportedCount(count)

    @classmethod
    def assertNothingReported(cls) -> None:
        from venom.testing import Exceptions as TestingExceptions

        TestingExceptions._fakeOrFail().assertNothingReported()

    def __init__(this) -> None:
        this.reportCallbacks: list[ReportableCallback] = []
        this.renderCallbacks: list[tuple[tuple[type, ...], Callable[..., Any]]] = []
        this.respondCallbacks: list[Callable[..., Any]] = []
        this.contextCallbacks: list[Callable[..., Any]] = []
        this.throttleCallbacks: list[Callable[..., Any]] = []
        this.dontReportTypes: list[type] = []
        this.internalDontReport: list[type] = _internalDontReport()
        this.levels: dict[type, str] = {}
        this.dontFlashKeys: list[str] = ["current_password", "password", "password_confirmation"]
        this.dontReportDuplicatesFlag = False
        this._reportedIds: set[int] = set()

    # Configuration -----------------------------------------------------------------------------------

    def report(this, callback: Callable[..., Any]) -> ReportableCallback:
        """Run the callback when a matching exception is reported. Return False from it to stop
        the default logging."""
        reportable = ReportableCallback(callback)
        this.reportCallbacks.append(reportable)
        return reportable

    reportable = report

    def render(this, callback: Callable[..., Any]) -> "Exceptions":
        """callback(error, request) returns a response for the matching exceptions, or None to pass."""
        this.renderCallbacks.append((handledTypes(callback), callback))
        return this

    renderable = render

    def respond(this, callback: Callable[..., Any]) -> "Exceptions":
        """callback(response, error, request) may change any response an exception was rendered into."""
        this.respondCallbacks.append(callback)
        return this

    def dontReport(this, types: type | list[type]) -> "Exceptions":
        this.dontReportTypes.extend(types if isinstance(types, (list, tuple)) else [types])
        return this

    def stopIgnoring(this, types: type | list[type]) -> "Exceptions":
        """Report exceptions the framework ignores by default, such as HttpException."""
        stopped = types if isinstance(types, (list, tuple)) else [types]
        this.internalDontReport = [kind for kind in this.internalDontReport
                                   if not any(issubclass(kind, stop) for stop in stopped)]
        this.dontReportTypes = [kind for kind in this.dontReportTypes if kind not in stopped]
        return this

    def dontReportDuplicates(this) -> "Exceptions":
        """The same exception object reported twice reaches the log once."""
        this.dontReportDuplicatesFlag = True
        return this

    def level(this, kind: type, level: str) -> "Exceptions":
        """Log this exception type at another level: level(DatabaseDown, 'critical')."""
        this.levels[kind] = level
        return this

    def context(this, callback: Callable[..., Any]) -> "Exceptions":
        """callback(error) returns a dict added to every report's log context."""
        this.contextCallbacks.append(callback)
        return this

    def throttle(this, callback: Callable[..., Any]) -> "Exceptions":
        """callback(error) returns a Limit (at most that many reports per window), a Lottery or a
        probability between 0 and 1 (report only that share), or None for no throttling."""
        this.throttleCallbacks.append(callback)
        return this

    def dontFlash(this, keys: str | list[str]) -> "Exceptions":
        """Input never flashed back to the form after a validation error."""
        this.dontFlashKeys.extend([keys] if isinstance(keys, str) else keys)
        return this

    # Reporting ---------------------------------------------------------------------------------------

    def shouldReport(this, error: BaseException) -> bool:
        ignored = tuple(this.dontReportTypes) + tuple(this.internalDontReport)
        from venom.http.exceptions import NotFound

        if ignored and isinstance(error, ignored):
            return False
        if NotFound.matches(error) and any(issubclass(kind, HttpException) for kind in this.internalDontReport):
            return False
        if this.dontReportDuplicatesFlag and id(error) in this._reportedIds:
            return False
        return not this._throttled(error)

    def reportException(this, error: BaseException, extraContext: dict[str, Any] | None = None) -> None:
        """Laravel's Handler::report: the exception's own report(), the callbacks, then the log."""
        if getattr(error, "_venomReported", False) and not this.dontReportDuplicatesFlag:
            return
        if not this.shouldReport(error):
            return
        _markReported(error)
        this._reportedIds.add(id(error))
        ownReport = getattr(error, "report", None)
        if callable(ownReport):
            if ownReport() is not False:
                return
        for reportable in this.reportCallbacks:
            if not reportable.handles(error):
                continue
            if reportable.callback(error) is False or reportable.stopsPropagation:
                return
        this._log(error, extraContext)

    def _log(this, error: BaseException, extraContext: dict[str, Any] | None) -> None:
        from venom.log import Log

        logContext: dict[str, Any] = dict(extraContext or {})
        logContext.update(this._userContext())
        ownContext = getattr(error, "context", None)
        if callable(ownContext):
            try:
                logContext.update(ownContext() or {})
            except Exception:  # noqa: BLE001  (a broken context() must not hide the real error)
                pass
        for callback in this.contextCallbacks:
            try:
                logContext.update(_call(callback, error) or {})
            except Exception:  # noqa: BLE001
                pass
        logContext["exception"] = error
        try:
            from venom.foundation.errors import Solutions

            likely = Solutions.find(error)
            if likely is not None:
                logContext["likely_problem"] = f"{likely.title}. {likely.solution}".strip()
        except Exception:  # noqa: BLE001  (advice is a help, never a reason to lose the report)
            pass
        level = next((name for kind, name in this.levels.items() if isinstance(error, kind)), "error")
        try:
            getattr(Log, level, Log.error)(f"{type(error).__name__}: {error}", logContext)
        except Exception:  # noqa: BLE001  (a broken log channel must not hide the real error)
            pass

    @staticmethod
    def _userContext() -> dict[str, Any]:
        """The logged-in user's id, as Laravel adds it, when there is a request with auth."""
        try:
            from venom.foundation.context import context

            auth = context().get("auth")
            if auth is None:
                return {}
            identifier = auth.id()
            return {"userId": identifier} if identifier is not None else {}
        except Exception:  # noqa: BLE001
            return {}

    def _throttled(this, error: BaseException) -> bool:
        for callback in this.throttleCallbacks:
            decision = _call(callback, error)
            if decision is None:
                continue
            from venom.cache.limiter import Limit, RateLimiter, Unlimited

            if isinstance(decision, Unlimited):
                return False
            if isinstance(decision, Limit):
                key = f"venom:exceptions:{decision.key or type(error).__name__}"
                if RateLimiter.tooManyAttempts(key, decision.maxAttempts):
                    return True
                RateLimiter.hit(key, decision.decaySeconds)
                return False
            if hasattr(decision, "choose"):
                return not decision.choose()
            if isinstance(decision, (int, float)) and not isinstance(decision, bool):
                return random.random() >= float(decision)
            return not bool(decision)
        return False

    # Rendering ---------------------------------------------------------------------------------------

    def renderUsingCallbacks(this, request: Any, error: BaseException) -> Any:
        """The exception's own render(request), then the render() callbacks. None when none answered."""
        ownRender = getattr(error, "render", None)
        if callable(ownRender) and not _isFrameworkRender(error):
            result = _callWithRequest(ownRender, request)
            if result is not None:
                return result
        for types, callback in this.renderCallbacks:
            if types and not isinstance(error, types):
                continue
            result = _call(callback, error, request)
            if result is not None:
                return result
        return None

    def applyRespond(this, response: Any, error: BaseException, request: Any) -> Any:
        for callback in this.respondCallbacks:
            changed = _call(callback, response, error, request)
            if changed is not None:
                response = changed
        return response


class Lottery:
    """Odds for throttling reports: Lottery.odds(1, 100) reports one exception in a hundred."""

    def __init__(this, chances: int, outOf: int) -> None:
        this.chances = chances
        this.outOf = outOf

    @classmethod
    def odds(cls, chances: int, outOf: int = 100) -> "Lottery":
        return cls(chances, outOf)

    def choose(this) -> bool:
        return random.randint(1, this.outOf) <= this.chances


def handledTypes(callback: Callable[..., Any]) -> tuple[type, ...]:
    """The exception types a callback's first parameter is annotated with; () means every type."""
    try:
        signature = inspect.signature(callback, eval_str=True)
    except Exception:  # noqa: BLE001  (an annotation that cannot be resolved means "any exception")
        try:
            signature = inspect.signature(callback)
        except (TypeError, ValueError):
            return ()
    parameters = [parameter for parameter in signature.parameters.values() if parameter.name != "this"]
    if not parameters:
        return ()
    annotation = parameters[0].annotation
    if annotation is inspect.Parameter.empty or isinstance(annotation, str):
        return ()
    if isinstance(annotation, type):
        return (annotation,)
    members = typing.get_args(annotation)
    return tuple(member for member in members if isinstance(member, type))


def _call(callback: Callable[..., Any], *arguments: Any) -> Any:
    """Call with as many of the arguments as the callback takes."""
    try:
        parameters = list(inspect.signature(callback).parameters.values())
    except (TypeError, ValueError):
        return callback(*arguments)
    if any(parameter.kind is inspect.Parameter.VAR_POSITIONAL for parameter in parameters):
        return callback(*arguments)
    positional = [parameter for parameter in parameters if parameter.name != "this"
                  and parameter.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    return callback(*arguments[:len(positional)])


def _callWithRequest(method: Callable[..., Any], request: Any) -> Any:
    return _call(method, request)


def _isFrameworkRender(error: BaseException) -> bool:
    """DumpAndDie renders through the framework's own path; skipping it here keeps one place for it."""
    from venom.support.helpers import DumpAndDie

    return isinstance(error, DumpAndDie)


def _markReported(error: BaseException) -> None:
    try:
        error._venomReported = True  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001  (some exceptions refuse new attributes)
        pass


def _internalDontReport() -> list[type]:
    """What Laravel never logs by default: HTTP errors, auth failures, validation, missing models."""
    from venom_auth import AuthenticationException, AuthorizationException, OAuthError, TokenException
    from venom_validator import ValidationException

    from venom.http.exceptions import RecordNotFoundException
    from venom.support.helpers import DumpAndDie

    return [HttpException, AuthenticationException, AuthorizationException, OAuthError, TokenException,
            ValidationException, RecordNotFoundException, DumpAndDie]


def currentExceptions() -> Exceptions | None:
    """The running application's exception settings, if an application exists."""
    from venom.foundation import application

    current = application._current
    return getattr(current, "exceptions", None) if current is not None else None
