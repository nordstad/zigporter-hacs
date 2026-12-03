"""WebSocket API for Zigporter — serves the network map SVG."""

import asyncio
import copy
import json
import logging
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.components import mqtt, websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

from .const import (
    BACKEND_Z2M,
    BACKEND_ZHA,
    CONF_BACKEND,
    CONF_CACHE_TTL,
    CONF_CRITICAL_LQI,
    CONF_HOP_COLOR_1,
    CONF_HOP_COLOR_2,
    CONF_HOP_COLOR_3,
    CONF_HOP_COLOR_4,
    CONF_HOP_OPACITY,
    CONF_MQTT_TOPIC,
    CONF_SCAN_TIMEOUT,
    CONF_WARN_LQI,
    DEFAULT_CACHE_TTL,
    DEFAULT_CRITICAL_LQI,
    DEFAULT_HOP_OPACITY,
    DEFAULT_MQTT_TOPIC,
    DEFAULT_SCAN_TIMEOUT,
    DEFAULT_WARN_LQI,
    DOMAIN,
    _resolve_backend,
)
from .network_map import (
    apply_z2m_device_lqi,
    build_flat_zha_topology,
    build_routing_tree,
    build_zha_topology_from_devices,
)
from .network_map_svg import render_svg

_LOGGER = logging.getLogger(__name__)

_HISTORY_LIMIT = 30  # max stored snapshots before pruning oldest
# Bridge first: its identifiers also start with "zigbee2mqtt_".
_Z2M_ID_PREFIXES = ("zigbee2mqtt_bridge_", "zigbee2mqtt_")
_IEEE_KEY_RE = re.compile(r"[0-9a-f]{16}")
_DETAIL_MAX_LEN = 100


@callback
def async_register_websocket_commands(hass: HomeAssistant) -> None:
    """Register WebSocket commands."""
    websocket_api.async_register_command(hass, ws_network_map)
    websocket_api.async_register_command(hass, ws_scan_status)
    websocket_api.async_register_command(hass, ws_history_list)
    websocket_api.async_register_command(hass, ws_history_get)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "zigporter/scan_status",
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_scan_status(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return whether a scan is currently in progress."""
    entry = _get_config_entry(hass, msg.get("entry_id"))
    if entry is None:
        connection.send_result(msg["id"], {"scanning": False})
        return

    cache_data = hass.data[DOMAIN].get(entry.entry_id, {})
    scan_task: asyncio.Task | None = cache_data.get("scan_task")
    scanning = scan_task is not None and not scan_task.done()
    result: dict[str, Any] = {"scanning": scanning}
    if scanning:
        result["scan_start_utc"] = cache_data.get("scan_start_utc")
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "zigporter/network_map",
        vol.Optional("force_refresh", default=False): bool,
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_network_map(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Handle a network map request."""
    entry = _get_config_entry(hass, msg.get("entry_id"))
    if entry is None:
        connection.send_error(msg["id"], "not_configured", "Zigporter is not configured")
        return

    force_refresh = msg["force_refresh"]
    cache_data = hass.data[DOMAIN].get(entry.entry_id, {})
    cache_ttl = entry.options.get(CONF_CACHE_TTL, DEFAULT_CACHE_TTL)

    # Join an in-flight scan if one is running (regardless of force_refresh)
    scan_task: asyncio.Task | None = cache_data.get("scan_task")
    if scan_task is not None and not scan_task.done():
        try:
            result = await asyncio.shield(scan_task)
            connection.send_result(msg["id"], _with_devices(hass, _with_entry_title(result, entry)))
        except asyncio.CancelledError:  # pragma: no cover
            return
        except Exception as exc:  # noqa: BLE001
            connection.send_error(msg["id"], "scan_failed", str(exc))
        return

    if not force_refresh and cache_data.get("cache") is not None:
        if cache_ttl <= 0:
            connection.send_result(
                msg["id"], _with_devices(hass, _with_entry_title(cache_data["cache"], entry))
            )
            return
        cache_age = time.monotonic() - (cache_data.get("cache_time") or 0)
        if cache_age < cache_ttl:
            connection.send_result(
                msg["id"], _with_devices(hass, _with_entry_title(cache_data["cache"], entry))
            )
            return

    backend = entry.options.get(CONF_BACKEND, entry.data.get(CONF_BACKEND))
    resolved = _resolve_backend(backend)

    if resolved is None:
        _LOGGER.warning("No Zigbee backend configured (raw value: %r)", backend)
        connection.send_error(msg["id"], "no_backend", "No Zigbee backend configured")
        return

    # Run scan as a detached task so it survives WebSocket disconnection
    task = hass.async_create_task(_run_scan(hass, entry, resolved))
    hass.data[DOMAIN][entry.entry_id]["scan_task"] = task

    try:
        result = await asyncio.shield(task)
    except asyncio.CancelledError:  # pragma: no cover
        return
    except Exception as exc:  # noqa: BLE001
        connection.send_error(msg["id"], "scan_failed", str(exc))
        return

    connection.send_result(msg["id"], _with_devices(hass, _with_entry_title(result, entry)))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "zigporter/history_list",
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_history_list(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return metadata for stored historical scan snapshots, newest first."""
    entry = _get_config_entry(hass, msg.get("entry_id"))
    cache_path = None
    if entry is not None:
        cache_path = hass.data[DOMAIN].get(entry.entry_id, {}).get("cache_path")

    if not cache_path:
        connection.send_result(msg["id"], {"snapshots": []})
        return

    snapshots = await hass.async_add_executor_job(_list_history, cache_path)
    connection.send_result(msg["id"], {"snapshots": snapshots})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "zigporter/history_get",
        vol.Required("snapshot_id"): str,
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_history_get(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return a single historical scan snapshot (including its SVG) by id."""
    entry = _get_config_entry(hass, msg.get("entry_id"))
    cache_path = None
    if entry is not None:
        cache_path = hass.data[DOMAIN].get(entry.entry_id, {}).get("cache_path")

    if not cache_path:
        connection.send_error(msg["id"], "not_found", "Snapshot not found")
        return

    result = await hass.async_add_executor_job(
        _read_history_snapshot, cache_path, msg["snapshot_id"]
    )
    if result is None:
        connection.send_error(msg["id"], "not_found", "Snapshot not found")
        return

    connection.send_result(msg["id"], _with_devices(hass, result))


async def _run_scan(hass: HomeAssistant, entry: Any, backend: str) -> dict[str, Any]:
    """Execute a network scan, render SVG, cache and return the result."""
    hass.data[DOMAIN][entry.entry_id]["scan_start_utc"] = datetime.now(UTC).isoformat()
    start = time.monotonic()
    scan_timeout = entry.options.get(CONF_SCAN_TIMEOUT, DEFAULT_SCAN_TIMEOUT)
    _LOGGER.info("Starting %s network scan (timeout: %ds)", backend, scan_timeout)

    try:
        if backend == BACKEND_Z2M:
            topology = await _fetch_z2m_topology(hass, entry, scan_timeout)
        else:
            topology = await asyncio.wait_for(_fetch_zha_topology(hass), timeout=scan_timeout)
    except TimeoutError:
        elapsed = time.monotonic() - start
        _LOGGER.warning(
            "Network scan timed out after %.1fs (limit: %ds) — "
            "try increasing scan timeout in integration options",
            elapsed,
            scan_timeout,
        )
        raise RuntimeError(
            f"Scan timed out after {elapsed:.0f}s. "
            f"Increase timeout in Zigporter options (current: {scan_timeout}s)."
        ) from None

    if topology is None:
        _LOGGER.warning("Backend %s returned no topology data", backend)
        raise RuntimeError("No topology data returned")

    nodes, links = topology
    _LOGGER.info(
        "Scan complete: %d nodes, %d links in %.1fs",
        len(nodes),
        len(links),
        time.monotonic() - start,
    )
    parent_map, lqi_map, depth_map = build_routing_tree(nodes, links)

    warn_lqi = entry.options.get(CONF_WARN_LQI, DEFAULT_WARN_LQI)
    critical_lqi = entry.options.get(CONF_CRITICAL_LQI, DEFAULT_CRITICAL_LQI)

    raw_colors = [
        entry.options.get(CONF_HOP_COLOR_1, ""),
        entry.options.get(CONF_HOP_COLOR_2, ""),
        entry.options.get(CONF_HOP_COLOR_3, ""),
        entry.options.get(CONF_HOP_COLOR_4, ""),
    ]
    hop_colors = raw_colors if all(raw_colors) else None
    hop_opacity = entry.options.get(CONF_HOP_OPACITY, DEFAULT_HOP_OPACITY)

    svg = render_svg(
        nodes=nodes,
        parent_map=parent_map,
        lqi_map=lqi_map,
        depth_map=depth_map,
        warn_lqi=warn_lqi,
        critical_lqi=critical_lqi,
        hop_colors=hop_colors,
        hop_opacity=hop_opacity,
        links=links,
    )

    scan_duration_ms = int((time.monotonic() - start) * 1000)
    max_depth = max(depth_map.values()) if depth_map else 0
    device_count = len(nodes)

    result = {
        "svg": svg,
        "device_count": device_count,
        "max_depth": max_depth,
        "scan_duration_ms": scan_duration_ms,
        "backend": backend,
        "node_ieees": sorted(nodes),
        "warn_lqi": warn_lqi,
        "critical_lqi": critical_lqi,
        "mqtt_topic": _get_mqtt_topic(entry) if backend == BACKEND_Z2M else None,
        "scan_timestamp": datetime.now(UTC).isoformat(),
    }

    hass.data[DOMAIN][entry.entry_id]["cache"] = result
    hass.data[DOMAIN][entry.entry_id]["cache_time"] = time.monotonic()

    cache_path = hass.data[DOMAIN][entry.entry_id].get("cache_path")
    if cache_path:
        try:
            await hass.async_add_executor_job(_save_cache, cache_path, result)
            await hass.async_add_executor_job(_save_history_snapshot, cache_path, result)
        except OSError:
            _LOGGER.warning("Failed to save network map cache to %s", cache_path)

    return result


def _save_cache(path: str, data: dict) -> None:
    """Write cache data to disk."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data))


def _history_dir(cache_path: str) -> Path:
    """Return the directory used to store historical scan snapshots."""
    return Path(cache_path).parent / "history"


def _save_history_snapshot(cache_path: str, result: dict) -> None:
    """Persist a scan result as a history snapshot and prune old ones."""
    history_dir = _history_dir(cache_path)
    history_dir.mkdir(parents=True, exist_ok=True)

    snapshot_id = str(int(time.time() * 1000))
    entry_path = history_dir / f"{snapshot_id}.json"
    entry_path.write_text(json.dumps({**result, "id": snapshot_id}))

    snapshots = sorted(history_dir.glob("*.json"))
    excess = len(snapshots) - _HISTORY_LIMIT
    for old_file in snapshots[:excess]:
        old_file.unlink(missing_ok=True)


def _list_history(cache_path: str) -> list[dict[str, Any]]:
    """Read history snapshot metadata (excluding SVG payload) from disk, newest first."""
    history_dir = _history_dir(cache_path)
    if not history_dir.is_dir():
        return []

    snapshots = []
    for path in sorted(history_dir.glob("*.json"), reverse=True):
        try:
            data = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        snapshots.append(
            {
                "id": data.get("id", path.stem),
                "scan_timestamp": data.get("scan_timestamp"),
                "device_count": data.get("device_count"),
                "max_depth": data.get("max_depth"),
                "backend": data.get("backend"),
                "scan_duration_ms": data.get("scan_duration_ms"),
            }
        )
    return snapshots


def _read_history_snapshot(cache_path: str, snapshot_id: str) -> dict[str, Any] | None:
    """Read a single history snapshot's full data (including SVG) from disk."""
    if not snapshot_id.isdigit():  # reject path traversal / malformed ids
        return None
    path = _history_dir(cache_path) / f"{snapshot_id}.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return None


def _get_config_entry(hass: HomeAssistant, entry_id: str | None = None):
    """Get a Zigporter config entry by id.

    Without an id (cards created before multi-bridge support) the original entry
    (unique id == DOMAIN) is preferred, so existing cards keep showing the same
    bridge after more entries are added. Otherwise the first entry is used.
    """
    entries = hass.config_entries.async_entries(DOMAIN)
    if entry_id is None:
        legacy = next((entry for entry in entries if entry.unique_id == DOMAIN), None)
        return legacy or (entries[0] if entries else None)
    return next((entry for entry in entries if entry.entry_id == entry_id), None)


def _with_entry_title(result: dict[str, Any], entry: Any) -> dict[str, Any]:
    """Add the current entry name to a response (not cached, so renames apply at once)."""
    return {**result, "entry_title": entry.title}


def _ieee_key(ieee: str) -> str:
    """Return an address in one comparable form: lowercase, no 0x, colons or dashes."""
    key = ieee.lower().replace(":", "").replace("-", "")
    return key[2:] if key.startswith("0x") else key


def _registry_ieee(backend: str | None, domain: str, identifier: str) -> str | None:
    """Return the address key for a device registry identifier of this backend, else None."""
    if backend == BACKEND_Z2M and domain == "mqtt":
        for prefix in _Z2M_ID_PREFIXES:
            if identifier.startswith(prefix):
                rest = identifier[len(prefix) :]
                if not rest.startswith("0x"):
                    return None  # group or other non-device entry
                key = _ieee_key(rest)
                return key if _IEEE_KEY_RE.fullmatch(key) else None
        return None
    if backend == BACKEND_ZHA and domain == "zha":
        key = _ieee_key(identifier)
        return key if _IEEE_KEY_RE.fullmatch(key) else None
    return None


def _device_ids(hass: HomeAssistant, backend: str | None, node_ieees: list[str]) -> dict[str, str]:
    """Map each node address on the map to its Home Assistant device id.

    Only devices on the map are included. Addresses that match more than one
    device are left out.
    """
    wanted = {_ieee_key(ieee): ieee for ieee in node_ieees}
    found: dict[str, str] = {}
    ambiguous: set[str] = set()
    registry = dr.async_get(hass)
    for item in registry.devices:
        # Older HA releases expose `devices` as a mapping, so iterating gives device ids.
        device = registry.async_get(item) if isinstance(item, str) else item
        for pair in device.identifiers:
            # Other integrations may store identifiers that are not (domain, id) pairs.
            if len(pair) != 2 or not all(isinstance(part, str) for part in pair):
                continue
            domain, identifier = pair
            key = _registry_ieee(backend, domain, identifier)
            if key is None or key not in wanted:
                continue
            ieee = wanted[key]
            if ieee in found and found[ieee] != device.id:
                ambiguous.add(ieee)
            found[ieee] = device.id
    return {ieee: device_id for ieee, device_id in found.items() if ieee not in ambiguous}


def _device_details(hass: HomeAssistant, devices: dict[str, str]) -> dict[str, dict[str, str]]:
    """Return manufacturer and model per node address, only for matched devices.

    The values are untrusted text (they can come from MQTT), so they are cut short.
    """
    registry = dr.async_get(hass)
    details: dict[str, dict[str, str]] = {}
    for ieee, device_id in devices.items():
        device = registry.async_get(device_id)
        if device is None:
            continue
        info: dict[str, str] = {}
        for field in ("manufacturer", "model"):
            value = getattr(device, field, None)
            if isinstance(value, str) and value.strip():
                info[field] = value.strip()[:_DETAIL_MAX_LEN]
        if info:
            details[ieee] = info
    return details


def _with_devices(hass: HomeAssistant, result: dict[str, Any]) -> dict[str, Any]:
    """Add the device tables to a response. Resolved per request, never stored."""
    devices = _device_ids(hass, result.get("backend"), result.get("node_ieees") or [])
    return {**result, "devices": devices, "device_details": _device_details(hass, devices)}


def _get_mqtt_topic(entry: Any) -> str:
    """Return the Zigbee2MQTT topic prefix configured for an entry."""
    return entry.options.get(CONF_MQTT_TOPIC, entry.data.get(CONF_MQTT_TOPIC, DEFAULT_MQTT_TOPIC))


async def _fetch_z2m_topology(
    hass: HomeAssistant, entry: Any, timeout: int = DEFAULT_SCAN_TIMEOUT
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]] | None:
    """Fetch topology from Zigbee2MQTT via MQTT."""
    topic_prefix = _get_mqtt_topic(entry)
    response_topic = f"{topic_prefix}/bridge/response/networkmap"
    request_topic = f"{topic_prefix}/bridge/request/networkmap"

    future: asyncio.Future[dict[str, Any]] = hass.loop.create_future()

    @callback
    def on_message(msg) -> None:
        if future.done():  # pragma: no cover
            return
        try:
            payload = json.loads(msg.payload)
            future.set_result(payload)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            _LOGGER.error("Failed to parse Z2M networkmap response: %s", exc)
            future.set_exception(RuntimeError(f"Invalid JSON in Z2M response: {exc}"))

    unsub = await mqtt.async_subscribe(hass, response_topic, on_message, qos=0)
    _LOGGER.debug("Subscribed to %s, publishing request to %s", response_topic, request_topic)

    try:
        await mqtt.async_publish(hass, request_topic, '{"type":"raw","routes":true}', qos=0)
        _LOGGER.debug("Waiting for Z2M networkmap response (timeout: %ds)", timeout)
        response = await asyncio.wait_for(future, timeout=timeout)
    finally:
        unsub()

    data = response.get("data", response)
    value = data.get("value", data)
    raw_nodes: list[dict[str, Any]] = value.get("nodes", [])
    links: list[dict[str, Any]] = value.get("links", [])

    nodes: dict[str, dict[str, Any]] = {}
    for n in raw_nodes:
        ieee = n.get("ieeeAddr", "").lower()
        if ieee:
            nodes[ieee] = n

    tracker = hass.data.get(DOMAIN, {}).get(entry.entry_id, {}).get("lqi_tracker")
    if tracker is not None:
        try:
            patched_nodes = copy.deepcopy(nodes)
            patched_links = copy.deepcopy(links)
            filled = apply_z2m_device_lqi(patched_nodes, patched_links, tracker.lqi_by_name())
            if filled:
                _LOGGER.debug("Filled %d end-device links from reported device LQI", filled)
            nodes, links = patched_nodes, patched_links
            await tracker.async_save()
        except Exception:  # noqa: BLE001
            _LOGGER.warning(
                "Device LQI fallback failed; using the Zigbee2MQTT network map as reported",
                exc_info=True,
            )

    return nodes, links


async def _fetch_zha_topology(
    hass: HomeAssistant,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]] | None:
    """Fetch topology from ZHA via its internal gateway proxy."""
    try:
        from homeassistant.components.zha.helpers import (  # noqa: PLC0415
            get_zha_gateway_proxy,
        )

        gateway_proxy = get_zha_gateway_proxy(hass)
        zha_devices: list[dict[str, Any]] = [
            device.zha_device_info for device in gateway_proxy.device_proxies.values()
        ]
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning("Failed to fetch ZHA topology: %s", exc)
        return None

    if not zha_devices:
        return None

    has_neighbors = any(dev.get("neighbors") for dev in zha_devices)
    if has_neighbors:
        return build_zha_topology_from_devices(zha_devices)
    return build_flat_zha_topology(zha_devices)
