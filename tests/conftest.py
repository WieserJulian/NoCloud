"""Pytest configuration for OpenHome tests.

Adds the project root to ``sys.path`` so tests can import
``custom_components.openhome_local.*`` as a namespace package. Driver modules are
designed to be importable WITHOUT Home Assistant installed (no top-level
``homeassistant`` imports), so unit tests run in a plain Python env.

The ``pytest_pyfunc_call`` hook below provides minimal async-test support
(``async def test_*`` runs via ``asyncio.run``) so the test-suite works even
without the ``pytest-asyncio`` plugin installed.
"""
from __future__ import annotations

import asyncio
import inspect
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]  # .../openhome
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def pytest_pyfunc_call(pyfuncitem):
    """Run ``async def`` test functions without pytest-asyncio."""
    func = pyfuncitem.obj
    if inspect.iscoroutinefunction(func):
        kwargs = {
            argname: pyfuncitem.funcargs[argname]
            for argname in pyfuncitem._fixtureinfo.argnames
        }
        asyncio.run(func(**kwargs))
        return True
    return None


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "asyncio: run this coroutine test via asyncio.run"
    )