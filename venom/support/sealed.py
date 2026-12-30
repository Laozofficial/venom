"""Values stored outside the process: queued jobs, batch callbacks and cached values.

They are pickled, and loading a pickle can run code. So each one is signed with APP_KEY, and one
that Venom did not write itself is refused: somebody who can write to the queue table or to Redis
still cannot make the app run anything.

A model is stored as its class and key, never with its columns, and read again from the database
when the value is loaded. A queued job then works with the row as it is now, and no password hash
ends up in a queue.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import pickle
import sys
from typing import Any

MARK = b"v1:"
_DIGEST = 32


class InvalidPayload(RuntimeError):
    """A stored value without a valid signature: changed, or written by something other than this app."""


def _setting(name: str, variable: str) -> Any:
    try:
        from venom.support.config import config

        value = config(name)
    except Exception:  # noqa: BLE001  (no application booted: the environment applies)
        value = None
    if value is None:
        from venom.support.env import env

        value = env(variable)
    return value


def applicationKeys() -> list[bytes]:
    """APP_KEY and then APP_PREVIOUS_KEYS, as bytes. Empty when the app has no key."""
    from venom.encryption import parseKey

    previous = _setting("app.previous_keys", "APP_PREVIOUS_KEYS") or []
    if isinstance(previous, str):
        previous = previous.split(",")
    written = [_setting("app.key", "APP_KEY"), *previous]
    return [parseKey(key.strip() if isinstance(key, str) else key) for key in written if key]


def _digest(key: bytes, purpose: str, data: bytes) -> bytes:
    return hmac.new(key, purpose.encode("ascii") + b":" + data, hashlib.sha256).digest()


def seal(data: bytes, purpose: str) -> bytes:
    """The data with its signature in front. An app without APP_KEY has nothing to sign with."""
    keys = applicationKeys()
    return MARK + _digest(keys[0], purpose, data) + data if keys else data


def unseal(data: bytes, purpose: str) -> bytes:
    """The data back, once its signature is known to be right."""
    keys = applicationKeys()
    if data.startswith(MARK):
        given, body = data[len(MARK):len(MARK) + _DIGEST], data[len(MARK) + _DIGEST:]
        if any(hmac.compare_digest(_digest(key, purpose, body), given) for key in keys):
            return body
        raise InvalidPayload("This stored value was not written by this app, or it was changed since. "
                             "When APP_KEY was changed, add the old key to APP_PREVIOUS_KEYS.")
    if not keys or _setting("app.accept_unsigned", "APP_ACCEPT_UNSIGNED") in (True, "true", "1", 1):
        return data
    raise InvalidPayload("This stored value has no signature. Venom before 1.0 did not write one: set "
                         "APP_ACCEPT_UNSIGNED=true until the jobs queued by the older version have run.")


# Models by reference ------------------------------------------------------------------------------------


def _ormModule() -> Any:
    """VenomORM's model module when the app uses it. It is never imported from here."""
    return sys.modules.get("venomorm.model")


def _isSaved(value: Any) -> bool:
    return bool(value.exists) and value.getKey() is not None


def _loadedRelations(model: Any) -> list[str]:
    """The relationships a model has loaded, and those its related models have: ['comments', 'comments.author']."""
    orm = _ormModule()
    names: list[str] = []
    for name, value in model.relations.items():
        if type(model)._relationFor(name) is None:
            continue
        names.append(name)
        related = [value] if isinstance(value, orm.Model) else value if isinstance(value, orm.Collection) else []
        for item in related:
            if isinstance(item, orm.Model):
                names.extend(f"{name}.{nested}" for nested in _loadedRelations(item))
    return list(dict.fromkeys(names))


class _Writer(pickle.Pickler):
    def persistent_id(this, value: Any) -> Any:
        orm = _ormModule()
        if orm is None:
            return None
        if isinstance(value, orm.Model) and _isSaved(value):
            return "model", type(value), value.getKey(), value.getConnectionName(), _loadedRelations(value)
        if isinstance(value, orm.Collection) and value and getattr(value, "_keys", None) is None:
            first = value[0]
            if isinstance(first, orm.Model) and all(type(item) is type(first) and _isSaved(item) for item in value):
                relations = list(dict.fromkeys(name for item in value for name in _loadedRelations(item)))
                return "models", type(first), [item.getKey() for item in value], first.getConnectionName(), relations
        return None


class _Reader(pickle.Unpickler):
    def __init__(this, *arguments: Any, **options: Any) -> None:
        super().__init__(*arguments, **options)
        this.loaded: dict[Any, Any] = {}

    def persistent_load(this, reference: Any) -> Any:
        kind, modelClass, key, connection, relations = reference
        remembered = (kind, modelClass, repr(key), connection, tuple(relations))
        if remembered not in this.loaded:
            this.loaded[remembered] = this._fetch(kind, modelClass, key, connection, relations)
        return this.loaded[remembered]

    @staticmethod
    def _fetch(kind: str, modelClass: Any, key: Any, connection: str | None, relations: list[str]) -> Any:
        from venom.support.awaitable import syncCode

        with syncCode():  # a value is loaded in one go, in async code too
            query = modelClass.on(connection) if connection else modelClass.query()
            query = query.withoutGlobalScopes().useWritePdo()  # a trashed row too, as it was when stored
            if relations:
                query = query.with_(*relations)
            keyName = modelClass().getKeyName()
            if kind == "model":
                model = query.where(keyName, key).first()
                if model is None:
                    from venomorm.exceptions import ModelNotFound

                    raise ModelNotFound(modelClass.__name__, [key])
                return model
            found = {row.getKey(): row for row in query.whereIn(keyName, list(key)).get()}
            return _ormModule().Collection([found[item] for item in key if item in found])


def isMissingModel(error: BaseException) -> bool:
    exceptions = sys.modules.get("venomorm.exceptions")
    return exceptions is not None and isinstance(error, exceptions.ModelNotFound)


# Whole values -------------------------------------------------------------------------------------------


def dumps(value: Any, purpose: str, references: bool = True) -> bytes:
    """Pickle and sign. With references, saved models are stored by class and key."""
    if not references:
        return seal(pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL), purpose)
    buffer = io.BytesIO()
    _Writer(buffer, protocol=pickle.HIGHEST_PROTOCOL).dump(value)
    return seal(buffer.getvalue(), purpose)


def loads(data: bytes, purpose: str) -> Any:
    return _Reader(io.BytesIO(unseal(data, purpose))).load()


def dumpsText(value: Any, purpose: str) -> str:
    return base64.b64encode(dumps(value, purpose)).decode("ascii")


def loadsText(text: str, purpose: str) -> Any:
    return loads(base64.b64decode(text.encode("ascii")), purpose)
