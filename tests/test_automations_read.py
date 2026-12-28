import asyncio
import copy
import json
import threading
import unittest
import sys
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ha_lovable_bridge"))
from automations_read import AutomationsReader, install_automations_read


def read_only(entity_id):
    return {"entity_id": entity_id, "read": True, "control": False, "commands": []}


class AutomationsReadTests(unittest.TestCase):
    def setUp(self):
        self.policy = {"version": 5, "hash": "b" * 64, "entities": [
            read_only("automation.morning_lights"),
            read_only("automation.night_mode"),
            read_only("scene.movie_night"),
            read_only("scene.never_used"),
            {"entity_id": "automation.not_readable", "read": False,
             "control": False, "commands": []},
            read_only("light.kitchen"),
        ]}
        self.states = [
            {"entity_id": "automation.morning_lights", "state": "on",
             "attributes": {"friendly_name": "Morning lights", "mode": "single",
                            "last_triggered": "2026-12-28T06:30:00+00:00",
                            "id": "1234567890", "current": 0},
             "last_changed": "2026-12-28T06:00:00+00:00",
             "last_updated": "2026-12-28T06:30:00+00:00"},
            {"entity_id": "automation.night_mode", "state": "off",
             "attributes": {"friendly_name": "Night mode", "mode": "restart",
                            "last_triggered": None},
             "last_changed": "2026-12-27T22:00:00+00:00",
             "last_updated": "2026-12-27T22:00:00+00:00"},
            {"entity_id": "automation.not_readable", "state": "on", "attributes": {}},
            {"entity_id": "automation.not_approved", "state": "on", "attributes": {}},
            {"entity_id": "scene.movie_night", "state": "2026-12-27T20:15:00+00:00",
             "attributes": {"friendly_name": "Movie night",
                            "entity_id": ["light.living_room"]},
             "last_changed": "2026-12-27T20:15:00+00:00",
             "last_updated": "2026-12-27T20:15:00+00:00"},
            {"entity_id": "scene.never_used", "state": "unknown",
             "attributes": {"friendly_name": "Never used"}},
            {"entity_id": "scene.not_approved", "state": "2026-12-27T20:15:00+00:00",
             "attributes": {}},
        ]
        self.registry = [
            {"entity_id": "automation.morning_lights", "platform": "automation",
             "disabled_by": None, "device_id": None, "unique_id": "auto-1",
             "area_id": "hall"},
            {"entity_id": "automation.night_mode", "platform": "automation",
             "disabled_by": None, "device_id": "night-device", "unique_id": "auto-2"},
            {"entity_id": "scene.movie_night", "platform": "scene",
             "disabled_by": None, "device_id": "movie-device", "unique_id": "scene-1"},
            {"entity_id": "scene.never_used", "platform": "scene",
             "disabled_by": None, "device_id": None, "unique_id": "scene-2"},
        ]
        self.devices = [{"id": "night-device", "area_id": "bedroom"},
                        {"id": "movie-device", "area_id": "living_room"}]
        self.areas = [{"area_id": "hall", "name": "Hall"},
                      {"area_id": "bedroom", "name": "Sovrum"},
                      {"area_id": "living_room", "name": "Vardagsrum"}]
        self.lock = threading.Lock()
        self.ha_calls = []

        async def registry():
            self.ha_calls.append("registry")
            return copy.deepcopy(self.registry), copy.deepcopy(self.devices), copy.deepcopy(self.areas)

        def states():
            self.ha_calls.append("states")
            return copy.deepcopy(self.states)

        self.reader = AutomationsReader(
            lambda: copy.deepcopy(self.policy), self.lock, states, registry)

    def automations(self):
        return asyncio.run(self.reader.read_automations())

    def scenes(self):
        return asyncio.run(self.reader.read_scenes())

    def test_read_returns_only_read_approved_automations(self):
        result = self.automations()
        self.assertEqual(result["count"], 2)
        self.assertEqual([a["entity_id"] for a in result["automations"]],
                         ["automation.morning_lights", "automation.night_mode"])
        morning = result["automations"][0]
        self.assertEqual(set(morning), {"entity_id", "state", "friendly_name",
                                        "last_triggered", "mode", "area_id",
                                        "area_name", "last_changed", "last_updated"})
        self.assertEqual(morning["state"], "on")
        self.assertEqual(morning["friendly_name"], "Morning lights")
        self.assertEqual(morning["last_triggered"], "2026-12-28T06:30:00+00:00")
        self.assertEqual(morning["mode"], "single")
        self.assertEqual(morning["area_id"], "hall")
        self.assertEqual(morning["area_name"], "Hall")
        self.assertEqual(morning["last_changed"], "2026-12-28T06:00:00+00:00")
        self.assertEqual(morning["last_updated"], "2026-12-28T06:30:00+00:00")
        # No other Home Assistant attributes leak into the response.
        self.assertNotIn("1234567890", json.dumps(result))

    def test_read_returns_only_read_approved_scenes(self):
        result = self.scenes()
        self.assertEqual(result["count"], 2)
        self.assertEqual([s["entity_id"] for s in result["scenes"]],
                         ["scene.movie_night", "scene.never_used"])
        movie = result["scenes"][0]
        self.assertEqual(set(movie), {"entity_id", "friendly_name", "last_activated",
                                      "area_id", "area_name", "last_changed",
                                      "last_updated"})
        self.assertEqual(movie["friendly_name"], "Movie night")
        self.assertEqual(movie["last_activated"], "2026-12-27T20:15:00+00:00")
        self.assertNotIn("light.living_room", json.dumps(result))

    def test_area_falls_back_to_device_assignment(self):
        night = self.automations()["automations"][1]
        self.assertEqual(night["area_id"], "bedroom")
        self.assertEqual(night["area_name"], "Sovrum")
        movie = self.scenes()["scenes"][0]
        self.assertEqual(movie["area_id"], "living_room")
        self.assertEqual(movie["area_name"], "Vardagsrum")
        # No entity or device area: both fields are null.
        never = self.scenes()["scenes"][1]
        self.assertIsNone(never["area_id"])
        self.assertIsNone(never["area_name"])

    def test_empty_allowlist_returns_zero_without_touching_home_assistant(self):
        self.policy["entities"] = []
        self.assertEqual(self.automations(), {"count": 0, "automations": []})
        self.assertEqual(self.scenes(), {"count": 0, "scenes": []})
        self.assertEqual(self.ha_calls, [])

    def test_nothing_approved_for_domain_does_not_touch_home_assistant(self):
        self.policy["entities"] = [read_only("scene.movie_night")]
        self.assertEqual(self.automations(), {"count": 0, "automations": []})
        self.assertEqual(self.ha_calls, [])
        self.policy["entities"] = [read_only("automation.morning_lights")]
        self.assertEqual(self.scenes(), {"count": 0, "scenes": []})
        self.assertEqual(self.ha_calls, [])

    def test_malformed_policy_entries_are_ignored(self):
        self.policy["entities"] = [
            "automation.morning_lights",
            {"entity_id": "automation.", "read": True},
            {"entity_id": "automation.Bad Name", "read": True},
            {"entity_id": "automation.morning_lights.extra", "read": True},
            {"entity_id": "scene.", "read": True},
            {"entity_id": 42, "read": True},
            {"read": True},
        ]
        self.assertEqual(self.automations(), {"count": 0, "automations": []})
        self.assertEqual(self.scenes(), {"count": 0, "scenes": []})
        self.assertEqual(self.ha_calls, [])

    def test_automation_states_other_than_on_off_are_skipped(self):
        for state in ("unavailable", "unknown", "triggered", "", None, 1):
            with self.subTest(state=state):
                self.states[0]["state"] = state
                result = self.automations()
                self.assertEqual([a["entity_id"] for a in result["automations"]],
                                 ["automation.night_mode"])
        # A missing state entry is skipped too, never invented.
        self.states = [s for s in self.states
                       if s["entity_id"] != "automation.morning_lights"]
        self.assertEqual(self.automations()["count"], 1)

    def test_scene_last_activated_timestamp_handling(self):
        cases = [
            ("2026-12-27T20:15:00.123456+00:00", "2026-12-27T20:15:00.123456+00:00"),
            ("2026-12-27T20:15:00Z", "2026-12-27T20:15:00Z"),
            ("unknown", None),
            ("unavailable", None),
            ("not-a-timestamp", None),
            ("2026-12-27", None),
            ("", None),
            (None, None),
            (1766866500, None),
        ]
        for state, expected in cases:
            with self.subTest(state=state):
                self.states[4]["state"] = state
                movie = self.scenes()["scenes"][0]
                self.assertEqual(movie["entity_id"], "scene.movie_night")
                self.assertEqual(movie["last_activated"], expected)
        # Never activated (the default fixture) is null, not an error.
        self.assertIsNone(self.scenes()["scenes"][1]["last_activated"])

    def test_malformed_attributes_become_nulls(self):
        self.states[0]["attributes"] = {
            "friendly_name": 42, "mode": "sideways",
            "last_triggered": "yesterday-ish", "secret": "do-not-leak",
        }
        self.states[0]["last_changed"] = "not-a-timestamp"
        self.states[0]["last_updated"] = 1766866500
        morning = self.automations()["automations"][0]
        self.assertEqual(morning["friendly_name"], "automation.morning_lights")
        self.assertNotIn("mode", morning)
        self.assertIsNone(morning["last_triggered"])
        self.assertIsNone(morning["last_changed"])
        self.assertIsNone(morning["last_updated"])
        self.assertNotIn("do-not-leak", json.dumps(morning))

    def test_non_dict_attributes_do_not_crash(self):
        for attributes in (None, "broken", ["friendly_name"], 42):
            with self.subTest(attributes=attributes):
                self.states[0]["attributes"] = attributes
                self.states[4]["attributes"] = attributes
                morning = self.automations()["automations"][0]
                self.assertEqual(morning["friendly_name"], "automation.morning_lights")
                self.assertIsNone(morning["last_triggered"])
                self.assertNotIn("mode", morning)
                movie = self.scenes()["scenes"][0]
                self.assertEqual(movie["friendly_name"], "scene.movie_night")

    def test_friendly_name_falls_back_to_registry(self):
        self.states[0]["attributes"] = {}
        self.registry[0]["name"] = "Registry name"
        self.registry[0]["original_name"] = "Original name"
        self.assertEqual(self.automations()["automations"][0]["friendly_name"],
                         "Registry name")
        self.registry[0]["name"] = None
        self.assertEqual(self.automations()["automations"][0]["friendly_name"],
                         "Original name")

    def test_missing_mode_is_omitted_and_last_triggered_is_null(self):
        self.states[1]["attributes"] = {"friendly_name": "Night mode"}
        night = self.automations()["automations"][1]
        self.assertNotIn("mode", night)
        self.assertIsNone(night["last_triggered"])

    def test_duplicate_state_or_registry_entries_fail_closed(self):
        self.states.append(copy.deepcopy(self.states[0]))
        self.assertEqual([a["entity_id"] for a in self.automations()["automations"]],
                         ["automation.night_mode"])
        self.states.pop()
        self.registry.append(copy.deepcopy(self.registry[0]))
        morning = self.automations()["automations"][0]
        self.assertIsNone(morning["area_id"])
        self.assertIsNone(morning["area_name"])

    def test_home_assistant_failure_is_502(self):
        async def broken_registry():
            raise RuntimeError("unavailable")
        self.reader.read_registry = broken_registry
        with self.assertRaises(HTTPException) as ctx:
            self.automations()
        self.assertEqual(ctx.exception.status_code, 502)
        with self.assertRaises(HTTPException) as ctx:
            self.scenes()
        self.assertEqual(ctx.exception.status_code, 502)


class AutomationsEndpointAuthTests(unittest.TestCase):
    def setUp(self):
        self.policy = {"version": 5, "hash": "b" * 64, "entities": [
            read_only("automation.morning_lights"),
            read_only("scene.movie_night"),
        ]}
        self.states = [
            {"entity_id": "automation.morning_lights", "state": "on",
             "attributes": {"friendly_name": "Morning lights", "mode": "single",
                            "last_triggered": "2026-12-28T06:30:00+00:00"}},
            {"entity_id": "scene.movie_night", "state": "2026-12-27T20:15:00+00:00",
             "attributes": {"friendly_name": "Movie night"}},
        ]
        self.registry = [
            {"entity_id": "automation.morning_lights", "platform": "automation",
             "disabled_by": None, "device_id": None, "unique_id": "auto-1"},
            {"entity_id": "scene.movie_night", "platform": "scene",
             "disabled_by": None, "device_id": None, "unique_id": "scene-1"},
        ]
        self.lock = threading.Lock()
        self.app = FastAPI()

        def api_check(key):
            if key != "test-api":
                raise HTTPException(status_code=401, detail="Unauthorized")

        async def read_registry():
            return copy.deepcopy(self.registry), [], []

        install_automations_read(
            self.app, api_check,
            lambda: copy.deepcopy(self.policy), self.lock,
            lambda: copy.deepcopy(self.states), read_registry,
        )
        self.client = TestClient(self.app)

    def test_read_requires_api_key_but_not_admin_key(self):
        for path, key, entity_id in (
            ("/api/automations", "automations", "automation.morning_lights"),
            ("/api/scenes", "scenes", "scene.movie_night"),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 401)
                self.assertEqual(
                    self.client.get(path, headers={"X-API-Key": "wrong"}).status_code, 401)
                response = self.client.get(path, headers={"X-API-Key": "test-api"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["count"], 1)
                self.assertEqual(response.json()[key][0]["entity_id"], entity_id)

    def test_no_control_endpoints_are_exposed(self):
        headers = {"X-API-Key": "test-api"}
        for method, path in (
            ("POST", "/api/automations"),
            ("POST", "/api/scenes"),
            ("POST", "/api/automations/automation.morning_lights/trigger"),
            ("POST", "/api/automations/automation.morning_lights/command-plan"),
            ("POST", "/api/scenes/scene.movie_night/activate"),
            ("POST", "/api/scenes/scene.movie_night/commands"),
        ):
            with self.subTest(path=path):
                response = self.client.request(method, path, headers=headers, json={})
                self.assertIn(response.status_code, (404, 405))


if __name__ == "__main__":
    unittest.main()
