"""A pytest plugin that runs `async def test_...` functions, with nothing else to install.

`venom test` loads it. To run the tests with plain `pytest` too, name it in tests/conftest.py:

    pytest_plugins = ["venom.support.async_testing"]

    async def test_the_report_counts_orders():
        assert await Order.query().countAsync() == 3

Each async test gets an event loop of its own. A test marked for another plugin
(@pytest.mark.asyncio, @pytest.mark.anyio, @pytest.mark.trio) is left to that plugin.
Venom's TestCase does not need this plugin: its `async def` test methods always run.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

import pytest

OTHER_PLUGINS = ("asyncio", "anyio", "trio")


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem: Any) -> bool | None:
    test = pyfuncitem.obj
    if not inspect.iscoroutinefunction(test):
        return None
    if any(pyfuncitem.get_closest_marker(name) is not None for name in OTHER_PLUGINS):
        return None
    arguments = {name: pyfuncitem.funcargs[name] for name in pyfuncitem._fixtureinfo.argnames}
    with asyncio.Runner() as runner:
        runner.run(test(**arguments))
    return True
