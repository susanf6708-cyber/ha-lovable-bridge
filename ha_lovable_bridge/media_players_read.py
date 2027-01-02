"""Read-only media player states. No control endpoints.

Mirrors the automation and scene read module: only ``media_player.*`` entities
approved for reading in the stored allowlist are returned, the area is resolved
from the entity registry entry with a fallback to its device, and malformed or
unavailable Home Assistant data is reported as nulls instead of being guessed
at. ``group_members`` is strictly filtered to entities that are themselves
approved for reading so unapproved speakers never leak through a Sonos group.

Nothing here calls a Home Assistant service, creates command plans, or writes
anywhere; play, pause, stop, volume and mute control are deliberately not
implemented.
"""
import asyncio
import math
import re
from datetime import datetime

from fastapi import Header

from light_control import fail, unique_registry_index

MEDIA_PLAYER_ID = re.compile(r"media_player\.[a-z0-9_]+")
# Known valid Home Assistant media_player playback states. Anything else
# ("unavailable", "unknown", missing, unrecognised) fails closed to
# state=None and available=False instead of inventing a playback state.
MEDIA_PLAYER_STATES = {
    "playing",
    "paused",
    "idle",
    "off",
    "standby",
    "buffering",
    "on",
}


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


def _bool_or_none(value):
    """Return ``value`` if it is strictly a boolean, else None."""
    return value if isinstance(value, bool) else None


def _non_negative_number(value):
    """Return finite non-negative float (rejecting booleans), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _volume_percent(value):
    """Convert Home Assistant ``volume_level`` (0.0..1.0) to integer 0..100."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0.0 or number > 1.0:
        return None
    return round(number * 100)


def _approved_group_members(value, approved_ids):
    """Filter ``group_members`` to unique entity IDs approved for reading."""
    if not isinstance(value, list):
        return []
    result = []
    seen = set()
    for member in value:
        if (
            isinstance(member, str)
            and member in approved_ids
            and member not in seen
        ):
            seen.add(member)
            result.append(member)
    return result


class MediaPlayersReader:
    def __init__(self, read_policy, policy_lock, read_states, read_registry):
        self.read_policy, self.lock = read_policy, policy_lock
        self.read_states, self.read_registry = read_states, read_registry

    def _approved_ids(self):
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
            and MEDIA_PLAYER_ID.fullmatch(item["entity_id"])
            and item.get("read") is True
        }

    async def _snapshot(self, approved_ids):
        """Registry/device/area/state indexes for the approved media players.

        Duplicated ids are left out of their index so area and state
        resolution for an ambiguous entity fails closed instead of picking
        one of the copies.
        """
        try:
            registry, devices, areas = await self.read_registry()
            states = await asyncio.to_thread(self.read_states)
        except Exception:
            fail(502, "Home Assistant media player states unavailable")
        if not all(isinstance(items, list) for items in (registry, devices, areas, states)):
            fail(502, "Home Assistant media player states unavailable")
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
                "manufacturer": _text(device.get("manufacturer")),
                "model": _text(device.get("model")),
            }))
        return rows

    async def list_media_players(self):
        approved_ids = self._approved_ids()
        if not approved_ids:
            return {"count": 0, "media_players": []}
        items = []
        for entity_id, state_data, attributes, meta in await self._snapshot(approved_ids):
            raw_state = state_data.get("state")
            is_valid_state = isinstance(raw_state, str) and raw_state in MEDIA_PLAYER_STATES
            items.append({
                "entity_id": entity_id,
                **meta,
                "available": is_valid_state,
                "state": raw_state if is_valid_state else None,
                "media_title": _text(attributes.get("media_title")),
                "media_artist": _text(attributes.get("media_artist")),
                "media_album_name": _text(attributes.get("media_album_name")),
                "media_duration": _non_negative_number(attributes.get("media_duration")),
                "media_position": _non_negative_number(attributes.get("media_position")),
                "media_position_updated_at": _timestamp(attributes.get("media_position_updated_at")),
                "volume_level": _volume_percent(attributes.get("volume_level")),
                "is_volume_muted": _bool_or_none(attributes.get("is_volume_muted")),
                "group_members": _approved_group_members(
                    attributes.get("group_members"), approved_ids
                ),
            })
        return {"count": len(items), "media_players": items}


def install_media_players_read(
    app, check_api_key, read_policy, policy_lock, read_states, read_registry
):
    reader = MediaPlayersReader(read_policy, policy_lock, read_states, read_registry)

    @app.get("/api/media_players")
    async def list_media_players(x_api_key: str = Header(default="")):
        check_api_key(x_api_key)
        return await reader.list_media_players()
