"""Small things that work as Laravel's do: cache lifetimes, custom stores, skipped jobs, attachments and digest auth."""

import hashlib
import re

import httpx
import pytest

from venom import Http, Job
from venom.cache import CacheManager, Repository, Store
from venom.cache.stores import ArrayStore


def manager(settings, folder):
    made = CacheManager()
    made.configure(settings, folder, None)
    return made


class DictStore(Store):
    def __init__(this):
        this.items, this.seconds = {}, {}

    def get(this, key):
        return this.items.get(key)

    def put(this, key, value, seconds):
        this.items[key], this.seconds[key] = value, seconds
        return True

    def forget(this, key):
        return this.items.pop(key, None) is not None

    def flush(this):
        this.items.clear()
        return True


def test_put_without_a_time_keeps_the_item_for_good():
    store = DictStore()
    cache = Repository(store)
    cache.put("plain", 1)
    cache.putMany({"many": 1})
    cache.put({"dict": 1})
    cache.add("added", 1)
    cache.put("timed", 1, 60)
    assert store.seconds == {"plain": None, "many": None, "dict": None, "added": None, "timed": 60}


def test_a_store_can_set_its_own_lifetime(tmp_path):
    cache = manager({"default": "short", "stores": {"short": {"driver": "array", "ttl": 60}}}, tmp_path).store()
    cache.put("a", 1)
    cache.put("b", 1, None)
    assert 50 < cache.store.remainingSeconds("a") <= 60 and cache.store.remainingSeconds("b") is None


def test_two_apps_sharing_a_cache_folder_keep_apart_by_prefix(tmp_path):
    def cache(prefix):
        settings = {"default": "file", "prefix": prefix, "stores": {"file": {"driver": "file", "path": str(tmp_path)}}}
        return manager(settings, tmp_path).store()

    cache("one_").put("name", "first")
    cache("two_").put("name", "second")
    assert cache("one_").get("name") == "first" and cache("two_").get("name") == "second"
    assert cache("one_").lock("import", 10).acquire() and cache("two_").lock("import", 10).acquire()


def test_a_store_of_your_own_has_locks():
    cache = Repository(DictStore())
    first, second = cache.lock("import", 10), cache.lock("import", 10)
    assert first.acquire() and not second.acquire() and not second.release()
    assert first.release() and second.acquire()
    second.forceRelease()
    with cache.lock("import"):
        assert not cache.lock("import").acquire()
    assert cache.lock("import").acquire()


def test_a_job_that_was_not_dispatched_still_takes_options():
    class Report(Job):
        def handle(this):
            raise AssertionError("never runs")

    assert Report.dispatchIf(False).onQueue("slow").delay(5) is not None
    assert Report.dispatchUnless(True).onQueue("slow") is not None


def test_attached_text_is_never_taken_for_a_path(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("words only the file holds", encoding="utf-8")
    sent = []
    transport = httpx.MockTransport(lambda request: (sent.append(request.read()), httpx.Response(200))[1])
    pending = lambda: Http.withOptions({"transport": transport})  # noqa: E731
    pending().attach("note", str(secret)).post("https://files.test")
    pending().attach("note", secret).post("https://files.test")
    with secret.open("rb") as opened:
        pending().attach("note", opened).post("https://files.test")
    assert b"words only the file holds" not in sent[0]
    for body in sent[1:]:
        assert b"words only the file holds" in body and b'filename="secret.txt"' in body


def test_digest_auth_answers_the_challenge_and_never_sends_the_password():
    seen = []

    def server(request):
        given = request.headers.get("authorization")
        seen.append(given)
        if given is None:
            return httpx.Response(401, headers={"www-authenticate": 'Digest realm="r", nonce="n", qop="auth", algorithm=MD5'})
        part = dict(re.findall(r'(\w+)="?([^",]+)"?', given))
        md5 = lambda text: hashlib.md5(text.encode()).hexdigest()  # noqa: E731
        expected = md5(":".join([md5("ada:r:pw"), "n", part["nc"], part["cnonce"], "auth", md5("GET:/")]))
        return httpx.Response(200 if part["response"] == expected else 403)

    answer = Http.withDigestAuth("ada", "pw").withOptions({"transport": httpx.MockTransport(server)}).get("https://digest.test/")
    assert answer.status() == 200 and seen[0] is None and seen[1].startswith("Digest ")


def test_max_redirects_can_be_set():
    hop = httpx.MockTransport(lambda request: httpx.Response(302, headers={"location": "/again"}))
    pending = Http.maxRedirects(2).withOptions({"transport": hop})
    assert pending.redirectLimit == 2
    with pytest.raises(Exception, match="redirect"):
        pending.get("https://loop.test/")


def test_the_array_store_is_still_a_store():
    assert Repository(ArrayStore()).lock("a", 1).acquire()


@pytest.mark.parametrize("zoneName", ["Pacific/Auckland", "Pacific/Honolulu"])
def test_a_date_without_a_timezone_is_in_the_apps_timezone(zoneName, monkeypatch):
    import datetime as dt
    import time
    from zoneinfo import ZoneInfo

    from venom.cache import secondsFrom
    from venom.queue import _delaySeconds, _untilTime
    from venom.routing.url_generator import expiresAt
    from venom.support import carbon

    zone = ZoneInfo(zoneName)
    monkeypatch.setattr(carbon, "_defaultZone", lambda: zone)
    fromAModel = (dt.datetime.now(zone) + dt.timedelta(hours=1)).replace(tzinfo=None)
    for moment in (fromAModel, fromAModel.replace(tzinfo=zone), carbon.now().addHour()):
        assert 3590 <= secondsFrom(moment) <= 3600 and 3590 <= _delaySeconds(moment) <= 3600
        assert 3590 <= _untilTime(moment) - time.time() <= 3601 and 3590 <= expiresAt(moment) - time.time() <= 3601
