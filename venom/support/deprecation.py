"""Deprecations: how a public name goes away without breaking anyone's app overnight.

The rule, from 1.0 on: a public name that is going away keeps working for at least one minor
release, and every call to it warns with a VenomDeprecationWarning that says what to use instead
and in which release it goes. venom-upgrade ships a rule that rewrites the old name the same day.

    from venom.support.deprecation import deprecated, deprecatedAlias

    @deprecated(since="0.1.0", removedIn="0.2.0", use="Str.slug()")
    def slugify(text):
        return Str.slug(text)

    # A rename: the old name stays as a warning alias of the new one
    findAsync = deprecatedAlias("findAsync", find, since="0.1.0", removedIn="0.2.0")

VenomDeprecationWarning is a DeprecationWarning, so Python hides it in a running app by default
and pytest shows it in the test summary. To turn every one into an error while upgrading:

    python -W error::venom.support.deprecation.VenomDeprecationWarning -m pytest
"""

from __future__ import annotations

import functools
import inspect
import warnings
from typing import Any, Callable, TypeVar

__all__ = ["VenomDeprecationWarning", "deprecated", "deprecatedAlias", "deprecationMessage", "warnDeprecated"]

Target = TypeVar("Target")


class VenomDeprecationWarning(DeprecationWarning):
    """A Venom name that still works but is going away: the message says what to use instead."""


def deprecationMessage(name: str, since: str, removedIn: str | None = None, use: str | None = None,
                       package: str = "Venom") -> str:
    """'slugify() is deprecated since Venom 0.1.0 and will be removed in 0.2.0. Use Str.slug() instead.'"""
    message = f"{name} is deprecated since {package} {since}"
    message += f" and will be removed in {removedIn}." if removedIn else "."
    if use:
        message += f" Use {use} instead."
    return message


def warnDeprecated(name: str, since: str, removedIn: str | None = None, use: str | None = None,
                   package: str = "Venom", stacklevel: int = 2) -> None:
    """Warn that `name` is deprecated, pointing at the caller's line (stacklevel 2 is whoever called
    the function that calls this). For a deprecated option or argument, where a decorator does not fit."""
    warnings.warn(deprecationMessage(name, since, removedIn, use, package), VenomDeprecationWarning,
                  stacklevel=stacklevel + 1)


def deprecated(since: str, removedIn: str | None = None, use: str | None = None,
               package: str = "Venom", name: str | None = None) -> Callable[[Target], Target]:
    """Mark a function, method or class as deprecated: it keeps working and warns on every call.

    A coroutine function stays a coroutine function, a class stays a class (its constructor warns),
    and attributes other decorators set (@public, @awaitable) are kept."""

    def mark(target: Target) -> Target:
        label = name or _label(target)
        message = deprecationMessage(label, since, removedIn, use, package)
        if inspect.isclass(target):
            return _deprecateClass(target, message)  # type: ignore[return-value]
        if inspect.iscoroutinefunction(target):
            @functools.wraps(target)  # type: ignore[arg-type]
            async def warnThenAwait(*arguments: Any, **options: Any) -> Any:
                warnings.warn(message, VenomDeprecationWarning, stacklevel=2)
                return await target(*arguments, **options)  # type: ignore[operator]

            _remember(warnThenAwait, since, removedIn, use)
            return warnThenAwait  # type: ignore[return-value]

        @functools.wraps(target)  # type: ignore[arg-type]
        def warnThenCall(*arguments: Any, **options: Any) -> Any:
            warnings.warn(message, VenomDeprecationWarning, stacklevel=2)
            return target(*arguments, **options)  # type: ignore[operator]

        _remember(warnThenCall, since, removedIn, use)
        return warnThenCall  # type: ignore[return-value]

    return mark


def deprecatedAlias(oldName: str, replacement: Callable, since: str, removedIn: str | None = None,
                    package: str = "Venom") -> Callable:
    """The old name of something renamed: calls `replacement`, and warns that `oldName` is going."""
    newName = _label(replacement)
    return deprecated(since, removedIn, use=newName, package=package, name=f"{oldName}()")(replacement)


def _deprecateClass(cls: type, message: str) -> type:
    originalInit = cls.__init__

    @functools.wraps(originalInit)
    def warnThenInit(this: Any, *arguments: Any, **options: Any) -> None:
        # Only the deprecated class itself warns, not a subclass that has its own name
        if type(this) is cls:
            warnings.warn(message, VenomDeprecationWarning, stacklevel=2)
        originalInit(this, *arguments, **options)

    cls.__init__ = warnThenInit  # type: ignore[misc]
    cls.__deprecated__ = message  # type: ignore[attr-defined]
    return cls


def _remember(wrapper: Callable, since: str, removedIn: str | None, use: str | None) -> None:
    """Leave the facts on the function, where docs and tools can read them."""
    wrapper.__deprecated__ = {"since": since, "removedIn": removedIn, "use": use}  # type: ignore[attr-defined]


def _label(target: Any) -> str:
    qualifiedName = getattr(target, "__qualname__", None) or getattr(target, "__name__", repr(target))
    # A name defined inside a function reads as itself, not as the function it lives in
    qualifiedName = qualifiedName.rsplit("<locals>.", 1)[-1]
    return qualifiedName if inspect.isclass(target) else f"{qualifiedName}()"
