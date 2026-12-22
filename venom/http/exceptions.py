"""HTTP exceptions and `abort()`.

    abort(404)
    abort(403, 'Not yours.')
    throw(HttpException(422, 'Nope'))
"""

from __future__ import annotations

from typing import Any, NoReturn

STATUS_TEXTS = {
    400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed",
    409: "Conflict", 410: "Gone", 419: "Page Expired", 422: "Unprocessable Content", 429: "Too Many Requests",
    500: "Server Error", 503: "Service Unavailable",
}


class HttpException(Exception):
    def __init__(this, status: int, message: str | None = None, headers: dict[str, str] | None = None) -> None:
        super().__init__(message or STATUS_TEXTS.get(status, "Error"))
        this.status = status
        this.message = message or STATUS_TEXTS.get(status, "Error")
        this.headers = dict(headers or {})


class TokenMismatchException(HttpException):
    def __init__(this, message: str = "CSRF token mismatch.") -> None:
        super().__init__(419, message)


class InvalidSignatureException(HttpException):
    """A signed URL whose signature is wrong or has expired: a 403, as in Laravel."""

    def __init__(this, message: str = "Invalid signature.") -> None:
        super().__init__(403, message)


# NoReturn, so a type checker knows a guard that aborts ends there and narrows what follows
def abort(status: int, message: str | None = None, headers: dict[str, str] | None = None) -> NoReturn:
    raise HttpException(status, message, headers)


def abortIf(condition: Any, status: int, message: str | None = None) -> None:
    if condition:
        abort(status, message)


def abortUnless(condition: Any, status: int, message: str | None = None) -> None:
    if not condition:
        abort(status, message)


class RecordNotFoundException(HttpException):
    """Route model binding found nothing for the value in the URL: a 404."""

    def __init__(this, modelName: str, value: Any) -> None:
        super().__init__(404, f"No query results for model [{modelName}] {value}")
        this.modelName = modelName
        this.value = value


class NotFound:
    """The "record not found" exceptions of whatever database package is installed. A bridge
    registers its own, NotFound.register(ModelNotFound), and the framework answers 404 for it:
    Post.findOrFail(7) in a controller gives a 404 page, as in Laravel."""

    _exceptions: tuple[type[BaseException], ...] = (RecordNotFoundException,)

    @classmethod
    def register(cls, *exceptionTypes: type[BaseException]) -> None:
        cls._exceptions = tuple(dict.fromkeys([*cls._exceptions, *exceptionTypes]))

    @classmethod
    def exceptions(cls) -> tuple[type[BaseException], ...]:
        return cls._exceptions

    @classmethod
    def matches(cls, error: BaseException) -> bool:
        return isinstance(error, cls._exceptions)
