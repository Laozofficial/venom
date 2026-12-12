"""Prompts for the terminal, as Laravel Prompts (the functions of Laravel\\Prompts):

    from venom.prompts import confirm, multiselect, search, select, spin, text

    name = text('What is your name?', placeholder='Ada', required=True)
    role = select('Which role?', ['admin', 'editor', 'viewer'], default='editor')
    permissions = multiselect('Which permissions?', {'read': 'Read', 'write': 'Write'}, default=['read'])
    user = search('Find a user', lambda value: User.where('name', 'like', f'%{value}%').pluck('name', 'id').all())
    report = spin(lambda: buildReport(), 'Building the report...')

On a terminal a prompt is drawn in place and driven by the keyboard: arrows move, space toggles,
Enter confirms. Anywhere else (a pipe, a CI job, a terminal that cannot read single keys) the same
prompt asks in plain text and reads a typed line, so a command stays scriptable.

Inside a command the same prompts are methods: this.text(...), this.multiselect(...). In a test,
this.artisan(...).expectsQuestion(...) answers them, and Prompt.fake([...]) presses keys.
"""

from __future__ import annotations

import contextlib
import getpass
import io
import os
import re
import shutil
import sys
import threading
from collections import deque
from typing import Any, Callable, Iterable, Iterator, Sequence

from venom_console.command import CommandError
from venom_console.output import Output

from venom.console.prompts import ProgressBar, _takesTwoArguments


class Key:
    """The keys a prompt understands, for Prompt.fake([Key.DOWN, Key.SPACE, Key.ENTER])."""

    UP = "\x1b[A"
    DOWN = "\x1b[B"
    RIGHT = "\x1b[C"
    LEFT = "\x1b[D"
    HOME = "\x1b[H"
    END = "\x1b[F"
    DELETE = "\x1b[3~"
    ENTER = "\n"
    SPACE = " "
    TAB = "\t"
    BACKSPACE = "\x7f"
    ESCAPE = "\x1b"
    CTRL_A = "\x01"
    CTRL_C = "\x03"
    CTRL_D = "\x04"


_NAMED_KEYS = {value for name, value in vars(Key).items() if name.isupper()}
_ESCAPE_CODES = re.compile(r"\x1b\[[0-9;?]*[A-Za-z~]|\r")
_SPINNER_FRAMES = "|/-\\"


class Prompt:
    """Laravel's Prompt::fake: press keys from a test, and read what was drawn.

        Prompt.fake([Key.DOWN, Key.ENTER])
        assert select('Which role?', ['admin', 'editor']) == 'editor'
        Prompt.assertOutputContains('Which role?')
    """

    _keys: deque[str] | None = None
    _screen: io.StringIO | None = None

    @classmethod
    def fake(cls, keys: Iterable[str] = ()) -> None:
        """Answer the prompts that follow with these keys. A longer string is typed letter by letter."""
        pressed: deque[str] = deque()
        for key in keys:
            if key in _NAMED_KEYS:
                pressed.append(key)
            else:
                pressed.extend(key)
        cls._keys = pressed
        cls._screen = io.StringIO()

    @classmethod
    def isFaked(cls) -> bool:
        return cls._keys is not None

    @classmethod
    def restore(cls) -> None:
        cls._keys = None
        cls._screen = None

    @classmethod
    def content(cls) -> str:
        """Everything the faked prompts wrote, without the terminal's control codes."""
        return _ESCAPE_CODES.sub("", cls._screen.getvalue()) if cls._screen is not None else ""

    @classmethod
    def assertOutputContains(cls, text: str) -> None:
        assert text in cls.content(), f"The prompt output does not contain \"{text}\".\n{cls.content()}"

    @classmethod
    def assertOutputDoesntContain(cls, text: str) -> None:
        assert text not in cls.content(), f"The prompt output contains \"{text}\".\n{cls.content()}"


# Where prompts write ---------------------------------------------------------------------------------

_outputs: list[Any] = []


@contextlib.contextmanager
def usingOutput(output: Any) -> Iterator[Any]:
    """Prompts asked inside the block use this console output. A command does this for its own."""
    _outputs.append(output)
    try:
        yield output
    finally:
        _outputs.pop()


def _currentOutput() -> Any:
    if Prompt._screen is not None:
        return Output(Prompt._screen, Prompt._screen, color=False)
    return _outputs[-1] if _outputs else Output()


def _isTerminal(stream: Any) -> bool:
    try:
        return bool(stream.isatty())
    except Exception:  # noqa: BLE001  (a closed or replaced stream is not a terminal)
        return False


def _windowsTerminalTakesAnsi() -> bool:
    """Turn on the control codes the drawn prompts need. Older consoles refuse, and get plain text."""
    try:
        import ctypes

        kernel = ctypes.windll.kernel32
        handle = kernel.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if not kernel.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:  # noqa: BLE001
        return False


def _terminalTakesKeys(output: Any) -> bool:
    """A real terminal on both ends that can hand over one key at a time."""
    if not (_isTerminal(sys.stdin) and _isTerminal(getattr(output, "stream", None))):
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    try:
        if os.name == "nt":
            import msvcrt  # noqa: F401

            return _windowsTerminalTakesAnsi()
        import termios

        termios.tcgetattr(sys.stdin.fileno())
        return True
    except Exception:  # noqa: BLE001
        return False


def _mode(output: Any) -> str:
    """keys: drawn and driven by the keyboard. answers: a test answers. plain: a typed line."""
    if Prompt.isFaked():
        return "keys"
    if callable(getattr(output, "answer", None)):
        return "answers"
    return "keys" if _terminalTakesKeys(output) else "plain"


# Reading -------------------------------------------------------------------------------------------

_WINDOWS_KEYS = {"H": Key.UP, "P": Key.DOWN, "K": Key.LEFT, "M": Key.RIGHT, "G": Key.HOME, "O": Key.END,
                 "S": Key.DELETE}
_UNIX_KEYS = {"A": Key.UP, "B": Key.DOWN, "C": Key.RIGHT, "D": Key.LEFT, "H": Key.HOME, "F": Key.END,
              "1~": Key.HOME, "4~": Key.END, "7~": Key.HOME, "8~": Key.END, "3~": Key.DELETE}


def _readWindowsKey() -> str:
    import msvcrt

    character = msvcrt.getwch()
    if character in ("\x00", "\xe0"):
        return _WINDOWS_KEYS.get(msvcrt.getwch(), "")
    if character == "\r":
        return Key.ENTER
    if character == "\x08":
        return Key.BACKSPACE
    return character


def _readUnixKey() -> str:
    import select as waiting
    import termios
    import tty

    descriptor = sys.stdin.fileno()
    settings = termios.tcgetattr(descriptor)

    def moreIsWaiting() -> bool:
        return bool(waiting.select([descriptor], [], [], 0.05)[0])

    try:
        tty.setcbreak(descriptor)
        first = os.read(descriptor, 1)
        if first == b"\x1b":
            if not moreIsWaiting():
                return Key.ESCAPE
            sequence = ""
            if os.read(descriptor, 1) in (b"[", b"O"):
                while moreIsWaiting():
                    sequence += os.read(descriptor, 1).decode("ascii", "ignore")
                    if sequence[-1:].isalpha() or sequence.endswith("~"):
                        break
            return _UNIX_KEYS.get(sequence, "")
        # The rest of a character that takes more than one byte
        while True:
            try:
                character = first.decode("utf-8")
                break
            except UnicodeDecodeError:
                if len(first) >= 4:
                    return ""
                first += os.read(descriptor, 1)
    finally:
        termios.tcsetattr(descriptor, termios.TCSADRAIN, settings)
    if character == "\r":
        return Key.ENTER
    if character == "\x08":
        return Key.BACKSPACE
    return character


def _readKey() -> str:
    if Prompt._keys is not None:
        if not Prompt._keys:
            raise RuntimeError("Prompt.fake() ran out of keys before the prompt was answered.")
        return Prompt._keys.popleft()
    return _readWindowsKey() if os.name == "nt" else _readUnixKey()


def _readLine(output: Any, text: str) -> str | None:
    """Write the question and read one typed line. None when the input has ended."""
    output.stream.write(output.style(text, "question"))
    output.stream.flush()
    line = sys.stdin.readline()
    return None if line == "" else line.rstrip("\r\n")


# Drawing -------------------------------------------------------------------------------------------

Line = tuple[str, str | None]


class _Screen:
    """Draws a prompt's lines, and draws over them again after every key."""

    def __init__(this, output: Any) -> None:
        this.output = output
        this.stream = output.stream
        this.height = 0

    def draw(this, lines: Sequence[Line]) -> None:
        width = max(20, shutil.get_terminal_size((80, 24)).columns - 1)
        drawing = f"\x1b[{this.height}A\r\x1b[J" if this.height else ""
        for text, style in lines:
            text = text if len(text) <= width else text[:width - 3] + "..."
            drawing += (this.output.style(text, style) if style else text) + "\n"
        this.stream.write(drawing)
        this.stream.flush()
        this.height = len(lines)

    def showCursor(this, visible: bool) -> None:
        this.stream.write("\x1b[?25h" if visible else "\x1b[?25l")
        this.stream.flush()


def _window(total: int, cursor: int, size: int) -> range:
    """The slice of a long list to show, so the highlighted row is always on screen."""
    size = max(1, size)
    if total <= size:
        return range(total)
    first = min(max(0, cursor - size + 1), total - size)
    return range(first, first + size)


# Options and validation --------------------------------------------------------------------------------

Pair = tuple[Any, str]


def _pairs(options: Any) -> list[Pair]:
    """Options as (value, label): a dict gives its keys back, a list gives its items back."""
    if isinstance(options, dict):
        return [(key, str(label)) for key, label in options.items()]
    return [(item, str(item)) for item in (options or [])]


def _pick(pairs: Sequence[Pair], typed: str) -> Pair | None:
    """What a typed answer points at: the number in the list, the value or the label."""
    typed = typed.strip()
    if typed.isdigit() and int(typed) < len(pairs):
        return pairs[int(typed)]
    for pair in pairs:
        if typed == str(pair[0]) or typed.lower() == pair[1].lower():
            return pair
    return None


def _listOptions(output: Any, pairs: Sequence[Pair], marked: Sequence[Any] = ()) -> None:
    for index, (value, label) in enumerate(pairs):
        output.line(f"  [{index}] {label}" + (" *" if value in marked else ""))


def _ruleMessage(rules: Any, value: Any) -> str | None:
    """Validation rules instead of a function: 'required|email', or {'email': 'required|email'}."""
    from venom_validator import Validator

    fields = rules if isinstance(rules, dict) else {"value": rules}
    validator = Validator.make({name: value for name in fields}, fields)
    return validator.errors().first() if validator.fails() else None


class _Question:
    """One prompt. Drawn and driven by keys on a terminal, typed as plain text anywhere else."""

    keysHint = ""

    def __init__(this, label: str, required: bool | str = False, validate: Any = None, hint: str = "",
                 transform: Callable[[Any], Any] | None = None) -> None:
        this.label = label
        this.required = required
        this.validate = validate
        this.hint = hint
        this.transform = transform
        this.output = _currentOutput()
        this.problem = ""
        this.inputEnded = False

    def ask(this) -> Any:
        mode = _mode(this.output)
        if mode == "keys":
            return this.askWithKeys()
        while True:
            value = this.transformed(this.answered() if mode == "answers" else this.typed())
            problem = this.problemWith(value)
            if problem is None:
                return value
            if this.inputEnded:
                raise CommandError(f"{this.label} {problem}")
            this.output.error(problem)

    def askWithKeys(this) -> Any:
        screen = _Screen(this.output)
        screen.showCursor(False)
        try:
            while True:
                screen.draw(this.frame())
                key = _readKey()
                if key == Key.CTRL_C:
                    raise KeyboardInterrupt
                if not this.submits(key):
                    this.problem = ""
                    this.press(key)
                    continue
                value = this.transformed(this.value())
                this.problem = this.problemWith(value) or ""
                if not this.problem:
                    screen.draw([(f" {this.label}", "question"), (f"   {this.shown(value)}", "dim")])
                    return value
        finally:
            screen.showCursor(True)

    def frame(this) -> list[Line]:
        lines: list[Line] = [(f" {this.label}", "question"), *this.body()]
        if this.problem:
            lines.append((f"   {this.problem}", "warn"))
        elif this.hint or this.keysHint:
            lines.append((f"   {this.hint or this.keysHint}", "dim"))
        return lines

    def transformed(this, value: Any) -> Any:
        return this.transform(value) if this.transform is not None else value

    def problemWith(this, value: Any) -> str | None:
        if this.required and this.isEmpty(value):
            return this.required if isinstance(this.required, str) else "Required."
        if this.validate is None:
            return None
        if callable(this.validate):
            return this.validate(value) or None
        return _ruleMessage(this.validate, value)

    def isEmpty(this, value: Any) -> bool:
        return value is None or value == "" or value == []

    def submits(this, key: str) -> bool:
        return key == Key.ENTER

    def shown(this, value: Any) -> str:
        return str(value)

    def explain(this) -> None:
        if this.hint:
            this.output.line(this.hint, "dim")

    def readLine(this, text: str) -> str | None:
        line = _readLine(this.output, text)
        if line is None:
            this.inputEnded = True
        return line

    def body(this) -> list[Line]:
        raise NotImplementedError

    def press(this, key: str) -> None:
        raise NotImplementedError

    def value(this) -> Any:
        raise NotImplementedError

    def typed(this) -> Any:
        raise NotImplementedError

    def answered(this) -> Any:
        return this.output.answer(this.label)


class _Text(_Question):
    def __init__(this, label: str, placeholder: str = "", default: str = "", **options: Any) -> None:
        super().__init__(label, **options)
        this.placeholder = placeholder
        this.default = default
        this.text = default

    def type(this, key: str) -> bool:
        """Edit the text with this key. False when the key is not one that types."""
        if key in (Key.BACKSPACE, Key.DELETE):
            this.text = this.text[:-1]
        elif len(key) == 1 and key >= " ":
            this.text += key
        else:
            return False
        return True

    def press(this, key: str) -> None:
        this.type(key)

    def body(this) -> list[Line]:
        if not this.text and this.placeholder:
            return [(f" > {this.placeholder}", "dim")]
        return [(f" > {this.text}_", None)]

    def value(this) -> str:
        return this.text

    def typed(this) -> str:
        this.explain()
        suffix = f" [{this.default}]" if this.default else ""
        line = this.readLine(f"{this.label}{suffix}: ")
        return (line or "").strip() or this.default

    def answered(this) -> str:
        answer = this.output.answer(this.label)
        return this.default if answer is None else str(answer)


class _Password(_Text):
    def body(this) -> list[Line]:
        if not this.text and this.placeholder:
            return [(f" > {this.placeholder}", "dim")]
        return [(f" > {'*' * len(this.text)}_", None)]

    def shown(this, value: Any) -> str:
        return "*" * len(str(value))

    def typed(this) -> str:
        this.explain()
        if _isTerminal(sys.stdin):
            return getpass.getpass(f"{this.label}: ", stream=this.output.stream)
        return (this.readLine(f"{this.label}: ") or "").strip()


class _Textarea(_Text):
    keysHint = "Enter starts a new line. Press Ctrl+D to submit."

    def __init__(this, label: str, rows: int = 5, **options: Any) -> None:
        super().__init__(label, **options)
        this.rows = max(1, rows)

    def submits(this, key: str) -> bool:
        return key == Key.CTRL_D

    def press(this, key: str) -> None:
        if key == Key.ENTER:
            this.text += "\n"
        else:
            this.type(key)

    def body(this) -> list[Line]:
        if not this.text and this.placeholder:
            return [(f" > {this.placeholder}", "dim")]
        written = (this.text + "_").split("\n")
        return [(f" > {line}", None) for line in written[-this.rows:]]

    def shown(this, value: Any) -> str:
        lines = str(value).splitlines() or [""]
        return lines[0] + (f" (+{len(lines) - 1} lines)" if len(lines) > 1 else "")

    def typed(this) -> str:
        this.output.line(this.label, "question")
        this.explain()
        this.output.line("Finish with an empty line.", "dim")
        lines: list[str] = []
        while True:
            line = this.readLine("> ")
            if not line:
                break
            lines.append(line)
        return "\n".join(lines) or this.default


class _Confirm(_Question):
    def __init__(this, label: str, default: bool = True, yes: str = "Yes", no: str = "No", **options: Any) -> None:
        super().__init__(label, **options)
        this.default = default
        this.accepted = default
        this.yes = yes
        this.no = no

    def isEmpty(this, value: Any) -> bool:
        return value is not True

    def press(this, key: str) -> None:
        if key.lower() == "y":
            this.accepted = True
        elif key.lower() == "n":
            this.accepted = False
        elif key in (Key.LEFT, Key.RIGHT, Key.UP, Key.DOWN, Key.TAB, "h", "l"):
            this.accepted = not this.accepted

    def body(this) -> list[Line]:
        marks = ("(*)", "( )") if this.accepted else ("( )", "(*)")
        return [(f"   {marks[0]} {this.yes}   {marks[1]} {this.no}", None)]

    def value(this) -> bool:
        return this.accepted

    def shown(this, value: Any) -> str:
        return this.yes if value else this.no

    def typed(this) -> bool:
        this.explain()
        line = this.readLine(f"{this.label} ({'Y/n' if this.default else 'y/N'}): ")
        answer = (line or "").strip().lower()
        if not answer:
            return this.default
        return answer in ("y", "yes", "true", "1", this.yes.lower())

    def answered(this) -> bool:
        answer = this.output.answer(this.label)
        if answer is None:
            return this.default
        return answer if isinstance(answer, bool) else str(answer).lower() in ("y", "yes", "true", "1")


class _Select(_Question):
    def __init__(this, label: str, options: Any, default: Any = None, scroll: int = 5, **options_: Any) -> None:
        super().__init__(label, **options_)
        this.options = _pairs(options)
        if not this.options:
            raise ValueError(f"The prompt \"{label}\" has no options to choose from.")
        this.scroll = scroll
        values = [value for value, _label in this.options]
        this.cursor = values.index(default) if default in values else 0

    def move(this, key: str, total: int) -> bool:
        """Move the highlight with this key. False when the key is not one that moves."""
        if key in (Key.UP, "k"):
            this.cursor = (this.cursor - 1) % total
        elif key in (Key.DOWN, "j"):
            this.cursor = (this.cursor + 1) % total
        elif key == Key.HOME:
            this.cursor = 0
        elif key == Key.END:
            this.cursor = total - 1
        else:
            return False
        return True

    def press(this, key: str) -> None:
        this.move(key, len(this.options))

    def rows(this, marked: Callable[[Any], str] = lambda value: "") -> list[Line]:
        visible = _window(len(this.options), this.cursor, this.scroll)
        lines: list[Line] = []
        for index in visible:
            value, label = this.options[index]
            pointer = ">" if index == this.cursor else " "
            lines.append((f" {pointer} {marked(value)}{label}", "info" if index == this.cursor else None))
        if len(visible) < len(this.options):
            lines.append((f"   {this.cursor + 1} of {len(this.options)}", "dim"))
        return lines

    def body(this) -> list[Line]:
        return this.rows()

    def value(this) -> Any:
        return this.options[this.cursor][0]

    def shown(this, value: Any) -> str:
        return next((label for key, label in this.options if key == value), str(value))

    def typed(this) -> Any:
        this.output.line(this.label, "question")
        this.explain()
        _listOptions(this.output, this.options)
        while True:
            line = this.readLine(f"Choose [{this.cursor}]: ")
            if not (line or "").strip():
                return this.value()
            picked = _pick(this.options, line)
            if picked is not None:
                return picked[0]
            this.output.error("Choose one of the options listed.")

    def answered(this) -> Any:
        answer = this.output.answer(this.label, [label for _value, label in this.options])
        return this.value() if answer is None else _valueOf(this.options, answer)


def _valueOf(pairs: Sequence[Pair], answer: Any) -> Any:
    """A test may answer with the value or with the label shown."""
    values = [value for value, _label in pairs]
    if answer in values:
        return answer
    return next((value for value, label in pairs if label == answer), answer)


class _MultiSelect(_Select):
    keysHint = "Use the space bar to select options."

    def __init__(this, label: str, options: Any, default: Sequence[Any] = (), **options_: Any) -> None:
        super().__init__(label, options, **options_)
        this.default = [value for value, _label in this.options if value in list(default or [])]
        this.chosen = list(this.default)

    def press(this, key: str) -> None:
        if key == Key.SPACE:
            this.toggle(this.options[this.cursor][0])
        elif key == Key.CTRL_A:
            everything = [value for value, _label in this.options]
            this.chosen = [] if len(this.chosen) == len(everything) else everything
        else:
            this.move(key, len(this.options))

    def toggle(this, value: Any) -> None:
        if value in this.chosen:
            this.chosen.remove(value)
        else:
            this.chosen.append(value)

    def body(this) -> list[Line]:
        return this.rows(lambda value: "[x] " if value in this.chosen else "[ ] ")

    def value(this) -> list[Any]:
        return [value for value, _label in this.options if value in this.chosen]

    def shown(this, value: Any) -> str:
        return ", ".join(label for key, label in this.options if key in value) or "None"

    def typed(this) -> list[Any]:
        this.output.line(this.label, "question")
        this.explain()
        _listOptions(this.output, this.options, this.default)
        positions = ",".join(str(index) for index, (value, _label) in enumerate(this.options)
                             if value in this.default)
        while True:
            line = this.readLine(f"Choose, separated by commas{f' [{positions}]' if positions else ''}: ")
            parts = [part for part in (line or "").split(",") if part.strip()]
            if not parts:
                return list(this.default)
            picked = [_pick(this.options, part) for part in parts]
            if None not in picked:
                chosen = [pair[0] for pair in picked]
                return [value for value, _label in this.options if value in chosen]
            this.output.error("Choose from the options listed.")

    def answered(this) -> list[Any]:
        answer = this.output.answer(this.label, [label for _value, label in this.options])
        if answer is None:
            return list(this.default)
        answers = list(answer) if isinstance(answer, (list, tuple, set)) else [answer]
        return [_valueOf(this.options, item) for item in answers]


class _Suggest(_Text):
    def __init__(this, label: str, options: Any, scroll: int = 5, **options_: Any) -> None:
        super().__init__(label, **options_)
        this.options = options
        this.scroll = scroll
        this.highlighted = -1
        this.suggestedFor: str | None = None
        this.suggestions: list[str] = []

    def matches(this) -> list[str]:
        if this.suggestedFor != this.text:
            if callable(this.options):
                found = this.options(this.text)
            else:
                found = [item for item in this.options if str(item).lower().startswith(this.text.lower())]
            this.suggestions = [str(item) for item in found]
            this.suggestedFor = this.text
        return this.suggestions

    def press(this, key: str) -> None:
        matches = this.matches()
        if key == Key.DOWN and matches:
            this.highlighted = min(this.highlighted + 1, len(matches) - 1)
        elif key == Key.UP:
            this.highlighted = max(this.highlighted - 1, -1)
        elif key == Key.TAB and matches:
            this.text = matches[max(this.highlighted, 0)]
            this.highlighted = -1
        elif this.type(key):
            this.highlighted = -1

    def body(this) -> list[Line]:
        lines = super().body()
        matches = this.matches()
        for index in _window(len(matches), max(this.highlighted, 0), this.scroll):
            pointer = ">" if index == this.highlighted else " "
            lines.append((f"   {pointer} {matches[index]}", "info" if index == this.highlighted else "dim"))
        return lines

    def value(this) -> str:
        return this.matches()[this.highlighted] if this.highlighted >= 0 else this.text

    def typed(this) -> str:
        if not callable(this.options) and this.options:
            shown = [str(item) for item in this.options][:max(1, this.scroll)]
            more = ", ..." if len(this.options) > len(shown) else ""
            this.output.line(f"Suggestions: {', '.join(shown)}{more}", "dim")
        return super().typed()


class _Search(_Question):
    def __init__(this, label: str, options: Callable[[str], Any], placeholder: str = "", scroll: int = 5,
                 **options_: Any) -> None:
        super().__init__(label, **options_)
        this.options = options
        this.placeholder = placeholder
        this.scroll = scroll
        this.text = ""
        this.searchedFor: str | None = None
        this.found: list[Pair] = []
        this.cursor = 0
        this.firstHighlight = 0

    def results(this) -> list[Pair]:
        if this.searchedFor != this.text:
            this.found = _pairs(this.options(this.text))
            this.searchedFor = this.text
        return this.found

    def press(this, key: str) -> None:
        results = this.results()
        if key == Key.DOWN and results:
            this.cursor = min(this.cursor + 1, len(results) - 1)
        elif key == Key.UP and results:
            this.cursor = max(this.cursor - 1, this.firstHighlight)
        elif key in (Key.BACKSPACE, Key.DELETE):
            this.text = this.text[:-1]
            this.cursor = this.firstHighlight
        elif len(key) == 1 and key >= " ":
            this.text += key
            this.cursor = this.firstHighlight
        if this.results():
            this.cursor = min(this.cursor, len(this.results()) - 1)

    def marker(this, value: Any) -> str:
        return ""

    def body(this) -> list[Line]:
        typed = (f" > {this.placeholder}", "dim") if not this.text and this.placeholder else (f" > {this.text}_", None)
        lines: list[Line] = [typed]
        results = this.results()
        for index in _window(len(results), max(this.cursor, 0), this.scroll):
            value, label = results[index]
            pointer = ">" if index == this.cursor else " "
            lines.append((f"   {pointer} {this.marker(value)}{label}", "info" if index == this.cursor else None))
        if this.text and not results:
            lines.append(("     No results.", "dim"))
        return lines

    def value(this) -> Any:
        results = this.results()
        return results[this.cursor][0] if results and this.cursor >= 0 else None

    def shown(this, value: Any) -> str:
        return next((label for key, label in this.found if key == value), "" if value is None else str(value))

    def searchByTyping(this, question: str) -> list[Pair] | None:
        """Ask for a search and list what it finds. None when nothing more is typed."""
        while True:
            line = this.readLine(question)
            if not (line or "").strip():
                return None
            results = _pairs(this.options(line.strip()))
            if results:
                _listOptions(this.output, results)
                return results
            this.output.line("No results.", "comment")

    def typed(this) -> Any:
        this.explain()
        while True:
            results = this.searchByTyping(f"{this.label} (type to search): ")
            if results is None:
                return None
            line = this.readLine("Choose, or press Enter to search again: ")
            picked = _pick(results, line or "") if (line or "").strip() else None
            if picked is not None:
                return picked[0]
            if this.inputEnded:
                return None

    def answered(this) -> Any:
        return this.output.answer(this.label, this.options)


class _MultiSearch(_Search):
    keysHint = "Use the space bar to select options."

    def __init__(this, label: str, options: Callable[[str], Any], **options_: Any) -> None:
        super().__init__(label, options, **options_)
        # Nothing is highlighted until an arrow is pressed, so a space can still be typed
        this.firstHighlight = -1
        this.cursor = -1
        this.chosen: dict[Any, str] = {}

    def press(this, key: str) -> None:
        results = this.results()
        if key == Key.SPACE and results and this.cursor >= 0:
            value, label = results[this.cursor]
            if value in this.chosen:
                del this.chosen[value]
            else:
                this.chosen[value] = label
            return
        super().press(key)

    def marker(this, value: Any) -> str:
        return "[x] " if value in this.chosen else "[ ] "

    def body(this) -> list[Line]:
        lines = super().body()
        if this.chosen:
            lines.append((f"   Selected: {', '.join(this.chosen.values())}", "dim"))
        return lines

    def value(this) -> list[Any]:
        return list(this.chosen)

    def shown(this, value: Any) -> str:
        return ", ".join(this.chosen.get(key, str(key)) for key in value) or "None"

    def typed(this) -> list[Any]:
        this.explain()
        chosen: list[Any] = []
        while True:
            results = this.searchByTyping(f"{this.label} (type to search, Enter to finish): ")
            if results is None:
                return chosen
            line = this.readLine("Choose, separated by commas: ")
            for part in (line or "").split(","):
                picked = _pick(results, part) if part.strip() else None
                if picked is not None and picked[0] not in chosen:
                    chosen.append(picked[0])

    def answered(this) -> list[Any]:
        answer = this.output.answer(this.label, this.options)
        if answer is None:
            return []
        return list(answer) if isinstance(answer, (list, tuple, set)) else [answer]


# The functions -------------------------------------------------------------------------------------


def text(label: str, placeholder: str = "", default: str = "", required: bool | str = False,
         validate: Any = None, hint: str = "", transform: Callable[[str], Any] | None = None) -> str:
    """One line of text."""
    return _Text(label, placeholder, default, required=required, validate=validate, hint=hint,
                 transform=transform).ask()


def textarea(label: str, placeholder: str = "", default: str = "", required: bool | str = False,
             validate: Any = None, hint: str = "", rows: int = 5,
             transform: Callable[[str], Any] | None = None) -> str:
    """Several lines of text."""
    return _Textarea(label, rows, placeholder=placeholder, default=default, required=required,
                     validate=validate, hint=hint, transform=transform).ask()


def password(label: str, placeholder: str = "", required: bool | str = False, validate: Any = None,
             hint: str = "", transform: Callable[[str], Any] | None = None) -> str:
    """Text that is never shown as it is typed."""
    return _Password(label, placeholder, required=required, validate=validate, hint=hint,
                     transform=transform).ask()


def confirm(label: str, default: bool = True, yes: str = "Yes", no: str = "No", required: bool | str = False,
            validate: Any = None, hint: str = "", transform: Callable[[bool], Any] | None = None) -> bool:
    """Yes or no. With required, only yes is accepted."""
    return _Confirm(label, default, yes, no, required=required, validate=validate, hint=hint,
                    transform=transform).ask()


def select(label: str, options: Any, default: Any = None, scroll: int = 5, validate: Any = None,
           hint: str = "", required: bool | str = True, transform: Callable[[Any], Any] | None = None) -> Any:
    """One of a list. A dict of value: label gives the value back."""
    return _Select(label, options, default, scroll, required=required, validate=validate, hint=hint,
                   transform=transform).ask()


def multiselect(label: str, options: Any, default: Sequence[Any] = (), scroll: int = 5,
                required: bool | str = False, validate: Any = None, hint: str = "",
                transform: Callable[[list], Any] | None = None) -> list:
    """Any number of a list, as a list."""
    return _MultiSelect(label, options, default, scroll=scroll, required=required, validate=validate,
                        hint=hint, transform=transform).ask()


def suggest(label: str, options: Sequence[str] | Callable[[str], Sequence[str]], placeholder: str = "",
            default: str = "", scroll: int = 5, required: bool | str = False, validate: Any = None,
            hint: str = "", transform: Callable[[str], Any] | None = None) -> str:
    """Text with suggestions to complete it. Anything may still be typed."""
    return _Suggest(label, options, scroll, placeholder=placeholder, default=default, required=required,
                    validate=validate, hint=hint, transform=transform).ask()


def search(label: str, options: Callable[[str], Any], placeholder: str = "", scroll: int = 5,
           validate: Any = None, hint: str = "", required: bool | str = True,
           transform: Callable[[Any], Any] | None = None) -> Any:
    """One result of a search: options(typed) returns a list, or a dict of value: label."""
    return _Search(label, options, placeholder, scroll, required=required, validate=validate, hint=hint,
                   transform=transform).ask()


def multisearch(label: str, options: Callable[[str], Any], placeholder: str = "", scroll: int = 5,
                required: bool | str = False, validate: Any = None, hint: str = "",
                transform: Callable[[list], Any] | None = None) -> list:
    """Any number of results, from as many searches as it takes."""
    return _MultiSearch(label, options, placeholder=placeholder, scroll=scroll, required=required,
                        validate=validate, hint=hint, transform=transform).ask()


def pause(message: str = "Press ENTER to continue.") -> bool:
    """Wait for Enter. Where nobody can press it, the message is printed and the command goes on."""
    output = _currentOutput()
    output.line(message)
    mode = _mode(output)
    if mode == "keys":
        while True:
            key = _readKey()
            if key == Key.CTRL_C:
                raise KeyboardInterrupt
            if key == Key.ENTER:
                break
    elif mode == "plain" and _isTerminal(sys.stdin):
        sys.stdin.readline()
    return True


def spin(callback: Callable[[], Any], message: str = "") -> Any:
    """Run the callback behind a spinner and return what it returns."""
    output = _currentOutput()
    stream = output.stream
    if Prompt.isFaked() or callable(getattr(output, "answer", None)) or not _isTerminal(stream):
        if message:
            output.line(message)
        return callback()
    finished = threading.Event()

    def animate() -> None:
        turn = 0
        while not finished.is_set():
            stream.write(f"\r{_SPINNER_FRAMES[turn % len(_SPINNER_FRAMES)]} {message}")
            stream.flush()
            turn += 1
            finished.wait(0.1)

    spinner = threading.Thread(target=animate, daemon=True)
    spinner.start()
    try:
        return callback()
    finally:
        finished.set()
        spinner.join()
        stream.write("\r" + " " * (len(message) + 2) + "\r")
        stream.flush()


def progress(label: str, steps: Iterable[Any] | int, callback: Callable[..., Any] | None = None,
             hint: str = "") -> Any:
    """A progress bar over the steps. With a callback it runs each step and returns the results;
    without one it returns the bar: start(), advance(), finish()."""
    output = _currentOutput()
    items = list(range(steps)) if isinstance(steps, int) else list(steps)
    if label:
        output.line(label)
    if hint:
        output.line(hint, "dim")
    bar = ProgressBar(output, len(items))
    if callback is None:
        return bar
    bar.start()
    passBar = _takesTwoArguments(callback)
    results = []
    for item in items:
        results.append(callback(item, bar) if passBar else callback(item))
        bar.advance()
    bar.finish()
    return results


def note(message: str) -> None:
    _currentOutput().line(message)


def info(message: str) -> None:
    _currentOutput().info(message)


def warning(message: str) -> None:
    _currentOutput().warn(message)


def error(message: str) -> None:
    _currentOutput().error(message)


def alert(message: str) -> None:
    _currentOutput().line(f" {message} ", "error")


def intro(message: str) -> None:
    output = _currentOutput()
    output.newLine()
    output.line(f" {message} ", "bold")
    output.newLine()


def outro(message: str) -> None:
    output = _currentOutput()
    output.newLine()
    output.line(f" {message}")
    output.newLine()


def table(headers: Sequence[str], rows: Iterable[Sequence[object]]) -> None:
    _currentOutput().table(headers, rows)


class FormBuilder:
    """form(): several prompts asked in order, answered together.

        answers = form().text('Name', required=True, name='name').confirm('Subscribe?', name='subscribe').submit()
        answers['name']

    A prompt without a name is found by its position.
    """

    def __init__(this) -> None:
        this.steps: list[tuple[Callable[[dict], Any], Any]] = []

    def add(this, step: Callable[[dict], Any], name: Any = None) -> "FormBuilder":
        """Any step: it receives the answers so far, and what it returns is the answer."""
        this.steps.append((step, name))
        return this

    def submit(this) -> dict:
        responses: dict = {}
        for position, (step, name) in enumerate(this.steps):
            responses[position if name is None else name] = step(responses)
        return responses


def _formStep(prompt: Callable[..., Any]) -> Callable[..., FormBuilder]:
    def step(this: FormBuilder, *arguments: Any, name: Any = None, **options: Any) -> FormBuilder:
        return this.add(lambda responses: prompt(*arguments, **options), name)

    step.__name__ = prompt.__name__
    step.__doc__ = prompt.__doc__
    return step


for _prompt in (text, textarea, password, confirm, select, multiselect, suggest, search, multisearch, pause,
                note, info, warning, error, alert, intro, outro):
    setattr(FormBuilder, _prompt.__name__, _formStep(_prompt))
del _prompt


def form() -> FormBuilder:
    return FormBuilder()


__all__ = [
    "FormBuilder", "Key", "Prompt", "alert", "confirm", "error", "form", "info", "intro", "multisearch",
    "multiselect", "note", "outro", "password", "pause", "progress", "search", "select", "spin", "suggest",
    "table", "text", "textarea", "usingOutput", "warning",
]
