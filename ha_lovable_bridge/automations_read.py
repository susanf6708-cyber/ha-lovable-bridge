"""Read-only automation and scene states. No control endpoints.

Mirrors the vacuum read endpoint: only entities approved for reading in the
stored allowlist are returned, the area is resolved from the entity registry
entry with a fallback to its device, and malformed Home Assistant data is
reported as nulls (or, for an automation whose state is not ``on``/``off``,
skipped) instead of being guessed at. Nothing here calls a Home Assistant
service, creates plans, or writes anywhere; enabling, disabling, triggering
automations and activating scenes are deliberately not implemented.
"""
import asyncio
import re
from datetime import datetime

from fastapi import Header

from light_control import fail, unique_registry_index

AUTOMATION_ID = re.compile(r"automation\.[a-z0-9_]+")
SCENE_ID = re.compile(r"scene\.[a-z0-9_]+")
# The only states an automation entity may legitimately report. Anything
# else ("unavailable", "unknown", missing, unrecognised) fails closed: the
# automation is left out rather than reported with an invented state.
AUTOMATION_STATES = {"on", "off"}
# Home Assistant automation run modes. The mode is reported only when it is
# one of these; anything else is omitted rather than guessed at.
AUTOMATION_MODES = {"single", "restart", "queued", "parallel"}


def _timestamp(value):
    """Return ``value`` if it is a parseable ISO timestamp string, else None."""
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return None
    return value


def _text(value):
    """Return ``value`` if it is a non-empty string, else None."""
    return value if isinstance(value, str) and value.strip() else None


class AutomationsReader:
    def __init__(self, read_policy, policy_lock, read_states, read_registry):
        self.read_policy, self.lock = read_policy, policy_lock
        self.read_states, self.read_registry = read_states, read_registry

    def _approved_ids(self, pattern):
        with self.lock:
            policy = self.read_policy()
        entities = policy.get("entities") if isinstance(policy, dict) else None
        if not isinstance(entities, list):
            return set()
        return {
            item["entity_id"]
            for item in entities
            if isinstance(item, dict)
            and isinstance(item.get("entity_id"), str)
            and pattern.fullmatch(item["entity_id"])
            and item.get("read") is True
        }

    async def _snapshot(self, approved_ids):
        """Registry/device/area/state indexes for the approved entities.

        Duplicated ids are left out of their index, so area and state
        resolution for an ambiguous entity fails closed instead of picking
        one of the copies.
        """
        try:
            registry, devices, areas = await self.read_registry()
            states = await asyncio.to_thread(self.read_states)
        except Exception:
            fail(502, "Home Assistant automation and scene states unavailable")
        if not all(isinstance(items, list) for items in (registry, devices, areas, states)):
            fail(502, "Home Assistant automation and scene states unavailable")
        entries, _ = unique_registry_index(registry, "entity_id")
        device_by_id, _ = unique_registry_index(devices, "id")
        area_by_id, _ = unique_registry_index(areas, "area_id")
        state_by_id, _ = unique_registry_index(states, "entity_id")
        rows = []
        for entity_id in sorted(approved_ids):
            state_data = state_by_id.get(entity_id, {})
            attributes = state_data.get("attributes")
            if not isinstance(attributes, dict):
                attributes = {}
            entry = entries.get(entity_id, {})
            device = device_by_id.get(entry.get("device_id"), {}) \
                if isinstance(entry.get("device_id"), str) else {}
            area_id = _text(entry.get("area_id")) or _text(device.get("area_id"))
            area = area_by_id.get(area_id, {}) if area_id else {}
            rows.append((entity_id, state_data, attributes, {
                "friendly_name": (
                    _text(attributes.get("friendly_name"))
                    or _text(entry.get("name"))
                    or _text(entry.get("original_name"))
                    or entity_id
                ),
                "area_id": area_id,
                "area_name": _text(area.get("name")),
                "last_changed": _timestamp(state_data.get("last_changed")),
                "last_updated": _timestamp(state_data.get("last_updated")),
            }))
        return rows

    async def read_automations(self):
        """Return read-approved automation states. Read-only; no service calls."""
        approved_ids = self._approved_ids(AUTOMATION_ID)
        if not approved_ids:
            return {"count": 0, "automations": []}
        automations = []
        for entity_id, state_data, attributes, common in await self._snapshot(approved_ids):
            state = state_data.get("state")
            if state not in AUTOMATION_STATES:
                continue
            automation = {
                "entity_id": entity_id,
                "state": state,
                "friendly_name": common["friendly_name"],
                "last_triggered": _timestamp(attributes.get("last_triggered")),
            }
            if attributes.get("mode") in AUTOMATION_MODES:
                automation["mode"] = attributes["mode"]
            automation.update({
                "area_id": common["area_id"],
                "area_name": common["area_name"],
                "last_changed": common["last_changed"],
                "last_updated": common["last_updated"],
            })
            automations.append(automation)
        return {"count": len(automations), "automations": automations}

    async def read_scenes(self):
        """Return read-approved scenes. Read-only; no service calls.

        A scene entity's state is the timestamp of its last activation, or
        "unknown" when it has never been activated; anything that is not a
        parseable timestamp is reported as a null ``last_activated``.
        """
        approved_ids = self._approved_ids(SCENE_ID)
        if not approved_ids:
            return {"count": 0, "scenes": []}
        scenes = []
        for entity_id, state_data, _attributes, common in await self._snapshot(approved_ids):
            scenes.append({
                "entity_id": entity_id,
                "friendly_name": common["friendly_name"],
                "last_activated": _timestamp(state_data.get("state")),
                "area_id": common["area_id"],
                "area_name": common["area_name"],
                "last_changed": common["last_changed"],
                "last_updated": common["last_updated"],
            })
        return {"count": len(scenes), "scenes": scenes}


def install_automations_read(app, api_check, read_policy, policy_lock, read_states, read_registry):
    reader = AutomationsReader(read_policy, policy_lock, read_states, read_registry)
    @app.get("/api/automations")
    async def automations(x_api_key: str = Header(default="")):
        api_check(x_api_key)
        return await reader.read_automations()
    @app.get("/api/scenes")
    async def scenes(x_api_key: str = Header(default="")):
        api_check(x_api_key)
        return await reader.read_scenes()
    return reader
