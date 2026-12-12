"""Prompts and a progress bar for commands, on top of venom-console's ask/confirm/choice:

    password = this.secret('What is the password?')
    name = this.anticipate('What is your name?', ['Taylor', 'Dayle'])
    roles = this.choice('Which roles?', ['admin', 'editor', 'viewer'], default='viewer', multiple=True)
    this.withProgressBar(users, lambda user: performTask(user))

The prompts of Laravel Prompts are here too, each one a function of venom.prompts:

    name = this.text('What is your name?', required=True)
    roles = this.multiselect('Which roles?', ['admin', 'editor', 'viewer'])
    user = this.search('Find a user', lambda value: findUsers(value))
    this.spin(lambda: importUsers(), 'Importing...')

A test output (venom.testing's PendingCommand) answers every prompt itself, so commands that ask
questions can be tested without a keyboard.
"""

from __future__ import annotations

import getpass
import inspect
import sys
from typing import Any, Callable, Iterable, Sequence


class ProgressBar:
    """this.createProgressBar(count): start(), advance(), finish(). Redraws in place on a terminal and
    writes one final line anywhere else (a log file, a test)."""

    def __init__(this, output: Any, maximum: int = 0, width: int = 28) -> None:
        this.output = output
        this.maximum = int(maximum)
        this.width = width
        this.progress = 0
        this.started = False

    def _stream(this) -> Any:
        return getattr(this.output, "stream", None) or sys.stdout

    def _interactive(this) -> bool:
        stream = this._stream()
        return bool(getattr(stream, "isatty", lambda: False)())

    def render(this) -> str:
        if this.maximum > 0:
            filled = int(this.width * min(this.progress, this.maximum) / this.maximum)
            bar = "=" * filled + (">" if filled < this.width else "") + "-" * max(0, this.width - filled - 1)
            percent = int(100 * min(this.progress, this.maximum) / this.maximum)
            return f" {this.progress}/{this.maximum} [{bar}] {percent:>3}%"
        return f" {this.progress} [{'=' * min(this.progress, this.width)}]"

    def _draw(this, final: bool = False) -> None:
        stream = this._stream()
        if this._interactive():
            stream.write("\r" + this.render() + ("\n" if final else ""))
            stream.flush()
        elif final:
            stream.write(this.render() + "\n")

    def start(this, maximum: int | None = None) -> "ProgressBar":
        if maximum is not None:
            this.maximum = int(maximum)
        this.progress = 0
        this.started = True
        this._draw()
        return this

    def advance(this, step: int = 1) -> "ProgressBar":
        if not this.started:
            this.start()
        this.progress += step
        this._draw()
        return this

    def setProgress(this, progress: int) -> "ProgressBar":
        this.progress = int(progress)
        this._draw()
        return this

    def finish(this) -> "ProgressBar":
        if this.maximum > 0:
            this.progress = max(this.progress, this.maximum)
        this._draw(final=True)
        return this


class InteractsWithIO:
    """The prompt helpers Laravel's commands have, mixed into venom.console.Command."""

    output: Any

    def secret(this, question: str, fallback: bool = True) -> str:
        """Ask without echoing what is typed."""
        answer = getattr(this.output, "secret", None)
        if callable(answer):
            return answer(question)
        try:
            return getpass.getpass(f"{question}: ", stream=getattr(this.output, "stream", None))
        except Exception:  # noqa: BLE001  (no terminal: fall back to a plain question when allowed)
            if not fallback:
                raise
            return this.output.ask(question)

    def anticipate(this, question: str, choices: Sequence[str] | Callable[[str], Sequence[str]], default: str | None = None) -> str:
        """Ask with suggestions. Typing the start of exactly one suggestion picks it, like tab completion."""
        answer = getattr(this.output, "anticipate", None)
        if callable(answer):
            return answer(question, choices, default)
        typed = this.output.ask(question, default)
        suggestions = list(choices(typed) if callable(choices) else choices)
        matches = [item for item in suggestions if item.lower().startswith(typed.lower())] if typed else []
        return matches[0] if len(matches) == 1 else typed

    def askWithCompletion(this, question: str, choices: Sequence[str] | Callable[[str], Sequence[str]], default: str | None = None) -> str:
        return this.anticipate(question, choices, default)

    def choice(this, question: str, choices: Sequence[str], default: Any = 0, attempts: int | None = None, multiple: bool = False) -> Any:
        """Pick from a list. The default may be an index or a value; multiple=True returns a list, the
        answer being comma separated indexes or values."""
        choices = list(choices)
        defaultIndex = default if isinstance(default, int) and not isinstance(default, bool) else (
            choices.index(default) if default in choices else 0)
        answer = getattr(this.output, "choiceOf", None)
        if callable(answer):
            return answer(question, choices, choices[defaultIndex] if choices else None, multiple)
        if not multiple:
            return this.output.choice(question, choices, defaultIndex)
        this.output.question(question)
        for index, label in enumerate(choices):
            this.output.line(f"  [{index}] {label}")
        raw = this.output.ask("Choose, separated by commas", str(defaultIndex))
        picked = []
        for part in [part.strip() for part in raw.split(",") if part.strip()]:
            if part.isdigit() and int(part) < len(choices):
                picked.append(choices[int(part)])
            elif part in choices:
                picked.append(part)
        return picked or [choices[defaultIndex]]

    def _prompt(this, name: str, *arguments: Any, **options: Any) -> Any:
        """Ask one of venom.prompts' prompts on this command's output."""
        from venom import prompts

        with prompts.usingOutput(this.output):
            return getattr(prompts, name)(*arguments, **options)

    def text(this, label: str, placeholder: str = "", default: str = "", required: bool | str = False,
             validate: Any = None, hint: str = "", transform: Callable[[str], Any] | None = None) -> str:
        return this._prompt("text", label, placeholder, default, required, validate, hint, transform)

    def textarea(this, label: str, placeholder: str = "", default: str = "", required: bool | str = False,
                 validate: Any = None, hint: str = "", rows: int = 5,
                 transform: Callable[[str], Any] | None = None) -> str:
        return this._prompt("textarea", label, placeholder, default, required, validate, hint, rows, transform)

    def password(this, label: str, placeholder: str = "", required: bool | str = False, validate: Any = None,
                 hint: str = "", transform: Callable[[str], Any] | None = None) -> str:
        return this._prompt("password", label, placeholder, required, validate, hint, transform)

    def select(this, label: str, options: Any, default: Any = None, scroll: int = 5, validate: Any = None,
               hint: str = "", required: bool | str = True, transform: Callable[[Any], Any] | None = None) -> Any:
        return this._prompt("select", label, options, default, scroll, validate, hint, required, transform)

    def multiselect(this, label: str, options: Any, default: Sequence[Any] = (), scroll: int = 5,
                    required: bool | str = False, validate: Any = None, hint: str = "",
                    transform: Callable[[list], Any] | None = None) -> list:
        return this._prompt("multiselect", label, options, default, scroll, required, validate, hint, transform)

    def suggest(this, label: str, options: Sequence[str] | Callable[[str], Sequence[str]], placeholder: str = "",
                default: str = "", scroll: int = 5, required: bool | str = False, validate: Any = None,
                hint: str = "", transform: Callable[[str], Any] | None = None) -> str:
        return this._prompt("suggest", label, options, placeholder, default, scroll, required, validate, hint,
                            transform)

    def search(this, label: str, options: Callable[[str], Any], placeholder: str = "", scroll: int = 5,
               validate: Any = None, hint: str = "", required: bool | str = True,
               transform: Callable[[Any], Any] | None = None) -> Any:
        return this._prompt("search", label, options, placeholder, scroll, validate, hint, required, transform)

    def multisearch(this, label: str, options: Callable[[str], Any], placeholder: str = "", scroll: int = 5,
                    required: bool | str = False, validate: Any = None, hint: str = "",
                    transform: Callable[[list], Any] | None = None) -> list:
        return this._prompt("multisearch", label, options, placeholder, scroll, required, validate, hint,
                            transform)

    def pause(this, message: str = "Press ENTER to continue.") -> bool:
        return this._prompt("pause", message)

    def spin(this, callback: Callable[[], Any], message: str = "") -> Any:
        return this._prompt("spin", callback, message)

    def createProgressBar(this, maximum: int = 0) -> ProgressBar:
        return ProgressBar(this.output, maximum)

    def withProgressBar(this, items: Iterable[Any] | int, callback: Callable[..., Any]) -> list[Any]:
        """Run the callback for each item (or count times for a number) and draw the bar as it goes."""
        values = list(range(items)) if isinstance(items, int) else list(items)
        bar = this.createProgressBar(len(values)).start()
        results = []
        passBar = _takesTwoArguments(callback)
        for value in values:
            results.append(callback(value, bar) if passBar else callback(value))
            bar.advance()
        bar.finish()
        return results


def _takesTwoArguments(callback: Callable[..., Any]) -> bool:
    """withProgressBar hands the bar along only to a callback that asks for it."""
    try:
        parameters = list(inspect.signature(callback).parameters.values())
    except (TypeError, ValueError):
        return False
    if any(parameter.kind == parameter.VAR_POSITIONAL for parameter in parameters):
        return True
    return len([parameter for parameter in parameters if parameter.kind in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD)]) >= 2


__all__ = ["InteractsWithIO", "ProgressBar"]
