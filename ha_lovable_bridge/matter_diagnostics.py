"""Read-only Matter identity diagnostics (bridge 1.5.2).

Reads only the Home Assistant entity and device registries. Never touches
/data, plan signing keys, the nonce register, plans or Home Assistant
services. Identity values are returned only in the authenticated response
and are never logged.

light.* entities are judged by the exact control-path rule. Other Matter
entities (switch, sensor, ...) are judged by the same checks with a general
unique_id parser; that result is identity-only and grants no control.
"""
import re

from fastapi import Header, HTTPException

from light_control import MAX_ENDPOINT, matter_identity_verified, parse_matter_light_unique_id, registry_well_formed, unique_registry_index

NOT_FOUND = "Entity is not available for diagnostics"
ENTITY_ID = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")
NODE_SUFFIX = "-MatterNodeDevice"
# Same layout as the light pattern, but any entity key and endpoint 0 (root node entities).
MATTER_UNIQUE_ID = re.compile(
    r"(?P<device>[0-9A-F]{16}-[0-9A-F]{16}-(?:MatterNodeDevice|(?P<bridged>[1-9][0-9]{0,4})))"
    r"-(?P<endpoint>0|[1-9][0-9]{0,4})-(?P<key>[A-Za-z0-9_]+)-(?P<cluster>[0-9]{1,10})-(?P<attribute>[0-9]{1,10})")


def parse_matter_unique_id(unique_id):
    """Parsed identity of any Home Assistant Matter unique_id, or None. Diagnostics only:
    the control path keeps its own light parser. The strict endpoint rule is the same:
    a bridged device endpoint must equal the entity endpoint."""
    if not isinstance(unique_id, str): return None
    match = MATTER_UNIQUE_ID.fullmatch(unique_id)
    if not match: return None
    endpoint = int(match["endpoint"])
    bridged = int(match["bridged"]) if match["bridged"] else None
    if endpoint > MAX_ENDPOINT or (bridged is not None and (bridged > MAX_ENDPOINT or bridged != endpoint)): return None
    return {"device_id": match["device"], "endpoint": endpoint, "key": match["key"]}


def _matter_identifiers(device):
    """(identifiers are well formed, Matter device ids) for a device registry item."""
    identifiers = device.get("identifiers") if isinstance(device, dict) else None
    well_formed = isinstance(identifiers, (list, tuple)) and all(
        isinstance(i, (list, tuple)) and len(i) == 2 and all(isinstance(p, str) for p in i) for i in identifiers)
    ids = [i[1][len("deviceid_"):] for i in identifiers if i[0] == "matter" and i[1].startswith("deviceid_")] if well_formed else []
    return well_formed, ids


def _connection(parsed, device, device_by_id, verified):
    """direct, bridged or unknown. Anything not positively established is unknown, never assumed."""
    def result(kind, reason=None, parent=None): return {"type": kind, "reason": reason, "parent_device": parent}
    if not verified: return result("unknown", "identity_not_verified")
    if "via_device_id" not in device: return result("unknown", "via_device_id_not_reported")
    via, node_device = device["via_device_id"], parsed["device_id"].endswith(NODE_SUFFIX)
    if via is None:
        return result("direct") if node_device else result("unknown", "bridged_identity_without_parent_device")
    if node_device: return result("unknown", "node_identity_with_parent_device")
    parent = device_by_id.get(via) if isinstance(via, str) and via else None
    if not isinstance(parent, dict): return result("unknown", "parent_device_not_resolved")
    well_formed, parent_ids = _matter_identifiers(parent)
    # The parent must be the Matter node (bridge) of the same fabric and node as the entity.
    if parent_ids != [parsed["device_id"].rsplit("-", 1)[0] + NODE_SUFFIX]: return result("unknown", "parent_is_not_the_matter_node")
    return result("bridged", None, {
        "device_id": via, "name": parent.get("name_by_user") or parent.get("name"), "manufacturer": parent.get("manufacturer"),
        "model": parent.get("model"), "identifiers": [list(i) for i in parent["identifiers"]]})


def matter_diagnosis(entity_id, entity_registry, device_registry):
    """Explain the Matter identity of one entity. For light.* `verified` is the exact control-path rule."""
    is_light = entity_id.startswith("light.")
    parse = parse_matter_light_unique_id if is_light else parse_matter_unique_id
    # Same lookup as the control path: duplicated entity or device ids are never resolved.
    all_entries = [e for e in entity_registry if isinstance(e, dict)] if isinstance(entity_registry, (list, tuple)) else []
    entries, duplicate_entities = unique_registry_index(all_entries, "entity_id")
    device_by_id, duplicate_devices = unique_registry_index(device_registry, "id")
    entry = entries.get(entity_id) or {}
    is_matter = entry.get("platform") == "matter"
    device_id = entry.get("device_id")
    device = device_by_id.get(device_id) if isinstance(device_id, str) and device_id else None
    unique_id = entry.get("unique_id") if isinstance(entry.get("unique_id"), str) else None
    parsed = parse(unique_id)
    well_formed, matter_ids = _matter_identifiers(device)
    checks = {
        "entity_registry_well_formed": registry_well_formed(entity_registry, "entity_id"),
        "device_registry_well_formed": registry_well_formed(device_registry, "id"),
        "registry_entry_found": bool(entry) or entity_id in duplicate_entities,
        "registry_entry_unique": bool(entry) and entity_id not in duplicate_entities,
        "platform_is_matter": is_matter,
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
    # Lights must also pass the control path's own rule; other domains rely on the checks above.
    official = bool(entry) and isinstance(device, dict) and (not is_light or matter_identity_verified(entry, device, all_entries))
    # Fail closed: approved only when the rule and every listed check pass.
    verified = bool(official and all(checks.values()))
    fabric, node, suffix = parsed["device_id"].split("-") if parsed else (None, None, None)
    return {
        "entity_id": entity_id,
        # light_control_rule: same decision as the control path. identity_only: never a control decision.
        "scope": "light_control_rule" if is_light else "identity_only",
        # Registry identity values are shown only for Matter entities.
        "unique_id": unique_id if is_matter else None,
        "platform": entry.get("platform"),
        "device_id": device_id if isinstance(device_id, str) else None,
        "device_found": isinstance(device, dict),
        "identifiers": [list(i) for i in device["identifiers"]] if well_formed and is_matter else None,
        "via_device_id": device.get("via_device_id") if isinstance(device, dict) else None,
        "parsed": None if parsed is None else {
            "matter_device_id": parsed["device_id"], "endpoint": parsed["endpoint"], "key": parsed["key"],
            "fabric_id": fabric, "node_id": node, "node_id_decimal": int(node, 16), "device_suffix": suffix},
        "connection": _connection(parsed, device, device_by_id, verified),
        "linked_entities": sorted(o["entity_id"] for o in all_entries if isinstance(o.get("entity_id"), str) and o.get("device_id") == device_id)
        if is_matter and isinstance(device, dict) else [],
        "checks": checks,
        "verified": verified,
    }


def install_matter_diagnostics(app, api_check, read_policy, policy_lock, read_registry):
    @app.get("/api/diagnostics/matter/{entity_id}")
    async def matter_diagnostics(entity_id: str, x_api_key: str = Header(default="")):
        api_check(x_api_key)
        if not ENTITY_ID.fullmatch(entity_id):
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
