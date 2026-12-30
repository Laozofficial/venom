"""Many threads and processes on the same cache keys: no error, no lost count, one winner."""

import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

import venom
from venom.cache.stores import ArrayStore, FileStore


@pytest.fixture(params=["array", "file"])
def store(request, tmp_path):
    return ArrayStore() if request.param == "array" else FileStore({"path": str(tmp_path / "cache")}, None)


def together(threads, work):
    """Run work in every thread at the same moment and return what went wrong."""
    errors, start = [], threading.Barrier(threads)

    def go():
        start.wait()
        try:
            work()
        except Exception as error:  # noqa: BLE001
            errors.append(repr(error))

    running = [threading.Thread(target=go) for _ in range(threads)]
    for thread in running:
        thread.start()
    for thread in running:
        thread.join()
    return errors


def test_every_increment_counts(store):
    store.put("hits", 0, 600)
    assert together(12, lambda: [store.increment("hits") for _ in range(40)]) == []
    assert store.get("hits") == 480


def test_a_value_being_rewritten_is_never_missing(store):
    store.put("steady", "x", 600)
    missing = []

    def rewriteAndRead():
        for _ in range(40):
            store.put("steady", "x", 600)
            if store.get("steady") != "x":
                missing.append(1)

    assert together(12, rewriteAndRead) == []
    assert missing == []


def test_add_and_locks_have_one_winner(store):
    for number in range(30):
        added, locked = [], []
        assert together(8, lambda: added.append(store.add(f"once{number}", 1, 600))) == []
        assert together(8, lambda: locked.append(store.lock(f"job{number}", 60).acquire())) == []
        assert (added.count(True), locked.count(True)) == (1, 1)


def test_an_expired_lock_has_one_new_owner(tmp_path):
    store = FileStore({"path": str(tmp_path / "cache")}, None)
    for number in range(20):
        name, taken = f"stale{number}", []
        assert store.lock(name, 60).acquire()
        lockFile = store.lock(name)._path()
        lockFile.write_text(f"gone,{time.time() - 1}", encoding="utf-8")
        assert together(8, lambda: taken.append(store.lock(name, 60).acquire())) == []
        assert taken.count(True) == 1


def test_increments_keep_the_expiry(store):
    store.put("hits", 0, 300)
    for _ in range(100):
        store.increment("hits")
    assert store.get("hits") == 100
    assert 200 <= store.remainingSeconds("hits") <= 300


def test_expired_files_are_removed_and_flush_keeps_working(tmp_path):
    store = FileStore({"path": str(tmp_path / "cache")}, None)
    store.put("old", 1, 0)
    assert store.get("old") is None and not store._path("old").exists()
    assert store.add("old", 2, 60) and store.get("old") == 2
    assert store.flush() and store.get("old") is None
    assert store.increment("old") == 1


def test_processes_sharing_the_folder_count_together(tmp_path):
    script = textwrap.dedent("""
        import sys
        from venom.cache.stores import FileStore
        store = FileStore({'path': sys.argv[1]}, None)
        for _ in range(60):
            store.increment('hits')
    """)
    folder = str(tmp_path / "cache")
    root = str(Path(venom.__file__).resolve().parent.parent)
    running = [subprocess.Popen([sys.executable, "-c", script, folder], cwd=root, stderr=subprocess.PIPE) for _ in range(4)]
    problems = [process.communicate(timeout=120)[1].decode() for process in running]
    assert [process.returncode for process in running] == [0] * 4, problems
    assert FileStore({"path": folder}, None).get("hits") == 240


def test_the_rate_limiter_counts_simultaneous_requests(store):
    from venom.cache import Repository
    from venom.cache.limiter import RateLimiter

    before = RateLimiter.cacheResolver
    RateLimiter.cacheResolver = lambda: Repository(store)
    try:
        assert together(20, lambda: RateLimiter.hit("transfer", 60)) == []
        assert RateLimiter.attempts("transfer") == 20
        assert RateLimiter.tooManyAttempts("transfer", 20)
    finally:
        RateLimiter.cacheResolver = before


@pytest.mark.parametrize("asynchronous", [False, True])
def test_the_first_to_count_does_not_erase_the_others(monkeypatch, asynchronous):
    """One request creates the counter, another counts first, and four more count before it goes on."""
    import asyncio

    from venom.cache import Repository
    from venom.cache.limiter import RateLimiter

    class BusyStore(ArrayStore):
        def increment(this, key, amount=1):
            hits = super().increment(key, amount)
            if hits == 1:
                for _ in range(4):
                    super().increment(key)
            return hits

    store = BusyStore()
    monkeypatch.setattr(RateLimiter, "cacheResolver", lambda: Repository(store))
    store.add(RateLimiter._key("transfer"), 0, 60)
    if asynchronous:
        asyncio.run(RateLimiter._hitAsync("transfer", 60))
    else:
        RateLimiter.hit("transfer", 60)
    assert RateLimiter.attempts("transfer") == 5


def test_a_counter_that_expired_in_between_gets_its_expiry_back(monkeypatch):
    from venom.cache import Repository
    from venom.cache.limiter import RateLimiter

    class ExpiringStore(ArrayStore):
        def increment(this, key, amount=1):
            this.forget(key)
            return super().increment(key, amount)

    store = ExpiringStore()
    monkeypatch.setattr(RateLimiter, "cacheResolver", lambda: Repository(store))
    store.add(RateLimiter._key("transfer"), 3, 60)
    assert RateLimiter.hit("transfer", 60) == 1
    assert store.remainingSeconds(RateLimiter._key("transfer")) > 50
