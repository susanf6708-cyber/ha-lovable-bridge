"""Matter-only switch control. Reuses the B2.1 signed, single-use plan store."""
import asyncio
import os
import json
import urllib.request
from pathlib import Path
from fastapi import Header
from pydantic import BaseModel, ConfigDict, Field

from light_control import Execute, PlanStore, TTL, fail, registry_well_formed, unique_registry_index
from matter_diagnostics import matter_diagnosis


class SwitchCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    command: str


class MatterSwitchController:
    def __init__(self, directory, read_policy, policy_lock, read_states, read_registry, write, clock=None):
        self.store = PlanStore(Path(directory))
        self.read_policy, self.lock = read_policy, policy_lock
        self.read_states, self.read_registry, self.write = read_states, read_registry, write
        self.clock = clock

    def context(self, target, command, registry, policy, devices):
        if not isinstance(target, str) or not __import__("re").fullmatch(r"switch\\.[a-z0-9_]+", target):
            fail(422, "Invalid switch target")
        requested = command["command"]
        if requested not in {"turn_on", "turn_off"}:
            fail(422, "Unsupported switch command")
        states = {s.get("entity_id"): s for s in self.read_states() if isinstance(s, dict)}
        if not registry_well_formed(registry, "entity_id") or not registry_well_formed(devices, "id"):
            fail(409, "Matter switch identity cannot be verified")
        entries, _ = unique_registry_index(registry, "entity_id")
        device_by_id, _ = unique_registry_index(devices, "id")
        approved = {p.get("entity_id"): p for p in policy.get("entities", []) if isinstance(p, dict)}
        permission = approved.get(target, {})
        if permission.get("read") is not True or permission.get("control") is not True or requested not in permission.get("commands", []):
            fail(403, "Matter switch command is not permitted")
        entry = entries.get(target)
        state = states.get(target)
        if not entry or entry.get("disabled_by") is not None or not state or state.get("state") not in {"on", "off"}:
            fail(409, "Matter switch target cannot be verified")
        device_id = entry.get("device_id")
        device = device_by_id.get(device_id) if isinstance(device_id, str) else None
        diagnosis = matter_diagnosis(target, registry, devices)
        if entry.get("platform") != "matter" or not isinstance(device, dict) or not diagnosis.get("verified"):
            fail(409, "Matter switch identity cannot be verified")
        return {"target_entity_id": target, "leaf_entity_ids": [target], "command": requested, "parameters": {},
                "per_target": [{"entity_id": target, "parameters": {}}],
                "allowlist_version": policy.get("version", 0), "allowlist_hash": policy.get("hash")}

    async def plan(self, target, request):
        if request.command not in {"turn_on", "turn_off"}: fail(422, "Unsupported switch command")
        try: registry, devices, _areas = await self.read_registry()
        except Exception: fail(502, "Home Assistant verification unavailable")
        def build():
            with self.lock:
                context = self.context(target, {"command": request.command}, registry, self.read_policy(), devices)
                import time, secrets
                now = int(time.time()) if self.clock is None else self.clock()
                plan = {"schema_version": 1, "nonce": secrets.token_hex(32), "issued_at": now, "expires_at": now + TTL, **context}
                return {"plan": plan, "plan_token": self.store.sign(plan)}
        try: return await asyncio.to_thread(build)
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException): raise
            fail(502, "Home Assistant verification unavailable")

    async def execute(self, target, token):
        import time
        now = int(time.time()) if self.clock is None else self.clock()
        plan = self.store.verify(token, target, now)
        try: registry, devices, _areas = await self.read_registry()
        except Exception: fail(502, "Home Assistant verification unavailable")
        def run():
            with self.lock:
                now2 = int(time.time()) if self.clock is None else self.clock()
                self.store.verify(token, target, now2)
                context = self.context(target, {"command": plan["command"]}, registry, self.read_policy(), devices)
                if any(plan.get(k) != v for k, v in context.items()): fail(409, "Command plan no longer matches current targets or policy")
                self.store.verify(token, target, int(time.time()) if self.clock is None else self.clock())
                self.store.consume(plan, int(time.time()) if self.clock is None else self.clock())
                try:
                    self.write(plan["command"], {"entity_id": target})
                    return {"status": "dispatched", "completed_targets": 1, "total_targets": 1}
                except Exception:
                    return {"status": "uncertain", "completed_targets": 0, "total_targets": 1}
        try: return await asyncio.to_thread(run)
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException): raise
            fail(502, "Home Assistant verification unavailable")


def _ha_switch_write(service, payload):
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token: raise RuntimeError("Home Assistant unavailable")
    request = urllib.request.Request("http://supervisor/core/api/services/switch/" + service,
        data=json.dumps(payload).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=5) as response:
        response.read(1024)


def install_matter_switch_control(app, api_check, admin_check, read_policy, policy_lock, read_states, read_registry, directory=Path("/data"), write=_ha_switch_write):
    controller = MatterSwitchController(directory, read_policy, policy_lock, read_states, read_registry, write)
    @app.post("/api/switches/{entity_id}/command-plan")
    async def command_plan(entity_id: str, payload: SwitchCommand, x_api_key: str = Header(default=""), x_admin_key: str = Header(default="")):
        api_check(x_api_key); admin_check(x_admin_key)
        return await controller.plan(entity_id, payload)
    @app.post("/api/switches/{entity_id}/commands")
    async def commands(entity_id: str, payload: Execute, x_api_key: str = Header(default=""), x_admin_key: str = Header(default="")):
        api_check(x_api_key); admin_check(x_admin_key)
        return await controller.execute(entity_id, payload.plan_token)
    return controller
