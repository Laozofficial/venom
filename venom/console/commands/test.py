"""`venom test`: run the application's tests, as `php artisan test`.

    venom test
    venom test tests/Feature/PostTest.py --filter=validation --stop-on-failure
    venom test --parallel --processes=4 --recreate-databases
    venom test -- -v --lf

The tests run on pytest; everything after `--` is handed to it as written. `async def` tests run
too: the command loads venom.support.async_testing for them. --parallel spreads them
over several processes with pytest-xdist, each with its own test database (ParallelTesting).
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

from venom.console import Command

ASYNC_TESTING = "venom.support.async_testing"


class TestCommand(Command):
    signature = (
        "test {paths?* : The files, folders or tests to run. Everything after -- is passed to pytest}"
        " {--filter= : Run only the tests whose names match}"
        " {--stop-on-failure : Stop at the first test that fails}"
        " {--p|parallel : Run the tests in several processes}"
        " {--processes= : The number of processes for --parallel. One per CPU core when left out}"
        " {--recreate-databases : With --parallel, drop each process's test database and create it again}"
    )
    description = "Run the application tests"

    def handle(this) -> int:
        if importlib.util.find_spec("pytest") is None:
            this.fail("Tests run on pytest, which is not installed. Install it with: pip install pytest")
        arguments = [sys.executable, "-m", "pytest", *this.argument("paths")]
        if this.option("filter"):
            arguments += ["-k", this.option("filter")]
        if this.option("stop-on-failure"):
            arguments.append("-x")
        environment = dict(os.environ)
        # `async def test_...` functions run without another plugin (venom.support.async_testing)
        plugins = [name for name in environment.get("PYTEST_PLUGINS", "").split(",") if name.strip()]
        if ASYNC_TESTING not in plugins:
            environment["PYTEST_PLUGINS"] = ",".join([*plugins, ASYNC_TESTING])
        if this.option("parallel") or this.option("processes"):
            arguments += ["-n", this.processes()]
            if this.option("recreate-databases"):
                environment["VENOM_PARALLEL_TESTING_RECREATE_DATABASES"] = "1"
        return subprocess.run(arguments, cwd=this.root(), env=environment).returncode

    def processes(this) -> str:
        """What pytest-xdist's -n takes: a number, or auto for one process per CPU core."""
        if importlib.util.find_spec("xdist") is None:
            this.fail(
                "Running tests in parallel needs pytest-xdist, which is not installed. "
                "Install it with: pip install pytest-xdist (or pip install \"venom-framework[parallel]\")")
        processes = str(this.option("processes") or "auto")
        if processes != "auto" and not (processes.isdigit() and int(processes) > 0):
            this.fail(f"--processes takes a number above zero, not \"{processes}\".")
        return processes

    def root(this) -> Path:
        from venom.console.project import projectRoot

        return projectRoot() or Path.cwd()
