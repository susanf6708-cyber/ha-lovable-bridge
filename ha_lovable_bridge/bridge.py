import asyncio
import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any

import websockets
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

HA_URL = "http://supervisor/core"
HA_WS_URL = "ws://supervisor/core/websocket"
ALLOWLIST_FILE = Path("/data/allowlist.json")
ENTITY_ID_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
ALLOWLIST_LOCK = threading.Lock()

with open("/data/options.json", encoding="utf-8") as f:
    OPTIONS = json.load(f)

API_KEY = OPTIONS.get("api_key", "")
ADMIN_KEY = OPTIONS.get("admin_key", "")
TEMPERATURE_ENTITY_ID = OPTIONS.get("temperature_entity_id", "").strip()
SAVE_EYE_POWER_ENTITY_ID = "sensor.saveeye_active_consumption_all_lines"
SAVE_EYE_ENERGY_ENTITY_ID = "sensor.saveeye_active_cumulative_energy_consumption_all_lines"

COMMANDS_BY_DOMAIN = {
    "light": {"turn_on", "turn_off", "toggle", "brightness", "color_temp", "color"},
    "switch": {"turn_on", "turn_off", "toggle"},
    "fan": {"turn_on", "turn_off", "toggle"},
    "cover": {"open", "close", "stop"},
    "climate": {"set_temperature", "turn_on", "turn_off"},
    "lock": {"lock", "unlock"},
    "scene": {"activate"},
    "automation": {"enable", "disable", "trigger"},
    "vacuum": {"start", "pause", "stop", "return_to_base"},
    "media_player": {"media_play", "media_pause", "volume_set", "volume_mute"},
}


class AllowlistEntry(BaseModel):
    entity_id: str
    read: bool
    control: bool
    commands: list[str] = Field(default_factory=list)


class AllowlistPayload(BaseModel):
    version: int = Field(ge=1)
    hash: str
    entities: list[AllowlistEntry]


def _check_api_key(x_api_key: str) -> None:
    if not API_KEY or not secrets.compare_digest(
        x_api_key.encode("utf-8"), API_KEY.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _check_admin_key(x_admin_key: str) -> None:
    if not ADMIN_KEY:
        raise HTTPException(status_code=503, detail="Bridge admin key is not configured")
    if not x_admin_key or not secrets.compare_digest(
        x_admin_key.encode("utf-8"), ADMIN_KEY.encode("utf-8")
    ):
        raise HTTPException(status_code=403, detail="Admin authorization required")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _load_allowlist() -> dict[str, Any]:
    if not ALLOWLIST_FILE.exists():
        return {"version": 0, "hash": None, "updated_at": None, "entities": []}
    try:
        data = json.loads(ALLOWLIST_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("entities"), list):
            raise ValueError("Invalid allowlist file")
        return data
    except Exception:
        # Fail closed: a damaged policy file must never grant access.
        raise HTTPException(status_code=503, detail="Allowlist storage is unavailable")


def _canonical_entities(entities: list[dict[str, Any]]) -> bytes:
    # Property order and compact JSON match the app's buildAllowlist() hashing.
    normalized = [
        {
            "entity_id": item["entity_id"],
            "read": item["read"],
            "control": item["control"],
            "commands": item["commands"],
        }
        for item in entities
    ]
    return json.dumps(
        normalized, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _validate_allowlist(payload: AllowlistPayload) -> list[dict[str, Any]]:
    entities: list[dict[str, Any]] = []
    seen: set[str] = set()

    for item in payload.entities:
        entity_id = item.entity_id
        if not ENTITY_ID_RE.fullmatch(entity_id):
            raise HTTPException(status_code=400, detail=f"Invalid entity_id: {entity_id}")
        if entity_id in seen:
            raise HTTPException(status_code=400, detail=f"Duplicate entity_id: {entity_id}")
        seen.add(entity_id)

        domain = entity_id.split(".", 1)[0]
        commands = item.commands

        if commands != sorted(set(commands)):
            raise HTTPException(
                status_code=400,
                detail=f"Commands must be unique and alphabetically sorted: {entity_id}",
            )
        allowed = COMMANDS_BY_DOMAIN.get(domain, set())
        if any(command not in allowed for command in commands):
            raise HTTPException(
                status_code=400,
                detail=f"Command not allowed for domain {domain}: {entity_id}",
            )
        if item.control and (not item.read or not commands):
            raise HTTPException(
                status_code=400,
                detail=f"Control requires read permission and at least one command: {entity_id}",
            )
        if not item.control and commands:
            raise HTTPException(
                status_code=400,
                detail=f"Commands must be empty when control is false: {entity_id}",
            )
        if not item.read:
            raise HTTPException(
                status_code=400,
                detail=f"Only readable entities may be included: {entity_id}",
            )

        entities.append(
            {
                "entity_id": entity_id,
                "read": item.read,
                "control": item.control,
                "commands": commands,
            }
        )

    if entities != sorted(entities, key=lambda x: x["entity_id"]):
        raise HTTPException(status_code=400, detail="Entities must be sorted by entity_id")

    computed_hash = hashlib.sha256(_canonical_entities(entities)).hexdigest()
    if not HASH_RE.fullmatch(payload.hash) or not secrets.compare_digest(
        computed_hash, payload.hash
    ):
        raise HTTPException(status_code=400, detail="Allowlist hash does not match entities")

    return entities


def _save_allowlist(data: dict[str, Any]) -> None:
    ALLOWLIST_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix="allowlist.", suffix=".tmp", dir=str(ALLOWLIST_FILE.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_name, ALLOWLIST_FILE)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _allowed_read_entity_ids() -> set[str]:
    with ALLOWLIST_LOCK:
        state = _load_allowlist()
    return {
        item["entity_id"]
        for item in state["entities"]
        if item.get("read") is True
    }


def _ha_rest_get(path: str) -> Any:
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        raise RuntimeError("Supervisor token is unavailable")
    request = urllib.request.Request(
        f"{HA_URL}{path}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)


async def _ha_ws_command(payload: dict[str, Any], request_id: int) -> Any:
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        raise RuntimeError("Supervisor token is unavailable")

    async with websockets.connect(
        HA_WS_URL, open_timeout=10, close_timeout=5, max_size=8 * 1024 * 1024
    ) as ws:
        hello = json.loads(await ws.recv())
        if hello.get("type") != "auth_required":
            raise RuntimeError("Unexpected Home Assistant WebSocket handshake")

        await ws.send(json.dumps({"type": "auth", "access_token": token}))
        auth_result = json.loads(await ws.recv())
        if auth_result.get("type") != "auth_ok":
            raise RuntimeError("Home Assistant WebSocket authentication failed")

        await ws.send(json.dumps({"id": request_id, **payload}))
        while True:
            message = json.loads(await ws.recv())
            if message.get("id") != request_id:
                continue
            if not message.get("success"):
                raise RuntimeError("Home Assistant WebSocket command failed")
            return message.get("result")


async def _registry_data() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    entity_registry, device_registry, area_registry = await asyncio.gather(
        _ha_ws_command({"type": "config/entity_registry/list"}, 1),
        _ha_ws_command({"type": "config/device_registry/list"}, 2),
        _ha_ws_command({"type": "config/area_registry/list"}, 3),
    )
    return entity_registry or [], device_registry or [], area_registry or []


def _energy_period_usage(rows: list[dict[str, Any]], period_start: datetime) -> dict[str, Any]:
    """Calculate consumption from the cumulative statistics sum (native Wh)."""
    boundary_ms = int(period_start.timestamp() * 1000)
    valid = [
        row for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("start"), (int, float))
        and isinstance(row.get("sum"), (int, float))
    ]
    valid.sort(key=lambda row: row["start"])
    before = [row for row in valid if row["start"] < boundary_ms]
    during = [row for row in valid if row["start"] >= boundary_ms]
    if not during:
        return {
            "kwh": None,
            "complete": bool(before),
            "coverage_start": None,
        }

    latest = during[-1]
    if before:
        baseline_sum = float(before[-1]["sum"])
        coverage_start = period_start.isoformat()
        complete = True
    else:
        # The meter began recording after this calendar period had started.
        # HA's statistics sum starts at zero when statistics are first compiled.
        baseline_sum = 0.0
        coverage_start = datetime.fromtimestamp(
            during[0]["start"] / 1000, tz=timezone.utc
        ).isoformat()
        complete = False

    used_wh = max(0.0, float(latest["sum"]) - baseline_sum)
    return {
        "kwh": round(used_wh / 1000.0, 3),
        "complete": complete,
        "coverage_start": coverage_start,
    }


@app.get("/api/energy/consumption")
async def get_energy_consumption(x_api_key: str = Header(default="")):
    """Return read-approved SaveEye daily and month-to-date energy consumption."""
    _check_api_key(x_api_key)
    if SAVE_EYE_ENERGY_ENTITY_ID not in _allowed_read_entity_ids():
        raise HTTPException(status_code=403, detail="SaveEye cumulative energy sensor is not approved for reading")

    local_now = datetime.now(ZoneInfo("Europe/Stockholm"))
    today_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    try:
        # Five-minute data gives a responsive daily figure. Hourly long-term
        # statistics are retained indefinitely and support the month-to-date figure.
        today_start_query = today_start - timedelta(minutes=10)
        month_start_query = month_start - timedelta(hours=2)
        today_result, month_result = await asyncio.gather(
            _ha_ws_command(
                {
                    "type": "recorder/statistics_during_period",
                    "start_time": today_start_query.isoformat(),
                    "end_time": local_now.isoformat(),
                    "statistic_ids": [SAVE_EYE_ENERGY_ENTITY_ID],
                    "period": "5minute",
                    "types": ["sum", "state"],
                },
                5,
            ),
            _ha_ws_command(
                {
                    "type": "recorder/statistics_during_period",
                    "start_time": month_start_query.isoformat(),
                    "end_time": local_now.isoformat(),
                    "statistic_ids": [SAVE_EYE_ENERGY_ENTITY_ID],
                    "period": "hour",
                    "types": ["sum", "state"],
                },
                6,
            ),
        )

        today_rows = today_result.get(SAVE_EYE_ENERGY_ENTITY_ID, []) if isinstance(today_result, dict) else []
        month_rows = month_result.get(SAVE_EYE_ENERGY_ENTITY_ID, []) if isinstance(month_result, dict) else []
        latest_rows = [
            row for row in (today_rows + month_rows)
            if isinstance(row, dict) and isinstance(row.get("start"), (int, float))
        ]
        latest_start = max((row["start"] for row in latest_rows), default=None)

        return {
            "entity_id": SAVE_EYE_ENERGY_ENTITY_ID,
            "unit": "Wh",
            "today": _energy_period_usage(today_rows, today_start),
            "month": _energy_period_usage(month_rows, month_start),
            "updated_at": (
                datetime.fromtimestamp(latest_start / 1000, tz=timezone.utc).isoformat()
                if latest_start is not None else None
            ),
        }
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502, detail="Home Assistant energy consumption statistics unavailable")


@app.get("/api/energy/history")
async def get_energy_history(days: int = 1, x_api_key: str = Header(default="")):
    """Return read-approved SaveEye power statistics. Read-only."""
    _check_api_key(x_api_key)

    if days not in {1, 7, 30}:
        raise HTTPException(status_code=400, detail="days must be one of: 1, 7, 30")
    if SAVE_EYE_POWER_ENTITY_ID not in _allowed_read_entity_ids():
        raise HTTPException(status_code=403, detail="SaveEye power sensor is not approved for reading")

    now = datetime.now(timezone.utc)
    start_time = (now - timedelta(days=days)).isoformat()
    end_time = now.isoformat()
    period = "hour" if days == 30 else "5minute"

    try:
        result = await _ha_ws_command(
            {
                "type": "recorder/statistics_during_period",
                "start_time": start_time,
                "end_time": end_time,
                "statistic_ids": [SAVE_EYE_POWER_ENTITY_ID],
                "period": period,
                "types": ["mean", "min", "max"],
            },
            4,
        )
        rows = result.get(SAVE_EYE_POWER_ENTITY_ID, []) if isinstance(result, dict) else []
        statistics = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            start = row.get("start")
            mean = row.get("mean")
            if not isinstance(start, (int, float)) or not isinstance(mean, (int, float)):
                continue
            item = {"start": int(start), "mean": float(mean)}
            for key in ("min", "max"):
                value = row.get(key)
                if isinstance(value, (int, float)):
                    item[key] = float(value)
            statistics.append(item)

        return {
            "entity_id": SAVE_EYE_POWER_ENTITY_ID,
            "unit": "W",
            "days": days,
            "period": period,
            "count": len(statistics),
            "statistics": statistics,
        }
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502, detail="Home Assistant energy statistics unavailable")


@app.get("/api/temperature")
def get_temperature(x_api_key: str = Header(default="")):
    _check_api_key(x_api_key)
    if not ENTITY_ID_RE.fullmatch(TEMPERATURE_ENTITY_ID):
        raise HTTPException(status_code=503, detail="Temperature entity is not configured")
    if TEMPERATURE_ENTITY_ID not in _allowed_read_entity_ids():
        raise HTTPException(status_code=403, detail="Entity is not approved for reading")
    try:
        data = _ha_rest_get(f"/api/states/{TEMPERATURE_ENTITY_ID}")
        return {
            "entity_id": TEMPERATURE_ENTITY_ID,
            "temperature": data["state"],
            "unit": data.get("attributes", {}).get("unit_of_measurement", "°C"),
            "last_updated": data.get("last_updated"),
        }
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502, detail="Home Assistant unavailable")


@app.get("/api/sensors")
async def get_sensors(x_api_key: str = Header(default="")):
    """Return read-approved sensor states with readable Home Assistant area names."""
    _check_api_key(x_api_key)
    allowed_ids = _allowed_read_entity_ids()
    try:
        (entity_registry, device_registry, area_registry), data = await asyncio.gather(
            _registry_data(),
            asyncio.to_thread(_ha_rest_get, "/api/states"),
        )
        registry = {
            item.get("entity_id"): item
            for item in entity_registry
            if item.get("entity_id")
        }
        devices = {item.get("id"): item for item in device_registry}
        areas = {item.get("area_id"): item for item in area_registry}
        sensors = []
        for entity in data:
            entity_id = entity.get("entity_id", "")
            if not entity_id.startswith(("sensor.", "binary_sensor.")):
                continue
            if entity_id not in allowed_ids:
                continue

            attributes = entity.get("attributes", {})
            entity_config = registry.get(entity_id, {})
            device = devices.get(entity_config.get("device_id"), {})
            area_id = entity_config.get("area_id") or device.get("area_id")
            area_name = areas.get(area_id, {}).get("name") if area_id else None

            sensors.append(
                {
                    "entity_id": entity_id,
                    "name": attributes.get("friendly_name", entity_id),
                    "state": entity.get("state"),
                    "unit": attributes.get("unit_of_measurement"),
                    "device_class": attributes.get("device_class"),
                    "state_class": attributes.get("state_class"),
                    "area_id": area_id,
                    "area_name": area_name,
                    "last_changed": entity.get("last_changed"),
                    "last_updated": entity.get("last_updated"),
                }
            )
        sensors.sort(key=lambda sensor: sensor["entity_id"])
        return {"count": len(sensors), "sensors": sensors}
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502, detail="Home Assistant sensor states unavailable")




def _kelvin(value: Any) -> int | None:
    """Return a plausible Kelvin integer, otherwise None (never raises)."""
    if type(value) is int and 1000 <= value <= 20000:
        return value
    if type(value) is float and value.is_integer() and 1000 <= value <= 20000:
        return int(value)
    return None


@app.get("/api/entities")
async def get_readable_lights_and_switches(x_api_key: str = Header(default="")):
    """Return read-approved light and switch states. This endpoint is read-only."""
    _check_api_key(x_api_key)

    allowed_ids = _allowed_read_entity_ids()
    target_ids = {
        entity_id
        for entity_id in allowed_ids
        if entity_id.split(".", 1)[0] in {"light", "switch"}
    }
    if not target_ids:
        return {"count": 0, "entities": []}

    try:
        entity_registry, device_registry, area_registry = await _registry_data()
        states = await asyncio.to_thread(_ha_rest_get, "/api/states")

        registry = {
            item.get("entity_id"): item
            for item in entity_registry
            if item.get("entity_id")
        }
        devices = {item.get("id"): item for item in device_registry}
        areas = {item.get("area_id"): item for item in area_registry}
        state_by_id = {
            item.get("entity_id"): item
            for item in states
            if item.get("entity_id")
        }

        entities = []
        for entity_id in sorted(target_ids):
            domain = entity_id.split(".", 1)[0]
            state_data = state_by_id.get(entity_id, {})
            attributes = state_data.get("attributes") or {}
            entity_config = registry.get(entity_id, {})
            device = devices.get(entity_config.get("device_id"), {})
            area_id = entity_config.get("area_id") or device.get("area_id")
            brightness = attributes.get("brightness")
            if type(brightness) is not int or not 0 <= brightness <= 255:
                brightness = None

            supported_modes = attributes.get("supported_color_modes")
            if not isinstance(supported_modes, list):
                supported_modes = []
            else:
                supported_modes = [mode for mode in supported_modes if isinstance(mode, str)]

            members_raw = attributes.get("entity_id")
            is_group = domain == "light" and isinstance(members_raw, list)
            group_members = (
                sorted(
                    {
                        member
                        for member in members_raw
                        if isinstance(member, str)
                        and member.startswith("light.")
                        and member != entity_id
                        and member in allowed_ids
                    }
                )
                if is_group
                else []
            )
            is_light = domain == "light"

            entities.append(
                {
                    "entity_id": entity_id,
                    "domain": domain,
                    "name": (
                        attributes.get("friendly_name")
                        or entity_config.get("name")
                        or entity_config.get("original_name")
                        or entity_id
                    ),
                    "state": state_data.get("state", "unavailable"),
                    "area_id": area_id,
                    "area_name": areas.get(area_id, {}).get("name") if area_id else None,
                    "device_class": attributes.get("device_class") or entity_config.get("device_class"),
                    "icon": attributes.get("icon"),
                    "unit": attributes.get("unit_of_measurement"),
                    "brightness": brightness,
                    "brightness_pct": round(brightness * 100 / 255) if brightness is not None else None,
                    "color_mode": attributes.get("color_mode") if isinstance(attributes.get("color_mode"), str) else None,
                    "supported_color_modes": supported_modes,
                    "color_temp_kelvin": _kelvin(attributes.get("color_temp_kelvin")) if is_light else None,
                    "min_color_temp_kelvin": _kelvin(attributes.get("min_color_temp_kelvin")) if is_light else None,
                    "max_color_temp_kelvin": _kelvin(attributes.get("max_color_temp_kelvin")) if is_light else None,
                    "is_group": is_group,
                    "group_members": group_members,
                    "last_changed": state_data.get("last_changed"),
                    "last_updated": state_data.get("last_updated"),
                }
            )

        return {"count": len(entities), "entities": entities}
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502, detail="Home Assistant entity states unavailable")




@app.get("/api/security")
async def get_security_status(x_api_key: str = Header(default="")):
    """Return read-approved Verisure alarm, lock, and opening sensor states. Read-only."""
    _check_api_key(x_api_key)

    allowed_ids = _allowed_read_entity_ids()
    try:
        entity_registry, device_registry, area_registry = await _registry_data()
        states = await asyncio.to_thread(_ha_rest_get, "/api/states")

        registry = {
            item.get("entity_id"): item
            for item in entity_registry
            if item.get("entity_id")
        }
        devices = {item.get("id"): item for item in device_registry}
        areas = {item.get("area_id"): item for item in area_registry}
        state_by_id = {
            item.get("entity_id"): item
            for item in states
            if item.get("entity_id")
        }

        # Keep this endpoint scoped to Verisure entities; the app's allowlist
        # and dashboard registry provide the two additional read permissions.
        target_ids = []
        for entity_id in allowed_ids:
            domain = entity_id.split(".", 1)[0]
            entity_config = registry.get(entity_id, {})
            if (
                domain in {"alarm_control_panel", "lock", "binary_sensor"}
                and entity_config.get("platform") == "verisure"
            ):
                target_ids.append(entity_id)

        entities = []
        for entity_id in sorted(target_ids):
            domain = entity_id.split(".", 1)[0]
            state_data = state_by_id.get(entity_id, {})
            attributes = state_data.get("attributes") or {}
            entity_config = registry.get(entity_id, {})
            device = devices.get(entity_config.get("device_id"), {})
            area_id = entity_config.get("area_id") or device.get("area_id")

            entities.append(
                {
                    "entity_id": entity_id,
                    "domain": domain,
                    "name": (
                        attributes.get("friendly_name")
                        or entity_config.get("name")
                        or entity_config.get("original_name")
                        or entity_id
                    ),
                    "state": state_data.get("state", "unavailable"),
                    "area_id": area_id,
                    "area_name": areas.get(area_id, {}).get("name") if area_id else None,
                    "device_class": attributes.get("device_class") or entity_config.get("device_class"),
                    "method": attributes.get("method") if isinstance(attributes.get("method"), str) else None,
                    "changed_by": attributes.get("changed_by") if isinstance(attributes.get("changed_by"), str) else None,
                    "last_changed": state_data.get("last_changed"),
                    "last_updated": state_data.get("last_updated"),
                }
            )

        return {"count": len(entities), "entities": entities}
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502, detail="Home Assistant security states unavailable")


@app.get("/api/inventory/entities")
async def get_inventory_entities(x_api_key: str = Header(default="")):
    _check_api_key(x_api_key)
    try:
        entity_registry, device_registry, area_registry = await _registry_data()
        states = await asyncio.to_thread(_ha_rest_get, "/api/states")

        devices = {d.get("id"): d for d in device_registry}
        areas = {a.get("area_id"): a for a in area_registry}
        registry = {
            e.get("entity_id"): e
            for e in entity_registry
            if e.get("entity_id")
        }
        state_by_id = {
            s.get("entity_id"): s
            for s in states
            if s.get("entity_id")
        }

        # Union: include registry entries even without a current state, plus
        # state-backed entities that do not have a registry entry.
        all_entity_ids = set(registry) | set(state_by_id)
        result = []

        for entity_id in all_entity_ids:
            if not ENTITY_ID_RE.fullmatch(entity_id):
                continue

            reg = registry.get(entity_id, {})
            device = devices.get(reg.get("device_id"), {})
            area_id = reg.get("area_id") or device.get("area_id")
            state = state_by_id.get(entity_id, {})
            attrs = state.get("attributes", {})

            name = (
                attrs.get("friendly_name")
                or reg.get("name")
                or reg.get("original_name")
                or entity_id
            )

            result.append(
                {
                    "entity_id": entity_id,
                    "domain": entity_id.split(".", 1)[0],
                    "name": name,
                    "area_id": area_id,
                    "area_name": areas.get(area_id, {}).get("name") if area_id else None,
                    "device_id": reg.get("device_id"),
                    "device_class": attrs.get("device_class"),
                    "state_class": attrs.get("state_class"),
                    "unit_of_measurement": attrs.get("unit_of_measurement"),
                    "integration": reg.get("platform"),
                    "manufacturer": device.get("manufacturer"),
                    "model": device.get("model"),
                }
            )

        result.sort(key=lambda item: item["entity_id"])
        return {"count": len(result), "entities": result}
    except Exception:
        raise HTTPException(status_code=502, detail="Home Assistant inventory unavailable")


@app.get("/api/allowlist")
def get_allowlist(x_api_key: str = Header(default="")):
    _check_api_key(x_api_key)
    with ALLOWLIST_LOCK:
        state = _load_allowlist()
    return {
        "version": state.get("version", 0),
        "hash": state.get("hash"),
        "updated_at": state.get("updated_at"),
        "entities": state.get("entities", []),
    }


@app.put("/api/allowlist")
def put_allowlist(
    payload: AllowlistPayload,
    x_api_key: str = Header(default=""),
    x_admin_key: str = Header(default=""),
):
    _check_api_key(x_api_key)
    _check_admin_key(x_admin_key)
    entities = _validate_allowlist(payload)

    with ALLOWLIST_LOCK:
        current = _load_allowlist()
        current_version = int(current.get("version", 0))
        if payload.version <= current_version:
            raise HTTPException(
                status_code=409,
                detail=f"Version must be greater than stored version {current_version}",
            )

        saved_at = _utc_now()
        new_state = {
            "version": payload.version,
            "hash": payload.hash,
            "updated_at": saved_at,
            "entities": entities,
        }
        try:
            _save_allowlist(new_state)
        except Exception:
            raise HTTPException(status_code=500, detail="Could not save allowlist")

    return {
        "ok": True,
        "version": payload.version,
        "hash": payload.hash,
        "count": len(entities),
        "saved_at": saved_at,
    }

# B2.1: separate command module; all existing read endpoints remain unchanged.
from light_control import install_light_control
install_light_control(
    app, _check_api_key, _check_admin_key, _load_allowlist, ALLOWLIST_LOCK,
    lambda: _ha_rest_get("/api/states"), _registry_data,
)

# 1.5.1: read-only Matter identity diagnostics; light control above is unchanged.
from matter_diagnostics import install_matter_diagnostics
install_matter_diagnostics(app, _check_api_key, _load_allowlist, ALLOWLIST_LOCK, _registry_data)


# Matter-only switch control; existing light control routes remain unchanged.
from switch_control import install_matter_switch_control
install_matter_switch_control(
    app, _check_api_key, _check_admin_key, _load_allowlist, ALLOWLIST_LOCK,
    lambda: _ha_rest_get("/api/states"), _registry_data,
)

# Vacuum read and control (not Matter); existing routes remain unchanged.
from vacuum_control import install_vacuum_control
install_vacuum_control(
    app, _check_api_key, _check_admin_key, _load_allowlist, ALLOWLIST_LOCK,
    lambda: _ha_rest_get("/api/states"), _registry_data,
)

# Automation and scene read support (read-only, no control); existing routes
# remain unchanged.
from automations_read import install_automations_read
install_automations_read(
    app, _check_api_key, _load_allowlist, ALLOWLIST_LOCK,
    lambda: _ha_rest_get("/api/states"), _registry_data,
)

# Media player read support (read-only, no control); existing routes remain
# unchanged.
from media_players_read import install_media_players_read
install_media_players_read(
    app, _check_api_key, _load_allowlist, ALLOWLIST_LOCK,
    lambda: _ha_rest_get("/api/states"), _registry_data,
)


# Matsal Sonos media control: exact single-speaker target, raw group membership checked.
from media_player_control import install_matsal_media_control
install_matsal_media_control(
    app, _check_api_key, _check_admin_key, _load_allowlist, ALLOWLIST_LOCK,
    lambda: _ha_rest_get("/api/states"), _registry_data,
)
