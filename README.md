# Venom

Laravel for people who have never written Python.

Venom is an open-source Python web framework whose entire surface is modelled on
Laravel: the same method names, the same validation rule strings, the same `make:`
commands, the same Fang-style templates, the same resource controllers. If you know
Laravel, you can read a Venom project on day one. If you know neither, Venom is
designed to be the first Python you ever write.

> Status: stable. Nothing documented changes in a breaking way within 1.x, as the
> [API stability page](https://venom.twelveai.app/docs/1.x/stability) promises.
> See [docs/design.md](docs/design.md) for the decisions that shape everything.

## The idea in one file

```python
from venom import Controller, ctx
from app.models import Post
from app.resources import PostResource

class PostController(Controller):
    def index(this, request: ctx.Request):
        posts = Post.published().with_('author').latest().paginate(15)
        return PostResource.collection(posts)

    def update(this, request: ctx.Request, gate: ctx.Gate, post: Post):
        gate.authorize('update', post)
        post.update(request.validate({
            'title': 'sometimes|string|max:255',
            'body': 'sometimes|string',
        }))
        return PostResource(post)
```

A Laravel developer relearns exactly one rule: `public function name()` becomes
`def name(this):`. Everything else is the Laravel they already know.

## What makes it different

- **One obvious default.** A new project comes with VenomORM and Fang, so there is nothing to
  choose. Fang is the template engine. VenomORM is a package of its own that the core reaches
  through a small contract, so another ORM can take its place ([docs/design.md](docs/design.md),
  section 16); the `make:model`-style generators write VenomORM code and need it installed.
- **Generators write the first version of everything.** `venom make:model Post --all`
  produces a model, migration, controller, requests, resource and policy that already work.
- **Declarative where Python would be verbose.** Models and create-migrations have no
  `def` and no `this`. Relationships, scopes and columns are declarations.
- **`ctx` is the whole framework behind one word.** Type-hint `ctx.Request`, `ctx.Auth`,
  `ctx.Session`, `ctx.Cache` and it is injected. Autocomplete on `ctx.` is the tour.
- **The Python that scares people is hidden.** Virtual environments, pip, ASGI servers,
  imports of your own classes, async: handled by the CLI or made optional.
- **Errors teach.** Every framework exception explains itself and links to the fix.

## Quick start

```
pip install venom-framework
venom new blog
cd blog
venom serve
```

`venom new` asks which database the app will use (SQLite, MySQL, MariaDB or PostgreSQL),
writes the matching `.env`, and installs the driver for it along with the framework.
Pass `--database=mysql` to skip the question. SQLite needs nothing extra. On an existing
install, the driver comes from an extra. VenomORM itself always comes with the framework:

```
pip install venom-framework[mysql]      # or venom-framework[mariadb], [pgsql], [all]
```

Until the first PyPI release, install the packages from GitHub:

```
pip install "git+https://github.com/Laozofficial/venom-console" "git+https://github.com/Laozofficial/venom-orm" "git+https://github.com/Laozofficial/venom-fang" "git+https://github.com/Laozofficial/venom-auth" "git+https://github.com/Laozofficial/venom-validator" "git+https://github.com/Laozofficial/venom"
```

## What works today

```
venom new blog            # project skeleton, virtual environment, git init
cd blog
venom make:model Post --all
venom route:list
venom serve               # http://127.0.0.1:8000, reloads on change
venom tinker              # a Python prompt with your models loaded
```

- Routing: `Route.get/post/put/patch/delete/any/match`, `resource`, `apiResource` with
  `only` and `exclude`, groups via `with Route.prefix().middleware().group():`, named routes.
- Controllers with `ctx` injection: `request: ctx.Request`, `c: ctx.Context`, route params by name.
- Responses: return a dict for JSON, a string for HTML, `response().json()`, `redirect().route()`.
- Generators: `make:model`, `make:controller` (`--api`, `--resource`, `--model`), `make:migration`,
  `make:request`, `make:resource`, `make:policy`, `make:middleware`, `make:command`, `make:view`.
- Fang, from [venom-fang](https://github.com/Laozofficial/venom-fang): `@extends`,
  `@section`, `@include`, `@foreach` with `$loop`, `<x-component>` tags with slots and
  `@props`, `@push`/`@stack`, custom `Fang.directive()`; errors name the view and line;
  `make:component`, `view:clear`, `view:cache`.
- The database layer, from [VenomORM](https://github.com/Laozofficial/venom-orm), imported by its own
  name: `from venomorm import Model, HasMany`. `Model` with fillable, casts, scopes, accessors, soft
  deletes and events; every Eloquent relationship (one to one, one to many, many to many, has one and
  has many through, polymorphic, `latestOfMany`) with eager loading; `DB`, `Schema`, declarative
  migrations, seeders and factories; route model binding (`def show(this, post: Post)` loads the
  Post or answers 404); `migrate`, `migrate:rollback`, `migrate:reset`, `migrate:refresh`,
  `migrate:fresh`, `migrate:status`, `db:seed`. Installing venomorm is enough: its service provider
  is discovered, as Laravel discovers a package's providers.

- Sessions and cookies: file, cookie, database and array drivers, flash data, `old()`, CSRF
  protection in the `web` group (`@csrf`, `X-CSRF-TOKEN`, 419 on a mismatch, skipped when
  `APP_ENV=testing`), a middleware pipeline with groups and aliases, `abort()`.
- Authentication, from [venom-auth](https://github.com/Laozofficial/venom-auth): `Auth.attempt`,
  `Auth.user`, remember-me, `Hash`, `Gate` and policies, password resets, the `auth`, `guest`,
  `verified`, `can`, `ability` and `scope` middleware; guard drivers for sessions, API tokens
  (Sanctum: `createToken`, abilities), JWT (HS and RS, blacklists, JWKS), an OAuth2 server
  (Passport: authorization code with PKCE, client credentials, password and refresh grants,
  scopes, `Passport.routes()`), social login (Socialite: GitHub, Google, Facebook, GitLab,
  Discord, Microsoft, LinkedIn, X, Bitbucket, Slack, Apple, any OpenID Connect issuer), and
  hosted identity providers (WorkOS, Auth0, Clerk, Firebase, Supabase, Okta, Keycloak,
  Cognito). `make:auth` scaffolds login, registration and password reset with views;
  `install:api`, `passport:install`, `passport:client`, `key:generate`, `session:table`.

- Validation, from [venom-validator](https://github.com/Laozofficial/venom-validator):
  `request.validate({'title': 'required|string|max:255'})` with every Laravel rule, nested and
  wildcard fields, `Rule.in_`, `Rule.unique('users').ignore(user)`, `Password.min(8).mixedCase()`,
  custom rule classes and closures, `make:request` form requests validated before the action
  runs, `$errors` and `@error` in Fang, `old()`; invalid input answers 422 JSON to API clients
  and redirects back with the errors and old input otherwise; multipart uploads as
  `request.file('avatar')` with `image`, `mimes` and `dimensions` rules.

- Mail, in the core: `Mail.to(user).send(OrderShipped(order))` with mailables built from
  `Envelope`, `Content` and `Attachment` (or the classic `build()` chain), every public attribute
  of the mailable a variable in its view, Markdown mail with `<x-mail::message>`, `<x-mail::button>`,
  `<x-mail::panel>`, `<x-mail::table>` and `<x-mail::subcopy>` rendered as HTML with the theme's CSS
  inlined plus a plain text version, embedded images, tags and metadata, `Mail.send(view, data,
  callback)`, `Mail.raw`, `Mail.html`, `alwaysFrom`/`alwaysTo`; transports smtp, sendmail, log,
  array, failover, roundrobin, Amazon SES, Mailgun, Postmark and Resend, and your own engine
  through `Mail.extend('name', lambda config: MyTransport(config))`; `Mail.fake()` with
  `assertSent`, `assertQueued`, `assertNothingSent` and the mailable's own `assertSeeInHtml`,
  `assertHasTo`; `make:mail --markdown`, `mail:publish`; `Mail.queue()` and `later()` go through the queue.

Everything below lives in the core, `from venom import ...`:

- Logging: the `Log` facade with Laravel's channel drivers (single, daily, stack, stderr, stdout,
  syslog, array, null, custom), context, and every unhandled exception reported.
- Events: `Event.dispatch`, listeners discovered from `app/Listeners`, subscribers, queued
  listeners, `Event.fake()`; `make:event`, `make:listener`, `event:list`.
- Cache: array, file, database, redis and null stores, tags, atomic locks, `Cache.remember`,
  the `cache()` helper, `RateLimiter` and the `throttle:60,1` middleware; `cache:clear`, `cache:table`.
- Queues: jobs with tries, backoff, timeouts, unique jobs, chains and middleware on sync,
  database and redis connections; failed jobs; `dispatch()`, `Bus.fake()`, `Queue.fake()`;
  `queue:work`, `queue:retry`, `queue:failed`, `queue:table`, `make:job`.
- Storage: local and S3 disks, `Storage.fake()`, uploads with `request.file('avatar').store('avatars')`,
  temporary URLs; `storage:link`.
- Notifications: mail, database and broadcast channels, custom channels, on-demand routes,
  queued notifications, `Notification.fake()`; `make:notification`, `notifications:table`.
- Scheduling: `Schedule.command('emails:send').daily()` in `routes/console.py` with Laravel's
  frequency methods, filters, `withoutOverlapping`, `onOneServer` and hooks; closure commands
  with `Artisan.command`; `schedule:run`, `schedule:work`, `schedule:list`, `schedule:test`.
- Helpers: `Str` and `Str.of()`, `Arr` and `data_get`, `Carbon` dates with `now()`,
  `diffForHumans()` and `Carbon.setTestNow()`.
- Localisation: `__('messages.welcome', {'name': 'Ada'})`, `trans_choice`, `lang/<locale>/*.py`
  and `lang/<locale>.json`, a fallback locale, `App.setLocale()`.
- The HTTP client: `Http.withToken(token).retry(3, 100).post(url, data)`, `Http.fake()` with
  url patterns and sequences, `Http.assertSent`, `Http.pool`.
- API resources: `JsonResource`, `ResourceCollection` and `UserResource.collection(User.paginate(15))`
  in Laravel's paginated JSON shape; models, collections and dates returned from a route become JSON.
- Errors that teach: with `APP_DEBUG` on, an unhandled exception renders a page that explains the
  mistake in plain English, suggests the fix and the command to run, and shows your own code with
  the framework's frames folded away. `venom tinker` opens a Python prompt inside the app.

## Deploying, including shared hosting

`venom serve` runs the app on uvicorn for development. In production any of these work, and a new
project already contains the files the first three need:

| Where | Entry point | How |
|---|---|---|
| A VPS or container | `public/index.py`, `app` (ASGI) | `uvicorn public.index:app --workers 4` behind nginx or Apache |
| cPanel "Setup Python App", Plesk, Apache with Passenger | `passenger_wsgi.py` | Point the Python app at the project folder; Passenger finds the file itself |
| Apache with mod_wsgi | `public/index.py`, `application` (WSGI) | `WSGIScriptAlias / /path/to/project/public/index.py` |
| Plain Apache, CGI only (the cheapest shared hosting) | `public/index.cgi` + `public/.htaccess` | Run `venom install:apache` on the server, then point the domain at `public/` (or add `--root` for a `.htaccess` that forwards into it) |

Every one of them serves the same app: `Application.wsgi()` wraps the ASGI app for WSGI servers, and
CGI requests get their paths rebuilt from the request URL so the router sees `/posts/1`, not
`/index.cgi`. CGI starts the app once per request, so use Passenger or mod_wsgi when the host has them.

## Project layout

`venom new` produces Laravel's folder structure file for file, with `.py` where Laravel
has `.php`: `app/Http/Controllers`, `app/Http/Middleware`, `app/Http/Requests`,
`app/Http/Resources`, `app/Models`, `app/Policies`, `app/Providers`, `app/Console/Commands`,
`bootstrap/app.py` and `bootstrap/providers.py`, `config/*.py` (each defines a dict named
`config`), `database/{migrations,seeders,factories}`, `public/index.py` (the HTTP entry point),
`resources/{views,css,js}`, `routes/{web,api,console}.py`, `storage/{app,framework,logs}`,
`tests/{Feature,Unit}`. Every class is re-exported from its folder, so
`from app.Models import Post` works without import bookkeeping.

## Repositories

Venom is split the way Laravel is, one repository per layer. The framework depends on
the libraries; none of them needs the framework (VenomORM's `venomorm.venom` bridge is the one
part that imports it, and only inside a Venom app).

| Repository | What it owns |
|---|---|
| [venom](https://github.com/Laozofficial/venom) | the framework: routing, `ctx`, controllers, sessions, mail, events, cache, queues, storage, notifications, scheduling, the HTTP client, resources, and its own commands |
| [venom-console](https://github.com/Laozofficial/venom-console) | the command framework and the `venom` executable, including `venom new` |
| [venomorm](https://github.com/Laozofficial/venom-orm) | VenomORM, the default ORM: the Eloquent layer, query builder, schema builder, migrations, seeders, factories, the `migrate` and `db:seed` commands, and the provider that connects it to Venom |
| [venom-fang](https://github.com/Laozofficial/venom-fang) | the Fang compiler and renderer |
| [venom-auth](https://github.com/Laozofficial/venom-auth) | every way an app logs people in: sessions, tokens, JWT, OAuth2, social login, hosted providers |
| [venom-validator](https://github.com/Laozofficial/venom-validator) | Laravel's validator: the rules, Rule and Password builders, MessageBag, file rules |

Packages add commands by declaring them in the `venom.commands` entry point group, and service
providers in the `venom.providers` group: Venom loads those before the ones in
`bootstrap/providers.py`, and `dontDiscover = ['venomorm']` there turns one off.

### Raw SQL, with or without an ORM

`from venom import DB` runs SQL on the database in `config/database.py`, even with no ORM installed:

```python
from venom import DB

users = DB.select('select * from users where active = ?', [1])     # a list of dicts
DB.insert('insert into users (name, email) values (?, ?)', ['Ada', 'ada@example.com'])
DB.update('update users set active = ? where id = ?', [0, 7])
with DB.transaction():
    ...
```

`?` is the placeholder on every driver. SQLite needs nothing installed; MySQL and MariaDB need
PyMySQL, PostgreSQL psycopg. When VenomORM is installed, `DB` uses VenomORM's own connection, so raw
SQL and models share one connection and `DB.table('users')` works too.

### Using another ORM

The core never imports an ORM. Cache, sessions, queues, notifications and the `exists`/`unique`
rules reach the database through `venom.database.Database`; route model binding works for any
class with a `resolveRouteBinding(value, field=None)` class method; and RefreshDatabase asks the
registered refresher. A provider for another ORM fills in those seams:

```python
from venom.database import Database
from venom.http.exceptions import NotFound


class MyOrmServiceProvider:
    def __init__(this, app):
        this.app = app

    def register(this):
        Database.resolveConnectionsUsing(lambda name=None: my_orm.connection(name))
        NotFound.register(my_orm.DoesNotExist)      # findOrFail-style errors answer 404

    def boot(this):
        pass
```

List it in `bootstrap/providers.py` and add `dontDiscover = ['venomorm']` (or uninstall venomorm).
The generators that write ORM code (`make:model`, `make:migration`, `make:seeder`, `make:factory`,
`make:auth` and the `*:table` migrations) then refuse to run, since they only write VenomORM code
for now; `make:controller` and the other generators keep working. A project's
own commands, the closures in `routes/console.py` and the classes in `app/Console/Commands`,
register themselves when the console starts inside the project.

## Contributing

Venom is MIT licensed, the same license Laravel uses. See
[CONTRIBUTING.md](CONTRIBUTING.md). Read `docs/design.md` before proposing an API:
familiarity with Laravel beats Python idiom in every tie-break.
