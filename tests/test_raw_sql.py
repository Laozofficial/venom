"""Raw SQL through `from venom import DB`, with no ORM installed or on top of VenomORM."""

import subprocess
import sys
import textwrap

import pytest

from tests.test_orm_agnostic import BLOCK_VENOMORM, write


def test_raw_sql_runs_on_the_configured_database_without_an_orm(project):
    write(project, "bootstrap/providers.py", "dontDiscover = ['venomorm']\nproviders = []\n")
    write(project, "config/database.py", """
        config = {'default': 'sqlite', 'connections': {'sqlite': {'driver': 'sqlite', 'database': 'database/app.sqlite'}}}
    """)
    write(project, "routes/web.py", """
        from venom import DB, Route

        Route.get('/notes', lambda: {'notes': DB.select('select body from notes order by id')})
    """)
    script = BLOCK_VENOMORM + textwrap.dedent(f"""
        from pathlib import Path

        import pytest
        from starlette.testclient import TestClient

        from venom import DB
        from venom.database import NoDatabaseConfigured
        from venom.support.project import projectApplication

        root = Path({str(project)!r})
        app = projectApplication(root, fresh=True).boot()
        DB.unprepared('create table notes (id integer primary key autoincrement, body text not null)')
        assert DB.insert('insert into notes (body) values (?)', ['first']) is True
        newId = DB.insertGetId('insert into notes (body) values (?)', ['second'])
        assert newId == 2
        assert DB.select('select body from notes where id = ?', [1]) == [{{'body': 'first'}}]
        assert DB.selectOne('select body from notes where id = ?', [99]) is None
        assert DB.scalar('select count(*) from notes') == 2
        assert DB.update('update notes set body = ? where id = ?', ['changed', 1]) == 1

        with pytest.raises(RuntimeError):
            with DB.transaction():
                DB.insert('insert into notes (body) values (?)', ['rolled back'])
                raise RuntimeError('undo')
        assert DB.scalar('select count(*) from notes') == 2
        assert DB.transaction(lambda: DB.delete('delete from notes where id = ?', [2])) == 1

        with pytest.raises(NoDatabaseConfigured, match='needs a query builder'):
            DB.table('notes')

        response = TestClient(app.asgi()).get('/notes')
        assert response.json() == {{'notes': [{{'body': 'changed'}}]}}, response.text
        assert (root / 'database' / 'app.sqlite').is_file()
        assert not any(name == 'venomorm' or name.startswith('venomorm.') for name in sys.modules)
        print('raw sql ok')
    """)
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, cwd=str(project))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "raw sql ok" in result.stdout


def test_a_failing_query_says_which_sql_failed(project):
    from venom import DB
    from venom.database.raw import QueryException
    from venom.support.project import projectApplication

    write(project, "bootstrap/providers.py", "dontDiscover = ['*']\nproviders = []\n")
    write(project, "config/database.py",
          "config = {'default': 'sqlite', 'connections': {'sqlite': {'driver': 'sqlite', 'database': ':memory:'}}}\n")
    projectApplication(project, fresh=True).boot()
    with pytest.raises(QueryException) as failure:
        DB.select("select * from missing_table where id = ?", [1])
    assert failure.value.sql == "select * from missing_table where id = ?" and failure.value.bindings == [1]


def test_with_venomorm_db_uses_the_orms_own_connection(project):
    import venomorm

    from venom import DB
    from venom.support.project import projectApplication

    write(project, "config/database.py",
          "config = {'default': 'sqlite', 'connections': {'sqlite': {'driver': 'sqlite', 'database': ':memory:'}}}\n")
    projectApplication(project, fresh=True).boot()
    assert DB.connection() is venomorm.DB.connection()
    DB.statement("create table tags (id integer primary key, name text)")
    DB.insert("insert into tags (name) values (?)", ["python"])
    assert DB.table("tags").where("name", "python").count() == 1


def test_question_marks_become_driver_placeholders_outside_quotes():
    from venom.database.raw import _formatPlaceholders

    assert _formatPlaceholders("select * from t where a = ? and b like '50% ?'") == \
        "select * from t where a = %s and b like '50%% ?'"
    assert _formatPlaceholders("select 10 % 3, ?") == "select 10 %% 3, %s"


def _mysqlReachable():
    try:
        import pymysql

        pymysql.connect(host="127.0.0.1", user="root", password="", database="snakeorm_test", connect_timeout=2).close()
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _mysqlReachable(), reason="no local MySQL with a snakeorm_test database")
def test_raw_sql_on_mysql():
    from venom.database.raw import RawConnection

    connection = RawConnection("mysql", {"driver": "mysql", "host": "127.0.0.1", "username": "root",
                                         "password": "", "database": "snakeorm_test"})
    connection.statement("drop table if exists venom_raw_notes")
    connection.statement("create table venom_raw_notes (id int auto_increment primary key, body varchar(50))")
    try:
        assert connection.insertGetId("insert into venom_raw_notes (body) values (?)", ["100% sure"]) == 1
        assert connection.select("select body from venom_raw_notes where body like ?", ["%sure"]) == [{"body": "100% sure"}]
        with pytest.raises(RuntimeError):
            with connection.transaction():
                connection.insert("insert into venom_raw_notes (body) values (?)", ["gone"])
                raise RuntimeError("undo")
        assert connection.scalar("select count(*) from venom_raw_notes") == 1
    finally:
        connection.statement("drop table if exists venom_raw_notes")
        connection.disconnect()


def test_async_raw_sql_without_an_orm_runs_on_a_worker_thread(project):
    write(project, "bootstrap/providers.py", "dontDiscover = ['venomorm']\nproviders = []\n")
    write(project, "config/database.py", """
        config = {'default': 'sqlite', 'connections': {'sqlite': {'driver': 'sqlite', 'database': 'database/app.sqlite'}}}
    """)
    script = BLOCK_VENOMORM + textwrap.dedent(f"""
        import asyncio
        import threading
        from pathlib import Path

        import pytest

        from venom import DB
        from venom.support.project import projectApplication

        projectApplication(Path({str(project)!r}), fresh=True).boot()
        DB.unprepared('create table notes (id integer primary key autoincrement, body text not null)')
        loopThread = threading.get_ident()

        async def work():
            assert await DB.insertAsync('insert into notes (body) values (?)', ['first']) is True
            assert await DB.insertGetIdAsync('insert into notes (body) values (?)', ['second']) == 2
            assert await DB.updateAsync('update notes set body = ? where id = ?', ['changed', 1]) == 1
            rows = await DB.selectAsync('select body from notes order by id')
            assert rows == [{{'body': 'changed'}}, {{'body': 'second'}}]
            assert await DB.scalarAsync('select count(*) from notes') == 2
            assert await DB.deleteAsync('delete from notes where id = ?', [2]) == 1
            with pytest.raises(RuntimeError, match='DB.transactionAsync needs VenomORM'):
                DB.transactionAsync()
            await DB.disconnectAsync()

        asyncio.run(work())
        assert not any(name == 'venomorm' or name.startswith('venomorm.') for name in __import__('sys').modules)
        print('async raw sql ok')
    """)
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, cwd=str(project))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "async raw sql ok" in result.stdout


def test_async_raw_sql_and_transactions_on_venomorm(project):
    pytest.importorskip("aiosqlite")
    import asyncio

    from venom import DB
    from venom.support.project import projectApplication

    write(project, "config/database.py",
          "config = {'default': 'sqlite', 'connections': {'sqlite': {'driver': 'sqlite', 'database': 'database/async.sqlite'}}}\n")
    (project / "database").mkdir(exist_ok=True)
    projectApplication(project, fresh=True).boot()
    DB.statement("create table tags (id integer primary key, name text)")

    async def placeTags():
        await DB.insertAsync("insert into tags (name) values (?)", ["python"])
        return await DB.insertGetIdAsync("insert into tags (name) values (?)", ["venom"])

    async def work():
        try:
            newId = await DB.transactionAsync(placeTags)
            with pytest.raises(RuntimeError):
                async with DB.transactionAsync():
                    await DB.insertAsync("insert into tags (name) values (?)", ["rolled back"])
                    raise RuntimeError("undo")
            names = [row["name"] for row in await DB.selectAsync("select name from tags order by id")]
            first = await DB.selectOneAsync("select name from tags where id = ?", [1])
            streamed = [row["name"] async for row in DB.cursorAsync("select name from tags order by id")]
            return newId, names, first, streamed, await DB.scalarAsync("select count(*) from tags")
        finally:
            await DB.disconnectAsync()

    assert asyncio.run(work()) == (2, ["python", "venom"], {"name": "python"}, ["python", "venom"], 2)
