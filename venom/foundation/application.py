"""The application: knows the project folder, loads its routes, and serves them.

    app = Application(basePath)
    asgi = app.asgi()        # hand this to uvicorn

Route files are ordinary Python executed once at boot. routes/web.py gets the `web`
middleware group (sessions, CSRF); routes/api.py is prefixed /api and gets the `api` group,
exactly as Laravel's RouteServiceProvider does. Every request runs through the middleware
pipeline: global middleware, the route's groups, the route's own middleware, the controller's.
"""

from __future__ import annotations

import contextvars

import importlib
import inspect
import os
import runpy
import sys
import traceback
from pathlib import Path
from typing import Any, NoReturn

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request as StarletteRequest
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Mount
from starlette.routing import Route as StarletteRoute
from starlette.staticfiles import StaticFiles


from venom.database import Database, connectionResolver
from venom.database.raw import configureRawDatabase
from venom.foundation.context import Context
from venom.foundation.event_loop import ThreadLimit, blockingWatchFor, keepingContext
from venom.http.cookies import CookieJar
from venom.http.exceptions import NotFound, RecordNotFoundException
from venom.http.method_spoofing import MethodSpoofing
from venom.http.middleware import MiddlewareRegistry, Pipeline
from venom.http.request import Request
from venom.http.response import StreamedResponse
from venom.routing.route import Route, RouteDefinition
from venom.support.asynchronous import isAsync, runSync
from venom.support.awaitable import freshMissedAwaits, raiseMissedAwaits, syncCode
from venom.support.config import config, loadDefaults, loadFromFolder
from venom.support.env import loadEnv
from venom.view import setViewPaths
from venom.support.awaitable import awaitable

_current: "Application | None" = None


class Application:
    def __init__(this, basePath: str | os.PathLike) -> None:
        global _current
        this.basePath = Path(basePath).resolve()
        this.booted = False
        this.middleware = MiddlewareRegistry()
        this.sessions: Any = None
        # TestCase.actingAs(user, 'api'): who each guard that keeps no session answers with, and which came last
        this.actingUsers: dict[str, Any] = {}
        this.actingGuard: str | None = None
        this._pipelines: dict[int, Pipeline] = {}
        this._threadedPreparation: dict[int, bool] = {}
        this._threadLimit = ThreadLimit(None)
        from venom.foundation.exceptions import Exceptions

        this.exceptions = Exceptions()
        # withRouting(): which files hold the routes, and where the health check answers
        this.routing: dict[str, Any] = {"web": "routes/web.py", "api": "routes/api.py", "commands": "routes/console.py",
                                        "channels": "routes/channels.py", "health": "/up", "apiPrefix": "api",
                                        "then": None}
        this._usingCachedRoutes = False
        # Called with the app once the config is read, before anything is built from it
        this._afterLoadingConfig: list[Any] = []
        this._registerDefaultMiddleware()
        _current = this

    # Laravel 11's bootstrap/app.py ------------------------------------------------------------------

    @classmethod
    def configure(cls, basePath: str | os.PathLike) -> "Application":
        """Application.configure(basePath).withRouting(...).withMiddleware(...).withExceptions(...).create()"""
        return cls(basePath)

    def create(this) -> "Application":
        return this

    def withRouting(this, web: str | None = None, api: str | None = None, commands: str | None = None,
                    channels: str | None = None, health: str | None = "/up", apiPrefix: str = "api",
                    then: Any = None) -> "Application":
        """Route files and the health route: withRouting(web='routes/web.py', health='/up').
        health=None turns the health route off; `then` is called after the routes are loaded."""
        for key, value in (("web", web), ("api", api), ("commands", commands), ("channels", channels)):
            if value is not None:
                this.routing[key] = value
        this.routing["health"] = health
        this.routing["apiPrefix"] = apiPrefix
        this.routing["then"] = then
        return this

    def withMiddleware(this, callback: Any) -> "Application":
        """withMiddleware(lambda middleware: middleware.alias('subscribed', EnsureSubscribed))"""
        callback(this.middleware)
        return this

    def withExceptions(this, callback: Any) -> "Application":
        """withExceptions(lambda exceptions: exceptions.dontReport([PaymentDeclined]))"""
        callback(this.exceptions)
        return this

    # Maintenance mode and caches ---------------------------------------------------------------------

    def maintenanceMode(this) -> Any:
        from venom.foundation.maintenance import MaintenanceMode

        return MaintenanceMode(this.storagePath())

    def isDownForMaintenance(this) -> bool:
        """True after `venom down` until `venom up`. The scheduler and queue worker check it."""
        return this.maintenanceMode().active()

    def getCachedConfigPath(this) -> Path:
        return this.path("bootstrap", "cache", "config.json")

    def getCachedRoutesPath(this) -> Path:
        return this.path("bootstrap", "cache", "routes.json")

    def getCachedEventsPath(this) -> Path:
        return this.path("bootstrap", "cache", "events.json")

    def configurationIsCached(this) -> bool:
        return this.getCachedConfigPath().is_file()

    def routesAreCached(this) -> bool:
        return this.getCachedRoutesPath().is_file()

    def eventsAreCached(this) -> bool:
        return this.getCachedEventsPath().is_file()

    @classmethod
    def current(cls) -> "Application":
        if _current is None:
            raise RuntimeError("No application has been created yet.")
        return _current

    def path(this, *parts: str) -> Path:
        return this.basePath.joinpath(*parts)

    def appPath(this, *parts: str) -> Path:
        return this.path("app", *parts)

    def pathFor(this, kind: str, *parts: str) -> Path:
        """Where this app keeps a kind of class ([tool.venom.paths] in pyproject.toml, Laravel's
        folders by default): app.pathFor('models'), app.pathFor('views', 'home.fang.html')."""
        from venom.support.paths import pathFor

        return pathFor(kind, *parts, root=this.basePath)

    def moduleFor(this, kind: str, *names: str) -> str:
        """The dotted module of a kind of class: app.moduleFor('policies', 'PostPolicy')."""
        from venom.support.paths import moduleFor

        return moduleFor(kind, *names, root=this.basePath)

    def setLocale(this, locale: str) -> None:
        from venom.translation import Lang

        Lang.setLocale(locale)

    def getLocale(this) -> str:
        from venom.translation import Lang

        return Lang.getLocale()

    def currentLocale(this) -> str:
        return this.getLocale()

    def isLocale(this, locale: str) -> bool:
        return this.getLocale() == locale

    def routesPath(this, *parts: str) -> Path:
        return this.path("routes", *parts)

    def databasePath(this, *parts: str) -> Path:
        return this.path("database", *parts)

    def resourcePath(this, *parts: str) -> Path:
        return this.path("resources", *parts)

    def configPath(this, *parts: str) -> Path:
        return this.path("config", *parts)

    def publicPath(this, *parts: str) -> Path:
        return this.path("public", *parts)

    def storagePath(this, *parts: str) -> Path:
        return this.path("storage", *parts)

    # Boot ------------------------------------------------------------------------------------------

    def boot(this) -> "Application":
        global _current
        if this.booted:
            return this
        _current = this
        loadEnv(this.path(".env"))
        from venom.support.config import loadFromCache

        if not loadFromCache(this.getCachedConfigPath()):
            loadDefaults()
            loadFromFolder(this.configPath())
        for callback in this._afterLoadingConfig:
            callback(this)
        if str(this.basePath) not in sys.path:
            sys.path.insert(0, str(this.basePath))
        this._forgetOtherProjects()
        this._configureLogging()
        this._configureEvents()
        this._configureCache()
        this._configureStorage()
        setViewPaths([this.pathFor("views")], this.storagePath("framework", "views"))
        this._configureSessions()
        this._configureAuth()
        this._configureValidation()
        this._configureMail()
        this._configureQueue()
        this._configureNotifications()
        this._configureTranslation()
        this.middleware.configure(config("middleware"))
        Route.router.reset()
        Database.reset()
        configureRawDatabase(config("database"), this.basePath)
        this._pipelines = {}
        this._threadedPreparation = {}
        this.providers = this._loadProviders()
        for provider in this.providers:
            provider.register()
        this._loadRoutes()
        this._discoverListeners()
        for provider in this.providers:
            provider.boot()
        this.booted = True
        return this

    def _registerDefaultMiddleware(this) -> None:
        from venom.auth import middleware as authMiddleware
        from venom.auth.middleware import ALIASES
        from venom.foundation.maintenance import PreventRequestsDuringMaintenance
        from venom.http.core_middleware import EncryptCookies, StartSession, ValidateSignature, VerifyCsrfToken
        from venom.http.cors import HandleCors
        from venom.http.precognition import HandlePrecognitiveRequests

        this.middleware.group("web", [EncryptCookies, StartSession, VerifyCsrfToken])
        this.middleware.group("api", [])
        from venom.cache.limiter import ThrottleRequests

        this.middleware.alias(ALIASES)
        this.middleware.alias("csrf", VerifyCsrfToken)
        this.middleware.alias("throttle", ThrottleRequests)
        this.middleware.alias("signed", ValidateSignature)
        this.middleware.alias("encrypt.cookies", EncryptCookies)
        this.middleware.alias("precognitive", HandlePrecognitiveRequests)
        # Before routing, in this order: CORS answers preflights, then maintenance mode
        this.middleware.httpMiddleware = [HandleCors, PreventRequestsDuringMaintenance]
        # Laravel's order for the middleware it knows, wherever a route lists them
        this.middleware.priority([
            EncryptCookies, StartSession, VerifyCsrfToken, authMiddleware.Authenticate,
            authMiddleware.AuthenticateWithBasicAuth, ThrottleRequests, authMiddleware.Authorize,
        ])

    def _configureTranslation(this) -> None:
        from venom.translation import Lang, bootTranslation
        from venom.validation import useTranslatedMessages

        bootTranslation(this)
        Lang.translator.whenLocaleChanges(useTranslatedMessages)
        useTranslatedMessages()

    def _configureEvents(this) -> None:
        from venom.events import bootEvents

        bootEvents(this)

    def _discoverListeners(this) -> None:
        from venom.events import discoverForApplication

        discoverForApplication(this)

    def _configureLogging(this) -> None:
        from venom.log import bootLogging

        bootLogging(this)

    def _configureCache(this) -> None:
        from venom.cache import bootCache
        from venom.cache.limiter import RateLimiter

        bootCache(this)
        RateLimiter.reset()

    def _configureStorage(this) -> None:
        from venom.storage import bootStorage

        bootStorage(this)

    def _configureSessions(this) -> None:
        from venom.session import SessionManager
        from venom.support.sealed import applicationKeys

        settings = config("session")
        this.sessions = SessionManager(settings if isinstance(settings, dict) else {}, str(config("app.name") or "venom"),
                                       this.basePath, str(config("app.key") or ""),
                                       connectionResolver("The database session driver"), applicationKeys()[1:])

    def _configureAuth(this) -> None:
        from venom.auth import bootAuth

        bootAuth(this)

    def _configureValidation(this) -> None:
        from venom.validation import bootValidation

        bootValidation(this)

    def _configureQueue(this) -> None:
        from venom.queue import bootQueue

        bootQueue(this)

    def _configureNotifications(this) -> None:
        from venom.notifications import bootNotifications

        bootNotifications(this)

    def _configureMail(this) -> None:
        from venom.mail import bootMail

        bootMail(this)

    def _forgetOtherProjects(this) -> None:
        """Drop cached project packages (app, config, ...) that were imported from another folder,
        so two applications can boot in one process, as the test runner does."""
        projectPackages = ("app", "bootstrap", "config", "database", "routes", "public", "tests")
        for moduleName, module in list(sys.modules.items()):
            topLevel = moduleName.split(".", 1)[0]
            if topLevel not in projectPackages:
                continue
            moduleFile = getattr(module, "__file__", None)
            if moduleFile and this.basePath in Path(moduleFile).resolve().parents:
                continue
            del sys.modules[moduleName]
        importlib.invalidate_caches()
        _controllerInstances.clear()

    def _loadProviders(this) -> list:
        """The providers installed packages offer first (package discovery), then the ones
        bootstrap/providers.py lists, in load order. A package offers one through the
        `venom.providers` entry point; `dontDiscover = ['venomorm']` (or ['*']) in
        bootstrap/providers.py turns discovered ones off, as Laravel's dont-discover does."""
        listing = this.path("bootstrap", "providers.py")
        namespace = runpy.run_path(str(listing), run_name="bootstrap.providers") if listing.is_file() else {}
        listed = list(namespace.get("providers", []))
        providers = [providerClass(this) for providerClass in
                     discoverProviders(namespace.get("dontDiscover", []), listed)]
        for dotted in listed:
            providers.append(_importProvider(dotted)(this))
        return providers

    def _loadRoutes(this) -> None:
        if this.routesAreCached():
            from venom.foundation.caching import readJson, restoreRoutes

            restoreRoutes(readJson(this.getCachedRoutesPath()))
            this._usingCachedRoutes = True
        else:
            this._usingCachedRoutes = False
            web = this.path(this.routing["web"]) if this.routing.get("web") else None
            api = this.path(this.routing["api"]) if this.routing.get("api") else None
            if web is not None and web.is_file():
                with Route.middleware("web").group():
                    runpy.run_path(str(web), run_name="routes.web")
            if api is not None and api.is_file():
                with Route.prefix(this.routing.get("apiPrefix") or "").middleware("api").group():
                    runpy.run_path(str(api), run_name="routes.api")
        this._loadHealthRoute()
        this._loadChannelRoutes()
        this._loadConsoleRoutes()
        if callable(this.routing.get("then")):
            this.routing["then"](this)

    def _loadHealthRoute(this) -> None:
        """GET /up (withRouting(health=...)) answers 200 while the app is healthy."""
        health = this.routing.get("health")
        if not health:
            return
        from venom.foundation.health import HealthCheck

        Route.get(health, HealthCheck()).isInternal = True

    def _loadChannelRoutes(this) -> None:
        """routes/channels.py: who may listen on each broadcast channel, and POST /broadcasting/auth."""
        channels = this.path(this.routing["channels"]) if this.routing.get("channels") else None
        if channels is None or not channels.is_file():
            return
        from venom.broadcasting import manager as broadcaster

        broadcaster.registry.reset()
        runpy.run_path(str(channels), run_name="routes.channels")

        def authorizeChannel(request: Request):
            return broadcaster.auth(request)

        with Route.middleware("web").group():
            route = Route.match(["GET", "POST"], "/broadcasting/auth", authorizeChannel).name("broadcasting.auth")
            route.isInternal = True

    def _loadConsoleRoutes(this) -> None:
        """routes/console.py: Artisan closure commands and the Schedule."""
        from venom.console.artisan import Artisan
        from venom.console.scheduling import bootSchedule

        Artisan.reset()
        bootSchedule(this)
        console = this.path(this.routing["commands"]) if this.routing.get("commands") else None
        if console is not None and console.is_file():
            runpy.run_path(str(console), run_name="routes.console")

    # Serving -----------------------------------------------------------------------------------------

    def asgi(this) -> Starlette:
        this.boot()
        from venom.routing.route import expandUri

        # config('async.threads'): the worker thread pool for sync code, set only when the app asks
        this._threadLimit = ThreadLimit(config("async.threads"))
        # A route with optional parameters ({name?}) answers each of its shorter paths too.
        routes = [
            VenomRoute(path, this._endpoint(route), methods=route.methods,
                       name=route.routeName if index == 0 else None,
                       constraints=Route.router.constraintsFor(route), domain=route.domainPattern)
            for route in Route.router.routes
            for index, path in enumerate(expandUri(route.uri))
        ]
        # A local disk with `serve` on is served at its url, so storage:link is not needed in development
        from venom.storage import Storage

        for urlPath, disk in Storage.manager.servedDisks():
            if urlPath != "/":
                routes.append(Mount(urlPath, StaticFiles(directory=disk.path(), check_dir=False), name=f"disk.{disk.name}"))
        # Files in public/ are served as they are, the way a web server would in front of Laravel.
        if this.publicPath().is_dir():
            routes.append(PublicFiles(this.publicPath()))
        if Route.router.fallbackAction is not None:
            fallback = RouteDefinition(["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"], "/{path:path}",
                                       Route.router.fallbackAction, middlewares=["web"])
            routes.append(StarletteRoute(fallback.uri, this._endpoint(fallback), methods=fallback.methods))
        # Starlette's own debug page is off: Venom renders its teaching page from _serverError instead.
        # Forms post _method=PUT/PATCH/DELETE; MethodSpoofing routes them by that method, before routing.
        middleware = [Middleware(item, **this._httpMiddlewareOptions(item)) for item in this.middleware.httpMiddleware]
        middleware.append(Middleware(MethodSpoofing))
        return Starlette(debug=False, routes=routes, middleware=middleware,
                         exception_handlers={404: this._notFound, 405: this._notFound,
                                             Exception: this._serverError})

    def _httpMiddlewareOptions(this, item: Any) -> dict[str, Any]:
        from venom.foundation.maintenance import PreventRequestsDuringMaintenance

        options = dict(this.middleware.httpMiddlewareOptions.get(item, {}))
        if isinstance(item, type) and issubclass(item, PreventRequestsDuringMaintenance):
            options["application"] = this
            if "exclude" in options:
                options["exclude"] = list(item.exclude) + list(options["exclude"])
        return options

    def wsgi(this):
        """The same app for WSGI servers: Apache mod_wsgi, Passenger (cPanel's "Setup Python App"),
        gunicorn's sync workers, or plain CGI through public/index.cgi."""
        from venom.foundation.wsgi import WsgiAdapter

        return WsgiAdapter(this.asgi())

    def _endpoint(this, route: RouteDefinition):
        async def endpoint(incoming: StarletteRequest) -> Response:
            body = await incoming.body()
            if "api" in route.middlewares:
                # Routes from routes/api.py speak JSON: errors, validation and auth failures included.
                incoming.scope["venom.api"] = True
            request = Request(incoming.scope, body, incoming.path_params)
            cookies = CookieJar(request, this._cookieDefaults(request))
            terminable: list[Any] = []
            this._threadLimit.apply()
            with Context(request) as requestContext:
                requestContext.set("route", route)
                requestContext.set("cookies", cookies)
                this._bindAuth(request, cookies, requestContext)
                try:
                    if this._pipeline(route).isAsync:
                        # An async def action or middleware: the chain runs on the event loop.
                        result = await this._pipeline(route).runAsync(request, terminable)
                    else:
                        # The worker thread must see this request's Context, so it runs inside a copy of ours.
                        result = await run_in_threadpool(contextvars.copy_context().run, this._handle, route, request,
                                                         terminable)
                    response = _toResponse(result)
                    if isinstance(response, StreamedResponse):
                        response.body_iterator = keepingContext(response.body_iterator, requestContext)
                except Exception as error:
                    rendered = this._renderException(request, error)
                    if rendered is not None:
                        this._reportException(error, incoming)
                        response = rendered
                    elif NotFound.matches(error):
                        response = await this._notFound(incoming, error)
                    else:
                        this._reportException(error, incoming)
                        raise
                cookies.applyTo(response)
            if terminable:
                _scheduleTerminate(response, terminable, request)
            return response

        return endpoint

    def _cookieDefaults(this, request: Any = None) -> dict[str, Any]:
        sessions = this.sessions
        if sessions is None:
            return {}
        return {"path": sessions.path, "domain": sessions.domain, "secure": sessions.secureFor(request), "sameSite": sessions.sameSite}

    def _bindAuth(this, request: Request, cookies: CookieJar, requestContext: Context) -> None:
        from venom_auth.manager import RequestAuth, manager

        scope = RequestAuth(manager, request, None, cookies)
        for guardName, user in this.actingUsers.items():
            scope.guard(guardName).setUser(user)
        if this.actingGuard is not None:
            scope.shouldUse(this.actingGuard)
        requestContext.set("auth", scope)

    def _handle(this, route: RouteDefinition, request: Request, terminable: list[Any] | None = None) -> Any:
        """Inside the thread pool: middleware, then the action."""
        return this._pipeline(route).run(request, terminable)

    def _pipeline(this, route: RouteDefinition) -> Pipeline:
        key = id(route)
        if key not in this._pipelines:
            handler, controller = _resolveAction(route.action)
            names = list(this.middleware.globalMiddleware) + list(route.middlewares)
            names += list(getattr(controller, "middleware", []) or [])
            resolved = this.middleware.resolve(names)
            if route.excludedMiddlewares:
                excluded = {item for item, _parameters in this.middleware.resolve(route.excludedMiddlewares)}
                resolved = [(item, parameters) for item, parameters in resolved if item not in excluded]
            asyncDestination = None
            if _isAsyncAction(handler):
                asyncDestination = lambda request, route=route: this._respondAsync(route, request)  # noqa: E731
            this._pipelines[key] = Pipeline(resolved, lambda request, route=route: this._respond(route, request),
                                            asyncDestination, blockingWatchFor(route, handler))
        return this._pipelines[key]

    def _respond(this, route: RouteDefinition, request: Request) -> Any:
        """The action's result becomes a response before the middleware unwinds, as Laravel's router does:
        a view still sees the flash data StartSession ages away when it saves, and a validation or
        authorization failure is already a redirect or a 422 when StartSession saves the errors it flashed."""
        try:
            return _toResponse(this._invoke(route, request))
        except Exception as error:
            rendered = this._renderException(request, error)
            if rendered is None:
                raise
            this._reportException(error)
            return rendered

    def _invoke(this, route: RouteDefinition, request: Request) -> Any:
        from venom.foundation.context import context

        handler, _controller = _resolveAction(route.action)
        requestContext = context()
        try:
            _substituteBindings(route, request, handler, requestContext)
        except Exception as error:
            if not NotFound.matches(error):
                raise
            missing = route.missingCallback or _explicitMissing(route, error)
            if missing is None:
                raise
            from venom.foundation.exceptions import _call

            return _call(missing, request, error)
        if request.isPrecognitive():
            return this._validateOnly(handler, request, requestContext)
        kwargs = _injectArguments(handler, request, requestContext)
        return handler(**kwargs)

    def _validateOnly(this, handler: Any, request: Request, requestContext: Context) -> Response:
        """A precognitive request. Form requests validate while the arguments are resolved, as in
        Laravel, and the action is not entered. An action that validates inline is run as far as
        its first request.validate(), which ends it."""
        from venom.http.precognition import PrecognitionPassed, successResponse, validatesInline

        try:
            kwargs = _injectArguments(handler, request, requestContext)
            hasFormRequest = any(hasattr(argument, "validateResolved") for argument in kwargs.values())
            if not hasFormRequest and validatesInline(handler):
                handler(**kwargs)
        except PrecognitionPassed:
            pass
        return successResponse()

    # Async actions -----------------------------------------------------------------------------------

    async def _respondAsync(this, route: RouteDefinition, request: Request) -> Any:
        """_respond for an `async def` action, on the event loop. Exceptions are rendered the same way."""
        try:
            result = await this._invokeAsync(route, request)
            with syncCode():  # turning the result into a response is sync code, as a template is
                return _toResponse(result)
        except Exception as error:
            rendered = this._renderException(request, error)
            if rendered is None:
                raise
            this._reportException(error)
            return rendered

    async def _invokeAsync(this, route: RouteDefinition, request: Request) -> Any:
        """_invoke for an async action. Route model binding and form requests may query the database,
        so with route parameters or a form request they are resolved on a worker thread first."""
        from venom.foundation.context import context

        handler, _controller = _resolveAction(route.action)
        requestContext = context()
        freshMissedAwaits()
        if this._preparesOnThread(route, handler):
            finished, value = await runSync(this._prepareCall, route, request, handler, requestContext)
        else:
            with syncCode():  # nothing here queries, so the calls answer in place
                finished, value = this._prepareCall(route, request, handler, requestContext)
        if finished:
            return await _awaited(value)
        if request.isPrecognitive():
            from venom.http.precognition import PrecognitionPassed, successResponse

            try:
                await _awaited(handler(**value))
            except PrecognitionPassed:
                pass
            raiseMissedAwaits()
            return successResponse()
        result = await _awaited(handler(**value))
        # A call the action made without await never ran: fail loudly rather than answer as if it had
        raiseMissedAwaits()
        return result

    def _prepareCall(this, route: RouteDefinition, request: Request, handler: Any,
                     requestContext: Context) -> tuple[bool, Any]:
        """Everything _invoke does before it calls the action. (True, result) when the action is not
        entered: a missing model's callback, or a precognitive request already answered. (False,
        arguments) when it is."""
        try:
            _substituteBindings(route, request, handler, requestContext)
        except Exception as error:
            if not NotFound.matches(error):
                raise
            missing = route.missingCallback or _explicitMissing(route, error)
            if missing is None:
                raise
            from venom.foundation.exceptions import _call

            return True, _call(missing, request, error)
        if not request.isPrecognitive():
            return False, _injectArguments(handler, request, requestContext)
        from venom.http.precognition import PrecognitionPassed, successResponse, validatesInline

        try:
            arguments = _injectArguments(handler, request, requestContext)
        except PrecognitionPassed:
            return True, successResponse()
        hasFormRequest = any(hasattr(argument, "validateResolved") for argument in arguments.values())
        if hasFormRequest or not validatesInline(handler):
            return True, successResponse()
        return False, arguments

    def _preparesOnThread(this, route: RouteDefinition, handler: Any) -> bool:
        key = id(route)
        if key not in this._threadedPreparation:
            formRequest = any(isinstance(annotation, type) and annotation is not Request and issubclass(annotation, Request)
                              for annotation in _handlerAnnotations(handler).values())
            this._threadedPreparation[key] = formRequest or bool(route.parameterNames())
        return this._threadedPreparation[key]

    def _reportException(this, error: Exception, incoming: StarletteRequest | None = None) -> None:
        """Every exception goes to the handler, as Laravel's does; dontReport, callbacks and levels apply."""
        extra: dict[str, Any] = {}
        if incoming is not None:
            extra["url"] = str(incoming.url)
            extra["method"] = incoming.method
        try:
            # Reporting may run on the event loop's thread; its throttle, log and callbacks answer in place
            with syncCode():
                this.exceptions.reportException(error, extra)
        except Exception:  # noqa: BLE001  (a failing report callback must not hide the real error)
            pass

    def _renderException(this, request: Request, error: Exception) -> Response | None:
        """The exception's own render(), then withExceptions render callbacks, then the framework's."""
        from venom.auth.errors import renderException

        with syncCode():  # an error page is rendered in place, on whichever thread it happened
            custom = this.exceptions.renderUsingCallbacks(request, error)
            response = _toResponse(custom) if custom is not None else renderException(request, error)
            if response is None:
                return None
            return this.exceptions.applyRespond(response, error, request)

    async def _notFound(this, incoming: StarletteRequest, error: Exception) -> Response:
        status = getattr(error, "status_code", 404)
        message = "Not Found" if status == 404 else "Method Not Allowed"
        if NotFound.matches(error) and config("app.debug"):
            message = str(error)
        if _wantsJson(incoming):
            response: Response = JSONResponse({"message": message}, status_code=status)
        else:
            from venom.auth.errors import statusResponse

            response = statusResponse(status, message, error)
        return this.exceptions.applyRespond(response, error, incoming)

    async def _serverError(this, incoming: StarletteRequest, error: Exception) -> Response:
        """The 500 page, passed through the withExceptions respond() callbacks."""
        return this.exceptions.applyRespond(this._serverErrorPage(incoming, error), error, incoming)

    def _serverErrorPage(this, incoming: StarletteRequest, error: Exception) -> Response:
        """With APP_DEBUG on, the page that explains the error and how to fix it; otherwise a plain 500."""
        wantsJson = _wantsJson(incoming)
        if config("app.debug"):
            from venom.foundation.errors import errorPayload, renderErrorPage

            try:
                if wantsJson:
                    return JSONResponse(errorPayload(error, incoming), status_code=500)
                return HTMLResponse(renderErrorPage(error, incoming), status_code=500)
            except Exception:  # noqa: BLE001  (if the error page itself fails, the plain traceback still helps)
                text = "".join(traceback.format_exception(type(error), error, error.__traceback__))
                return PlainTextResponse(text, status_code=500)
        if wantsJson:
            return JSONResponse({"message": "Server Error"}, status_code=500)
        from venom.auth.errors import statusResponse

        return statusResponse(500, "Server Error", error)


def _wantsJson(incoming: StarletteRequest) -> bool:
    """JSON for API clients: a request under /api (or to an api route), or one that asks for JSON."""
    path = incoming.url.path
    return (bool(incoming.scope.get("venom.api")) or path == "/api" or path.startswith("/api/")
            or "application/json" in incoming.headers.get("accept", "")
            or "application/json" in incoming.headers.get("content-type", ""))


def _importProvider(dotted: str) -> type:
    """'app.Providers.AppServiceProvider' names a class the Laravel way. In Python that is the
    class AppServiceProvider inside the module app/Providers/AppServiceProvider.py, or a class
    re-exported from the app.Providers package. Both are accepted."""
    className = dotted.rsplit(".", 1)[-1]
    try:
        module = importlib.import_module(dotted)
        providerClass = getattr(module, className, None)
    except ModuleNotFoundError:
        packagePath = dotted.rsplit(".", 1)[0]
        module = importlib.import_module(packagePath)
        providerClass = getattr(module, className, None)
    if providerClass is None:
        raise ImportError(
            f"bootstrap/providers.py names {dotted}, but no class {className} was found there. "
            f"Expected app/{dotted.split('.', 1)[-1].replace('.', '/')}.py to define class {className}.")
    return providerClass


_controllerInstances: dict[Any, Any] = {}


def _resolveAction(action: Any) -> tuple[Any, Any]:
    if action is None:
        raise TypeError("This route has no action. Pass one, Route.get('/', handler), "
                        "or put @Route.get('/') directly above a function.")
    if isinstance(action, str) and "@" in action:
        # 'app.Http.Controllers.Auth.LoginController@login', Laravel's string form
        dotted, method = action.rsplit("@", 1)
        action = [_importProvider(dotted), method]
    if isinstance(action, (list, tuple)) and len(action) == 2:
        controller, method = action
        if isinstance(controller, type):
            instance = _controllerInstances.get(controller)
            if instance is None:
                instance = _controllerInstances[controller] = controller()
        else:
            instance = controller
        handler = getattr(instance, method, None)
        if handler is None:
            raise AttributeError(
                f"{type(instance).__name__} has no action named \"{method}\". "
                f"Add `def {method}(this, ...):` to the controller or fix the route.")
        return handler, instance
    if isinstance(action, type) and "__call__" in vars(action):
        # A single-action controller, like Laravel's __invoke: Route.get('/about', AboutController)
        instance = _controllerInstances.get(action)
        if instance is None:
            instance = _controllerInstances[action] = action()
        return instance.__call__, instance
    if callable(action):
        return action, None
    raise TypeError(f"Route action must be a callable, [Controller, 'method'] or 'module.Controller@method', got {action!r}.")


def discoverProviders(dontDiscover: list[str] | tuple[str, ...] = (), alreadyListed: list[str] = ()) -> list[type]:
    """The service providers installed packages register under the `venom.providers` entry
    point: venomorm offers venomorm.venom:DatabaseServiceProvider. A name in dontDiscover (the
    entry point's name, its distribution, or '*') skips it; one the app lists itself loads once."""
    from importlib.metadata import entry_points

    skipped = set(dontDiscover)
    if "*" in skipped:
        return []
    found = []
    for entryPoint in sorted(entry_points(group="venom.providers"), key=lambda point: point.name):
        distribution = getattr(getattr(entryPoint, "dist", None), "name", None)
        dotted = entryPoint.value.replace(":", ".")
        if entryPoint.name in skipped or distribution in skipped or dotted in skipped or dotted in alreadyListed:
            continue
        found.append(entryPoint.load())
    return found


def _injectArguments(handler: Any, request: Request, context: Context) -> dict[str, Any]:
    from venom import ctx

    kwargs: dict[str, Any] = {}
    try:
        signature = inspect.signature(handler)
    except (TypeError, ValueError):
        return kwargs
    for name, param in signature.parameters.items():
        if name == "this":
            continue
        annotation = param.annotation
        if isinstance(annotation, type) and annotation is not Request and issubclass(annotation, Request):
            # A FormRequest: built from the request and validated before the action is entered
            formRequest = annotation.createFrom(request) if hasattr(annotation, "createFrom") else annotation(
                request.scope, request.body, request.routeParams)
            if hasattr(formRequest, "validateResolved"):
                formRequest.validateResolved()
            kwargs[name] = formRequest
        elif annotation is Request or annotation is ctx.Request or name == "request":
            kwargs[name] = request
        elif annotation is Context or annotation is ctx.Context or name in ("context", "c"):
            kwargs[name] = context
        elif name in (context.get("boundModels") or {}):
            # Bound by _substituteBindings: an annotated model, Route.model or Route.bind
            kwargs[name] = context.get("boundModels")[name]
        elif name in request.routeParams and isinstance(annotation, type) and callable(
                getattr(annotation, "resolveRouteBinding", None)):
            # Route model binding: `def show(this, post: Post)` for /posts/{post} loads the Post or 404s.
            # Any class with resolveRouteBinding(value, field=None) works, whichever ORM it comes from.
            kwargs[name] = _bindModel(annotation, name, request.routeParams[name])
            bound = context.get("boundModels")
            if bound is None:
                bound = {}
                context.set("boundModels", bound)
            bound[name] = kwargs[name]
        elif name in request.routeParams:
            kwargs[name] = request.routeParams[name]
        elif name in _optionalParameters(context):
            # An optional route parameter that was left off: the action's default, or None.
            kwargs[name] = None if param.default is inspect.Parameter.empty else param.default
        elif isinstance(annotation, type) and issubclass(annotation, ctx._Injectable) and annotation.resolvable():
            kwargs[name] = annotation.resolve(context)
        elif param.default is not inspect.Parameter.empty:
            continue
        else:
            raise TypeError(
                f"Cannot resolve parameter \"{name}\" for {getattr(handler, '__qualname__', handler)}. "
                f"Type-hint it with a ctx type (request: ctx.Request) or match a route parameter.")
    return kwargs


def _isAsyncAction(handler: Any) -> bool:
    """An `async def` action: a function, controller method, invokable class or closure. An async
    generator action is one too; what it yields is streamed."""
    return isAsync(handler) or inspect.isasyncgenfunction(getattr(handler, "__func__", handler))


async def _awaited(value: Any) -> Any:
    while inspect.isawaitable(value):
        value = await value
    return value


def _optionalParameters(context: Context) -> list[str]:
    from venom.routing.route import optionalParameters

    route = context.get("route")
    return optionalParameters(route.uri) if route is not None else []


def _bindModel(modelClass: type, parameterName: str, value: Any) -> Any:
    found = modelClass.resolveRouteBinding(value)
    if found is None:
        raise RecordNotFoundException(modelClass.__name__, value)
    return found


def _toResponse(result: Any) -> Response:
    if isinstance(result, Response):
        return result
    if hasattr(result, "toResponse"):
        return result.toResponse()
    if result is None:
        return Response(status_code=200)
    if isinstance(result, (dict, list)):
        from venom.http.resources import VenomJsonResponse

        return VenomJsonResponse(result)
    if hasattr(result, "toArray") or hasattr(result, "toDict"):
        from venom.http.resources import VenomJsonResponse

        return VenomJsonResponse(result, status_code=201 if getattr(result, "wasRecentlyCreated", False) else 200)
    if isinstance(result, bytes):
        return Response(result)
    if inspect.isasyncgen(result) or hasattr(result, "__aiter__"):
        # An async generator (or any async iterator) is streamed, one chunk per item
        return StreamedResponse(result)
    if isinstance(result, tuple) and len(result) == 2:
        content, status = result
        response = _toResponse(content)
        response.status_code = int(status)
        return response
    return HTMLResponse(str(result))


@awaitable
class VenomRoute(StarletteRoute):
    """A Starlette route that also checks the route's domain and its where() constraints, so a
    request that fails them falls through to the next route, as Laravel's router does."""

    def __init__(this, path: str, endpoint: Any, *, methods: list[str] | None = None, name: str | None = None,
                 constraints: dict[str, str] | None = None, domain: str | None = None) -> None:
        import re

        from venom.routing.route import domainRegex

        super().__init__(path, endpoint, methods=methods, name=name)
        this.constraints = {parameter: re.compile(pattern) for parameter, pattern in (constraints or {}).items()}
        this.domainMatcher = domainRegex(domain) if domain else None

    def matches(this, scope: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        from starlette.routing import Match

        match, childScope = super().matches(scope)
        if match is Match.NONE:
            return match, childScope
        parameters = dict(childScope.get("path_params", {}))
        if this.domainMatcher is not None:
            headers = {name.decode("latin-1").lower(): value.decode("latin-1") for name, value in scope.get("headers", [])}
            host = headers.get("host", "").split(":", 1)[0]
            found = this.domainMatcher.fullmatch(host)
            if found is None:
                return Match.NONE, {}
            parameters.update(found.groupdict())
            childScope = {**childScope, "path_params": parameters}
        for parameter, pattern in this.constraints.items():
            if parameter in parameters and not pattern.fullmatch(str(parameters[parameter])):
                return Match.NONE, {}
        return match, childScope


def _handlerAnnotations(handler: Any) -> dict[str, Any]:
    """The action's parameter annotations, resolving string ones (from __future__ import annotations)."""
    try:
        signature = inspect.signature(handler, eval_str=True)
    except Exception:  # noqa: BLE001
        try:
            signature = inspect.signature(handler)
        except (TypeError, ValueError):
            return {}
    return {name: parameter.annotation for name, parameter in signature.parameters.items()}


def _substituteBindings(route: RouteDefinition, request: Request, handler: Any, requestContext: Context) -> None:
    """Laravel's SubstituteBindings: explicit bindings (Route.bind, Route.model) and implicit ones
    (a parameter type-hinted with a model), scoped to the parent model when the route asks."""
    from venom.foundation.exceptions import _call

    router = Route.router
    annotations = _handlerAnnotations(handler)
    fields = route.bindingFields
    bound: dict[str, Any] = dict(requestContext.get("boundModels") or {})
    parent: Any = None
    for name in route.parameterNames():
        if name not in request.routeParams:
            continue
        value = request.routeParams[name]
        bindingField = fields.get(name)
        if name in router.binders:
            resolved = _call(router.binders[name], value, route)
            if resolved is None:
                _raiseMissing(name, name, value)
        else:
            modelClass = router.models[name][0] if name in router.models else None
            annotation = annotations.get(name)
            if modelClass is None and isinstance(annotation, type) and callable(getattr(annotation, "resolveRouteBinding", None)):
                modelClass = annotation
            if modelClass is None:
                continue
            scoped = parent is not None and (route.scopeBindingsFlag is True
                                             or (route.scopeBindingsFlag is None and bindingField is not None))
            resolved = _resolveBinding(modelClass, name, value, bindingField, parent if scoped else None,
                                       route.withTrashedFlag)
        bound[name] = resolved
        parent = resolved
    requestContext.set("boundModels", bound)


def _resolveBinding(modelClass: type, name: str, value: Any, bindingField: str | None, parent: Any,
                    withTrashed: bool) -> Any:
    if parent is not None:
        found = _resolveChild(parent, modelClass, name, value, bindingField, withTrashed)
    elif withTrashed:
        found = _resolveWithTrashed(modelClass, value, bindingField)
    else:
        found = modelClass.resolveRouteBinding(value, bindingField) if bindingField else modelClass.resolveRouteBinding(value)
    if found is None:
        _raiseMissing(modelClass.__name__, name, value)
    return found


def _resolveChild(parent: Any, modelClass: type, name: str, value: Any, bindingField: str | None, withTrashed: bool) -> Any:
    """The child through the parent's relation, as Laravel's resolveChildRouteBinding does:
    /users/{user}/posts/{post:slug} looks the slug up in user.posts()."""
    childResolver = getattr(parent, "resolveChildRouteBinding", None)
    if callable(childResolver):
        return childResolver(name, value, bindingField)
    from venom.support.inflection import plural

    relationName = plural(name)
    relation = getattr(parent, relationName, None)
    if not callable(relation):
        raise AttributeError(f"Scoped binding needs {type(parent).__name__}.{relationName}() to find the {name}. "
                             f"Add the relation, or call withoutScopedBindings() on the route.")
    query = relation()
    if withTrashed and callable(getattr(query, "withTrashed", None)):
        query = query.withTrashed()
    column = bindingField or _routeKeyName(modelClass)
    return query.where(column, value).first()


def _resolveWithTrashed(modelClass: type, value: Any, bindingField: str | None) -> Any:
    softResolver = getattr(modelClass, "resolveSoftDeletableRouteBinding", None)
    if callable(softResolver):
        return softResolver(value, bindingField)
    queryMaker = getattr(modelClass, "query", None)
    query = queryMaker() if callable(queryMaker) else None
    if query is not None and callable(getattr(query, "withTrashed", None)):
        column = bindingField or _routeKeyName(modelClass)
        qualify = getattr(modelClass, "qualifyColumn", None)
        return query.withTrashed().where(qualify(column) if callable(qualify) else column, "=", value).first()
    return modelClass.resolveRouteBinding(value, bindingField) if bindingField else modelClass.resolveRouteBinding(value)


def _routeKeyName(modelClass: type) -> str:
    getter = getattr(modelClass, "getRouteKeyName", None)
    return getter() if callable(getter) else "id"


def _raiseMissing(modelName: str, parameterName: str, value: Any) -> NoReturn:
    error = RecordNotFoundException(modelName, value)
    error.parameterName = parameterName  # type: ignore[attr-defined]
    raise error


def _explicitMissing(route: RouteDefinition, error: Exception) -> Any:
    """The callback given to Route.model(name, Model, missing) for the parameter that was not found."""
    name = getattr(error, "parameterName", None)
    entry = Route.router.models.get(name) if name else None
    if entry is None or entry[1] is None:
        return None
    callback = entry[1]
    return lambda request, _error: callback(request)


def _scheduleTerminate(response: Response, instances: list[Any], request: Request) -> None:
    """terminate(request, response) on each middleware that has it, after the response is sent."""
    from starlette.background import BackgroundTasks

    def terminateAll() -> None:
        for instance in instances:
            try:
                instance.terminate(request, response)
            except Exception as error:  # noqa: BLE001  (the response is gone; report and carry on)
                from venom.support.helpers import report

                report(error)

    tasks = BackgroundTasks()
    if response.background is not None:
        tasks.add_task(response.background)
    awaited = [instance for instance in instances if isAsync(instance.terminate)]
    if awaited:
        # An `async def terminate` is awaited on the event loop, after the sync ones
        instances = [instance for instance in instances if instance not in awaited]

        async def terminateAllAsync() -> None:
            for instance in awaited:
                try:
                    await instance.terminate(request, response)
                except Exception as error:  # noqa: BLE001
                    from venom.support.helpers import report

                    report(error)

        tasks.add_task(terminateAll)
        tasks.add_task(terminateAllAsync)
    else:
        tasks.add_task(terminateAll)
    response.background = tasks


class PublicFiles(Mount):
    """public/ served at /, but only for files that exist, so Route.fallback still sees the rest."""

    def __init__(this, directory: Path) -> None:
        super().__init__("/", StaticFiles(directory=str(directory), check_dir=False), name="public")
        this.directory = Path(directory).resolve()

    def matches(this, scope: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        from starlette.routing import Match

        match, childScope = super().matches(scope)
        if match is Match.NONE:
            return match, childScope
        path = str(scope.get("path", ""))
        rootPath = str(scope.get("root_path", ""))
        if rootPath and path.startswith(rootPath):
            path = path[len(rootPath):]
        remaining = path.lstrip("/")
        try:
            target = (this.directory / remaining).resolve()
        except (OSError, ValueError):
            return Match.NONE, {}
        if remaining and this.directory in target.parents and target.is_file():
            return match, childScope
        return Match.NONE, {}
