"""Two-factor authentication with an authenticator app (TOTP, RFC 6238), and recovery codes.

On the model:

    class User(Model, Authenticatable, TwoFactorAuthenticatable): ...

    user.enableTwoFactorAuthentication()          # makes a secret and recovery codes, not confirmed yet
    user.twoFactorQrCodeUrl()                     # otpauth://... for the authenticator app
    user.twoFactorQrCodeSvg()                     # the same as a QR code (needs the segno package)
    user.confirmTwoFactorAuthentication('123456') # the user typed a code from the app: now it is on
    user.hasEnabledTwoFactorAuthentication()
    user.recoveryCodes()
    user.disableTwoFactorAuthentication()

At login:

    if TwoFactor.required(credentials):
        return TwoFactor.challenge(request, remember=request.boolean('remember'))

The secret and the recovery codes are encrypted with the application key before they are saved.
"""

from __future__ import annotations

import base64
import contextvars
import hashlib
import hmac
import json
import secrets
import struct
import time
from typing import Any
from urllib.parse import quote
from venom.support.awaitable import teachOnWorkerThread

LOGIN_ID_KEY = "login.id"
LOGIN_REMEMBER_KEY = "login.remember"
LOGIN_STARTED_KEY = "login.started_at"
CHALLENGE_SECONDS = 600           # how long a visitor may take to type the code after the password

# The user found by TwoFactor.required(), kept for TwoFactor.challenge() in the same request
_pendingUser: contextvars.ContextVar[Any] = contextvars.ContextVar("venom_two_factor_pending_user", default=None)


class Totp:
    """Time-based one-time passwords: the six digits an authenticator app shows."""

    digits = 6
    period = 30                   # seconds one code lives
    window = 1                    # codes before and after the current one that still count

    @staticmethod
    def generateSecretKey(length: int = 32) -> str:
        """A new secret in base32, the form authenticator apps expect."""
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
        return "".join(secrets.choice(alphabet) for _ in range(length))

    @classmethod
    def codeAt(cls, secret: str, timestamp: float | None = None) -> str:
        counter = int((time.time() if timestamp is None else timestamp) // cls.period)
        padded = secret.upper().replace(" ", "")
        padded += "=" * (-len(padded) % 8)
        key = base64.b32decode(padded)
        digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
        offset = digest[-1] & 0x0F
        number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
        return str(number % (10 ** cls.digits)).zfill(cls.digits)

    @classmethod
    def currentCode(cls, secret: str) -> str:
        return cls.codeAt(secret)

    @classmethod
    def verify(cls, secret: str, code: Any, timestamp: float | None = None, window: int | None = None) -> bool:
        """True when the code is the current one, or one from the window around it."""
        return cls.matchingCounter(secret, code, timestamp, window) is not None

    @classmethod
    def matchingCounter(cls, secret: str, code: Any, timestamp: float | None = None,
                        window: int | None = None) -> int | None:
        """The time step the code belongs to, or None when it is wrong. Storing the step stops
        the same code from being used twice."""
        typed = "".join(character for character in str(code or "") if character.isdigit())
        if len(typed) != cls.digits or not secret:
            return None
        moment = time.time() if timestamp is None else timestamp
        steps = cls.window if window is None else window
        for step in range(-steps, steps + 1):
            try:
                expected = cls.codeAt(secret, moment + step * cls.period)
            except (ValueError, TypeError):
                return None
            if hmac.compare_digest(expected, typed):
                return int(moment // cls.period) + step
        return None

    @classmethod
    def qrCodeUrl(cls, issuer: str, account: str, secret: str) -> str:
        """The otpauth:// address an authenticator app reads from a QR code."""
        label = quote(f"{issuer}:{account}", safe="")
        return (f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer, safe='')}"
                f"&algorithm=SHA1&digits={cls.digits}&period={cls.period}")

    @staticmethod
    def qrCodeSvg(url: str, scale: int = 4) -> str:
        """The address as an SVG QR code. Needs the segno package: pip install segno."""
        try:
            import segno
        except ImportError as missing:
            raise RuntimeError(
                "Drawing a QR code needs the segno package. Install it with `pip install segno`, "
                "or show twoFactorQrCodeUrl() and the secret key so the user can type it in."
            ) from missing
        import io

        buffer = io.BytesIO()
        segno.make(url, error="m").save(buffer, kind="svg", scale=scale, border=2, xmldecl=False, svgns=True, nl=False)
        return buffer.getvalue().decode("utf-8")


class RecoveryCode:
    @staticmethod
    def generate() -> str:
        """A one-use code for when the phone is lost: ten characters, a dash, ten characters."""
        alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        halves = ["".join(secrets.choice(alphabet) for _ in range(10)) for _ in range(2)]
        return "-".join(halves)


def _encrypt(value: str) -> str:
    from venom.encryption import encrypt

    return encrypt(value)


def _decrypt(value: Any) -> str | None:
    from venom.encryption import decrypt

    if not value:
        return None
    return decrypt(value)


class TwoFactorAuthenticatable:
    """Add to the User model. Uses three columns: two_factor_secret, two_factor_recovery_codes
    and two_factor_confirmed_at (`venom install:two-factor` writes the migration)."""

    def twoFactorSecret(this) -> str | None:
        return _decrypt(getattr(this, "two_factor_secret", None))

    def hasEnabledTwoFactorAuthentication(this) -> bool:
        """On, and confirmed with a code from the app."""
        return bool(getattr(this, "two_factor_secret", None)) and getattr(this, "two_factor_confirmed_at", None) is not None

    def hasPendingTwoFactorAuthentication(this) -> bool:
        """A secret was made, and the user has not typed a first code yet."""
        return bool(getattr(this, "two_factor_secret", None)) and getattr(this, "two_factor_confirmed_at", None) is None

    def enableTwoFactorAuthentication(this, force: bool = False) -> "TwoFactorAuthenticatable":
        """Make a secret and recovery codes. Two-factor is on only after
        confirmTwoFactorAuthentication(). Keeps an existing secret unless forced."""
        if getattr(this, "two_factor_secret", None) and not force:
            return this
        this.two_factor_secret = _encrypt(Totp.generateSecretKey())
        this.two_factor_recovery_codes = _encrypt(json.dumps([RecoveryCode.generate() for _ in range(8)]))
        this.two_factor_confirmed_at = None
        this.save()
        return this

    def confirmTwoFactorAuthentication(this, code: Any) -> bool:
        """Turn two-factor on when the code from the authenticator app is right."""
        secret = this.twoFactorSecret()
        if not secret or not Totp.verify(secret, code):
            return False
        from venom.support.carbon import now

        this.two_factor_confirmed_at = now()
        this.save()
        return True

    def disableTwoFactorAuthentication(this) -> "TwoFactorAuthenticatable":
        this.two_factor_secret = None
        this.two_factor_recovery_codes = None
        this.two_factor_confirmed_at = None
        this.save()
        return this

    def verifyTwoFactorCode(this, code: Any) -> bool:
        """True for a right code that was not used before. A used code is refused for its
        30 seconds, so a code read over a shoulder cannot log a second person in."""
        secret = this.twoFactorSecret()
        if not secret:
            return False
        counter = Totp.matchingCounter(secret, code)
        if counter is None:
            return False
        try:
            from venom.cache import Cache

            key = this._usedCodeKey(secret)
            last = Cache.get(key)
            if last is not None and int(last) >= counter:
                return False
            seconds = Totp.period * (Totp.window + 2)
            # Two requests with the same code can both get this far; add() lets only one of them through
            if not Cache.add(f"{key}:{counter}", True, seconds):
                return False
            Cache.put(key, counter, seconds)
        except Exception:      # noqa: BLE001 - no cache configured: the code itself was still right
            pass
        return True

    def twoFactorCodeWasUsed(this, code: Any) -> bool:
        """True when verifyTwoFactorCode() refuses the code only because it was used already. Ask after a
        refusal, to tell the user to wait for the next code instead of calling a right one wrong."""
        secret = this.twoFactorSecret()
        counter = Totp.matchingCounter(secret, code) if secret else None
        if counter is None:
            return False
        try:
            from venom.cache import Cache

            last = Cache.get(this._usedCodeKey(secret))
        except Exception:      # noqa: BLE001 - no cache configured: no code is ever refused as used
            return False
        return last is not None and int(last) >= counter

    def _usedCodeKey(this, secret: str) -> str:
        return f"two_factor_used:{hashlib.sha256(f'{this.getKey()}|{secret}'.encode()).hexdigest()}"

    def recoveryCodes(this) -> list[str]:
        stored = _decrypt(getattr(this, "two_factor_recovery_codes", None))
        return list(json.loads(stored)) if stored else []

    def useRecoveryCode(this, code: Any) -> bool:
        """True when the code is one of the user's recovery codes. It is replaced, so it works once."""
        typed = str(code or "").strip()
        codes = this.recoveryCodes()
        for position, stored in enumerate(codes):
            if typed and hmac.compare_digest(stored, typed):
                codes[position] = RecoveryCode.generate()
                this.two_factor_recovery_codes = _encrypt(json.dumps(codes))
                this.save()
                return True
        return False

    def generateNewRecoveryCodes(this) -> list[str]:
        codes = [RecoveryCode.generate() for _ in range(8)]
        this.two_factor_recovery_codes = _encrypt(json.dumps(codes))
        this.save()
        return codes

    def twoFactorQrCodeUrl(this) -> str:
        from venom.support.config import config

        account = getattr(this, "email", None) or str(this.getKey())
        return Totp.qrCodeUrl(str(config("app.name") or "Venom"), str(account), this.twoFactorSecret() or "")

    def twoFactorQrCodeSvg(this, scale: int = 4) -> str:
        return Totp.qrCodeSvg(this.twoFactorQrCodeUrl(), scale)


class TwoFactor:
    """The login side: hold the login after the password until the code is typed."""

    @staticmethod
    def _guard(guard: str | None = None) -> Any:
        from venom.auth import currentAuth

        return currentAuth().guard(guard)

    @staticmethod
    def _session() -> Any:
        from venom.foundation.context import context

        return context().get("session")

    @classmethod
    def required(cls, credentials: dict[str, Any], guard: str | None = None) -> bool:
        """True when the credentials are right and that user has two-factor on. The user is then
        remembered for challenge(); nobody is logged in yet."""
        provider = cls._guard(guard).getProvider()
        user = provider.retrieveByCredentials(credentials) if provider is not None else None
        if user is None or not provider.validateCredentials(user, credentials):
            return False
        enabled = getattr(user, "hasEnabledTwoFactorAuthentication", None)
        if enabled is None or not enabled():
            return False
        _pendingUser.set(user)
        return True

    @classmethod
    def challenge(cls, request: Any, remember: bool = False, to: str | None = None) -> Any:
        """Keep the half-finished login in the session and send the visitor to the code form."""
        from venom.http.response import redirect

        user = _pendingUser.get()
        if user is None:
            raise RuntimeError("Call TwoFactor.required(credentials) first; it finds the user to challenge.")
        _pendingUser.set(None)
        session = request.session()
        session.put({LOGIN_ID_KEY: user.getAuthIdentifier(), LOGIN_REMEMBER_KEY: bool(remember),
                     LOGIN_STARTED_KEY: int(time.time())})
        return redirect(to or cls._routeUri("two-factor.login", "/two-factor-challenge"))

    @staticmethod
    def _routeUri(name: str, fallback: str) -> str:
        from venom.routing import Route

        route = Route.router.byName(name)
        if route is None:
            return fallback
        return route.uri if route.uri.startswith("/") else "/" + route.uri

    @classmethod
    def challengedUser(cls, request: Any, guard: str | None = None) -> Any:
        """The user who typed the right password and still owes a code, or None."""
        session = request.session()
        identifier = session.get(LOGIN_ID_KEY)
        started = int(session.get(LOGIN_STARTED_KEY) or 0)
        if identifier is None or time.time() - started > CHALLENGE_SECONDS:
            session.forget([LOGIN_ID_KEY, LOGIN_REMEMBER_KEY, LOGIN_STARTED_KEY])
            return None
        provider = cls._guard(guard).getProvider()
        return provider.retrieveById(identifier) if provider is not None else None

    @classmethod
    def attempt(cls, request: Any, code: Any = None, recoveryCode: Any = None, guard: str | None = None) -> bool:
        """Finish the login with a code from the app or a recovery code. True logs the user in."""
        user = cls.challengedUser(request, guard)
        if user is None:
            return False
        accepted = False
        if recoveryCode:
            accepted = user.useRecoveryCode(recoveryCode)
        elif code:
            accepted = user.verifyTwoFactorCode(code)
        if not accepted:
            return False
        session = request.session()
        remember = bool(session.pull(LOGIN_REMEMBER_KEY, False))
        session.forget([LOGIN_ID_KEY, LOGIN_STARTED_KEY])
        cls._guard(guard).login(user, remember)
        session.regenerate()
        return True


def passwordConfirmedAt(request: Any) -> int:
    return int(request.session().get("auth.password_confirmed_at") or 0)


def markPasswordConfirmed(request: Any) -> None:
    """Remember that the user just typed their password, for the password.confirm middleware."""
    request.session().put("auth.password_confirmed_at", int(time.time()))


# Async: in async code the calls that save the user or sign in are awaited, on a worker thread:
# `await user.confirmTwoFactorAuthentication(code)`, `await TwoFactor.attempt(request, code)`.

teachOnWorkerThread(TwoFactorAuthenticatable, ("enableTwoFactorAuthentication", "confirmTwoFactorAuthentication",
                                                "disableTwoFactorAuthentication", "verifyTwoFactorCode", "twoFactorCodeWasUsed",
                                                "useRecoveryCode", "generateNewRecoveryCodes"))
teachOnWorkerThread(TwoFactor, ("required", "challenge", "challengedUser", "attempt"))
