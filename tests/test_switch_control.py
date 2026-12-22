import asyncio
import copy
import tempfile
import threading
import unittest
import sys
from pathlib import Path
from fastapi import HTTPException
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ha_lovable_bridge"))
from light_control import PlanStore
from switch_control import MatterSwitchController, SwitchCommand

FABRIC = "1A2B3C4D5E6F7081"
DEVICE = f"{FABRIC}-0000000000000011-MatterNodeDevice"

class MatterSwitchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = 1000
        self.calls = []
        self.policy = {"version": 4, "hash": "a" * 64, "entities": [
            {"entity_id": "switch.matter_plug", "read": True, "control": True, "commands": ["turn_off", "turn_on"]},
            {"entity_id": "switch.non_matter", "read": True, "control": True, "commands": ["turn_off", "turn_on"]},
        ]}
        self.states = [
            {"entity_id": "switch.matter_plug", "state": "off", "attributes": {}},
            {"entity_id": "switch.non_matter", "state": "off", "attributes": {}},
        ]
        self.registry = [
            {"entity_id": "switch.matter_plug", "platform": "matter", "disabled_by": None,
             "device_id": "matter-device", "unique_id": DEVICE + "-1-MatterOnOffPluginUnit-6-0"},
            {"entity_id": "switch.non_matter", "platform": "mqtt", "disabled_by": None,
             "device_id": "mqtt-device", "unique_id": "mqtt_switch"},
        ]
        self.devices = [{"id": "matter-device", "identifiers": [["matter", "deviceid_" + DEVICE]]},
                        {"id": "mqtt-device", "identifiers": [["mqtt", "plug-1"]]}]
        self.lock = threading.Lock()
        async def registry(): return copy.deepcopy(self.registry), copy.deepcopy(self.devices), []
        self.controller = MatterSwitchController(self.tmp.name, lambda: copy.deepcopy(self.policy), self.lock,
            lambda: copy.deepcopy(self.states), registry, self.write, lambda: self.now)
    def tearDown(self): self.tmp.cleanup()
    def write(self, service, payload): self.calls.append((service, payload))
    def plan(self, entity="switch.matter_plug", command="turn_on"):
        return asyncio.run(self.controller.plan(entity, SwitchCommand(command=command)))
    def execute(self, plan):
        return asyncio.run(self.controller.execute(plan["plan"]["target_entity_id"], plan["plan_token"]))
    def test_verified_matter_switch_turns_on(self):
        plan = self.plan()
        self.assertEqual(self.execute(plan)["status"], "dispatched")
        self.assertEqual(self.calls, [("turn_on", {"entity_id": "switch.matter_plug"})])
    def test_turn_off_uses_switch_service(self):
        plan = self.plan(command="turn_off")
        self.execute(plan)
        self.assertEqual(self.calls, [("turn_off", {"entity_id": "switch.matter_plug"})])
    def test_non_matter_switch_is_denied(self):
        with self.assertRaises(HTTPException):
            self.plan("switch.non_matter")
        self.assertEqual(self.calls, [])
    def test_wrong_device_identity_is_denied(self):
        self.devices[0]["identifiers"] = [["matter", "deviceid_" + "1" * 16 + "-" + "2" * 16 + "-MatterNodeDevice"]]
        with self.assertRaises(HTTPException):
            self.plan()
        self.assertEqual(self.calls, [])
    def test_missing_control_permission_is_denied(self):
        self.policy["entities"][0]["control"] = False
        with self.assertRaises(HTTPException):
            self.plan()
        self.assertEqual(self.calls, [])
    def test_missing_command_permission_is_denied(self):
        self.policy["entities"][0]["commands"] = ["turn_off"]
        with self.assertRaises(HTTPException):
            self.plan(command="turn_on")
        self.assertEqual(self.calls, [])
    def test_replay_is_denied(self):
        plan = self.plan()
        self.execute(plan)
        self.calls.clear()
        with self.assertRaises(HTTPException):
            self.execute(plan)
        self.assertEqual(self.calls, [])
    def test_policy_change_between_plan_and_execute_is_denied(self):
        plan = self.plan()
        self.policy["version"] = 5
        with self.assertRaises(HTTPException):
            self.execute(plan)
        self.assertEqual(self.calls, [])
    def test_unsupported_command_is_denied(self):
        with self.assertRaises(Exception):
            self.plan(command="toggle")
        self.assertEqual(self.calls, [])

if __name__ == "__main__":
    unittest.main()
