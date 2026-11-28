"""Read-only transport health; never open a second connection or invent fallback."""
import asyncio
from datetime import datetime, timezone

from homeassistant.core import callback

from .const import DOMAIN

LOCAL_REPAIR_DELAY = 300


def subscribe_transport(hass, entry, listener):
    """Subscribe to existing health updates, without another device connection."""
    listeners = hass.data.setdefault(DOMAIN + "_transport_listeners", {})
    listeners.setdefault(entry.entry_id, set()).add(listener)

    @callback
    def unsubscribe():
        callbacks = listeners.get(entry.entry_id)
        if callbacks is not None:
            callbacks.discard(listener)
            if not callbacks:
                listeners.pop(entry.entry_id, None)

    return unsubscribe


def failure_reason(coordinator, transport):
    """Use typed failures only; never infer expired login from permission denial."""
    err = getattr(coordinator, "last_exception", None)
    for _ in range(5):
        if err is None:
            break
        kind = type(err).__name__
        if kind == "CloudConnectionError":
            break
        if kind in {"ConfigEntryAuthFailed", "CloudAuthError"}:
            return "auth_expired"
        err = err.__cause__
    return "local_unreachable" if transport.startswith("local_") else "cloud_update_failed"


def transport_kind(data):
    if data.get("is_airpurifier_coap"):
        return "local_coap"
    if data.get("is_tuya_pet"):
        return "homeid_tuya_cloud"
    if data.get("is_homeid_account"):
        return "homeid_cloud_inventory"
    if data.get("is_fusion"):
        return "cloud_mqtt_websocket"
    return "local_homeid"


def track_transport(hass, entry):
    """Track existing coordinator callbacks and clean up on unload."""
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    coordinator = (runtime.get("coordinator") or runtime.get("account_coordinator")) if isinstance(runtime, dict) else getattr(runtime, "coordinator", runtime)
    state = {"transport": transport_kind(entry.data), "last_successful_update": None,
             "available": None, "reason": "awaiting_update", "automatic_local_fallback": False}
    states = hass.data.setdefault(DOMAIN + "_transport", {})
    states[entry.entry_id] = state
    repair_handle = None
    repair_reported = False

    @callback
    def cancel_repair():
        nonlocal repair_handle
        if repair_handle is not None:
            repair_handle.cancel()
            repair_handle = None

    @callback
    def report_persistent_local_failure():
        nonlocal repair_handle, repair_reported
        repair_handle = None
        if getattr(coordinator, "last_update_success", None) is False:
            from .repair_helpers import report_setup_issue

            report_setup_issue(hass, entry, "local_unreachable")
            repair_reported = True

    @callback
    def updated():
        nonlocal repair_handle, repair_reported
        success = getattr(coordinator, "last_update_success", None)
        if success is None:
            return
        state["available"] = bool(success)
        state["reason"] = None if success else failure_reason(coordinator, state["transport"])
        if state["transport"] == "local_coap":
            from .repair_helpers import clear_local_issue

            if success:
                cancel_repair()
                repair_reported = False
                clear_local_issue(hass, entry)
            elif repair_handle is None and not repair_reported:
                repair_handle = asyncio.get_running_loop().call_later(
                    LOCAL_REPAIR_DELAY, report_persistent_local_failure
                )
            for key in ("reconnect_count", "retry_count", "last_max_age", "soft_refresh_count"):
                value = getattr(coordinator, key, None)
                if isinstance(value, (int, float)):
                    state[key] = value
            for key in ("has_fresh_status", "status_stale", "last_transport_success"):
                value = getattr(coordinator, key, None)
                if isinstance(value, (bool, str)):
                    state[key] = value
        if success:
            stamp = getattr(coordinator, "last_successful_update", None)
            # A CoAP sync is a successful transport check, not a fresh status
            # packet. Never invent a status timestamp for an assumed value.
            state["last_successful_update"] = (
                stamp if state["transport"] == "local_coap"
                else stamp or datetime.now(timezone.utc).isoformat()
            )
        for listener in tuple(hass.data.get(DOMAIN + "_transport_listeners", {}).get(entry.entry_id, ())):
            listener()

    if coordinator is not None:
        updated()
        add_listener = getattr(coordinator, "async_add_listener", None)
        if add_listener:
            entry.async_on_unload(add_listener(updated))
    @callback
    def clear_transport():
        # ConfigEntry awaits any non-None result from an unload callback.
        # Do not return the removed diagnostic dictionary from pop().
        states.pop(entry.entry_id, None)

    entry.async_on_unload(clear_transport)
    entry.async_on_unload(cancel_repair)


def transport_diagnostics(hass, entry):
    """Return only transport facts; do not export exceptions, addresses or tokens."""
    return dict(hass.data.get(DOMAIN + "_transport", {}).get(entry.entry_id) or {
        "transport": transport_kind(entry.data), "available": False,
        "reason": "entry_not_loaded", "last_successful_update": None,
        "automatic_local_fallback": False,
    })
