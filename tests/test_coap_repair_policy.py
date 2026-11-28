"""Connectivity Repairs survive real outages without flagging brief recovery."""
import asyncio
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components/philips_homeid_plus"


class LocalRepairPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_sync_health_never_invents_a_fresh_status_timestamp(self):
        self.coordinator.last_successful_update = None
        self.coordinator.last_transport_success = "2026-11-29T00:00:00+00:00"
        self.coordinator.has_fresh_status = False
        self.transport.track_transport(self.hass, self.entry)
        self.listeners[0]()
        status = self.transport.transport_diagnostics(self.hass, self.entry)
        self.assertTrue(status["available"])
        self.assertIsNone(status["last_successful_update"])
        self.assertFalse(status["has_fresh_status"])
        self.assertEqual(status["last_transport_success"], self.coordinator.last_transport_success)
        self.coordinator.last_successful_update = "2026-11-29T00:01:00+00:00"
        self.coordinator.has_fresh_status = True
        self.listeners[0]()
        self.assertEqual(self.transport.transport_diagnostics(self.hass, self.entry)["last_successful_update"],
                         self.coordinator.last_successful_update)

    def setUp(self):
        names = ("coap_policy", "coap_policy.const", "homeassistant", "homeassistant.core",
                 "homeassistant.helpers", "homeassistant.helpers.issue_registry")
        modules = {name: ModuleType(name) for name in names}
        modules["homeassistant.core"].callback = lambda callback: callback
        modules["coap_policy"].__path__ = [str(COMPONENT)]
        modules["coap_policy.const"].DOMAIN = "philips_homeid_plus"
        self.registry = SimpleNamespace(async_create_issue=Mock(), async_delete_issue=Mock(),
                                        IssueSeverity=SimpleNamespace(ERROR="error"))
        modules["homeassistant.helpers"].issue_registry = self.registry
        self.imports = patch.dict(sys.modules, modules)
        self.imports.start()
        self.addCleanup(self.imports.stop)
        self.transport = self.load("transport")
        self.repairs = self.load("repair_helpers")
        sys.modules["coap_policy.repair_helpers"] = self.repairs
        self.cleanup = []
        self.listeners = []
        self.coordinator = SimpleNamespace(last_update_success=True,
                                           async_add_listener=self.add_listener)
        self.hass = SimpleNamespace(data={"philips_homeid_plus": {"one": self.coordinator}})
        self.entry = SimpleNamespace(entry_id="one", title="Fixture purifier",
                                     data={"is_airpurifier_coap": True},
                                     async_on_unload=self.cleanup.append)

    def load(self, name):
        spec = importlib.util.spec_from_file_location(f"coap_policy.{name}", COMPONENT / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def add_listener(self, callback):
        self.listeners.append(callback)
        def unsubscribe():
            if callback in self.listeners:
                self.listeners.remove(callback)
        return Mock(side_effect=unsubscribe)

    async def test_brief_recovery_cancels_repair_and_keeps_health_truthful(self):
        with patch.object(asyncio.get_running_loop(), "call_later") as later:
            self.transport.track_transport(self.hass, self.entry)
            self.coordinator.last_update_success = False
            self.listeners[0]()
            self.assertFalse(self.transport.transport_diagnostics(self.hass, self.entry)["available"])
            later.assert_called_once()
            self.assertEqual(later.call_args.args[0], 300)
            self.registry.async_create_issue.assert_not_called()
            self.coordinator.last_update_success = True
            self.listeners[0]()
            later.return_value.cancel.assert_called_once()
            self.assertTrue(self.transport.transport_diagnostics(self.hass, self.entry)["available"])

    async def test_continuous_failure_reports_once_without_postponement(self):
        with patch.object(asyncio.get_running_loop(), "call_later") as later:
            self.transport.track_transport(self.hass, self.entry)
            self.coordinator.last_update_success = False
            for _ in range(4):
                self.listeners[0]()
            later.assert_called_once()
            later.call_args.args[1]()
            self.registry.async_create_issue.assert_called_once()
            for _ in range(4):
                self.listeners[0]()
            later.assert_called_once()
            self.coordinator.last_update_success = True
            self.listeners[0]()
            self.coordinator.last_update_success = False
            self.listeners[0]()
            self.assertEqual(later.call_count, 2)

    async def test_unload_cancels_pending_warning(self):
        with patch.object(asyncio.get_running_loop(), "call_later") as later:
            self.transport.track_transport(self.hass, self.entry)
            self.coordinator.last_update_success = False
            self.listeners[0]()
            for callback in self.cleanup:
                callback()
            later.return_value.cancel.assert_called_once()
            self.registry.async_create_issue.assert_not_called()

    async def test_every_unload_callback_returns_none_and_clears_owned_state(self):
        """HA treats any non-None cleanup result as an awaitable to schedule."""
        with patch.object(asyncio.get_running_loop(), "call_later") as later:
            self.transport.track_transport(self.hass, self.entry)
            remove_transport_listener = self.transport.subscribe_transport(
                self.hass, self.entry, Mock()
            )
            self.entry.async_on_unload(remove_transport_listener)
            self.coordinator.last_update_success = False
            self.listeners[0]()
            later.assert_called_once()
            for cleanup in self.cleanup:
                self.assertIsNone(cleanup(), "unload callback returned a non-awaitable value")
            self.assertEqual(self.listeners, [])
            self.assertNotIn("one", self.hass.data["philips_homeid_plus_transport"])
            self.assertNotIn("one", self.hass.data["philips_homeid_plus_transport_listeners"])
            later.return_value.cancel.assert_called_once()
            self.registry.async_create_issue.assert_not_called()
            # Config-entry and entity unload may both run removal callbacks.
            for cleanup in self.cleanup:
                self.assertIsNone(cleanup())
            later.return_value.cancel.assert_called_once()

    async def test_setup_failures_have_a_separate_persistent_threshold(self):
        with patch.object(self.repairs, "monotonic", side_effect=[100, 399, 400]):
            self.repairs.report_coap_setup_failure(self.hass, self.entry)
            self.repairs.report_coap_setup_failure(self.hass, self.entry)
            self.registry.async_create_issue.assert_not_called()
            self.repairs.report_coap_setup_failure(self.hass, self.entry)
            self.registry.async_create_issue.assert_called_once()
        self.repairs.clear_setup_issues(self.hass, self.entry)
        self.assertNotIn("one", self.hass.data["philips_homeid_plus_coap_setup_failures"])

    async def test_cache_does_not_create_a_repair_or_a_live_timestamp(self):
        self.coordinator.last_update_success = None
        with patch.object(asyncio.get_running_loop(), "call_later") as later:
            self.transport.track_transport(self.hass, self.entry)
            later.assert_not_called()
        self.assertIsNone(self.transport.transport_diagnostics(self.hass, self.entry)["last_successful_update"])
        self.registry.async_create_issue.assert_not_called()
