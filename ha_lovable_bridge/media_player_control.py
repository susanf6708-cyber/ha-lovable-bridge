"""Strict single-speaker Sonos control for the Matsal Era 100 only.

No group control, generic service proxy, retries, or automatic fallback.
Every plan and execution verifies the raw Home Assistant group_members list.
"""
import asyncio
import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import time
import urllib.request
from pathlib import Path
from fastapi import Header
from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt, Field

from light_control import Execute, PlanStore, TTL, fail, registry_well_formed, unique_registry_index

MATSAL_PLAYER = "media_player.unnamed_room_unnamed_room_2"
MATSAL_MANUFACTURER = "Sonos"
# Home Assistant reports the Matsal speaker as "Era 100 SL" (the microphone-free
# Era 100); both names of the same model are accepted, nothing else.
MATSAL_MODELS = frozenset({"Era 100", "Era 100 SL"})
MEDIA_ID = re.compile(r"^media_player\.[a-z0-9_]+$")
MEDIA_COMMANDS = {"media_play", "media_pause", "volume_set", "volume_mute"}


class MediaCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    command: str
    volume_pct: StrictInt | None = None
    is_muted: StrictBool | None = None

class MediaExecute(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    plan_token: str = Field(min_length=10, max_length=65536)


class MediaPlanStore(PlanStore):
    """Independent signing key, replay database and HMAC domain for media."""
    def __init__(self, directory: Path):
        super().__init__(directory)
        self.key_path = directory / "media-plan-signing.key"
        self.nonce_path = directory / "media-plan-nonces.sqlite3"

    def sign(self, plan: dict) -> str:
        from light_control import canonical, _encode
        new_key = not self.key_path.exists()
        key = self.key(create=True)
        self.initialize_replay(key, new_key)
        raw = canonical(plan)
        return _encode(raw) + "." + _encode(hmac.digest(key, b"ha-media-plan-v1\\0" + raw, "sha256"))

    def verify(self, token: str, target: str, now: int) -> dict:
        from light_control import _decode
        key = self.key()
        try:
            left, right = token.split(".")
            raw, signature = _decode(left), _decode(right)
            if not hmac.compare_digest(signature, hmac.digest(key, b"ha-media-plan-v1\\0" + raw, "sha256")):
                fail(403, "Invalid media command plan")
            plan = json.loads(raw)
            if plan["schema_version"] != 1 or plan["target_entity_id"] != target:
                fail(403, "Invalid media command plan")
            if type(plan["issued_at"]) is not int or type(plan["expires_at"]) is not int:
                fail(403, "Invalid media command plan")
            if plan["issued_at"] > now or plan["expires_at"] - plan["issued_at"] != TTL or now >= plan["expires_at"]:
                fail(409, "Media command plan expired")
            if not re.fullmatch(r"[0-9a-f]{64}", plan["nonce"]):
                fail(403, "Invalid media command plan")
            return plan
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException):
                raise
            fail(403, "Invalid media command plan")


def _normalize(request: MediaCommand) -> dict:
    command = request.command
    if command not in MEDIA_COMMANDS:
        fail(422, "Unsupported media command")
    if command == "volume_set":
        if request.volume_pct is None or type(request.volume_pct) is not int or not 0 <= request.volume_pct <= 100 or request.is_muted is not None:
            fail(422, "Volume must be an integer from 0 to 100")
        return {"command": command, "parameters": {"volume_pct": request.volume_pct}}
    if command == "volume_mute":
        if type(request.is_muted) is not bool or request.volume_pct is not None:
            fail(422, "Mute state must be a boolean")
        return {"command": command, "parameters": {"is_muted": request.is_muted}}
    if request.volume_pct is not None or request.is_muted is not None:
        fail(422, "Unexpected media command parameters")
    return {"command": command, "parameters": {}}


class MatsalMediaController:
    def __init__(self, directory, read_policy, policy_lock, read_states, read_registry, write, clock=None):
        self.store = MediaPlanStore(Path(directory))
        self.read_policy, self.lock = read_policy, policy_lock
        self.read_states, self.read_registry, self.write = read_states, read_registry, write
        self.clock = clock or (lambda: int(time.time()))

    def context(self, target, request, registry, devices, policy):
        if target != MATSAL_PLAYER or not MEDIA_ID.fullmatch(target):
            fail(403, "Only the approved Matsal speaker can be controlled")
        command = _normalize(request)
        if not registry_well_formed(registry, "entity_id"):
            fail(409, "Media player registry cannot be verified")
        entries, _ = unique_registry_index(registry, "entity_id")
        entry = entries.get(target)
        if not entry or entry.get("disabled_by") is not None or entry.get("platform") != "sonos":
            fail(409, "Matsal Sonos integration cannot be verified")
        if not registry_well_formed(devices, "id"):
            fail(409, "Matsal speaker device registry cannot be verified")
        device_entries, _ = unique_registry_index(devices, "id")
        device_id = entry.get("device_id")
        device = device_entries.get(device_id) if isinstance(device_id, str) else None
        if (
            not device
            or device.get("manufacturer") != MATSAL_MANUFACTURER
            or not isinstance(device.get("model"), str)
            or device.get("model") not in MATSAL_MODELS
            or device.get("disabled_by") is not None
        ):
            fail(409, "Expected Sonos Era 100 device cannot be verified")
        permissions = {
            item.get("entity_id"): item for item in policy.get("entities", [])
            if isinstance(item, dict)
        }
        permission = permissions.get(target, {})
        if permission.get("read") is not True or permission.get("control") is not True or command["command"] not in permission.get("commands", []):
            fail(403, "Media command is not permitted")
        try:
            states = self.read_states()
        except Exception:
            fail(502, "Home Assistant media player state unavailable")
        if not isinstance(states, list):
            fail(502, "Home Assistant media player state unavailable")
        matches = [s for s in states if isinstance(s, dict) and s.get("entity_id") == target]
        if len(matches) != 1:
            fail(409, "Matsal speaker state is ambiguous")
        state = matches[0]
        if state.get("state") not in {"playing", "paused", "idle", "on", "standby"}:
            fail(409, "Matsal speaker is unavailable")
        attrs = state.get("attributes")
        if not isinstance(attrs, dict):
            fail(409, "Matsal speaker attributes cannot be verified")
        # Raw HA data, not the filtered read endpoint: exact singleton only.
        members = attrs.get("group_members")
        if not isinstance(members, list) or members != [target]:
            fail(409, "Matsal speaker is grouped or group membership is unknown")
        if command["command"] == "media_play" and state.get("state") == "playing":
            fail(409, "Matsal speaker is already playing")
        if command["command"] == "media_pause" and state.get("state") != "playing":
            fail(409, "Matsal speaker is not playing")
        if command["command"] == "volume_mute" and type(attrs.get("is_volume_muted")) is not bool:
            fail(409, "Mute state cannot be verified")
        if command["command"] == "volume_set":
            current = attrs.get("volume_level")
            if isinstance(current, bool) or not isinstance(current, (int, float)) or not math.isfinite(current) or not 0 <= current <= 1:
                fail(409, "Volume state cannot be verified")
        return {
            "target_entity_id": target, **command,
            "device_id": device_id,
            "manufacturer": device.get("manufacturer"),
            "model": device.get("model"),
            "allowlist_version": policy.get("version", 0),
            "allowlist_hash": policy.get("hash"),
            "group_members": [target],
        }

    async def plan(self, target, request):
        try:
            registry, devices, _areas = await self.read_registry()
        except Exception:
            fail(502, "Home Assistant verification unavailable")
        def build():
            with self.lock:
                context = self.context(target, request, registry, devices, self.read_policy())
                now = self.clock()
                plan = {"schema_version": 1, "nonce": secrets.token_hex(32), "issued_at": now, "expires_at": now + TTL, **context}
                return {"plan": plan, "plan_token": self.store.sign(plan)}
        try:
            return await asyncio.to_thread(build)
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException): raise
            fail(502, "Home Assistant verification unavailable")

    async def execute(self, target, token):
        plan = self.store.verify(token, target, self.clock())
        try:
            registry, devices, _areas = await self.read_registry()
        except Exception:
            fail(502, "Home Assistant verification unavailable")
        request = MediaCommand(command=plan.get("command"), **plan.get("parameters", {}))
        def run():
            with self.lock:
                self.store.verify(token, target, self.clock())
                context = self.context(target, request, registry, devices, self.read_policy())
                if any(plan.get(k) != v for k, v in context.items()):
                    fail(409, "Media command plan no longer matches current speaker or policy")
                self.store.verify(token, target, self.clock())
                self.store.consume(plan, self.clock())
                service, payload = _service_call(plan["command"], plan["parameters"], target)
                try:
                    self.write(service, payload)
                    return {"status": "dispatched", "target_entity_id": target}
                except Exception:
                    return {"status": "uncertain", "target_entity_id": target}
        try:
            return await asyncio.to_thread(run)
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException): raise
            fail(502, "Home Assistant verification unavailable")


def _service_call(command, parameters, target):
    if command == "media_play": return "media_play", {"entity_id": target}
    if command == "media_pause": return "media_pause", {"entity_id": target}
    if command == "volume_set": return "volume_set", {"entity_id": target, "volume_level": parameters["volume_pct"] / 100}
    if command == "volume_mute": return "volume_mute", {"entity_id": target, "is_volume_muted": parameters["is_muted"]}
    fail(422, "Unsupported media command")


def _ha_media_write(service, payload):
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token: raise RuntimeError("Home Assistant unavailable")
    request = urllib.request.Request(
        "http://supervisor/core/api/services/media_player/" + service,
        data=json.dumps(payload).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        response.read(1024)


def install_matsal_media_control(app, api_check, admin_check, read_policy, policy_lock, read_states, read_registry, directory=Path("/data"), write=_ha_media_write):
    controller = MatsalMediaController(directory, read_policy, policy_lock, read_states, read_registry, write)
    @app.post("/api/media_players/{entity_id}/command-plan")
    async def command_plan(entity_id: str, payload: MediaCommand, x_api_key: str = Header(default=""), x_admin_key: str = Header(default="")):
        api_check(x_api_key); admin_check(x_admin_key)
        return await controller.plan(entity_id, payload)
    @app.post("/api/media_players/{entity_id}/commands")
    async def commands(entity_id: str, payload: MediaExecute, x_api_key: str = Header(default=""), x_admin_key: str = Header(default="")):
        api_check(x_api_key); admin_check(x_admin_key)
        return await controller.execute(entity_id, payload.plan_token)
    return controller
