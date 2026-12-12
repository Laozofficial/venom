"""Generators that are one stub and one folder."""

from pathlib import Path

from venom.console.commands.make.generator import GeneratorCommand, snake
from venom.console.commands.orm import RequiresVenomorm


class MakeRequestCommand(GeneratorCommand):
    signature = "make:request {name : The name of the form request} {--force : Overwrite if it exists}"
    description = "Create a new form request class"
    type = "Request"
    kind = "requests"
    suffix = "Request"

    def handle(this) -> int:
        return 0 if this.writeClass(this.qualifyClass(this.argument("name")), "request.stub", {}) else 1


class MakeResourceCommand(GeneratorCommand):
    signature = (
        "make:resource {name : The name of the API resource}"
        " {--c|collection : Create a resource collection}"
        " {--force : Overwrite if it exists}"
    )
    description = "Create a new API resource"
    type = "Resource"
    kind = "resources"
    suffix = "Resource"

    def handle(this) -> int:
        name = this.argument("name")
        if this.option("collection") or name.endswith("Collection"):
            className = name if name.endswith("Collection") else name + "Collection"
            resource = className[: -len("Collection")] + "Resource"
            return 0 if this.writeClass(className, "resource.collection.stub", {"resource": resource}) else 1
        return 0 if this.writeClass(this.qualifyClass(name), "resource.stub", {}) else 1


class MakePolicyCommand(GeneratorCommand):
    signature = (
        "make:policy {name : The name of the policy}"
        " {--m|model= : The model the policy applies to}"
        " {--force : Overwrite if it exists}"
    )
    description = "Create a new policy class"
    type = "Policy"
    kind = "policies"
    suffix = "Policy"

    def handle(this) -> int:
        className = this.qualifyClass(this.argument("name"))
        model = this.option("model") or className[: -len("Policy")]
        variable = snake(model)
        replacements = {
            "modelImport": f", {model}" if model != "User" else "",
            "modelVariable": variable or "model",
            "modelHint": f": {model}",
        }
        return 0 if this.writeClass(className, "policy.stub", replacements) else 1


class MakeMiddlewareCommand(GeneratorCommand):
    signature = ("make:middleware {name : The name of the middleware}"
                 " {--sync : Write a sync middleware even though the project uses async}"
                 " {--force : Overwrite if it exists}")
    description = "Create a new middleware class"
    type = "Middleware"
    kind = "middleware"

    def handle(this) -> int:
        return 0 if this.writeClass(this.qualifyClass(this.argument("name")), this.asyncVersion("middleware.stub"), {}) else 1


class MakeCommandCommand(GeneratorCommand):
    signature = (
        "make:command {name : The name of the command class}"
        " {--command= : The terminal command that will be used to invoke the class}"
        " {--force : Overwrite if it exists}"
    )
    description = "Create a new console command"
    type = "Console command"
    kind = "commands"
    suffix = "Command"

    def handle(this) -> int:
        className = this.qualifyClass(this.argument("name"))
        command = this.option("command") or "app:" + snake(className[: -len("Command")]).replace("_", "-")
        path = this.writeClass(className, "command.stub", {"command": command})
        if path:
            this.comment(f"Run it with: venom {command}  (commands in app/Console/Commands are found on their own)")
        return 0 if path else 1


class MakeViewCommand(GeneratorCommand):
    signature = "make:view {name : The dotted view name, like posts.index} {--force : Overwrite if it exists}"
    description = "Create a new view"
    type = "View"

    def handle(this) -> int:
        name = this.argument("name").strip()
        relativePath = name.replace(".", "/") + ".fang.html"
        path = this.kindPath("views") / relativePath
        if path.exists() and not this.option("force"):
            this.error(f"View already exists: {this.relativePath(path)}")
            return 1
        path.parent.mkdir(parents=True, exist_ok=True)
        title = name.split(".")[-1].replace("_", " ").title()
        path.write_text(this.render("view.stub", {"title": title}), encoding="utf-8", newline="\n")
        this.info(f"View [{this.relativePath(path)}] created successfully.")
        return 0


class MakeSeederCommand(RequiresVenomorm, GeneratorCommand):
    signature = "make:seeder {name : The name of the seeder} {--force : Overwrite if it exists}"
    description = "Create a new seeder class"
    type = "Seeder"
    kind = "seeders"
    suffix = "Seeder"

    def handle(this) -> int:
        return 0 if this.writeClass(this.qualifyClass(this.argument("name")), "seeder.stub", {}) else 1


class MakeComponentCommand(GeneratorCommand):
    signature = (
        "make:component {name : The component name, like alert or forms.input}"
        " {--force : Overwrite if it exists}"
    )
    description = "Create a new Fang component view"
    type = "Component"

    def handle(this) -> int:
        name = this.argument("name").strip().replace("/", ".").removeprefix("components.")
        relativePath = name.replace(".", "/") + ".fang.html"
        path = this.kindPath("views", "components") / relativePath
        if path.exists() and not this.option("force"):
            this.error(f"Component already exists: {this.relativePath(path)}")
            return 1
        path.parent.mkdir(parents=True, exist_ok=True)
        className = name.replace(".", "-")
        path.write_text(this.render("component.stub", {"path": name.replace(".", "/"), "tag": name, "className": className}),
                        encoding="utf-8", newline="\n")
        this.info(f"Component [{this.relativePath(path)}] created successfully.")
        this.comment(f"Use it as <x-{name}>...</x-{name}>")
        return 0


class MakeFactoryCommand(RequiresVenomorm, GeneratorCommand):
    signature = (
        "make:factory {name : The name of the factory}"
        " {--m|model= : The model the factory builds}"
        " {--force : Overwrite if it exists}"
    )
    description = "Create a new model factory"
    type = "Factory"
    kind = "factories"
    suffix = "Factory"

    def handle(this) -> int:
        className = this.qualifyClass(this.argument("name"))
        model = this.option("model") or className[: -len("Factory")]
        return 0 if this.writeClass(className, "factory.stub", {"model": model}) else 1


class MakeTestCommand(GeneratorCommand):
    signature = (
        "make:test {name : The name of the test class}"
        " {--u|unit : Create a unit test in tests/Unit instead of a feature test}"
        " {--force : Overwrite if it exists}"
    )
    description = "Create a new test class"
    type = "Test"
    suffix = "Test"
    exportClass = False

    kind = "tests"

    def destination(this, className: str) -> Path:
        folder = this.kindPath("tests", "Unit" if this.option("unit") else "Feature")
        return folder.joinpath(*getattr(this, "subfolders", ())) / f"{className}.py"

    def handle(this) -> int:
        stub = "test.unit.stub" if this.option("unit") else "test.stub"
        path = this.writeClass(this.qualifyClass(this.argument("name")), stub, {})
        if path is None:
            return 1
        this.line(f"Run it with: pytest {path.relative_to(this.root()).as_posix()}")
        return 0
