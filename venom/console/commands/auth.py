"""Auth-related console commands: key:generate, make:auth, install:api, passport:install,
passport:client, auth:clear-resets, session:table."""

from __future__ import annotations

import base64
import json
import re
import secrets
from datetime import datetime, timedelta
from pathlib import Path

from venom.console import Command
from venom.console.commands.make.generator import stubModules, stubPath
from venom.console.commands.orm import RequiresVenomorm
from venom.support.paths import PathsError, moduleFor, relativeFor
from venom.support.project import NotAProject, basePath, bootApplication


class ProjectCommand(Command):
    def root(this) -> Path:
        try:
            return basePath()
        except NotAProject as error:
            this.fail(str(error))
            raise

    def folderOf(this, kind: str) -> str:
        """Where this project keeps a kind of class, relative to its root: [tool.venom.paths]."""
        try:
            return relativeFor(kind, root=this.root())
        except PathsError as problem:
            this.fail(str(problem))
            raise

    def render(this, stub: str, replacements: dict[str, str] | None = None) -> str:
        source = stubPath(stub).read_text(encoding="utf-8")
        try:
            modules = stubModules(this.root())
        except PathsError as problem:
            this.fail(str(problem))
            raise
        for key, value in {**modules, **(replacements or {})}.items():
            source = re.sub(r"\{\{\s*" + re.escape(key) + r"\s*\}\}", value, source)
        return source

    def writeFile(this, relativePath: str, content: str, force: bool = False) -> bool:
        path = this.root() / relativePath
        if path.exists() and not force:
            this.comment(f"Skipped {relativePath} (already exists; use --force to overwrite).")
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        this._ensurePackage(path.parent)
        path.write_text(content, encoding="utf-8", newline="\n")
        this.info(f"Created {relativePath}")
        return True

    def writeMigration(this, name: str, stub: str, replacements: dict[str, str] | None = None, offsetSeconds: int = 0,
                       afterExisting: bool = False) -> bool:
        folder = this.root() / this.folderOf("migrations")
        folder.mkdir(parents=True, exist_ok=True)
        if list(folder.glob(f"*_{name}.py")):
            this.comment(f"Skipped migration {name} (already exists).")
            return False
        moment = datetime.now() + timedelta(seconds=offsetSeconds)
        if afterExisting:
            # A migration that changes a table must sort after the one that creates it, also when
            # both were written within the same second
            written = []
            for existing in folder.glob("*.py"):
                try:
                    written.append(datetime.strptime(existing.name[:17], "%Y_%m_%d_%H%M%S"))
                except ValueError:
                    continue
            if written and max(written) >= moment.replace(microsecond=0):
                moment = max(written) + timedelta(seconds=1)
        stamp = moment.strftime("%Y_%m_%d_%H%M%S")
        path = folder / f"{stamp}_{name}.py"
        path.write_text(this.render(stub, {"class": _studly(name), **(replacements or {})}), encoding="utf-8", newline="\n")
        this.info(f"Created {path.relative_to(this.root()).as_posix()}")
        return True

    def _ensurePackage(this, folder: Path) -> None:
        root = this.root()
        current = folder
        while current != root and root in current.parents:
            init = current / "__init__.py"
            if not init.exists() and not this._holdsFilesOnly(current):
                init.write_text("", encoding="utf-8")
            current = current.parent

    def _holdsFilesOnly(this, folder: Path) -> bool:
        """Folders read as files (views, migrations, assets) never get an __init__.py."""
        root = this.root()
        for kind in ("views", "migrations", "schema"):
            kindFolder = root / this.folderOf(kind)
            if folder == kindFolder or kindFolder in folder.parents:
                return True
        parts = folder.relative_to(root).parts
        return folder.name in ("css", "js") or "resources" in parts

    def appendExport(this, packageFolder: str, className: str) -> None:
        init = this.root() / packageFolder / "__init__.py"
        line = f"from .{className} import {className}\n"
        existing = init.read_text(encoding="utf-8") if init.exists() else ""
        if line not in existing:
            init.parent.mkdir(parents=True, exist_ok=True)
            init.write_text(existing + line, encoding="utf-8")


class KeyGenerateCommand(ProjectCommand):
    signature = "key:generate {--show : Display the key instead of modifying files} {--force : Overwrite an existing key}"
    description = "Set the application key"

    def handle(this) -> int:
        key = generateKey()
        if this.option("show"):
            this.line(key)
            return 0
        envPath = this.root() / ".env"
        if not envPath.is_file():
            this.fail("No .env file found. Copy .env.example to .env first.")
        text = envPath.read_text(encoding="utf-8")
        match = re.search(r"^APP_KEY=(.*)$", text, re.MULTILINE)
        if match and match.group(1).strip() and not this.option("force"):
            this.error("An application key is already set. Use --force to replace it.")
            return 1
        if match:
            text = text[: match.start()] + f"APP_KEY={key}" + text[match.end():]
        else:
            text = text.rstrip("\n") + f"\nAPP_KEY={key}\n"
        envPath.write_text(text, encoding="utf-8", newline="\n")
        this.info("Application key set successfully.")
        return 0


def generateKey() -> str:
    return "base64:" + base64.b64encode(secrets.token_bytes(32)).decode("ascii")


class MakeAuthCommand(RequiresVenomorm, ProjectCommand):
    signature = ("make:auth {--views : Only write the views} {--no-views : Skip the views}"
                 " {--force : Overwrite existing files}")
    description = "Scaffold login, registration and password reset: controllers, views, routes and migrations"

    # Where a user lands after logging in or registering
    home = "/home"

    def handle(this) -> int:
        force = bool(this.option("force"))
        onlyViews = bool(this.option("views"))
        if not onlyViews:
            this.writeBackend(force)
        if not this.option("no-views"):
            for name in ("layouts/guest", "auth/login", "auth/register", "auth/forgot-password", "auth/reset-password", "home"):
                this.writeFile(f"{this.folderOf('views')}/{name}.fang.html", this.render(f"auth/views/{name.replace('/', '.')}.stub"), force)
        this.newLine()
        this.info("Authentication scaffolding generated successfully.")
        this.comment("Next: venom migrate, then open /register.")
        return 0

    def writeBackend(this, force: bool) -> None:
        """Everything but the pages: the User model, the controllers, migrations, config and routes."""
        models, controllers = this.folderOf("models"), this.folderOf("controllers")
        this.writeFile(f"{models}/User.py", this.render("auth/User.stub"), force)
        this.appendExport(models, "User")
        for className in ("LoginController", "RegisterController", "ForgotPasswordController", "ResetPasswordController"):
            controller = this.render(f"auth/{className}.stub").replace("redirectTo = '/home'", f"redirectTo = '{this.home}'")
            this.writeFile(f"{controllers}/Auth/{className}.py", controller, force)
            this.appendExport(f"{controllers}/Auth", className)
        this.writeMigration("create_users_table", "auth/create_users_table.stub")
        # A project made by `venom new` creates the sessions table in its users migration already
        if not this.migrationCreates("sessions"):
            this.writeMigration("create_sessions_table", "auth/create_sessions_table.stub", offsetSeconds=1)
        this._writeConfig("auth", "auth/config_auth.stub", force)
        this._writeConfig("hashing", "auth/config_hashing.stub", force)
        this._writeConfig("session", "auth/config_session.stub", force)
        this._addRoutes()

    def migrationCreates(this, table: str) -> bool:
        """True when a migration of this project already creates the table."""
        folder = this.root() / this.folderOf("migrations")
        creating = re.compile(r"Schema\.create\(\s*['\"]" + re.escape(table) + r"['\"]|create\s*=\s*['\"]" + re.escape(table) + r"['\"]")
        return any(creating.search(migration.read_text(encoding="utf-8")) for migration in folder.glob("*.py"))

    def routesBlock(this) -> str:
        return ("\n# Login, registration and password reset. Controllers live in app/Http/Controllers/Auth.\n"
                "Auth.routes()\n"
                "Route.view('/home', 'home').middleware('auth').name('home')\n")

    def _writeConfig(this, name: str, stub: str, force: bool) -> None:
        path = this.root() / "config" / f"{name}.py"
        if path.exists() and not force:
            return
        this.writeFile(f"config/{name}.py", this.render(stub), force)

    def _addRoutes(this) -> None:
        routes = this.root() / "routes" / "web.py"
        existing = routes.read_text(encoding="utf-8") if routes.exists() else ""
        if "Auth.routes()" in existing:
            return
        addition = this.routesBlock()
        importLine = "from venom import Auth, Route\n"
        if "from venom import" in existing:
            existing = re.sub(r"^from venom import ([^\n]+)$",
                              lambda match: "from venom import " + ", ".join(sorted(set(
                                  [name.strip() for name in match.group(1).split(",")] + ["Auth", "Route"]))),
                              existing, count=1, flags=re.MULTILINE)
        else:
            existing = importLine + "\n" + existing
        routes.write_text(existing.rstrip("\n") + "\n" + addition, encoding="utf-8", newline="\n")
        this.info("Added Auth.routes() to routes/web.py")


class InstallStarterKitCommand(MakeAuthCommand):
    signature = "install:starter-kit {--force : Overwrite existing files}"
    description = "Install the starter kit: login, registration, a dashboard and a profile page, styled with Tailwind"

    home = "/dashboard"
    views = (
        "layouts/app", "layouts/guest", "auth/login", "auth/register", "auth/forgot-password", "auth/reset-password",
        "dashboard", "profile/edit", "components/input-label", "components/text-input", "components/input-error",
        "components/primary-button", "components/danger-button",
    )
    tailwindPackages = {"tailwindcss": "^4.0.0", "@tailwindcss/vite": "^4.0.0"}

    def handle(this) -> int:
        force = bool(this.option("force"))
        this.writeBackend(force)
        controllers = this.folderOf("controllers")
        this.writeFile(f"{controllers}/ProfileController.py", this.render("kit/ProfileController.stub"), force)
        this.appendExport(controllers, "ProfileController")
        for name in this.views:
            this.writeFile(f"{this.folderOf('views')}/{name}.fang.html",
                           this.render(f"kit/views/{name.replace('/', '.')}.stub"), force)
        this.addTailwind()
        this.newLine()
        this.info("Starter kit installed.")
        this.comment("Next: venom migrate, npm install, npm run dev, then open /register.")
        return 0

    def routesBlock(this) -> str:
        controllers = moduleFor("controllers", root=this.root())
        return (
            f"\nfrom {controllers}.ProfileController import ProfileController  # noqa: E402\n"
            "\n# Login, registration and password reset. Controllers live in the Auth folder of your controllers.\n"
            "Auth.routes()\n"
            "\n# Pages for logged-in users\n"
            "with Route.middleware('auth').group():\n"
            "    Route.view('/dashboard', 'dashboard').name('dashboard')\n"
            "    Route.get('/profile', [ProfileController, 'edit']).name('profile.edit')\n"
            "    Route.patch('/profile', [ProfileController, 'update']).name('profile.update')\n"
            "    Route.put('/password', [ProfileController, 'updatePassword']).name('password.change')\n"
            "    Route.delete('/profile', [ProfileController, 'destroy']).name('profile.destroy')\n")

    # Tailwind ------------------------------------------------------------------------------------

    def addTailwind(this) -> None:
        """Tailwind through Vite: the two packages, the plugin in vite.config.js, the import in app.css."""
        this.addTailwindPackages()
        this.addTailwindPlugin()
        this.addTailwindImport()

    def addTailwindPackages(this) -> None:
        path = this.root() / "package.json"
        if not path.exists():
            path.write_text(this.render("kit/package.json.stub"), encoding="utf-8", newline="\n")
            this.info("Created package.json")
        package = json.loads(path.read_text(encoding="utf-8"))
        wanted = package.setdefault("devDependencies", {})
        missing = {name: version for name, version in this.tailwindPackages.items()
                   if name not in wanted and name not in package.get("dependencies", {})}
        if not missing:
            return
        wanted.update(missing)
        package["devDependencies"] = dict(sorted(wanted.items()))
        path.write_text(json.dumps(package, indent=4) + "\n", encoding="utf-8", newline="\n")
        this.info("Added Tailwind to package.json")

    def addTailwindPlugin(this) -> None:
        path = this.root() / "vite.config.js"
        if not path.exists():
            path.write_text(this.render("kit/vite.config.js.stub"), encoding="utf-8", newline="\n")
            this.info("Created vite.config.js")
        config = path.read_text(encoding="utf-8")
        if "@tailwindcss/vite" in config:
            return
        importLine = "import { defineConfig } from 'vite'\n"
        pluginLine = re.search(r"^([ \t]*)venom\(.*\),[ \t]*\n", config, flags=re.MULTILINE)
        if importLine not in config or pluginLine is None:
            this.warn("Could not add Tailwind to vite.config.js by itself. Add these two lines:")
            this.line("    import tailwindcss from '@tailwindcss/vite'")
            this.line("    plugins: [ ..., tailwindcss() ]")
            return
        config = config.replace(importLine, "import tailwindcss from '@tailwindcss/vite'\n" + importLine, 1)
        config = config.replace(pluginLine.group(0), pluginLine.group(0) + f"{pluginLine.group(1)}tailwindcss(),\n", 1)
        path.write_text(config, encoding="utf-8", newline="\n")
        this.info("Added Tailwind to vite.config.js")

    def addTailwindImport(this) -> None:
        path = this.root() / "resources" / "css" / "app.css"
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
        if "tailwindcss" in existing:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        ownStyles = ("\n" + existing.strip() + "\n") if existing.strip() else ""
        path.write_text(this.render("kit/app.css.stub") + ownStyles, encoding="utf-8", newline="\n")
        this.info("Added Tailwind to resources/css/app.css")
        script = this.root() / "resources" / "js" / "app.js"
        if not script.exists():
            script.parent.mkdir(parents=True, exist_ok=True)
            script.write_text("// Your JavaScript.\n", encoding="utf-8", newline="\n")


class InstallTwoFactorCommand(RequiresVenomorm, ProjectCommand):
    signature = "install:two-factor {--force : Overwrite existing files}"
    description = "Add two-factor authentication and password confirmation to an app that has login"

    def handle(this) -> int:
        force = bool(this.option("force"))
        controllers, views = this.folderOf("controllers"), this.folderOf("views")
        home = this.homePath()
        for className in ("ConfirmPasswordController", "TwoFactorChallengeController", "TwoFactorController"):
            this.writeFile(f"{controllers}/Auth/{className}.py",
                           this.render(f"twofactor/{className}.stub", {"home": home}), force)
            this.appendExport(f"{controllers}/Auth", className)
        this.writeMigration("add_two_factor_columns_to_users_table",
                            "twofactor/add_two_factor_columns_to_users_table.stub", afterExisting=True)
        # The starter kit's pages are built from its Tailwind components; make:auth's are plain
        usesKit = (this.root() / views / "components" / "text-input.fang.html").exists()
        pages = "kit" if usesKit else "views"
        for name in ("confirm-password", "two-factor-challenge", "two-factor"):
            this.writeFile(f"{views}/auth/{name}.fang.html", this.render(f"twofactor/{pages}/auth.{name}.stub"), force)
        manualSteps = [step for step in (this.addMixinToUser(), this.addChallengeToLogin()) if step]
        this.addRoutes()
        this.newLine()
        this.info("Two-factor authentication installed.")
        for step in manualSteps:
            this.warn(step)
        this.comment("Next: venom migrate, then open /user/two-factor while logged in.")
        this.comment("For a QR code on that page: pip install segno. Without it the page shows the key to type.")
        return 0

    def homePath(this) -> str:
        """Where the app sends a user after login: /dashboard with the starter kit, else /home."""
        routes = this.root() / "routes" / "web.py"
        existing = routes.read_text(encoding="utf-8") if routes.exists() else ""
        return "/dashboard" if re.search(r"\.name\(\s*['\"]dashboard['\"]\s*\)", existing) else "/home"

    def addMixinToUser(this) -> str | None:
        """Add TwoFactorAuthenticatable to the User model. Returns what to do by hand when it cannot."""
        byHand = "Add TwoFactorAuthenticatable (from venom) to your User model's parent classes."
        path = this.root() / this.folderOf("models") / "User.py"
        if not path.exists():
            return byHand
        source = path.read_text(encoding="utf-8")
        if "TwoFactorAuthenticatable" in source:
            return None
        classLine = re.search(r"^class User\(([^)]*)\):", source, flags=re.MULTILINE)
        importLine = re.search(r"^from venom import ([^\n(]+)$", source, flags=re.MULTILINE)
        if classLine is None or importLine is None:
            return byHand
        names = sorted({name.strip() for name in importLine.group(1).split(",")} | {"TwoFactorAuthenticatable"})
        source = source.replace(importLine.group(0), "from venom import " + ", ".join(names), 1)
        source = source.replace(classLine.group(0), f"class User({classLine.group(1)}, TwoFactorAuthenticatable):", 1)
        path.write_text(source, encoding="utf-8", newline="\n")
        this.info("Added TwoFactorAuthenticatable to the User model")
        return None

    def addChallengeToLogin(this) -> str | None:
        """Make the LoginController ask for the code. Returns what to do by hand when it cannot."""
        byHand = ("In your login action, before Auth.attempt(...), add:\n"
                  "        if TwoFactor.required(credentials):\n"
                  "            return TwoFactor.challenge(request, remember=request.boolean('remember'))")
        path = this.root() / this.folderOf("controllers") / "Auth" / "LoginController.py"
        if not path.exists():
            return byHand
        source = path.read_text(encoding="utf-8")
        if "TwoFactor" in source:
            return None
        attempt = re.search(r"^([ \t]*)if Auth\.attempt\(credentials, remember=request\.boolean\('remember'\)\):\n",
                            source, flags=re.MULTILINE)
        importLine = re.search(r"^from venom import ([^\n(]+)$", source, flags=re.MULTILINE)
        if attempt is None or importLine is None:
            return byHand
        indent = attempt.group(1)
        challenge = (f"{indent}if TwoFactor.required(credentials):\n"
                     f"{indent}    return TwoFactor.challenge(request, remember=request.boolean('remember'))\n")
        names = sorted({name.strip() for name in importLine.group(1).split(",")} | {"TwoFactor"})
        source = source.replace(importLine.group(0), "from venom import " + ", ".join(names), 1)
        source = source.replace(attempt.group(0), challenge + attempt.group(0), 1)
        path.write_text(source, encoding="utf-8", newline="\n")
        this.info("Added the two-factor step to the LoginController")
        return None

    def addRoutes(this) -> None:
        routes = this.root() / "routes" / "web.py"
        existing = routes.read_text(encoding="utf-8") if routes.exists() else ""
        if "Auth.twoFactorRoutes()" in existing:
            return
        if re.search(r"^from venom import ([^\n(]+)$", existing, flags=re.MULTILINE):
            existing = re.sub(r"^from venom import ([^\n(]+)$",
                              lambda match: "from venom import " + ", ".join(sorted(
                                  {name.strip() for name in match.group(1).split(",")} | {"Auth"})),
                              existing, count=1, flags=re.MULTILINE)
        else:
            existing = "from venom import Auth\n\n" + existing
        addition = ("\n# Password confirmation, and two-factor authentication\n"
                    "Auth.confirmPasswordRoutes()\n"
                    "Auth.twoFactorRoutes()\n")
        routes.parent.mkdir(parents=True, exist_ok=True)
        routes.write_text(existing.rstrip("\n") + "\n" + addition, encoding="utf-8", newline="\n")
        this.info("Added the two-factor routes to routes/web.py")


class InstallApiCommand(RequiresVenomorm, ProjectCommand):
    signature = "install:api {--force : Overwrite existing files}"
    description = "Set up Sanctum API tokens: the personal_access_tokens migration and the api guard"

    def handle(this) -> int:
        this.writeMigration("create_personal_access_tokens_table", "auth/create_personal_access_tokens_table.stub")
        this._ensureApiGuard()
        this.info("API scaffolding installed. Run `venom migrate`, add HasApiTokens to your User model, "
                  "and guard routes with .middleware('auth:api').")
        return 0

    def _ensureApiGuard(this) -> None:
        configPath = this.root() / "config" / "auth.py"
        if not configPath.exists():
            this.writeFile("config/auth.py", this.render("auth/config_auth.stub"))
            return
        text = configPath.read_text(encoding="utf-8")
        if "'sanctum'" in text or '"sanctum"' in text:
            return
        marker = "'guards': {"
        if marker in text:
            text = text.replace(marker, marker + "\n        'api': {'driver': 'sanctum', 'provider': 'users'},", 1)
            configPath.write_text(text, encoding="utf-8", newline="\n")
            this.info("Added the `api` guard (sanctum) to config/auth.py")


class PassportInstallCommand(RequiresVenomorm, ProjectCommand):
    signature = "passport:install {--force : Overwrite existing files}"
    description = "Set up the Passport OAuth2 server: migrations, the api guard, a personal access client and a password grant client"

    def handle(this) -> int:
        created = this.writeMigration("create_oauth_tables", "auth/create_oauth_tables.stub")
        configPath = this.root() / "config" / "auth.py"
        if configPath.exists():
            text = configPath.read_text(encoding="utf-8")
            if "'passport'" not in text:
                if "'api': {'driver': 'sanctum'" in text:
                    text = text.replace("'api': {'driver': 'sanctum'", "'api': {'driver': 'passport'", 1)
                else:
                    text = text.replace("'guards': {", "'guards': {\n        'api': {'driver': 'passport', 'provider': 'users'},", 1)
                configPath.write_text(text, encoding="utf-8", newline="\n")
                this.info("The `api` guard in config/auth.py now uses passport")
        else:
            this.writeFile("config/auth.py", this.render("auth/config_auth.stub").replace(
                "'api': {'driver': 'sanctum', 'provider': 'users'}", "'api': {'driver': 'passport', 'provider': 'users'}"))
        if created:
            this.comment("Run `venom migrate`, then `venom passport:install` again to create the default clients.")
            return 0
        this._createClients()
        return 0

    def _createClients(this) -> None:
        from venom_auth.passport import ClientRepository, OAuthClient

        bootApplication()
        try:
            OAuthClient.query().count()
        except Exception:
            this.comment("The oauth tables are not migrated yet. Run `venom migrate`, then `venom passport:install` again.")
            return
        clients = ClientRepository()
        if OAuthClient.query().where("personal_access_client", True).exists():
            this.comment("Default clients already exist.")
            return
        personal, _secret = clients.createPersonalAccessClient(None, "Personal Access Client", "http://localhost")
        this.info(f"Personal access client created: {personal.id}")
        password, secret = clients.createPasswordGrantClient(None, "Password Grant Client", "http://localhost")
        this.info(f"Password grant client created: {password.id}")
        this.line(f"Client secret (shown once): {secret}")
        this.comment("Add `Passport.routes()` to routes/web.py and HasPassportTokens to your User model.")


class PassportClientCommand(RequiresVenomorm, ProjectCommand):
    signature = ("passport:client {--name= : The client name} {--redirect= : The redirect URI(s), comma separated}"
                 " {--user= : The owning user id} {--public : A public client (PKCE, no secret)}"
                 " {--personal : A personal access client} {--password : A password grant client}")
    description = "Create an OAuth client"

    def handle(this) -> int:
        from venom_auth.passport import ClientRepository

        bootApplication()
        name = this.option("name") or this.ask("What should we name the client?", "My Client")
        redirect = this.option("redirect") or ("http://localhost" if (this.option("personal") or this.option("password"))
                                               else this.ask("Where should we redirect the request after authorization?", "http://localhost/callback"))
        clients = ClientRepository()
        if this.option("personal"):
            client, secret = clients.createPersonalAccessClient(this.option("user"), name, redirect)
        elif this.option("password"):
            client, secret = clients.createPasswordGrantClient(this.option("user"), name, redirect)
        else:
            client, secret = clients.create(this.option("user"), name, redirect.split(","), confidential=not this.option("public"))
        this.info("New client created successfully.")
        this.line(f"Client ID: {client.id}")
        if secret:
            this.line(f"Client secret (shown once): {secret}")
        return 0


class AuthClearResetsCommand(ProjectCommand):
    signature = "auth:clear-resets {name? : The password broker}"
    description = "Flush expired password reset tokens"

    def handle(this) -> int:
        from venom_auth import Password

        bootApplication()
        Password.broker(this.argument("name")).getRepository().deleteExpired()
        this.info("Expired reset tokens cleared successfully.")
        return 0


class SessionTableCommand(RequiresVenomorm, ProjectCommand):
    signature = "session:table"
    description = "Create a migration for the sessions database table"

    def handle(this) -> int:
        this.writeMigration("create_sessions_table", "auth/create_sessions_table.stub")
        return 0


def _studly(name: str) -> str:
    return "".join(part[:1].upper() + part[1:] for part in re.split(r"[_\-\s]+", name) if part)
