"""Raw SQL on the app's database, with or without an ORM: Laravel's DB::select and friends.

    from venom import DB

    users = DB.select('select * from users where active = ?', [1])   # a list of dicts
    user = DB.selectOne('select * from users where id = ?', [7])     # one dict, or None
    count = DB.scalar('select count(*) from users')
    DB.insert('insert into users (name, email) values (?, ?)', ['Ada', 'ada@example.com'])
    newId = DB.insertGetId('insert into posts (title) values (?)', ['Hello'])
    changed = DB.update('update users set active = ? where id = ?', [0, 7])
    removed = DB.delete('delete from sessions where last_activity < ?', [cutoff])
    DB.statement('create index users_email on users (email)')
    DB.unprepared('create table notes (id integer primary key, body text)')

    with DB.transaction():
        ...
    DB.connection('mysql').select('select 1')

The connections come from config/database.py. `?` is the placeholder on every driver. SQLite
needs nothing installed; MySQL and MariaDB need PyMySQL, PostgreSQL needs psycopg.

When an ORM is installed and registered (VenomORM registers itself), DB hands every call to the
ORM's own connection instead, so raw SQL and models share one connection and one transaction,
and the ORM's extras (DB.table('users')..., the query log) work through the same facade.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Iterator

from venom.database import Database, NoDatabaseConfigured
from venom.support.awaitable import awaitable, syncCode


class QueryException(RuntimeError):
    """A raw query failed. Carries the SQL and bindings, as Laravel's QueryException does."""

    def __init__(this, message: str, sql: str, bindings: list | tuple = ()) -> None:
        super().__init__(f"{message} (SQL: {sql})")
        this.sql = sql
        this.bindings = list(bindings)


DRIVERS = ("sqlite", "mysql", "mariadb", "pgsql", "postgres", "postgresql")


def _formatPlaceholders(sql: str) -> str:
    """`?` becomes `%s` for PyMySQL and psycopg, and a literal `%` doubles. Quoted text is left alone."""
    pieces: list[str] = []
    quote: str | None = None
    for character in sql:
        if quote is not None:
            pieces.append("%%" if character == "%" else character)
            if character == quote:
                quote = None
        elif character in ("'", '"', "`"):
            quote = character
            pieces.append(character)
        elif character == "?":
            pieces.append("%s")
        elif character == "%":
            pieces.append("%%")
        else:
            pieces.append(character)
    return "".join(pieces)


class RawConnection:
    """One database connection over the DB-API driver for its database."""

    def __init__(this, name: str, config: dict[str, Any]) -> None:
        this.name = name
        this.config = dict(config)
        this.driver = str(this.config.get("driver", "sqlite")).lower()
        if this.driver not in DRIVERS:
            raise NoDatabaseConfigured(
                f"The database connection [{name}] uses the driver [{this.driver}]. "
                f"Use one of: sqlite, mysql, mariadb, pgsql.")
        this._raw: Any = None
        this._depth = 0
        this._lock = threading.RLock()

    def raw(this) -> Any:
        """The DB-API connection, opened on first use."""
        if this._raw is None:
            this._raw = this._open()
        return this._raw

    def _open(this) -> Any:
        if this.driver == "sqlite":
            import sqlite3

            database = str(this.config.get("database", ":memory:"))
            if database != ":memory:":
                Path(database).parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(database, check_same_thread=False, isolation_level=None)
            connection.row_factory = sqlite3.Row
            if this.config.get("foreign_key_constraints", True):
                connection.execute("PRAGMA foreign_keys = ON")
            return connection
        if this.driver in ("mysql", "mariadb"):
            try:
                import pymysql
                import pymysql.cursors
            except ImportError as missing:
                raise ImportError("MySQL and MariaDB need the PyMySQL driver: pip install pymysql") from missing
            return pymysql.connect(
                host=this.config.get("host", "127.0.0.1"), port=int(this.config.get("port", 3306)),
                user=this.config.get("username", "root"), password=this.config.get("password", ""),
                database=this.config.get("database"), charset=this.config.get("charset", "utf8mb4"),
                cursorclass=pymysql.cursors.DictCursor, autocommit=True)
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as missing:
            raise ImportError("PostgreSQL needs the psycopg driver: pip install \"psycopg[binary]\"") from missing
        return psycopg.connect(
            host=this.config.get("host", "127.0.0.1"), port=int(this.config.get("port", 5432)),
            user=this.config.get("username", "postgres"), password=this.config.get("password", ""),
            dbname=this.config.get("database"), autocommit=True, row_factory=dict_row)

    def disconnect(this) -> None:
        if this._raw is not None:
            this._raw.close()
            this._raw = None

    # Queries ------------------------------------------------------------------------------------

    def _run(this, sql: str, bindings: list | tuple, read: Callable[[Any], Any]) -> Any:
        statement = sql if this.driver == "sqlite" else _formatPlaceholders(sql)
        with this._lock:
            connection = this.raw()
            try:
                cursor = connection.cursor()
                cursor.execute(statement, list(bindings))
                return read(cursor)
            except Exception as error:
                raise QueryException(str(error), sql, bindings) from error

    def select(this, sql: str, bindings: list | tuple = ()) -> list[dict[str, Any]]:
        return this._run(sql, bindings, lambda cursor: [dict(row) for row in cursor.fetchall()])

    def selectOne(this, sql: str, bindings: list | tuple = ()) -> dict[str, Any] | None:
        row = this._run(sql, bindings, lambda cursor: cursor.fetchone())
        return dict(row) if row is not None else None

    def scalar(this, sql: str, bindings: list | tuple = ()) -> Any:
        row = this.selectOne(sql, bindings)
        return next(iter(row.values())) if row else None

    def insert(this, sql: str, bindings: list | tuple = ()) -> bool:
        this._run(sql, bindings, lambda cursor: None)
        return True

    def insertGetId(this, sql: str, bindings: list | tuple = (), sequence: str | None = None) -> Any:
        """The new row's id. PostgreSQL needs `returning id` on the insert, as in Laravel."""
        if this.driver in ("pgsql", "postgres", "postgresql"):
            if "returning" not in sql.lower():
                sql = f"{sql} returning {sequence or 'id'}"
            return this._run(sql, bindings, lambda cursor: next(iter(cursor.fetchone().values())))
        return this._run(sql, bindings, lambda cursor: cursor.lastrowid)

    def update(this, sql: str, bindings: list | tuple = ()) -> int:
        return this._run(sql, bindings, lambda cursor: cursor.rowcount)

    def delete(this, sql: str, bindings: list | tuple = ()) -> int:
        return this._run(sql, bindings, lambda cursor: cursor.rowcount)

    def statement(this, sql: str, bindings: list | tuple = ()) -> bool:
        this._run(sql, bindings, lambda cursor: None)
        return True

    def affectingStatement(this, sql: str, bindings: list | tuple = ()) -> int:
        return this._run(sql, bindings, lambda cursor: cursor.rowcount)

    def unprepared(this, sql: str) -> bool:
        """SQL with no bindings, run as written; on SQLite several statements may follow each other."""
        with this._lock:
            try:
                if this.driver == "sqlite":
                    this.raw().executescript(sql)
                else:
                    this.raw().cursor().execute(sql)
            except Exception as error:
                raise QueryException(str(error), sql) from error
        return True

    # Transactions -------------------------------------------------------------------------------

    def beginTransaction(this) -> None:
        with this._lock:
            command = "BEGIN" if this._depth == 0 else f"SAVEPOINT trans{this._depth + 1}"
            this.raw().cursor().execute(command)
            this._depth += 1

    def commit(this) -> None:
        with this._lock:
            if this._depth == 1:
                this.raw().cursor().execute("COMMIT")
            elif this._depth > 1:
                this.raw().cursor().execute(f"RELEASE SAVEPOINT trans{this._depth}")
            this._depth = max(0, this._depth - 1)

    def rollBack(this) -> None:
        with this._lock:
            if this._depth == 1:
                this.raw().cursor().execute("ROLLBACK")
            elif this._depth > 1:
                this.raw().cursor().execute(f"ROLLBACK TO SAVEPOINT trans{this._depth}")
            this._depth = max(0, this._depth - 1)

    def transactionLevel(this) -> int:
        return this._depth

    def transaction(this, callback: Callable[..., Any] | None = None) -> Any:
        """`with DB.transaction():` or `DB.transaction(lambda: ...)`, which returns the callback's result."""
        if callback is None:
            return this._transaction()
        with this._transaction():
            return callback()

    @contextmanager
    def _transaction(this) -> Iterator["RawConnection"]:
        this.beginTransaction()
        try:
            yield this
        except BaseException:
            this.rollBack()
            raise
        this.commit()

    def table(this, name: str) -> Any:
        raise NoDatabaseConfigured(
            f"DB.table('{name}') needs a query builder, which comes with an ORM. Without one, write the "
            f"SQL: DB.select('select * from {name} where ...', [...]). With VenomORM: pip install venom-orm")


class RawDatabaseManager:
    """The connections config/database.py describes, opened on first use."""

    def __init__(this) -> None:
        this._settings: dict[str, Any] = {}
        this._connections: dict[str, RawConnection] = {}

    def configure(this, settings: dict[str, Any] | None, basePath: Path | None = None) -> None:
        this.purge()
        settings = dict(settings or {})
        connections = {}
        for name, options in (settings.get("connections") or {}).items():
            options = dict(options)
            if options.get("driver") == "sqlite" and basePath is not None:
                database = str(options.get("database", "database/database.sqlite"))
                if database != ":memory:" and not Path(database).is_absolute():
                    options["database"] = str(Path(basePath) / database)
            connections[name] = options
        settings["connections"] = connections
        this._settings = settings

    def connection(this, name: str | None = None) -> RawConnection:
        name = name or this._settings.get("default")
        if not name or name not in this._settings.get("connections", {}):
            known = ", ".join(this._settings.get("connections", {})) or "none"
            raise NoDatabaseConfigured(
                f"No database connection named [{name}] in config/database.py (connections: {known}).")
        if name not in this._connections:
            this._connections[name] = RawConnection(name, this._settings["connections"][name])
        return this._connections[name]

    def purge(this) -> None:
        for connection in this._connections.values():
            connection.disconnect()
        this._connections = {}


manager = RawDatabaseManager()


@awaitable
class DB:
    """The DB facade. Raw SQL on the built-in connections, or on the ORM's when one is registered."""

    @staticmethod
    def connection(name: str | None = None) -> Any:
        if Database.hasConnections():
            return Database.connection(name)
        return manager.connection(name)

    @staticmethod
    def select(sql: str, bindings: list | tuple = ()) -> list[dict[str, Any]]:
        return DB.connection().select(sql, bindings)

    @staticmethod
    def selectOne(sql: str, bindings: list | tuple = ()) -> dict[str, Any] | None:
        return DB.connection().selectOne(sql, bindings)

    @staticmethod
    def cursor(sql: str, bindings: list | tuple = ()) -> Iterator[dict[str, Any]]:
        """`for row in DB.cursor(sql):` one row at a time (`async for` in async code). The ORM's
        connections stream the rows; the built-in ones read them all first."""
        connection = DB.connection()
        streams = getattr(connection, "cursor", None) if Database.hasConnections() else None
        return iter(streams(sql, bindings)) if streams is not None else iter(connection.select(sql, bindings))

    @staticmethod
    def scalar(sql: str, bindings: list | tuple = ()) -> Any:
        return DB.connection().scalar(sql, bindings)

    @staticmethod
    def insert(sql: str, bindings: list | tuple = ()) -> bool:
        return DB.connection().insert(sql, bindings)

    @staticmethod
    def insertGetId(sql: str, bindings: list | tuple = (), sequence: str | None = None) -> Any:
        return DB.connection().insertGetId(sql, bindings, sequence)

    @staticmethod
    def update(sql: str, bindings: list | tuple = ()) -> int:
        return DB.connection().update(sql, bindings)

    @staticmethod
    def delete(sql: str, bindings: list | tuple = ()) -> int:
        return DB.connection().delete(sql, bindings)

    @staticmethod
    def statement(sql: str, bindings: list | tuple = ()) -> bool:
        return DB.connection().statement(sql, bindings)

    @staticmethod
    def affectingStatement(sql: str, bindings: list | tuple = ()) -> int:
        return DB.connection().affectingStatement(sql, bindings)

    @staticmethod
    def unprepared(sql: str) -> bool:
        return DB.connection().unprepared(sql)

    @staticmethod
    def transaction(callback: Callable[..., Any] | None = None, attempts: int = 1) -> Any:
        if attempts != 1:
            return DB.connection().transaction(callback, attempts)
        return DB.connection().transaction(callback)

    @staticmethod
    def beginTransaction() -> None:
        return DB.connection().beginTransaction()

    @staticmethod
    def commit() -> None:
        return DB.connection().commit()

    @staticmethod
    def rollBack() -> None:
        return DB.connection().rollBack()

    @staticmethod
    def transactionLevel() -> int:
        return DB.connection().transactionLevel()

    @staticmethod
    def table(name: str, alias: str | None = None) -> Any:
        if alias is not None:
            return DB.connection().table(name, alias)
        return DB.connection().table(name)


    # Async: the same calls, awaited. With VenomORM they run on its async drivers; on the
    # built-in connections they run on a worker thread, so the event loop never waits for them.

    @staticmethod
    def _selectAsync(sql: str, bindings: list | tuple = ()) -> Awaitable[list[dict[str, Any]]]:
        return DB._awaitOn("select", sql, bindings)

    @staticmethod
    def _selectOneAsync(sql: str, bindings: list | tuple = ()) -> Awaitable[dict[str, Any] | None]:
        return DB._awaitOn("selectOne", sql, bindings)

    @staticmethod
    def _scalarAsync(sql: str, bindings: list | tuple = ()) -> Awaitable[Any]:
        return DB._awaitOn("scalar", sql, bindings)

    @staticmethod
    def _insertAsync(sql: str, bindings: list | tuple = ()) -> Awaitable[bool]:
        return DB._awaitOn("insert", sql, bindings)

    @staticmethod
    def _insertGetIdAsync(sql: str, bindings: list | tuple = (), sequence: str | None = None) -> Awaitable[Any]:
        return DB._awaitOn("insertGetId", sql, bindings, sequence)

    @staticmethod
    def _updateAsync(sql: str, bindings: list | tuple = ()) -> Awaitable[int]:
        return DB._awaitOn("update", sql, bindings)

    @staticmethod
    def _deleteAsync(sql: str, bindings: list | tuple = ()) -> Awaitable[int]:
        return DB._awaitOn("delete", sql, bindings)

    @staticmethod
    def _statementAsync(sql: str, bindings: list | tuple = ()) -> Awaitable[bool]:
        return DB._awaitOn("statement", sql, bindings)

    @staticmethod
    def _affectingStatementAsync(sql: str, bindings: list | tuple = ()) -> Awaitable[int]:
        return DB._awaitOn("affectingStatement", sql, bindings)

    @staticmethod
    def _unpreparedAsync(sql: str) -> Awaitable[bool]:
        return DB._awaitOn("unprepared", sql)

    @staticmethod
    def _cursorAsync(sql: str, bindings: list | tuple = ()) -> AsyncIterator[dict[str, Any]]:
        """`async for row in DB.cursor(sql):` one row at a time. Needs VenomORM."""
        return DB._ormConnection("DB.cursor")._cursorAsync(sql, bindings)

    @staticmethod
    def _transactionAsync(callback: Callable[..., Any] | None = None, attempts: int = 1) -> Any:
        """`await DB.transaction(callback)` or `async with DB.transaction():`. Needs VenomORM:
        a transaction has to stay on one connection, and the built-in ones belong to a thread."""
        return DB._ormConnection("DB.transaction")._transactionAsync(callback, attempts)

    @staticmethod
    def _beginTransactionAsync() -> Awaitable[None]:
        return DB._ormConnection("DB.beginTransaction")._beginTransactionAsync()

    @staticmethod
    def _commitAsync() -> Awaitable[None]:
        return DB._ormConnection("DB.commit")._commitAsync()

    @staticmethod
    def _rollBackAsync() -> Awaitable[None]:
        return DB._ormConnection("DB.rollBack")._rollBackAsync()

    @staticmethod
    def _transactionLevelAsync() -> int:
        """How deep the current async transaction is (sync transactions are counted apart)."""
        return DB._ormConnection("DB.transactionLevel")._transactionLevelAsync()

    @staticmethod
    async def _disconnectAsync(name: str | None = None) -> None:
        """Close the async connections (every one, or the named one); the next query opens them again."""
        if Database.hasConnections():
            await DB._ormManager("DB.disconnect")._disconnectAsync(name)
        else:
            with syncCode():  # the store answers in place
                DB.disconnect(name)

    @staticmethod
    def _awaitOn(method: str, *arguments: Any) -> Awaitable[Any]:
        """The connection's own async method when it has one, otherwise its sync one on a worker thread."""
        connection = DB.connection()
        asyncMethod = getattr(connection, "_" + method + "Async", None)
        if asyncMethod is not None:
            return asyncMethod(*arguments)
        from venom.support.asynchronous import runSync

        return runSync(getattr(connection, method), *arguments)

    @staticmethod
    def _ormConnection(feature: str) -> Any:
        if not Database.hasConnections():
            raise RuntimeError(f"{feature} needs VenomORM: pip install \"venom-framework[venomorm]\", then venom install:async.")
        return DB.connection()

    # Connection lifecycle and query events, answered by the ORM's connections when it is registered

    @staticmethod
    def listen(callback: Callable[[Any], Any]) -> None:
        """Call callback(query) after every query: DB.listen(lambda query: log(query.sql, query.time))."""
        DB._ormManager("DB.listen").listen(callback)

    @staticmethod
    def afterCommit(callback: Callable[[], Any]) -> None:
        """Run callback once the current transaction commits, or now when there is none."""
        if Database.hasConnections():
            DB._ormManager("DB.afterCommit").afterCommit(callback)
        elif DB.transactionLevel() == 0:
            callback()
        else:
            raise RuntimeError("DB.afterCommit inside a transaction needs VenomORM: pip install \"venom-framework[venomorm]\".")

    @staticmethod
    def disconnect(name: str | None = None) -> None:
        """Close this thread's connection; the next query opens it again."""
        if Database.hasConnections():
            DB._ormManager("DB.disconnect").disconnect(name)
        else:
            manager.connection(name).disconnect()

    @staticmethod
    def reconnect(name: str | None = None) -> Any:
        DB.disconnect(name)
        return DB.connection(name)

    @staticmethod
    def _ormManager(feature: str) -> Any:
        try:
            from venomorm import DB as ormDatabase
        except ImportError as error:
            raise RuntimeError(f"{feature} needs VenomORM: pip install \"venom-framework[venomorm]\".") from error
        return ormDatabase


def configureRawDatabase(settings: dict[str, Any] | None, basePath: Path | None) -> None:
    """Called at boot with config/database.py; connections open on first use."""
    if not isinstance(settings, dict) or not settings.get("connections"):
        from venom.support.env import env

        settings = {"default": "sqlite", "connections": {"sqlite": {
            "driver": "sqlite", "database": env("DB_DATABASE", "database/database.sqlite")}}}
    manager.configure(settings, basePath)


__all__ = ["DB", "QueryException", "RawConnection", "RawDatabaseManager", "configureRawDatabase", "manager"]
