"""Venom: Laravel for people who have never written Python.

The framework is importable from this one module: `from venom import Route, view, Auth`.
The database is not part of it. Models, migrations, seeders and factories come from the ORM
the app chose, under that ORM's own name (`from venomorm import Model`), so any ORM can take
its place (docs/design.md, section 16).
"""

# venom_validator has a Password rule too; `from venom import Password` is the reset broker from
# venom_auth, as the docs say, and the rule is imported from venom_validator
from venom_validator import (
    ImplicitRule,
    MessageBag,
    Rule,
    UploadedFile,
    ValidationException,
    ValidationRule,
    Validator,
)
from venom_auth import (
    Authenticatable,
    Authorizable,
    AuthenticationException,
    AuthorizationException,
    Gate,
    Hash,
    MustVerifyEmail,
    Password,
    Policy,
    Socialite,
)

from venom import ctx
from venom.auth import Auth
from venom.cache import Cache, cache
from venom.encryption import Crypt, DecryptException, EncryptException, Encrypter, decrypt, encrypt
from venom.cache.limiter import Limit, RateLimiter
from venom.queue import Bus, Job, Queue, dispatch, dispatchSync
from venom.storage import Storage
from venom.notifications import AnonymousNotifiable, MailMessage, Notifiable, Notification
from venom.contracts import ShouldBeUnique, ShouldBroadcast, ShouldBroadcastNow, ShouldQueue
from venom.broadcasting import (
    Broadcast,
    BroadcastException,
    BroadcastsEvents,
    Channel,
    InteractsWithSockets,
    PresenceChannel,
    PrivateChannel,
    broadcast,
)
from venom.events import Dispatchable, Event, event
from venom.console import Command
from venom.console.artisan import Artisan
from venom.console.scheduling import Schedule
from venom.support.arr import Arr, collect, data_fill, data_forget, data_get, data_set, head, last
from venom.support.carbon import Carbon, now, today
from venom.support.str import Str, Stringable
from venom.support.number import Number
from venom.support.sleep import Sleep
from venom.support.redis import Redis
from venom.auth.two_factor import Totp, TwoFactor, TwoFactorAuthenticatable, markPasswordConfirmed
from venom.support.benchmark import Benchmark
from venom.support.fluent import Fluent, fluent
from venom.support.uri import Uri
from venom.support.process import Process, ProcessFailedException, ProcessResult, ProcessTimedOutException
from venom.support.concurrency import Concurrency
from venom.translation import Lang, __, trans, trans_choice
from venom.support.collection import Collection
from venom.database.raw import DB
from venom.foundation.application import Application
from venom.foundation.context import Context, context
from venom.foundation.controller import Controller
from venom.foundation.provider import ServiceProvider
from venom.http.client import Http
from venom.http.resources import AnonymousResourceCollection, JsonResource, MissingValue, ResourceCollection
from venom.http.exceptions import HttpException, abort, abortIf, abortUnless
from venom.http.middleware import Middleware
from venom.http.request import Request
from venom.log import Log
from venom.mail import Address, Attachment, Content, Envelope, Headers, Mail, Mailable
from venom.validation import FormRequest, validator
from venom.http.response import Response, redirect, response
from venom.routing import Route
from venom.session import Session
from venom.support.config import config
from venom.support.decorators import private, protected, public
from venom.support.env import env
from venom.support.helpers import (
    DumpAndDie,
    dd,
    dump,
    e,
    literal,
    object_get,
    once,
    policy,
    secure_asset,
    secure_url,
    throw_if,
    throw_unless,
    transform,
    when,
    windows_os,
    app,
    app_path,
    asset,
    base_path,
    blank,
    config_path,
    database_path,
    filled,
    info,
    lang_path,
    logger,
    optional,
    public_path,
    report,
    request,
    rescue,
    resource_path,
    retry,
    storage_path,
    tap,
    to_route,
    value,
    with_,
    auth,
    back,
    bcrypt,
    class_basename,
    cookie,
    csrf_field,
    csrf_token,
    method_field,
    old,
    route,
    session,
    throw,
    url,
)
from venom.view import Fang, View, view
from venom.foundation.vite import Vite, ViteError

# HTTP, routing, maintenance mode and error handling parity (one block, for easy merges)
from venom.foundation.exceptions import Exceptions, Lottery
from venom.foundation.health import DiagnosingHealth
from venom.foundation.maintenance import PreventRequestsDuringMaintenance
from venom.http.cookies import Cookie
from venom.http.core_middleware import EncryptCookies, ValidateSignature
from venom.http.cors import HandleCors
from venom.http.exceptions import InvalidSignatureException
from venom.http.precognition import HandlePrecognitiveRequests
from venom.routing.url_generator import URL
from venom.support.helpers import report_if, report_unless

# Sanctum and Passport keep their tokens through VenomORM models, so they load on first use and
# an app on another ORM never imports them.
_TOKEN_NAMES = {"HasApiTokens", "HasPassportTokens", "Passport", "Sanctum"}

# The names that moved to the ORM package. `from venom import Model` says where they went.
_ORM_NAMES = {
    "Attribute", "BelongsTo", "BelongsToMany", "Blueprint", "Factory", "HasFactory", "HasMany",
    "HasManyThrough", "HasOne", "HasOneThrough", "Migration", "Migrator", "Model", "ModelNotFound",
    "MorphedByMany", "MorphMany", "MorphOne", "MorphTo", "MorphToMany", "Pivot", "Relation", "Schema", "Scope",
    "Seeder", "Sequence", "SoftDeletes", "fake",
}

# Batches, job middleware, Slack and Vonage notifications, and the console progress bar.
from venom.console.prompts import ProgressBar
from venom.support.parallel_testing import ParallelTesting
from venom.contracts import ShouldBeEncrypted
from venom.notifications.channels import SlackMessage, VonageMessage
from venom.queue import QueueBusy
from venom.queue.batching import Batch, Batchable, PendingBatch
from venom.queue.middleware import RateLimited, Skip, SkipIfBatchCancelled, ThrottlesExceptions, WithoutOverlapping


def __getattr__(name: str):
    if name in _TOKEN_NAMES:
        import venom_auth

        if name == "Passport":
            import venom.auth.passport_routes  # noqa: F401  (adds Passport.routes())
        value = getattr(venom_auth, name)
        globals()[name] = value
        return value
    if name in _ORM_NAMES:
        raise ImportError(
            f"{name} is not part of venom: it comes from the ORM. With VenomORM, Venom's default, write "
            f"`from venomorm import {name}` (pip install \"venom-framework[venomorm]\"). Any other ORM works the same "
            f"way, under its own name (docs/design.md, section 16). Without an ORM, `from venom import DB` "
            f"still runs raw SQL: DB.select('select * from users where id = ?', [1]).")
    raise AttributeError(f"module 'venom' has no attribute {name!r}")


__version__ = "0.0.29"

__all__ = [
    "FormRequest", "ImplicitRule", "MessageBag", "Rule", "UploadedFile", "ValidationException",
    "ValidationRule", "Validator", "validator",
    "Address", "Attachment", "Content", "Envelope", "Headers", "Log", "Mail", "Mailable",
    "Dispatchable", "Event", "ShouldBeUnique", "ShouldBroadcast", "ShouldBroadcastNow", "ShouldQueue", "event",
    "Broadcast", "BroadcastException", "BroadcastsEvents", "Channel", "InteractsWithSockets", "PresenceChannel", "PrivateChannel", "broadcast",
    "Cache", "Limit", "RateLimiter", "cache",
    "Bus", "Job", "Queue", "dispatch", "dispatchSync",
    "Storage",
    "AnonymousNotifiable", "MailMessage", "Notifiable", "Notification",
    "Application",
    "Artisan",
    "Schedule",
    "Http",
    "Sleep",
    "Redis",
    "Totp",
    "TwoFactor",
    "TwoFactorAuthenticatable",
    "markPasswordConfirmed",
    "Benchmark",
    "Fluent",
    "fluent",
    "Uri",
    "Process",
    "ProcessResult",
    "ProcessFailedException",
    "ProcessTimedOutException",
    "Concurrency",
    "JsonResource",
    "ResourceCollection",
    "AnonymousResourceCollection",
    "MissingValue",
    "Arr",
    "collect",
    "data_fill",
    "data_forget",
    "data_get",
    "data_set",
    "head",
    "last",
    "class_basename",
    "Carbon",
    "now",
    "today",
    "Str",
    "Stringable",
    "Lang",
    "__",
    "trans",
    "trans_choice",
    "Auth",
    "Authenticatable",
    "Authorizable",
    "AuthenticationException",
    "AuthorizationException",
    "Fang",
    "Vite",
    "ViteError",
    "Collection",
    "Command",
    "Context",
    "Controller",
    "DB",
    "Gate",
    "Hash",
    "Crypt",
    "DecryptException",
    "EncryptException",
    "Encrypter",
    "decrypt",
    "encrypt",
    "HttpException",
    "Middleware",
    "MustVerifyEmail",
    "Password",
    "Policy",
    "Request",
    "Response",
    "Route",
    "ServiceProvider",
    "Session",
    "Socialite",
    "View",
    "abort",
    "abortIf",
    "abortUnless",
    "auth",
    "back",
    "bcrypt",
    "config",
    "context",
    "cookie",
    "csrf_field",
    "csrf_token",
    "ctx",
    "env",
    "method_field",
    "old",
    "private",
    "protected",
    "public",
    "redirect",
    "response",
    "route",
    "session",
    "throw",
    "url",
    "DumpAndDie",
    "dd",
    "dump",
    "e",
    "literal",
    "object_get",
    "once",
    "policy",
    "secure_asset",
    "secure_url",
    "throw_if",
    "throw_unless",
    "transform",
    "when",
    "windows_os",
    "Number",
    "app",
    "app_path",
    "asset",
    "base_path",
    "blank",
    "config_path",
    "database_path",
    "filled",
    "info",
    "lang_path",
    "logger",
    "optional",
    "public_path",
    "report",
    "request",
    "rescue",
    "resource_path",
    "retry",
    "storage_path",
    "tap",
    "to_route",
    "value",
    "with_",
    "view",
    # HTTP, routing, maintenance mode and error handling parity
    "Cookie", "DiagnosingHealth", "EncryptCookies", "Exceptions", "HandleCors", "HandlePrecognitiveRequests",
    "InvalidSignatureException",
    "Lottery", "PreventRequestsDuringMaintenance", "URL", "ValidateSignature", "report_if", "report_unless",
    # Queues, notifications and console parity
    "Batch", "Batchable", "ParallelTesting", "PendingBatch", "ProgressBar", "QueueBusy", "RateLimited", "ShouldBeEncrypted", "Skip",
    "SkipIfBatchCancelled", "SlackMessage", "ThrottlesExceptions", "VonageMessage", "WithoutOverlapping",
]
