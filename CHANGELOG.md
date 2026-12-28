# Changelog

Every release of venom is listed here, newest first. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow
[Semantic Versioning](https://semver.org/). Releases live on the branch of their line
(`0.x`, `1.x`) and each one is tagged, so any version can be installed,
read and patched:

    pip install "venom-framework==0.0.5"
    git checkout v0.0.1

## [Unreleased]

## [1.0.0] - 2026-12-28

The first stable release. Everything documented keeps working in every 1.x release; the
[API stability page](https://venom.twelveai.app/docs/1.x/stability) says exactly what that covers.

### Security

- Values in the queue and the cache are signed with `APP_KEY`, and unsigned ones are refused, so writing to Redis or the
  `jobs` table no longer runs code in a worker. `APP_ACCEPT_UNSIGNED=true` accepts jobs queued by 0.x.
- The `cookie` session driver encrypts the cookie.
- `X-Forwarded-Host` is believed only when `TRUSTED_PROXIES` names the proxy.
- `Http.attach` never reads a string as a path. Pass a `Path` or an open file to send a file from disk.

### Added

- `deleteWhenMissingModels` on jobs, and `ttl` on a cache store.
- `APP_PREVIOUS_KEYS` is accepted for sessions, signed URLs, the queue and the cache.

### Changed

- **Breaking.** `route()`, `request.url()` and `request.fullUrl()` return absolute URLs. `route(name, params, False)` and
  `request.path` give the path.
- **Breaking.** `Cache.put()`, `add()` and `putMany()` without a time keep the item until it is removed.
- **Breaking.** A model in a queued job is stored as its class and key and read again by the worker.
- **Breaking.** A date without a timezone is in the app's timezone in the cache, the queue and signed URLs.
- `venom.Collection` behaves as `venomorm.Collection`, and `isinstance` accepts either.
- Session values keep their type.
- The Venom packages it asks for are the 1.x ones.
- Tested on Python 3.11 to 3.15.

### Fixed

- `Http.withDigestAuth()` answers the server's challenge, and `Http.maxRedirects()` is respected.
- `dispatchIf` and `dispatchUnless` return something that can be chained when nothing is dispatched.
- Locks work with a cache store of your own, and the `file` store applies the cache prefix.
- A `file` session on Windows is saved under heavy simultaneous use.
- A value kept in the database cache for a few seconds, and a database cache lock, could end up to one second
  early: the expiry was rounded down to a whole second. A lock could let a second holder in before its time was
  up. Expiry is rounded up now. The DynamoDB store had the same fault for values.

## [0.0.31] - 2026-12-22

### Fixed

- The `file` cache works under simultaneous requests on Windows. Writing a key that another request was reading
  failed with "PermissionError: [WinError 5] Access is denied", which turned rate-limited routes into a 500.
- `increment()` and `add()` on the `file` and `array` caches are atomic, and so are `file` locks. Simultaneous requests
  could lose counts, which let more requests past a rate limit than it allows, or both win the same `add()`.
- An increment on the `file` and `array` caches keeps the exact expiry. Each one cut up to a second off it, so a busy
  rate limit window ended early.
- The rate limiter counts requests that arrive together on every cache. When a request counted before the one that
  created the counter, it set the count back to 1.
- A two-factor code sent twice at the same moment is accepted once. Both requests could get through before.
- `increment()` and `add()` on the `database` cache are atomic: simultaneous requests could lose counts, or both win the
  same `add()`. Two requests putting the same new key no longer fail with a duplicate key error.
- `increment()` on the `redis` cache is atomic too. Whole numbers are now stored as plain text there; numbers written by
  an earlier version are still read. Update every server that shares the Redis at the same time, as an earlier version
  cannot read the new form.
- `cache:table` gives the `cache` and `cache_locks` tables their primary key. It was missing, so `add()` and
  `Cache.lock()` on the `database` cache could have several winners. Tables made earlier keep working, but need the key
  for that guarantee: empty both tables, then add it in a migration with `table.primary('key')` on each.
- Two requests saving the same new `database` session no longer fail when the `sessions` table has its primary key, which
  venom-orm leaves out before 0.0.14.
- A `file` session being saved can be read at the same time. The reader could find it empty, which logged the user out,
  and on Windows either request could fail with "Permission denied".

## [0.0.30] - 2026-12-22

### Changed

- `shouldSeed = True` on a test class runs `DatabaseSeeder` with `RefreshDatabase`. It was called `seed`, which clashed
  with the `seed()` method, so a type checker rejected every class using both `TestCase` and `RefreshDatabase`.
  `seed = True` still works when the tests run.

### Fixed

- `this.actingAs(user, 'api')` works with guards that keep no session. With `sanctum` it crashed with "'SanctumGuard'
  object has no attribute 'login'", and with `jwt` the requests that followed were refused with a 401.

## [0.0.29] - 2026-12-22

### Added

- `user.twoFactorCodeWasUsed(code)`: whether a two-factor code was refused only because it was used already.

### Changed

- The two-factor challenge page from `venom install:two-factor` says "You have already used that code. Wait for the
  next one in your app, then try again." for a code that was used, instead of "That code is not valid.", which sounded
  like a wrong secret. A used code is still refused.

## [0.0.28] - 2026-12-22

### Fixed

- `abort()` is typed `NoReturn` instead of `Any`, so a type checker knows a guard that aborts ends there.
  `if code is None: abort(422)` now narrows `code`, and Pyright and Pylance stop reporting
  `"update" is not a known attribute of "None"` on correct code. `abortIf` and `abortUnless` still return `None`.
  No change at runtime.
- `dd()` and `Benchmark.dd()` had the same mistake and are typed `NoReturn` too. A test now reads the whole framework
  for functions that always raise but are typed as if they return, and CI runs Pyright over `tests/typing`.

## [0.0.27] - 2026-12-22

### Changed

- Starlette is required as `>=0.40,<2`, so a future Starlette 2 cannot break Venom apps before it has been tested.
- `venom` no longer imports venom-validator's `Password` rule, which the venom-auth `Password` broker already
  shadowed. `from venom import Password` is the broker, as before and as the docs say; the rule is
  `from venom_validator import Password`.

### Fixed

- `password.confirm` compares whole seconds, as the confirmation time is stored, so a password confirmed
  late in a second no longer loses up to a second of its window.
- `tzdata` is installed on Windows, where `zoneinfo` has no time zone database of its own: Carbon and
  scheduled tasks in a time zone failed there with `ZoneInfoNotFoundError`.
- Two tests that failed outside a plain run: provider discovery when venom-ai is installed, and the
  RefreshDatabase test under pytest-xdist. CI runs on Linux, Windows and macOS.

## [0.0.26] - 2026-12-22

### Security

- `X-Forwarded-For`, `-Host` and `-Proto` are believed only from a trusted proxy. Anyone could send
  them before, so a visitor could choose their own `request.ip()` (getting around IP rate limits)
  or the host in `request.root()` and `url().current()`. By default loopback and private networks
  are trusted (nginx, Caddy, Docker); set `TRUSTED_PROXIES` to a list of addresses and ranges, `*`
  or `none`. `request.ip()` reads `X-Forwarded-For` from the right, past every trusted proxy.
- Session and XSRF cookies get the Secure flag on HTTPS requests when `secure` is left unset in
  `config/session.py`. `true` or `false` still wins. Apps generated before this release set
  `'secure': env('SESSION_SECURE_COOKIE', False)`; change it to `env('SESSION_SECURE_COOKIE')` for
  the new default.

- Sessions are never signed with an empty `APP_KEY`. Without a key, a signature is one anyone can
  compute, and with the `cookie` session driver a visitor could write their own session, logged-in
  user included. A missing key is now the same error encryption gives: run `venom key:generate`.
- CSRF checks are skipped only when `APP_ENV` is `testing` and a test runner (pytest, or Venom's
  `TestCase`) is running. A server left on `APP_ENV=testing` by mistake still checks every token.
- The CSRF check fails when no session is present, instead of letting the request through.

## [0.0.25] - 2026-12-21

### Added

- `venom.support.deprecation`: `@deprecated(since=..., removedIn=..., use=...)` for functions,
  methods, coroutines and classes, `deprecatedAlias()` for a renamed name, and `warnDeprecated()`
  for an option or argument. Each call warns with `VenomDeprecationWarning`, a `DeprecationWarning`,
  saying what to use instead and when the old name goes. This is how a public name leaves Venom
  from now on: deprecated for at least one minor release first.

## [0.0.24] - 2026-12-21

### Added

- A missing `await` shows in your editor as you type: installing Venom registers the `venom check:async` check with flake8 as `VEN001`, so editors that run flake8 (VS Code's Flake8 extension, PyCharm, Neovim) underline it. Findings now carry a column as well as a line.

## [0.0.23] - 2026-12-20

### Changed

- **Async works the way AdonisJS does it: one name for each call.** Inside async code you await the call you already know: `await Storage.get("report.csv")`, `await Cache.remember("stats", 60, build)`, `await Mail.to(user).send(Welcome(user))`, `await Auth.attempt(credentials)`, `await request.validate(rules)`, `await ProcessPodcast.dispatch(podcast).onQueue("audio")`. Everywhere else the same call runs sync, as it always has. The `...Async` names from 0.0.21 and 0.0.22 (`getAsync`, `validateAsync`, `dispatchAsync`, `broadcastAsync` and the rest) are gone: drop the `Async` and keep the `await`.
- "Inside async code" means an event loop runs in this thread. A sync controller, middleware or listener runs on a worker thread and keeps getting plain results, even in an app that serves async requests. Templates, error pages and the step that turns an action's result into a response (resources included) run as sync code, so `auth().user()` in a template or `request.user()` in a resource keeps working in an async action. `request.user()` itself is awaited in async code, like `auth().user()`.
- Every call that waits on something can be awaited: queues, chains and batches, events and broadcasting, mail (`send`, `queue`, `later`), notifications, cache and rate limiting, sessions, storage and uploads (`await request.file("avatar").store("avatars")`), the HTTP client, validation, auth, gates, hashing, password resets and two-factor, and raw SQL on `from venom import DB`. Auth, validation, batches and uploads run their sync call on a worker thread that sees the request's context; the others use their async drivers where there is one.
- A mail transport, notification channel, cache store, session store or queue connection of your own can be written as `async def send(...)` (or `get`, `put`, `push`...): async code awaits it and sync code runs it to the end.

### Added

- `MissingAwait`. Forgetting the await in async code is an error, never a silent bug: using what came back (`contents.decode()`, `if Cache.has("k"):`, `f"{Storage.size(path)}"`) raises it, naming the call, and a call whose result is dropped (`Cache.put("k", 1, 60)` with no await) raises it at the next await. An async action that leaves a call un-awaited fails its request with it, VenomORM's queries included.
- `venom check:async` reads the app's `async def` functions and lists the calls that do I/O without `await`, with the file and line, before the code runs.
- `runAsync()` takes a callable too, so its calls take their async path from sync code: `runAsync(lambda: Storage.get("report.csv"))`.
- `DB.cursor(sql)` on `from venom import DB`, for `for row in DB.cursor(sql)` and `async for` in async code.

### Upgrading

- Needs venom-orm 0.0.12 or later, which works the same way; `venom install:async` asks for both. Drop `Async` from the names you call (`await User.findAsync(1)` becomes `await User.find(1)`), then run `venom check:async` to find any call in async code still missing its `await`.

## [0.0.22] - 2026-12-20

### Added

- `from venom import DB` has the async methods: `selectAsync`, `selectOneAsync`, `scalarAsync`, `insertAsync`, `insertGetIdAsync`, `updateAsync`, `deleteAsync`, `statementAsync`, `affectingStatementAsync`, `unpreparedAsync`, `cursorAsync`, `transactionAsync` (a callback or `async with`), `beginTransactionAsync`, `commitAsync`, `rollBackAsync`, `transactionLevelAsync` and `disconnectAsync`. With VenomORM they run on its async drivers; on the built-in connections the queries run on a worker thread. Async transactions and cursors need VenomORM.

### Fixed

- `make:controller --api` in an async app writes `await request.validateAsync(...)`, so validation rules that query the database (`exists`, `unique`) no longer run on the event loop.

## [0.0.21] - 2026-12-20

Async for the whole framework, opt-in. An app that does not run `venom install:async` works exactly as before, and sync code keeps working in one that does.

### Added

- `venom install:async`: adds `venom-framework[async]` and the async driver extra for the app's database to `pyproject.toml` (and `requirements.txt`), installs them, writes `config/async.py`, and makes `make:controller`, `make:middleware`, `make:listener` and `make:job` write async classes (`--sync` for a sync one). It never changes code the app already has.
- `async def` actions and middleware run on the event loop; sync ones keep running on worker threads, and the two mix in one route. A middleware may offer `handleAsync` for async routes; `StartSession`, `EncryptCookies` and `VerifyCsrfToken` do.
- Streaming: an async generator returned from an action streams, plus `response().stream()` and `response().eventStream()` (server-sent events) with the new `StreamedResponse`.
- `Async` methods: the HTTP client (`Http.getAsync` and every verb, `Http.poolAsync`), cache and locks, `Redis.async_()`, sessions, mail, storage, queues (`dispatchAsync`, `pushAsync`; jobs with `async def handle` run), events (`Event.dispatchAsync`, async listeners) and notifications (`notifyAsync`, `Notification.sendAsync`). Native where an async library exists (httpx, redis.asyncio, aiosmtplib, aiofiles), on a worker thread otherwise.
- `request.validateAsync()` and `validateWithBagAsync()`.
- `venom.support.asynchronous`: `runSync`, `runAsync`, `awaitCall`, `isAsync`, `asyncEnabled`, `AsyncNotInstalled`.
- `config/async.py`: `threads` sets the worker thread pool, `warnBlockingMs` logs a warning naming the route when an async action holds the event loop, `pool` sizes the async database pool.
- Testing: `async def test_*` methods on `TestCase` (with `asyncSetUp` and `asyncTearDown`), and a pytest plugin that `venom test` loads for plain `async def` test functions.
- The `async` extra: `redis`, `aiosmtplib`, `aiofiles`.

## [0.0.20] - 2026-12-12

### Added

- Precognition: live validation from the front end. The `precognitive` middleware answers a request sent with the `Precognition: true` header by validating it and stopping: `204` with `Precognition-Success: true` when it passes, the usual `422` JSON when it does not. `Precognition-Validate-Only` limits the check to the fields named. A FormRequest is validated without the action being entered. `request.isPrecognitive()` and `request.isAttemptingPrecognition()` are available, tests have `withPrecognition()` and `assertSuccessfulPrecognition()`, and `venom install:precognition` writes a small browser helper to `public/js/precognition.js`.
- `venom lang:publish` copies the framework's language files (`auth`, `pagination`, `passwords`, `validation`) into `lang/en`, with `--existing` and `--force`. The framework now ships those lines itself, so `__('auth.failed')` works in a new application, and a line in your own file wins over the built-in one. Validation messages are read from `lang/<locale>/validation.py`.
- Interactive prompts in `venom.prompts`, after Laravel Prompts: `text`, `textarea`, `password`, `confirm`, `select`, `multiselect`, `suggest`, `search`, `multisearch`, `pause`, `spin`, `progress`, `table`, `form` and the `note`, `info`, `warning`, `error`, `alert`, `intro` and `outro` messages. They are drawn in place on a terminal and fall back to plain questions without one. A command has `this.text`, `this.select`, `this.multiselect`, `this.suggest`, `this.search`, `this.spin` and the rest.
- Tests answer the new prompts with `expectsQuestion`, `expectsConfirmation`, `expectsChoice` and the new `expectsSearch`. `Prompt.fake([...keys])` plays key presses.
- `venom test` runs the application's tests, with `--filter` and `--stop-on-failure`. `venom test --parallel` runs them in several processes (`pip install "venom-framework[parallel]"`), each with a test database of its own, created and migrated on first use. `--processes=N` sets how many and `--recreate-databases` starts them afresh. `ParallelTesting` has `token()` and the `setUpProcess`, `setUpTestCase`, `setUpTestDatabase`, `tearDownTestCase` and `tearDownProcess` hooks.
- Model broadcasting: a model with the `BroadcastsEvents` mixin broadcasts its own `created`, `updated`, `deleted`, `trashed` and `restored` events. `broadcastOn(event)` names the channels, and a model in that list stands for its own private channel. `broadcastAs` and `broadcastWith` change the name and the payload, `Broadcast.channel(Post, callback)` authorizes a model's channel, and `broadcastCreated()` and its siblings send one by hand. Broadcasts wait for an open transaction to commit. Needs venom-orm 0.0.10.
- The logged-in user is typed as your own model: `venom model:types` writes a stub naming the model of the default guard, so `auth().user()`, `request.user()` and `Auth.user()` read as that model in an editor and under mypy. The package ships `py.typed`.

### Changed

- `make:auth` and the starter kit write routes that only show a view with `Route.view()`.
- The generated login and password controllers read their messages with `__()`, so a published `auth.py` or `passwords.py` changes them.
- `expectsChoice(question, answer, choices)` checks that the choices offered are the ones listed, as Laravel does. Pass `strict=True` to check their order too.

## [0.0.19] - 2026-12-12

### Changed

- The error pages are set in the Outfit font: the page shown with `APP_DEBUG` on, and the plain status pages visitors see. Source code and file paths stay in a monospace font. The font is loaded from Google Fonts; without a connection the pages use the system's own font.

## [0.0.18] - 2026-12-12

### Added

- The error page shown while `APP_DEBUG` is on has a new layout, close to Laravel's: the exception and its message at the top, the request beside a 500 badge, then the stack as a list of frames on the left with the source of the chosen frame on the right. Every frame can be opened, the framework's too. The page has a light and a dark look, and a "Copy as Markdown" button for pasting the error into an issue.
- A "Likely problem" box sits under every error. It now also covers Python's everyday mistakes: a value that is `None`, a name that is not defined, a call with the wrong arguments, something called that is not a function, an attribute that does not exist, a list read past its end, a missing file, a refused path and a division by zero.
- A PHP function in a Fang template, such as `implode()` or `strlen()`, is named for what it is, with the Python to write in its place.
- An error inside a Fang template shows the template's own lines in the stack, with the failing line marked.
- Your own error pages: `resources/views/errors/404.fang.html`, `500.fang.html` and so on are used when they exist, as in Laravel. They receive `status`, `title`, `message` and `exception`. A broken error view falls back to the built-in page.
- The log entry of an unhandled exception carries a `likely_problem` line when Venom recognises the error, so the cause can be read in production, where the page says nothing.

### Changed

- With `APP_DEBUG` off, the 500 page and the router's 404 and 405 pages are the same plain "status | words" page the other HTTP errors already had, in place of a bare heading.
- The address on the error page hides the values of secret-looking query fields (`password`, `token`, `key` and the like), and so does the query table.
- File paths on the error page are relative to the application that is running, also when the server was started from another folder.

### Fixed

- In tests, `actingAs`, `withSession` and `withCookie` work after a request has been made. A response sets the session cookie again, and the test client then held two cookies with one name and stopped with `CookieConflict`, so a test could not sign in as a second user. The test client now keeps one cookie per name.

## [0.0.17] - 2026-12-12

### Changed

- HTML pages are faster in production. After `venom view:cache` (part of `venom optimize`), templates are read once per process and no longer checked for changes on every render, the way cached config and routes already work. `venom view:clear` (part of `venom optimize:clear`) goes back to checking. With `APP_DEBUG` on, templates are always checked, so nothing changes while developing. `config('view.check_timestamps')` set to True or False overrides all of it. Run `venom optimize` again on each deploy, as before.
- The clean-up of expired session files no longer slows a busy site down. Only one request sweeps the folder at a time, a request that finds a sweep running skips its turn, and the sweep itself reads the folder more cheaply.
- A session file is written without first asking whether its folder exists.
- Printing a date (`{{ $user->created_at }}`) is faster: the default `Y-m-d H:i:s` form is built directly.
- Needs venom-fang 0.0.6. With venom-orm 0.0.9, reading models and their attributes is faster too.

## [0.0.16] - 2026-12-12

### Added

- Two-factor authentication. `venom install:two-factor` writes the controllers, views, migration and routes; the `TwoFactorAuthenticatable` mixin gives the user model `enableTwoFactorAuthentication()`, `confirmTwoFactorAuthentication()`, `recoveryCodes()` and the rest; `TwoFactor.required()`, `TwoFactor.challenge()` and `TwoFactor.attempt()` add the code step to login. Codes follow the TOTP standard, work once, and the secret and recovery codes are stored encrypted. The `two-factor` extra installs the QR code drawer.
- Password confirmation: the `password.confirm` middleware, `Auth.confirmPasswordRoutes()`, `markPasswordConfirmed()` and the `auth.password_timeout` setting.
- `Process`: run other programs with `run`, `start`, `pool`, `concurrently` and `pipe`; options `path`, `timeout`, `forever`, `env`, `input` and `quietly`; `Process.fake()` and assertions for tests.
- `Concurrency.run()` and `Concurrency.defer()` with `thread`, `process` and `sync` drivers.
- `Sleep`, `Benchmark`, `Fluent` (and the `fluent()` helper) and `Uri`.
- The `Redis` object: any Redis command as a method, `connection()`, `pipeline()`, `transaction()`, `subscribe()` and `psubscribe()`.
- The `memcached` cache store, on a built-in client with nothing to install, and the `dynamodb` cache store (the `dynamodb` extra installs boto3).
- The `sqlsrv` extra, which installs VenomORM's SQL Server driver.

### Changed

- The login controller `make:auth` writes checks `TwoFactor.required()` first. An app without two-factor authentication behaves as before.

## [0.0.15] - 2026-12-11

### Added

- `@vite(['resources/css/app.css', 'resources/js/app.js'])` writes the page's `<script>` and `<link>` tags for the files Vite builds. While `npm run dev` runs the tags point at the dev server (read from `public/hot`), so a saved file shows at once; after `npm run build` they point at the hashed files in `public/build/manifest.json`, with stylesheets and module preloads for everything an entry imports.
- `venom install:starter-kit` writes login, registration, password reset, a dashboard and a profile page (name, email, password, delete account), styled with Tailwind through Vite, with five form components. It adds Tailwind to `package.json`, `vite.config.js` and `resources/css/app.css`.
- The `Vite` object: `Vite.asset()`, `isRunningHot()`, `manifestHash()`, `useBuildDirectory()`, `useHotFile()`, `useManifestFilename()`, `withEntryPoints()`, `useCspNonce()` / `cspNonce()`, `useScriptTagAttributes()`, `useStyleTagAttributes()` and `reactRefresh()` (`@viteReactRefresh`). A missing build or entry raises `ViteError` with the command to run.
- `this.withoutVite()` in a test makes `@vite` write nothing, so pages render without a build.
- Fang's `@session`, `@lang`, `@choice`, `@js` and `<x-dynamic-component>` work in every view: the session, the translator and the component folders are connected.

### Changed

- The `guest` middleware sends a logged-in user to the route named `dashboard`, then `home`, then `/home`.
- `make:auth` writes no `sessions` migration when a migration of the project creates that table already.
- Requires `venom-fang>=0.0.5`.

## [0.0.14] - 2026-12-11

### Added

- `[tool.venom.paths]` in `pyproject.toml` moves any kind of class: models, controllers, policies, migrations, seeders, factories, views, listeners, commands, tests and the rest. Every folder keeps Laravel's default until you set it. `venom make:*` writes there, generated imports follow it, and Venom finds the classes there again: policy guessing, the default User model, `Auth.routes()` controllers, listener discovery and `event:cache`, console command discovery, `tinker`, `this.seed()` and the view paths.
- Stubs get `{{ modelsModule }}`, `{{ controllersModule }}` and a `{{ <kind>Module }}` placeholder for every kind, so a published stub can import from the moved folders too.
- `app.pathFor(kind)` and `app.moduleFor(kind, *names)` answer where a kind lives, and `venom.support.paths` does the same without an application.
- `make:controller` writes the base `Controller` when the controllers folder has none yet.
- A table that cannot work is refused with a clear message: an unknown kind, a folder outside the project, or an imported kind whose folder name is not a Python identifier.

### Changed

- Requires `venom-orm>=0.0.7`, which reads the same table for migrations, seeders, factories and models.

## [0.0.13] - 2026-12-10

### Changed

- VenomORM (`venom-orm`) is installed with the framework, as Eloquent is with Laravel: `pip install venom-framework` is enough. The `venomorm` extra still works, and an app that uses another ORM can still leave VenomORM out with `dontDiscover = ['venomorm']`.

## [0.0.12] - 2026-12-10

### Fixed

- `venom-framework` depends on `httpx`. Starlette's test client needs it, so in a fresh environment the tests of a new app failed to start with "The starlette.testclient module requires the httpx2 package".

## [0.0.11] - 2026-12-10

### Added

- Routing: parameter constraints (`where`, `whereNumber`, `whereAlpha`, `whereAlphaNumeric`, `whereUuid`, `whereUlid`, `whereIn`, `Route.pattern`), custom binding keys (`{post:slug}`) and scoped bindings, `Route.bind`, `Route.model`, `missing()`, `withTrashed()`, subdomain routing with `Route.domain`, `Route.controller` groups, `withoutMiddleware`, singleton resources, shallow and scoped resources, `permanentRedirect`, `Route.current()` and the current route helpers.
- Signed URLs: `URL.signedRoute`, `URL.temporarySignedRoute`, `hasValidSignature` and the `signed` middleware. `URL.defaults`.
- Middleware priority, terminable middleware, CORS (`HandleCors`, `config/cors.py`), encrypted cookies (`EncryptCookies`) and the `Cookie` facade.
- The `/up` health route, maintenance mode (`venom down`, `venom up`, secret bypass, pre-rendered page) and `config:cache`, `route:cache`, `event:cache`, `optimize` and their `:clear` commands.
- `Application.configure(...).withRouting().withMiddleware().withExceptions().create()` and the exception settings (`report`, `render`, `respond`, `dontReport`, `level`, `context`, `throttle`, `dontReportDuplicates`); `report_if` and `report_unless`.
- Queues: job batches (`Bus.batch`), job middleware (`WithoutOverlapping`, `RateLimited`, `ThrottlesExceptions`, `Skip`), `timeout`, `failOnTimeout`, `maxExceptions`, `ShouldBeEncrypted`, `queue:monitor`, `queue:prune-failed`, `queue:prune-batches` and an SQS driver (`venom-framework[sqs]`).
- Slack and Vonage notifications, a Slack log channel, a Redis session driver, SFTP, FTP, scoped and read-only disks (`venom-framework[sftp]`).
- Generators: `make:cast`, `make:observer`, `make:rule`, `make:provider`, `make:channel`, `make:exception`, `make:enum`, `make:interface`, `make:class`, `make:trait`, `make:scope`; `vendor:publish`, `stub:publish`, `Artisan.call` and the console prompts.
- Testing: database assertions, `DatabaseMigrations` and `DatabaseTransactions`, `this.artisan(...)` expectations, `mock`, `partialMock` and `spy`, time travel, request builders, auth and JSON assertions, and `Exceptions.fake()`.

### Changed

- Needs venom-orm 0.0.6 or later, whose changes are in [its release notes](https://venom.twelveai.app/docs/0.x/package-releases#venom-orm-0-0-6).
- Cookies set by the app are encrypted in the `web` group. Cookies written before this release are read as absent once, then set again.
- Files in `public/` are served only when they exist, so `Route.fallback` handles every other unmatched URL.
- A queued job is stopped after 60 seconds unless it sets `timeout` (Laravel's worker default). Set `timeout = 0` on a job that may run longer.
- `ThrottlesExceptions(maxAttempts, decaySeconds)` takes its window in seconds, as in Laravel 12; `backoff()` stays in minutes.

### Fixed

- `Bus.assertBatched`, `Bus.assertBatchCount` and `Bus.assertNothingBatched` work on the facade after `Bus.fake()`.
- SFTP disks accept Ed25519 and ECDSA keys, not only RSA.
- `this.seed()` in tests honours `WithoutModelEvents`.
- The `DB` facade has `listen`, `afterCommit`, `disconnect` and `reconnect`.

## [0.0.10] - 2026-12-10

### Added

- `this.authorize('update', post)` and `this.authorizeForUser(user, 'update', post)` on the base `Controller`, as Laravel's AuthorizesRequests. A denied check becomes a 403 response.
- `@can`, `@cannot` and `@canany` in Fang templates, with their `@else...` forms, answered by the Gate (venom-fang 0.0.4).
- `user.can()`, `user.cannot()`, `user.cant()` and `user.canAny()` on every `Authenticatable` user (venom-auth 0.0.5). `Authorizable` is exported from `venom`.

### Changed

- Needs venom-fang 0.0.4 and venom-auth 0.0.5 or later.

## [0.0.9] - 2026-12-10

### Added

- `venom serve` sets `VENOM_DEV_SERVER=1` while it reloads, so packages can refresh generated development files on each reload. VenomORM 0.0.5 uses it to keep model types up to date.

### Changed

- The database extras need venom-orm 0.0.5 or later.

## [0.0.8] - 2026-12-10

### Added

- `venom model:types`, from venom-orm 0.0.4: type stubs for your models in a hidden `.venom/types` folder, so your editor knows their columns and relationships and flags a name a model does not have. Opt-in; nothing is written until it runs.

### Changed

- The database extras need venom-orm 0.0.4 or later.

## [0.0.5] - 2026-12-10

### Added

- Encryption: `Crypt.encrypt` / `decrypt` (any JSON value), `Crypt.encryptString` / `decryptString`, the
  `encrypt()` and `decrypt()` helpers, `Encrypter` and `ctx.Crypt`. AES-256-CBC with an HMAC by default
  (AES-128-CBC, AES-256-GCM and AES-128-GCM through `config('app.cipher')`), under `APP_KEY`, with
  `APP_PREVIOUS_KEYS` for key rotation. The payload is Laravel's, so `encryptString` values move between
  a Laravel app and a Venom app that share a key. Adds the `cryptography` package as a dependency.

### Fixed

- Editors and type checkers see each `ctx` type as the object it injects: `auth: ctx.Auth` knows
  `auth.user()`, `ctx.Db` knows `db.table()`. They reported "Attribute user is unknown". The run-time
  marker classes moved to `venom.ctx_markers`.
- The `DB` facade's methods (`select`, `table`, `transaction`, ...) are written out, so editors know them.
- `Carbon.add(1, 'centuries')` and `startOf('centuries')` work.
- The fluent `numbers`, `repeat`, `transliterate`, `markdown` and `inlineMarkdown` return a Stringable,
  so a chain goes on.
- Requires venom-auth 0.0.3.

## [0.0.4] - 2026-12-09

### Added

- Optional route parameters: `Route.get('/users/{name?}', action)` answers `/users/ada` and `/users`; the
  action receives its default (or None). Typed ones work too: `{page:int?}`. `route()` leaves a missing
  optional parameter off, fills typed parameters, and puts extra parameters in the query string.
- API routes answer in JSON. Every route from `routes/api.py` counts as an API request
  (`request.isApi()`), so validation errors, `abort()`, authentication, authorization, throttling, 404s
  under `/api` and server errors all answer JSON there, with or without an Accept header.
- Carbon, Venom's own date class, gained real methods for every unit (`addDays`, `subWeeks`,
  `addQuarter`, `addCenturies`, ...), weekday arithmetic, `nthOfMonth` and friends, rounding,
  `average`, more comparisons (`isSameWeek`, `isMidnight`, `betweenIncluded`, ...), `diffInWeekdays`,
  `ago`, `fromNow` and more formats (`toW3cString`, `toRssString`, `toRfc7231String`).
- `Number`: format, percentage, currency, fileSize, forHumans, abbreviate, ordinal, spell,
  spellOrdinal, clamp, pairs, trim.
- More string helpers: `Str.doesntStartWith`, `doesntEndWith`, `numbers`, `repeat`, `transliterate`,
  `markdown`, `inlineMarkdown`, `toHtmlString`; fluent `classBasename`, `toDate`, `whenExactly`,
  `whenNotExactly`, `whenIs`, `whenIsAscii`.
- More helpers: `e`, `throw_if`, `throw_unless`, `transform`, `when`, `literal`, `once`,
  `object_get`, `secure_url`, `secure_asset`, `windows_os`, `policy`, `dump` and `dd`.

### Changed

- `venom make:model` no longer writes `fillable = []`: with venom-orm 0.0.2 a model takes its columns
  and their casts from the migration unless it sets `fillable` or `guarded`.
- Requires venom-orm 0.0.2 and venom-fang 0.0.3. Fang templates are `.fang.html`; `.fang.php` is no
  longer found.

## [0.0.3] - 2026-12-09

### Added

- Every `ctx` type can be injected. The twelve that were reserved now resolve: `ctx.Params` (route
  parameters), `ctx.Files` (uploads), `ctx.View` (make, first, exists, share), `ctx.Validator`
  (make, validate), `ctx.Url` (to, route, asset, current, full, previous, root), and `ctx.Cache`,
  `ctx.Db`, `ctx.Events`, `ctx.Log`, `ctx.Mail`, `ctx.Queue` and `ctx.Storage`, which are their
  facades, so fakes apply to them too.
- Helpers from Laravel's helpers page: the path helpers (`base_path`, `app_path`, `config_path`,
  `database_path`, `lang_path`, `public_path`, `resource_path`, `storage_path`), `asset` (with
  `ASSET_URL`), `to_route`, `request`, `app`, `blank`, `filled`, `value`, `with_`, `optional`,
  `tap`, `retry`, `rescue`, `report`, `info` and `logger`. Views also receive `asset`, `blank`,
  `filled` and `optional`.

## [0.0.2] - 2026-12-09

### Fixed

- Forms that post `_method` (what `@method('PUT')` and `@method('DELETE')` write) reach the PUT, PATCH
  and DELETE routes, in urlencoded and multipart forms; they answered 405. The `X-HTTP-Method-Override`
  header works the same way for API clients, and `request.method` reports the spoofed method.

## [0.0.1] - 2026-12-09

The first release. The framework. `response().view(name, data, status)` renders the view with any status.

[Unreleased]: https://github.com/Laozofficial/venom/compare/v0.0.15...0.x
[0.0.15]: https://github.com/Laozofficial/venom/compare/v0.0.14...v0.0.15
[0.0.14]: https://github.com/Laozofficial/venom/compare/v0.0.13...v0.0.14
[0.0.13]: https://github.com/Laozofficial/venom/compare/v0.0.12...v0.0.13
[0.0.12]: https://github.com/Laozofficial/venom/compare/v0.0.11...v0.0.12
[0.0.11]: https://github.com/Laozofficial/venom/compare/v0.0.10...v0.0.11
[0.0.10]: https://github.com/Laozofficial/venom/compare/v0.0.9...v0.0.10
[0.0.9]: https://github.com/Laozofficial/venom/compare/v0.0.8...v0.0.9
[0.0.8]: https://github.com/Laozofficial/venom/compare/v0.0.7...v0.0.8
[0.0.7]: https://github.com/Laozofficial/venom/compare/v0.0.6...v0.0.7
[0.0.6]: https://github.com/Laozofficial/venom/compare/v0.0.5...v0.0.6
[0.0.5]: https://github.com/Laozofficial/venom/compare/v0.0.4...v0.0.5
[0.0.4]: https://github.com/Laozofficial/venom/compare/v0.0.3...v0.0.4
[0.0.3]: https://github.com/Laozofficial/venom/compare/v0.0.2...v0.0.3
[0.0.2]: https://github.com/Laozofficial/venom/compare/v0.0.1...v0.0.2
[0.0.1]: https://github.com/Laozofficial/venom/releases/tag/v0.0.1
