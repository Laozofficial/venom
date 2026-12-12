"""Localisation: __(), trans(), trans_choice() and the Lang facade, reading lang/<locale>/<group>.py and lang/<locale>.json.

    # lang/en/messages.py
    translations = {'welcome': 'Welcome, :name!', 'apples': '{0} none|{1} one apple|[2,*] :count apples'}

    __('messages.welcome', {'name': 'Ada'})     # Welcome, Ada!
    trans_choice('messages.apples', 3)          # 3 apples
    __('Hello world')                           # lang/fr.json: {"Hello world": "Bonjour le monde"}
    App.setLocale('fr')
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from typing import Any, Callable, Iterable

# The framework's own language files. `venom lang:publish` copies them into the application.
BUILT_IN = Path(__file__).parent / "lang"


class Translator:
    def __init__(this, path: Path | None = None, locale: str = "en", fallback: str | None = "en") -> None:
        this.path = path
        this.locale = locale
        this.fallback = fallback
        this.loaded: dict[str, dict[str, Any]] = {}
        this.jsonLoaded: dict[str, dict[str, str]] = {}
        this.loaders: list[Callable[[str, str], dict[str, Any] | None]] = []
        this.jsonPaths: list[Path] = []
        this.namespaces: dict[str, Path] = {}
        this.missingHandler: Callable[[str, str, str], Any] | None = None
        this.localeCallbacks: list[Callable[[], Any]] = []

    # Locale -------------------------------------------------------------------------------------------

    def getLocale(this) -> str:
        return this.locale

    def setLocale(this, locale: str) -> None:
        if re.search(r"[/\\]", locale):
            raise ValueError("Invalid characters present in locale.")
        this.locale = locale
        for callback in this.localeCallbacks:
            callback()

    def whenLocaleChanges(this, callback: Callable[[], Any]) -> None:
        this.localeCallbacks.append(callback)

    def getFallback(this) -> str | None:
        return this.fallback

    def setFallback(this, locale: str | None) -> None:
        this.fallback = locale

    def isLocale(this, locale: str) -> bool:
        return this.locale == locale

    # Lookup -------------------------------------------------------------------------------------------

    def has(this, key: str, locale: str | None = None, fallback: bool = True) -> bool:
        return this.get(key, {}, locale, fallback) != key

    def hasForLocale(this, key: str, locale: str | None = None) -> bool:
        return this.has(key, locale, False)

    def get(this, key: str, replace: dict[str, Any] | None = None, locale: str | None = None, fallback: bool = True) -> Any:
        locale = locale or this.locale
        locales = [locale] + ([this.fallback] if fallback and this.fallback and this.fallback != locale else [])
        for candidate in locales:
            line = this._line(key, candidate)
            if line is not None:
                return this._replace(line, replace or {})
        if this.missingHandler is not None:
            handled = this.missingHandler(key, locale, this.fallback or "")
            if handled is not None:
                return this._replace(handled, replace or {})
        return this._replace(key, replace or {})

    def choice(this, key: str, number: int | float | Iterable[Any], replace: dict[str, Any] | None = None, locale: str | None = None) -> str:
        count = number if isinstance(number, (int, float)) else len(list(number))
        line = this.get(key, {}, locale)
        chosen = this._pluralise(str(line), count)
        replacements = {"count": count, **(replace or {})}
        return this._replace(chosen, replacements)

    def _line(this, key: str, locale: str) -> Any:
        jsonLines = this._json(locale)
        if key in jsonLines:
            return jsonLines[key]
        namespace = None
        if "::" in key:
            namespace, key = key.split("::", 1)
        group, _dot, item = key.partition(".")
        lines = this._group(locale, group, namespace)
        if lines is None:
            return None
        if item == "":
            return lines if lines else None
        target: Any = lines
        for segment in item.split("."):
            if isinstance(target, dict) and segment in target:
                target = target[segment]
            else:
                return None
        return target

    def _group(this, locale: str, group: str, namespace: str | None = None) -> dict[str, Any] | None:
        cacheKey = f"{namespace or '*'}::{locale}/{group}"
        if cacheKey in this.loaded:
            return this.loaded[cacheKey]
        # The framework's lines first, so a file the application published wins line by line
        lines: dict[str, Any] | None = None if namespace else builtInLines(locale, group)
        folder = this.namespaces.get(namespace) if namespace else this.path
        if folder is not None:
            own = _loadGroup(Path(folder), locale, group)
            if own is not None:
                lines = _overlay(lines or {}, own)
        if namespace and this.path is not None:
            override = _loadPython(Path(this.path) / "vendor" / namespace / locale / f"{group}.py")
            if override:
                lines = {**(lines or {}), **override}
        for loader in this.loaders:
            extra = loader(locale, group)
            if extra:
                lines = {**(lines or {}), **extra}
        this.loaded[cacheKey] = lines  # type: ignore[assignment]
        return lines

    def _json(this, locale: str) -> dict[str, str]:
        if locale in this.jsonLoaded:
            return this.jsonLoaded[locale]
        lines: dict[str, str] = {}
        candidates = ([Path(this.path) / f"{locale}.json"] if this.path is not None else []) + [folder / f"{locale}.json" for folder in this.jsonPaths]
        for file in candidates:
            if file.is_file():
                lines.update(json.loads(file.read_text(encoding="utf-8")))
        this.jsonLoaded[locale] = lines
        return lines

    def ownLines(this, group: str) -> dict[str, Any]:
        """What the application's own files give a group: the fallback locale's lines, then the
        current locale's over them. The framework's built-in lines are left out."""
        cacheKey = f"own::{this.locale}/{group}"
        if cacheKey not in this.loaded:
            lines: dict[str, Any] = {}
            if this.path is not None:
                for locale in dict.fromkeys([this.fallback or this.locale, this.locale]):
                    lines = _overlay(lines, _loadGroup(Path(this.path), locale, group) or {})
            this.loaded[cacheKey] = lines
        return this.loaded[cacheKey]

    @staticmethod
    def _replace(line: Any, replace: dict[str, Any]) -> Any:
        if not isinstance(line, str) or not replace:
            return line
        for key in sorted(replace, key=len, reverse=True):
            value = replace[key]
            text = str(value)
            line = line.replace(f":{key}", text)
            line = line.replace(f":{key.upper()}", text.upper())
            line = line.replace(f":{key[:1].upper()}{key[1:]}", text[:1].upper() + text[1:])
        return line

    @staticmethod
    def _pluralise(line: str, count: int | float) -> str:
        segments = [segment.strip() for segment in line.split("|")]
        explicit = []
        plain = []
        for segment in segments:
            match = re.match(r"^(\{\s*(-?\d+(?:\.\d+)?|\*)\s*\}|\[\s*(-?\d+(?:\.\d+)?|\*)\s*,\s*(-?\d+(?:\.\d+)?|\*)\s*\])\s*(.*)$", segment, re.DOTALL)
            if match:
                explicit.append((match.group(2), match.group(3), match.group(4), match.group(5)))
            else:
                plain.append(segment)
        for exact, low, high, text in explicit:
            if exact is not None:
                if exact == "*" or float(exact) == count:
                    return text
            else:
                lowOk = low == "*" or count >= float(low)
                highOk = high == "*" or count <= float(high)
                if lowOk and highOk:
                    return text
        if not plain:
            return explicit[0][3] if explicit else line
        if len(plain) == 1:
            return plain[0]
        return plain[0] if count == 1 else plain[1]

    # Registering --------------------------------------------------------------------------------------

    def addNamespace(this, namespace: str, hint: str | Path) -> None:
        this.namespaces[namespace] = Path(hint)
        this.loaded = {key: value for key, value in this.loaded.items() if not key.startswith(f"{namespace}::")}

    def addJsonPath(this, path: str | Path) -> None:
        this.jsonPaths.append(Path(path))
        this.jsonLoaded = {}

    def addLines(this, lines: dict[str, Any], locale: str, namespace: str = "*") -> None:
        for key, value in lines.items():
            group, _dot, item = key.partition(".")
            cacheKey = f"{namespace}::{locale}/{group}"
            existing = this.loaded.get(cacheKey) or this._group(locale, group, None if namespace == "*" else namespace) or {}
            target = dict(existing)
            if item:
                cursor = target
                parts = item.split(".")
                for segment in parts[:-1]:
                    cursor = cursor.setdefault(segment, {})
                cursor[parts[-1]] = value
            this.loaded[cacheKey] = target

    def addLoader(this, loader: Callable[[str, str], dict[str, Any] | None]) -> None:
        this.loaders.append(loader)
        this.loaded = {}

    def handleMissingKeysUsing(this, callback: Callable[[str, str, str], Any] | None) -> None:
        this.missingHandler = callback

    def flush(this) -> None:
        this.loaded = {}
        this.jsonLoaded = {}


def builtInLines(locale: str, group: str) -> dict[str, Any] | None:
    """A group the framework ships. The validation messages are the validator's own."""
    if locale == "en" and group == "validation":
        from venom_validator.messages import MESSAGES

        return dict(MESSAGES)
    return _loadPython(BUILT_IN / locale / f"{group}.py")


def publishableFiles() -> dict[str, str]:
    """Name and content of each English language file `venom lang:publish` writes."""
    files = {file.name: file.read_text(encoding="utf-8") for file in sorted((BUILT_IN / "en").glob("*.py"))}
    files["validation.py"] = _validationFile()
    return files


def _validationFile() -> str:
    from venom_validator.messages import MESSAGES

    lines = ["# Validation messages, one per rule. A size rule (min, max, between...) has one per kind of value.",
             "translations = {"]
    for rule, message in MESSAGES.items():
        if isinstance(message, dict):
            lines.append(f"    {rule!r}: {{")
            lines.extend(f"        {kind!r}: {text!r}," for kind, text in message.items())
            lines.append("    },")
        else:
            lines.append(f"    {rule!r}: {message!r},")
    lines.append("}")
    return "\n".join(lines) + "\n"


def langPath(root: Path) -> Path:
    """The application's language folder: lang, or resources/lang in a project that only has that one."""
    folder, legacy = root / "lang", root / "resources" / "lang"
    return folder if folder.is_dir() or not legacy.is_dir() else legacy


def _overlay(base: dict[str, Any], lines: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in lines.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _overlay(merged[key], value)
        else:
            merged[key] = value
    return merged


def _loadGroup(folder: Path, locale: str, group: str) -> dict[str, Any] | None:
    lines = _loadPython(folder / locale / f"{group}.py")
    if lines is None:
        jsonFile = folder / locale / f"{group}.json"
        if jsonFile.is_file():
            lines = json.loads(jsonFile.read_text(encoding="utf-8"))
    return lines


def _loadPython(file: Path) -> dict[str, Any] | None:
    if not file.is_file():
        return None
    spec = importlib.util.spec_from_file_location(f"venom_lang.{file.parent.name}.{file.stem}", file)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    lines = getattr(module, "translations", None)
    if lines is None:
        lines = getattr(module, "lines", None)
    if lines is None:
        lines = {name: value for name, value in vars(module).items() if not name.startswith("_") and isinstance(value, (str, dict))}
    return dict(lines)


class LangFacade:
    translator = Translator()

    @classmethod
    def configure(cls, path: Path | None, locale: str, fallback: str | None) -> None:
        cls.translator = Translator(path, locale, fallback)

    @classmethod
    def get(cls, key: str, replace: dict[str, Any] | None = None, locale: str | None = None, fallback: bool = True) -> Any:
        return cls.translator.get(key, replace, locale, fallback)

    @classmethod
    def choice(cls, key: str, number: Any, replace: dict[str, Any] | None = None, locale: str | None = None) -> str:
        return cls.translator.choice(key, number, replace, locale)

    @classmethod
    def has(cls, key: str, locale: str | None = None, fallback: bool = True) -> bool:
        return cls.translator.has(key, locale, fallback)

    @classmethod
    def hasForLocale(cls, key: str, locale: str | None = None) -> bool:
        return cls.translator.hasForLocale(key, locale)

    @classmethod
    def getLocale(cls) -> str:
        return cls.translator.getLocale()

    @classmethod
    def setLocale(cls, locale: str) -> None:
        cls.translator.setLocale(locale)

    @classmethod
    def locale(cls) -> str:
        return cls.translator.getLocale()

    @classmethod
    def getFallback(cls) -> str | None:
        return cls.translator.getFallback()

    @classmethod
    def setFallback(cls, locale: str | None) -> None:
        cls.translator.setFallback(locale)

    @classmethod
    def isLocale(cls, locale: str) -> bool:
        return cls.translator.isLocale(locale)

    @classmethod
    def addNamespace(cls, namespace: str, hint: str | Path) -> None:
        cls.translator.addNamespace(namespace, hint)

    @classmethod
    def addJsonPath(cls, path: str | Path) -> None:
        cls.translator.addJsonPath(path)

    @classmethod
    def addLines(cls, lines: dict[str, Any], locale: str, namespace: str = "*") -> None:
        cls.translator.addLines(lines, locale, namespace)

    @classmethod
    def addLoader(cls, loader: Callable[[str, str], dict[str, Any] | None]) -> None:
        cls.translator.addLoader(loader)

    @classmethod
    def handleMissingKeysUsing(cls, callback: Callable[[str, str, str], Any] | None) -> None:
        cls.translator.handleMissingKeysUsing(callback)

    @classmethod
    def flush(cls) -> None:
        cls.translator.flush()


Lang = LangFacade


def __(key: str | None = None, replace: dict[str, Any] | None = None, locale: str | None = None) -> Any:  # noqa: N807
    if key is None:
        return None
    return Lang.get(key, replace, locale)


def trans(key: str | None = None, replace: dict[str, Any] | None = None, locale: str | None = None) -> Any:
    return Lang if key is None else Lang.get(key, replace, locale)


def trans_choice(key: str, number: Any, replace: dict[str, Any] | None = None, locale: str | None = None) -> str:
    return Lang.choice(key, number, replace, locale)


def bootTranslation(app: Any) -> None:
    from venom.support.config import config

    Lang.configure(langPath(app.path()), str(config("app.locale") or "en"), config("app.fallback_locale", "en"))


__all__ = ["Lang", "LangFacade", "Translator", "__", "bootTranslation", "langPath", "publishableFiles", "trans", "trans_choice"]
