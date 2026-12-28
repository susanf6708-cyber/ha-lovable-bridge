import asyncio
import copy
import tempfile
import threading
import unittest
import sys
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ha_lovable_bridge"))
from vacuum_control import VacuumCommand, VacuumController, install_vacuum_control

COMMANDS = ["pause", "return_to_base", "start", "stop"]


class VacuumTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = 1000
        self.calls = []
        self.policy = {"version": 4, "hash": "a" * 64, "entities": [
            {"entity_id": "vacuum.hall_ove", "read": True, "control": True, "commands": list(COMMANDS)},
            {"entity_id": "vacuum.read_only", "read": True, "control": False, "commands": []},
        ]}
        self.states = [
            {"entity_id": "vacuum.hall_ove", "state": "docked",
             "attributes": {"friendly_name": "Hall-Ove", "battery_level": 87,
                            "fan_speed": "auto", "status": "Charging"},
             "last_changed": "2026-12-28T18:00:00+00:00",
             "last_updated": "2026-12-28T18:05:00+00:00"},
            {"entity_id": "vacuum.read_only", "state": "cleaning", "attributes": {}},
            {"entity_id": "vacuum.not_approved", "state": "docked", "attributes": {}},
        ]
        self.registry = [
            {"entity_id": "vacuum.hall_ove", "platform": "roomba", "disabled_by": None,
             "device_id": "roomba-device", "unique_id": "roomba-1", "area_id": "hall"},
            {"entity_id": "vacuum.read_only", "platform": "roomba", "disabled_by": None,
             "device_id": "roomba-device-2", "unique_id": "roomba-2"},
            {"entity_id": "vacuum.not_approved", "platform": "roomba", "disabled_by": None,
             "device_id": "roomba-device-3", "unique_id": "roomba-3"},
        ]
        self.devices = [{"id": "roomba-device", "area_id": None},
                        {"id": "roomba-device-2", "area_id": "kitchen"},
                        {"id": "roomba-device-3", "area_id": None}]
        self.areas = [{"area_id": "hall", "name": "Hall"},
                      {"area_id": "kitchen", "name": "Kök"}]
        self.lock = threading.Lock()
        async def registry():
            return copy.deepcopy(self.registry), copy.deepcopy(self.devices), copy.deepcopy(self.areas)
        self.controller = VacuumController(self.tmp.name, lambda: copy.deepcopy(self.policy), self.lock,
            lambda: copy.deepcopy(self.states), registry, self.write, lambda: self.now)
    def tearDown(self): self.tmp.cleanup()
    def write(self, service, payload): self.calls.append((service, payload))
    def plan(self, entity="vacuum.hall_ove", command="start"):
        return asyncio.run(self.controller.plan(entity, VacuumCommand(command=command)))
    def execute(self, plan):
        return asyncio.run(self.controller.execute(plan["plan"]["target_entity_id"], plan["plan_token"]))

    def test_start_dispatches_vacuum_service(self):
        plan = self.plan()
        self.assertEqual(self.execute(plan)["status"], "dispatched")
        self.assertEqual(self.calls, [("start", {"entity_id": "vacuum.hall_ove"})])
    def test_each_supported_command_dispatches(self):
        states = {"start": "docked", "pause": "cleaning", "stop": "cleaning", "return_to_base": "cleaning"}
        for command in COMMANDS:
            with self.subTest(command=command):
                self.calls.clear()
                self.states[0]["state"] = states[command]
                self.execute(self.plan(command=command))
                self.assertEqual(self.calls, [(command, {"entity_id": "vacuum.hall_ove"})])
    def test_unsupported_command_is_denied(self):
        with self.assertRaises(HTTPException):
            self.plan(command="locate")
        self.assertEqual(self.calls, [])
    def test_non_vacuum_target_is_denied(self):
        with self.assertRaises(HTTPException):
            self.plan("switch.matter_plug")
        self.assertEqual(self.calls, [])
    def test_missing_allowlist_entry_is_denied(self):
        with self.assertRaises(HTTPException):
            self.plan("vacuum.not_approved")
        self.assertEqual(self.calls, [])
    def test_missing_control_permission_is_denied(self):
        with self.assertRaises(HTTPException):
            self.plan("vacuum.read_only")
        self.assertEqual(self.calls, [])
    def test_missing_command_permission_is_denied(self):
        self.policy["entities"][0]["commands"] = ["start"]
        with self.assertRaises(HTTPException):
            self.plan(command="return_to_base")
        self.assertEqual(self.calls, [])
    def test_disabled_entity_is_denied(self):
        self.registry[0]["disabled_by"] = "user"
        with self.assertRaises(HTTPException):
            self.plan()
        self.assertEqual(self.calls, [])
    def test_missing_registry_entry_is_denied(self):
        self.registry = [e for e in self.registry if e["entity_id"] != "vacuum.hall_ove"]
        with self.assertRaises(HTTPException):
            self.plan()
        self.assertEqual(self.calls, [])
    def test_unavailable_state_fails_closed(self):
        self.states[0]["state"] = "unavailable"
        with self.assertRaises(HTTPException):
            self.plan()
        self.assertEqual(self.calls, [])
    def test_unknown_state_fails_closed(self):
        self.states[0]["state"] = "mowing"
        with self.assertRaises(HTTPException):
            self.plan()
        self.assertEqual(self.calls, [])
    def test_command_is_denied_for_incompatible_current_state(self):
        cases = [("cleaning", "start"), ("docked", "pause"), ("docked", "stop")]
        for state, command in cases:
            with self.subTest(state=state, command=command):
                self.states[0]["state"] = state
                with self.assertRaises(HTTPException):
                    self.plan(command=command)
                self.assertEqual(self.calls, [])

    def test_command_is_revalidated_against_state_before_execution(self):
        plan = self.plan(command="start")
        self.states[0]["state"] = "cleaning"
        with self.assertRaises(HTTPException):
            self.execute(plan)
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
    def test_state_change_to_unavailable_between_plan_and_execute_is_denied(self):
        plan = self.plan()
        self.states[0]["state"] = "unavailable"
        with self.assertRaises(HTTPException):
            self.execute(plan)
        self.assertEqual(self.calls, [])
    def test_write_failure_reports_uncertain_and_consumes_plan(self):
        def failing_write(service, payload):
            self.calls.append((service, payload))
            raise RuntimeError("transport failed")
        self.controller.write = failing_write
        plan = self.plan()
        self.assertEqual(self.execute(plan)["status"], "uncertain")
        self.assertEqual(len(self.calls), 1)
        with self.assertRaises(HTTPException):
            self.execute(plan)
        self.assertEqual(len(self.calls), 1)

    def test_read_returns_only_read_approved_vacuums(self):
        result = asyncio.run(self.controller.read_vacuums())
        self.assertEqual(result["count"], 2)
        by_id = {v["entity_id"]: v for v in result["vacuums"]}
        self.assertNotIn("vacuum.not_approved", by_id)
        hall_ove = by_id["vacuum.hall_ove"]
        self.assertEqual(hall_ove["name"], "Hall-Ove")
        self.assertEqual(hall_ove["state"], "docked")
        self.assertEqual(hall_ove["battery_level"], 87)
        self.assertEqual(hall_ove["fan_speed"], "auto")
        self.assertEqual(hall_ove["status"], "Charging")
        self.assertEqual(hall_ove["area_name"], "Hall")
        self.assertEqual(hall_ove["last_updated"], "2026-12-28T18:05:00+00:00")
        # Area falls back to the device assignment; missing attributes are None.
        self.assertEqual(by_id["vacuum.read_only"]["area_name"], "Kök")
        self.assertIsNone(by_id["vacuum.read_only"]["battery_level"])
        self.assertEqual(self.calls, [])


class VacuumEndpointAuthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.calls = []
        self.policy = {"version": 4, "hash": "a" * 64, "entities": [
            {"entity_id": "vacuum.hall_ove", "read": True, "control": True,
             "commands": list(COMMANDS)}
        ]}
        self.states = [
            {"entity_id": "vacuum.hall_ove", "state": "docked",
             "attributes": {"battery_level": 87}}
        ]
        self.registry = [
            {"entity_id": "vacuum.hall_ove", "platform": "roomba",
             "disabled_by": None, "device_id": "roomba-device",
             "unique_id": "roomba-1"}
        ]
        self.devices = [{"id": "roomba-device", "area_id": None}]
        self.lock = threading.Lock()
        self.app = FastAPI()

        def api_check(key):
            if key != "test-api":
                raise HTTPException(status_code=401, detail="Unauthorized")

        def admin_check(key):
            if key != "test-admin":
                raise HTTPException(status_code=403, detail="Admin authorization required")

        async def read_registry():
            return copy.deepcopy(self.registry), copy.deepcopy(self.devices), []

        install_vacuum_control(
            self.app, api_check, admin_check,
            lambda: copy.deepcopy(self.policy), self.lock,
            lambda: copy.deepcopy(self.states), read_registry,
            Path(self.tmp.name), self.write,
        )
        self.client = TestClient(self.app)
        self.headers = {"X-API-Key": "test-api", "X-Admin-Key": "test-admin"}

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, service, payload):
        self.calls.append((service, payload))

    def test_read_requires_api_key_but_not_admin_key(self):
        self.assertEqual(self.client.get("/api/vacuums").status_code, 401)
        self.assertEqual(
            self.client.get("/api/vacuums", headers={"X-API-Key": "wrong"}).status_code, 401)
        response = self.client.get("/api/vacuums", headers={"X-API-Key": "test-api"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["vacuums"][0]["entity_id"], "vacuum.hall_ove")
        self.assertEqual(self.calls, [])

    def test_command_plan_requires_api_and_admin_keys(self):
        url = "/api/vacuums/vacuum.hall_ove/command-plan"
        body = {"command": "start"}
        cases = [
            ({}, 401),
            ({"X-API-Key": "wrong"}, 401),
            ({"X-Admin-Key": "test-admin"}, 401),
            ({"X-API-Key": "test-api"}, 403),
            ({"X-API-Key": "test-api", "X-Admin-Key": "wrong"}, 403),
        ]
        for headers, expected_status in cases:
            with self.subTest(headers=headers):
                response = self.client.post(url, json=body, headers=headers)
                self.assertEqual(response.status_code, expected_status)
        response = self.client.post(url, json=body, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json().get("plan_token"))
        self.assertEqual(self.calls, [])

    def test_command_execution_requires_api_and_admin_keys(self):
        plan_response = self.client.post(
            "/api/vacuums/vacuum.hall_ove/command-plan",
            json={"command": "start"}, headers=self.headers,
        )
        self.assertEqual(plan_response.status_code, 200)
        body = {"plan_token": plan_response.json()["plan_token"]}
        url = "/api/vacuums/vacuum.hall_ove/commands"
        cases = [
            ({}, 401),
            ({"X-API-Key": "wrong"}, 401),
            ({"X-Admin-Key": "test-admin"}, 401),
            ({"X-API-Key": "test-api"}, 403),
            ({"X-API-Key": "test-api", "X-Admin-Key": "wrong"}, 403),
        ]
        for headers, expected_status in cases:
            with self.subTest(headers=headers):
                response = self.client.post(url, json=body, headers=headers)
                self.assertEqual(response.status_code, expected_status)
        self.assertEqual(self.calls, [])
        response = self.client.post(url, json=body, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "dispatched")
        self.assertEqual(self.calls, [("return_to_base", {"entity_id": "vacuum.hall_ove"})])


if __name__ == "__main__":
    unittest.main()
