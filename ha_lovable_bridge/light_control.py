"""B2.1: fail-closed, single-use light commands. No generic HA proxy."""
import asyncio
import base64
import colorsys
from contextlib import closing
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import time
import urllib.request
from pathlib import Path
from typing import Any
from fastapi import Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictInt

LIGHT_ID = re.compile(r"^light\.[a-z0-9_]+$")
MODES = {"brightness", "color_temp", "hs", "xy", "rgb", "rgbw", "rgbww", "white"}
COLOR_MODES = {"hs", "xy", "rgb", "rgbw", "rgbww"}
TTL = 30
MAX_TARGETS = 128


# Home Assistant Matter identity (homeassistant/components/matter/helpers.py, core dev 2026-12-07):
#   operational id  = "<compressed_fabric_id:016X>-<node_id:016X>"
#   device id       = "<operational id>-MatterNodeDevice"  (bridged device: "-<bridged endpoint id>")
#   entity unique_id = "<device id>-<endpoint id>-<description key>-<cluster id>-<attribute id>"
#   device identifier = ("matter", "deviceid_<device id>"), child device: ("matter", "deviceid_<device id>-<endpoint id>")
# Light entities use one of the four light description keys below. Anything else, including
# pre-migration (legacy) unique_ids, fails closed.
MATTER_LIGHT_KEYS = ("MatterLight", "MatterHSColorLightFallback", "MatterXYColorLightFallback", "MatterColorTemperatureLightFallback")
MATTER_LIGHT_UNIQUE_ID = re.compile(
    r"(?P<device>(?P<fabric>[0-9A-F]{16})-(?P<node>[0-9A-F]{16})-(?:MatterNodeDevice|(?P<bridged>[1-9][0-9]{0,4})))"
    r"-(?P<endpoint>[1-9][0-9]{0,4})-(?P<key>" + "|".join(MATTER_LIGHT_KEYS) + r")-(?P<cluster>[0-9]{1,10})-(?P<attribute>[0-9]{1,10})")
MAX_ENDPOINT = 65534


def parse_matter_light_unique_id(unique_id):
    """Return the parsed identity of a Home Assistant Matter light unique_id, or None."""
    if not isinstance(unique_id, str): return None
    match = MATTER_LIGHT_UNIQUE_ID.fullmatch(unique_id)
    if not match: return None
    endpoint = int(match["endpoint"])
    bridged = int(match["bridged"]) if match["bridged"] else None
    if endpoint > MAX_ENDPOINT or (bridged is not None and (bridged > MAX_ENDPOINT or bridged != endpoint)): return None
    return {"device_id": match["device"], "endpoint": endpoint, "key": match["key"]}


def unique_registry_index(items, key):
    """Index registry items by key. A key that occurs more than once, even in identical
    copies, is left out of the index so every lookup for it fails closed. Items whose key is missing,
    empty or not a string are ignored and can never identify anything. Returns (index, duplicate keys)."""
    if not isinstance(items, (list, tuple)): return {}, set()
    dicts = [item for item in items if isinstance(item, dict) and isinstance(item.get(key), str) and item.get(key)]
    counts = {}
    for item in dicts: counts[item.get(key)] = counts.get(item.get(key), 0) + 1
    return {item.get(key): item for item in dicts if counts[item.get(key)] == 1}, {k for k, n in counts.items() if n > 1}


def registry_well_formed(items, key):
    """True only for a list whose every item is a dict with a non-empty string key.
    Any malformed item makes the whole registry ambiguous, so identity checks fail closed."""
    return isinstance(items, (list, tuple)) and all(
        isinstance(item, dict) and isinstance(item.get(key), str) and item.get(key) for item in items)


def matter_identity_verified(entry, device, entries):
    """True only when the entity's unique_id provably belongs to its linked Matter device and endpoint."""
    if not isinstance(entry, dict) or not isinstance(device, dict): return False
    if entry.get("platform") != "matter" or not entry.get("device_id") or device.get("id") != entry.get("device_id"): return False
    identity = parse_matter_light_unique_id(entry.get("unique_id"))
    if identity is None: return False
    # The same Matter identity must not be registered twice (inconsistent registry).
    # `entries` is the complete registry list (or a dict); duplicates hidden by an index must still count.
    others = entries.values() if isinstance(entries, dict) else entries
    if sum(1 for other in others if isinstance(other, dict) and other.get("platform") == "matter" and other.get("unique_id") == entry["unique_id"]) != 1: return False
    identifiers = device.get("identifiers")
    if not isinstance(identifiers, (list, tuple)): return False
    device_ids = []
    for identifier in identifiers:
        if not isinstance(identifier, (list, tuple)) or len(identifier) != 2 or not all(isinstance(part, str) for part in identifier): return False
        if identifier[0] == "matter" and identifier[1].startswith("deviceid_"): device_ids.append(identifier[1][len("deviceid_"):])
    # Exactly one Matter device identity: the node/bridged device, or its child device for this exact endpoint.
    if len(device_ids) != 1: return False
    expected = identity["device_id"]
    return device_ids[0] in (expected, f"{expected}-{identity['endpoint']}")

class Command(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    command: str
    brightness_pct: StrictInt | None = None
    color_temp_kelvin: StrictInt | None = None
    hs_color: list[StrictInt] | None = None
    xy_color: list[float] | None = None
    rgb_color: list[StrictInt] | None = None
    rgbw_color: list[StrictInt] | None = None
    rgbww_color: list[StrictInt] | None = None

class Execute(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    plan_token: str = Field(min_length=10, max_length=65536)


def fail(status=403, message="Light command is not permitted"):
    raise HTTPException(status_code=status, detail=message)


def normalize_command(request: Command) -> dict:
    data = request.model_dump(exclude_unset=True)
    command = data.pop("command")
    keys = set(data)
    if command in {"turn_on", "turn_off"}:
        if keys: fail(422, "Unexpected command parameters")
    elif command == "brightness":
        if keys != {"brightness_pct"} or type(data["brightness_pct"]) is not int or not 0 <= data["brightness_pct"] <= 100:
            fail(422, "Invalid brightness")
    elif command == "color_temp":
        if keys != {"color_temp_kelvin"} or type(data["color_temp_kelvin"]) is not int or not 1000 <= data["color_temp_kelvin"] <= 20000:
            fail(422, "Invalid Kelvin value")
    elif command == "color":
        lengths = {"hs_color": 2, "xy_color": 2, "rgb_color": 3, "rgbw_color": 4, "rgbww_color": 5}
        if len(keys) != 1 or not keys <= lengths.keys(): fail(422, "Exactly one color format is required")
        key = next(iter(keys))
        value = data[key]
        if not isinstance(value, list) or len(value) != lengths[key]: fail(422, "Invalid color channels")
        limits = [360, 100] if key == "hs_color" else [1, 1] if key == "xy_color" else [255] * lengths[key]
        if any(type(x) not in {int, float} or not math.isfinite(x) or not 0 <= x <= limit for x, limit in zip(value, limits)):
            fail(422, "Invalid color channels")
    else: fail(422, "Unsupported light command")
    return {"command": command, "parameters": data}


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def _decode(value: str) -> bytes:
    return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


class PlanStore:
    def __init__(self, directory: Path):
        self.directory = directory
        self.key_path = directory / "light-plan-signing.key"
        self.nonce_path = directory / "light-plan-nonces.sqlite3"

    def key(self, create=False) -> bytes:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            if create and not self.key_path.exists():
                # Publish a completely fsynced key atomically, never a partially written file.
                temp = self.directory / (".light-key-" + secrets.token_hex(16))
                fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(secrets.token_bytes(64)); stream.flush(); os.fsync(stream.fileno())
                    try: os.link(temp, self.key_path)
                    except FileExistsError: pass
                    directory_fd = os.open(self.directory, os.O_RDONLY)
                    try: os.fsync(directory_fd)
                    finally: os.close(directory_fd)
                finally: temp.unlink(missing_ok=True)
            fd = os.open(self.key_path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as stream:
                if os.fstat(stream.fileno()).st_mode & 0o077: fail(503, "Plan signing storage unavailable")
                key = stream.read()
            if len(key) != 64: fail(503, "Plan signing storage unavailable")
            return key
        except HTTPException: raise
        except Exception: fail(503, "Plan signing storage unavailable")

    def sign(self, plan: dict) -> str:
        new_key = not self.key_path.exists()
        key = self.key(create=True)
        self.initialize_replay(key, new_key)
        raw = canonical(plan)
        return _encode(raw) + "." + _encode(hmac.digest(key, b"ha-light-plan-v1\0" + raw, "sha256"))

    def verify(self, token: str, target: str, now: int) -> dict:
        key = self.key()  # Never regenerate a missing key during execution.
        try:
            left, right = token.split(".")
            raw, signature = _decode(left), _decode(right)
            if not hmac.compare_digest(signature, hmac.digest(key, b"ha-light-plan-v1\0" + raw, "sha256")): fail(403, "Invalid command plan")
            plan = json.loads(raw)
            if plan["schema_version"] != 1 or plan["target_entity_id"] != target: fail(403, "Invalid command plan")
            if type(plan["issued_at"]) is not int or type(plan["expires_at"]) is not int: fail(403, "Invalid command plan")
            if plan["issued_at"] > now or plan["expires_at"] - plan["issued_at"] != TTL or now >= plan["expires_at"]: fail(409, "Command plan expired")
            if not re.fullmatch(r"[0-9a-f]{64}", plan["nonce"]): fail(403, "Invalid command plan")
            return plan
        except HTTPException: raise
        except Exception: fail(403, "Invalid command plan")

    def initialize_replay(self, key: bytes, new_key: bool):
        try:
            if not self.nonce_path.exists() and not new_key:
                fail(503, "Plan replay storage unavailable")
            with closing(sqlite3.connect(self.nonce_path, timeout=5)) as db:
                os.chmod(self.nonce_path, 0o600)
                db.execute("PRAGMA synchronous=FULL")
                if new_key:
                    db.execute("CREATE TABLE IF NOT EXISTS consumed (nonce TEXT PRIMARY KEY, expires_at INTEGER NOT NULL)")
                    db.execute("CREATE TABLE IF NOT EXISTS signing (id INTEGER PRIMARY KEY CHECK(id=1), fingerprint TEXT NOT NULL)")
                    db.execute("INSERT OR REPLACE INTO signing VALUES (1, ?)", (hashlib.sha256(key).hexdigest(),))
                    db.commit()
                else:
                    fingerprint = db.execute("SELECT fingerprint FROM signing WHERE id=1").fetchone()
                    if not fingerprint or fingerprint[0] != hashlib.sha256(key).hexdigest(): fail(503, "Plan replay storage unavailable")
                    db.execute("SELECT nonce FROM consumed LIMIT 1")
        except HTTPException: raise
        except Exception: fail(503, "Plan replay storage unavailable")

    def consume(self, plan: dict, now: int):
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            # SQLite commits before any HA write; unique nonce survives threads and restarts.
            with closing(sqlite3.connect("file:" + str(self.nonce_path) + "?mode=rw", uri=True, timeout=5)) as db:
                db.execute("PRAGMA synchronous=FULL")
                fingerprint = db.execute("SELECT fingerprint FROM signing WHERE id=1").fetchone()
                if not fingerprint or fingerprint[0] != hashlib.sha256(self.key()).hexdigest(): fail(503, "Plan replay storage unavailable")
                db.execute("BEGIN IMMEDIATE")
                db.execute("DELETE FROM consumed WHERE expires_at <= ?", (now,))
                try: db.execute("INSERT INTO consumed VALUES (?, ?)", (plan["nonce"], plan["expires_at"]))
                except sqlite3.IntegrityError: fail(409, "Command plan already consumed")
                db.commit()
        except HTTPException: raise
        except Exception: fail(503, "Plan replay storage unavailable")


def required_commands(command, parameters):
    result = {command}
    if command in {"brightness", "color_temp", "color"}: result.add("turn_on")
    if command == "brightness" and parameters["brightness_pct"] == 0: result.add("turn_off")
    return result


def _converted_color(parameters, modes):
    key, value = next(iter(parameters.items()))
    if key.removesuffix("_color") in modes: return parameters
    # The color picker uses RGB; convert explicitly for each lamp rather than trusting HA coercion.
    if key != "rgb_color": fail(422, "Color format is not supported by every target")
    r, g, b = value
    if "hs" in modes:
        h, s, _ = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
        return {"hs_color": [round(h * 360), round(s * 100)]}
    if "xy" in modes:
        channels = [x / 255 for x in value]
        r, g, b = [((x + .055) / 1.055) ** 2.4 if x > .04045 else x / 12.92 for x in channels]
        x = r * .4124 + g * .3576 + b * .1805
        y = r * .2126 + g * .7152 + b * .0722
        z = r * .0193 + g * .1192 + b * .9505
        total = x + y + z
        return {"xy_color": [x / total, y / total] if total else [0., 0.]}
    if "rgbw" in modes: return {"rgbw_color": value + [0]}
    if "rgbww" in modes: return {"rgbww_color": value + [0, 0]}
    fail(422, "Color is not supported")


class LightController:
    def __init__(self, directory, read_policy, policy_lock, read_states, read_registry, write, clock=None):
        self.store = PlanStore(Path(directory))
        self.read_policy, self.lock = read_policy, policy_lock
        self.read_states, self.read_registry, self.write = read_states, read_registry, write
        self.clock = clock or (lambda: int(time.time()))

    def context(self, target, command, registry, policy, devices):
        if not LIGHT_ID.fullmatch(target): fail(422, "Invalid light target")
        states = {s.get("entity_id"): s for s in self.read_states() if isinstance(s, dict)}
        if not registry_well_formed(registry, "entity_id") or not registry_well_formed(devices, "id"):
            fail(409, "Light target cannot be verified")
        all_entries = [e for e in registry if isinstance(e, dict)]
        entries, _ = unique_registry_index(all_entries, "entity_id")
        device_by_id, _ = unique_registry_index(devices, "id")
        approved = {p.get("entity_id"): p for p in policy.get("entities", []) if isinstance(p, dict)}
        requested = command["command"]
        parameters = command["parameters"]
        def inspect(entity_id):
            if not isinstance(entity_id, str) or not LIGHT_ID.fullmatch(entity_id): fail()
            permission = approved.get(entity_id, {})
            if permission.get("read") is not True or permission.get("control") is not True or not required_commands(requested, parameters) <= set(permission.get("commands", [])): fail()
            entry = entries.get(entity_id)
            state = states.get(entity_id)
            if not entry or entry.get("disabled_by") is not None or not state or state.get("state") not in {"on", "off"}: fail(409, "Light target cannot be verified")
            attributes = state.get("attributes")
            if not isinstance(attributes, dict): fail(409, "Light target cannot be verified")
            if entry.get("platform") == "group" and "entity_id" not in attributes: fail(409, "Group structure cannot be verified")
            return attributes
        root = inspect(target)
        is_group = "entity_id" in root
        if is_group:
            members = root["entity_id"]
            if not isinstance(members, list) or not members or len(members) > MAX_TARGETS: fail(409, "Group structure cannot be verified")
            if any(not isinstance(m, str) or not LIGHT_ID.fullmatch(m) or m == target for m in members): fail(409, "Group structure cannot be verified")
            leaves = sorted(set(members))
        else: leaves = [target]
        per_target = []
        for leaf in leaves:
            attributes = inspect(leaf)
            if is_group and ("entity_id" in attributes or entries[leaf].get("platform") == "group"): fail(409, "Nested light groups are not supported")
            # No universal HA flag proves physical individuality. Fail closed for opaque native aggregates.
            # Matter's light implementation addresses a single registered node endpoint, not an HA group.
            entry = entries[leaf]
            device = device_by_id.get(entry.get("device_id"), {})
            identifiers = device.get("identifiers", [])
            if not matter_identity_verified(entry, device, all_entries):
                fail(409, "Individual light identity cannot be verified")
            raw_modes = attributes.get("supported_color_modes", [])
            if not isinstance(raw_modes, list) or any(not isinstance(m, str) for m in raw_modes): fail(422, "Invalid light capabilities")
            modes = set(raw_modes)
            if requested == "brightness" and not modes & MODES: fail(422, "Brightness is not supported")
            if requested == "color_temp":
                low, high = attributes.get("min_color_temp_kelvin"), attributes.get("max_color_temp_kelvin")
                if "color_temp" not in modes or type(low) is not int or type(high) is not int or not 1000 <= low < high <= 20000 or not low <= parameters["color_temp_kelvin"] <= high: fail(422, "Kelvin value is outside supported range")
            mapped = _converted_color(parameters, modes) if requested == "color" else parameters
            per_target.append({"entity_id": leaf, "parameters": mapped})
        return {"target_entity_id": target, "leaf_entity_ids": leaves, "command": requested, "parameters": parameters, "per_target": per_target,
                "allowlist_version": policy.get("version", 0), "allowlist_hash": policy.get("hash")}

    async def plan(self, target, request):
        normalized = normalize_command(request)
        try: registry, devices, _areas = await self.read_registry()
        except Exception: fail(502, "Home Assistant verification unavailable")
        def build():
            with self.lock:
                context = self.context(target, normalized, registry, self.read_policy(), devices)
                now = self.clock()
                plan = {"schema_version": 1, "nonce": secrets.token_hex(32), "issued_at": now, "expires_at": now + TTL, **context}
                return {"plan": plan, "plan_token": self.store.sign(plan)}
        try: return await asyncio.to_thread(build)
        except HTTPException: raise
        except Exception: fail(502, "Home Assistant verification unavailable")

    async def execute(self, target, token):
        plan = self.store.verify(token, target, self.clock())
        try: registry, devices, _areas = await self.read_registry()
        except Exception: fail(502, "Home Assistant verification unavailable")
        def run():
            # Serializes policy replacement with final verification, nonce consumption and writes.
            with self.lock:
                self.store.verify(token, target, self.clock())
                context = self.context(target, {"command": plan["command"], "parameters": plan["parameters"]}, registry, self.read_policy(), devices)
                if any(plan.get(k) != v for k, v in context.items()): fail(409, "Command plan no longer matches current targets or policy")
                self.store.verify(token, target, self.clock())
                self.store.consume(plan, self.clock())
                completed = 0
                for item in context["per_target"]:
                    service = "turn_off" if plan["command"] == "turn_off" or (plan["command"] == "brightness" and plan["parameters"]["brightness_pct"] == 0) else "turn_on"
                    data = {} if service == "turn_off" else item["parameters"]
                    try:
                        self.write(service, {"entity_id": item["entity_id"], **data})
                        completed += 1
                    except Exception:
                        return {"status": "uncertain", "completed_targets": completed, "total_targets": len(context["per_target"])}
                return {"status": "dispatched", "completed_targets": completed, "total_targets": len(context["per_target"])}
        try: return await asyncio.to_thread(run)
        except HTTPException: raise
        except Exception: fail(502, "Home Assistant verification unavailable")


def _ha_light_write(service, payload):
    # Service and target are constructed exclusively by the verified controller.
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token: raise RuntimeError("Home Assistant unavailable")
    request = urllib.request.Request("http://supervisor/core/api/services/light/" + service,
        data=json.dumps(payload).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=5) as response:
        response.read(1024)  # Never return HA state or tokens to the caller.


def install_light_control(app, api_check, admin_check, read_policy, policy_lock, read_states, read_registry, directory=Path("/data"), write=_ha_light_write):
    controller = LightController(directory, read_policy, policy_lock, read_states, read_registry, write)
    @app.post("/api/lights/{entity_id}/command-plan")
    async def command_plan(entity_id: str, payload: Command, x_api_key: str = Header(default=""), x_admin_key: str = Header(default="")):
        api_check(x_api_key); admin_check(x_admin_key)
        return await controller.plan(entity_id, payload)
    @app.post("/api/lights/{entity_id}/commands")
    async def commands(entity_id: str, payload: Execute, x_api_key: str = Header(default=""), x_admin_key: str = Header(default="")):
        api_check(x_api_key); admin_check(x_admin_key)
        return await controller.execute(entity_id, payload.plan_token)
    return controller
