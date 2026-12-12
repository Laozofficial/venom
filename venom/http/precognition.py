"""Precognition: validate a request without running its action, Laravel's way.

    Route.post('/users', [UserController, 'store']).middleware('precognitive')

A request sent with the header `Precognition: true` runs the route's middleware and its
validation, then stops: 204 with `Precognition-Success: true` when the input passes, the usual
422 JSON when it does not. `Precognition-Validate-Only: name,email` checks those fields only.
"""

from __future__ import annotations

import re
from typing import Any, Callable

from starlette.responses import Response

from venom.http.middleware import Middleware


class PrecognitionPassed(Exception):
    """The input of a precognitive request passed validation. Nothing after the validation runs."""


class HandlePrecognitiveRequests(Middleware):
    def handle(this, request: Any, next: Callable[[Any], Any]) -> Any:
        from venom.foundation.application import _toResponse

        if not request.isAttemptingPrecognition():
            return this.appendVaryHeader(_toResponse(next(request)))
        this.prepareForPrecognition(request)
        try:
            response = _toResponse(next(request))
        except PrecognitionPassed:
            response = successResponse()
        response.headers["Precognition"] = "true"
        return this.appendVaryHeader(response)

    def prepareForPrecognition(this, request: Any) -> None:
        request.attributes["precognitive"] = True

    def appendVaryHeader(this, response: Response) -> Response:
        varied = [name.strip() for name in response.headers.get("Vary", "").split(",") if name.strip()]
        if "Precognition" not in varied:
            response.headers["Vary"] = ", ".join([*varied, "Precognition"])
        return response


def successResponse() -> Response:
    return Response(status_code=204, headers={"Precognition-Success": "true"})


def precognitiveRules(request: Any, rules: dict[str, Any]) -> dict[str, Any]:
    """The rules a precognitive request asked for: all of them, or the fields named in
    Precognition-Validate-Only. `items.0.name` in the header keeps the rule `items.*.name`."""
    header = request.header("precognition-validate-only")
    if header is None:
        return rules
    wanted = [name.strip() for name in header.split(",") if name.strip()]
    return {attribute: rule for attribute, rule in rules.items()
            if any(_covers(attribute, name) for name in wanted)}


def _covers(attribute: str, name: str) -> bool:
    if attribute == name:
        return True
    pattern = re.escape(attribute).replace(r"\*", r"[^.]+")
    return re.fullmatch(pattern, name) is not None


def validatesInline(handler: Any) -> bool:
    """True when the action's own code calls validate() or validateWithBag(). Only such an action
    is entered on a precognitive request, and only as far as that call."""
    code = getattr(handler, "__code__", None)
    names = getattr(code, "co_names", ())
    return "validate" in names or "validateWithBag" in names


__all__ = ["HandlePrecognitiveRequests", "PrecognitionPassed", "precognitiveRules", "successResponse", "validatesInline"]
