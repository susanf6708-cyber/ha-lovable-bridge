"""Read-only Matter identity diagnostics (bridge 1.5.1).

Reads only the Home Assistant entity and device registries. Never touches
/data, plan signing keys, the nonce register, plans or Home Assistant
services. Identity values are returned only in the authenticated response
and are never logged.
"""
from fastapi import Header, HTTPException

from light_control import matter_identity_verified, parse_matter_light_unique_id, registry_well_formed, unique_registry_index

NOT_FOUND = "Entity is not available for diagnostics"


def matter_diagnosis(entity_id, entity_registry, device_registry):
    """Explain the Matter identity of one entity. `verified` is the exact control-path rule."""
    # Same lookup as the control path: duplicated entity or device ids are never resolved.
    all_entries = [e for e in entity_registry if isinstance(e, dict)] if isinstance(entity_registry, (list, tuple)) else []
    entries, duplicate_entities = unique_registry_index(all_entries, "entity_id")
    device_by_id, duplicate_devices = unique_registry_index(device_registry, "id")
    entry = entries.get(entity_id) or {}
    device_id = entry.get("device_id")
    device = device_by_id.get(device_id) if isinstance(device_id, str) and device_id else None
    unique_id = entry.get("unique_id") if isinstance(entry.get("unique_id"), str) else None
    parsed = parse_matter_light_unique_id(unique_id)
    identifiers = device.get("identifiers") if isinstance(device, dict) else None
    well_formed = isinstance(identifiers, (list, tuple)) and all(
        isinstance(i, (list, tuple)) and len(i) == 2 and all(isinstance(p, str) for p in i) for i in identifiers)
    matter_ids = [i[1][len("deviceid_"):] for i in identifiers if i[0] == "matter" and i[1].startswith("deviceid_")] if well_formed else []
    checks = {
        "entity_registry_well_formed": registry_well_formed(entity_registry, "entity_id"),
        "device_registry_well_formed": registry_well_formed(device_registry, "id"),
        "registry_entry_found": bool(entry) or entity_id in duplicate_entities,
        "registry_entry_unique": bool(entry) and entity_id not in duplicate_entities,
        "platform_is_matter": entry.get("platform") == "matter",
        "device_entry_unique": isinstance(device_id, str) and bool(device_id) and device_id not in duplicate_devices,
        "device_linked": isinstance(device, dict),
        "unique_id_present": unique_id is not None,
        "unique_id_format_valid": parsed is not None,
        # The strict parser succeeds only for a native device (no bridged endpoint)
        # or a bridged device whose device and entity endpoints match. Missing or
        # malformed values fail closed instead of being guessed.
        "bridged_endpoint_matches": parsed is not None,
        "unique_id_unique": unique_id is not None and sum(
            1 for o in all_entries if o.get("platform") == "matter" and o.get("unique_id") == unique_id) == 1,
        "identifiers_well_formed": well_formed,
        "single_matter_identifier": len(matter_ids) == 1,
        "identifier_matches_device_and_endpoint": parsed is not None and len(matter_ids) == 1 and matter_ids[0] in (
            parsed["device_id"], f"{parsed['device_id']}-{parsed['endpoint']}"),
    }
    official = bool(entry) and isinstance(device, dict) and matter_identity_verified(entry, device, all_entries)
    return {
        "entity_id": entity_id,
        "unique_id": unique_id,
        "platform": entry.get("platform"),
        "device_id": device_id if isinstance(device_id, str) else None,
        "device_found": isinstance(device, dict),
        "identifiers": [list(i) for i in identifiers] if well_formed else None,
        "via_device_id": device.get("via_device_id") if isinstance(device, dict) else None,
        "parsed": None if parsed is None else {
            "matter_device_id": parsed["device_id"], "endpoint": parsed["endpoint"], "key": parsed["key"]},
        "checks": checks,
        # Fail closed: approved only when the control-path rule and every listed check pass.
        "verified": bool(official and all(checks.values())),
    }


def install_matter_diagnostics(app, api_check, read_policy, policy_lock, read_registry):
    @app.get("/api/diagnostics/matter/{entity_id}")
    async def matter_diagnostics(entity_id: str, x_api_key: str = Header(default="")):
        api_check(x_api_key)
        if not entity_id.startswith("light."):
            raise HTTPException(status_code=404, detail=NOT_FOUND)
        with policy_lock:
            policy = read_policy()
        if not any(isinstance(p, dict) and p.get("entity_id") == entity_id and p.get("read") is True
                   for p in policy.get("entities", [])):
            raise HTTPException(status_code=404, detail=NOT_FOUND)
        try:
            entity_registry, device_registry, _areas = await read_registry()
            return matter_diagnosis(entity_id, entity_registry or [], device_registry or [])
        except Exception:
            # Unexpected registry data never yields a result; no details are returned or logged.
            raise HTTPException(status_code=502, detail="Home Assistant registry unavailable")
