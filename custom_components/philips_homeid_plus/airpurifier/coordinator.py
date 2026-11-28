"""Own one Philips CoAP observation and recover it without overlapping sessions."""

import asyncio
import contextlib
import logging
import random
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from aioairctrl import CoAPClient
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady

from ..action_errors import CoAPCommandClient
from .coap import observe_status

_LOGGER = logging.getLogger(__name__)

MISSED_PACKAGE_COUNT = 3
CREATE_TIMEOUT = 25.0
FIRST_RESPONSE_TIMEOUT = 30.0
FIRST_REFRESH_TIMEOUT = 60.0
SHUTDOWN_TIMEOUT = 10.0
# Max-Age=0 forbids caching; it is not a promise of one notification a second.
# Keep a conservative floor so such firmware cannot cause reconnect storms.
MIN_WATCHDOG_TIMEOUT = 30.0
RETRY_BASE_DELAY = 1.0
RETRY_MAX_DELAY = 60.0
STABLE_SESSION_SECONDS = 60.0


class _ReconnectRequested(Exception):
    """A deliberate session replacement, rather than a connection failure."""


class Coordinator:
    """Keep an observation alive for the lifetime of a config entry.

    Cached status is useful for model identification, but never establishes health.
    Only a freshly decoded observation packet sets ``last_update_success`` true.
    ``failure_since`` uses the monotonic clock and persists across failed retries.
    """

    def __init__(self, hass: HomeAssistant, client: CoAPClient, host: str,
                 status: dict[str, Any] | None) -> None:
        self.hass = hass
        self.host = host
        self.client = CoAPCommandClient(client)
        self.status = status
        self.last_update_success: bool | None = None
        self.last_successful_update: str | None = None
        self.last_exception: Exception | None = None
        self.failure_since: float | None = None
        self.last_packet_monotonic: float | None = None
        self.last_max_age: float | None = None
        self.retry_count = 0
        self.reconnect_count = 0
        self.connection_state = "starting"

        self._raw_client: CoAPClient | None = client
        self._listeners: list[CALLBACK_TYPE] = []
        self._task: asyncio.Task | None = None
        self._shutdown_task: asyncio.Task | None = None
        self._close_task: asyncio.Task | None = None
        self._reconnect_requested = asyncio.Event()
        self._fresh = asyncio.Event()
        self._stopping = False
        self._session_packets = 0
        self._session_started = 0.0

    def _ensure_worker(self) -> None:
        if not self._stopping and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._run(), name="philips-coap-observer")

    async def async_first_refresh(self) -> None:
        """Get the first packet from the same observation used thereafter."""
        if self._stopping:
            raise ConfigEntryNotReady("CoAP coordinator is stopped")
        self._ensure_worker()
        try:
            async with asyncio.timeout(FIRST_REFRESH_TIMEOUT):
                # A cached status, or a packet followed by failure, is insufficient.
                while self.last_update_success is not True:
                    await self._fresh.wait()
        except asyncio.CancelledError:
            await self.shutdown()
            raise
        except TimeoutError as ex:
            cause = self.last_exception or ex
            await self.shutdown()
            raise ConfigEntryNotReady("No fresh local CoAP status received") from cause

    async def reconnect(self) -> None:
        """Ask the single worker to replace its session; do not declare failure."""
        if self._stopping:
            return
        self._reconnect_requested.set()
        self._ensure_worker()

    @callback
    def async_add_listener(self, update_callback: CALLBACK_TYPE) -> Callable[[], None]:
        """Add a listener without registering another device observation."""
        if not self._stopping:
            self._listeners.append(update_callback)
            self._ensure_worker()

        @callback
        def remove_listener() -> None:
            self.async_remove_listener(update_callback)

        return remove_listener

    @callback
    def async_remove_listener(self, update_callback: CALLBACK_TYPE) -> None:
        """Entry and entity unload callbacks may both remove the same listener."""
        with contextlib.suppress(ValueError):
            self._listeners.remove(update_callback)

    def _notify(self) -> None:
        if self._stopping:
            return
        for update_callback in tuple(self._listeners):
            try:
                update_callback()
            except Exception:
                _LOGGER.exception("Error updating a local CoAP state listener")

    def _received(self, status: dict[str, Any], max_age: float) -> None:
        if self._stopping:
            return
        self.status = status
        self.last_packet_monotonic = time.monotonic()
        self.last_max_age = max_age
        self.last_update_success = True
        self.last_successful_update = datetime.now(timezone.utc).isoformat()
        self.last_exception = None
        self.failure_since = None
        self.connection_state = "connected"
        self._session_packets += 1
        self._fresh.set()
        self._notify()

    def _failed(self, error: Exception) -> None:
        if self._stopping:
            return
        if self.failure_since is None:
            self.failure_since = time.monotonic()
        self.last_exception = error
        self.last_update_success = False
        self.connection_state = "recovering"
        self._fresh.clear()
        self._notify()
        # Exception text can include a decrypted payload or other device details.
        _LOGGER.debug("Local CoAP observation interrupted (%s)", type(error).__name__)

    async def _observe_session(self) -> None:
        """Consume one owned stream, including its initial response."""
        stream = observe_status(self._raw_client)
        packet_task: asyncio.Task | None = None
        reconnect_task = asyncio.create_task(self._reconnect_requested.wait())
        timeout = self._response_timeout(FIRST_RESPONSE_TIMEOUT)
        try:
            while not self._stopping:
                packet_task = asyncio.create_task(anext(stream))
                done, _ = await asyncio.wait(
                    (packet_task, reconnect_task), timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                # Prefer replacement if both complete together: discard old packets.
                if reconnect_task in done:
                    raise _ReconnectRequested
                if packet_task not in done:
                    raise TimeoutError("Local CoAP status deadline exceeded")
                try:
                    status, max_age = packet_task.result()
                except StopAsyncIteration as ex:
                    raise ConnectionError("Local CoAP observation ended") from ex
                packet_task = None
                self._received(status, max_age)
                timeout = max(MIN_WATCHDOG_TIMEOUT, max_age * MISSED_PACKAGE_COUNT)
        finally:
            # Await generator cancellation before closing/replacing its UDP context.
            tasks = [task for task in (packet_task, reconnect_task) if task is not None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await stream.aclose()

    def _response_timeout(self, limit: float) -> float:
        """Keep the last packet's freshness deadline during deliberate replacement."""
        if (self.last_update_success is True and self.last_packet_monotonic is not None
                and self.last_max_age is not None):
            deadline = self.last_packet_monotonic + max(
                MIN_WATCHDOG_TIMEOUT, self.last_max_age * MISSED_PACKAGE_COUNT,
            )
            return max(0.0, min(limit, deadline - time.monotonic()))
        return limit

    async def _shutdown_client(self, raw_client: CoAPClient) -> None:
        try:
            await asyncio.wait_for(raw_client.shutdown(), SHUTDOWN_TIMEOUT)
        except Exception as ex:
            _LOGGER.debug("Local CoAP context cleanup failed (%s)", type(ex).__name__)

    async def _close_client(self) -> None:
        if self._close_task is None:
            raw_client, self._raw_client = self._raw_client, None
            if raw_client is None:
                return
            self._close_task = asyncio.create_task(self._shutdown_client(raw_client))
        closing = self._close_task
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError:
            # Unload may cancel the recovery worker in the middle of context close.
            # Finish that bounded close before considering the worker stopped.
            await asyncio.shield(closing)
            raise
        finally:
            if closing.done() and self._close_task is closing:
                self._close_task = None

    async def _run(self) -> None:
        failures = 0
        try:
            while not self._stopping:
                self._reconnect_requested.clear()
                self._session_packets = 0
                self._session_started = time.monotonic()
                deliberate = False
                try:
                    if self._raw_client is None:
                        self.connection_state = "recovering"
                        self.reconnect_count += 1
                        self._raw_client = await asyncio.wait_for(
                            CoAPClient.create(self.host), self._response_timeout(CREATE_TIMEOUT),
                        )
                        self.client = CoAPCommandClient(self._raw_client)
                    await self._observe_session()
                except _ReconnectRequested:
                    deliberate = True
                except asyncio.CancelledError:
                    raise
                except Exception as ex:
                    # One initial packet followed immediately by EOF must not spin.
                    stable = self._session_packets >= 2 or (
                        self._session_packets > 0
                        and time.monotonic() - self._session_started >= STABLE_SESSION_SECONDS
                    )
                    failures = 1 if stable else failures + 1
                    self.retry_count = failures
                    self._failed(ex)
                finally:
                    await self._close_client()
                if self._stopping:
                    break
                # First failure recovers immediately. Repeated failures back off.
                delay = 0.0 if deliberate or failures <= 1 else min(
                    RETRY_MAX_DELAY,
                    RETRY_BASE_DELAY * 2 ** min(failures - 2, 16),
                )
                if delay:
                    delay = min(RETRY_MAX_DELAY, random.uniform(delay * 0.8, delay * 1.2))
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._reconnect_requested.wait(), delay)
                else:
                    await asyncio.sleep(0)
        finally:
            await self._close_client()

    async def shutdown(self) -> None:
        """Stop once; cancellation of a caller cannot restart or abandon cleanup."""
        self._stopping = True
        self._reconnect_requested.set()
        self._listeners.clear()
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(self._shutdown())
        await asyncio.shield(self._shutdown_task)

    async def _shutdown(self) -> None:
        task, self._task = self._task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self._close_client()
        self.connection_state = "stopped"
