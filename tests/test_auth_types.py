"""The logged-in user's type: auth().user(), request.user() and Auth.user() read as the app's own
user model. `venom model:types` writes the model config/auth.py names; without it the type is
app.Models.User. The checks run through mypy, and are skipped when it is not installed."""

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from venom_auth.manager import manager

from venom.auth.user_type import CURRENT_USER_STUB, configuredUserModel, writeCurrentUserType

MODEL = '''from venomorm import Model

from venom import Authenticatable


class {name}(Model, Authenticatable):
    def {method}(this) -> {returns}:
        raise NotImplementedError
'''

ROUTES = '''from typing import reveal_type

from venom import Auth, Request, auth, ctx


def show(request: Request, scoped: ctx.Auth) -> None:
    reveal_type(auth().user())  # {user} | None
    reveal_type(request.user())  # {user} | None
    reveal_type(Auth.user())  # {user} | None
    reveal_type(scoped.user())  # {user} | None
    reveal_type(auth().guard("api").user())  # {user} | None
    user = auth().user()
    if user is not None:
        reveal_type(user.{method}())  # {returns}
'''


@pytest.fixture
def app(tmp_path, monkeypatch):
    """An app with two user models, importable for as long as the test runs."""
    for folder in ("app", "app/Models", "routes"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "app/Models/User.py").write_text(MODEL.format(name="User", method="displayName", returns="str"), encoding="utf-8")
    (tmp_path / "app/Models/Member.py").write_text(MODEL.format(name="Member", method="badge", returns="int"), encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    forgetApp()
    settings = manager.config
    yield tmp_path
    manager.configure(settings)
    forgetApp()


def forgetApp():
    """Another test's app package must not answer for this one, nor this one's for the next."""
    for name in [name for name in sys.modules if name == "app" or name.startswith("app.")]:
        del sys.modules[name]


def useModel(model):
    manager.configure({"providers": {"users": {"driver": "model", "model": model}}})


def test_the_configured_user_model_is_written_as_a_stub(app):
    useModel("app.Models.Member")
    assert configuredUserModel().__name__ == "Member"
    stub = writeCurrentUserType(app / ".venom/types")
    assert stub == app / ".venom/types" / CURRENT_USER_STUB
    assert stub.read_text(encoding="utf-8").splitlines()[-3:] == ["from app.Models.Member import Member", "", "CurrentUser = Member"]

    from app.Models.User import User

    useModel(User)
    assert writeCurrentUserType(app / ".venom/types").read_text(encoding="utf-8").endswith("CurrentUser = User\n")


def test_a_provider_without_a_model_names_no_type(app):
    manager.configure({"providers": {"users": {"driver": "array", "users": []}}})
    assert configuredUserModel() is None and writeCurrentUserType(app / ".venom/types") is None
    useModel("app.Models.Missing")
    assert writeCurrentUserType(app / ".venom/types") is None
    assert not (app / ".venom/types" / CURRENT_USER_STUB).exists()


def revealed(app: Path, searchPath: list[str]) -> tuple[dict[int, str], str]:
    environment = dict(os.environ)
    environment["MYPYPATH"] = os.pathsep.join(searchPath)
    result = subprocess.run(
        [sys.executable, "-m", "mypy", "--cache-dir", str(app / ".mypy_cache"), "--no-error-summary", "routes/web.py"],
        cwd=app, env=environment, capture_output=True, text=True)
    output = result.stdout + result.stderr
    found = re.findall(r'^routes.web\.py:(\d+): note: Revealed type is "(.*)"$', output, re.M)
    return {int(line): re.sub(r"\b(?:\w+\.)+", "", name) for line, name in found}, output


def expected(routes: str) -> dict[int, str]:
    return {number: line.split("# ", 1)[1] for number, line in enumerate(routes.splitlines(), start=1) if "reveal_type(" in line}


def test_the_auth_helpers_return_the_apps_user_model(app):
    if importlib.util.find_spec("mypy") is None:
        pytest.skip("mypy is not installed")
    # In a checkout mypy is told where the packages are. Installed ones it finds by itself.
    packages = [Path(importlib.util.find_spec(name).origin).parent.parent
                for name in ("venom", "venomorm", "venom_auth", "venom_console", "venom_validator")]
    searchPath = [str(folder) for folder in dict.fromkeys(packages) if "site-packages" not in folder.parts]

    # Nothing generated: the user is app.Models.User.
    routes = ROUTES.format(user="User", method="displayName", returns="str")
    (app / "routes/web.py").write_text(routes, encoding="utf-8")
    found, output = revealed(app, searchPath)
    assert found == expected(routes), output

    # `venom model:types` wrote the model config/auth.py names: the user is that model.
    useModel("app.Models.Member")
    writeCurrentUserType(app / ".venom/types")
    routes = ROUTES.format(user="Member", method="badge", returns="int")
    (app / "routes/web.py").write_text(routes, encoding="utf-8")
    found, output = revealed(app, [str(app / ".venom/types"), *searchPath])
    assert found == expected(routes), output
