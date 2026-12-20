"""Async tests: `async def` test methods on Venom's TestCase, and async test functions under `venom test`."""

import os
import subprocess
import sys
import unittest
from pathlib import Path

from venom.testing import TestCase

ROUTES = """
from venom import Route


@Route.get('/ping')
async def ping():
    return {'pong': True}
"""


def runCase(caseClass) -> unittest.TestResult:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(caseClass)
    return unittest.TextTestRunner(verbosity=0, stream=open(os.devnull, "w")).run(suite)


def test_an_async_test_method_is_awaited_with_async_set_up_and_tear_down(project):
    (project / "routes" / "web.py").write_text(ROUTES, encoding="utf-8")
    steps = []

    class PingTest(TestCase):
        async def asyncSetUp(this):
            import asyncio

            await asyncio.sleep(0)
            this.loop = asyncio.get_running_loop()
            steps.append("asyncSetUp")

        async def test_ping(this):
            import asyncio

            await asyncio.sleep(0)
            this.assertIs(asyncio.get_running_loop(), this.loop)
            this.get("/ping").assertOk().assertJson({"pong": True})
            steps.append("test")

        async def asyncTearDown(this):
            steps.append("asyncTearDown")

        def test_sync_still_works(this):
            this.get("/ping").assertOk()
            steps.append("sync test")

    result = runCase(PingTest)
    assert result.wasSuccessful(), result.failures or result.errors
    assert steps == ["asyncSetUp", "test", "asyncTearDown", "asyncSetUp", "sync test", "asyncTearDown"]


def test_a_failing_async_test_method_fails(project):
    class FailingTest(TestCase):
        async def test_fails(this):
            import asyncio

            await asyncio.sleep(0)
            this.assertEqual(1, 2)

    result = runCase(FailingTest)
    assert len(result.failures) == 1 and not result.errors


def test_the_pytest_plugin_runs_async_test_functions(tmp_path: Path):
    (tmp_path / "test_sample.py").write_text(
        "import asyncio\n\n\n"
        "async def test_passes():\n"
        "    await asyncio.sleep(0)\n\n\n"
        "async def test_fails():\n"
        "    await asyncio.sleep(0)\n"
        "    assert 1 == 2\n\n\n"
        "def test_sync():\n"
        "    assert True\n", encoding="utf-8")
    environment = {**os.environ, "PYTEST_PLUGINS": "venom.support.async_testing",
                   "PYTHONPATH": os.pathsep.join(sys.path)}
    finished = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path)],
                              cwd=tmp_path, env=environment, capture_output=True, text=True)
    assert "1 failed, 2 passed" in finished.stdout, finished.stdout + finished.stderr
    assert "test_fails" in finished.stdout


def test_venom_test_loads_the_plugin(project, monkeypatch):
    from tests.test_parallel_testing import consoleWithTheTestCommand

    console, _stream = consoleWithTheTestCommand()
    runs = []
    monkeypatch.setattr(subprocess, "run", lambda arguments, cwd=None, env=None: (
        runs.append((arguments, env)), subprocess.CompletedProcess(arguments, 0))[1])
    monkeypatch.setenv("PYTEST_PLUGINS", "myplugin")
    assert console.run(["test"]) == 0
    assert runs[-1][1]["PYTEST_PLUGINS"] == "myplugin,venom.support.async_testing"
    monkeypatch.setenv("PYTEST_PLUGINS", "venom.support.async_testing")
    assert console.run(["test"]) == 0
    assert runs[-1][1]["PYTEST_PLUGINS"] == "venom.support.async_testing"
