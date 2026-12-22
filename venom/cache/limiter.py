"""Rate limiting on top of the cache: Laravel's RateLimiter, Limit, and the throttle middleware.

    RateLimiter.for_('api', lambda request: Limit.perMinute(60).by(request.user().id if request.user() else request.ip()))
    Route.middleware('throttle:api')
    Route.middleware('throttle:10,1')              # 10 attempts per 1 minute

    if RateLimiter.tooManyAttempts('send-message:' + user.id, 5):
        seconds = RateLimiter.availableIn('send-message:' + user.id)
    RateLimiter.attempt('key', 5, lambda: send(), 60)
"""

from __future__ import annotations

import hashlib
import time
from typing import Any, Callable

from starlette.responses import JSONResponse, Response

from venom.http.exceptions import HttpException
from venom.support.asynchronous import runSync
from venom.support.awaitable import awaitable


class Limit:
    def __init__(this, key: Any = "", maxAttempts: int = 60, decaySeconds: int = 60) -> None:
        this.key = key
        this.maxAttempts = maxAttempts
        this.decaySeconds = decaySeconds
        this.responseCallback: Callable[..., Any] | None = None

    @classmethod
    def perSecond(cls, maxAttempts: int, decaySeconds: int = 1) -> "Limit":
        return cls("", maxAttempts, decaySeconds)

    @classmethod
    def perMinute(cls, maxAttempts: int, decayMinutes: int = 1) -> "Limit":
        return cls("", maxAttempts, 60 * decayMinutes)

    @classmethod
    def perMinutes(cls, decayMinutes: int, maxAttempts: int) -> "Limit":
        return cls("", maxAttempts, 60 * decayMinutes)

    @classmethod
    def perHour(cls, maxAttempts: int, decayHours: int = 1) -> "Limit":
        return cls("", maxAttempts, 3600 * decayHours)

    @classmethod
    def perDay(cls, maxAttempts: int, decayDays: int = 1) -> "Limit":
        return cls("", maxAttempts, 86400 * decayDays)

    @classmethod
    def none(cls) -> "Unlimited":
        return Unlimited()

    def by(this, key: Any) -> "Limit":
        this.key = key
        return this

    def response(this, callback: Callable[..., Any]) -> "Limit":
        this.responseCallback = callback
        return this


class Unlimited(Limit):
    def __init__(this) -> None:
        super().__init__("", 10 ** 9, 60)


@awaitable
class RateLimiter:
    cacheResolver: Callable[[], Any] | None = None
    limiters: dict[str, Callable[[Any], Any]] = {}

    @classmethod
    def cache(cls) -> Any:
        from venom.cache import Cache

        return cls.cacheResolver() if cls.cacheResolver else Cache.store()

    @classmethod
    def for_(cls, name: str, callback: Callable[[Any], Any]) -> None:
        cls.limiters[name] = callback

    @classmethod
    def limiter(cls, name: str) -> Callable[[Any], Any] | None:
        return cls.limiters.get(name)

    @classmethod
    def reset(cls) -> None:
        cls.limiters = {}

    @classmethod
    def _key(cls, key: Any) -> str:
        return hashlib.sha1(str(key).encode("utf-8")).hexdigest()

    @classmethod
    def attempt(cls, key: Any, maxAttempts: int, callback: Callable[[], Any], decaySeconds: int = 60) -> Any:
        if cls.tooManyAttempts(key, maxAttempts):
            return False
        result = callback()
        cls.hit(key, decaySeconds)
        return result if result is not None else True

    @classmethod
    def tooManyAttempts(cls, key: Any, maxAttempts: int) -> bool:
        if cls.attempts(key) >= maxAttempts:
            if cls.cache().has(cls._key(key) + ":timer"):
                return True
            cls.resetAttempts(key)
        return False

    @classmethod
    def hit(cls, key: Any, decaySeconds: int = 60) -> int:
        store = cls.cache()
        hashed = cls._key(key)
        store.add(hashed + ":timer", int(time.time()) + decaySeconds, decaySeconds)
        added = store.add(hashed, 0, decaySeconds)
        hits = store.increment(hashed)
        if not added and hits == 1 and store.getStore().remainingSeconds(hashed) is None:
            # The counter expired after add() saw it, and the increment made a new one that never ends.
            # With an expiry it is the shared counter, and writing 1 would erase what others counted
            store.put(hashed, 1, decaySeconds)
        return hits

    @classmethod
    def increment(cls, key: Any, decaySeconds: int = 60, amount: int = 1) -> int:
        hits = cls.hit(key, decaySeconds)
        if amount > 1:
            hits = cls.cache().increment(cls._key(key), amount - 1)
        return hits

    @classmethod
    def attempts(cls, key: Any) -> int:
        return int(cls.cache().get(cls._key(key), 0) or 0)

    @classmethod
    def resetAttempts(cls, key: Any) -> bool:
        return cls.cache().forget(cls._key(key))

    @classmethod
    def remaining(cls, key: Any, maxAttempts: int) -> int:
        return max(0, maxAttempts - cls.attempts(key))

    @classmethod
    def retriesLeft(cls, key: Any, maxAttempts: int) -> int:
        return cls.remaining(key, maxAttempts)

    @classmethod
    def clear(cls, key: Any) -> None:
        cls.resetAttempts(key)
        cls.cache().forget(cls._key(key) + ":timer")

    @classmethod
    def availableIn(cls, key: Any) -> int:
        timer = cls.cache().get(cls._key(key) + ":timer")
        return max(0, int(timer) - int(time.time())) if timer else 0

    @classmethod
    def availableAt(cls, key: Any) -> int:
        return int(time.time()) + cls.availableIn(key)

    # Async: the same counting on the cache's async methods (Redis answers on its async client)

    @classmethod
    async def _attemptAsync(cls, key: Any, maxAttempts: int, callback: Callable[[], Any], decaySeconds: int = 60) -> Any:
        """`await RateLimiter.attempt('send:' + user.id, 5, sendMessage)`: an async callback is awaited."""
        from venom.support.asynchronous import awaitCall

        if await cls._tooManyAttemptsAsync(key, maxAttempts):
            return False
        result = await awaitCall(callback)
        await cls._hitAsync(key, decaySeconds)
        return result if result is not None else True

    @classmethod
    async def _tooManyAttemptsAsync(cls, key: Any, maxAttempts: int) -> bool:
        if await cls._attemptsAsync(key) >= maxAttempts:
            if await cls.cache()._hasAsync(cls._key(key) + ":timer"):
                return True
            await cls._resetAttemptsAsync(key)
        return False

    @classmethod
    async def _hitAsync(cls, key: Any, decaySeconds: int = 60) -> int:
        store = cls.cache()
        hashed = cls._key(key)
        await store._addAsync(hashed + ":timer", int(time.time()) + decaySeconds, decaySeconds)
        added = await store._addAsync(hashed, 0, decaySeconds)
        hits = await store._incrementAsync(hashed)
        if not added and hits == 1 and await runSync(store.getStore().remainingSeconds, hashed) is None:
            await store._putAsync(hashed, 1, decaySeconds)
        return hits

    @classmethod
    async def _incrementAsync(cls, key: Any, decaySeconds: int = 60, amount: int = 1) -> int:
        hits = await cls._hitAsync(key, decaySeconds)
        if amount > 1:
            hits = await cls.cache()._incrementAsync(cls._key(key), amount - 1)
        return hits

    @classmethod
    async def _attemptsAsync(cls, key: Any) -> int:
        return int(await cls.cache()._getAsync(cls._key(key), 0) or 0)

    @classmethod
    async def _resetAttemptsAsync(cls, key: Any) -> bool:
        return await cls.cache()._forgetAsync(cls._key(key))

    @classmethod
    async def _remainingAsync(cls, key: Any, maxAttempts: int) -> int:
        return max(0, maxAttempts - await cls._attemptsAsync(key))

    @classmethod
    async def _retriesLeftAsync(cls, key: Any, maxAttempts: int) -> int:
        return await cls._remainingAsync(key, maxAttempts)

    @classmethod
    async def _clearAsync(cls, key: Any) -> None:
        await cls._resetAttemptsAsync(key)
        await cls.cache()._forgetAsync(cls._key(key) + ":timer")

    @classmethod
    async def _availableInAsync(cls, key: Any) -> int:
        timer = await cls.cache()._getAsync(cls._key(key) + ":timer")
        return max(0, int(timer) - int(time.time())) if timer else 0


class ThrottleRequestsException(HttpException):
    def __init__(this, message: str = "Too Many Attempts.", headers: dict[str, str] | None = None) -> None:
        super().__init__(429, message, headers)


class ThrottleRequests:
    """`throttle:60,1` (attempts, minutes) or `throttle:api` (a named limiter)."""

    def handle(this, request: Any, next: Callable[[Any], Any], maxAttempts: Any = 60, decayMinutes: Any = 1, prefix: str = "") -> Any:
        if isinstance(maxAttempts, str) and not maxAttempts.isdigit() and RateLimiter.limiter(maxAttempts) is not None:
            return this._handleNamed(request, next, maxAttempts)
        limit = Limit(this._requestSignature(request, prefix), int(maxAttempts), int(float(decayMinutes) * 60))
        return this._handleLimits(request, next, [limit])

    def _handleNamed(this, request: Any, next: Callable[[Any], Any], name: str) -> Any:
        resolved = RateLimiter.limiter(name)(request)
        if isinstance(resolved, Response):
            return resolved
        limits = resolved if isinstance(resolved, (list, tuple)) else [resolved]
        prepared = []
        for position, limit in enumerate(limits):
            if isinstance(limit, Unlimited):
                continue
            key = limit.key if limit.key not in ("", None) else this._requestSignature(request, "")
            prepared.append(Limit(f"{name}:{position}:{key}", limit.maxAttempts, limit.decaySeconds).response(limit.responseCallback) if limit.responseCallback else Limit(f"{name}:{position}:{key}", limit.maxAttempts, limit.decaySeconds))
        return this._handleLimits(request, next, prepared)

    def _handleLimits(this, request: Any, next: Callable[[Any], Any], limits: list[Limit]) -> Any:
        for limit in limits:
            if RateLimiter.tooManyAttempts(limit.key, limit.maxAttempts):
                retryAfter = RateLimiter.availableIn(limit.key)
                if limit.responseCallback is not None:
                    return limit.responseCallback(request, this._headers(limit.maxAttempts, 0, retryAfter))
                raise ThrottleRequestsException(headers=this._headers(limit.maxAttempts, 0, retryAfter))
            RateLimiter.hit(limit.key, limit.decaySeconds)
        response = next(request)
        if limits and isinstance(response, Response):
            last = limits[-1]
            for name, value in this._headers(last.maxAttempts, RateLimiter.remaining(last.key, last.maxAttempts)).items():
                response.headers[name] = value
        return response

    def _headers(this, maxAttempts: int, remaining: int, retryAfter: int | None = None) -> dict[str, str]:
        headers = {"X-RateLimit-Limit": str(maxAttempts), "X-RateLimit-Remaining": str(remaining)}
        if retryAfter is not None:
            headers["Retry-After"] = str(retryAfter)
            headers["X-RateLimit-Reset"] = str(int(time.time()) + retryAfter)
        return headers

    def _requestSignature(this, request: Any, prefix: str) -> str:
        user = None
        try:
            user = request.user()
        except Exception:  # noqa: BLE001  (no auth on this route)
            user = None
        identifier = getattr(user, "id", None) if user is not None else None
        if identifier is None:
            host = request.header("host") or ""
            identifier = f"{host}|{request.ip() or ''}"
        return f"{prefix}{identifier}"


def tooManyRequestsResponse(request: Any, headers: dict[str, str]) -> Response:
    return JSONResponse({"message": "Too Many Attempts."}, status_code=429, headers=headers)


__all__ = ["Limit", "RateLimiter", "ThrottleRequests", "ThrottleRequestsException", "Unlimited", "tooManyRequestsResponse"]
