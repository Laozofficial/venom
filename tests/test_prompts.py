"""venom.prompts: the prompts of Laravel Prompts, drawn and driven by keys on a terminal, typed as
plain text anywhere else, and answered by the test helpers."""

import io
import os
import sys

import pytest
from venom_console import Application as ConsoleApplication
from venom_console.command import CommandError
from venom_console.output import Output

from venom.prompts import (
    Key,
    Prompt,
    confirm,
    form,
    multisearch,
    multiselect,
    password,
    pause,
    progress,
    search,
    select,
    spin,
    suggest,
    text,
    textarea,
)

FRUITS = ["apple", "apricot", "pear"]


def findFruit(typed):
    return [fruit for fruit in FRUITS if typed in fruit]


@pytest.fixture(autouse=True)
def restorePrompts():
    yield
    Prompt.restore()


def typeLines(monkeypatch, *lines):
    """Answer the plain prompts: what a pipe or a script would send."""
    monkeypatch.setattr(sys, "stdin", io.StringIO("".join(f"{line}\n" for line in lines)))


# Keys ---------------------------------------------------------------------------------------------


def test_multiselect_moves_with_the_arrows_and_toggles_with_space():
    Prompt.fake([Key.DOWN, Key.SPACE, Key.DOWN, Key.SPACE, Key.ENTER])
    assert multiselect("Which roles?", ["admin", "editor", "viewer"]) == ["editor", "viewer"]
    Prompt.assertOutputContains("Which roles?")
    Prompt.assertOutputContains(" > [x] viewer")
    Prompt.assertOutputContains("Use the space bar to select options.")
    Prompt.assertOutputDoesntContain("[x] admin")


def test_multiselect_starts_from_its_defaults_and_gives_dict_keys_back():
    Prompt.fake([Key.DOWN, Key.SPACE, Key.ENTER])
    picked = multiselect("Which permissions?", {"read": "Read", "write": "Write", "delete": "Delete"}, default=["read"])
    assert picked == ["read", "write"]
    Prompt.fake([Key.CTRL_A, Key.ENTER])
    assert multiselect("Which roles?", ["admin", "editor"]) == ["admin", "editor"]


def test_multiselect_required_keeps_asking_until_something_is_chosen():
    Prompt.fake([Key.ENTER, Key.SPACE, Key.ENTER])
    assert multiselect("Which roles?", ["admin", "editor"], required="Pick at least one role.") == ["admin"]
    Prompt.assertOutputContains("Pick at least one role.")


def test_select_starts_on_the_default_and_scrolls_a_long_list():
    Prompt.fake([Key.ENTER])
    assert select("Which role?", ["admin", "editor", "viewer"], default="editor") == "editor"
    Prompt.fake([Key.DOWN, Key.DOWN, Key.DOWN, Key.ENTER])
    assert select("Which number?", list(range(10)), scroll=3) == 3
    Prompt.assertOutputContains("4 of 10")
    Prompt.assertOutputDoesntContain(" 5\n")
    Prompt.fake([Key.UP, Key.ENTER])
    assert select("Which database?", {"mysql": "MySQL", "pgsql": "PostgreSQL"}) == "pgsql"


def test_text_types_edits_and_validates():
    Prompt.fake(["Adx", Key.BACKSPACE, Key.ENTER, "a", Key.ENTER])
    name = text("What is your name?", placeholder="Ada", validate=lambda value: "Too short." if len(value) < 3 else None)
    assert name == "Ada"
    Prompt.assertOutputContains(" > Ada")
    Prompt.assertOutputContains("Too short.")


def test_text_required_default_transform_and_validation_rules():
    Prompt.fake([Key.ENTER, "x", Key.ENTER])
    assert text("Name", required=True) == "x"
    Prompt.assertOutputContains("Required.")
    Prompt.fake([Key.ENTER])
    assert text("Name", default="Ada", transform=lambda value: value.upper()) == "ADA"
    Prompt.fake(["bo", Key.ENTER, "@example.com", Key.ENTER])
    assert text("Email", validate="required|email") == "bo@example.com"
    Prompt.assertOutputContains("must be a valid email address")


def test_password_never_shows_what_is_typed():
    Prompt.fake(["hunter2", Key.ENTER])
    assert password("Password") == "hunter2"
    Prompt.assertOutputContains("*******")
    Prompt.assertOutputDoesntContain("hunter2")


def test_textarea_takes_new_lines_until_ctrl_d():
    Prompt.fake(["first", Key.ENTER, "second", Key.CTRL_D])
    assert textarea("Tell us more") == "first\nsecond"


def test_confirm_switches_with_the_arrows_and_the_letters():
    Prompt.fake([Key.ENTER])
    assert confirm("Continue?") is True
    Prompt.fake([Key.RIGHT, Key.ENTER])
    assert confirm("Continue?") is False
    Prompt.fake(["n", Key.ENTER, "y", Key.ENTER])
    assert confirm("Accept the terms?", required="You must accept.") is True
    Prompt.assertOutputContains("You must accept.")


def test_suggest_completes_or_takes_what_was_typed():
    Prompt.fake(["a", Key.DOWN, Key.DOWN, Key.ENTER])
    assert suggest("Which fruit?", FRUITS) == "apricot"
    Prompt.fake(["a", Key.TAB, "s", Key.ENTER])
    assert suggest("Which fruit?", FRUITS) == "apples"
    Prompt.fake(["kiwi", Key.ENTER])
    assert suggest("Which fruit?", lambda typed: findFruit(typed)) == "kiwi"


def test_search_looks_up_as_you_type():
    Prompt.fake(["ap", Key.DOWN, Key.ENTER])
    assert search("Find a fruit", findFruit) == "apricot"
    Prompt.fake(["zz", Key.ENTER, Key.BACKSPACE, Key.BACKSPACE, "pe", Key.ENTER])
    assert search("Find a fruit", lambda typed: {fruit.upper(): fruit for fruit in findFruit(typed)}) == "PEAR"
    Prompt.assertOutputContains("No results.")
    Prompt.assertOutputContains("Required.")


def test_multisearch_keeps_what_was_chosen_across_searches():
    Prompt.fake(["ap", Key.DOWN, Key.SPACE, Key.BACKSPACE, Key.BACKSPACE, "pe", Key.DOWN, Key.SPACE, Key.ENTER])
    assert multisearch("Find fruits", findFruit) == ["apple", "pear"]
    Prompt.assertOutputContains("Selected: apple, pear")
    Prompt.fake([Key.ENTER])
    assert multisearch("Find fruits", findFruit) == []


def test_pause_spin_progress_and_form():
    Prompt.fake([Key.ENTER, "Ada", Key.ENTER, Key.ENTER])
    assert pause("Press ENTER to go on.") is True
    assert spin(lambda: 42, "Thinking...") == 42
    assert progress("Importing", [1, 2, 3], lambda item: item * 2) == [2, 4, 6]
    answers = form().text("Name", required=True, name="name").confirm("Subscribe?").submit()
    assert answers == {"name": "Ada", 1: True}
    Prompt.assertOutputContains("Press ENTER to go on.")
    Prompt.assertOutputContains("Thinking...")
    Prompt.assertOutputContains("3/3")


def test_a_fake_that_runs_out_of_keys_says_so():
    Prompt.fake(["Ada"])
    with pytest.raises(RuntimeError, match="ran out of keys"):
        text("Name")


@pytest.mark.skipif(os.name != "nt", reason="the Windows console keys")
def test_windows_keys_are_read_as_the_same_keys(monkeypatch):
    import msvcrt

    from venom.prompts import _readKey

    pressed = iter(["\xe0", "H", "\xe0", "P", "\x00", "K", "\r", "\x08", " ", "a"])
    monkeypatch.setattr(msvcrt, "getwch", lambda: next(pressed))
    keys = [_readKey() for _ in range(7)]
    assert keys == [Key.UP, Key.DOWN, Key.LEFT, Key.ENTER, Key.BACKSPACE, Key.SPACE, "a"]


# Plain text ---------------------------------------------------------------------------------------


def test_without_a_terminal_prompts_are_typed(monkeypatch, capsys):
    typeLines(monkeypatch, "Ada", "1", "0, viewer", "ap", "1", "y", "")
    assert text("What is your name?") == "Ada"
    assert select("Which role?", {"a": "Admin", "e": "Editor"}) == "e"
    assert multiselect("Which roles?", ["admin", "editor", "viewer"]) == ["admin", "viewer"]
    assert search("Find a fruit", findFruit) == "apricot"
    assert confirm("Continue?", default=False) is True
    assert text("Nickname", default="none") == "none"
    out = capsys.readouterr().out
    assert "What is your name?: " in out and "  [1] Editor" in out and "  [1] apricot" in out
    assert "Continue? (y/N): " in out and "Nickname [none]: " in out


def test_plain_prompts_ask_again_until_the_answer_is_valid(monkeypatch, capsys):
    typeLines(monkeypatch, "", "ab", "abc", "9", "editor", "", "1")
    assert text("Name", required=True, validate=lambda value: "Too short." if len(value) < 3 else None) == "abc"
    assert select("Which role?", ["admin", "editor"]) == "editor"
    assert multiselect("Which roles?", ["admin", "editor"], required=True) == ["editor"]
    captured = capsys.readouterr()
    assert "Required." in captured.err and "Too short." in captured.err
    assert "Choose one of the options listed." in captured.err


def test_plain_defaults_textarea_suggest_and_multisearch(monkeypatch, capsys):
    typeLines(monkeypatch, "", "", "line one", "line two", "", "kiwi", "ap", "0,1", "pe", "pear", "")
    assert select("Which role?", ["admin", "editor"], default="editor") == "editor"
    assert multiselect("Which roles?", ["admin", "editor"], default=["editor"]) == ["editor"]
    assert textarea("Tell us more") == "line one\nline two"
    assert suggest("Which fruit?", FRUITS) == "kiwi"
    assert multisearch("Find fruits", findFruit) == ["apple", "apricot", "pear"]
    out = capsys.readouterr().out
    assert "Suggestions: apple, apricot, pear" in out and "  [1] editor *" in out


def test_plain_pause_and_spin_do_not_wait_or_animate(monkeypatch, capsys):
    typeLines(monkeypatch)
    assert pause() is True
    assert spin(lambda: "done", "Working...") == "done"
    assert capsys.readouterr().out == "Press ENTER to continue.\nWorking...\n"


def test_a_required_prompt_fails_when_the_input_has_ended(monkeypatch):
    typeLines(monkeypatch)
    with pytest.raises(CommandError, match="Name Required."):
        text("Name", required=True)
    assert text("Nickname", default="none") == "none"
    assert search("Find a fruit", findFruit, required=False) is None


def test_spin_animates_on_a_terminal():
    class Terminal(io.StringIO):
        def isatty(this):
            return True

    terminal = Terminal()
    from venom.prompts import usingOutput

    with usingOutput(Output(terminal, terminal, color=False)):
        assert spin(lambda: "done", "Working...") == "done"
    assert "\r| Working..." in terminal.getvalue()
    assert terminal.getvalue().endswith("\r" + " " * len("| Working...") + "\r")


# Commands and their tests -------------------------------------------------------------------------


def surveyConsole():
    from venom.console import Command

    class Survey(Command):
        signature = "survey"

        def handle(this):
            name = this.text("What is your name?", required=True)
            role = this.select("Which role?", {"a": "Admin", "e": "Editor"})
            roles = this.multiselect("Which teams?", ["red", "green", "blue"])
            fruit = this.search("Find a fruit", findFruit)
            fruits = this.multisearch("Find fruits", findFruit)
            town = this.suggest("Which town?", ["Lagos", "Leeds"])
            secret = this.password("Password")
            notes = this.textarea("Notes")
            # The functions answer through the command's output as well
            sure = confirm("Are you sure?")
            this.pause()
            total = this.spin(lambda: 6 * 7, "Counting...")
            this.line(f"{name}|{role}|{','.join(roles)}|{fruit}|{','.join(fruits)}|{town}|{secret}|{notes}|{sure}|{total}")
            return 0

    stream = io.StringIO()
    console = ConsoleApplication("Test", "0", Output(stream, stream, color=False))
    console._discovered = True
    console.add(Survey)
    return console, stream, Survey


def test_a_command_asks_the_new_prompts_as_plain_text(monkeypatch):
    console, stream, Survey = surveyConsole()
    typeLines(monkeypatch, "Ada", "1", "0,2", "ap", "0", "pe", "0", "", "Leeds", "hunter2", "a note", "", "")
    assert Survey(console, Output(stream, stream, color=False)).run([]) == 0
    assert "Ada|e|red,blue|apple|pear|Leeds|hunter2|a note|True|42" in stream.getvalue()


def test_artisan_expectations_answer_the_new_prompts():
    from venom.console.artisan import Artisan
    from venom.testing import PendingCommand

    console, _stream, _Survey = surveyConsole()
    Artisan.useApplication(console)
    try:
        PendingCommand(None, "survey") \
            .expectsQuestion("What is your name?", "Ada") \
            .expectsChoice("Which role?", "Editor", ["Editor", "Admin"]) \
            .expectsChoice("Which teams?", ["red", "blue"], ["red", "green", "blue"], strict=True) \
            .expectsSearch("Find a fruit", "apricot", "ap", ["apple", "apricot"]) \
            .expectsSearch("Find fruits", ["pear"]) \
            .expectsQuestion("Which town?", "Lagos") \
            .expectsQuestion("Password", "hunter2") \
            .expectsQuestion("Notes", "a note") \
            .expectsConfirmation("Are you sure?", "yes") \
            .expectsOutput("Press ENTER to continue.") \
            .expectsOutput("Counting...") \
            .expectsOutput("Ada|e|red,blue|apricot|pear|Lagos|hunter2|a note|True|42") \
            .assertExitCode(0)
    finally:
        Artisan.useApplication(None)


def test_artisan_expectations_check_what_was_offered_and_validate_the_answer():
    from venom.console import Command
    from venom.console.artisan import Artisan
    from venom.testing import PendingCommand

    class Pick(Command):
        signature = "pick"

        def handle(this):
            this.select("Which role?", ["admin", "editor"])
            this.search("Find a fruit", findFruit)
            this.line("name=" + this.text("Name", validate=lambda value: "Too short." if len(value) < 3 else None))

    stream = io.StringIO()
    console = ConsoleApplication("Test", "0", Output(stream, stream, color=False))
    console._discovered = True
    console.add(Pick)
    Artisan.useApplication(console)
    try:
        with pytest.raises(AssertionError, match="has different options"):
            PendingCommand(None, "pick").expectsChoice("Which role?", "admin", ["admin", "owner"]).run()
        with pytest.raises(AssertionError, match="gave different results"):
            PendingCommand(None, "pick").expectsChoice("Which role?", "admin") \
                .expectsSearch("Find a fruit", "pear", "ap", ["pear"]).run()
        # A rejected answer is asked for again, so the test answers twice
        PendingCommand(None, "pick").expectsChoice("Which role?", "admin").expectsSearch("Find a fruit", "pear") \
            .expectsQuestion("Name", "ab").expectsQuestion("Name", "abc") \
            .expectsOutputToContain("Too short.").expectsOutput("name=abc").assertExitCode(0)
    finally:
        Artisan.useApplication(None)
