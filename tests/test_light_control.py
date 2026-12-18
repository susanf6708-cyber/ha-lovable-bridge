import asyncio
import ast
import copy
import hashlib
import importlib.util
import io
import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ha_lovable_bridge"))
from light_control import Command, LightController, install_light_control, parse_matter_light_unique_id

FABRIC = "1A2B3C4D5E6F7081"
DEV = {"light.a": f"{FABRIC}-0000000000000011-MatterNodeDevice", "light.b": f"{FABRIC}-0000000000000012-MatterNodeDevice"}
UID = {"light.a": DEV["light.a"] + "-1-MatterLight-6-0", "light.b": DEV["light.b"] + "-1-MatterLight-6-0", "light.group": "light.group"}

class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = 1000
        self.calls = []
        self.policy = {"version": 1, "hash": "a" * 64, "entities": [self.permission(x) for x in ["light.a", "light.b", "light.group"]]}
        self.states = [self.state("light.a"), self.state("light.b"), self.state("light.group", ["light.a", "light.b"])]
        self.registry = [{"entity_id": x, "platform": "group" if x == "light.group" else "matter", "disabled_by": None, "device_id": "dev-" + x, "unique_id": UID[x]} for x in ["light.a", "light.b", "light.group"]]
        self.devices = [{"id": "dev-" + x, "identifiers": [["matter", "deviceid_" + DEV[x]], ["matter", "serial_" + x]]} for x in ["light.a", "light.b"]]
        self.lock = threading.Lock()
        async def registry(): return self.registry, self.devices, []
        self.controller = LightController(self.tmp.name, lambda: copy.deepcopy(self.policy), self.lock, lambda: copy.deepcopy(self.states), registry, self.write, lambda: self.now)
    def tearDown(self): self.tmp.cleanup()
    def permission(self, id): return {"entity_id": id, "read": True, "control": True, "commands": ["turn_on", "turn_off", "brightness", "color_temp", "color"]}
    def state(self, id, members=None):
        attrs = {"supported_color_modes": ["rgb", "color_temp"], "min_color_temp_kelvin": 2200, "max_color_temp_kelvin": 6500}
        if members is not None: attrs["entity_id"] = members
        return {"entity_id": id, "state": "on", "attributes": attrs}
    def write(self, service, payload): self.calls.append((service, payload))
    def plan(self, target="light.a", **request): return asyncio.run(self.controller.plan(target, Command(**(request or {"command": "turn_on"}))))
    def execute(self, response, target=None): return asyncio.run(self.controller.execute(target or response["plan"]["target_entity_id"], response["plan_token"]))
    def deny(self, fn, status=None):
        with self.assertRaises(HTTPException) as caught: fn()
        if status: self.assertEqual(caught.exception.status_code, status)
        self.assertEqual(self.calls, [])

class Plans(Fixture):
    def test_individual_only(self):
        self.assertEqual(self.execute(self.plan())["status"], "dispatched")
        self.assertEqual(self.calls, [("turn_on", {"entity_id": "light.a"})])
    def test_group_sends_only_verified_leaves(self):
        self.execute(self.plan("light.group"))
        self.assertEqual([x[1]["entity_id"] for x in self.calls], ["light.a", "light.b"])
    def test_reuse_denied(self):
        p = self.plan(); self.execute(p); self.calls.clear(); self.deny(lambda: self.execute(p), 409)
    def test_restart_preserves_consumed_nonce(self):
        p = self.plan(); self.execute(p); self.calls.clear()
        from light_control import PlanStore
        self.controller.store = PlanStore(Path(self.tmp.name))
        self.deny(lambda: self.execute(p), 409)
    def test_concurrent_execution_is_single_use(self):
        p = self.plan()
        def run():
            try: return self.execute(p)["status"]
            except HTTPException as error: return error.status_code
        with ThreadPoolExecutor(max_workers=2) as pool: results = list(pool.map(lambda _: run(), range(2)))
        self.assertCountEqual(results, ["dispatched", 409]); self.assertEqual(len(self.calls), 1)
    def test_expired_plan(self):
        p = self.plan(); self.now += 30; self.deny(lambda: self.execute(p), 409)
    def test_expiry_during_verification(self):
        p = self.plan(); original = self.controller.context
        def context(*args):
            result = original(*args); self.now += 30; return result
        self.controller.context = context
        self.deny(lambda: self.execute(p), 409)
    def test_altered_signed_fields(self):
        from light_control import _encode, canonical
        original = self.plan()
        changes = {"target_entity_id": "light.b", "leaf_entity_ids": ["light.b"], "command": "turn_off", "parameters": {"brightness_pct": 2}, "issued_at": 999, "expires_at": 2000, "allowlist_version": 2, "allowlist_hash": "b" * 64, "nonce": "b" * 64, "per_target": []}
        for field, value in changes.items():
            with self.subTest(field=field):
                p = copy.deepcopy(original); p["plan"][field] = value
                p["plan_token"] = _encode(canonical(p["plan"])) + "." + original["plan_token"].split(".")[1]
                self.deny(lambda: self.execute(p, "light.a"), 403)
    def test_wrong_url_target(self): self.deny(lambda: self.execute(self.plan(), "light.b"), 403)
    def test_missing_signing_key(self):
        p = self.plan(); self.controller.store.key_path.unlink(); self.deny(lambda: self.execute(p), 503)
        self.assertFalse(self.controller.store.key_path.exists())
    def test_changed_key_invalidates_old_plan(self):
        p = self.plan(); self.controller.store.key_path.write_bytes(b"z" * 64); self.deny(lambda: self.execute(p), 403)
    def test_key_is_private_and_separate(self):
        p = self.plan(); self.assertEqual(self.controller.store.key_path.stat().st_mode & 0o777, 0o600)
        self.assertNotEqual(self.controller.store.key_path, self.controller.store.nonce_path)
        self.execute(p); self.assertTrue(self.controller.store.nonce_path.exists())
    def test_bad_nonce_storage_blocks_ha(self):
        p = self.plan(); self.controller.store.nonce_path.unlink(); self.controller.store.nonce_path.mkdir(); self.deny(lambda: self.execute(p), 503)
    def test_missing_replay_storage_does_not_reenable_consumed_plan(self):
        p = self.plan(); self.execute(p); self.calls.clear(); self.controller.store.nonce_path.unlink()
        self.deny(lambda: self.execute(p), 503)
        self.assertFalse(self.controller.store.nonce_path.exists())
        self.deny(lambda: self.plan(), 503)
    def test_replaced_empty_replay_storage_is_rejected(self):
        import sqlite3
        from contextlib import closing
        p = self.plan(); self.controller.store.nonce_path.unlink()
        with closing(sqlite3.connect(self.controller.store.nonce_path)) as db: db.execute("CREATE TABLE consumed (nonce TEXT PRIMARY KEY, expires_at INTEGER)"); db.commit()
        self.deny(lambda: self.execute(p), 503)
    def test_opaque_native_group_is_not_an_individual(self):
        self.registry[0]["platform"] = "hue"
        self.deny(lambda: self.plan(), 409)
        self.deny(lambda: self.plan("light.group"), 409)
    def test_individual_without_device_identity_is_rejected(self):
        self.registry[0]["device_id"] = None
        self.deny(lambda: self.plan(), 409)

class MatterIdentity(Fixture):
    """Entity registry unique_id must belong to the linked Matter device and endpoint."""
    def assert_denied(self):
        self.deny(lambda: self.plan(), 409)
        self.deny(lambda: self.plan("light.group"), 409)
    def test_documented_formats_parse(self):
        self.assertEqual(parse_matter_light_unique_id(UID["light.a"]), {"device_id": DEV["light.a"], "endpoint": 1, "key": "MatterLight"})
        bridged = f"{FABRIC}-0000000000000011-3-3-MatterColorTemperatureLightFallback-768-7"
        self.assertEqual(parse_matter_light_unique_id(bridged)["device_id"], f"{FABRIC}-0000000000000011-3")
    def test_valid_identity_allowed(self): self.assertEqual(self.execute(self.plan())["status"], "dispatched")
    def test_bridged_device_allowed(self):
        dev = f"{FABRIC}-0000000000000011-4"
        self.registry[0]["unique_id"] = dev + "-4-MatterLight-6-0"; self.devices[0]["identifiers"] = [["matter", "deviceid_" + dev]]
        self.assertEqual(self.execute(self.plan())["status"], "dispatched")
    def test_bridged_device_endpoint_must_match_entity_endpoint(self):
        dev = f"{FABRIC}-0000000000000011-3"
        self.registry[0]["unique_id"] = dev + "-4-MatterLight-6-0"
        self.devices[0]["identifiers"] = [["matter", "deviceid_" + dev]]
        self.assert_denied()
    def test_child_device_for_same_endpoint_allowed(self):
        self.registry[0]["unique_id"] = DEV["light.a"] + "-2-MatterLight-6-0"; self.devices[0]["identifiers"] = [["matter", "deviceid_" + DEV["light.a"] + "-2"]]
        self.assertEqual(self.execute(self.plan())["status"], "dispatched")
    def test_missing_unique_id(self):
        self.registry[0]["unique_id"] = None; self.assert_denied()
    def test_empty_unique_id(self):
        self.registry[0]["unique_id"] = ""; self.assert_denied()
    def test_malformed_unique_ids(self):
        for bad in ["endpoint-light.a", DEV["light.a"].lower() + "-1-MatterLight-6-0", DEV["light.a"] + "-1-MatterSwitch-6-0",
                    DEV["light.a"] + "-0-MatterLight-6-0", DEV["light.a"] + "-65535-MatterLight-6-0", DEV["light.a"] + "-1-MatterLight-6",
                    DEV["light.a"] + "-1-MatterLight-6-0 ", "12345-" + DEV["light.a"] + "-1-MatterLight-6-0", f"{FABRIC}-0000000000000011-1-MatterLight-6-0"]:
            with self.subTest(bad=bad):
                self.registry[0]["unique_id"] = bad; self.assert_denied()
    def test_unique_id_points_to_other_node(self):
        self.registry[0]["unique_id"] = UID["light.b"]; self.assert_denied()
    def test_device_identifier_of_other_node(self):
        self.devices[0]["identifiers"] = [["matter", "deviceid_" + DEV["light.b"]]]; self.assert_denied()
    def test_other_fabric(self):
        self.devices[0]["identifiers"] = [["matter", "deviceid_" + DEV["light.a"].replace(FABRIC, "FFFFFFFFFFFFFFFF")]]; self.assert_denied()
    def test_child_device_for_other_endpoint(self):
        self.devices[0]["identifiers"] = [["matter", "deviceid_" + DEV["light.a"] + "-2"]]; self.assert_denied()
    def test_bridged_mismatch_with_node_device(self):
        self.registry[0]["unique_id"] = f"{FABRIC}-0000000000000011-4-4-MatterLight-6-0"; self.assert_denied()
    def test_only_serial_identifier(self):
        self.devices[0]["identifiers"] = [["matter", "serial_x"]]; self.assert_denied()
    def test_non_matter_identifier(self):
        self.devices[0]["identifiers"] = [["hue", "deviceid_" + DEV["light.a"]]]; self.assert_denied()
    def test_ambiguous_device_identifiers(self):
        self.devices[0]["identifiers"].append(["matter", "deviceid_" + DEV["light.b"]]); self.assert_denied()
    def test_malformed_identifier_entry(self):
        self.devices[0]["identifiers"].append(["matter"]); self.assert_denied()
    def test_missing_device_entry(self):
        self.devices.pop(0); self.assert_denied()
    def test_entity_linked_to_wrong_device_entry(self):
        self.registry[0]["device_id"] = "dev-light.b"; self.assert_denied()
    def test_duplicate_unique_id_in_registry(self):
        self.registry[1]["unique_id"] = UID["light.a"]; self.devices[1]["identifiers"] = [["matter", "deviceid_" + DEV["light.a"]]]
        self.deny(lambda: self.plan(), 409); self.deny(lambda: self.plan("light.b"), 409)
    # Duplicate or conflicting registry entries: denied, never first/last wins.
    def test_duplicate_entity_bad_first(self):
        self.registry.insert(0, dict(self.registry[0], unique_id="legacy-1")); self.deny(lambda: self.plan(), 409)
    def test_duplicate_entity_bad_last(self):
        self.registry.append(dict(self.registry[0], unique_id="legacy-1")); self.deny(lambda: self.plan(), 409)
    def test_duplicate_entity_other_device_first(self):
        self.registry.insert(0, dict(self.registry[0], device_id="dev-light.b")); self.deny(lambda: self.plan(), 409)
    def test_duplicate_entity_identical(self):
        self.registry.append(dict(self.registry[0])); self.deny(lambda: self.plan(), 409)
    def test_duplicate_device_bad_first(self):
        self.devices.insert(0, {"id": "dev-light.a", "identifiers": [["matter", "deviceid_" + DEV["light.b"]]]}); self.deny(lambda: self.plan(), 409)
    def test_duplicate_device_bad_last(self):
        self.devices.append({"id": "dev-light.a", "identifiers": [["matter", "deviceid_" + DEV["light.b"]]]}); self.deny(lambda: self.plan(), 409)
    def test_duplicate_device_identical(self):
        self.devices.append(copy.deepcopy(self.devices[0])); self.deny(lambda: self.plan(), 409)
    def test_unique_id_hidden_in_duplicated_other_entity(self):
        self.registry += [dict(self.registry[1], unique_id=UID["light.a"]), dict(self.registry[1], unique_id=UID["light.a"])]
        self.deny(lambda: self.plan(), 409)
    def test_duplicate_group_member_denies_group(self):
        self.registry.append(dict(self.registry[1])); self.deny(lambda: self.plan("light.group"), 409)
    def test_duplicate_appears_before_execute(self):
        p = self.plan(); self.registry.append(dict(self.registry[0])); self.deny(lambda: self.execute(p), 409)
    # Non-string or missing registry keys never identify an entity or device.
    def test_entity_id_list_or_dict_key_cannot_identify(self):
        for bad in (["light.a"], {"light.a": 1}, None, ""):
            with self.subTest(repr(bad)):
                self.tearDown(); self.setUp(); self.registry[0]["entity_id"] = bad; self.deny(lambda: self.plan(), 409)
    def test_device_id_list_or_dict_key_cannot_identify(self):
        for bad in (["dev-light.a"], {"dev-light.a": 1}, None, ""):
            with self.subTest(repr(bad)):
                self.tearDown(); self.setUp(); self.devices[0]["id"] = bad; self.deny(lambda: self.plan(), 409)
    def test_malformed_registry_denied(self):
        for registry, devices in ((None, []), ("abc", []), ([], None), ({"light.a": {}}, {"dev-light.a": {}})):
            with self.subTest(repr(registry)):
                async def broken(r=registry, d=devices): return r, d, []
                self.controller.read_registry = broken; self.deny(lambda: self.plan())
    # A valid entity/device next to malformed registry items: the registry is ambiguous, deny.
    def test_mixed_registry_with_malformed_items_denied(self):
        cases = {"string_in_entities": (["junk"], []), "entity_without_id": ([{"platform": "matter"}], []),
                 "bad_device_items": ([], [{"identifiers": []}, 5]), "both_registries": (["x"], [None])}
        for name, (extra_entities, extra_devices) in cases.items():
            with self.subTest(name):
                self.tearDown(); self.setUp(); self.registry += extra_entities; self.devices += extra_devices
                self.deny(lambda: self.plan(), 409)
    def test_malformed_item_appears_before_execute(self):
        p = self.plan(); self.devices.append({"id": None}); self.deny(lambda: self.execute(p), 409)
    def test_identity_reverified_on_execute(self):
        p = self.plan(); self.devices[0]["identifiers"] = [["matter", "deviceid_" + DEV["light.b"]]]
        self.deny(lambda: self.execute(p), 409)
    def test_timeout_consumes_plan_and_stops_group(self):
        p = self.plan("light.group")
        def timeout(service, payload): self.calls.append((service, payload)); raise TimeoutError("never expose this internal error")
        self.controller.write = timeout
        self.assertEqual(self.execute(p)["status"], "uncertain"); self.assertEqual(len(self.calls), 1)
        self.calls.clear(); self.deny(lambda: self.execute(p), 409)
    def test_changed_policy(self):
        p = self.plan(); self.policy["version"] = 2; self.deny(lambda: self.execute(p), 409)
    def test_changed_hash(self):
        p = self.plan(); self.policy["hash"] = "b" * 64; self.deny(lambda: self.execute(p), 409)
    def test_changed_membership(self):
        p = self.plan("light.group"); self.states[2]["attributes"]["entity_id"] = ["light.a"]; self.deny(lambda: self.execute(p), 409)
    def test_member_becomes_group_before_execution(self):
        p = self.plan("light.group"); self.states[1]["attributes"]["entity_id"] = ["light.a"]; self.deny(lambda: self.execute(p), 409)
    def test_member_becomes_unavailable(self):
        p = self.plan("light.group"); self.states[1]["state"] = "unavailable"; self.deny(lambda: self.execute(p), 409)
    def test_read_revoked_before_execution(self):
        p = self.plan(); self.policy["entities"][0]["read"] = False; self.deny(lambda: self.execute(p), 403)
    def test_command_revoked_before_execution(self):
        p = self.plan(); self.policy["entities"][0]["commands"] = ["turn_off"]; self.deny(lambda: self.execute(p), 403)
    def test_unapproved_group_member(self):
        self.policy["entities"] = self.policy["entities"][:1] + self.policy["entities"][2:]; self.deny(lambda: self.plan("light.group"), 403)
    def test_read_only_member(self):
        self.policy["entities"][1]["control"] = False; self.deny(lambda: self.plan("light.group"), 403)
    def test_nested_group(self):
        self.states[1]["attributes"]["entity_id"] = ["light.a"]; self.deny(lambda: self.plan("light.group"), 409)
    def test_missing_members_for_registered_group(self):
        del self.states[2]["attributes"]["entity_id"]; self.deny(lambda: self.plan("light.group"), 409)
    def test_group_self_reference(self):
        self.states[2]["attributes"]["entity_id"] = ["light.group"]; self.deny(lambda: self.plan("light.group"), 409)
    def test_deduplicates_group_members(self):
        self.states[2]["attributes"]["entity_id"] = ["light.b", "light.a", "light.a"]
        self.assertEqual(self.plan("light.group")["plan"]["leaf_entity_ids"], ["light.a", "light.b"])
    def test_non_light_member(self):
        self.states[2]["attributes"]["entity_id"] = ["switch.a"]; self.deny(lambda: self.plan("light.group"), 409)
    def test_brightness_zero_needs_off_permission(self):
        self.policy["entities"][0]["commands"].remove("turn_off"); self.deny(lambda: self.plan(command="brightness", brightness_pct=0), 403)
    def test_brightness_zero_is_explicit_off(self):
        self.execute(self.plan(command="brightness", brightness_pct=0)); self.assertEqual(self.calls, [("turn_off", {"entity_id": "light.a"})])
    def test_parameter_command_requires_on_permission(self):
        self.policy["entities"][0]["commands"].remove("turn_on"); self.deny(lambda: self.plan(command="color_temp", color_temp_kelvin=2700), 403)
    def test_unknown_capability_does_not_dim(self):
        self.states[0]["attributes"]["supported_color_modes"] = ["future_mode"]; self.deny(lambda: self.plan(command="brightness", brightness_pct=50), 422)
    def test_mixed_group_rejects_brightness(self):
        self.states[1]["attributes"]["supported_color_modes"] = ["onoff"]; self.deny(lambda: self.plan("light.group", command="brightness", brightness_pct=50), 422)
    def test_kelvin_intersection(self):
        self.states[1]["attributes"]["min_color_temp_kelvin"] = 3000
        self.deny(lambda: self.plan("light.group", command="color_temp", color_temp_kelvin=2700), 422)
    def test_invalid_kelvin_attributes(self):
        for low, high in [(None, 6500), (6500, 2200), (True, 6500), (float("inf"), 6500)]:
            with self.subTest(low=low):
                self.states[0]["attributes"].update(min_color_temp_kelvin=low, max_color_temp_kelvin=high)
                self.deny(lambda: self.plan(command="color_temp", color_temp_kelvin=2700), 422)
    def test_capabilities_reverified_on_execute(self):
        p = self.plan(command="brightness", brightness_pct=50); self.states[0]["attributes"]["supported_color_modes"] = ["onoff"]; self.deny(lambda: self.execute(p), 422)
    def test_color_conversion_bound_per_target(self):
        self.states[1]["attributes"]["supported_color_modes"] = ["hs"]
        p = self.plan("light.group", command="color", rgb_color=[255, 0, 0]); self.execute(p)
        self.assertEqual(self.calls[0][1]["rgb_color"], [255, 0, 0]); self.assertEqual(self.calls[1][1]["hs_color"], [0, 100])
    def test_all_color_formats(self):
        formats = {"hs": [360,100], "xy": [.3,.4], "rgb": [1,2,3], "rgbw": [1,2,3,4], "rgbww": [1,2,3,4,5]}
        for mode, value in formats.items():
            with self.subTest(mode=mode):
                self.states[0]["attributes"]["supported_color_modes"] = [mode]
                self.execute(self.plan(command="color", **{mode+"_color": value}))
                self.assertEqual(self.calls[-1][1][mode+"_color"], value)
    def test_bad_inputs(self):
        from pydantic import ValidationError
        values = [dict(command="toggle"), dict(command="turn_on", brightness_pct=3), dict(command="brightness", brightness_pct=True), dict(command="brightness", brightness_pct=101), dict(command="color_temp", color_temp_kelvin=None), dict(command="color", rgb_color=[1,2]), dict(command="color", rgb_color=[1,2,256]), dict(command="color", rgb_color=[1,2,3], hs_color=[0,100]), dict(command="color", xy_color=[float("nan"), .2]), dict(command="turn_on", service="evil")]
        for value in values:
            with self.subTest(value=value):
                with self.assertRaises((HTTPException, ValidationError)): self.plan(**value)
        self.assertEqual(self.calls, [])

class Endpoints(Fixture):
    def setUp(self):
        super().setUp()
        self.app = FastAPI()
        def api(key):
            if key != "test-api": raise HTTPException(401, "Unauthorized")
        def admin(key):
            if key != "test-admin": raise HTTPException(403, "Admin authorization required")
        async def registry(): return self.registry, self.devices, []
        install_light_control(self.app, api, admin, lambda: self.policy, self.lock, lambda: self.states, registry, Path(self.tmp.name), self.write)
        self.client = TestClient(self.app)
    def test_api_and_admin_required_for_both_endpoints(self):
        for route, body in [("command-plan", {"command":"turn_on"}), ("commands", {"plan_token":"invalid-token"})]:
            for headers, status in [({},401), ({"X-API-Key":"test-api"},403), ({"X-API-Key":"test-api","X-Admin-Key":"wrong"},403)]:
                with self.subTest(route=route, status=status): self.assertEqual(self.client.post("/api/lights/light.a/"+route,json=body,headers=headers).status_code,status)
        self.assertEqual(self.calls, [])
    def test_invalid_entity_and_payload(self):
        headers={"X-API-Key":"test-api","X-Admin-Key":"test-admin"}
        for id, body in [("switch.a", {"command":"turn_on"}), ("light.a", {"command":"brightness","brightness_pct":"50"}), ("light.a", {"command":"turn_on","area_id":"all"})]:
            with self.subTest(id=id,body=body): self.assertEqual(self.client.post("/api/lights/"+id+"/command-plan",json=body,headers=headers).status_code,422)
        self.assertEqual(self.calls, [])
    def test_endpoint_single_use(self):
        headers={"X-API-Key":"test-api","X-Admin-Key":"test-admin"}
        p=self.client.post("/api/lights/light.a/command-plan",json={"command":"turn_on"},headers=headers)
        self.assertEqual(p.status_code,200)
        body={"plan_token":p.json()["plan_token"]}
        self.assertEqual(self.client.post("/api/lights/light.a/commands",json=body,headers=headers).status_code,200)
        self.assertEqual(self.client.post("/api/lights/light.a/commands",json=body,headers=headers).status_code,409)
        self.assertEqual(len(self.calls),1)

class Regression(unittest.TestCase):
    def test_existing_function_bodies_unchanged(self):
        original=ast.parse((ROOT/"original_bridge.py").read_text()); updated=ast.parse((ROOT/"ha_lovable_bridge/bridge.py").read_text())
        def funcs(tree): return {x.name:ast.dump(x,include_attributes=False) for x in tree.body if isinstance(x,(ast.FunctionDef,ast.AsyncFunctionDef))}
        self.assertEqual(funcs(original),funcs(updated))
    def test_all_existing_endpoints_still_require_api_key(self):
        real_open=open
        def safe_open(file,*args,**kwargs):
            if str(file)=="/data/options.json": return io.StringIO(json.dumps({"api_key":"test-api","admin_key":"test-admin"}))
            return real_open(file,*args,**kwargs)
        with patch("builtins.open",safe_open):
            spec=importlib.util.spec_from_file_location("bridge_under_test",ROOT/"ha_lovable_bridge/bridge.py")
            module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        with TestClient(module.app) as client:
            for path in ["/api/temperature","/api/sensors","/api/entities","/api/security","/api/inventory/entities","/api/allowlist","/api/energy/history","/api/energy/consumption"]:
                with self.subTest(path=path): self.assertEqual(client.get(path).status_code,401)
    def test_existing_allowlist_roundtrip_and_new_commands_require_explicit_grant(self):
        real_open=open
        def safe_open(file,*args,**kwargs):
            if str(file)=="/data/options.json": return io.StringIO(json.dumps({"api_key":"test-api","admin_key":"test-admin"}))
            return real_open(file,*args,**kwargs)
        with patch("builtins.open",safe_open):
            spec=importlib.util.spec_from_file_location("bridge_roundtrip",ROOT/"ha_lovable_bridge/bridge.py")
            module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            module.ALLOWLIST_FILE=Path(tmp)/"allowlist.json"
            entities=[{"entity_id":"light.a","read":True,"control":True,"commands":["turn_on"]}]
            digest=hashlib.sha256(module._canonical_entities(entities)).hexdigest()
            with TestClient(module.app) as client:
                headers={"X-API-Key":"test-api","X-Admin-Key":"test-admin"}
                res=client.put("/api/allowlist",headers=headers,json={"version":1,"hash":digest,"entities":entities})
                self.assertEqual(res.status_code,200)
                self.assertEqual(client.get("/api/allowlist",headers=headers).json()["entities"],entities)
                self.assertEqual(client.put("/api/allowlist",headers=headers,json={"version":1,"hash":digest,"entities":entities}).status_code,409)

if __name__ == "__main__": unittest.main(verbosity=2)
