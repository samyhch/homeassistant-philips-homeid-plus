"""A reload must stop the owned observation; retained timer cleanup is safe."""
import asyncio
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

FOLDER = Path(__file__).resolve().parents[1] / "custom_components/philips_homeid_plus/airpurifier"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, FOLDER / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CoAPLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_shutdown_awaits_observer_cleanup_before_closing_client(self):
        modules = {name: ModuleType(name) for name in (
            "aioairctrl", "homeassistant", "homeassistant.core", "homeassistant.exceptions", "coap_fixture",
            "coap_fixture.airpurifier", "coap_fixture.airpurifier.coap", "coap_fixture.action_errors")}
        modules["aioairctrl"].CoAPClient = object
        modules["homeassistant.core"].CALLBACK_TYPE = object
        modules["homeassistant.core"].HomeAssistant = object
        modules["homeassistant.core"].callback = lambda callback: callback
        modules["homeassistant.exceptions"].ConfigEntryNotReady = RuntimeError
        class CommandClient:
            def __init__(self, client):
                self._client = client

            def __getattr__(self, name):
                return getattr(self._client, name)
        modules["coap_fixture.action_errors"].CoAPCommandClient = CommandClient
        lifecycle = []
        async def observe(client):
            try:
                yield {"power": 1}, 60
                await asyncio.Event().wait()
            finally:
                lifecycle.append("observer_closed")
        modules["coap_fixture.airpurifier.coap"].observe_status = observe
        modules["coap_fixture.airpurifier.coap"].DEFAULT_MAX_AGE = 60
        with patch.dict(sys.modules, modules):
            module = load("coap_fixture.airpurifier.coordinator", "coordinator.py")
        async def shutdown():
            lifecycle.append("client_closed")
        client = SimpleNamespace(shutdown=AsyncMock(side_effect=shutdown))
        coordinator = module.Coordinator(None, client, "192.0.2.1", {})
        await coordinator.async_first_refresh()
        await coordinator.shutdown()
        self.assertEqual(lifecycle, ["observer_closed", "client_closed"])
        client.shutdown.assert_awaited_once()

    async def test_timer_shutdown_while_callback_is_running(self):
        timer_module = load("timer_shutdown_fixture", "timer.py")
        entered = asyncio.Event()
        async def callback():
            entered.set()
            await asyncio.Event().wait()
        timer = timer_module.Timer(0, callback)
        timer.setAutoRestart(True)
        await asyncio.wait_for(entered.wait(), 1)
        await timer.async_shutdown()
        self.assertIsNone(timer._task)
        self.assertFalse(timer._auto_restart)
