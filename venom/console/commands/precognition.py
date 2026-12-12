"""install:precognition: the browser helper for live validation."""

from __future__ import annotations

from venom.console.commands.auth import ProjectCommand
from venom.console.commands.make.generator import stubPath


class InstallPrecognitionCommand(ProjectCommand):
    signature = "install:precognition {--force : Overwrite public/js/precognition.js}"
    description = "Publish the browser helper that validates a form through a precognitive route"

    def handle(this) -> int:
        target = this.root() / "public" / "js" / "precognition.js"
        if target.exists() and not this.option("force"):
            this.comment("Skipped public/js/precognition.js (already exists; use --force to overwrite).")
            return 0
        target.parent.mkdir(parents=True, exist_ok=True)
        script = stubPath("precognition/precognition.js.stub").read_text(encoding="utf-8")
        target.write_text(script, encoding="utf-8", newline="\n")
        this.info("Created public/js/precognition.js")
        this.newLine()
        this.comment("Load it with <script src=\"/js/precognition.js\"></script>, add the `precognitive` middleware "
                     "to the form's route, then call Precognition.watch(form).")
        return 0
