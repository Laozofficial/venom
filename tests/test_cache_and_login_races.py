"""The database cache, file sessions and two-factor codes under simultaneous requests.

The database tests run on SQLite. Set CACHE_TEST_DATABASES to a JSON list of connection settings
to run them on other databases too."""

import json
import os
import threading

import pytest

from tests.test_cache_concurrency import together
from venom.cache.stores import ArrayStore, DatabaseStore
from venom.session.store import FileSessionStore

DATABASES = [{"driver": "sqlite"}, *json.loads(os.environ.get("CACHE_TEST_DATABASES", "[]"))]


@pytest.fixture(params=DATABASES, ids=lambda settings: settings["driver"])
def database(request, tmp_path):
    from venomorm.connection import Connection

    settings = dict(request.param)
    if settings["driver"] == "sqlite":
        settings["database"] = str(tmp_path / "cache.sqlite")
    connection = Connection("cacheTest", settings)
    connection.statement("drop table if exists cache")
    keyColumn = "`key`" if settings["driver"] == "mysql" else '"key"'
    connection.statement(f"create table cache ({keyColumn} varchar(255) primary key, value text, expiration integer null)")
    yield connection
    connection.statement("drop table cache")


@pytest.fixture
def store(database):
    return DatabaseStore({"prefix": "app_"}, lambda name: database)


def test_every_database_increment_counts(store):
    store.put("hits", 0, 600)
    assert together(8, lambda: [store.increment("hits") for _ in range(15)]) == []
    assert store.get("hits") == 120
    assert store.remainingSeconds("hits") > 500


def test_counting_can_start_without_a_value(store):
    assert together(8, lambda: store.increment("fresh")) == []
    assert store.get("fresh") == 8 and store.remainingSeconds("fresh") is None
    assert store.increment("fresh", 0) == 8 and store.decrement("fresh", 3) == 5


def test_a_database_add_has_one_winner(store):
    for number in range(10):
        added = []
        assert together(6, lambda: added.append(store.add(f"once{number}", 1, 600))) == []
        assert added.count(True) == 1


def test_an_expired_row_has_one_winner_and_counts_from_zero(store, database):
    for number in range(10):
        added, key = [], f"old{number}"
        store.put(key, "stale", 600)
        database.table("cache").where("key", f"app_{key}").update({"expiration": 1})
        assert together(6, lambda: added.append(store.add(key, 1, 600))) == []
        assert added.count(True) == 1
    store.put("count", 50, 600)
    database.table("cache").where("key", "app_count").update({"expiration": 1})
    assert store.increment("count") == 1


def test_simultaneous_puts_of_a_new_key_do_not_fail(store):
    for number in range(10):
        assert together(6, lambda: store.put(f"new{number}", "same", 600)) == []
        assert store.get(f"new{number}") == "same"
        assert store.put(f"new{number}", "same", 600)


def test_a_lost_add_does_not_break_the_transaction_around_it(store, database):
    store.put("taken", 1, 600)
    with database.transaction():
        assert store.add("taken", 2, 600) is False
        assert store._insertOrRevive("app_taken", 2, 600) is False
        assert store.increment("taken") == 2
    assert store.get("taken") == 2


def test_a_missing_table_is_reported(store, database):
    database.statement("drop table cache")
    try:
        with pytest.raises(Exception, match="(?i)cache"):
            store._insertOrRevive("app_x", 1, 60)
    finally:
        keyColumn = "`key`" if database.driver == "mysql" else '"key"'
        database.statement(f"create table cache ({keyColumn} varchar(255) primary key, value text, expiration integer null)")


def test_the_generated_tables_have_their_keys(project, console):
    from tests.test_auth import run, useSqlite

    useSqlite(project)
    assert run(console, "cache:table")[0] == 0 and run(console, "migrate")[0] == 0
    import sqlite3

    tables = dict(sqlite3.connect(project / "database/database.sqlite").execute("select name, sql from sqlite_master"))
    assert "primary key" in tables["cache"].lower() and "primary key" in tables["cache_locks"].lower()


def test_a_table_without_a_key_still_works(store, database):
    """cache:table made such tables before 0.0.31."""
    database.statement("drop table cache")
    keyColumn = "`key`" if database.driver == "mysql" else '"key"'
    database.statement(f"create table cache ({keyColumn} varchar(255), value text, expiration integer null)")
    assert store.put("a", 1, 60) and store.put("a", 1, 60) and store.get("a") == 1
    assert store.add("a", 2, 60) is False and store.add("b", 2, 60) and store.increment("b") == 3
    assert database.table("cache").count() == 2


@pytest.fixture
def redisStore():
    """Runs when CACHE_TEST_REDIS_PORT names a Redis this test may write to."""
    from venom.cache.stores import RedisStore
    from venom.support.redis import RedisClient

    if not os.environ.get("CACHE_TEST_REDIS_PORT"):
        pytest.skip("no CACHE_TEST_REDIS_PORT")
    client = RedisClient("127.0.0.1", int(os.environ["CACHE_TEST_REDIS_PORT"]))
    client.delete("race_hits", "race_old", "race_flag", "race_float")
    return RedisStore({"prefix": "race_"}, client)


def test_every_redis_increment_counts(redisStore):
    redisStore.put("hits", 0, 600)
    assert together(12, lambda: [redisStore.increment("hits") for _ in range(50)]) == []
    assert redisStore.get("hits") == 600 and redisStore.remainingSeconds("hits") > 500


def test_redis_reads_numbers_written_by_an_earlier_version(redisStore):
    import pickle

    redisStore.client.set("race_old", pickle.dumps(5), ex=600)
    assert redisStore.get("old") == 5 and redisStore.increment("old") == 6 and redisStore.increment("old", -2) == 4
    assert redisStore.remainingSeconds("old") > 500
    redisStore.put("flag", True, 60)
    redisStore.put("float", 2.5, 60)
    assert redisStore.get("flag") is True and redisStore.get("float") == 2.5


def test_whole_numbers_and_the_rest_come_back_as_they_were():
    from venom.cache.stores import _forRedis, _fromRedis

    for value in (0, 7, -3, True, 2.5, "12", b"12", None, [1], {"a": 1}):
        back = _fromRedis(_forRedis(value))
        assert back == value and type(back) is type(value)
    assert _forRedis(12) == b"12"


def test_a_session_being_saved_is_never_empty(tmp_path):
    sessions = FileSessionStore(tmp_path / "sessions")
    data = {"user": 7, "filler": "x" * 20000}
    sessions.write("abc", data)
    broken = []

    def saveAndRead():
        for _ in range(40):
            sessions.write("abc", data)
            if sessions.read("abc") != data:
                broken.append(1)

    assert together(8, saveAndRead) == []
    assert broken == []
    assert [file.name for file in (tmp_path / "sessions").iterdir()] == ["abc"]


def test_a_two_factor_code_sent_twice_at_once_works_once(monkeypatch):
    from venom.auth.two_factor import TwoFactorAuthenticatable
    from venom import Totp
    from venom.cache import Cache, Repository

    class Member(TwoFactorAuthenticatable):
        def __init__(this, secret):
            this.secret = secret

        def getKey(this):
            return 7

        def twoFactorSecret(this):
            return this.secret

    class SlowStore(ArrayStore):
        """Every request has read the cache before the first one writes, the worst order there is."""

        def get(this, key):
            value = super().get(key)
            if not this.lockGuard._is_owned():
                try:
                    everyoneHasRead.wait(timeout=0.3)
                except threading.BrokenBarrierError:
                    pass
            return value

    everyoneHasRead = threading.Barrier(4)
    monkeypatch.setitem(Cache.manager._stores, Cache.getDefaultDriver(), Repository(SlowStore()))
    monkeypatch.setattr("time.time", lambda: 1_700_000_000.0)
    secret, accepted = Totp.generateSecretKey(), []
    code = Totp.codeAt(secret, 1_700_000_000)
    assert together(4, lambda: accepted.append(Member(secret).verifyTwoFactorCode(code))) == []
    assert accepted.count(True) == 1
    assert Member(secret).twoFactorCodeWasUsed(code)
    assert Member(secret).verifyTwoFactorCode(Totp.codeAt(secret, 1_700_000_030))


def test_a_database_session_saved_twice_at_once_is_kept_once(tmp_path):
    from venomorm import DB
    from venom.session.store import DatabaseSessionStore

    DB.addConnection("sessionRace", {"driver": "sqlite", "database": str(tmp_path / "sessions.sqlite")})
    connection = DB.connection("sessionRace")
    connection.statement("create table sessions (id varchar not null primary key, user_id integer, ip_address varchar, "
                         "user_agent text, payload text, last_activity integer)")

    class LateStore(DatabaseSessionStore):
        """Another request saves the session after this one looked for it and before it inserts."""
        overtaken = False

        def _query(this):
            query = super()._query()
            insert = query.insert

            def insertLate(values):
                if not this.overtaken:
                    this.overtaken = True
                    DatabaseSessionStore(connection).write("abc", {"from": "the other request"})
                return insert(values)

            query.insert = insertLate
            return query

    LateStore(connection).write("abc", {"from": "this request"})
    assert connection.table("sessions").count() == 1
    assert DatabaseSessionStore(connection).read("abc") == {"from": "this request"}
    connection.statement("drop table sessions")
    connection.statement("create table sessions (id varchar not null primary key, payload text)")
    with pytest.raises(Exception, match="column"):
        DatabaseSessionStore(connection).write("abc", {})


def test_a_database_value_and_lock_last_as_long_as_asked(store, database, monkeypatch):
    """Expiry is stored in whole seconds: rounded down, a one second lock taken late in a second was free at once."""
    import types

    from venom.cache import stores

    clock = {"now": 1000.95}
    monkeypatch.setattr(stores, "time", types.SimpleNamespace(time=lambda: clock["now"], sleep=lambda seconds: None))
    keyColumn = "`key`" if database.driver == "mysql" else '"key"'
    database.statement("drop table if exists cache_locks")
    database.statement(f"create table cache_locks ({keyColumn} varchar(255) primary key, owner varchar(255), expiration integer)")
    store.put("code", "123", 1)
    assert store.lock("payout", 1).acquire()
    clock["now"] = 1001.9
    assert store.get("code") == "123"
    assert not store.lock("payout", 1).acquire()
    clock["now"] = 1002.0
    assert store.get("code") is None
    assert store.lock("payout", 1).acquire()
