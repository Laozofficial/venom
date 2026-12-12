"""Tests in several processes, as Laravel's ParallelTesting facade:

    venom test --parallel --processes=4

Each process has a token ('1', '2', ...) and its own test database, named after the configured one
with `_test_<token>` added, so two processes never write to the same tables. A service provider
may hook into the life of a process and of each test:

    ParallelTesting.setUpProcess(lambda token: ...)
    ParallelTesting.setUpTestCase(lambda token, testCase: ...)
    ParallelTesting.setUpTestDatabase(lambda database, token: Artisan.call('db:seed'))
    ParallelTesting.tearDownTestCase(lambda token, testCase: ...)
    ParallelTesting.tearDownProcess(lambda token: ...)

The processes are pytest-xdist workers. Outside a parallel run token() is None and no hook runs.
"""

from __future__ import annotations

import atexit
import os
from pathlib import Path
from typing import Any, Callable

SERVER_DRIVERS = ("mysql", "mariadb", "pgsql", "postgres", "postgresql")


class ParallelTesting:
    _tokenResolver: Callable[[], Any] | None = None
    _hooks: dict[str, list[Callable[..., Any]]] = {}
    _processIsSetUp = False
    # Test databases this process has already made sure of, and those it found missing and created
    _checkedDatabases: set[str] = set()
    _newDatabases: list[str] = []

    # The process -----------------------------------------------------------------------------------

    @classmethod
    def token(cls) -> str | None:
        """This process's number among the test processes, as a string. None when the tests are
        not running in parallel."""
        if cls._tokenResolver is not None:
            resolved = cls._tokenResolver()
            return None if resolved in (None, False, "") else str(resolved)
        token = os.environ.get("TEST_TOKEN")
        if token:
            return token
        worker = os.environ.get("PYTEST_XDIST_WORKER", "")
        number = worker[2:] if worker.startswith("gw") else ""
        return str(int(number) + 1) if number.isdigit() else None

    @classmethod
    def resolveTokenUsing(cls, resolver: Callable[[], Any] | None) -> None:
        cls._tokenResolver = resolver

    @classmethod
    def inParallel(cls) -> bool:
        return cls.token() is not None

    @classmethod
    def option(cls, name: str) -> bool:
        """An option `venom test` was given: ParallelTesting.option('recreate_databases')."""
        return os.environ.get(f"VENOM_PARALLEL_TESTING_{name.upper()}", "") in ("1", "true")

    # Hooks -----------------------------------------------------------------------------------------

    @classmethod
    def setUpProcess(cls, callback: Callable[[str], Any]) -> None:
        cls._hook("setUpProcess", callback)

    @classmethod
    def setUpTestCase(cls, callback: Callable[[str, Any], Any]) -> None:
        cls._hook("setUpTestCase", callback)

    @classmethod
    def setUpTestDatabase(cls, callback: Callable[[str, str], Any]) -> None:
        cls._hook("setUpTestDatabase", callback)

    @classmethod
    def tearDownTestCase(cls, callback: Callable[[str, Any], Any]) -> None:
        cls._hook("tearDownTestCase", callback)

    @classmethod
    def tearDownProcess(cls, callback: Callable[[str], Any]) -> None:
        cls._hook("tearDownProcess", callback)

    @classmethod
    def _hook(cls, moment: str, callback: Callable[..., Any]) -> None:
        """Every test boots the app, and its providers, again. A hook written in the same place
        replaces the one from the boot before, so it runs once."""
        registered = cls._hooks.setdefault(moment, [])
        written = getattr(callback, "__code__", callback)
        for position, earlier in enumerate(registered):
            if getattr(earlier, "__code__", earlier) == written:
                registered[position] = callback
                return
        registered.append(callback)

    @classmethod
    def _call(cls, moment: str, *arguments: Any) -> None:
        if not cls.inParallel():
            return
        for callback in list(cls._hooks.get(moment, [])):
            callback(*arguments)

    @classmethod
    def callSetUpProcessCallbacks(cls) -> None:
        """Once in each process, before its first test."""
        if cls._processIsSetUp or not cls.inParallel():
            return
        cls._processIsSetUp = True
        atexit.register(cls.callTearDownProcessCallbacks)
        cls._call("setUpProcess", cls.token())

    @classmethod
    def callSetUpTestCaseCallbacks(cls, testCase: Any) -> None:
        cls._call("setUpTestCase", cls.token(), testCase)

    @classmethod
    def callSetUpTestDatabaseCallbacks(cls, database: str) -> None:
        cls._call("setUpTestDatabase", database, cls.token())

    @classmethod
    def callTearDownTestCaseCallbacks(cls, testCase: Any) -> None:
        cls._call("tearDownTestCase", cls.token(), testCase)

    @classmethod
    def callTearDownProcessCallbacks(cls) -> None:
        cls._call("tearDownProcess", cls.token())

    @classmethod
    def forget(cls) -> None:
        """Drop every hook and everything remembered about this process."""
        cls._tokenResolver = None
        cls._hooks = {}
        cls._processIsSetUp = False
        cls._checkedDatabases = set()
        cls._newDatabases = []

    # The test database -------------------------------------------------------------------------------

    @classmethod
    def testDatabase(cls, database: str, token: str | None = None) -> str:
        """The name this process uses for a database. An in-memory database is already private."""
        token = token or cls.token()
        if token is None or not database or ":memory:" in database or "mode=memory" in database:
            return database
        return f"{database}_test_{token}"

    @classmethod
    def useTestDatabase(cls, app: Any) -> None:
        """Point the default connection at this process's database, creating it when it is missing.
        Called while the app boots: after the config is read, before anything connects."""
        from venom.support.config import config, setConfig

        token = cls.token()
        if token is None:
            return
        if not config("database.connections"):
            # No config/database.py: the app is on SQLite, steered by DB_DATABASE
            from venom.support.env import env

            setConfig("database", {"default": "sqlite", "connections": {"sqlite": {
                "driver": "sqlite", "database": env("DB_DATABASE", "database/database.sqlite")}}})
        connectionName = config("database.default")
        options = config(f"database.connections.{connectionName}")
        if not isinstance(options, dict):
            return
        configured = dict(options)
        database = str(configured.get("database") or "")
        testDatabase = cls.testDatabase(database, token)
        if testDatabase == database:
            return
        setConfig(f"database.connections.{connectionName}.database", testDatabase)
        if testDatabase in cls._checkedDatabases:
            return
        cls._checkedDatabases.add(testDatabase)
        if _prepareDatabase(configured, testDatabase, Path(app.basePath), cls.option("recreate_databases")):
            cls._newDatabases.append(testDatabase)

    @classmethod
    def setUpNewTestDatabases(cls, app: Any) -> None:
        """A database this process just created is empty: migrate it, then run the setUpTestDatabase
        hooks. Called once the app has booted."""
        from venom.database import Database, NoDatabaseConfigured

        while cls._newDatabases:
            database = cls._newDatabases.pop(0)
            try:
                Database.refresher().refresh(app, False)
            except NoDatabaseConfigured:
                pass
            cls.callSetUpTestDatabaseCallbacks(database)


def _prepareDatabase(options: dict[str, Any], testDatabase: str, basePath: Path, recreate: bool) -> bool:
    """Make sure the test database is there. True when it was created now, so it has no tables."""
    driver = str(options.get("driver", "sqlite")).lower()
    if driver == "sqlite":
        file = Path(testDatabase) if Path(testDatabase).is_absolute() else basePath / testDatabase
        if recreate and file.exists():
            file.unlink()
        # SQLite creates the file when it first connects
        return not file.exists()
    if driver not in SERVER_DRIVERS:
        return False
    from venom.database.raw import RawConnection

    # Through the configured database, which exists: a server will not connect to one that does not
    server = RawConnection("parallel-testing", options)
    quoted = f"`{testDatabase}`" if driver in ("mysql", "mariadb") else f'"{testDatabase}"'
    try:
        if recreate:
            server.statement(f"drop database if exists {quoted}")
        if driver in ("mysql", "mariadb"):
            exists = server.select("select schema_name from information_schema.schemata where schema_name = ?",
                                   [testDatabase])
        else:
            exists = server.select("select datname from pg_database where datname = ?", [testDatabase])
        if exists:
            return False
        server.statement(f"create database {quoted}")
        return True
    finally:
        server.disconnect()


__all__ = ["ParallelTesting"]
