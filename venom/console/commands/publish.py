"""vendor:publish, stub:publish and lang:publish."""

from __future__ import annotations

import shutil
from pathlib import Path

from venom.console import Command
from venom.console.commands.make.generator import STUBS
from venom.support.project import NotAProject, basePath, bootApplication


class VendorPublishCommand(Command):
    signature = (
        "vendor:publish {--tag=* : The tags of the assets to publish}"
        " {--provider= : The service provider whose assets to publish}"
        " {--all : Publish everything every provider offers}"
        " {--force : Overwrite files that already exist}"
    )
    description = "Publish any publishable assets from vendor packages"

    def handle(this) -> int:
        from venom.foundation.provider import ServiceProvider

        # The providers fill the registry as they boot, so start from an empty one
        ServiceProvider.forgetPublishables()
        bootApplication()
        tags = [tag for tag in (this.option("tag") or []) if tag]
        provider = this.option("provider") or None
        if not tags and not provider and not this.hasOption("all"):
            providers = ServiceProvider.publishableProviders()
            groups = ServiceProvider.publishableGroups()
            if not providers:
                this.info("No publishable resources.")
                return 0
            this.line("Pass --provider, --tag or --all. Publishable:")
            for name in providers:
                this.line(f"  Provider: {name}")
            for name in groups:
                this.line(f"  Tag: {name}")
            return 0
        pairs: dict[str, str] = {}
        if this.hasOption("all"):
            pairs = ServiceProvider.pathsToPublish()
        elif tags:
            for tag in tags:
                pairs.update(ServiceProvider.pathsToPublish(provider, tag))
        else:
            pairs = ServiceProvider.pathsToPublish(provider)
        if not pairs:
            this.info("No publishable resources for tag [" + ", ".join(tags) + "]." if tags else "No publishable resources.")
            return 0
        for source, destination in pairs.items():
            this.publish(Path(source), Path(destination))
        this.info("Publishing complete.")
        return 0

    def publish(this, source: Path, destination: Path) -> None:
        force = this.hasOption("force")
        if source.is_dir():
            for file in sorted(item for item in source.rglob("*") if item.is_file()):
                this.copy(file, destination / file.relative_to(source), force)
        elif source.is_file():
            this.copy(source, destination, force)
        else:
            this.error(f"Can't locate path: <{source}>")

    def copy(this, source: Path, destination: Path, force: bool) -> None:
        shown = this.relative(destination)
        if destination.exists() and not force:
            this.comment(f"Skipped {shown} (already exists; use --force to overwrite).")
            return
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        this.line(f"Copied {shown}")

    def relative(this, path: Path) -> str:
        try:
            return path.resolve().relative_to(basePath()).as_posix()
        except (ValueError, NotAProject):
            return str(path)


class StubPublishCommand(Command):
    signature = (
        "stub:publish {--existing : Only overwrite stubs that were published before}"
        " {--force : Overwrite stubs that already exist}"
    )
    description = "Publish all stubs that are available for customization"

    def handle(this) -> int:
        try:
            root = basePath()
        except NotAProject as error:
            this.fail(str(error))
            raise
        target = root / "stubs"
        target.mkdir(exist_ok=True)
        for stub in sorted(STUBS.glob("*.stub")):
            destination = target / stub.name
            if this.hasOption("existing") and not destination.exists():
                continue
            if destination.exists() and not (this.hasOption("force") or this.hasOption("existing")):
                continue
            shutil.copyfile(stub, destination)
        this.info("Stubs published successfully. The make: commands use stubs/<name>.stub when it exists.")
        return 0


class LangPublishCommand(Command):
    signature = (
        "lang:publish {--existing : Publish and overwrite only the files that have already been published}"
        " {--force : Overwrite any existing files}"
    )
    description = "Publish all language files that are available for customization"

    def handle(this) -> int:
        from venom.translation import langPath, publishableFiles

        try:
            root = basePath()
        except NotAProject as error:
            this.fail(str(error))
            raise
        target = langPath(root) / "en"
        for name, content in publishableFiles().items():
            destination = target / name
            if this.hasOption("existing") and not destination.exists():
                continue
            if destination.exists() and not (this.hasOption("force") or this.hasOption("existing")):
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(content, encoding="utf-8", newline="\n")
        this.info("Language files published successfully.")
        return 0


__all__ = ["LangPublishCommand", "StubPublishCommand", "VendorPublishCommand"]
