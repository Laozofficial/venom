"""The error page that teaches.

With APP_DEBUG on, an unhandled exception renders a page that says, in plain English, what went wrong
and how to fix it, then shows the stack with the project's own code open and the framework's frames
folded away. API clients get the same as JSON. With APP_DEBUG off, visitors see a plain 500 page.
The pages themselves are in venom.foundation.error_page.

An exception can teach on its own by carrying `explanation`, `solution` and `docsUrl` attributes.
Everything else goes through the Solutions registry, which knows the common beginner mistakes:

    from venom.foundation.errors import Solutions

    Solutions.register(
        lambda error: isinstance(error, PaymentDeclined),
        explanation='The card was declined by the payment provider.',
        solution='Ask the customer for another card, or retry with a smaller amount.',
    )
"""

from __future__ import annotations

import linecache
import os
import re
import sys
import sysconfig
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

DOCS = "https://github.com/Laozofficial/venom/blob/main/docs"


@dataclass
class Solution:
    title: str
    explanation: str
    solution: str
    docsUrl: str | None = None
    command: str | None = None


@dataclass
class Frame:
    file: str
    line: int
    function: str
    code: list[tuple[int, str]] = field(default_factory=list)
    isApplication: bool = False

    @property
    def relativeFile(this) -> str:
        return this.file


class SolutionRegistry:
    def __init__(this) -> None:
        this.entries: list[tuple[Callable[[BaseException], Any], Callable[[BaseException], Solution]]] = []

    def register(this, matches: Callable[[BaseException], Any], explanation: str | Callable[[BaseException], str],
                 solution: str | Callable[[BaseException], str], title: str | Callable[[BaseException], str] | None = None,
                 docsUrl: str | None = None, command: str | Callable[[BaseException], str | None] | None = None,
                 builtIn: bool = False) -> None:
        """An app's own solutions are checked before the built-in ones; built-ins keep the order they were written in."""
        def build(error: BaseException) -> Solution:
            def text(value: Any) -> Any:
                return value(error) if callable(value) else value

            return Solution(text(title) or _headline(type(error).__name__), text(explanation), text(solution), docsUrl, text(command))

        if builtIn:
            this.entries.append((matches, build))
        else:
            this.entries.insert(0, (matches, build))

    def find(this, error: BaseException) -> Solution | None:
        explanation = getattr(error, "explanation", None)
        if isinstance(explanation, str) and explanation:
            return Solution(getattr(error, "title", None) or _headline(type(error).__name__), explanation,
                            getattr(error, "solution", "") or "", getattr(error, "docsUrl", None), getattr(error, "command", None))
        for matches, build in this.entries:
            try:
                if matches(error):
                    return build(error)
            except Exception:  # noqa: BLE001  (a broken matcher must never hide the real error)
                continue
        return None

    def clear(this) -> None:
        this.entries = []


Solutions = SolutionRegistry()


def _message(error: BaseException) -> str:
    return str(error)


def _missingModule(error: BaseException) -> str:
    return getattr(error, "name", None) or ""


# PHP functions people reach for in a template, and what to write in Fang, whose expressions are Python.
PHP_FUNCTIONS = {
    "implode": "', '.join(items)",
    "explode": "text.split(',')",
    "strlen": "len(text)",
    "strtoupper": "text.upper()",
    "strtolower": "text.lower()",
    "ucfirst": "text.capitalize()",
    "ucwords": "text.title()",
    "trim": "text.strip()",
    "str_replace": "text.replace('old', 'new')",
    "substr": "text[start:end]",
    "str_contains": "'needle' in text",
    "str_starts_with": "text.startswith('prefix')",
    "str_ends_with": "text.endswith('suffix')",
    "in_array": "value in items",
    "array_keys": "list(values.keys())",
    "array_values": "list(values.values())",
    "array_merge": "first + second",
    "array_key_exists": "'key' in values",
    "array_map": "[change(item) for item in items]",
    "array_filter": "[item for item in items if item]",
    "is_null": "value is None",
    "is_array": "isinstance(value, list)",
    "intval": "int(value)",
    "floatval": "float(value)",
    "strval": "str(value)",
    "number_format": "f'{amount:,.2f}'",
    "sprintf": "f'{name} has {total} posts'",
    "json_encode": "the @json directive",
    "date": "moment.format('Y-m-d')",
    "nl2br": "{!! nl2br(e(text)) !!} is PHP: split the text into lines and print each in a <p> or with <br>",
    "htmlspecialchars": "nothing: {{ }} already escapes what it prints",
}


def _undefinedName(error: BaseException) -> str:
    """The name Python or Fang could not find, or an empty string."""
    found = re.search(r"Undefined variable \$(\w+)", _message(error)) or re.search(r"name '(\w+)' is not defined", _message(error))
    return found.group(1) if found else ""


def _registerDefaults() -> None:
    def register(*args: Any, **kwargs: Any) -> None:
        Solutions.register(*args, builtIn=True, **kwargs)

    register(lambda error: _undefinedName(error) in PHP_FUNCTIONS,
             title=lambda error: f"{_undefinedName(error)}() is a PHP function",
             explanation=lambda error: f"The code calls {_undefinedName(error)}(), which exists in PHP and not in Python. Fang templates look "
                                       f"like Blade, but what goes inside {{{{ }}}} and the directives is Python.",
             solution=lambda error: f"Write the Python for it: {PHP_FUNCTIONS[_undefinedName(error)]}. When it takes more than a short "
                                    f"expression, prepare the value in the controller and pass it to the view.")
    register(lambda error: isinstance(error, ModuleNotFoundError) and _missingModule(error).startswith(("app.", "database.", "routes.", "config.")),
             title="A project file could not be imported",
             explanation=lambda error: f"Python looked for the module {_missingModule(error)} and found no file for it. Every dotted name "
                                       f"maps to a path: {_missingModule(error)} is {_missingModule(error).replace('.', '/')}.py under the project folder.",
             solution="Check the spelling and capitals of the import (Linux cares about capitals, Windows does not), and that the file "
                      "exists. Generators create files in the right place: venom make:model, make:controller and friends.")
    register(lambda error: isinstance(error, ModuleNotFoundError),
             title="A package is not installed",
             explanation=lambda error: f"The code imports {_missingModule(error)}, but no package by that name is installed in the Python "
                                       f"environment that is running this app.",
             solution=lambda error: f"Install it into the project's virtual environment: python -m pip install {(_missingModule(error) or '').split('.')[0]}. "
                                    f"If it is installed, the app is probably running under a different Python; activate the project's .venv first.",
             command=lambda error: f"python -m pip install {(_missingModule(error) or '').split('.')[0]}")
    register(lambda error: "no such table" in _message(error) or ("relation" in _message(error) and "does not exist" in _message(error))
             or "doesn't exist" in _message(error) and "Table" in _message(error),
             title="The table does not exist yet",
             explanation="The query asked the database for a table it does not have. Tables come from migrations, and the migration "
                         "that creates this one has not run against this database.",
             solution="Run the migrations. If there is no migration for the table, create one with the model: "
                      "venom make:model Post --migration, fill in the columns, then migrate.",
             command="venom migrate")
    register(lambda error: "no such column" in _message(error) or "Unknown column" in _message(error)
             or ("column" in _message(error) and "does not exist" in _message(error)),
             title="The column does not exist",
             explanation="The query named a column the table does not have. Either the name is misspelled, or a migration that adds it has not run.",
             solution="Compare the name with the migration that created the table. To add a column, write a new migration "
                      "(venom make:migration add_slug_to_posts_table) and run venom migrate.",
             command="venom migrate:status")
    register(lambda error: type(error).__name__ == "MassAssignmentException",
             title="The attribute is not fillable",
             explanation="Model.create() and fill() only accept attributes the model lists as fillable, so a form cannot set "
                         "columns like is_admin behind your back.",
             solution="Add the attribute to the model's fillable list, for example fillable = ['title', 'body'], or set it "
                      "directly with post.title = '...' before post.save().")
    register(lambda error: type(error).__name__ == "RelationNotFound",
             title="The relationship is not declared",
             explanation="Code asked the model for a relationship it does not declare. Relationships are class attributes on the model.",
             solution="Declare it on the model, for example comments = HasMany('Comment') or author = BelongsTo('User'), and check the "
                      "name used in with_(), load() and whenLoaded() matches it exactly.")
    register(lambda error: isinstance(error, AttributeError) and "has no attribute or relationship named" in _message(error),
             title="The model has no such attribute",
             explanation="The model was asked for an attribute that is neither a loaded column nor a declared relationship. "
                         "Columns only exist on a model once they come back from the database or are set on it.",
             solution="Check the column name in the migration, select it if the query limits columns, or declare the relationship on the model.")
    register(lambda error: type(error).__name__ in {"ViewNotFound", "TemplateNotFound"} or ("View [" in _message(error) and "not found" in _message(error)),
             title="The view file was not found",
             explanation="view('posts.index') looks for resources/views/posts/index.fang.html. Dots are folders.",
             solution="Create the file at that path, or fix the name passed to view(). venom make:view posts.index creates it.")
    register(lambda error: type(error).__name__ == "FangError",
             title="The template has an error",
             explanation="The Fang template could not be compiled or rendered. The message names the view and the line.",
             solution="Open the view at that line. Common causes: a missing @endif or @endforeach, a variable the controller did not pass, "
                      "or PHP syntax that has no Python meaning.")
    register(lambda error: isinstance(error, TypeError) and re.search(r"missing \d+ required positional argument", _message(error)) is not None
             and "this" not in _message(error),
             title="The action did not get an argument it needs",
             explanation=lambda error: f"{_message(error)}. Route parameters reach the action by name: Route.get('/posts/{{post}}', ...) "
                                       f"passes a parameter called post.",
             solution="Make the parameter names in the route and in the action's signature match, or give the parameter a default value.")
    register(lambda error: "APP_KEY" in _message(error) or "No application encryption key" in _message(error),
             title="The application key is missing",
             explanation="Sessions, cookies and encryption need APP_KEY in .env. A new project gets one; a copied .env may not have it.",
             solution="Generate one.", command="venom key:generate")
    register(lambda error: type(error).__name__ == "NoDatabaseConfigured",
             title="No database package is installed",
             explanation="Venom's core has no ORM of its own. A database package's service provider tells it where the "
                         "database is; VenomORM's is discovered as soon as venomorm is installed.",
             solution="Install VenomORM, or register your own ORM's provider in bootstrap/providers.py (docs/design.md, section 16). "
                      "For a feature that needs no database, pick a driver without one: file, array or redis.",
             command='pip install "venom-framework[venomorm]"')
    register(lambda error: isinstance(error, ImportError) and "is not part of venom: it comes from the ORM" in _message(error),
             title="Database classes come from the ORM, not from venom",
             explanation=lambda error: _message(error),
             solution="Import models, migrations, seeders and factories from venomorm: `from venomorm import Model, HasMany`.")
    register(lambda error: isinstance(error, LookupError) and "No factory found" in _message(error),
             title="The model has no factory",
             explanation="Model.factory() looks for database/factories/<Model>Factory.py.",
             solution="Generate it and fill in definition().", command=lambda error: f"venom make:factory {_message(error).split(' ')[3].rstrip(':')}Factory")
    register(lambda error: type(error).__name__ == "StrayRequestException",
             title="A faked test made a real HTTP request",
             explanation="Http.preventStrayRequests() is on, and this request matched none of the patterns given to Http.fake().",
             solution="Add a pattern for this URL to Http.fake({...}), or allow real requests again with Http.allowStrayRequests().")
    register(lambda error: type(error).__name__ == "ConnectionException" and "http" in type(error).__module__,
             title="The remote server could not be reached",
             explanation="The HTTP client could not connect, or the request timed out before an answer came back.",
             solution="Check the URL and that the service is up. For slow services raise the limit with Http.timeout(30); "
                      "for flaky ones add Http.retry(3, 100).")
    register(lambda error: type(error).__name__ in {"OperationalError", "InterfaceError"} and any(word in _message(error).lower() for word in
             ("connection refused", "can't connect", "could not connect", "unable to open database", "access denied", "authentication failed")),
             title="The database could not be reached",
             explanation="The connection settings in config/database.py (read from .env) do not lead to a running database that accepts them.",
             solution="Check DB_CONNECTION, DB_HOST, DB_PORT, DB_DATABASE, DB_USERNAME and DB_PASSWORD in .env, and that the database "
                      "server is running. For SQLite, the database file's folder must exist.")
    register(lambda error: type(error).__name__ in {"IntegrityError"} and ("UNIQUE" in _message(error) or "Duplicate entry" in _message(error)
             or "duplicate key" in _message(error)),
             title="A unique column got a duplicate value",
             explanation="The table has a unique index, and the row being saved repeats a value another row already has.",
             solution="Validate first with the unique rule, Rule.unique('users').ignore(user), so the user sees a message instead of a 500.")
    register(lambda error: type(error).__name__ == "ValidationException",
             title="The input did not pass validation",
             explanation="Validation failures normally become a redirect or a 422 response. Seeing this page means one was raised "
                         "outside a request, for example in a command or a queued job.",
             solution="Catch ValidationException there and read error.errors(), or validate with Validator(...).fails() instead.")
    register(lambda error: isinstance(error, KeyError) and type(error) is KeyError,
             title="A key was not in the dict",
             explanation=lambda error: f"The code read the key {repr(error.args[0]) if error.args else ''} from a dict that does not have it.",
             solution="Use .get(key, default) when the key may be absent, or request.input('name') for form fields, which returns None "
                      "instead of failing.")
    register(lambda error: isinstance(error, RecursionError),
             title="A function kept calling itself",
             explanation="Something called itself until Python gave up. In a model this is often an accessor or event that saves the model again.",
             solution="Look for the repeating frame below; break the loop, or use saveQuietly() inside model events.")

    # Python's everyday errors, last, so anything more specific above is found first
    register(lambda error: isinstance(error, AttributeError) and "'NoneType' object has no attribute" in _message(error),
             title="Something that was expected is None",
             explanation="The code used a value as an object, and the value was None. Usually a lookup found nothing: Model.find() and "
                         "first() return None for a missing row, request.user() returns None for a guest, and a dict's get() returns "
                         "None for a missing key.",
             solution="Check the value before using it, or ask for it in a way that fails clearly: findOrFail() and firstOrFail() answer "
                      "404 for a missing row, and the auth middleware keeps guests out of the action.")
    register(lambda error: isinstance(error, NameError),
             title="A name is used that Python does not know",
             explanation=lambda error: f"The code uses {_undefinedName(error) or 'a name'}, and nothing by that name was defined or imported "
                                       f"where it runs.",
             solution="Check the spelling and capitals, and that the name is imported at the top of the file. Inside a view, pass it "
                      "from the controller.")
    register(lambda error: isinstance(error, TypeError) and "object is not callable" in _message(error),
             title="Something was called that is not a function",
             explanation="Round brackets were put after a value that is not a function or a method. Often it is an attribute read as "
                         "if it were a method, such as page.items() where page.items is already the list.",
             solution="Remove the brackets, or check the name: a variable may have replaced a function of the same name.")
    register(lambda error: isinstance(error, TypeError) and ("positional argument" in _message(error) or "unexpected keyword argument" in _message(error)
             or "required positional" in _message(error)),
             title="A function was called with the wrong arguments",
             explanation="The call passes more, fewer or differently named arguments than the function accepts. For a controller action, "
                         "the arguments must match the route's parameters by name.",
             solution="Compare the call with the function's definition. For an action, name its parameters after the {parameters} in the "
                      "route, and give optional ones a default.")
    register(lambda error: isinstance(error, AttributeError),
             title="The object has no such attribute",
             explanation="The code read an attribute or called a method that the object does not have.",
             solution="Check the spelling and capitals, and that the object is the kind you expect: print(type(value)) or dump(value) "
                      "just before the failing line shows what it really is.")
    register(lambda error: isinstance(error, IndexError),
             title="The list is shorter than the code expects",
             explanation="The code read a position in a list that is past its end, often the first item of an empty list.",
             solution="Check the length first, or use a method that allows for nothing: collection.first() returns None for an empty "
                      "collection.")
    register(lambda error: isinstance(error, FileNotFoundError),
             title="A file or folder is not there",
             explanation=lambda error: f"The code opened {getattr(error, 'filename', None) or 'a path'}, and nothing exists at that path.",
             solution="Check the path. Build paths from the project with basePath(), storagePath() and publicPath() so they do not depend "
                      "on the folder the app was started from.")
    register(lambda error: isinstance(error, PermissionError),
             title="The app may not read or write that path",
             explanation=lambda error: f"The operating system refused access to {getattr(error, 'filename', None) or 'a path'}.",
             solution="Give the user that runs the app write access to storage/ and bootstrap/cache, and check nothing else holds the file open.")
    register(lambda error: isinstance(error, ZeroDivisionError),
             title="A number was divided by zero",
             explanation="The divisor was zero when the line ran, often a count of rows that turned out to be empty.",
             solution="Check for zero before dividing, and decide what the answer should be when there is nothing to divide by.")


_registerDefaults()


def _headline(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", " ", name).strip()


# Frames ---------------------------------------------------------------------------------------------

def _libraryRoots() -> list[str]:
    roots = set()
    for key in ("stdlib", "platstdlib", "purelib", "platlib"):
        path = sysconfig.get_paths().get(key)
        if path:
            roots.add(os.path.normcase(os.path.abspath(path)))
    for path in sys.path:
        if path and ("site-packages" in path or "dist-packages" in path):
            roots.add(os.path.normcase(os.path.abspath(path)))
    import venom

    roots.add(os.path.normcase(os.path.dirname(os.path.abspath(venom.__file__))))
    for packageName in ("venom_console", "venomorm", "fang", "venom_auth", "venom_validator", "starlette", "anyio"):
        module = sys.modules.get(packageName)
        if module is not None and getattr(module, "__file__", None):
            roots.add(os.path.normcase(os.path.dirname(os.path.abspath(module.__file__))))
    return sorted(roots, key=len, reverse=True)


def _projectRoot() -> str | None:
    """The folder of the application that is running, or of the project the command was started in."""
    try:
        from venom.foundation.application import Application

        return os.path.normcase(os.path.abspath(str(Application.current().basePath)))
    except Exception:  # noqa: BLE001  (no application yet: fall back to the folder we are in)
        pass
    try:
        from venom.support.project import basePath

        return os.path.normcase(os.path.abspath(str(basePath())))
    except Exception:  # noqa: BLE001
        return None


def collectFrames(error: BaseException, context: int = 6) -> list[Frame]:
    roots = _libraryRoots()
    project = _projectRoot()
    frames: list[Frame] = []
    for summary in traceback.extract_tb(error.__traceback__):
        filename = summary.filename
        normalised = os.path.normcase(os.path.abspath(filename)) if not filename.startswith("<") else filename
        isLibrary = any(normalised.startswith(root) for root in roots)
        isProject = project is not None and normalised.startswith(project) and ".venv" not in normalised and "site-packages" not in normalised
        isApplication = isProject or (not isLibrary and not filename.startswith("<"))
        lineNumber = summary.lineno or 0
        code = []
        if lineNumber and not filename.startswith("<"):
            start = max(lineNumber - context, 1)
            for number in range(start, lineNumber + context + 1):
                text = linecache.getline(filename, number)
                if not text and number > lineNumber:
                    break
                code.append((number, text.rstrip("\n")))
        frames.append(Frame(_displayPath(filename, project), lineNumber, summary.name, code, isApplication))
    template = _templateFrame(error, project, context)
    if template is not None:
        frames.append(template)
    return frames


def _templateFrame(error: BaseException, project: str | None, context: int) -> Frame | None:
    """A frame for the Fang template an error came from, so the page shows the template's own lines.

    A compiled template is not a file Python can show, so without this the stack would end in the framework."""
    current: BaseException | None = error
    seen = 0
    while current is not None and seen < 8:
        name, line = getattr(current, "view", None), getattr(current, "line", None)
        if type(current).__name__ == "FangError" and isinstance(name, str) and isinstance(line, int):
            try:
                from venom.view import viewPath

                path = viewPath(name)
                lines = Path(path).read_text(encoding="utf-8").splitlines()
            except Exception:  # noqa: BLE001  (a template that cannot be read is simply not shown)
                return None
            start = max(line - context, 1)
            code = [(number, lines[number - 1]) for number in range(start, min(line + context, len(lines)) + 1)]
            return Frame(_displayPath(str(path), project), line, "view", code, True)
        current = current.__cause__ or current.__context__
        seen += 1
    return None


def originOf(frames: list[Frame]) -> Frame | None:
    """The frame to open first: the newest one in the project's own code, or the newest of all."""
    return next((frame for frame in reversed(frames) if frame.isApplication), frames[-1] if frames else None)


def _displayPath(filename: str, project: str | None) -> str:
    if project and os.path.normcase(os.path.abspath(filename)).startswith(project):
        return os.path.relpath(filename, project).replace("\\", "/")
    try:
        import venom

        package = os.path.dirname(os.path.abspath(venom.__file__))
        if os.path.normcase(os.path.abspath(filename)).startswith(os.path.normcase(package)):
            return os.path.relpath(filename, os.path.dirname(package)).replace("\\", "/")
    except Exception:  # noqa: BLE001
        pass
    for marker in ("site-packages", "dist-packages"):
        if marker in filename:
            return filename.split(marker, 1)[1].lstrip("\\/").replace("\\", "/")
    return filename.replace("\\", "/")


# Rendering ------------------------------------------------------------------------------------------

def errorPayload(error: BaseException, request: Any = None) -> dict[str, Any]:
    solution = Solutions.find(error)
    frames = collectFrames(error)
    origin = originOf(frames)
    payload: dict[str, Any] = {
        "message": str(error) or type(error).__name__,
        "exception": f"{type(error).__module__}.{type(error).__qualname__}",
        "file": origin.file if origin else None,
        "line": origin.line if origin else None,
        "trace": [{"file": frame.file, "line": frame.line, "function": frame.function, "application": frame.isApplication} for frame in frames],
    }
    if solution is not None:
        payload["solution"] = {"title": solution.title, "explanation": solution.explanation, "fix": solution.solution,
                               "command": solution.command, "docs": solution.docsUrl}
    return payload


from venom.foundation.error_page import renderErrorPage, statusPage  # noqa: E402  (it builds on the names above)

__all__ = ["Frame", "PHP_FUNCTIONS", "Solution", "SolutionRegistry", "Solutions", "collectFrames", "errorPayload", "originOf",
           "renderErrorPage", "statusPage"]
