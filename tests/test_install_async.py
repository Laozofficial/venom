"""install:async, and the make: commands writing async classes once it has run."""

import io

import pytest
from venom_console import Application as ConsoleApplication
from venom_console.output import Output

from venom.console.commands.asynchronous import (InstallAsyncCommand, addRequirementsToList,
                                                 addRequirementsToPyproject, defaultDatabaseDriver, withExtras)

PYPROJECT = (
    "[project]\n"
    "name = \"shop\"\n"
    "version = \"0.1.0\"\n"
    "dependencies = [\n"
    "    \"venom-framework>=0.0.20\",  # the framework\n"
    "    \"httpx>=0.27\",\n"
    "]\n"
    "\n"
    "[project.optional-dependencies]\n"
    "dev = [\"pytest>=8\"]\n"
    "\n"
    "[tool.venom.paths]\n"
    "models = \"app/Models\"\n"
)

DATABASE_CONFIG = """
from venom import env

config = {
    'default': env('DB_CONNECTION', 'sqlite'),
    'connections': {
        'sqlite': {'driver': 'sqlite', 'database': 'database/database.sqlite'},
        'reporting': {'driver': 'pgsql', 'host': '127.0.0.1'},
        'legacy': {'driver': 'sqlsrv'},
    },
}
"""


@pytest.fixture
def installer(project, monkeypatch):
    """The console with install:async and the make: commands, pip replaced by a recorder."""
    from venom.console.commands.events import MakeListenerCommand
    from venom.console.commands.make.controller import MakeControllerCommand
    from venom.console.commands.make.simple import MakeMiddlewareCommand
    from venom.console.commands.queue import MakeJobCommand

    installs = []
    monkeypatch.setattr(InstallAsyncCommand, "runPip", lambda this, requirements: installs.append(requirements) or 0)
    monkeypatch.delenv("DB_CONNECTION", raising=False)
    stream = io.StringIO()
    console = ConsoleApplication("Test", "0", Output(stream, stream, color=False))
    console._discovered = True
    console.add(InstallAsyncCommand, MakeControllerCommand, MakeMiddlewareCommand, MakeListenerCommand, MakeJobCommand)
    (project / "pyproject.toml").write_bytes(PYPROJECT.replace("\n", "\r\n").encode("utf-8"))
    (project / "config/database.py").write_text(DATABASE_CONFIG, encoding="utf-8")
    return console, stream, installs


def test_install_async_end_to_end_in_an_app(project, installer):
    console, stream, installs = installer
    (project / "requirements.txt").write_text("venom-framework>=0.0.20\nvenom-orm[pgsql]>=0.0.7  # db\n", encoding="utf-8")
    (project / "app/Http/Controllers/ShopController.py").write_text("def untouched(): pass\n", encoding="utf-8")

    assert console.run(["install:async"]) == 0
    output = stream.getvalue()

    pyproject = (project / "pyproject.toml").read_bytes().decode("utf-8")
    assert pyproject == PYPROJECT.replace(
        "    \"venom-framework>=0.0.20\",  # the framework\n    \"httpx>=0.27\",\n",
        "    \"venom-framework[async]>=0.0.21\",  # the framework\n    \"httpx>=0.27\",\n    \"venom-orm[async-sqlite]>=0.0.11\",\n",
    ).replace("\n", "\r\n")
    assert (project / "requirements.txt").read_text(encoding="utf-8") == (
        "venom-framework[async]>=0.0.21\nvenom-orm[pgsql,async-sqlite]>=0.0.11  # db\n")
    assert installs == [["venom-framework[async]>=0.0.21", "venom-orm[async-sqlite]>=0.0.11"]]

    settings = (project / "config/async.py").read_text(encoding="utf-8")
    assert "'enabled': True" in settings and "'threads': 40" in settings and "'warnBlockingMs'" in settings
    assert (project / "app/Http/Controllers/ShopController.py").read_text(encoding="utf-8") == "def untouched(): pass\n"
    assert "Created config/async.py" in output and "were not changed" in output

    # The config file it writes loads, and turns async on for the app
    from venom.foundation.application import Application
    from venom.support.asynchronous import asyncEnabled
    from venom.support.config import config

    Application(project).boot()
    assert asyncEnabled() and config("async.pool") == {"min": 1, "max": 10}


def test_running_install_async_twice_changes_nothing(project, installer):
    console, stream, installs = installer
    assert console.run(["install:async", "--no-install"]) == 0
    first = {name: (project / name).read_bytes() for name in ("pyproject.toml", "config/async.py")}
    (project / "config/async.py").write_text("config = {'enabled': True, 'threads': 8}\n", encoding="utf-8")
    assert console.run(["install:async", "--no-install"]) == 0
    assert (project / "pyproject.toml").read_bytes() == first["pyproject.toml"]
    assert (project / "config/async.py").read_text(encoding="utf-8") == "config = {'enabled': True, 'threads': 8}\n"
    output = stream.getvalue()
    assert "already lists the async packages" in output and "config/async.py already exists" in output
    assert installs == []
    assert console.run(["install:async", "--no-install", "--force"]) == 0
    assert (project / "config/async.py").read_bytes() == first["config/async.py"]


def test_the_driver_picks_the_orm_extra(project, installer, monkeypatch):
    console, stream, installs = installer
    (project / ".env").write_text("DB_CONNECTION=reporting\n", encoding="utf-8")
    assert defaultDatabaseDriver(project) == "pgsql"
    assert console.run(["install:async"]) == 0
    assert installs[-1] == ["venom-framework[async]>=0.0.21", "venom-orm[async-pgsql]>=0.0.11"]
    assert "DB_CONNECTION" not in __import__("os").environ

    monkeypatch.setenv("DB_CONNECTION", "legacy")
    assert defaultDatabaseDriver(project) == "sqlsrv"
    assert console.run(["install:async"]) == 0
    assert installs[-1] == ["venom-framework[async]>=0.0.21"]
    assert "SQL Server has no async driver" in stream.getvalue()

    monkeypatch.setenv("DB_CONNECTION", "mysql")
    assert defaultDatabaseDriver(project) == "mysql"


def test_a_failing_pip_is_reported(project, installer, monkeypatch):
    console, stream, _installs = installer
    monkeypatch.setattr(InstallAsyncCommand, "runPip", lambda this, requirements: 1)
    assert console.run(["install:async"]) == 1
    assert "pip could not install the packages" in stream.getvalue()


def test_dependency_lists_are_edited_in_place():
    single = "[project]\nname = \"a\"\ndependencies = [\"venom-orm[pgsql]>=0.0.7\"]\n"
    assert addRequirementsToPyproject(single, ["venom-framework[async]", "venom-orm[async-pgsql]"]) == (
        "[project]\nname = \"a\"\ndependencies = [\"venom-orm[pgsql,async-pgsql]>=0.0.7\", \"venom-framework[async]\"]\n")
    empty = "[project]\nname = \"a\"\ndependencies = []\n"
    assert addRequirementsToPyproject(empty, ["venom-framework[async]"]) == (
        "[project]\nname = \"a\"\ndependencies = [\"venom-framework[async]\"]\n")
    assert addRequirementsToPyproject("[tool.poetry]\nname = \"a\"\n", ["venom-framework[async]"]) is None
    assert addRequirementsToList("", ["venom-framework[async]"]) == "venom-framework[async]\n"
    assert addRequirementsToList("Venom_Framework==0.0.20\n", ["venom-framework[async]"]) == "Venom_Framework[async]==0.0.20\n"


def test_an_older_minimum_is_raised_to_the_first_async_release():
    # An app made before async pins an older venom-orm: pip would keep it, and it has no async extras
    assert withExtras("venom-orm>=0.0.7,<0.1", "venom-orm[async-sqlite]>=0.0.11") == "venom-orm[async-sqlite]>=0.0.11,<0.1"
    assert withExtras("Venom_Framework==0.0.20", "venom-framework[async]>=0.0.21") == "Venom_Framework[async]>=0.0.21"
    assert withExtras("venom-orm", "venom-orm[async-sqlite]>=0.0.11") == "venom-orm[async-sqlite]>=0.0.11"
    assert withExtras('venom-orm>=0.0.7 ; python_version>="3.11"', "venom-orm[async-sqlite]>=0.0.11") == (
        'venom-orm[async-sqlite]>=0.0.11 ; python_version>="3.11"')
    # A newer minimum, or one already high enough, is left alone
    assert withExtras("venom-orm[pgsql]>=0.0.12", "venom-orm[async-pgsql]>=0.0.11") == "venom-orm[pgsql,async-pgsql]>=0.0.12"
    assert withExtras("venom-orm[async-sqlite]>=0.0.11,<0.1", "venom-orm[async-sqlite]>=0.0.11") == (
        "venom-orm[async-sqlite]>=0.0.11,<0.1")


def test_make_commands_write_async_classes_once_the_project_uses_async(project, installer):
    console, _stream, _installs = installer
    controllers = project / "app/Http/Controllers"

    assert console.run(["make:controller", "BeforeController", "--api"]) == 0
    assert "    def index(this" in (controllers / "BeforeController.py").read_text(encoding="utf-8")

    assert console.run(["install:async", "--no-install"]) == 0
    assert console.run(["make:controller", "PostController", "--api"]) == 0
    assert console.run(["make:controller", "PageController", "--resource"]) == 0
    assert console.run(["make:controller", "AboutController", "--invokable"]) == 0
    assert console.run(["make:controller", "SyncController", "--api", "--sync"]) == 0
    assert "async def index(this, request: ctx.Request):" in (controllers / "PostController.py").read_text(encoding="utf-8")
    # Validation rules can query the database (exists, unique): the async controller validates off the loop
    apiController = (controllers / "PostController.py").read_text(encoding="utf-8")
    assert apiController.count("data = await request.validateAsync({") == 2 and "request.validate({" not in apiController
    assert "async def edit(this" in (controllers / "PageController.py").read_text(encoding="utf-8")
    assert "async def __call__(this" in (controllers / "AboutController.py").read_text(encoding="utf-8")
    sync = (controllers / "SyncController.py").read_text(encoding="utf-8")
    assert "    def index(this" in sync and "async" not in sync

    assert console.run(["make:middleware", "Audit"]) == 0
    assert console.run(["make:middleware", "Legacy", "--sync"]) == 0
    middleware = (project / "app/Http/Middleware/Audit.py").read_text(encoding="utf-8")
    assert "async def handle(this, request: ctx.Request, next):" in middleware and "return await next(request)" in middleware
    assert "async" not in (project / "app/Http/Middleware/Legacy.py").read_text(encoding="utf-8")

    assert console.run(["make:listener", "SendReceipt"]) == 0
    assert console.run(["make:listener", "QueueReceipt", "--queued"]) == 0
    assert console.run(["make:listener", "PlainReceipt", "--sync"]) == 0
    assert "async def handle(this, event)" in (project / "app/Listeners/SendReceipt.py").read_text(encoding="utf-8")
    queued = (project / "app/Listeners/QueueReceipt.py").read_text(encoding="utf-8")
    assert "ShouldQueue" in queued and "async def handle" in queued
    assert "async" not in (project / "app/Listeners/PlainReceipt.py").read_text(encoding="utf-8")

    assert console.run(["make:job", "ShipOrder"]) == 0
    assert console.run(["make:job", "ShipBatch", "--batched"]) == 0
    assert console.run(["make:job", "ShipNow", "--sync"]) == 0
    assert "async def handle(this):" in (project / "app/Jobs/ShipOrder.py").read_text(encoding="utf-8")
    assert "async def handle(this):" in (project / "app/Jobs/ShipBatch.py").read_text(encoding="utf-8")
    assert "async" not in (project / "app/Jobs/ShipNow.py").read_text(encoding="utf-8")

    # An app that turns async off again gets sync classes
    (project / "config/async.py").write_text("config = {'enabled': False}\n", encoding="utf-8")
    assert console.run(["make:middleware", "AfterwardsSync"]) == 0
    assert "async" not in (project / "app/Http/Middleware/AfterwardsSync.py").read_text(encoding="utf-8")


def test_generated_async_classes_serve_requests(project, installer):
    console, _stream, _installs = installer
    assert console.run(["install:async", "--no-install"]) == 0
    assert console.run(["make:controller", "PostController", "--api"]) == 0
    assert console.run(["make:middleware", "Audit"]) == 0
    (project / "routes/api.py").write_text(
        "from venom import Route\n"
        "from app.Http.Controllers import PostController\n"
        "from app.Http.Middleware.Audit import Audit\n\n"
        "Route.get('/posts/{post}', [PostController, 'show']).middleware(Audit)\n", encoding="utf-8")
    from starlette.testclient import TestClient

    from venom.foundation.application import Application

    response = TestClient(Application(project).asgi()).get("/api/posts/5")
    assert response.status_code == 200 and response.json() == {"post": "5"}


def test_install_async_is_a_registered_framework_command():
    from venom.console.commands.registry import FRAMEWORK_COMMANDS

    assert FRAMEWORK_COMMANDS["install:async"] == "venom.console.commands.asynchronous:InstallAsyncCommand"
