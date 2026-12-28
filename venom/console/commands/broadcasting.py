"""Broadcasting console commands: install:broadcasting, broadcast:serve."""

from __future__ import annotations

import os
import re
import secrets

from venom.console import Command
from venom.console.commands.auth import ProjectCommand
from venom.support.project import bootApplication


class InstallBroadcastingCommand(ProjectCommand):
    signature = "install:broadcasting {--force : Overwrite config/broadcasting.py and routes/channels.py}"
    description = "Set up broadcasting: the config, routes/channels.py and the app's keys in .env"

    def handle(this) -> int:
        force = bool(this.option("force"))
        this.writeFile("config/broadcasting.py", this.render("broadcasting.config.stub"), force)
        this.writeFile("routes/channels.py", this.render("channels.stub"), force)
        this._writeEnv()
        this.newLine()
        this.info("Broadcasting is ready. Start the websocket server with:")
        this.line("    venom broadcast:serve")
        this.newLine()
        this.comment("In the browser, connect with Laravel Echo and pusher-js; see /docs/1.x/broadcasting#client-side-installation.")
        return 0

    def _writeEnv(this) -> None:
        values = {
            "BROADCAST_CONNECTION": "venom",
            "BROADCAST_APP_ID": str(secrets.randbelow(900000) + 100000),
            "BROADCAST_APP_KEY": secrets.token_hex(10),
            "BROADCAST_APP_SECRET": secrets.token_hex(16),
            "BROADCAST_HOST": "127.0.0.1",
            "BROADCAST_PORT": "8080",
            "BROADCAST_SCHEME": "http",
        }
        for name in (".env", ".env.example"):
            path = this.root() / name
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            added = []
            for key, value in values.items():
                if re.search(rf"^{key}=", text, re.MULTILINE):
                    continue
                if name == ".env.example" and key in ("BROADCAST_APP_ID", "BROADCAST_APP_KEY", "BROADCAST_APP_SECRET"):
                    value = ""
                added.append(f"{key}={value}")
            if added:
                text = text.rstrip("\n") + "\n\n" + "\n".join(added) + "\n"
                path.write_text(text, encoding="utf-8", newline="\n")
                this.info(f"Added the broadcasting keys to {name}")


class BroadcastServeCommand(Command):
    signature = (
        "broadcast:serve"
        " {--host=0.0.0.0 : The address to listen on}"
        " {--port= : The port to listen on (BROADCAST_PORT, or 8080)}"
        " {--connection= : The broadcasting connection whose keys the server uses}"
    )
    description = "Start Venom's websocket server for broadcasting"

    def handle(this) -> int:
        try:
            import uvicorn
        except ImportError:
            this.fail("uvicorn is not installed. Run: pip install uvicorn")
            return 1
        bootApplication()
        from venom.broadcasting.server import serverFromConfig

        try:
            server = serverFromConfig(this.option("connection") or None)
        except ValueError as error:
            this.fail(str(error))
            return 1
        port = int(this.option("port") or os.environ.get("BROADCAST_PORT") or 8080)
        host = this.option("host")
        this.info(f"Broadcast server started: ws://{host}:{port}/app/{server.apps[0]['key']}")
        this.comment("Press Ctrl+C to stop.")
        uvicorn.run(server.asgi(), host=host, port=port, log_level="info")
        return 0
