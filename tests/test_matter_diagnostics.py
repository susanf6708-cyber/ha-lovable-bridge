import asyncio, copy, logging, os, sqlite3, sys, tempfile, threading, unittest
from pathlib import Path
from unittest.mock import patch
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ha_lovable_bridge"))
from light_control import matter_identity_verified, registry_well_formed, unique_registry_index
from matter_diagnostics import install_matter_diagnostics, matter_diagnosis, parse_matter_unique_id

DEV = "1A2B3C4D5E6F7081-0000000000000011-MatterNodeDevice"
UID = DEV + "-1-MatterLight-6-0"
KEY = "test-key"

def base():
    reg = [{"entity_id": "light.a", "platform": "matter", "device_id": "d1", "unique_id": UID},
           {"entity_id": "light.secret", "platform": "matter", "device_id": "d2", "unique_id": "X"}]
    dev = [{"id": "d1", "identifiers": [["matter", "deviceid_" + DEV], ["matter", "serial_1"]], "via_device_id": None}]
    return reg, dev

def variants():
    yield "ok", *base()
    r, d = base(); r[0]["unique_id"] = None; yield "missing_uid", r, d
    r, d = base(); del r[0]["unique_id"]; yield "absent_uid", r, d
    r, d = base(); r[0]["unique_id"] = "legacy-123"; yield "bad_format", r, d
    r, d = base(); r[0]["platform"] = "hue"; yield "not_matter", r, d
    r, d = base(); r[0]["device_id"] = None; yield "no_device_id", r, d
    r, d = base(); r[0]["device_id"] = "missing"; yield "device_missing", r, d
    r, d = base(); d[0]["identifiers"] = None; yield "no_identifiers", r, d
    r, d = base(); d[0]["identifiers"] = [["matter"]]; yield "malformed_identifier", r, d
    r, d = base(); d[0]["identifiers"].append(["matter", "deviceid_OTHER"]); yield "two_matter_ids", r, d
    r, d = base(); d[0]["identifiers"] = [["matter", "deviceid_" + DEV.replace("11", "99")]]; yield "wrong_device", r, d
    r, d = base(); d[0]["identifiers"] = [["matter", "deviceid_" + DEV + "-2"]]; yield "wrong_endpoint", r, d
    r, d = base(); d[0]["identifiers"] = [["matter", "deviceid_" + DEV + "-1"]]; yield "child_endpoint_ok", r, d
    bridged = DEV.replace("-MatterNodeDevice", "-3")
    r, d = base(); r[0]["unique_id"] = bridged + "-3-MatterLight-6-0"; d[0]["identifiers"] = [["matter", "deviceid_" + bridged]]; yield "bridged_endpoint_ok", r, d
    r, d = base(); r[0]["unique_id"] = bridged + "-4-MatterLight-6-0"; d[0]["identifiers"] = [["matter", "deviceid_" + bridged]]; yield "bridged_endpoint_mismatch", r, d
    r, d = base(); r.append(dict(r[0], entity_id="light.dup")); yield "duplicate_uid", r, d
    r, d = base(); r = r[1:]; yield "no_entry", r, d
    # Duplicate or conflicting registry entries: always denied, never first/last wins.
    r, d = base(); r.insert(0, dict(r[0], unique_id="legacy-1")); yield "dup_entity_bad_first", r, d
    r, d = base(); r.append(dict(r[0], unique_id="legacy-1")); yield "dup_entity_bad_last", r, d
    r, d = base(); r.insert(0, dict(r[0], device_id="d9")); d.append({"id": "d9", "identifiers": [["matter", "deviceid_X"]]}); yield "dup_entity_other_device", r, d
    r, d = base(); r.append(dict(r[0])); yield "dup_entity_identical", r, d
    r, d = base(); d.insert(0, {"id": "d1", "identifiers": [["matter", "deviceid_OTHER"]]}); yield "dup_device_bad_first", r, d
    r, d = base(); d.append({"id": "d1", "identifiers": [["matter", "deviceid_OTHER"]]}); yield "dup_device_bad_last", r, d
    r, d = base(); d.append(copy.deepcopy(d[0])); yield "dup_device_identical", r, d
    r, d = base(); r += [dict(r[0], entity_id="light.b"), dict(r[0], entity_id="light.b")]; yield "uid_hidden_in_duplicated_other", r, d
    # A valid entity/device next to malformed registry items: always denied.
    r, d = base(); r.append("junk"); yield "mixed_string_in_entities", r, d
    r, d = base(); r.append({"platform": "matter", "unique_id": "Y"}); yield "mixed_entity_without_id", r, d
    r, d = base(); d += [{"identifiers": []}, 5]; yield "mixed_bad_device_items", r, d
    r, d = base(); r.append("x"); d.append(None); yield "mixed_both_registries", r, d

class Diagnosis(unittest.TestCase):
    def test_same_rule_as_control_path(self):
        expected = {"ok": True, "child_endpoint_ok": True, "bridged_endpoint_ok": True}
        for name, reg, dev in variants():
            with self.subTest(name):
                out = matter_diagnosis("light.a", reg, dev)
                # Exactly the control path's lookup (LightController.context).
                all_entries = [e for e in reg if isinstance(e, dict)]
                entries, _ = unique_registry_index(all_entries, "entity_id")
                devices, _ = unique_registry_index(dev, "id")
                entry = entries.get("light.a")
                well_formed = registry_well_formed(reg, "entity_id") and registry_well_formed(dev, "id")
                official = bool(well_formed and entry and matter_identity_verified(entry, devices.get(entry.get("device_id"), {}), all_entries))
                self.assertEqual(out["verified"], official)
                self.assertEqual(out["verified"], expected.get(name, False))
                if not out["verified"]:
                    self.assertFalse(all(out["checks"].values()))
    def test_fields(self):
        out = matter_diagnosis("light.a", *base())
        self.assertEqual(out["unique_id"], UID); self.assertEqual(out["device_id"], "d1")
        self.assertEqual(out["parsed"], {"matter_device_id": DEV, "endpoint": 1, "key": "MatterLight", "fabric_id": "1A2B3C4D5E6F7081",
                                         "node_id": "0000000000000011", "node_id_decimal": 17, "device_suffix": "MatterNodeDevice"})
        self.assertEqual(out["scope"], "light_control_rule"); self.assertEqual(out["connection"]["type"], "direct")
        self.assertIsNone(out["via_device_id"]); self.assertEqual(out["platform"], "matter")
    def test_duplicate_checks_reported(self):
        for name, reg, dev in variants():
            out = matter_diagnosis("light.a", reg, dev)
            if name.startswith("dup_entity"):
                with self.subTest(name): self.assertFalse(out["checks"]["registry_entry_unique"]); self.assertIsNone(out["unique_id"])
            if name.startswith("dup_device"):
                with self.subTest(name): self.assertFalse(out["checks"]["device_entry_unique"]); self.assertFalse(out["device_found"])
        out = matter_diagnosis("light.a", *base())
        self.assertTrue(out["checks"]["registry_entry_unique"] and out["checks"]["device_entry_unique"])
    def test_malformed_items_reported(self):
        for name, reg, dev in variants():
            out = matter_diagnosis("light.a", reg, dev)
            if name in ("mixed_string_in_entities", "mixed_entity_without_id", "mixed_both_registries"):
                with self.subTest(name): self.assertFalse(out["checks"]["entity_registry_well_formed"]); self.assertFalse(out["verified"])
            if name in ("mixed_bad_device_items", "mixed_both_registries"):
                with self.subTest(name): self.assertFalse(out["checks"]["device_registry_well_formed"]); self.assertFalse(out["verified"])
        out = matter_diagnosis("light.a", *base())
        self.assertTrue(out["checks"]["entity_registry_well_formed"] and out["checks"]["device_registry_well_formed"])
    def test_endpoint_not_guessed(self):
        r, d = base(); r[0]["unique_id"] = "legacy-123"
        self.assertIsNone(matter_diagnosis("light.a", r, d)["parsed"])
    def test_bridged_endpoint_check(self):
        for name, reg, dev in variants():
            if name not in ("ok", "bridged_endpoint_ok", "bridged_endpoint_mismatch"):
                continue
            with self.subTest(name):
                out = matter_diagnosis("light.a", reg, dev)
                self.assertEqual(out["checks"]["bridged_endpoint_matches"], name != "bridged_endpoint_mismatch")
                self.assertEqual(out["verified"], name != "bridged_endpoint_mismatch")
        for bad in (None, "", "legacy-123", DEV + "-65535-MatterLight-6-0"):
            r, d = base(); r[0]["unique_id"] = bad
            with self.subTest(bad=bad):
                out = matter_diagnosis("light.a", r, d)
                self.assertFalse(out["checks"]["bridged_endpoint_matches"])
                self.assertFalse(out["verified"])

class Endpoint(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.data = Path(self.tmp.name)
        self.policy = {"version": 55, "entities": [
            {"entity_id": "light.a", "read": True, "control": False, "commands": []},
            {"entity_id": "light.secret", "read": False, "control": False, "commands": []}]}
        self.registry_calls = 0
        async def registry():
            self.registry_calls += 1; r, d = base(); return r, d, []
        def check(k):
            if k != KEY: raise HTTPException(status_code=401, detail="Invalid API key")
        app = FastAPI(); install_matter_diagnostics(app, check, lambda: copy.deepcopy(self.policy), threading.Lock(), registry)
        self.client = TestClient(app)
    def tearDown(self): self.tmp.cleanup()
    def get(self, eid="light.a", key=KEY): return self.client.get(f"/api/diagnostics/matter/{eid}", headers={"X-API-Key": key} if key else {})
    def test_requires_api_key(self):
        self.assertEqual(self.get(key=None).status_code, 401); self.assertEqual(self.get(key="wrong").status_code, 401)
        self.assertEqual(self.registry_calls, 0)
    def test_requires_read_and_light(self):
        for eid in ["light.secret", "light.unknown", "sensor.x", "switch.a"]:
            with self.subTest(eid):
                r = self.get(eid); self.assertEqual(r.status_code, 404); self.assertNotIn("unique_id", r.text)
        self.assertEqual(self.registry_calls, 0)
    def test_read_only_and_no_data_files(self):
        before = sorted(os.listdir(self.data))
        blocked = AssertionError("diagnostics must not write")
        real_open = os.open
        def guarded_open(path, flags, *a, **k):
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT): raise blocked
            return real_open(path, flags, *a, **k)
        with patch("os.open", guarded_open), patch("sqlite3.connect", side_effect=blocked), \
             patch.object(Path, "mkdir", side_effect=blocked), patch.object(Path, "write_bytes", side_effect=blocked), \
             patch.object(Path, "write_text", side_effect=blocked):
            r = self.get()
        self.assertEqual(r.status_code, 200); self.assertTrue(r.json()["verified"])
        self.assertEqual(sorted(os.listdir(self.data)), before)
    def test_no_write_methods_or_light_routes(self):
        routes = {(m, r.path) for r in self.client.app.routes for m in getattr(r, "methods", [])}
        self.assertEqual({p for m, p in routes if p.startswith("/api/")}, {"/api/diagnostics/matter/{entity_id}"})
        self.assertTrue(all(m in ("GET", "HEAD") for m, p in routes if p.startswith("/api/")))
        self.assertEqual(self.client.post("/api/diagnostics/matter/light.a", headers={"X-API-Key": KEY}).status_code, 405)
    def test_identity_not_logged(self):
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("probe").debug("start"); self.get()
        self.assertFalse(any(UID in line or DEV in line for line in logs.output))
    def test_non_string_keys_never_verify(self):
        for bad in (["light.a"], {"light.a": 1}, None, ""):
            r, d = base(); r[0]["entity_id"] = bad
            with self.subTest(entity=repr(bad)): self.assertFalse(matter_diagnosis("light.a", r, d)["verified"])
            r, d = base(); d[0]["id"] = bad
            with self.subTest(device=repr(bad)): self.assertFalse(matter_diagnosis("light.a", r, d)["verified"])
    def test_malformed_or_missing_registry_is_generic_or_unverified(self):
        cases = [((None, None, None), 200), (([], [], []), 200), (("abc", "def", []), 200),
                 (({"light.a": {}}, {"d1": {}}, []), 200), ((1,), 502), (None, 502),
                 (([{"entity_id": "light.a", "platform": "matter", "device_id": "d1", "unique_id": UID}], [{"id": "d1", "identifiers": "x"}], []), 200)]
        for value, status in cases:
            async def reg(v=value): return v
            app = FastAPI(); install_matter_diagnostics(app, lambda k: None, lambda: self.policy, threading.Lock(), reg)
            r = TestClient(app, raise_server_exceptions=False).get("/api/diagnostics/matter/light.a")
            with self.subTest(repr(value)[:40]):
                self.assertEqual(r.status_code, status)
                if status == 200: self.assertFalse(r.json()["verified"])
                else: self.assertEqual(r.json(), {"detail": "Home Assistant registry unavailable"})
    def test_unexpected_error_in_diagnosis_is_generic(self):
        r, d = base()
        async def reg(): return r, d, []
        app = FastAPI(); install_matter_diagnostics(app, lambda k: None, lambda: self.policy, threading.Lock(), reg)
        with patch("matter_diagnostics.matter_diagnosis", side_effect=TypeError("unhashable " + UID)):
            resp = TestClient(app, raise_server_exceptions=False).get("/api/diagnostics/matter/light.a")
        self.assertEqual(resp.status_code, 502); self.assertEqual(resp.json(), {"detail": "Home Assistant registry unavailable"})
    def test_registry_failure_is_generic(self):
        async def broken(): raise RuntimeError("token=secret")
        app = FastAPI(); install_matter_diagnostics(app, lambda k: None, lambda: self.policy, threading.Lock(), broken)
        r = TestClient(app).get("/api/diagnostics/matter/light.a")
        self.assertEqual(r.status_code, 502); self.assertNotIn("secret", r.text)

BRIDGED = DEV.replace("-MatterNodeDevice", "-3")

def general(entity_id="switch.a", key="MatterPlug"):
    """The light variants as a non-light Matter entity."""
    for name, reg, dev in variants():
        for e in reg:
            if isinstance(e, dict):
                if e.get("entity_id") == "light.a": e["entity_id"] = entity_id
                if isinstance(e.get("unique_id"), str): e["unique_id"] = e["unique_id"].replace("MatterLight", key)
        yield name, reg, dev

def bridged_plug():
    reg = [{"entity_id": "switch.a", "platform": "matter", "device_id": "d1", "unique_id": BRIDGED + "-3-MatterPlug-6-0"},
           {"entity_id": "sensor.a_power", "platform": "matter", "device_id": "d1", "unique_id": BRIDGED + "-3-ElectricalPowerMeasurementWatt-144-8"},
           {"entity_id": "sensor.other", "platform": "matter", "device_id": "d0", "unique_id": DEV + "-0-ThreadChannel-53-0"}]
    dev = [{"id": "d1", "identifiers": [["matter", "deviceid_" + BRIDGED]], "via_device_id": "d0"},
           {"id": "d0", "identifiers": [["matter", "deviceid_" + DEV]], "via_device_id": None, "name": "Bridge", "manufacturer": "M", "model": "B"}]
    return reg, dev

class GeneralDiagnosis(unittest.TestCase):
    def test_same_outcomes_for_switch_and_sensor(self):
        expected = {"ok", "child_endpoint_ok", "bridged_endpoint_ok"}
        for eid, key in (("switch.a", "MatterPlug"), ("sensor.a", "TemperatureSensor")):
            for name, reg, dev in general(eid, key):
                with self.subTest(eid=eid, name=name):
                    out = matter_diagnosis(eid, reg, dev)
                    self.assertEqual(out["verified"], name in expected)
                    self.assertEqual(out["scope"], "identity_only")
                    if not out["verified"]:
                        self.assertFalse(all(out["checks"].values())); self.assertEqual(out["connection"]["type"], "unknown")
    def test_direct_device(self):
        r, d = base(); r[0].update(entity_id="sensor.a", unique_id=DEV + "-0-ThreadChannel-53-0"); r.append(dict(r[0], entity_id="switch.a", unique_id=DEV + "-1-MatterPlug-6-0"))
        out = matter_diagnosis("sensor.a", r, d)
        self.assertTrue(out["verified"]); self.assertEqual(out["connection"], {"type": "direct", "reason": None, "parent_device": None})
        self.assertEqual(out["parsed"], {"matter_device_id": DEV, "endpoint": 0, "key": "ThreadChannel", "fabric_id": "1A2B3C4D5E6F7081",
                                         "node_id": "0000000000000011", "node_id_decimal": 17, "device_suffix": "MatterNodeDevice"})
        self.assertEqual(out["linked_entities"], ["sensor.a", "switch.a"])
    def test_bridged_device_and_parent(self):
        out = matter_diagnosis("switch.a", *bridged_plug())
        self.assertTrue(out["verified"]); self.assertEqual(out["connection"]["type"], "bridged")
        self.assertEqual(out["connection"]["parent_device"], {"device_id": "d0", "name": "Bridge", "manufacturer": "M", "model": "B",
                                                              "identifiers": [["matter", "deviceid_" + DEV]]})
        self.assertEqual(out["linked_entities"], ["sensor.a_power", "switch.a"]); self.assertEqual(out["via_device_id"], "d0")
    def test_endpoint_mismatch_never_verified(self):
        for eid, uid in (("switch.a", BRIDGED + "-4-MatterPlug-6-0"), ("switch.a", BRIDGED + "-0-MatterPlug-6-0"),
                         ("switch.a", DEV + "-65535-MatterPlug-6-0"), ("switch.a", DEV.replace("-MatterNodeDevice", "-65535") + "-65535-MatterPlug-6-0")):
            r, d = bridged_plug(); r[0]["unique_id"] = uid
            with self.subTest(uid):
                out = matter_diagnosis(eid, r, d)
                self.assertFalse(out["verified"]); self.assertFalse(out["checks"]["bridged_endpoint_matches"])
                self.assertIsNone(out["parsed"]); self.assertEqual(out["connection"]["type"], "unknown")
                self.assertIsNone(parse_matter_unique_id(uid))
    def test_connection_unknown_unless_established(self):
        def cases():
            r, d = bridged_plug(); d[0]["via_device_id"] = None; yield "bridged_identity_without_parent_device", r, d
            r, d = bridged_plug(); del d[0]["via_device_id"]; yield "via_device_id_not_reported", r, d
            r, d = bridged_plug(); d[0]["via_device_id"] = "gone"; yield "parent_device_not_resolved", r, d
            r, d = bridged_plug(); d[0]["via_device_id"] = ["d0"]; yield "parent_device_not_resolved", r, d
            r, d = bridged_plug(); d[1]["identifiers"] = [["matter", "deviceid_" + DEV.replace("11", "99")]]; yield "parent_is_not_the_matter_node", r, d
            r, d = bridged_plug(); d[1]["identifiers"] = [["hue", "x"]]; yield "parent_is_not_the_matter_node", r, d
            r, d = bridged_plug(); d[1]["identifiers"].append(["matter", "deviceid_OTHER"]); yield "parent_is_not_the_matter_node", r, d
            r, d = bridged_plug(); d[1]["identifiers"] = None; yield "parent_is_not_the_matter_node", r, d
            r, d = bridged_plug(); r[0]["unique_id"] = DEV + "-1-MatterPlug-6-0"; d[0]["identifiers"] = [["matter", "deviceid_" + DEV + "-1"]]; yield "node_identity_with_parent_device", r, d
        for reason, r, d in cases():
            with self.subTest(reason):
                out = matter_diagnosis("switch.a", r, d)
                self.assertEqual(out["connection"], {"type": "unknown", "reason": reason, "parent_device": None})
        # A duplicated parent device makes the whole lookup ambiguous.
        r, d = bridged_plug(); d.append(copy.deepcopy(d[1]))
        out = matter_diagnosis("switch.a", r, d)
        self.assertEqual(out["connection"]["reason"], "parent_device_not_resolved")
    def test_light_rule_not_widened(self):
        # Keys and endpoints accepted for other domains never pass for a light.
        for uid in (DEV + "-1-MatterPlug-6-0", DEV + "-0-MatterLight-6-0", DEV + "-1-TemperatureSensor-1026-0"):
            r, d = base(); r[0]["unique_id"] = uid
            with self.subTest(uid):
                out = matter_diagnosis("light.a", r, d)
                self.assertFalse(out["verified"]); self.assertFalse(matter_identity_verified(r[0], d[0], r))
                self.assertEqual(out["scope"], "light_control_rule")
    def test_non_matter_identity_not_returned(self):
        r, d = base(); r[0].update(entity_id="lock.a", platform="verisure", unique_id="SERIAL-1"); d[0]["identifiers"] = [["verisure", "SERIAL-1"]]
        out = matter_diagnosis("lock.a", r, d)
        self.assertFalse(out["verified"]); self.assertNotIn("SERIAL-1", repr(out)); self.assertEqual(out["linked_entities"], [])

class GeneralEndpoint(unittest.TestCase):
    def setUp(self):
        self.policy = {"version": 55, "entities": [
            {"entity_id": "switch.a", "read": True, "control": False, "commands": []},
            {"entity_id": "sensor.a_power", "read": False, "control": True, "commands": ["turn_on"]}]}
        self.registry_calls = 0
        async def registry():
            self.registry_calls += 1; r, d = bridged_plug(); return r, d, []
        def check(k):
            if k != KEY: raise HTTPException(status_code=401, detail="Invalid API key")
        app = FastAPI(); install_matter_diagnostics(app, check, lambda: copy.deepcopy(self.policy), threading.Lock(), registry)
        self.client = TestClient(app)
    def get(self, eid, key=KEY): return self.client.get(f"/api/diagnostics/matter/{eid}", headers={"X-API-Key": key} if key else {})
    def test_switch_with_read(self):
        r = self.get("switch.a"); self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["verified"]); self.assertEqual(r.json()["connection"]["type"], "bridged")
    def test_requires_key_and_read(self):
        self.assertEqual(self.get("switch.a", key=None).status_code, 401)
        for eid in ["sensor.a_power", "sensor.other", "switch.unknown", "Switch.A", "switch", "switch.a.b", "switch.a%20"]:
            with self.subTest(eid):
                r = self.get(eid); self.assertEqual(r.status_code, 404); self.assertNotIn("unique_id", r.text)
        self.assertEqual(self.registry_calls, 0)
    def test_identity_not_logged(self):
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("probe").debug("start"); self.get("switch.a")
        self.assertFalse(any(BRIDGED in line or DEV in line for line in logs.output))

if __name__ == "__main__": unittest.main()
