"""Async auth, authorization, hashing, validation and rate limiting: each awaited call gives what its sync call gives."""

import asyncio
import threading

import pytest

from venom import Gate, Hash, validator
from venom.cache import Cache
from venom.cache.limiter import RateLimiter
from venom.support.asynchronous import runAsync


class Writer:
    def __init__(this, identifier):
        this.id = identifier


class Post:
    def __init__(this, ownerId):
        this.ownerId = ownerId


@pytest.fixture
def gate():
    from venom_auth.access import Gate as GateClass

    checks = []

    def updatePost(user, post):
        checks.append(threading.get_ident())
        return user.id == post.ownerId

    return GateClass().define("update-post", updatePost).forUser(Writer(1)), checks


def test_gate_answers_the_same_awaited(gate):
    from venom_auth import AuthorizationException

    access, checks = gate

    async def scenario():
        allowed = await access.allows("update-post", Post(1))
        denied = await access.denies("update-post", Post(2))
        inspected = await access.inspect("update-post", Post(2))
        with pytest.raises(AuthorizationException):
            await access.authorize("update-post", Post(2))
        return allowed, denied, inspected.denied()

    assert asyncio.run(scenario()) == (True, True, True)
    assert checks and all(thread != threading.get_ident() for thread in checks)


def test_gate_facade_has_the_async_methods():
    assert callable(Gate.allows) and callable(Gate.authorize)


def test_hashing_runs_off_the_event_loop():
    async def scenario():
        hashed = await Hash.make("correct horse")
        return await Hash.check("correct horse", hashed), await Hash.check("wrong", hashed), hashed

    matches, wrong, hashed = asyncio.run(scenario())
    assert matches is True and wrong is False and Hash.check("correct horse", hashed)


def test_a_validator_you_run_yourself_has_awaited_versions():
    from venom_validator import ValidationException

    async def scenario():
        failing = validator({"email": "not an email"}, {"email": "required|email"})
        passing = validator({"email": "ada@example.com"}, {"email": "required|email"})
        results = [await failing.fails(), await failing.passes(), await passing.validate()]
        with pytest.raises(ValidationException):
            await validator({}, {"email": "required"}).validate()
        return results

    assert asyncio.run(scenario()) == [True, False, {"email": "ada@example.com"}]


@pytest.fixture
def arrayCache(monkeypatch):
    from venom.cache import ArrayStore, Repository

    store = Repository(ArrayStore())
    monkeypatch.setattr(RateLimiter, "cacheResolver", staticmethod(lambda: store))
    return store


def test_rate_limiter_counts_the_same_awaited(arrayCache):
    sent = []

    async def send():
        sent.append("message")
        return "sent"

    async def scenario():
        results = [await RateLimiter.attempt("send:1", 2, send) for _ in range(3)]
        return (results, await RateLimiter.attempts("send:1"), await RateLimiter.remaining("send:1", 2),
                await RateLimiter.tooManyAttempts("send:1", 2), await RateLimiter.availableIn("send:1") > 0)

    results, attempts, remaining, tooMany, waiting = asyncio.run(scenario())
    assert results == ["sent", "sent", False] and sent == ["message", "message"]
    assert (attempts, remaining, tooMany, waiting) == (2, 0, True, True)
    assert RateLimiter.attempts("send:1") == 2

    runAsync(lambda: RateLimiter.clear("send:1"))
    assert RateLimiter.attempts("send:1") == 0
