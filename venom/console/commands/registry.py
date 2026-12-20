"""Framework commands added after the `venom.commands` entry points were last published. The
console registers them through the project command provider, so they work without reinstalling.
Each is loaded on its own: one that fails to import is skipped with a warning, like a broken plugin."""

from __future__ import annotations

import importlib
from typing import Any

FRAMEWORK_COMMANDS = {
    "queue:monitor": "venom.console.commands.queue:QueueMonitorCommand",
    "queue:prune-failed": "venom.console.commands.queue:QueuePruneFailedCommand",
    "queue:batches-table": "venom.console.commands.queue:QueueBatchesTableCommand",
    "queue:prune-batches": "venom.console.commands.queue:QueuePruneBatchesCommand",
    "make:observer": "venom.console.commands.make.more:MakeObserverCommand",
    "make:rule": "venom.console.commands.make.more:MakeRuleCommand",
    "make:provider": "venom.console.commands.make.more:MakeProviderCommand",
    "make:channel": "venom.console.commands.make.more:MakeChannelCommand",
    "make:exception": "venom.console.commands.make.more:MakeExceptionCommand",
    "make:cast": "venom.console.commands.make.more:MakeCastCommand",
    "make:enum": "venom.console.commands.make.more:MakeEnumCommand",
    "make:interface": "venom.console.commands.make.more:MakeInterfaceCommand",
    "make:class": "venom.console.commands.make.more:MakeClassCommand",
    "make:trait": "venom.console.commands.make.more:MakeTraitCommand",
    "make:scope": "venom.console.commands.make.more:MakeScopeCommand",
    "vendor:publish": "venom.console.commands.publish:VendorPublishCommand",
    "stub:publish": "venom.console.commands.publish:StubPublishCommand",
    "test": "venom.console.commands.test:TestCommand",
    "lang:publish": "venom.console.commands.publish:LangPublishCommand",
    "install:precognition": "venom.console.commands.precognition:InstallPrecognitionCommand",
    "install:async": "venom.console.commands.asynchronous:InstallAsyncCommand",
    "check:async": "venom.console.commands.check_async:CheckAsyncCommand",
}


def frameworkCommandClasses() -> list[type]:
    found = []
    for dotted in FRAMEWORK_COMMANDS.values():
        module, _colon, name = dotted.partition(":")
        found.append(getattr(importlib.import_module(module), name))
    return found


def registerFrameworkCommands(console: Any) -> None:
    existing = set(getattr(console, "_commands", {}) or {})
    for name, dotted in FRAMEWORK_COMMANDS.items():
        if name in existing:
            continue  # an entry point already provides it
        module, _colon, className = dotted.partition(":")
        try:
            console.add(getattr(importlib.import_module(module), className))
        except Exception as error:  # noqa: BLE001  (one broken command must not take the console down)
            console.output.warn(f"Skipping command \"{name}\" from {dotted}: {error}")


__all__ = ["FRAMEWORK_COMMANDS", "frameworkCommandClasses", "registerFrameworkCommands"]
