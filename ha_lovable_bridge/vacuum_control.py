"""Vacuum read and control. Reuses the B2.1 signed, single-use plan store.

Unlike light/switch control, vacuums are not Matter devices, so there is no
Matter identity to verify. Instead every plan and execution revalidates that
the entity exists in the registry, is not disabled, is approved for reading
and control with the requested command in the stored allowlist, and currently
reports a known vacuum state. Anything else fails closed.
"""
import asyncio
import os
import json
import re
import secrets
import time
import urllib.request
from pathlib import Path
from fastapi import Header, HTTPException
from pydantic import BaseModel, ConfigDict

from light_control import Execute, PlanStore, TTL, fail, registry_well_formed, unique_registry_index

VACUUM_COMMANDS = {"start", "pause", "stop", "return_to_base"}
# States a vacuum entity may legitimately report. "unavailable"/"unknown" and
# anything unrecognised fail closed: a command must never be dispatched to a
# robot whose current condition cannot be verified.
VACUUM_STATES = {"cleaning", "docked", "paused", "returning", "error", "idle"}
COMMAND_STATES = {
    "start": {"docked", "paused", "idle", "error"},
    "pause": {"cleaning", "returning"},
    "stop": {"cleaning", "paused", "returning"},
    "return_to_base": {"cleaning", "paused", "idle", "error"},
}
VACUUM_ID = re.compile(r"vacuum\.[a-z0-9_]+")


class VacuumCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    command: str


class VacuumController:
    def __init__(self, directory, read_policy, policy_lock, read_states, read_registry, write, clock=None):
        self.store = PlanStore(Path(directory))
        self.read_policy, self.lock = read_policy, policy_lock
        self.read_states, self.read_registry, self.write = read_states, read_registry, write
        self.clock = clock or (lambda: int(time.time()))

    def context(self, target, command, registry, policy):
        if not isinstance(target, str) or not VACUUM_ID.fullmatch(target):
            fail(422, "Invalid vacuum target")
        requested = command["command"]
        if requested not in VACUUM_COMMANDS:
            fail(422, "Unsupported vacuum command")
        states = {s.get("entity_id"): s for s in self.read_states() if isinstance(s, dict)}
        if not registry_well_formed(registry, "entity_id"):
            fail(409, "Vacuum target cannot be verified")
        entries, _ = unique_registry_index(registry, "entity_id")
        approved = {p.get("entity_id"): p for p in policy.get("entities", []) if isinstance(p, dict)}
        permission = approved.get(target, {})
        if permission.get("read") is not True or permission.get("control") is not True or requested not in permission.get("commands", []):
            fail(403, "Vacuum command is not permitted")
        entry = entries.get(target)
        state = states.get(target)
        if not entry or entry.get("disabled_by") is not None or not state or state.get("state") not in VACUUM_STATES:
            fail(409, "Vacuum target cannot be verified")
        if state["state"] not in COMMAND_STATES[requested]:
            fail(409, "Vacuum command is not valid for the current state")
        return {"target_entity_id": target, "leaf_entity_ids": [target], "command": requested, "parameters": {},
                "per_target": [{"entity_id": target, "parameters": {}}],
                "allowlist_version": policy.get("version", 0), "allowlist_hash": policy.get("hash")}

    async def plan(self, target, request):
        if request.command not in VACUUM_COMMANDS: fail(422, "Unsupported vacuum command")
        try: registry, _devices, _areas = await self.read_registry()
        except Exception: fail(502, "Home Assistant verification unavailable")
        def build():
            with self.lock:
                context = self.context(target, {"command": request.command}, registry, self.read_policy())
                now = self.clock()
                plan = {"schema_version": 1, "nonce": secrets.token_hex(32), "issued_at": now, "expires_at": now + TTL, **context}
                return {"plan": plan, "plan_token": self.store.sign(plan)}
        try: return await asyncio.to_thread(build)
        except Exception as exc:
            if isinstance(exc, HTTPException): raise
            fail(502, "Home Assistant verification unavailable")

    async def execute(self, target, token):
        plan = self.store.verify(token, target, self.clock())
        try: registry, _devices, _areas = await self.read_registry()
        except Exception: fail(502, "Home Assistant verification unavailable")
        def run():
            with self.lock:
                self.store.verify(token, target, self.clock())
                context = self.context(target, {"command": plan["command"]}, registry, self.read_policy())
                if any(plan.get(k) != v for k, v in context.items()): fail(409, "Command plan no longer matches current targets or policy")
                self.store.verify(token, target, self.clock())
                self.store.consume(plan, self.clock())
                try:
                    self.write(plan["command"], {"entity_id": target})
                    return {"status": "dispatched", "completed_targets": 1, "total_targets": 1}
                except Exception:
                    # The service call may or may not have reached the robot;
                    # report uncertain and never retry automatically.
                    return {"status": "uncertain", "completed_targets": 0, "total_targets": 1}
        try: return await asyncio.to_thread(run)
        except Exception as exc:
            if isinstance(exc, HTTPException): raise
            fail(502, "Home Assistant verification unavailable")

    async def read_vacuums(self):
        """Return read-approved vacuum states. Read-only; no service calls."""
        with self.lock:
            policy = self.read_policy()
        approved_ids = {
            item["entity_id"]
            for item in policy.get("entities", [])
            if isinstance(item, dict)
            and isinstance(item.get("entity_id"), str)
            and item["entity_id"].startswith("vacuum.")
            and item.get("read") is True
        }
        if not approved_ids:
            return {"count": 0, "vacuums": []}
        try:
            registry, devices, areas = await self.read_registry()
            states = await asyncio.to_thread(self.read_states)
        except Exception:
            fail(502, "Home Assistant vacuum states unavailable")
        entries = {e.get("entity_id"): e for e in registry if isinstance(e, dict) and e.get("entity_id")}
        device_by_id = {d.get("id"): d for d in devices if isinstance(d, dict)}
        area_by_id = {a.get("area_id"): a for a in areas if isinstance(a, dict)}
        state_by_id = {s.get("entity_id"): s for s in states if isinstance(s, dict) and s.get("entity_id")}

        vacuums = []
        for entity_id in sorted(approved_ids):
            state_data = state_by_id.get(entity_id, {})
            attributes = state_data.get("attributes") or {}
            entry = entries.get(entity_id, {})
            device = device_by_id.get(entry.get("device_id"), {})
            area_id = entry.get("area_id") or device.get("area_id")
            battery = attributes.get("battery_level")
            if type(battery) is not int or not 0 <= battery <= 100:
                battery = None
            vacuums.append({
                "entity_id": entity_id,
                "domain": "vacuum",
                "name": (
                    attributes.get("friendly_name")
                    or entry.get("name")
                    or entry.get("original_name")
                    or entity_id
                ),
                "state": state_data.get("state", "unavailable"),
                "battery_level": battery,
                "fan_speed": attributes.get("fan_speed") if isinstance(attributes.get("fan_speed"), str) else None,
                "status": attributes.get("status") if isinstance(attributes.get("status"), str) else None,
                "area_id": area_id,
                "area_name": area_by_id.get(area_id, {}).get("name") if area_id else None,
                "last_changed": state_data.get("last_changed"),
                "last_updated": state_data.get("last_updated"),
            })
        return {"count": len(vacuums), "vacuums": vacuums}


def _ha_vacuum_write(service, payload):
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token: raise RuntimeError("Home Assistant unavailable")
    request = urllib.request.Request("http://supervisor/core/api/services/vacuum/" + service,
        data=json.dumps(payload).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=5) as response:
        response.read(1024)


def install_vacuum_control(app, api_check, admin_check, read_policy, policy_lock, read_states, read_registry, directory=Path("/data"), write=_ha_vacuum_write):
    controller = VacuumController(directory, read_policy, policy_lock, read_states, read_registry, write)
    @app.get("/api/vacuums")
    async def vacuums(x_api_key: str = Header(default="")):
        api_check(x_api_key)
        return await controller.read_vacuums()
    @app.post("/api/vacuums/{entity_id}/command-plan")
    async def command_plan(entity_id: str, payload: VacuumCommand, x_api_key: str = Header(default=""), x_admin_key: str = Header(default="")):
        api_check(x_api_key); admin_check(x_admin_key)
        return await controller.plan(entity_id, payload)
    @app.post("/api/vacuums/{entity_id}/commands")
    async def commands(entity_id: str, payload: Execute, x_api_key: str = Header(default=""), x_admin_key: str = Header(default="")):
        api_check(x_api_key); admin_check(x_admin_key)
        return await controller.execute(entity_id, payload.plan_token)
    return controller
