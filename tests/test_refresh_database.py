"""RefreshDatabase: each test gets a freshly migrated in-memory database, seeded when asked."""

import sys
import unittest


MIGRATION = """
from venomorm import Migration
from venomorm.schema import id, string, timestamps


class CreateNotesTable(Migration):
    create = 'notes'
    columns = [id(), string('title'), timestamps()]
"""

SEEDER = """
from venomorm import DB, Seeder


class DatabaseSeeder(Seeder):
    def run(this):
        DB.table('notes').insert({'title': 'seeded'})
"""


def write(project, relativePath, content):
    path = project / relativePath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_refresh_database_migrates_and_seeds_an_in_memory_database(project, monkeypatch):
    from venomorm import DB
    from venom.testing import RefreshDatabase, TestCase

    write(project, "database/migrations/2026_01_01_000000_create_notes_table.py", MIGRATION)
    write(project, "database/__init__.py", "")
    write(project, "database/seeders/__init__.py", "")
    write(project, "database/seeders/DatabaseSeeder.py", SEEDER)
    monkeypatch.chdir(project)
    monkeypatch.syspath_prepend(str(project))
    monkeypatch.delenv("DB_CONNECTION", raising=False)
    monkeypatch.delenv("DB_DATABASE", raising=False)
    for name in [module for module in sys.modules if module == "database" or module.startswith("database.")]:
        monkeypatch.delitem(sys.modules, name)
    counts = []

    class NotesTest(TestCase, RefreshDatabase):
        seed = True

        def test_first(this):
            DB.table('notes').insert({'title': 'written by the first test'})
            counts.append(DB.table('notes').count())

        def test_second(this):
            counts.append(DB.table('notes').count())

    result = unittest.TextTestRunner(stream=open("nul" if sys.platform == "win32" else "/dev/null", "w")).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(NotesTest))
    assert result.wasSuccessful(), result.errors + result.failures
    # Each test starts from the seeded state; the first test's insert never leaks into the second
    assert counts == [2, 1]
    assert not (project / "database" / "database.sqlite").exists()


BOOTSTRAP = """
from pathlib import Path

from venom import Application

app = Application(Path(__file__).resolve().parent.parent)
"""


def test_a_plain_test_before_refresh_database_never_touches_the_real_database(project, monkeypatch):
    import sqlite3

    from venomorm import DB
    from venom.testing import RefreshDatabase, TestCase

    write(project, "database/migrations/2026_01_01_000000_create_notes_table.py", MIGRATION)
    write(project, "bootstrap/__init__.py", "")
    write(project, "bootstrap/app.py", BOOTSTRAP)
    real = project / "database" / "database.sqlite"
    connection = sqlite3.connect(real)
    connection.execute("create table notes (id integer primary key, title text, created_at text, updated_at text)")
    connection.execute("insert into notes (title) values ('keep me')")
    connection.commit()
    connection.close()
    monkeypatch.chdir(project)
    monkeypatch.syspath_prepend(str(project))
    # Under pytest-xdist each worker reads a database of its own (ParallelTesting), never the real file
    # this test is about, so it runs as a plain, single process run would
    for name in ("DB_CONNECTION", "DB_DATABASE", "TEST_TOKEN", "PYTEST_XDIST_WORKER"):
        monkeypatch.delenv(name, raising=False)
    for name in [module for module in sys.modules if module.split(".")[0] == "bootstrap"]:
        monkeypatch.delitem(sys.modules, name)

    class A_PlainTest(TestCase):
        def test_reads(this):
            this.assertEqual(DB.table("notes").count(), 1)

    class B_FreshTest(TestCase, RefreshDatabase):
        def test_starts_empty(this):
            this.assertEqual(DB.table("notes").count(), 0)

    suite = unittest.TestSuite()
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(A_PlainTest))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(B_FreshTest))
    result = unittest.TextTestRunner(stream=open("nul" if sys.platform == "win32" else "/dev/null", "w")).run(suite)
    assert result.wasSuccessful(), result.errors + result.failures
    connection = sqlite3.connect(real)
    assert connection.execute("select title from notes").fetchall() == [("keep me",)]
    connection.close()
