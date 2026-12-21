"""flake8 reports a missing await as VEN001, so an editor running flake8 underlines it live."""

import ast
import subprocess
import sys
from importlib.metadata import entry_points

import pytest

from venom.lint.flake8 import MissingAwaitChecker

SOURCE = '''from venom.cache import Cache
from app.Models.User import User


async def show(request, id):
    user = User.find(id)
    settings = {"a": 1}
    settings.get("a")
    await Cache.put("seen", True, 60)
    return user


def sync(id):
    return User.find(id)
'''


def report(source: str) -> list[tuple[int, int, str]]:
    checker = MissingAwaitChecker(ast.parse(source), "app/views.py")
    return [(line, column, message) for line, column, message, _ in checker.run()]


def test_a_call_that_is_not_awaited_is_reported_at_its_line_and_column():
    assert report(SOURCE) == [(6, 11, "VEN001 User.find() is not awaited")]


def test_code_with_every_await_in_place_reports_nothing():
    assert report(SOURCE.replace("user = User.find(id)", "user = await User.find(id)")) == []


def test_the_awaitable_names_are_found_once_per_process():
    first = MissingAwaitChecker.names()
    assert MissingAwaitChecker.names() is first


def test_installing_venom_registers_the_plugin_with_flake8(tmp_path):
    registered = [entry for entry in entry_points(group="flake8.extension") if entry.name == "VEN"]
    if not registered:
        pytest.skip("Venom is not installed here, so its entry points are not registered")
    pytest.importorskip("flake8")
    file = tmp_path / "views.py"
    file.write_text(SOURCE, encoding="utf-8")
    command = [sys.executable, "-m", "flake8", "--select", "VEN", str(file)]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 1
    assert result.stdout.strip().endswith("views.py:6:12: VEN001 User.find() is not awaited")
