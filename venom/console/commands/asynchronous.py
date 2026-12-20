"""install:async: set an application up for `async def` controllers and middleware, where calls are awaited.

    venom install:async
    venom install:async --no-install      # write the files, install the packages yourself
    venom install:async --force           # write config/async.py again

It adds venom-framework[async] and the async driver of the default database connection to
pyproject.toml (and requirements.txt), installs them with pip, and writes config/async.py. It never
touches code you wrote, and running it twice changes nothing the second time.
"""

from __future__ import annotations

import os
import re
import runpy
import subprocess
import sys
from pathlib import Path
from typing import Any

from venom.console.commands.auth import ProjectCommand
from venom.console.commands.make.generator import stubPath

FRAMEWORK_PACKAGE = "venom-framework"
ORM_PACKAGE = "venom-orm"
# The first releases with async as it is now: one name per call, awaited in async code. An app made
# earlier has a lower minimum in its requirements, and pip would keep the older release installed.
FRAMEWORK_MINIMUM = "0.0.23"
ORM_MINIMUM = "0.0.12"
# The venom-orm extra with the async driver of each database driver
ORM_EXTRAS = {
    "sqlite": "async-sqlite",
    "pgsql": "async-pgsql",
    "postgres": "async-pgsql",
    "postgresql": "async-pgsql",
    "mysql": "async-mysql",
    "mariadb": "async-mysql",
}


class InstallAsyncCommand(ProjectCommand):
    signature = (
        "install:async"
        " {--no-install : Add the packages to pyproject.toml without installing them}"
        " {--force : Write config/async.py again even if it exists}"
    )
    description = "Set the application up for async controllers, middleware and database calls"

    def handle(this) -> int:
        root = this.root()
        changed: list[str] = []
        unchanged: list[str] = []

        driver = defaultDatabaseDriver(root)
        requirements = [f"{FRAMEWORK_PACKAGE}[async]>={FRAMEWORK_MINIMUM}"]
        extra = ORM_EXTRAS.get(driver or "")
        if extra:
            requirements.append(f"{ORM_PACKAGE}[{extra}]>={ORM_MINIMUM}")

        this.addToPyproject(root, requirements, changed, unchanged)
        this.addToRequirementsFile(root, requirements, changed, unchanged)
        this.writeConfig(root, changed, unchanged)

        if this.option("no-install"):
            unchanged.append("Packages not installed (--no-install): pip install " + " ".join(f'"{item}"' for item in requirements))
        else:
            this.comment("Installing " + ", ".join(requirements) + " ...")
            if this.runPip(requirements) != 0:
                this.error("pip could not install the packages. Run it yourself: pip install "
                           + " ".join(f'"{item}"' for item in requirements))
                this.report(changed, unchanged, driver, extra)
                return 1
            changed.append("Installed " + ", ".join(requirements))

        this.report(changed, unchanged, driver, extra)
        return 0

    # The packages -------------------------------------------------------------------------------------

    def addToPyproject(this, root: Path, requirements: list[str], changed: list[str], unchanged: list[str]) -> None:
        pyproject = root / "pyproject.toml"
        if not pyproject.is_file():
            unchanged.append("No pyproject.toml: the packages were not recorded there")
            return
        text = pyproject.read_text(encoding="utf-8")
        updated = addRequirementsToPyproject(text, requirements)
        if updated is None:
            unchanged.append("pyproject.toml has no [project] dependencies list: add "
                             + ", ".join(requirements) + " yourself")
        elif updated == text:
            unchanged.append("pyproject.toml already lists the async packages")
        else:
            _writeKeepingNewlines(pyproject, updated)
            changed.append("Added " + ", ".join(requirements) + " to pyproject.toml")

    def addToRequirementsFile(this, root: Path, requirements: list[str], changed: list[str], unchanged: list[str]) -> None:
        listing = root / "requirements.txt"
        if not listing.is_file():
            return
        text = listing.read_text(encoding="utf-8")
        updated = addRequirementsToList(text, requirements)
        if updated == text:
            unchanged.append("requirements.txt already lists the async packages")
        else:
            _writeKeepingNewlines(listing, updated)
            changed.append("Added " + ", ".join(requirements) + " to requirements.txt")

    def runPip(this, requirements: list[str]) -> int:
        return subprocess.run([sys.executable, "-m", "pip", "install", *requirements]).returncode

    # config/async.py ------------------------------------------------------------------------------------

    def writeConfig(this, root: Path, changed: list[str], unchanged: list[str]) -> None:
        target = root / "config" / "async.py"
        if target.exists() and not this.option("force"):
            unchanged.append("config/async.py already exists, left as it is (--force writes it again)")
            return
        existed = target.exists()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(stubPath("async.config.stub").read_text(encoding="utf-8"), encoding="utf-8")
        changed.append(("Replaced" if existed else "Created") + " config/async.py (async enabled)")

    # The summary ------------------------------------------------------------------------------------------

    def report(this, changed: list[str], unchanged: list[str], driver: str | None, extra: str | None) -> None:
        this.newLine()
        for line in changed:
            this.info(line)
        for line in unchanged:
            this.comment(line)
        if driver == "sqlsrv":
            this.comment("SQL Server has no async driver: awaited queries keep working, on worker threads, "
                         "so they never block the event loop.")
        elif not extra:
            this.comment(f"The default database driver ({driver or 'none found'}) has no async driver in "
                         f"VenomORM: its awaited queries run on worker threads.")
        this.newLine()
        this.line("Your controllers, middleware, models and tests were not changed: sync code keeps working as it is.")
        this.line("Write `async def` actions and middleware where they help, and await their calls there:")
        this.line("`await User.find(1)`, `await Storage.get(path)`. `venom check:async` finds a missing await.")
        this.line("The make: commands now write async classes; add --sync for a sync one.")


# Reading the project -------------------------------------------------------------------------------------


def defaultDatabaseDriver(root: Path) -> str | None:
    """The driver of the default database connection: DB_CONNECTION from the environment or .env,
    else config/database.py's default, then that connection's driver in config/database.py."""
    environment = {**_readEnvFile(root / ".env"), **os.environ}
    settings = _databaseConfig(root, environment)
    name = environment.get("DB_CONNECTION") or (settings or {}).get("default") or None
    if name is None:
        return None
    connection = ((settings or {}).get("connections") or {}).get(name)
    if isinstance(connection, dict) and connection.get("driver"):
        return str(connection["driver"]).lower()
    return str(name).lower()


def _readEnvFile(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for rawLine in path.read_text(encoding="utf-8").splitlines():
        line = rawLine.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _equals, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _databaseConfig(root: Path, environment: dict[str, str]) -> dict[str, Any] | None:
    """config/database.py, read with the .env values visible and without changing os.environ."""
    settings = root / "config" / "database.py"
    if not settings.is_file():
        return None
    added = {key: value for key, value in environment.items() if key not in os.environ}
    os.environ.update(added)
    try:
        values = runpy.run_path(str(settings)).get("config")
    except Exception:  # noqa: BLE001  (an unreadable config leaves the driver to DB_CONNECTION)
        return None
    finally:
        for key in added:
            os.environ.pop(key, None)
    return values if isinstance(values, dict) else None


# Editing dependency lists ------------------------------------------------------------------------------


_REQUIREMENT = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[([^\]]*)\])?(.*)$", re.DOTALL)


def _normalised(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _split(requirement: str) -> tuple[str, list[str], str]:
    """'venom-orm[pgsql]>=0.0.7,<0.1' as ('venom-orm', ['pgsql'], '>=0.0.7,<0.1')."""
    found = _REQUIREMENT.match(requirement)
    if found is None:
        return requirement.strip(), [], ""
    extras = [extra.strip() for extra in (found.group(2) or "").split(",") if extra.strip()]
    return found.group(1), extras, found.group(3)


def withExtras(existing: str, wanted: str) -> str:
    """The existing requirement with the wanted one's extras added. Its versions are kept, except
    a minimum (or a pin) below the wanted minimum, which is raised to it: the older release does
    not have the extras."""
    name, extras, rest = _split(existing)
    _wantedName, wantedExtras, wantedRest = _split(wanted)
    missing = [extra for extra in wantedExtras if extra not in extras]
    raisedRest = _withMinimum(rest, _minimumOf(wantedRest))
    if not missing and raisedRest == rest:
        return existing
    extrasText = f"[{','.join(extras + missing)}]" if extras or missing else ""
    return f"{name}{extrasText}{raisedRest}"


def _minimumOf(specifiers: str) -> str | None:
    found = re.search(r">=\s*([0-9][0-9A-Za-z.]*)", specifiers.split(";", 1)[0])
    return found.group(1) if found else None


def _versionKey(version: str) -> tuple:
    try:
        from packaging.version import Version

        return (Version(version),)
    except Exception:  # noqa: BLE001  (packaging missing, or a version it cannot read)
        return (tuple(int(part) if part.isdigit() else 0 for part in version.split(".")),)


def _withMinimum(rest: str, minimum: str | None) -> str:
    """The version part of a requirement with its minimum raised to `minimum` when lower. A pin
    (==, ~=) below it becomes the minimum; an entry with no minimum gets one. Markers stay."""
    if minimum is None:
        return rest
    specifiers, separator, marker = rest.partition(";")
    trailing = specifiers[len(specifiers.rstrip()):]
    parts = [part.strip() for part in specifiers.split(",") if part.strip()]
    lowerBound = None
    for position, part in enumerate(parts):
        found = re.match(r"(>=|==|~=)\s*([0-9][0-9A-Za-z.*]*)$", part)
        if found is None:
            continue
        lowerBound = position
        version = found.group(2).rstrip(".*")
        if _versionKey(version) < _versionKey(minimum):
            parts[position] = f">={minimum}"
        break
    if lowerBound is None:
        parts.insert(0, f">={minimum}")
    rebuilt = ",".join(parts) + trailing
    return rebuilt + separator + marker if separator else rebuilt


def addRequirementsToPyproject(text: str, requirements: list[str]) -> str | None:
    """The [project] dependencies with each requirement added: an extra merged into the package's
    existing entry, or a new entry at the end. None when there is no such list. Nothing else in the
    file changes."""
    span = _dependenciesSpan(text)
    if span is None:
        return None
    start, end = span
    listing = text[start:end]
    for requirement in requirements:
        listing = _addToArray(listing, requirement)
    updated = text[:start] + listing + text[end:]
    try:
        import tomllib

        tomllib.loads(updated)
    except Exception:  # noqa: BLE001  (never write a file that no longer parses)
        return None
    return updated


def _dependenciesSpan(text: str) -> tuple[int, int] | None:
    """Where the [project] table's `dependencies = [...]` array sits, brackets included."""
    section = re.search(r"(?m)^\[project\]\s*$", text)
    if section is None:
        return None
    nextSection = re.search(r"(?m)^\[", text[section.end():])
    sectionEnd = section.end() + nextSection.start() if nextSection else len(text)
    key = re.search(r"(?m)^dependencies\s*=\s*\[", text[section.end():sectionEnd])
    if key is None:
        return None
    start = section.end() + key.end() - 1
    depth, quote, index = 0, None, start
    while index < len(text):
        character = text[index]
        if quote:
            if character == "\\" and quote == '"':
                index += 2
                continue
            if character == quote:
                quote = None
        elif character in "\"'":
            quote = character
        elif character == "#":
            newline = text.find("\n", index)
            index = len(text) if newline == -1 else newline
            continue
        elif character == "[":
            depth += 1
        elif character == "]":
            depth -= 1
            if depth == 0:
                return start, index + 1
        index += 1
    return None


def _addToArray(listing: str, requirement: str) -> str:
    name = _normalised(_split(requirement)[0])
    for found in re.finditer(r"([\"'])(.*?)\1", listing):
        if _normalised(_split(found.group(2))[0]) == name:
            replaced = withExtras(found.group(2), requirement)
            if replaced == found.group(2):
                return listing
            quote = found.group(1)
            return listing[:found.start()] + quote + replaced + quote + listing[found.end():]
    inner = listing[1:-1]
    if "\n" not in inner:
        items = inner.strip().rstrip(",")
        separator = ", " if items else ""
        return f"[{items}{separator}\"{requirement}\"]"
    # One entry per line: a new line in the same indentation, after the last entry
    lines = inner.rstrip().split("\n")
    contentLines = [line for line in lines if line.strip() and not line.strip().startswith("#")]
    indentation = re.match(r"\s*", contentLines[-1]).group(0) if contentLines else "    "
    body = inner.rstrip()
    if contentLines and not body.rstrip().endswith(","):
        body = body + ","
    closing = inner[len(inner.rstrip()):]
    return "[" + body + "\n" + indentation + f"\"{requirement}\"," + (closing if "\n" in closing else "\n") + "]"


def addRequirementsToList(text: str, requirements: list[str]) -> str:
    """requirements.txt with each requirement added, the same way."""
    lines = text.splitlines()
    for requirement in requirements:
        name = _normalised(_split(requirement)[0])
        for position, line in enumerate(lines):
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", "-")):
                continue
            entry = stripped.split("#", 1)[0].strip()
            if _normalised(_split(entry)[0]) == name:
                lines[position] = line.replace(entry, withExtras(entry, requirement), 1)
                break
        else:
            lines.append(requirement)
    updated = "\n".join(lines)
    return updated + "\n" if text.endswith("\n") or not text else updated


def _writeKeepingNewlines(path: Path, text: str) -> None:
    """Write text back with the file's own line endings (CRLF stays CRLF)."""
    original = path.read_bytes()
    newline = "\r\n" if b"\r\n" in original else "\n"
    path.write_bytes(text.replace("\r\n", "\n").replace("\n", newline).encode("utf-8"))
