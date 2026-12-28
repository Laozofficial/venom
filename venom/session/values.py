"""Session data as text. Every driver stores it the same way, `array` too, so what a test puts in
and takes out is what production gives back: dates stay dates, a tuple comes back as a list."""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from typing import Any

_TYPE, _VALUE = "__type", "value"


def _encode(value: Any) -> Any:
    from venom.support.carbon import Carbon

    if isinstance(value, Carbon):
        return {_TYPE: "carbon", _VALUE: value.isoformat()}
    if isinstance(value, dt.datetime):
        return {_TYPE: "datetime", _VALUE: value.isoformat()}
    if isinstance(value, dt.date):
        return {_TYPE: "date", _VALUE: value.isoformat()}
    if isinstance(value, dt.time):
        return {_TYPE: "time", _VALUE: value.isoformat()}
    if isinstance(value, Decimal):
        return {_TYPE: "decimal", _VALUE: str(value)}
    return str(value)


def _decode(item: dict[str, Any]) -> Any:
    if item.keys() != {_TYPE, _VALUE}:
        return item
    from venom.support.carbon import Carbon

    readers = {"carbon": Carbon.fromisoformat, "datetime": dt.datetime.fromisoformat, "date": dt.date.fromisoformat,
               "time": dt.time.fromisoformat, "decimal": Decimal}
    try:
        return readers[item[_TYPE]](item[_VALUE])
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return item  # data of the app's own that happens to look like one of ours


def toText(data: dict[str, Any]) -> str:
    return json.dumps(data, default=_encode)


def fromText(text: str | bytes) -> dict[str, Any]:
    return json.loads(text, object_hook=_decode)
