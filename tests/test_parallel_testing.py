"""venom test --parallel: the command, ParallelTesting's token and hooks, and a database per process."""

import importlib.util
import subprocess
import sys
import unittest

import pytest

from venom.support.parallel_testing import ParallelTesting

MIGRATION = """
from venomorm import Migration
from venomorm.schema import id, string, timestamps


class CreateNotesTable(Migration):
    create = 'notes'
    columns = [id(), string('title'), timestamps()]
"""

DATABASE_CONFIG = """
from venom import env

config = {
    'default': env('DB_CONNECTION', 'sqlite'),
    'connections': {
        'sqlite': {'driver': 'sqlite', 'database': env('DB_DATABASE', 'database/database.sqlite')},
    },
}
"""


SEEDER = """
from venomorm import DB, Seeder


class DatabaseSeeder(Seeder):
    def run(this):
        DB.table('notes').insert({'title': 'seeded'})
"""

PROVIDER = """
from venom import Artisan, ServiceProvider
from venom.testing import ParallelTesting


class AppServiceProvider(ServiceProvider):
    def boot(this):
        ParallelTesting.setUpTestDatabase(lambda database, token: Artisan.call('db:seed'))
"""


def write(project, relativePath, content):
    path = project / relativePath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


@pytest.fixture(autouse=True)
def outsideAParallelRun(monkeypatch):
    """Each test decides for itself which process it pretends to be."""
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.delenv("TEST_TOKEN", raising=False)
    monkeypatch.delenv("VENOM_PARALLEL_TESTING_RECREATE_DATABASES", raising=False)
    ParallelTesting.forget()
    yield
    ParallelTesting.forget()


def projectWithNotes(project, monkeypatch, databaseConfig=True):
    write(project, "database/migrations/2026_01_01_000000_create_notes_table.py", MIGRATION)
    write(project, "database/__init__.py", "")
    if databaseConfig:
        write(project, "config/database.py", DATABASE_CONFIG)
    monkeypatch.chdir(project)
    monkeypatch.syspath_prepend(str(project))
    monkeypatch.setenv("DB_CONNECTION", "sqlite")
    monkeypatch.setenv("DB_DATABASE", "database/testing.sqlite")
    for name in [module for module in sys.modules if module == "database" or module.startswith("database.")]:
        monkeypatch.delitem(sys.modules, name)


def runTestCase(testCase):
    stream = open("nul" if sys.platform == "win32" else "/dev/null", "w")
    return unittest.TextTestRunner(stream=stream).run(unittest.defaultTestLoader.loadTestsFromTestCase(testCase))


# The token ----------------------------------------------------------------------------------------


def test_the_token_is_the_number_of_the_process(monkeypatch):
    assert ParallelTesting.token() is None and not ParallelTesting.inParallel()
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    assert ParallelTesting.token() == "1" and ParallelTesting.inParallel()
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw11")
    assert ParallelTesting.token() == "12"
    monkeypatch.setenv("TEST_TOKEN", "7")
    assert ParallelTesting.token() == "7"
    ParallelTesting.resolveTokenUsing(lambda: 3)
    assert ParallelTesting.token() == "3"
    ParallelTesting.resolveTokenUsing(lambda: None)
    assert ParallelTesting.token() is None


def test_the_test_database_is_named_after_the_token(monkeypatch):
    assert ParallelTesting.testDatabase("shop") == "shop"
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw1")
    assert ParallelTesting.testDatabase("shop") == "shop_test_2"
    assert ParallelTesting.testDatabase("database/database.sqlite") == "database/database.sqlite_test_2"
    assert ParallelTesting.testDatabase(":memory:") == ":memory:"
    assert ParallelTesting.testDatabase("file:shared?mode=memory&cache=shared") == "file:shared?mode=memory&cache=shared"


# Hooks --------------------------------------------------------------------------------------------


def test_hooks_run_only_in_a_parallel_run_and_once_however_often_they_are_registered(monkeypatch):
    calls = []

    def registerHooks():
        ParallelTesting.setUpProcess(lambda token: calls.append(f"setUpProcess {token}"))
        ParallelTesting.setUpTestCase(lambda token, testCase: calls.append(f"setUpTestCase {token} {testCase}"))
        ParallelTesting.tearDownTestCase(lambda token, testCase: calls.append(f"tearDownTestCase {token} {testCase}"))
        ParallelTesting.tearDownProcess(lambda token: calls.append(f"tearDownProcess {token}"))

    registerHooks()
    ParallelTesting.callSetUpProcessCallbacks()
    ParallelTesting.callSetUpTestCaseCallbacks("PostTest")
    assert calls == []

    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw2")
    # A provider registers its hooks again every time a test boots the app
    registerHooks()
    registerHooks()
    for testCase in ["PostTest", "UserTest"]:
        ParallelTesting.callSetUpProcessCallbacks()
        ParallelTesting.callSetUpTestCaseCallbacks(testCase)
        ParallelTesting.callTearDownTestCaseCallbacks(testCase)
    ParallelTesting.callTearDownProcessCallbacks()
    assert calls == [
        "setUpProcess 3", "setUpTestCase 3 PostTest", "tearDownTestCase 3 PostTest",
        "setUpTestCase 3 UserTest", "tearDownTestCase 3 UserTest", "tearDownProcess 3",
    ]


# A database per process ---------------------------------------------------------------------------


def test_each_process_migrates_and_uses_its_own_sqlite_file(project, monkeypatch):
    from venomorm import DB

    from venom.testing import DatabaseTransactions, RefreshDatabase, TestCase

    projectWithNotes(project, monkeypatch)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw1")
    seen = []
    ParallelTesting.setUpTestDatabase(lambda database, token: seen.append(("database", database, token)))
    ParallelTesting.setUpTestCase(lambda token, testCase: seen.append(("case", token, type(testCase).__name__)))

    class NotesTest(TestCase, RefreshDatabase):
        def test_notes(this):
            DB.table('notes').insert({'title': 'from process two'})
            seen.append(("file", str(DB.connection().config['database'])))

    class RolledBackTest(TestCase, DatabaseTransactions):
        def test_the_tables_are_already_there(this):
            seen.append(("count", DB.table('notes').count()))

    assert runTestCase(NotesTest).wasSuccessful()
    assert (project / "database" / "testing.sqlite_test_2").is_file()
    assert not (project / "database" / "testing.sqlite").exists()
    assert ("database", "database/testing.sqlite_test_2", "2") in seen
    assert ("case", "2", "NotesTest") in seen
    assert [entry for entry in seen if entry[0] == "file"][0][1].endswith("testing.sqlite_test_2")
    # The file is there now: it is neither migrated nor announced a second time
    assert runTestCase(RolledBackTest).wasSuccessful()
    assert ("count", 1) in seen
    assert len([entry for entry in seen if entry[0] == "database"]) == 1


def test_a_new_test_database_is_migrated_for_tests_that_do_not_refresh_it(project, monkeypatch):
    from venomorm import DB

    from venom.testing import DatabaseTransactions, TestCase

    projectWithNotes(project, monkeypatch, databaseConfig=False)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    counts = []

    class RolledBackTest(TestCase, DatabaseTransactions):
        def test_the_tables_are_there(this):
            counts.append(DB.table('notes').count())

    assert runTestCase(RolledBackTest).wasSuccessful()
    assert counts == [0]
    assert (project / "database" / "testing.sqlite_test_1").is_file()


def test_a_provider_can_seed_a_new_test_database(project, monkeypatch):
    from venomorm import DB

    from venom.testing import DatabaseTransactions, TestCase

    projectWithNotes(project, monkeypatch)
    write(project, "database/seeders/__init__.py", "")
    write(project, "database/seeders/DatabaseSeeder.py", SEEDER)
    write(project, "app/Providers/AppServiceProvider.py", PROVIDER)
    write(project, "bootstrap/providers.py", "providers = ['app.Providers.AppServiceProvider.AppServiceProvider']\n")
    for name in [module for module in sys.modules if module.startswith(("app.", "bootstrap"))]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    titles = []

    class SeededTest(TestCase, DatabaseTransactions):
        def test_first(this):
            titles.append(DB.table('notes').pluck('title').all())

        def test_second(this):
            titles.append(DB.table('notes').pluck('title').all())

    assert runTestCase(SeededTest).wasSuccessful()
    assert titles == [["seeded"], ["seeded"]]


def test_recreate_databases_starts_from_an_empty_file(project, monkeypatch):
    from venomorm import DB

    from venom.testing import DatabaseTransactions, TestCase

    projectWithNotes(project, monkeypatch)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    write(project, "database/testing.sqlite_test_1", "left over from an older run")
    monkeypatch.setenv("VENOM_PARALLEL_TESTING_RECREATE_DATABASES", "1")
    assert ParallelTesting.option("recreate_databases")
    counts = []

    class RolledBackTest(TestCase, DatabaseTransactions):
        def test_the_tables_are_there(this):
            counts.append(DB.table('notes').count())

    assert runTestCase(RolledBackTest).wasSuccessful()
    assert counts == [0]


def test_outside_a_parallel_run_the_database_keeps_its_name(project, monkeypatch):
    from venomorm import DB

    from venom.testing import RefreshDatabase, TestCase

    projectWithNotes(project, monkeypatch)
    files = []

    class NotesTest(TestCase, RefreshDatabase):
        def test_notes(this):
            files.append(str(DB.connection().config['database']))

    assert runTestCase(NotesTest).wasSuccessful()
    assert files[0].endswith("testing.sqlite")


def test_a_server_database_is_created_through_the_configured_one(project, monkeypatch):
    from venom.database import raw
    from venom.support.config import config, setConfig

    statements = []
    existing = set()

    class Server:
        def __init__(this, name, options):
            this.database = options["database"]

        def select(this, sql, bindings=()):
            statements.append((this.database, sql.split(" from ")[1].split(" ")[0], list(bindings)))
            return [{"name": bindings[0]}] if bindings[0] in existing else []

        def statement(this, sql, bindings=()):
            statements.append((this.database, sql))
            database = sql.split(" ")[-1].strip('`"')
            if sql.startswith("drop"):
                existing.discard(database)
            else:
                existing.add(database)
            return True

        def disconnect(this):
            pass

    monkeypatch.setattr(raw, "RawConnection", Server)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    app = type("App", (), {"basePath": project})()

    setConfig("database", {"default": "mysql", "connections": {"mysql": {"driver": "mysql", "database": "shop"}}})
    ParallelTesting.useTestDatabase(app)
    assert config("database.connections.mysql.database") == "shop_test_1"
    assert statements == [("shop", "information_schema.schemata", ["shop_test_1"]), ("shop", "create database `shop_test_1`")]
    assert ParallelTesting._newDatabases == ["shop_test_1"]

    # The next test in this process boots the app again: nothing more is asked of the server
    setConfig("database.connections.mysql.database", "shop")
    ParallelTesting.useTestDatabase(app)
    assert config("database.connections.mysql.database") == "shop_test_1" and len(statements) == 2

    ParallelTesting.forget()
    statements.clear()
    existing.add("blog_test_1")
    monkeypatch.setenv("VENOM_PARALLEL_TESTING_RECREATE_DATABASES", "1")
    setConfig("database", {"default": "pgsql", "connections": {"pgsql": {"driver": "pgsql", "database": "blog"}}})
    ParallelTesting.useTestDatabase(app)
    assert statements == [
        ("blog", 'drop database if exists "blog_test_1"'),
        ("blog", "pg_database", ["blog_test_1"]),
        ("blog", 'create database "blog_test_1"'),
    ]


# The command --------------------------------------------------------------------------------------


def consoleWithTheTestCommand():
    import io

    from venom_console import Application as ConsoleApplication
    from venom_console.output import Output

    from venom.console.commands.registry import FRAMEWORK_COMMANDS, frameworkCommandClasses

    assert FRAMEWORK_COMMANDS["test"] == "venom.console.commands.test:TestCommand"
    stream = io.StringIO()
    console = ConsoleApplication("Test", "0", Output(stream, stream, color=False))
    console._discovered = True
    console.add(*frameworkCommandClasses())
    return console, stream


def test_the_test_command_runs_pytest_with_what_it_was_given(project, monkeypatch):
    console, _stream = consoleWithTheTestCommand()
    runs = []

    def record(arguments, cwd=None, env=None):
        runs.append((arguments, cwd, env))
        return subprocess.CompletedProcess(arguments, 3)

    monkeypatch.setattr(subprocess, "run", record)
    assert console.run(["test"]) == 3
    assert runs[-1][0] == [sys.executable, "-m", "pytest"] and runs[-1][1] == project
    assert console.run(["test", "tests/Feature", "--filter", "validation", "--stop-on-failure", "--", "-v", "--lf"]) == 3
    assert runs[-1][0] == [sys.executable, "-m", "pytest", "tests/Feature", "-v", "--lf", "-k", "validation", "-x"]
    assert "VENOM_PARALLEL_TESTING_RECREATE_DATABASES" not in runs[-1][2]


def test_parallel_hands_the_processes_to_xdist(project, monkeypatch):
    console, stream = consoleWithTheTestCommand()
    runs = []
    monkeypatch.setattr(subprocess, "run", lambda arguments, cwd=None, env=None: (
        runs.append((arguments, env)), subprocess.CompletedProcess(arguments, 0))[1])
    realFindSpec = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *rest: object() if name == "xdist" else realFindSpec(name, *rest))

    assert console.run(["test", "--parallel"]) == 0
    assert runs[-1][0][-2:] == ["-n", "auto"]
    assert console.run(["test", "-p", "--processes=4", "--recreate-databases"]) == 0
    assert runs[-1][0][-2:] == ["-n", "4"]
    assert runs[-1][1]["VENOM_PARALLEL_TESTING_RECREATE_DATABASES"] == "1"
    assert console.run(["test", "--parallel", "--processes=many"]) == 1
    assert "--processes takes a number above zero" in stream.getvalue()


def test_parallel_without_xdist_names_the_install_command(project, monkeypatch):
    console, stream = consoleWithTheTestCommand()
    realFindSpec = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *rest: None if name == "xdist" else realFindSpec(name, *rest))
    monkeypatch.setattr(subprocess, "run", lambda *arguments, **options: pytest.fail("pytest must not start"))
    assert console.run(["test", "--parallel"]) == 1
    assert "pip install pytest-xdist" in stream.getvalue()
    assert 'pip install "venom-framework[parallel]"' in stream.getvalue()


APP_TESTS = """
from venomorm import DB

from venom.testing import ParallelTesting, RefreshDatabase, TestCase


class {name}(TestCase, RefreshDatabase):
    def test_this_process_has_its_own_database(this):
        token = ParallelTesting.token()
        assert token in ('1', '2')
        assert str(DB.connection().config['database']).endswith(f'testing.sqlite_test_{{token}}')

    def test_first_note(this):
        DB.table('notes').insert({{'title': 'one'}})
        assert DB.table('notes').count() == 1

    def test_second_note(this):
        DB.table('notes').insert({{'title': 'two'}})
        assert DB.table('notes').count() == 1
"""

APP_CONFTEST = """
from pathlib import Path

from venom.testing import ParallelTesting

ParallelTesting.setUpProcess(lambda token: Path(f'started_{token}.txt').write_text('started'))
ParallelTesting.tearDownProcess(lambda token: Path(f'stopped_{token}.txt').write_text('stopped'))
"""


@pytest.mark.skipif(importlib.util.find_spec("xdist") is None, reason="pytest-xdist is not installed")
def test_a_real_parallel_run_gives_each_process_its_own_database(project, monkeypatch):
    console, _stream = consoleWithTheTestCommand()
    projectWithNotes(project, monkeypatch)
    write(project, "conftest.py", APP_CONFTEST)
    for name in ["NotesTest", "PostsTest", "UsersTest", "TagsTest"]:
        write(project, f"tests/{name}.py", APP_TESTS.format(name=name))
    write(project, "pyproject.toml", "[tool.pytest.ini_options]\npython_files = [\"*Test.py\"]\n")

    assert console.run(["test", "--parallel", "--processes=2", "--", "-q", "-p", "no:cacheprovider"]) == 0
    assert not (project / "database" / "testing.sqlite").exists()
    databases = sorted(file.name for file in (project / "database").glob("testing.sqlite_test_*"))
    assert databases and set(databases) <= {"testing.sqlite_test_1", "testing.sqlite_test_2"}
    started = sorted(file.name for file in project.glob("started_*.txt"))
    assert started == [name.replace("testing.sqlite_test_", "started_") + ".txt" for name in databases]
    assert sorted(file.name for file in project.glob("stopped_*.txt")) == [name.replace("started", "stopped") for name in started]
