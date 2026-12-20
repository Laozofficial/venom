"""Validation inside the framework: `request.validate()`, form requests and the boot hook.

The rules engine is venom-validator; this module ties it to requests, sessions and the
database the same way Laravel's foundation does.

    def store(this, request: StorePostRequest):      # validated before the action runs
        Post.create(request.validated())

    def update(this, request: ctx.Request, post: Post):
        post.update(request.validate({'title': 'sometimes|string|max:255'}))
"""

from __future__ import annotations

from typing import Any, Callable

from venom_validator import ValidationException, Validator
from venom_validator.validator import ValidatedInput, dataGet

from venom.http.request import Request


class FormRequest(Request):
    """A request class that validates itself before the controller sees it.

    Subclasses give `rules()`, and may give `authorize()`, `messages()`, `attributes()`,
    `prepareForValidation()`, `withValidator(validator)`, `after()` and `passedValidation()`.
    """

    errorBag = "default"
    stopOnFirstFailure = False
    redirect: str | None = None
    redirectRoute: str | None = None

    @classmethod
    def createFrom(cls, request: Request) -> "FormRequest":
        instance = cls.__new__(cls)
        instance.__dict__.update(request.__dict__)
        instance._validator = None
        return instance

    # What subclasses write ------------------------------------------------------------------------

    def authorize(this) -> bool:
        return True

    def rules(this) -> dict[str, Any]:
        return {}

    def messages(this) -> dict[str, str]:
        return {}

    def attributes(this) -> dict[str, str]:
        return {}

    def attributeNames(this) -> dict[str, str]:
        """The request keeps Laravel's `attributes` bag on the instance, which hides the
        `attributes()` method a subclass writes; read the method off the class instead."""
        method = getattr(type(this), "attributes", None)
        return method(this) if callable(method) else {}

    def prepareForValidation(this) -> None:
        pass

    def passedValidation(this) -> None:
        pass

    def withValidator(this, validator: Validator) -> None:
        pass

    def after(this) -> list[Callable[[Validator], Any]]:
        return []

    # The lifecycle --------------------------------------------------------------------------------

    def validateResolved(this) -> "FormRequest":
        this.prepareForValidation()
        if not this.passesAuthorization():
            this.failedAuthorization()
        validator = this.getValidatorInstance()
        if validator.fails():
            this.failedValidation(validator)
        if this.isPrecognitive() and this.header("precognition-validate-only") is not None:
            from venom.http.precognition import PrecognitionPassed

            raise PrecognitionPassed()
        this.passedValidation()
        return this

    def passesAuthorization(this) -> bool:
        return bool(this.authorize())

    def failedAuthorization(this) -> None:
        from venom_auth import AuthorizationException

        raise AuthorizationException("This action is unauthorized.")

    def getValidatorInstance(this) -> Validator:
        if this._validator is None:
            rules = this.rules()
            if this.isPrecognitive():
                from venom.http.precognition import precognitiveRules

                rules = precognitiveRules(this, rules)
            validator = Validator(this.validationData(), rules, this.messages(), this.attributeNames())
            if this.stopOnFirstFailure:
                validator.stopOnFirstFailure()
            for callback in this.after() or []:
                validator.after(callback)
            this.withValidator(validator)
            this._validator = validator
        return this._validator

    def validationData(this) -> dict[str, Any]:
        return this.all()

    def failedValidation(this, validator: Validator) -> None:
        error = ValidationException(validator, errorBag=this.errorBag)
        error.redirectTo = this.getRedirectUrl()
        raise error

    def getRedirectUrl(this) -> str | None:
        if this.redirect:
            return this.redirect
        if this.redirectRoute:
            from venom.support.helpers import route

            return route(this.redirectRoute)
        return None

    # What controllers read ------------------------------------------------------------------------

    def validator(this) -> Validator:
        return this.getValidatorInstance()

    def validated(this, key: str | None = None, default: Any = None) -> Any:
        data = this.getValidatorInstance().validated()
        return data if key is None else dataGet(data, key, default)

    def safe(this, keys: list[str] | None = None) -> ValidatedInput | dict[str, Any]:
        return this.getValidatorInstance().safe(keys)

    def merge(this, values: dict[str, Any]) -> "FormRequest":
        """Used from prepareForValidation(): request.merge({'slug': slugify(request.input('title'))})."""
        this._parsedBody()
        this._body.update(values)
        return this

    def replace(this, values: dict[str, Any]) -> "FormRequest":
        this._query = {}
        this._body = dict(values)
        return this


def isFormRequest(annotation: Any) -> bool:
    return isinstance(annotation, type) and issubclass(annotation, FormRequest)


def validator(data: dict[str, Any] | None = None, rules: dict[str, Any] | None = None,
              messages: dict[str, str] | None = None, attributes: dict[str, str] | None = None) -> Validator:
    """Laravel's validator() helper: a Validator you run yourself."""
    return Validator(data or {}, rules or {}, messages, attributes)


# Async: a Validator you run yourself has awaited versions of the calls that run the rules. Rules such
# as exists and unique query the database, so they run on a worker thread and the event loop stays free.

def _runsOnWorkerThread(name: str) -> Callable[..., Any]:
    async def method(this: Validator, *args: Any, **kwargs: Any) -> Any:
        from venom.support.asynchronous import runSync

        return await runSync(getattr(this, name), *args, **kwargs)

    method.__name__ = method.__qualname__ = name + "Async"
    method.__doc__ = f"`await validator.{name}Async()`: {name}() on a worker thread."
    return method


for _name in ("validate", "validateWithBag", "validated", "passes", "fails"):
    if hasattr(Validator, _name):
        setattr(Validator, _name + "Async", _runsOnWorkerThread(_name))


_translatedRules: set[str] = set()


def useTranslatedMessages() -> None:
    """Rule messages the application keeps in lang/<locale>/validation.py (venom lang:publish)
    replace the validator's own. Runs at boot and again whenever the locale changes."""
    from venom_validator.messages import MESSAGES

    from venom.translation import Lang

    translated: dict[str, Any] = {}
    for rule, message in Lang.translator.ownLines("validation").items():
        if rule in ("attributes", "custom"):
            continue
        builtIn = MESSAGES.get(rule)
        translated[rule] = {**builtIn, **message} if isinstance(message, dict) and isinstance(builtIn, dict) else message
    # A rule the previous locale translated and this one does not goes back to the built-in line
    restored = {rule: MESSAGES[rule] for rule in _translatedRules - set(translated) if rule in MESSAGES}
    if translated or restored:
        Validator.messagesFrom({**restored, **translated})
    _translatedRules.clear()
    _translatedRules.update(translated)


def bootValidation(app: Any) -> None:
    """Called at boot: exists and unique ask the application's database."""
    from venom.database import connectionResolver

    Validator.useConnection(connectionResolver("The exists and unique rules"))


__all__ = ["FormRequest", "bootValidation", "isFormRequest", "useTranslatedMessages", "validator"]
