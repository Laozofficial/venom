"""The core works with any ORM, or none (docs/design.md, section 16)."""

import subprocess
import sys
import textwrap

import pytest
from starlette.testclient import TestClient

BLOCK_VENOMORM = """
import sys
from importlib.abc import MetaPathFinder


class NoVenomorm(MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "venomorm" or name.startswith("venomorm."):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return None


sys.meta_path.insert(0, NoVenomorm())
"""


def write(project, relativePath, content):
    file = project / relativePath
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(textwrap.dedent(content), encoding="utf-8")


def test_an_app_boots_and_serves_without_venomorm(project):
    write(project, "bootstrap/providers.py", "dontDiscover = ['venomorm']\nproviders = []\n")
    write(project, "config/cache.py", "config = {'default': 'file', 'stores': {'file': {'driver': 'file', 'path': 'storage/framework/cache'}}}\n")
    write(project, "routes/web.py", """
        from venom import Cache, Route, view

        Route.get('/', lambda: view('welcome', {'appName': 'NoOrm', 'message': Cache.remember('n', 60, lambda: 'cached')}))
    """)
    script = BLOCK_VENOMORM + textwrap.dedent(f"""
        from pathlib import Path

        from starlette.testclient import TestClient

        from venom.support.project import projectApplication

        app = projectApplication(Path({str(project)!r}), fresh=True).boot()
        response = TestClient(app.asgi()).get('/')
        assert response.status_code == 200, response.text
        assert 'NoOrm' in response.text and 'cached' in response.text, response.text
        assert not any(name == 'venomorm' or name.startswith('venomorm.') for name in sys.modules)
        print('served without venomorm')
    """)
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, cwd=str(project))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "served without venomorm" in result.stdout


def test_importing_venom_does_not_import_an_orm():
    script = "import sys, venom, venom_auth\nprint([name for name in sys.modules if name.startswith('venomorm')])"
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"


class Planet:
    """A record from some other ORM: all route binding needs is resolveRouteBinding."""

    known = {"earth": "Earth", "mars": "Mars"}

    def __init__(self, name):
        self.name = name

    @classmethod
    def resolveRouteBinding(cls, value, field=None):
        return cls(cls.known[value]) if value in cls.known else None


def test_route_binding_works_for_any_class_with_resolve_route_binding(project):
    from venom import Route
    from venom.support.project import projectApplication

    write(project, "bootstrap/providers.py", "dontDiscover = ['*']\nproviders = []\n")
    app = projectApplication(project, fresh=True).boot()

    def show(planet: Planet):
        return planet.name

    Route.get("/planets/{planet}", show)
    client = TestClient(app.asgi())
    assert client.get("/planets/mars").text == "Mars"
    assert client.get("/planets/pluto").status_code == 404


class RowMissing(Exception):
    pass


def test_another_orms_not_found_exception_answers_404(project):
    from venom import Route
    from venom.http.exceptions import NotFound
    from venom.support.project import projectApplication

    write(project, "bootstrap/providers.py", "dontDiscover = ['*']\nproviders = []\n")
    app = projectApplication(project, fresh=True).boot()
    NotFound.register(RowMissing)

    def find():
        raise RowMissing("No row 7")

    Route.get("/rows/7", find)
    response = TestClient(app.asgi()).get("/rows/7", headers={"accept": "application/json"})
    assert response.status_code == 404
    assert response.json()["message"] == "No row 7"


def test_a_database_feature_without_a_database_package_says_what_to_do(project):
    from venom.database import Database, NoDatabaseConfigured
    from venom.support.project import projectApplication

    write(project, "bootstrap/providers.py", "dontDiscover = ['*']\nproviders = []\n")
    projectApplication(project, fresh=True).boot()
    assert not Database.hasConnections()
    with pytest.raises(NoDatabaseConfigured, match="venomorm.venom.DatabaseServiceProvider"):
        Database.connection(needed="The database cache store")
    with pytest.raises(NoDatabaseConfigured):
        Database.refresher()


def test_another_orm_plugs_in_through_its_own_provider(project):
    from venom.database import Database
    from venom.support.project import projectApplication

    write(project, "app/Providers/FakeOrmProvider.py", """
        from venom.database import Database


        class Table:
            def __init__(self, name):
                self.name = name


        class Connection:
            def table(self, name):
                return Table(name)


        class FakeOrmProvider:
            def __init__(self, app):
                self.app = app

            def register(self):
                Database.resolveConnectionsUsing(lambda name=None: Connection())

            def boot(self):
                pass
    """)
    write(project, "bootstrap/providers.py",
          "dontDiscover = ['*']\nproviders = ['app.Providers.FakeOrmProvider.FakeOrmProvider']\n")
    projectApplication(project, fresh=True).boot()
    assert Database.connection().table("users").name == "users"


def test_discovered_providers_load_unless_the_app_turns_them_off(project):
    from venom.foundation.application import discoverProviders

    # Other installed packages (venom-ai, say) register providers too: only venomorm's are looked at
    def fromVenomorm(providers):
        return [provider for provider in providers if provider.__module__.startswith("venomorm")]

    assert any(provider.__module__ == "venomorm.venom" for provider in discoverProviders())
    assert fromVenomorm(discoverProviders(["venomorm"])) == []
    assert discoverProviders(["*"]) == []
    assert fromVenomorm(discoverProviders([], ["venomorm.venom.DatabaseServiceProvider"])) == []


@pytest.mark.parametrize("argv", [["make:model", "Post", "-m"], ["make:migration", "create_posts_table"],
                                  ["make:seeder", "PostSeeder"]])
def test_orm_generators_refuse_when_the_app_turned_venomorm_off(project, console, argv):
    write(project, "bootstrap/providers.py", "dontDiscover = ['venomorm']\nproviders = []\n")
    app, stdout, stderr = console
    assert app.run(argv) != 0
    assert "turned VenomORM off" in stdout.getvalue() + stderr.getvalue()
    assert not (project / "app/Models/Post.py").exists()
    assert not (project / "database").exists()


def test_orm_generators_refuse_when_venomorm_is_not_installed(project, console, monkeypatch):
    import importlib.util

    from venom.console.commands import orm

    realFindSpec = importlib.util.find_spec
    monkeypatch.setattr(orm.importlib.util, "find_spec",
                        lambda name, *rest: None if name == "venomorm" else realFindSpec(name, *rest))
    app, stdout, stderr = console
    assert app.run(["make:model", "Post"]) != 0
    assert 'pip install "venom-framework[venomorm]"' in stdout.getvalue() + stderr.getvalue()
    assert not (project / "app/Models/Post.py").exists()


def test_orm_generators_run_when_the_app_lists_the_venomorm_provider_itself(project, console):
    write(project, "bootstrap/providers.py",
          "dontDiscover = ['*']\nproviders = ['venomorm.venom.DatabaseServiceProvider']\n")
    app, _stdout, _stderr = console
    assert app.run(["make:model", "Post"]) == 0
    assert (project / "app/Models/Post.py").exists()


def test_generators_that_do_not_touch_the_orm_still_run_without_it(project, console):
    write(project, "bootstrap/providers.py", "dontDiscover = ['venomorm']\nproviders = []\n")
    app, _stdout, _stderr = console
    assert app.run(["make:controller", "PostController"]) == 0
