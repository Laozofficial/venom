"""Feature and unit test support, modelled on Laravel's TestCase.

    class ExampleTest(TestCase):
        def test_home(this):
            this.get('/').assertStatus(200).assertSee('Welcome')

Besides the HTTP helpers, TestCase has the database assertions (assertDatabaseHas and the rest),
this.seed(), this.artisan(...) with expectsQuestion and assertExitCode, this.mock/partialMock/spy,
time travel (this.travel(5).minutes(), freezeTime) and the auth assertions. Exceptions.fake()
records reported exceptions. Under `venom test --parallel` each process gets its own test database
(ParallelTesting).

A test method may be `async def`; it is awaited on an event loop of its own, together with
`async def asyncSetUp(this)` and `async def asyncTearDown(this)` when the class has them:

    class OrderTest(TestCase):
        async def test_total(this):
            order = await Order.query().first()
            this.assertEqual(order.total, 30)
"""

from __future__ import annotations

import io
import re
import sys
import unittest
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any, Callable
from unittest import mock as mockLibrary
from urllib.parse import urlsplit, urlunsplit

from starlette.testclient import TestClient

from venom.prompts import Prompt
from venom.support.parallel_testing import ParallelTesting
from venom.support.project import projectApplication


class TestResponse:
    def __init__(this, response: Any) -> None:
        this.response = response
        this.status = response.status_code
        this.text = response.text

    def json(this, key: str | None = None) -> Any:
        data = this.response.json()
        return data if key is None else data.get(key)

    def assertStatus(this, status: int) -> "TestResponse":
        assert this.status == status, f"Expected status {status} but received {this.status}.\n{this.text[:500]}"
        return this

    def assertOk(this) -> "TestResponse":
        return this.assertStatus(200)

    def assertCreated(this) -> "TestResponse":
        return this.assertStatus(201)

    def assertNoContent(this) -> "TestResponse":
        return this.assertStatus(204)

    def assertNotFound(this) -> "TestResponse":
        return this.assertStatus(404)

    def assertForbidden(this) -> "TestResponse":
        return this.assertStatus(403)

    def assertUnauthorized(this) -> "TestResponse":
        return this.assertStatus(401)

    def assertRedirect(this, location: str | None = None) -> "TestResponse":
        assert this.status in (301, 302, 303, 307, 308), f"Expected a redirect but received {this.status}."
        if location is not None:
            actual = this.response.headers.get("location") or ""
            matches = actual == location or (location.startswith("/") and _pathOf(actual) == location) \
                or (actual.startswith("/") and _pathOf(location) == actual)
            assert matches, f"Expected redirect to {location} but it went to {actual}."
        return this

    def assertSee(this, text: str) -> "TestResponse":
        assert text in this.text, f"Could not find [{text}] in the response."
        return this

    def assertDontSee(this, text: str) -> "TestResponse":
        assert text not in this.text, f"Found [{text}] in the response but it should not be there."
        return this

    def assertJson(this, expected: dict) -> "TestResponse":
        data = this.response.json()
        for key, value in expected.items():
            assert data.get(key) == value, f"Expected JSON key [{key}] to be {value!r}, got {data.get(key)!r}."
        return this

    def assertJsonPath(this, path: str, value: Any) -> "TestResponse":
        current = this.response.json()
        for part in path.split("."):
            current = current[int(part)] if isinstance(current, list) else current[part]
        assert current == value, f"Expected [{path}] to be {value!r}, got {current!r}."
        return this

    def assertHeader(this, name: str, value: str | None = None) -> "TestResponse":
        assert name.lower() in this.response.headers, f"Header [{name}] is missing."
        if value is not None:
            assert this.response.headers[name] == value
        return this

    def assertUnprocessable(this) -> "TestResponse":
        return this.assertStatus(422)

    def assertSuccessfulPrecognition(this) -> "TestResponse":
        this.assertNoContent()
        return this.assertHeader("Precognition-Success", "true")

    def assertJsonValidationErrors(this, keys: str | list[str] | dict[str, str]) -> "TestResponse":
        errors = this.response.json().get("errors", {})
        wanted = keys if isinstance(keys, (list, dict)) else [keys]
        for key in wanted:
            assert key in errors, f"Failed to find a validation error for [{key}]. Errors: {list(errors)}"
            if isinstance(keys, dict):
                assert any(keys[key] in message for message in errors[key]), (
                    f"Expected [{key}] to carry {keys[key]!r}, got {errors[key]!r}.")
        return this

    def assertJsonMissingValidationErrors(this, keys: str | list[str] | None = None) -> "TestResponse":
        errors = this.response.json().get("errors", {}) if this.response.headers.get("content-type", "").startswith("application/json") else {}
        for key in ([keys] if isinstance(keys, str) else (keys or list(errors))):
            assert key not in errors, f"Found an unexpected validation error for [{key}]: {errors[key]!r}"
        return this

    def assertValid(this, keys: str | list[str] | None = None) -> "TestResponse":
        if this.status == 422:
            return this.assertJsonMissingValidationErrors(keys)
        session = this._sessionErrors()
        for key in ([keys] if isinstance(keys, str) else (keys or list(session))):
            assert key not in session, f"Found an unexpected validation error for [{key}] in the session."
        return this

    def assertInvalid(this, keys: str | list[str] | dict[str, str]) -> "TestResponse":
        if this.status == 422:
            return this.assertJsonValidationErrors(keys)
        return this.assertSessionHasErrors(keys)

    def assertSessionHasErrors(this, keys: str | list[str] | dict[str, str]) -> "TestResponse":
        errors = this._sessionErrors()
        wanted = keys if isinstance(keys, (list, dict)) else [keys]
        for key in wanted:
            assert key in errors, f"Session is missing an error for [{key}]. Errors: {list(errors)}"
            if isinstance(keys, dict):
                assert any(keys[key] in message for message in errors[key]), (
                    f"Expected [{key}] to carry {keys[key]!r}, got {errors[key]!r}.")
        return this

    def assertSessionHasNoErrors(this) -> "TestResponse":
        errors = this._sessionErrors()
        assert not errors, f"Session has unexpected errors: {errors!r}"
        return this

    def assertSessionHas(this, key: str, value: Any = None) -> "TestResponse":
        data = this._sessionData()
        assert key in data, f"Session is missing [{key}]."
        if value is not None:
            assert data[key] == value, f"Expected session [{key}] to be {value!r}, got {data[key]!r}."
        return this

    def _sessionErrors(this) -> dict:
        return dict(this._sessionData().get("errors") or {})

    def _sessionData(this) -> dict:
        reader = getattr(this, "_sessionReader", None)
        return reader() if reader is not None else {}


    # JSON -----------------------------------------------------------------------------------------

    def assertExactJson(this, expected: Any) -> "TestResponse":
        data = this.response.json()
        assert data == expected, f"The JSON does not match exactly.\nExpected: {expected!r}\nActual:   {data!r}"
        return this

    def assertJsonFragment(this, fragment: dict) -> "TestResponse":
        """Somewhere in the JSON there is an object holding every key and value of the fragment."""
        assert _containsFragment(this.response.json(), fragment), f"Unable to find the JSON fragment {fragment!r} in the response."
        return this

    def assertJsonMissing(this, fragment: dict) -> "TestResponse":
        assert not _containsFragment(this.response.json(), fragment), f"Found the unexpected JSON fragment {fragment!r} in the response."
        return this

    def assertJsonStructure(this, structure: Any = None, data: Any = None) -> "TestResponse":
        """The keys exist: ['id', 'name', 'author' => [...]] is written {'author': ['name']}; '*' checks every item of a list."""
        _assertStructure(structure, this.response.json() if data is None else data, "")
        return this

    def assertJsonCount(this, count: int, key: str | None = None) -> "TestResponse":
        data = this.response.json()
        if key is not None:
            data = _dataGet(data, key)
        size = len(data) if data is not None else 0
        assert size == count, f"Expected {count} items{f' in [{key}]' if key else ''}, found {size}."
        return this

    def assertJsonMissingPath(this, path: str) -> "TestResponse":
        assert _dataGet(this.response.json(), path, _MISSING) is _MISSING, f"Found the unexpected path [{path}] in the JSON."
        return this

    def assertJsonIsArray(this, key: str | None = None) -> "TestResponse":
        data = this.response.json() if key is None else _dataGet(this.response.json(), key)
        assert isinstance(data, list), "The JSON is not a list."
        return this

    def assertJsonIsObject(this, key: str | None = None) -> "TestResponse":
        data = this.response.json() if key is None else _dataGet(this.response.json(), key)
        assert isinstance(data, dict), "The JSON is not an object."
        return this

    # Status families ---------------------------------------------------------------------------------

    def assertSuccessful(this) -> "TestResponse":
        assert 200 <= this.status < 300, f"Expected a successful status but received {this.status}.\n{this.text[:500]}"
        return this

    def assertServerError(this) -> "TestResponse":
        assert 500 <= this.status < 600, f"Expected a server error but received {this.status}."
        return this

    def assertClientError(this) -> "TestResponse":
        assert 400 <= this.status < 500, f"Expected a client error but received {this.status}."
        return this

    # Views ------------------------------------------------------------------------------------------

    def _view(this) -> Any:
        rendered = getattr(this, "renderedView", None)
        assert rendered is not None, "The response is not a view."
        return rendered

    def assertViewIs(this, name: str) -> "TestResponse":
        actual = this._view().name
        assert actual == name, f"Expected the view [{name}] but [{actual}] was rendered."
        return this

    def assertViewHas(this, key: str | dict, value: Any = None) -> "TestResponse":
        if isinstance(key, dict):
            return this.assertViewHasAll(key)
        data = this._view().data
        found = _dataGet(data, key, _MISSING)
        assert found is not _MISSING, f"Failed asserting that the view has [{key}]."
        if value is not None:
            if callable(value) and not isinstance(value, type):
                assert value(found), f"The view data [{key}] did not pass the check."
            else:
                assert found == value, f"Expected the view data [{key}] to be {value!r}, got {found!r}."
        return this

    def assertViewHasAll(this, bindings: dict | list) -> "TestResponse":
        if isinstance(bindings, dict):
            for key, value in bindings.items():
                this.assertViewHas(key, value)
        else:
            for key in bindings:
                this.assertViewHas(key)
        return this

    def assertViewMissing(this, key: str) -> "TestResponse":
        assert _dataGet(this._view().data, key, _MISSING) is _MISSING, f"The view has [{key}], but it should not."
        return this

    # Cookies, redirects, downloads ----------------------------------------------------------------

    def _cookies(this) -> dict[str, Any]:
        jar: dict[str, Any] = {}
        headers = this.response.headers
        values = headers.get_list("set-cookie") if hasattr(headers, "get_list") else [headers.get("set-cookie", "")]
        for header in values:
            parsed = SimpleCookie()
            try:
                parsed.load(header)
            except Exception:  # noqa: BLE001  (an odd header is not ours to judge)
                continue
            for name, morsel in parsed.items():
                jar[name] = morsel
        return jar

    def assertCookie(this, name: str, value: Any = None, encrypted: bool = True) -> "TestResponse":
        """The response sets this cookie, with this value. An encrypted cookie is decrypted first,
        as Laravel does; pass encrypted=False (or use assertPlainCookie) to compare the raw value."""
        cookies = this._cookies()
        assert name in cookies, f"Cookie [{name}] not present on the response."
        if value is not None:
            actual = cookies[name].value
            if encrypted:
                actual = _decryptTestCookie(name, actual)
            assert actual == str(value), f"Cookie [{name}] was found, but its value is [{actual}]."
        return this

    def assertPlainCookie(this, name: str, value: Any = None) -> "TestResponse":
        return this.assertCookie(name, value, encrypted=False)

    def assertCookieMissing(this, name: str) -> "TestResponse":
        assert name not in this._cookies(), f"Cookie [{name}] is present on the response."
        return this

    def assertCookieExpired(this, name: str) -> "TestResponse":
        cookies = this._cookies()
        assert name in cookies, f"Cookie [{name}] not present on the response."
        maxAge = cookies[name]["max-age"]
        assert str(maxAge) in ("0", "-1") or cookies[name].value == "", f"Cookie [{name}] is not expired."
        return this

    def assertRedirectToRoute(this, name: str, parameters: dict | None = None) -> "TestResponse":
        from venom.support.helpers import route

        return this.assertRedirect(route(name, parameters or {}) if parameters else route(name))

    def assertDownload(this, filename: str | None = None) -> "TestResponse":
        disposition = this.response.headers.get("content-disposition", "")
        assert disposition.lower().startswith("attachment"), "The response does not offer a file download."
        if filename is not None:
            assert filename in disposition, f"Expected the download to be named [{filename}], got [{disposition}]."
        return this

    def assertSessionMissing(this, key: str) -> "TestResponse":
        assert key not in this._sessionData(), f"Session has [{key}], but it should not."
        return this


def _pathOf(location: str) -> str:
    """The part of a URL after its host: /posts?page=2."""
    parts = urlsplit(location)
    return urlunsplit(("", "", parts.path or "/", parts.query, parts.fragment))


_MISSING = object()


def _dataGet(data: Any, path: str, default: Any = None) -> Any:
    current = data
    for part in str(path).split("."):
        if isinstance(current, list):
            if not part.isdigit() or int(part) >= len(current):
                return default
            current = current[int(part)]
        elif isinstance(current, dict):
            if part not in current:
                return default
            current = current[part]
        else:
            return default
    return current


def _containsFragment(data: Any, fragment: dict) -> bool:
    if isinstance(data, dict):
        if all(key in data and data[key] == value for key, value in fragment.items()):
            return True
        return any(_containsFragment(value, fragment) for value in data.values())
    if isinstance(data, list):
        return any(_containsFragment(item, fragment) for item in data)
    return False


def _assertStructure(structure: Any, data: Any, where: str) -> None:
    if structure is None:
        assert data is not None, "The response has no JSON."
        return
    if isinstance(structure, dict):
        for key, inner in structure.items():
            if key == "*":
                assert isinstance(data, list), f"Expected a list at [{where or 'root'}]."
                for index, item in enumerate(data):
                    _assertStructure(inner, item, f"{where}.{index}".lstrip("."))
                continue
            assert isinstance(data, dict) and key in data, f"The JSON is missing the key [{f'{where}.{key}'.lstrip('.')}]."
            _assertStructure(inner, data[key], f"{where}.{key}".lstrip("."))
        return
    for key in structure:
        if isinstance(key, dict):
            _assertStructure(key, data, where)
            continue
        if key == "*":
            assert isinstance(data, list), f"Expected a list at [{where or 'root'}]."
            continue
        assert isinstance(data, dict) and key in data, f"The JSON is missing the key [{f'{where}.{key}'.lstrip('.')}]."


class RefreshDatabase:
    """Mix into a TestCase so every test starts on a freshly migrated database, like Laravel's trait:

        class PostTest(TestCase, RefreshDatabase):
            shouldSeed = True   # also run DatabaseSeeder

    Unless the environment names another, the database is in-memory SQLite (Laravel's phpunit.xml
    default), so tests never touch database/database.sqlite.
    """

    shouldSeed: bool = False


class DatabaseMigrations(RefreshDatabase):
    """Laravel's DatabaseMigrations: migrate before each test. RefreshDatabase already starts every
    test on a fresh database, so this is the same mixin under Laravel's other name."""


class DatabaseTransactions:
    """Mix into a TestCase to run each test inside a transaction that is rolled back afterwards, on a
    database you migrated yourself. Requests in the test share the connection only when the database
    package hands the same connection to every thread (in-memory SQLite does not)."""

    connectionsToTransact: list[str | None] = [None]


class PendingCommand:
    """this.artisan('cmd'): set the expectations, then they are checked when the command runs, at the
    first assert call or when the test ends.

        this.artisan('greet').expectsQuestion('What is your name?', 'Ada').expectsOutput('Hello Ada').assertExitCode(0)
    """

    def __init__(this, test: "TestCase | None", command: str, parameters: Any = None) -> None:
        this.command = command
        this.parameters = parameters
        # (question, answer), or (question, answer, check) when the options offered are checked too
        this.questions: list[tuple] = []
        this.expectedOutput: list[str] = []
        this.expectedContains: list[str] = []
        this.unexpectedOutput: list[str] = []
        this.expectedExitCode: int | None = None
        this.exitCode: int | None = None
        this.outputText = ""
        if test is not None:
            test._pendingCommands.append(this)

    def expectsQuestion(this, question: str, answer: Any) -> "PendingCommand":
        this.questions.append((question, answer))
        return this

    def expectsConfirmation(this, question: str, answer: str | bool = "no") -> "PendingCommand":
        yes = answer is True or str(answer).lower() in ("yes", "y", "true", "1")
        return this.expectsQuestion(question, yes)

    def expectsChoice(this, question: str, answer: Any, choices: list[str] | None = None,
                      strict: bool = False) -> "PendingCommand":
        """Answer a choice, select or multiselect. With choices, the options offered must be those
        (in that order too when strict)."""
        if choices is None:
            return this.expectsQuestion(question, answer)

        def offeredChoices(offered: Any) -> None:
            shown = [str(option) for option in (offered or [])]
            wanted = [str(choice) for choice in choices]
            assert (shown == wanted) if strict else (sorted(shown) == sorted(wanted)), (
                f"Question \"{question}\" has different options.\nExpected: {wanted}\nOffered: {shown}")

        this.questions.append((question, answer, offeredChoices))
        return this

    def expectsSearch(this, question: str, answer: Any, search: str | None = None,
                      answers: Any = None) -> "PendingCommand":
        """Answer a search or multisearch. With search and answers, searching for that text must
        offer those results."""
        if search is None:
            return this.expectsQuestion(question, answer)

        def offeredResults(options: Any) -> None:
            found = options(search) if callable(options) else options
            assert found == answers, (
                f"Searching \"{question}\" for \"{search}\" gave different results.\n"
                f"Expected: {answers}\nOffered: {found}")

        this.questions.append((question, answer, offeredResults))
        return this

    def expectsOutput(this, line: str) -> "PendingCommand":
        this.expectedOutput.append(line)
        return this

    def expectsOutputToContain(this, text: str) -> "PendingCommand":
        this.expectedContains.append(text)
        return this

    def doesntExpectOutput(this, line: str) -> "PendingCommand":
        this.unexpectedOutput.append(line)
        return this

    def assertExitCode(this, code: int) -> "PendingCommand":
        this.expectedExitCode = code
        return this.run()

    def assertSuccessful(this) -> "PendingCommand":
        return this.assertExitCode(0)

    def assertOk(this) -> "PendingCommand":
        return this.assertExitCode(0)

    def assertFailed(this) -> "PendingCommand":
        this.run()
        assert this.exitCode != 0, f"Expected [{this.command}] to fail, but it exited with 0.\n{this.outputText}"
        return this

    def run(this) -> "PendingCommand":
        if this.exitCode is not None:
            return this
        from venom.console.artisan import Artisan
        from venom.prompts import usingOutput

        output = answeringOutput(this.questions)
        try:
            # Prompts called as functions (venom.prompts) inside the command are answered too
            with usingOutput(output):
                this.exitCode = Artisan.call(this.command, this.parameters, output=output)
        except AssertionError:
            raise
        except Exception as error:  # noqa: BLE001  (an unknown command or a CommandError fails, as on the CLI)
            output.error(str(error))
            this.exitCode = 1
        this.outputText = output.stream.getvalue()
        lines = [line.rstrip() for line in this.outputText.splitlines()]
        if output.remaining():
            raise AssertionError(f"Question \"{output.remaining()[0][0]}\" was not asked.")
        for expected in this.expectedOutput:
            assert expected in lines, f"Output \"{expected}\" was not printed.\n{this.outputText}"
        for expected in this.expectedContains:
            assert expected in this.outputText, f"Output does not contain \"{expected}\".\n{this.outputText}"
        for unexpected in this.unexpectedOutput:
            assert unexpected not in lines, f"Output \"{unexpected}\" was printed.\n{this.outputText}"
        if this.expectedExitCode is not None:
            assert this.exitCode == this.expectedExitCode, (
                f"Expected status code {this.expectedExitCode} but received {this.exitCode}.\n{this.outputText}")
        return this

    def output(this) -> str:
        this.run()
        return this.outputText


def answeringOutput(questions: list[tuple]) -> Any:
    """A console output that answers each prompt from the test's expectations, by question text."""
    from venom_console.output import Output

    class AnsweringOutput(Output):
        def __init__(this) -> None:
            stream = io.StringIO()
            super().__init__(stream, stream, color=False)
            this.questions = list(questions)

        def remaining(this) -> list[tuple]:
            return list(this.questions)

        def answer(this, question: str, offered: Any = None) -> Any:
            """The answer the test gave for this question. `offered` is what the prompt lets the
            user pick from: its options, or the search function."""
            for index, expectation in enumerate(this.questions):
                if expectation[0] == question:
                    del this.questions[index]
                    this.line(question)
                    if len(expectation) > 2:
                        expectation[2](offered)
                    return expectation[1]
            raise AssertionError(f"Unexpected question \"{question}\" was asked.")

        def ask(this, question: str, default: str | None = None) -> str:
            answer = this.answer(question)
            return (default or "") if answer is None else str(answer)

        def confirm(this, question: str, default: bool = False) -> bool:
            answer = this.answer(question)
            return answer if isinstance(answer, bool) else str(answer).lower() in ("y", "yes", "true", "1")

        def choice(this, question: str, choices: Any, default: int = 0) -> str:
            return this.answer(question, choices)

        def choiceOf(this, question: str, choices: list[str], default: Any, multiple: bool) -> Any:
            answer = this.answer(question, choices)
            return [answer] if multiple and not isinstance(answer, list) else answer

        def secret(this, question: str) -> str:
            return str(this.answer(question))

        def anticipate(this, question: str, choices: Any, default: str | None = None) -> str:
            return str(this.answer(question))

    return AnsweringOutput()


class Traveller:
    """this.travel(5).minutes(): moves the clock forward (or back, with a negative number) and freezes it."""

    def __init__(this, amount: float) -> None:
        this.amount = amount

    def _move(this, method: str) -> Any:
        from venom.support.carbon import Carbon

        moved = getattr(Carbon.now(), method)(this.amount)
        Carbon.setTestNow(moved)
        return moved

    def milliseconds(this) -> Any:
        return this._move("addMilliseconds")

    def seconds(this) -> Any:
        return this._move("addSeconds")

    def minutes(this) -> Any:
        return this._move("addMinutes")

    def hours(this) -> Any:
        return this._move("addHours")

    def days(this) -> Any:
        return this._move("addDays")

    def weeks(this) -> Any:
        return this._move("addWeeks")

    def years(this) -> Any:
        return this._move("addYears")


class ExceptionsFake:
    """Exceptions.fake(): every exception the app reports (an unhandled one, or report(error)) is
    recorded for assertReported."""

    def __init__(this) -> None:
        this.reported: list[BaseException] = []

    def record(this, logRecord: Any) -> None:
        error = (getattr(logRecord, "context", None) or {}).get("exception")
        if isinstance(error, BaseException):
            this.reported.append(error)

    def assertReported(this, exception: Any) -> None:
        assert any(_exceptionMatches(error, exception) for error in this.reported), (
            f"The expected [{getattr(exception, '__name__', exception)}] exception was not reported.")

    def assertNotReported(this, exception: Any) -> None:
        assert not any(_exceptionMatches(error, exception) for error in this.reported), (
            f"The [{getattr(exception, '__name__', exception)}] exception was reported unexpectedly.")

    def assertReportedCount(this, count: int) -> None:
        assert len(this.reported) == count, f"{len(this.reported)} exceptions were reported instead of {count}."

    def assertNothingReported(this) -> None:
        assert not this.reported, f"Exceptions were reported unexpectedly: {[type(error).__name__ for error in this.reported]}"


def _cookieCodec() -> tuple[Any, Any, bytes] | None:
    """EncryptCookies with the app's encrypter and key, or None when cookies stay plain text."""
    from venom.http.core_middleware import EncryptCookies

    encrypter = EncryptCookies._encrypter()
    if encrypter is None:
        return None
    return EncryptCookies(), encrypter, encrypter.getKey()


def _encryptTestCookie(name: str, value: str) -> str:
    codec = _cookieCodec()
    if codec is None or codec[0].isDisabled(name):
        return value
    middleware, encrypter, key = codec
    return middleware.encryptValue(name, value, encrypter, key)


def _decryptTestCookie(name: str, value: str) -> str:
    codec = _cookieCodec()
    if codec is None or codec[0].isDisabled(name):
        return value
    middleware, encrypter, key = codec
    decrypted = middleware.decryptValue(name, value, encrypter, key)
    return value if decrypted is None else decrypted


def _exceptionMatches(error: BaseException, wanted: Any) -> bool:
    if isinstance(wanted, type):
        return isinstance(error, wanted)
    if callable(wanted):
        try:
            return bool(wanted(error))
        except Exception:  # noqa: BLE001
            return False
    return error is wanted


class Exceptions:
    """Laravel's Exceptions facade, for tests: Exceptions.fake() then Exceptions.assertReported(ValueError)."""

    _fake: ExceptionsFake | None = None

    @classmethod
    def fake(cls) -> ExceptionsFake:
        from venom.log import Log

        cls.restore()
        cls._fake = ExceptionsFake()
        Log.manager.listeners.append(cls._fake.record)
        return cls._fake

    @classmethod
    def restore(cls) -> None:
        from venom.log import Log

        if cls._fake is not None and cls._fake.record in Log.manager.listeners:
            Log.manager.listeners.remove(cls._fake.record)
        cls._fake = None

    @classmethod
    def _fakeOrFail(cls) -> ExceptionsFake:
        if cls._fake is None:
            raise RuntimeError("Call Exceptions.fake() before asserting on reported exceptions.")
        return cls._fake

    @classmethod
    def assertReported(cls, exception: Any) -> None:
        cls._fakeOrFail().assertReported(exception)

    @classmethod
    def assertNotReported(cls, exception: Any) -> None:
        cls._fakeOrFail().assertNotReported(exception)

    @classmethod
    def assertReportedCount(cls, count: int) -> None:
        cls._fakeOrFail().assertReportedCount(count)

    @classmethod
    def assertNothingReported(cls) -> None:
        cls._fakeOrFail().assertNothingReported()


class TestCase(unittest.TestCase):
    """Boots the application once per test and gives Laravel's HTTP helpers."""

    baseUrl: str = "http://testserver"
    # Environment for the tests, like the <env> lines of Laravel's phpunit.xml. Values already set win.
    environment: dict[str, str] = {}

    def __init_subclass__(cls, **options: Any) -> None:
        """`seed = True` is the older name of `shouldSeed = True`. It hid the seed() method, so the class
        keeps the answer under the new name and gets the method back."""
        super().__init_subclass__(**options)
        asked = getattr(cls, "seed", None)
        if isinstance(asked, bool):
            setattr(cls, "shouldSeed", asked)
            setattr(cls, "seed", TestCase.seed)

    def setUp(this) -> None:
        super().setUp()
        import os

        from venom.foundation.application import Application

        # CSRF checks are skipped for tests only while a test runner is active (see VerifyCsrfToken)
        Application.runningUnitTests = True
        defaults = {"APP_ENV": "testing", **this.environment}
        if isinstance(this, RefreshDatabase):
            defaults = {"DB_CONNECTION": "sqlite", "DB_DATABASE": ":memory:", **defaults}
        for key, value in defaults.items():
            os.environ.setdefault(key, value)
        # A new app from bootstrap/app.py for every test, as Laravel's createApplication() does.
        # Reusing one booted app would keep the first test's config, database included.
        this.app = projectApplication(Path.cwd(), fresh=True)
        # In a parallel run this process has a database of its own (ParallelTesting)
        this.app._afterLoadingConfig.append(ParallelTesting.useTestDatabase)
        this.client = TestClient(this.app.asgi(), raise_server_exceptions=False)
        this._headers: dict[str, str] = {}
        this._pendingCommands: list[PendingCommand] = []
        this.addCleanup(this._afterTest)
        ParallelTesting.callSetUpProcessCallbacks()
        ParallelTesting.setUpNewTestDatabases(this.app)
        ParallelTesting.callSetUpTestCaseCallbacks(this)
        this.addCleanup(ParallelTesting.callTearDownTestCaseCallbacks, this)
        if isinstance(this, RefreshDatabase):
            this.refreshDatabase()
        if isinstance(this, DatabaseTransactions):
            this._beginDatabaseTransactions()

    # Async tests ----------------------------------------------------------------------------------------

    def _callSetUp(this) -> None:
        super()._callSetUp()
        if callable(getattr(this, "asyncSetUp", None)):
            this.runAsyncTest(this.asyncSetUp())

    def _callTestMethod(this, method: Callable[..., Any]) -> None:
        """`async def test_...` is run on an event loop; a sync test runs as it always has."""
        import inspect

        if inspect.iscoroutinefunction(method):
            this.runAsyncTest(method())
            return
        super()._callTestMethod(method)

    def _callTearDown(this) -> None:
        if callable(getattr(this, "asyncTearDown", None)):
            this.runAsyncTest(this.asyncTearDown())
        super()._callTearDown()

    def runAsyncTest(this, coroutine: Any) -> Any:
        """Await a coroutine on this test's event loop. asyncSetUp, the test and asyncTearDown share
        the loop, so a connection pool opened in one is still usable in the next."""
        import asyncio

        runner = getattr(this, "_asyncRunner", None)
        if runner is None:
            runner = this._asyncRunner = asyncio.Runner()
            this.addCleanup(runner.close)
        return runner.run(coroutine)

    def _afterTest(this) -> None:
        """Run artisan calls nobody asserted on (their expectations still count), and undo time travel."""
        from venom.support.carbon import Carbon

        try:
            for pending in list(this._pendingCommands):
                pending.run()
        finally:
            Carbon.setTestNow(None)
            Exceptions.restore()
            Prompt.restore()

    def refreshDatabase(this) -> None:
        """Drop every table, run every migration, and seed when the test class asks for it. The
        database package's bridge does the work (Database.refreshUsing); the core only asks."""
        import os

        from venom.database import Database

        if os.environ.get("APP_ENV") == "production":
            raise RuntimeError("RefreshDatabase drops every table, so it will not run with APP_ENV=production.")
        Database.refresher().refresh(this.app, bool(getattr(this, "shouldSeed", False)))

    def _beginDatabaseTransactions(this) -> None:
        from venom.database.raw import DB

        for name in getattr(this, "connectionsToTransact", [None]):
            connection = DB.connection(name)
            connection.beginTransaction()
            this.addCleanup(connection.rollBack)

    # Database ------------------------------------------------------------------------------------------

    def seed(this, seeders: Any = None) -> "TestCase":
        """Run a seeder: this.seed() runs DatabaseSeeder, this.seed(PostSeeder) or this.seed([A, B]) others."""
        import importlib

        for seeder in (seeders if isinstance(seeders, (list, tuple)) else [seeders or "DatabaseSeeder"]):
            if isinstance(seeder, str):
                className = seeder.rsplit(".", 1)[-1]
                module = importlib.import_module(seeder if "." in seeder else this.app.moduleFor("seeders", seeder))
                seeder = getattr(module, className)
            instance = seeder() if isinstance(seeder, type) else seeder
            # Calling the seeder (not .run()) honours WithoutModelEvents, as db:seed does
            instance() if callable(instance) else instance.run()
        return this

    def _tableOf(this, table: Any) -> str:
        if isinstance(table, str):
            return table
        model = table if isinstance(table, type) else type(table)
        getTable = getattr(model, "getTable", None)
        if callable(getTable):
            try:
                return str(getTable())
            except TypeError:
                return str(getTable(model()))
        return str(getattr(model, "table", None) or model.__name__.lower() + "s")

    def _rows(this, table: Any, data: dict | None, connection: str | None) -> int:
        from venom.database.raw import DB

        name = this._tableOf(table)
        if not re.fullmatch(r"[A-Za-z_][\w.]*", name):
            raise ValueError(f"[{name}] is not a table name.")
        clauses, bindings = [], []
        for column, value in (data or {}).items():
            if not re.fullmatch(r"[A-Za-z_]\w*", str(column)):
                raise ValueError(f"[{column}] is not a column name.")
            if value is None:
                clauses.append(f"{column} is null")
            else:
                clauses.append(f"{column} = ?")
                bindings.append(value)
        sql = f"select count(*) as aggregate from {name}" + (" where " + " and ".join(clauses) if clauses else "")
        row = DB.connection(connection).selectOne(sql, bindings)
        if not row:
            return 0
        return int(list(dict(row).values())[0])

    def assertDatabaseHas(this, table: Any, data: dict, connection: str | None = None) -> "TestCase":
        count = this._rows(table, data, connection)
        assert count > 0, f"Failed asserting that a row in the table [{this._tableOf(table)}] matches {data!r}."
        return this

    def assertDatabaseMissing(this, table: Any, data: dict, connection: str | None = None) -> "TestCase":
        count = this._rows(table, data, connection)
        assert count == 0, f"Found {count} rows in the table [{this._tableOf(table)}] matching {data!r}."
        return this

    def assertDatabaseCount(this, table: Any, count: int, connection: str | None = None) -> "TestCase":
        actual = this._rows(table, None, connection)
        assert actual == count, f"The table [{this._tableOf(table)}] has {actual} rows instead of {count}."
        return this

    def assertDatabaseEmpty(this, table: Any, connection: str | None = None) -> "TestCase":
        return this.assertDatabaseCount(table, 0, connection)

    def _keyOf(this, model: Any) -> tuple[str, Any]:
        keyName = model.getKeyName() if hasattr(model, "getKeyName") else "id"
        key = model.getKey() if hasattr(model, "getKey") else getattr(model, keyName)
        return keyName, key

    def assertModelExists(this, model: Any) -> "TestCase":
        keyName, key = this._keyOf(model)
        return this.assertDatabaseHas(model, {keyName: key})

    def assertModelMissing(this, model: Any) -> "TestCase":
        keyName, key = this._keyOf(model)
        return this.assertDatabaseMissing(model, {keyName: key})

    def _deletedAtColumn(this, model: Any, column: str | None) -> str:
        if column:
            return column
        getter = getattr(model, "getDeletedAtColumn", None)
        try:
            found = getter() if callable(getter) else None
        except TypeError:
            found = None
        return str(found or getattr(model, "DELETED_AT", None) or "deleted_at")

    def _softDeleteTarget(this, table: Any, data: dict | None) -> tuple[Any, dict | None]:
        if isinstance(table, (str, type)):
            return table, data
        keyName, key = this._keyOf(table)
        return table, {keyName: key}

    def assertSoftDeleted(this, table: Any, data: dict | None = None, connection: str | None = None,
                          deletedAtColumn: str | None = None) -> "TestCase":
        """assertSoftDeleted(post) or assertSoftDeleted('posts', {'id': 1}): the row is there, deleted_at set."""
        table, data = this._softDeleteTarget(table, data)
        column = this._deletedAtColumn(table, deletedAtColumn)
        total = this._rows(table, data, connection)
        alive = this._rows(table, {**(data or {}), column: None}, connection)
        assert total > 0 and alive < total, (
            f"Failed asserting that a row in [{this._tableOf(table)}] matching {data!r} is soft deleted.")
        return this

    def assertNotSoftDeleted(this, table: Any, data: dict | None = None, connection: str | None = None,
                             deletedAtColumn: str | None = None) -> "TestCase":
        table, data = this._softDeleteTarget(table, data)
        column = this._deletedAtColumn(table, deletedAtColumn)
        alive = this._rows(table, {**(data or {}), column: None}, connection)
        assert alive > 0, f"Failed asserting that a row in [{this._tableOf(table)}] matching {data!r} is not soft deleted."
        return this

    # Console -------------------------------------------------------------------------------------------

    def artisan(this, command: str, parameters: Any = None) -> PendingCommand:
        return PendingCommand(this, command, parameters)

    # Mocking ---------------------------------------------------------------------------------------------

    def instance(this, target: Any, replacement: Any) -> Any:
        """Swap a class (or 'dotted.path.Name') for the replacement until the test ends. For a class,
        every loaded module that imported it sees the swap."""
        if isinstance(target, str):
            try:
                target = this._original(target)
            except (ImportError, AttributeError, ValueError):
                patcher = mockLibrary.patch(target, replacement)
                patcher.start()
                this.addCleanup(patcher.stop)
                return replacement
        name = getattr(target, "__name__", None)
        for module in list(sys.modules.values()):
            try:
                found = getattr(module, name, None) if name else None
            except Exception:  # noqa: BLE001  (lazy modules can raise on attribute access)
                continue
            if found is target:
                patcher = mockLibrary.patch.object(module, name, replacement)
                patcher.start()
                this.addCleanup(patcher.stop)
        return replacement

    def _swapForInstance(this, target: Any, instance: Any) -> Any:
        """Code builds the class (`Gateway()`), so the swap is a factory that returns the instance."""
        label = getattr(target, "__name__", str(target))
        this.instance(target, mockLibrary.MagicMock(name=f"{label} factory", return_value=instance))
        return instance

    def _original(this, target: Any) -> Any:
        if not isinstance(target, str):
            return target
        module, _dot, name = target.rpartition(".")
        import importlib

        return getattr(importlib.import_module(module), name)

    def mock(this, target: Any, configure: Callable[[Any], Any] | None = None) -> Any:
        """A MagicMock standing in for the class: building it anywhere returns the mock, which is returned
        here to set up: this.mock(Gateway, lambda mock: setattr(mock.charge, 'return_value', True))."""
        original = this._original(target)
        mocked = mockLibrary.MagicMock(spec=original if isinstance(original, type) else None)
        if configure is not None:
            configure(mocked)
        return this._swapForInstance(target, mocked)

    def partialMock(this, target: Any, configure: Callable[[Any], Any] | None = None) -> Any:
        """A real instance whose methods you override one by one; the others run for real."""
        original = this._original(target)
        real = original()
        mocked = mockLibrary.MagicMock(spec=type(real), wraps=real)
        if configure is not None:
            configure(mocked)
        return this._swapForInstance(target, mocked)

    def spy(this, target: Any, configure: Callable[[Any], Any] | None = None) -> Any:
        """A mock that records every call, to assert on afterwards (assert_called_once_with...)."""
        return this.mock(target, configure)

    # Time -------------------------------------------------------------------------------------------------

    def travel(this, amount: float) -> Traveller:
        return Traveller(amount)

    def travelTo(this, moment: Any, callback: Callable[..., Any] | None = None) -> Any:
        from venom.support.carbon import Carbon

        if callback is not None:
            return Carbon.withTestNow(moment, lambda: _callWithNow(callback))
        Carbon.setTestNow(moment)
        return Carbon.now()

    def travelBack(this) -> None:
        from venom.support.carbon import Carbon

        Carbon.setTestNow(None)

    def freezeTime(this, callback: Callable[..., Any] | None = None) -> Any:
        from venom.support.carbon import Carbon

        return this.travelTo(Carbon.now(), callback)

    def freezeSecond(this, callback: Callable[..., Any] | None = None) -> Any:
        from venom.support.carbon import Carbon

        return this.travelTo(Carbon.now().startOfSecond(), callback)

    # Auth -------------------------------------------------------------------------------------------------

    def _loggedInId(this, guard: str | None) -> Any:
        acting = this.app.actingUsers.get(guard or this.app.actingGuard)
        if acting is not None:
            return acting.getAuthIdentifier()
        prefix = f"login_{guard}_" if guard else "login_"
        for key, value in this._readSession().items():
            if key.startswith(prefix):
                return value
        return None

    def assertAuthenticated(this, guard: str | None = None) -> "TestCase":
        assert this._loggedInId(guard) is not None, "The user is not authenticated."
        return this

    def assertGuest(this, guard: str | None = None) -> "TestCase":
        assert this._loggedInId(guard) is None, "The user is authenticated."
        return this

    def assertAuthenticatedAs(this, user: Any, guard: str | None = None) -> "TestCase":
        loggedIn = this._loggedInId(guard)
        if hasattr(user, "getAuthIdentifier"):
            expected = user.getAuthIdentifier()
        else:
            expected = user.getKey() if hasattr(user, "getKey") else getattr(user, "id", None)
        assert loggedIn is not None, "The user is not authenticated."
        assert str(loggedIn) == str(expected), f"The authenticated user [{loggedIn}] is not the expected one [{expected}]."
        return this

    # Requests -----------------------------------------------------------------------------------------------

    def withHeaders(this, headers: dict[str, str]) -> "TestCase":
        this._headers.update(headers)
        return this

    def withHeader(this, name: str, value: str) -> "TestCase":
        return this.withHeaders({name: value})

    def withToken(this, token: str) -> "TestCase":
        return this.withHeaders({"Authorization": f"Bearer {token}"})

    def withPrecognition(this) -> "TestCase":
        return this.withHeader("Precognition", "true")

    def withCookie(this, name: str, value: str) -> "TestCase":
        """Send a cookie with the next requests, encrypted the way the app's EncryptCookies
        middleware expects, as Laravel's withCookie does."""
        this._setCookie(name, _encryptTestCookie(name, str(value)))
        return this

    def withUnencryptedCookie(this, name: str, value: str) -> "TestCase":
        this._setCookie(name, str(value))
        return this

    def withUnencryptedCookies(this, cookies: dict[str, str]) -> "TestCase":
        for name, value in cookies.items():
            this.withUnencryptedCookie(name, value)
        return this

    def withCookies(this, cookies: dict[str, str]) -> "TestCase":
        for name, value in cookies.items():
            this.withCookie(name, value)
        return this

    def from_(this, url: str) -> "TestCase":
        """The page the request comes from (Laravel's from()): back() and validation redirects return to it."""
        this.withHeaders({"referer": url})
        session = this._testSession()
        session.setPreviousUrl(url)
        this._saveTestSession(session)
        return this

    def withoutVite(this) -> "TestCase":
        """@vite writes nothing for the rest of the test, so a page renders without `npm run build`."""
        from venom.foundation.vite import Vite

        Vite.withoutVite()
        this.addCleanup(Vite.flush)
        return this

    def withoutMiddleware(this, middleware: Any = None) -> "TestCase":
        """Skip middleware for the requests that follow: all of it, or the given classes or aliases."""
        registry = this.app.middleware
        original = registry.resolve
        skipped = None
        if middleware is not None:
            names = middleware if isinstance(middleware, (list, tuple)) else [middleware]
            skipped = {item for item, _parameters in original(list(names))}

        def resolve(names: Any) -> Any:
            if skipped is None:
                return []
            return [(item, parameters) for item, parameters in original(names) if item not in skipped]

        registry.resolve = resolve
        this.app._pipelines = {}
        return this

    def _cookie(this, name: str) -> Any:
        """The value of a cookie the test client holds, or None. A cookie a response set wins
        over one the test set itself, because it is the newer of the two."""
        held = [cookie for cookie in this.client.cookies.jar if cookie.name == name]
        if not held:
            return None
        fromResponse = [cookie for cookie in held if cookie.domain]
        return (fromResponse or held)[-1].value

    def _setCookie(this, name: str, value: str) -> None:
        """Give the test client a cookie, in place of every cookie it holds under that name.

        A cookie set by a test has no domain, and one set by a response has the host as its
        domain, so the client would otherwise hold both and refuse to read either."""
        jar = this.client.cookies.jar
        for cookie in [cookie for cookie in jar if cookie.name == name]:
            jar.clear(cookie.domain, cookie.path, cookie.name)
        this.client.cookies.set(name, value)

    def _dropReplacedCookies(this) -> None:
        """After a response: forget a cookie the test set once the response has set it again."""
        jar = this.client.cookies.jar
        fromResponse = {cookie.name for cookie in jar if cookie.domain}
        for cookie in [cookie for cookie in jar if not cookie.domain and cookie.name in fromResponse]:
            jar.clear(cookie.domain, cookie.path, cookie.name)

    def _testSession(this) -> Any:
        """The session the test client carries, started (a new one when it has none)."""
        return this.app.sessions.fromCookie(this._cookie(this.app.sessions.cookieName)).start()

    def _saveTestSession(this, session: Any) -> None:
        session.save()
        this._setCookie(this.app.sessions.cookieName, this.app.sessions.cookieValue(session))

    def actingAs(this, user: Any, guard: str | None = None) -> "TestCase":
        """Log a user in for the requests that follow. A session guard logs in through the session cookie.
        A guard that keeps no session, such as sanctum, jwt or passport, is given the user in each request."""
        from venom_auth.guards import StatefulGuard
        from venom_auth.manager import manager

        session = this._testSession()
        chosen = manager.forRequest(None, session, None).guard(guard)
        if isinstance(chosen, StatefulGuard):
            chosen.login(user)
            this._saveTestSession(session)
            this.app.actingGuard = None
        else:
            this.app.actingUsers[chosen.name] = user
            this.app.actingGuard = chosen.name
        return this

    def be(this, user: Any, guard: str | None = None) -> "TestCase":
        return this.actingAs(user, guard)

    def withSession(this, data: dict) -> "TestCase":
        session = this._testSession()
        session.put(data)
        this._saveTestSession(session)
        return this

    def _send(this, request: Callable[[], Any]) -> TestResponse:
        """Make the request while collecting the views it renders, for assertViewIs and assertViewHas."""
        from venom.view import View

        View.recorded = []
        try:
            response = request()
            this._dropReplacedCookies()
            views = list(View.recorded)
        finally:
            View.recorded = None
        wrapped = this._wrap(response)
        wrapped.renderedView = views[-1] if views else None
        return wrapped

    def get(this, uri: str, headers: dict | None = None) -> TestResponse:
        return this._send(lambda: this.client.get(uri, headers={**this._headers, **(headers or {})}, follow_redirects=False))

    def post(this, uri: str, data: dict | None = None, headers: dict | None = None, files: dict | None = None) -> TestResponse:
        return this._send(lambda: this.client.post(uri, data=data, files=files, headers={**this._headers, **(headers or {})},
                                                   follow_redirects=False))

    def _wrap(this, response: Any) -> TestResponse:
        wrapped = TestResponse(response)
        wrapped._sessionReader = this._readSession
        return wrapped

    def _readSession(this) -> dict:
        """The session the last response left behind, read straight from its store."""
        raw = this._cookie(this.app.sessions.cookieName)
        if not raw or this.app.sessions is None:
            return {}
        session = this.app.sessions.fromCookie(raw)
        return dict(session.store.read(session.getId()) or {})

    def put(this, uri: str, data: dict | None = None, headers: dict | None = None) -> TestResponse:
        return this._send(lambda: this.client.put(uri, data=data, headers={**this._headers, **(headers or {})}, follow_redirects=False))

    def patch(this, uri: str, data: dict | None = None, headers: dict | None = None) -> TestResponse:
        return this._send(lambda: this.client.patch(uri, data=data, headers={**this._headers, **(headers or {})}, follow_redirects=False))

    def delete(this, uri: str, headers: dict | None = None) -> TestResponse:
        return this._send(lambda: this.client.delete(uri, headers={**this._headers, **(headers or {})}, follow_redirects=False))

    def _json(this, method: str, uri: str, data: dict | None, headers: dict | None) -> TestResponse:
        merged = {"Accept": "application/json", **this._headers, **(headers or {})}
        return this._send(lambda: this.client.request(method, uri, json=data, headers=merged, follow_redirects=False))

    def getJson(this, uri: str, headers: dict | None = None) -> TestResponse:
        return this._json("GET", uri, None, headers)

    def postJson(this, uri: str, data: dict | None = None, headers: dict | None = None) -> TestResponse:
        return this._json("POST", uri, data, headers)

    def putJson(this, uri: str, data: dict | None = None, headers: dict | None = None) -> TestResponse:
        return this._json("PUT", uri, data, headers)

    def patchJson(this, uri: str, data: dict | None = None, headers: dict | None = None) -> TestResponse:
        return this._json("PATCH", uri, data, headers)

    def deleteJson(this, uri: str, headers: dict | None = None) -> TestResponse:
        return this._json("DELETE", uri, None, headers)


def _callWithNow(callback: Callable[..., Any]) -> Any:
    from venom.support.carbon import Carbon

    import inspect

    try:
        wantsNow = bool(inspect.signature(callback).parameters)
    except (TypeError, ValueError):
        wantsNow = False
    return callback(Carbon.now()) if wantsNow else callback()


__all__ = ["DatabaseMigrations", "DatabaseTransactions", "Exceptions", "ExceptionsFake", "ParallelTesting", "PendingCommand",
           "RefreshDatabase", "TestCase", "TestResponse", "Traveller", "answeringOutput"]
