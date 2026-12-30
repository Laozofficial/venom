"""Cache: stores, tags, locks, the rate limiter and throttle middleware, the Redis client, commands."""

import socketserver
import threading
import time

from starlette.testclient import TestClient

from venom.foundation.application import Application
from venom.support.redis import RedisClient


def run(console, *argv):
    app, stdout, stderr = console
    code = app.run(list(argv))
    return code, stdout.getvalue(), stderr.getvalue()


def write(project, relativePath, content):
    path = project / relativePath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def client(project, **options):
    options.setdefault("raise_server_exceptions", True)
    return TestClient(Application(project).asgi(), **options)


def useSqlite(project):
    write(project, "config/database.py", """
config = {'default': 'sqlite', 'connections': {'sqlite': {'driver': 'sqlite', 'database': 'database/database.sqlite'}}}
""")
    write(project, "database/__init__.py", "")
    write(project, "database/migrations/__init__.py", "")


CACHE_EXERCISE = """
import datetime as dt
from venom import Cache, Route, cache

def exercise(store):
    store.flush()
    out = {}
    store.put('name', 'Ada', 60)
    out['get'] = store.get('name')
    out['default'] = store.get('missing', 'fallback')
    out['callable_default'] = store.get('missing', lambda: 'computed')
    out['has'] = [store.has('name'), store.has('missing')]
    store.put('short', 'gone soon', dt.timedelta(seconds=1))
    out['short_before'] = store.get('short')
    store.put('expired', 'x', dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=5))
    out['expired'] = store.get('expired')
    out['add'] = [store.add('name', 'Grace', 60), store.add('fresh', 'yes', 60)]
    out['remember'] = [store.remember('calc', 60, lambda: 40 + 2), store.remember('calc', 60, lambda: 0)]
    store.forever('pi', 3.14)
    out['forever'] = store.get('pi')
    store.put('count', 5, 60)
    out['inc'] = [store.increment('count'), store.increment('count', 10), store.decrement('count', 3)]
    out['pull'] = [store.pull('name'), store.get('name')]
    store.put({'a': 1, 'b': 2}, 60)
    out['many'] = store.many(['a', 'b', 'c'])
    out['forget'] = [store.forget('a'), store.get('a')]
    out['obj'] = store.remember('obj', 60, lambda: {'nested': [1, 2, {'ok': True}]})
    store.tags(['people', 'authors']).put('john', 'John', 60)
    store.tags(['people', 'artists']).put('anne', 'Anne', 60)
    out['tagged'] = [store.tags(['people', 'authors']).get('john'), store.tags(['people', 'artists']).get('anne')]
    store.tags(['authors']).flush()
    out['after_flush'] = [store.tags(['people', 'authors']).get('john'), store.tags(['people', 'artists']).get('anne')]
    lock = store.lock('report', 10)
    out['lock'] = [lock.get(), store.lock('report', 10).get(), lock.release(), store.lock('report', 10).get(lambda: 'ran')]
    owner = store.lock('shared', 10)
    owner.get()
    out['restored'] = store.restoreLock('shared', owner.owner()).release()
    with store.lock('ctx', 5):
        out['ctx'] = store.lock('ctx', 5).get()
    out['ctx_after'] = store.lock('ctx', 5).get()
    return out
"""


def _checkExercise(out):
    assert out["get"] == "Ada" and out["default"] == "fallback" and out["callable_default"] == "computed"
    assert out["has"] == [True, False]
    assert out["short_before"] == "gone soon" and out["expired"] is None
    assert out["add"] == [False, True]
    assert out["remember"] == [42, 42] and out["forever"] == 3.14
    assert out["inc"] == [6, 16, 13]
    assert out["pull"] == ["Ada", None]
    assert out["many"] == {"a": 1, "b": 2, "c": None}
    assert out["forget"] == [True, None]
    assert out["obj"] == {"nested": [1, 2, {"ok": True}]}
    assert out["tagged"] == ["John", "Anne"] and out["after_flush"] == [None, "Anne"]
    assert out["lock"] == [True, False, True, "ran"]
    assert out["restored"] is True and out["ctx"] is False and out["ctx_after"] is True


def test_array_and_file_stores(project):
    write(project, "routes/web.py", CACHE_EXERCISE + """
Route.get('/array', lambda: exercise(Cache.store('array')))
Route.get('/file', lambda: exercise(Cache.store('file')))
Route.get('/default', lambda: {'driver': type(Cache.store().getStore()).__name__, 'helper': [cache({'k': 'v'}, 60), cache('k'), cache('nope', 'dflt')]})
""")
    http = client(project)
    _checkExercise(http.get("/array").json())
    _checkExercise(http.get("/file").json())
    assert list((project / "storage/framework/cache/data").rglob("*"))
    assert http.get("/default").json() == {"driver": "FileStore", "helper": [True, "v", "dflt"]}


def test_database_store_and_cache_table(project, console):
    useSqlite(project)
    code, out, err = run(console, "cache:table")
    assert code == 0, err
    code, out, err = run(console, "migrate")
    assert code == 0, err
    write(project, "config/cache.py", """
config = {'default': 'database', 'stores': {'database': {'driver': 'database', 'table': 'cache'}, 'array': {'driver': 'array'}}, 'prefix': 'app_'}
""")
    write(project, "routes/web.py", CACHE_EXERCISE + """
from venomorm import DB
Route.get('/db', lambda: exercise(Cache.store()))
Route.get('/rows', lambda: {'keys': [row['key'] for row in DB.table('cache').get()]})
""")
    http = client(project)
    _checkExercise(http.get("/db").json())
    keys = http.get("/rows").json()["keys"]
    assert keys and all(key.startswith("app_") for key in keys)
    code, out, err = run(console, "cache:clear")
    assert code == 0 and "cleared" in out
    assert http.get("/rows").json()["keys"] == []


def test_custom_store_and_events(project):
    write(project, "config/cache.py", """
config = {'default': 'memo', 'stores': {'memo': {'driver': 'memo'}}}
""")
    write(project, "routes/web.py", """
from venom import Cache, Route
from venom.cache import ArrayStore

class MemoStore(ArrayStore):
    pass

Cache.extend('memo', lambda config: MemoStore())
EVENTS = []
Cache.listen(lambda kind, store, key, value, seconds: EVENTS.append([kind, key]))

def go(request):
    Cache.get('nothing')
    Cache.put('x', 1, 10)
    Cache.get('x')
    Cache.forget('x')
    return {'driver': type(Cache.store().getStore()).__name__, 'events': EVENTS}

Route.get('/go', go)
""")
    data = client(project).get("/go").json()
    assert data["driver"] == "MemoStore"
    assert data["events"] == [["miss", "nothing"], ["write", "x"], ["hit", "x"], ["forget", "x"]]


def test_rate_limiter_and_throttle_middleware(project):
    write(project, "config/cache.py", "config = {'default': 'array', 'stores': {'array': {'driver': 'array'}}}\n")
    write(project, "routes/web.py", """
from venom import Limit, RateLimiter, Route

RateLimiter.for_('uploads', lambda request: Limit.perMinute(2).by(request.ip()))
RateLimiter.for_('custom', lambda request: Limit.perMinute(1).response(lambda request, headers: ('slow down', 429)))

Route.get('/plain', lambda: 'ok').middleware('throttle:3,1')
Route.get('/named', lambda: 'up').middleware('throttle:uploads')
Route.get('/custom', lambda: 'c').middleware('throttle:custom')

def manual(request):
    key = 'send:' + str(request.query('user'))
    results = []
    for attempt in range(4):
        results.append(RateLimiter.attempt(key, 3, lambda: 'sent', 60))
    return {'results': results, 'too_many': RateLimiter.tooManyAttempts(key, 3), 'remaining': RateLimiter.remaining(key, 3),
            'available_in': RateLimiter.availableIn(key) > 0, 'cleared': (RateLimiter.clear(key), RateLimiter.attempts(key))[1]}

Route.get('/manual', manual)
""")
    http = client(project)
    responses = [http.get("/plain") for _ in range(4)]
    assert [response.status_code for response in responses] == [200, 200, 200, 429]
    assert responses[0].headers["X-RateLimit-Limit"] == "3" and responses[0].headers["X-RateLimit-Remaining"] == "2"
    assert responses[2].headers["X-RateLimit-Remaining"] == "0"
    assert responses[3].headers["Retry-After"].isdigit() and "Too Many" in responses[3].text
    assert [http.get("/named").status_code for _ in range(3)] == [200, 200, 429]
    assert [http.get("/custom").status_code for _ in range(2)] == [200, 429]
    assert http.get("/custom").text == "slow down"
    data = http.get("/manual?user=1").json()
    assert data["results"] == ["sent", "sent", "sent", False]
    assert data["too_many"] is True and data["remaining"] == 0 and data["available_in"] is True and data["cleared"] == 0


class _FakeRedisHandler(socketserver.StreamRequestHandler):
    def _readCommand(this):
        header = this.rfile.readline()
        if not header:
            return None
        count = int(header[1:])
        parts = []
        for _ in range(count):
            length = int(this.rfile.readline()[1:])
            parts.append(this.rfile.read(length))
            this.rfile.readline()
        return parts

    def _reply(this, value):
        if value is None:
            this.wfile.write(b"$-1\r\n")
        elif isinstance(value, bool):
            this.wfile.write(b"+OK\r\n" if value else b"$-1\r\n")
        elif isinstance(value, int):
            this.wfile.write(f":{value}\r\n".encode())
        elif isinstance(value, bytes):
            this.wfile.write(f"${len(value)}\r\n".encode() + value + b"\r\n")
        elif isinstance(value, list):
            this.wfile.write(f"*{len(value)}\r\n".encode())
            for item in value:
                this._reply(item)
        else:
            this.wfile.write(f"+{value}\r\n".encode())

    def handle(this):
        data = this.server.data
        while True:
            parts = this._readCommand()
            if parts is None:
                return
            command = parts[0].upper()
            if command == b"AUTH":
                this.server.auth.append(parts[1])
                this._reply("OK")
            elif command == b"SELECT":
                this._reply("OK")
            elif command == b"SET":
                key = parts[1]
                if b"NX" in parts[3:] and key in data:
                    this._reply(None)
                else:
                    data[key] = parts[2]
                    this._reply("OK")
            elif command == b"GET":
                this._reply(data.get(parts[1]))
            elif command == b"DEL":
                removed = sum(1 for key in parts[1:] if data.pop(key, None) is not None)
                this._reply(removed)
            elif command == b"INCRBY":
                data[parts[1]] = str(int(data.get(parts[1], b"0")) + int(parts[2])).encode()
                this._reply(int(data[parts[1]]))
            elif command == b"TTL":
                this._reply(-1)
            elif command == b"KEYS":
                this._reply(list(data))
            elif command == b"EVAL":
                key, owner = parts[3], parts[4]
                if data.get(key) == owner:
                    del data[key]
                    this._reply(1)
                else:
                    this._reply(0)
            elif command == b"PING":
                this.wfile.write(b"-ERR boom\r\n")
            else:
                this._reply("OK")


def test_redis_client_speaks_resp_and_backs_the_redis_store(project):
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _FakeRedisHandler)
    server.daemon_threads, server.block_on_close = True, False
    server.data, server.auth = {}, []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        redis = RedisClient("127.0.0.1", port, password="secret", database=2)
        assert redis.set("greeting", "hello") is True
        assert redis.get("greeting") == b"hello"
        assert redis.set("greeting", "again", nx=True) is False
        assert redis.incrby("hits", 5) == 5 and redis.incrby("hits") == 6
        assert redis.delete("greeting", "nothing") == 1
        assert server.auth == [b"secret"]
        try:
            redis.command("PING")
            raised = False
        except Exception as error:  # noqa: BLE001
            raised = "boom" in str(error)
        assert raised
        write(project, "config/database.py", f"""
config = {{'default': 'sqlite', 'connections': {{'sqlite': {{'driver': 'sqlite', 'database': ':memory:'}}}},
          'redis': {{'cache': {{'host': '127.0.0.1', 'port': {port}, 'database': 1}}}}}}
""")
        write(project, "config/cache.py", "config = {'default': 'redis', 'stores': {'redis': {'driver': 'redis', 'connection': 'cache'}}, 'prefix': 'pv_'}\n")
        write(project, "routes/web.py", """
from venom import Cache, Route

def go(request):
    Cache.put('user', {'name': 'Ada'}, 60)
    lock = Cache.lock('job', 30)
    return {'user': Cache.get('user'), 'inc': Cache.increment('n', 2), 'lock': [lock.get(), Cache.lock('job', 30).get(), lock.release()],
            'forget': Cache.forget('user'), 'after': Cache.get('user')}

Route.get('/go', go)
""")
        data = client(project).get("/go").json()
        redis.close()
    finally:
        server.shutdown()
        server.server_close()
    assert data == {"user": {"name": "Ada"}, "inc": 2, "lock": [True, False, True], "forget": True, "after": None}
    assert any(key.startswith(b"pv_") for key in server.data)
