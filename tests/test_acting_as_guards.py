"""actingAs() with guards that keep no session, and seeding with RefreshDatabase."""

import unittest

import pytest

ROUTES = """
from venom import Route

def whoami(request):
    user = request.user()
    return {'id': user.getAuthIdentifier() if user else None}

Route.get('/open', whoami)
Route.get('/web', whoami).middleware('auth:web')
Route.get('/sanctum', whoami).middleware('auth:api')
Route.get('/jwt', whoami).middleware('auth:jwt')
Route.get('/can-read', lambda request: {'read': request.user().tokenCan('read'), 'write': request.user().tokenCan('write')}).middleware('auth:api')
"""

AUTH = """
config = {
    'defaults': {'guard': 'web', 'passwords': 'users'},
    'guards': {
        'web': {'driver': 'session', 'provider': 'users'},
        'api': {'driver': 'sanctum', 'provider': 'users'},
        'jwt': {'driver': 'jwt', 'provider': 'users', 'secret': 'a-secret-that-is-long-enough-for-hs256'},
    },
    'providers': {'users': {'driver': 'none'}},
}
"""


@pytest.fixture
def api(project, monkeypatch):
    from venom_auth.manager import manager
    from venom_auth.providers import UserProvider

    class NobodyStored(UserProvider):
        """No users table: whoever a guard answers with came from actingAs()."""

        def retrieveById(this, identifier):
            return None

    monkeypatch.setitem(manager.customProviders, "none", lambda settings: NobodyStored())
    monkeypatch.chdir(project)
    monkeypatch.syspath_prepend(str(project))
    (project / "routes/web.py").write_text(ROUTES, encoding="utf-8")
    (project / "config/auth.py").write_text(AUTH, encoding="utf-8")
    return project


def runCase(case):
    result = unittest.TestResult()
    unittest.defaultTestLoader.loadTestsFromTestCase(case).run(result)
    problems = [text for _case, text in result.errors + result.failures]
    assert not problems, "\n".join(problems)
    assert result.testsRun


def test_acting_as_works_with_guards_that_keep_no_session(api):
    from venom.testing import TestCase
    from venom_auth import HasApiTokens, Sanctum
    from venom_auth.authenticatable import Authenticatable

    class Member(Authenticatable, HasApiTokens):
        def __init__(this, id):
            this.id = id

    class ActingAsTest(TestCase):
        def test_sanctum(this):
            this.getJson("/sanctum").assertUnauthorized()
            this.assertGuest("api")
            this.actingAs(Member(7), "api").assertAuthenticated("api").assertAuthenticatedAs(Member(7), "api")
            assert this.getJson("/sanctum").json() == {"id": 7}
            assert this.getJson("/sanctum").json() == {"id": 7}       # every request that follows
            this.assertGuest("web")

        def test_the_guard_becomes_the_default_one(this):
            assert this.actingAs(Member(7), "api").getJson("/open").json() == {"id": 7}

        def test_jwt(this):
            assert this.actingAs(Member(5), "jwt").getJson("/jwt").json() == {"id": 5}
            this.getJson("/sanctum").assertUnauthorized()

        def test_token_abilities(this):
            this.actingAs(Sanctum.actingAs(Member(7), ["read"]), "api")
            assert this.getJson("/can-read").json() == {"read": True, "write": False}

        def test_another_user_takes_over(this):
            this.actingAs(Member(7), "api").actingAs(Member(8), "api")
            assert this.getJson("/sanctum").json() == {"id": 8}

        def test_the_next_test_starts_signed_out(this):
            this.getJson("/sanctum").assertUnauthorized()

    runCase(ActingAsTest)


def test_the_seed_flag_leaves_the_seed_method_alone():
    from venom.testing import RefreshDatabase, TestCase

    class Flagged(TestCase, RefreshDatabase):
        shouldSeed = True

    class OldName(TestCase, RefreshDatabase):
        seed = True

    class Below(OldName):
        pass

    class TurnedOff(OldName):
        seed = False

    class Plain(TestCase, RefreshDatabase):
        pass

    assert [case.shouldSeed for case in (Flagged, OldName, Below, TurnedOff, Plain)] == [True, True, True, False, False]
    assert all(case.seed is TestCase.seed for case in (Flagged, OldName, Below, TurnedOff, Plain))
