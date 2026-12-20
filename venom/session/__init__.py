"""Sessions, Laravel's way.

    session: ctx.Session

    session.put('cart', items)
    session.get('cart', [])
    session.flash('status', 'Saved!')      # for the next request only
    session.regenerate()
    session.token()                         # the CSRF token

Drivers (config/session.py): `file` (storage/framework/sessions), `cookie` (signed, in the
browser), `database` (a `sessions` table), `redis` (the `connection` named in config/database.py
under `redis`, with Venom's own client: nothing to install), `array` (tests and queue jobs). The StartSession
middleware in the `web` group loads the session before the route runs and saves it after.

Async code reads the session the same way (it is in memory once loaded). Loading and saving have
async forms that never block the event loop: `await session.saveAsync()`, `await session.regenerateAsync()`,
and `StartSession.handleAsync` with `SessionManager.startRequestAsync` / `finishRequestAsync` around an
async action. Redis goes through redis.asyncio; file and database run on a worker thread.
"""

from venom.session.store import (ArraySessionStore, CookieSessionStore, DatabaseSessionStore, FileSessionStore, RedisSessionStore, Session,
                                 SessionManager)

__all__ = ["Session", "SessionManager", "FileSessionStore", "CookieSessionStore", "DatabaseSessionStore", "ArraySessionStore",
           "RedisSessionStore"]
