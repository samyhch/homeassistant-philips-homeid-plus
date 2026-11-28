"""Recover CoAP push streams without a second observer or stale availability."""

import asyncio
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch


FOLDER = (Path(__file__).resolve().parents[1] / "custom_components"
          / "philips_homeid_plus" / "airpurifier")
END = object()


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, FOLDER / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class Message:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)
        self.opt = SimpleNamespace(observe=None)


class CommandClient:
    """Forward commands as the production translation wrapper does."""

    def __init__(self, client):
        self._client = client

    def __getattr__(self, name):
        return getattr(self._client, name)

    async def set_control_value(self, *args, **kwargs):
        return await self._client.set_control_value(*args, **kwargs)

    async def set_control_values(self, *args, **kwargs):
        return await self._client.set_control_values(*args, **kwargs)


def fixture_modules():
    modules = {name: ModuleType(name) for name in (
        "aioairctrl", "aiocoap", "homeassistant", "homeassistant.core",
        "homeassistant.exceptions", "recovery_fixture",
        "recovery_fixture.airpurifier", "recovery_fixture.action_errors",
    )}
    modules["recovery_fixture"].__path__ = [str(FOLDER.parent)]
    modules["recovery_fixture.airpurifier"].__path__ = [str(FOLDER)]
    modules["aioairctrl"].CoAPClient = SimpleNamespace(create=AsyncMock())
    modules["aiocoap"].Message = Message
    modules["aiocoap"].GET = 1
    modules["aiocoap"].NON = 1
    modules["homeassistant.core"].CALLBACK_TYPE = object
    modules["homeassistant.core"].HomeAssistant = object
    modules["homeassistant.core"].callback = lambda callback: callback
    modules["homeassistant.exceptions"].ConfigEntryNotReady = type(
        "ConfigEntryNotReady", (Exception,), {})
    modules["recovery_fixture.action_errors"].CoAPCommandClient = CommandClient
    return modules


class StreamClient:
    """A finite or silent push stream, with lifecycle ordering observable."""

    def __init__(self, name, lifecycle):
        self.name = name
        self.lifecycle = lifecycle
        self.events = asyncio.Queue()
        self.started = asyncio.Event()
        self.closed = False
        self.starts = 0
        self.shutdown = AsyncMock(side_effect=self._shutdown)
        self.get_status = AsyncMock(side_effect=AssertionError("extra observer"))
        self._sync = AsyncMock()
        self.set_control_value = AsyncMock(return_value=True)
        self.set_control_values = AsyncMock(return_value=True)

    async def _shutdown(self):
        self.closed = True
        self.lifecycle.append((self.name, "shutdown"))

    async def observe(self):
        self.starts += 1
        self.lifecycle.append((self.name, "observe"))
        self.started.set()
        try:
            while True:
                item = await self.events.get()
                if item is END:
                    return
                if isinstance(item, BaseException):
                    raise item
                if self.closed:
                    raise AssertionError("old client used after shutdown")
                yield item
        finally:
            self.lifecycle.append((self.name, "cancel_observe"))

    def push(self, value, max_age=60):
        self.events.put_nowait(({"value": value}, max_age))


async def until(predicate, timeout=1):
    async def wait():
        while not predicate():
            await asyncio.sleep(0)
    await asyncio.wait_for(wait(), timeout)


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.imports = patch.dict(sys.modules, fixture_modules())
        self.imports.start()
        self.addCleanup(self.imports.stop)
        self.adapter = load("recovery_fixture.airpurifier.coap", "coap.py")
        self.module = load("recovery_fixture.airpurifier.coordinator", "coordinator.py")
        self.lifecycle = []
        self.first = StreamClient("first", self.lifecycle)
        self.second = StreamClient("second", self.lifecycle)
        self.clients = [self.second]

        async def create(*args, **kwargs):
            if self.clients:
                return self.clients.pop(0)
            await asyncio.Event().wait()

        self.create = self.module.CoAPClient.create = AsyncMock(side_effect=create)
        self.stream_patch = patch.object(self.module, "observe_status", lambda client: client.observe())
        self.stream_patch.start()
        self.addCleanup(self.stream_patch.stop)
        self.time_patch = patch.multiple(self.module, CREATE_TIMEOUT=.08,
            PROBE_TIMEOUT=.08, DEFAULT_MAX_AGE=.01, SHUTDOWN_TIMEOUT=.08,
            FIRST_REFRESH_TIMEOUT=.3, RETRY_BASE_DELAY=.001, RETRY_MAX_DELAY=.005,
            MIN_WATCHDOG_TIMEOUT=.001)
        self.time_patch.start()
        self.addCleanup(self.time_patch.stop)
        self.coordinator = self.module.Coordinator(None, self.first, "192.0.2.1", {"value": "cached"})
        self.addAsyncCleanup(self.coordinator.shutdown)

    async def healthy(self, max_age=60):
        self.first.push(1, max_age)
        await self.coordinator.async_first_refresh()
        self.assertTrue(self.coordinator.last_update_success)

    async def test_bootstrap_waits_for_fresh_packet_and_reuses_one_observation(self):
        refresh = asyncio.create_task(self.coordinator.async_first_refresh())
        await self.first.started.wait()
        self.assertFalse(refresh.done(), "cached status must not satisfy first refresh")
        self.assertIsNone(self.coordinator.last_successful_update)
        self.first.push(1, 123)
        await asyncio.wait_for(refresh, 1)
        listener = Mock()
        remove = self.coordinator.async_add_listener(listener)
        self.first.push(2, 123)
        await until(lambda: self.coordinator.status == {"value": 2})
        self.assertEqual(self.first.starts, 1)
        self.first.get_status.assert_not_awaited()
        self.create.assert_not_awaited()
        self.assertEqual(self.coordinator.last_max_age, 123)
        listener.assert_called()
        remove()

    async def test_end_of_stream_recovers_immediately_without_waiting_for_watchdog(self):
        health = []
        self.coordinator.async_add_listener(lambda: health.append(self.coordinator.last_update_success))
        await self.healthy(max_age=3600)
        self.first.events.put_nowait(END)
        await asyncio.wait_for(self.second.started.wait(), .5)
        self.assertIn(False, health)
        self.assertTrue(self.coordinator.last_update_success)
        self.assertFalse(self.coordinator.has_fresh_status)
        self.assertLess(self.lifecycle.index(("first", "cancel_observe")),
                        self.lifecycle.index(("first", "shutdown")))
        self.assertLess(self.lifecycle.index(("first", "shutdown")),
                        self.lifecycle.index(("second", "observe")))
        self.second.push(3)
        await until(lambda: self.coordinator.status == {"value": 3})
        self.assertTrue(self.coordinator.last_update_success)
        self.assertIsNone(self.coordinator.failure_since)
        self.assertIsNone(self.coordinator.last_exception)

    async def test_stream_exception_closes_old_observer_before_replacement(self):
        health = []
        self.coordinator.async_add_listener(lambda: health.append(self.coordinator.last_update_success))
        await self.healthy()
        self.first.events.put_nowait(ConnectionError("fixture"))
        await asyncio.wait_for(self.second.started.wait(), .5)
        self.first.shutdown.assert_awaited_once()
        self.assertLess(self.lifecycle.index(("first", "cancel_observe")),
                        self.lifecycle.index(("first", "shutdown")))
        self.assertIn(False, health)
        self.assertTrue(self.coordinator.last_update_success)
        self.assertFalse(self.coordinator.has_fresh_status)
        self.second.push(4)
        await until(lambda: self.coordinator.status == {"value": 4})
        self.assertTrue(self.coordinator.last_update_success)

    async def test_silent_initial_response_preserves_live_client_and_awaits_real_status(self):
        refresh = asyncio.create_task(self.coordinator.async_first_refresh())
        await until(lambda: self.first._sync.await_count > 0, timeout=.2)
        self.assertTrue(self.coordinator.last_update_success)
        self.assertFalse(self.coordinator.has_fresh_status)
        self.assertIsNone(self.coordinator.last_successful_update)
        self.first.shutdown.assert_not_awaited()
        self.create.assert_not_awaited()
        self.first.push(5)
        await asyncio.wait_for(refresh, 1)
        self.assertEqual(self.coordinator.status, {"value": 5})
        self.assertTrue(self.coordinator.last_update_success)

    async def test_quiet_observer_probes_without_hard_reset_or_false_offline(self):
        await self.healthy(max_age=.01)
        stamp = self.coordinator.last_successful_update
        await until(lambda: self.first._sync.await_count >= 2, timeout=.2)
        self.assertTrue(self.coordinator.last_update_success)
        self.assertFalse(self.coordinator.has_fresh_status)
        self.assertTrue(self.coordinator.status_stale)
        self.assertEqual(self.coordinator.last_successful_update, stamp)
        self.assertIsNotNone(self.coordinator.last_transport_success)
        self.first.shutdown.assert_not_awaited()
        self.create.assert_not_awaited()

    async def test_repeated_reconnect_requests_are_singleflight_and_preserve_health(self):
        await self.healthy()
        await asyncio.gather(*(self.coordinator.reconnect() for _ in range(10)))
        # Scheduling a replacement is not itself evidence that the appliance failed.
        self.assertTrue(self.coordinator.last_update_success)
        await asyncio.wait_for(self.second.started.wait(), .5)
        self.assertTrue(self.coordinator.last_update_success)
        self.second.push(6)
        await until(lambda: self.coordinator.status == {"value": 6})
        self.create.assert_awaited_once()
        self.assertEqual(self.second.starts, 1)
        self.assertLess(self.lifecycle.index(("first", "cancel_observe")),
                        self.lifecycle.index(("first", "shutdown")))

    async def test_failed_create_is_bounded_and_uses_backoff_without_overlap(self):
        await self.healthy()
        calls = 0
        active = 0
        peak = 0

        async def failing_create(*args, **kwargs):
            nonlocal calls, active, peak
            calls += 1
            active += 1
            peak = max(peak, active)
            try:
                if calls == 1:
                    await asyncio.Event().wait()
                return self.second
            finally:
                active -= 1

        self.create.side_effect = failing_create
        self.first.events.put_nowait(ConnectionError("lost"))
        await asyncio.wait_for(self.second.started.wait(), .5)
        self.assertEqual(calls, 2)
        self.assertEqual(peak, 1)
        self.assertTrue(self.coordinator.last_update_success)
        self.assertFalse(self.coordinator.has_fresh_status)
        self.second.push(7)
        await until(lambda: self.coordinator.status == {"value": 7})
        self.assertTrue(self.coordinator.last_update_success)

    async def test_unload_during_connection_attempt_cancels_recovery_and_never_restarts(self):
        await self.healthy()
        connecting = asyncio.Event()
        cancelled = asyncio.Event()

        async def pending_create(*args, **kwargs):
            connecting.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.create.side_effect = pending_create
        self.first.events.put_nowait(ConnectionError("lost"))
        await asyncio.wait_for(connecting.wait(), .5)
        await self.coordinator.shutdown()
        self.assertTrue(cancelled.is_set())
        count = self.create.await_count
        await self.coordinator.reconnect()
        self.coordinator.async_add_listener(Mock())
        await asyncio.sleep(.02)
        self.assertEqual(self.create.await_count, count)

    async def test_listener_removal_and_shutdown_are_idempotent(self):
        await self.healthy()
        remove = self.coordinator.async_add_listener(Mock())
        await self.coordinator.shutdown()
        remove()
        remove()
        await self.coordinator.shutdown()
        self.first.shutdown.assert_awaited_once()

    async def test_cancelling_startup_closes_the_pending_observation(self):
        refresh = asyncio.create_task(self.coordinator.async_first_refresh())
        await self.first.started.wait()
        refresh.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await refresh
        self.first.shutdown.assert_awaited_once()
        self.assertIn(("first", "cancel_observe"), self.lifecycle)
        self.create.assert_not_awaited()

    async def test_startup_budget_exhaustion_stops_retries_and_rejects_cached_state(self):
        self.clients.clear()
        with self.assertRaises(self.module.ConfigEntryNotReady):
            await self.coordinator.async_first_refresh()
        self.assertIsNone(self.coordinator.last_successful_update)
        self.first.shutdown.assert_awaited_once()
        calls = self.create.await_count
        await asyncio.sleep(.02)
        self.assertEqual(self.create.await_count, calls)
        self.assertEqual(self.coordinator.connection_state, "stopped")

    async def test_one_failing_listener_does_not_break_observation_or_other_listeners(self):
        bad = Mock(side_effect=RuntimeError("fixture listener"))
        good = Mock()
        self.coordinator.async_add_listener(bad)
        self.coordinator.async_add_listener(good)
        with self.assertLogs(self.module._LOGGER, level="ERROR"):
            await self.healthy()
        good.assert_called()
        self.assertTrue(self.coordinator.last_update_success)
        self.create.assert_not_awaited()

    async def test_shutdown_during_context_cleanup_finishes_cleanup_once(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def blocked_shutdown():
            entered.set()
            await release.wait()
            self.lifecycle.append(("first", "shutdown_completed"))

        self.first.shutdown.side_effect = blocked_shutdown
        await self.healthy()
        self.first.events.put_nowait(ConnectionError("lost"))
        await asyncio.wait_for(entered.wait(), .5)
        shutdown = asyncio.create_task(self.coordinator.shutdown())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertFalse(shutdown.done(), "unload must await context cleanup")
        release.set()
        await asyncio.wait_for(shutdown, .5)
        self.first.shutdown.assert_awaited_once()
        self.assertIn(("first", "shutdown_completed"), self.lifecycle)
        self.create.assert_not_awaited()

    async def test_initial_response_then_eof_does_not_reset_failure_backoff(self):
        retries = []
        self.coordinator.async_add_listener(lambda: retries.append(self.coordinator.retry_count))
        third = StreamClient("third", self.lifecycle)
        self.clients.append(third)
        self.module.RETRY_BASE_DELAY = .06
        self.module.RETRY_MAX_DELAY = .06
        await self.healthy()
        self.first.events.put_nowait(ConnectionError("lost"))
        await asyncio.wait_for(self.second.started.wait(), .5)
        before = asyncio.get_running_loop().time()
        self.second.push(2)
        self.second.events.put_nowait(END)
        await asyncio.wait_for(third.started.wait(), .5)
        elapsed = asyncio.get_running_loop().time() - before
        self.assertGreaterEqual(elapsed, .04)
        self.assertIn(2, retries)

    async def test_deliberate_reconnect_does_not_invent_fresh_status(self):
        await self.healthy(max_age=.01)
        stamp = self.coordinator.last_successful_update
        await self.coordinator.reconnect()
        await asyncio.wait_for(self.second.started.wait(), .5)
        self.assertTrue(self.coordinator.last_update_success)
        self.assertFalse(self.coordinator.has_fresh_status)
        self.assertEqual(self.coordinator.last_successful_update, stamp)

    async def test_cached_setup_starts_without_waiting_for_event_driven_first_response(self):
        await asyncio.wait_for(self.coordinator.async_start(), .1)
        await self.first.started.wait()
        self.assertTrue(self.coordinator.last_update_success)
        self.assertFalse(self.coordinator.has_fresh_status)
        self.assertTrue(self.coordinator.status_stale)
        self.assertIsNone(self.coordinator.last_successful_update)
        self.assertEqual(self.coordinator.status, {"value": "cached"})

    async def test_failed_liveness_probe_causes_real_offline_and_serial_reconnect(self):
        health = []
        self.coordinator.async_add_listener(lambda: health.append(self.coordinator.last_update_success))
        self.first._sync.side_effect = ConnectionError("probe failed")
        await self.healthy(max_age=.01)
        await asyncio.wait_for(self.second.started.wait(), .2)
        self.assertIn(False, health)
        self.first.shutdown.assert_awaited_once()
        self.assertTrue(self.coordinator.last_update_success)
        self.assertFalse(self.coordinator.has_fresh_status)

    async def test_packet_during_liveness_probe_retains_existing_observer(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def probe():
            entered.set()
            await release.wait()

        self.first._sync.side_effect = probe
        await self.healthy(max_age=.01)
        await asyncio.wait_for(entered.wait(), .2)
        self.first.push(9)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        release.set()
        await until(lambda: self.coordinator.status == {"value": 9})
        self.assertEqual(self.first.starts, 1)
        self.assertTrue(self.coordinator.has_fresh_status)
        self.first.shutdown.assert_not_awaited()
        self.create.assert_not_awaited()

    async def test_commands_wait_for_liveness_probe_without_replaying_writes(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def probe():
            entered.set()
            await release.wait()

        self.first._sync.side_effect = probe
        await self.healthy(max_age=.01)
        await asyncio.wait_for(entered.wait(), .2)
        command = asyncio.create_task(self.coordinator.client.set_control_value("power", 1))
        await asyncio.sleep(0)
        self.first.set_control_value.assert_not_awaited()
        release.set()
        self.assertTrue(await asyncio.wait_for(command, .2))
        self.first.set_control_value.assert_awaited_once_with("power", 1)

    async def test_valid_packet_during_failed_probe_prevents_false_offline(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        health = []
        self.coordinator.async_add_listener(lambda: health.append(self.coordinator.last_update_success))

        async def probe():
            entered.set()
            await release.wait()
            raise TimeoutError("lost nonce response")

        self.first._sync.side_effect = probe
        await self.healthy(max_age=.01)
        await asyncio.wait_for(entered.wait(), .2)
        self.first.push(9)
        release.set()
        await until(lambda: self.coordinator.status == {"value": 9})
        self.assertTrue(self.coordinator.last_update_success)
        self.assertTrue(self.coordinator.has_fresh_status)
        self.assertFalse(self.coordinator.status_stale)
        self.assertNotIn(False, health)
        self.assertEqual(self.first.starts, 1)
        self.first.shutdown.assert_not_awaited()
        self.create.assert_not_awaited()

    async def test_hung_command_cannot_block_liveness_budget_or_be_replayed(self):
        entered = asyncio.Event()

        async def command(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        self.first.set_control_value.side_effect = command
        await self.healthy(max_age=.01)
        pending = asyncio.create_task(self.coordinator.client.set_control_value("power", 1))
        try:
            await asyncio.wait_for(entered.wait(), .2)
            await asyncio.wait_for(self.second.started.wait(), .5)
            self.first._sync.assert_not_awaited()
            self.first.shutdown.assert_awaited_once()
            self.first.set_control_value.assert_awaited_once_with("power", 1)
            self.second.set_control_value.assert_not_awaited()
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    async def test_hung_old_generation_cannot_block_new_client_commands_or_probes(self):
        entered = asyncio.Event()

        async def command(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        self.first.set_control_value.side_effect = command
        await self.healthy()
        old_wrapper = self.coordinator.client
        pending = asyncio.create_task(old_wrapper.set_control_value("power", 1))
        try:
            await asyncio.wait_for(entered.wait(), .2)
            self.first.events.put_nowait(ConnectionError("old generation lost"))
            await asyncio.wait_for(self.second.started.wait(), .5)
            self.first.shutdown.assert_awaited_once()
            self.assertFalse(pending.done(), "old command must still hold its generation's lock")
            self.second.push(2, .01)
            await until(lambda: self.coordinator.status == {"value": 2})
            self.assertTrue(await asyncio.wait_for(
                self.coordinator.client.set_control_value("power", 0), .2))
            await until(lambda: self.second._sync.await_count > 0, timeout=.2)
            self.assertFalse(pending.done(), "new controls must not depend on canceling old writes")
            self.first.set_control_value.assert_awaited_once_with("power", 1)
            self.second.set_control_value.assert_awaited_once_with("power", 0)
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


class Observation:
    def __init__(self):
        self.events = asyncio.Queue()
        self._cancelled = False
        self.cancel = Mock(side_effect=self._cancel)

    @property
    def cancelled(self):
        return self._cancelled

    def _cancel(self):
        # Match aiocoap: terminal responses cancel themselves; a second call
        # asserts instead of being idempotent.
        assert not self._cancelled, "Observation already cancelled"
        self._cancelled = True

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.events.get()
        if item is END:
            self.cancel()
            raise StopAsyncIteration
        if isinstance(item, BaseException):
            self.cancel()
            raise item
        return item


def response(status=None, max_age=None, payload=None):
    return SimpleNamespace(
        payload=(payload if payload is not None else json.dumps(
            {"state": {"reported": status or {"value": 1}}})).encode(),
        opt=SimpleNamespace(max_age=max_age),
        code=SimpleNamespace(is_successful=lambda: True),
    )


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.imports = patch.dict(sys.modules, fixture_modules())
        self.imports.start()
        self.addCleanup(self.imports.stop)
        self.adapter = load("recovery_fixture.airpurifier.coap", "coap.py")
        self.observation = Observation()
        self.initial = asyncio.get_running_loop().create_future()
        self.request = SimpleNamespace(response=self.initial, observation=self.observation)
        self.context = SimpleNamespace(request=Mock(return_value=self.request))
        self.client = SimpleNamespace(host="192.0.2.1", port=5683, STATUS_PATH="/sys/dev/status",
            _ctx=self.context, _enc=SimpleNamespace(decrypt=lambda value: value))

    async def test_initial_and_push_packets_share_one_observation_and_preserve_max_age(self):
        self.initial.set_result(response({"value": 1}, 120))
        stream = self.adapter.observe_status(self.client)
        self.assertEqual(await anext(stream), ({"value": 1}, 120))
        self.observation.events.put_nowait(response({"value": 2}, 240))
        self.assertEqual(await anext(stream), ({"value": 2}, 240))
        self.context.request.assert_called_once()
        self.assertEqual(self.context.request.call_args.args[0].opt.observe, 0)
        await stream.aclose()
        self.observation.cancel.assert_called_once()

    async def test_cancel_while_waiting_for_initial_response_releases_observation(self):
        stream = self.adapter.observe_status(self.client)
        task = asyncio.create_task(anext(stream))
        await until(lambda: self.context.request.called)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.observation.cancel.assert_called_once()

    async def test_malformed_first_packet_releases_observation(self):
        self.initial.set_result(response(payload="invalid JSON"))
        stream = self.adapter.observe_status(self.client)
        with self.assertRaises((ValueError, KeyError, TypeError)):
            await anext(stream)
        self.observation.cancel.assert_called_once()

    async def test_end_of_observation_releases_subscription(self):
        self.initial.set_result(response())
        stream = self.adapter.observe_status(self.client)
        self.assertEqual(await anext(stream), ({"value": 1}, 60))
        self.observation.events.put_nowait(END)
        with self.assertRaises(StopAsyncIteration):
            await anext(stream)
        self.assertTrue(self.observation.cancelled)
        self.observation.cancel.assert_called_once()

    async def test_terminal_error_self_cancels_without_masking_original_exception(self):
        self.initial.set_result(response())
        stream = self.adapter.observe_status(self.client)
        await anext(stream)
        original = ConnectionError("terminal observation failure")
        self.observation.events.put_nowait(original)
        with self.assertRaises(ConnectionError) as caught:
            await anext(stream)
        self.assertIs(caught.exception, original)
        self.assertTrue(self.observation.cancelled)
        self.observation.cancel.assert_called_once()

    async def test_initial_request_failure_can_already_have_cancelled_observation(self):
        original = TimeoutError("initial request failure")
        self.observation.cancel()
        self.initial.set_exception(original)
        stream = self.adapter.observe_status(self.client)
        with self.assertRaises(TimeoutError) as caught:
            await anext(stream)
        self.assertIs(caught.exception, original)
        self.observation.cancel.assert_called_once()

    async def test_malformed_push_packet_releases_subscription(self):
        self.initial.set_result(response())
        stream = self.adapter.observe_status(self.client)
        await anext(stream)
        self.observation.events.put_nowait(response(payload="invalid JSON"))
        with self.assertRaises((ValueError, KeyError, TypeError)):
            await anext(stream)
        self.observation.cancel.assert_called_once()


if __name__ == "__main__":
    unittest.main()
