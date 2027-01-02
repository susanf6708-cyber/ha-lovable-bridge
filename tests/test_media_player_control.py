import tempfile
import threading
import unittest
import sys
from pydantic import ValidationError
from pathlib import Path
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ha_lovable_bridge"))

from media_player_control import (
    MATSAL_PLAYER, MediaCommand, MatsalMediaController, _service_call,
    install_matsal_media_control,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient


class MatsalMediaControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.policy = {"version": 7, "hash": "a" * 64, "entities": [{
            "entity_id": MATSAL_PLAYER, "read": True, "control": True,
            "commands": ["media_pause", "media_play", "volume_mute", "volume_set"],
        }]}
        self.registry = [{
            "entity_id": MATSAL_PLAYER, "disabled_by": None,
            "platform": "sonos", "device_id": "sonos-device",
        }]
        self.devices = [{
            "id": "sonos-device", "manufacturer": "Sonos", "model": "Era 100",
            "disabled_by": None,
        }]
        self.states = [{
            "entity_id": MATSAL_PLAYER, "state": "paused",
            "attributes": {"group_members": [MATSAL_PLAYER], "volume_level": 0.09, "is_volume_muted": False},
        }]
        self.calls = []
        self.controller = MatsalMediaController(
            Path(self.tmp.name), lambda: self.policy, threading.RLock(),
            lambda: self.states, self.registry_read, self.write, clock=lambda: 1000,
        )

    async def registry_read(self):
        return self.registry, self.devices, []

    def write(self, service, payload):
        self.calls.append((service, payload))

    def tearDown(self):
        self.tmp.cleanup()

    def plan(self, command="media_play", **kwargs):
        import asyncio
        return asyncio.run(self.controller.plan(MATSAL_PLAYER, MediaCommand(command=command, **kwargs)))

    def execute(self, result):
        import asyncio
        from light_control import Execute
        return asyncio.run(self.controller.execute(MATSAL_PLAYER, result["plan_token"]))

    def denied(self, fn, status=None):
        with self.assertRaises(HTTPException) as caught:
            fn()
        if status is not None:
            self.assertEqual(caught.exception.status_code, status)

    def test_valid_plan_and_single_use_execution(self):
        p = self.plan()
        self.assertEqual(p["plan"]["group_members"], [MATSAL_PLAYER])
        self.assertEqual(self.execute(p)["status"], "dispatched")
        self.assertEqual(self.calls, [("media_play", {"entity_id": MATSAL_PLAYER})])
        self.denied(lambda: self.execute(p), 409)

    def test_only_exact_matsal_entity(self):
        self.denied(lambda: __import__("asyncio").run(self.controller.plan("media_player.kitchen", MediaCommand(command="media_play"))), 403)

    def test_grouped_or_unknown_membership_denied(self):
        for members in ([MATSAL_PLAYER, "media_player.kitchen"], [], None, "invalid"):
            self.states[0]["attributes"]["group_members"] = members
            self.denied(lambda: self.plan(), 409)
        self.assertEqual(self.calls, [])

    def test_group_change_after_plan_denied(self):
        p = self.plan()
        self.states[0]["attributes"]["group_members"] = [MATSAL_PLAYER, "media_player.kitchen"]
        self.denied(lambda: self.execute(p), 409)
        self.assertEqual(self.calls, [])

    def test_permissions_are_required(self):
        self.policy["entities"][0]["control"] = False
        self.denied(lambda: self.plan(), 403)

    def test_disabled_or_duplicate_registry_denied(self):
        self.registry[0]["disabled_by"] = "user"
        self.denied(lambda: self.plan(), 409)
        self.registry[0]["disabled_by"] = None
        self.registry.append(dict(self.registry[0]))
        self.denied(lambda: self.plan(), 409)

    def test_only_verified_sonos_era_100_device(self):
        self.registry[0]["platform"] = "other"
        self.denied(lambda: self.plan(), 409)
        self.registry[0]["platform"] = "sonos"
        for model in ("Other model", "Era 300", "Era 100 Pro", "era 100 sl", "Era 100 SL ", "", None, ["Era 100 SL"]):
            self.devices[0]["model"] = model
            self.denied(lambda: self.plan(), 409)
        self.devices[0]["manufacturer"] = "Other"
        self.devices[0]["model"] = "Era 100 SL"
        self.denied(lambda: self.plan(), 409)
        self.devices[0]["manufacturer"] = "Sonos"
        self.devices[0]["model"] = "Era 100"
        self.devices.append(dict(self.devices[0]))
        self.registry[0]["device_id"] = "sonos-device"
        self.denied(lambda: self.plan(), 409)

    def test_era_100_sl_as_reported_by_home_assistant_is_accepted(self):
        self.devices[0]["model"] = "Era 100 SL"
        planned = self.plan()
        self.assertEqual(planned["plan"]["model"], "Era 100 SL")
        self.assertEqual(planned["plan"]["target_entity_id"], MATSAL_PLAYER)
        self.assertEqual(self.execute(planned)["status"], "dispatched")
        self.assertEqual(self.calls, [("media_play", {"entity_id": MATSAL_PLAYER})])

    def test_plan_is_rejected_when_model_changes_before_execution(self):
        self.devices[0]["model"] = "Era 100 SL"
        planned = self.plan()
        self.devices[0]["model"] = "Era 100"
        self.denied(lambda: self.execute(planned), 409)
        self.assertEqual(self.calls, [])

    def test_pause_requires_playing(self):
        self.denied(lambda: self.plan("media_pause"), 409)
        self.states[0]["state"] = "playing"
        self.assertEqual(self.plan("media_pause")["plan"]["command"], "media_pause")

    def test_volume_bounds_and_strict_types(self):
        for value in (-1, 101):
            self.denied(lambda v=value: self.plan("volume_set", volume_pct=v), 422)
        for value in (True, 50.0):
            with self.assertRaises(ValidationError):
                MediaCommand(command="volume_set", volume_pct=value)
        self.assertEqual(self.plan("volume_set", volume_pct=100)["plan"]["parameters"], {"volume_pct": 100})

    def test_mute_requires_boolean(self):
        for value in (0, 1, "true"):
            with self.assertRaises(ValidationError):
                MediaCommand(command="volume_mute", is_muted=value)
        self.denied(lambda: self.plan("volume_mute", is_muted=None), 422)
        self.assertEqual(self.plan("volume_mute", is_muted=True)["plan"]["parameters"], {"is_muted": True})

    def test_unknown_commands_and_extra_parameters_denied(self):
        self.denied(lambda: self.plan("toggle"), 422)
        self.denied(lambda: self.plan("media_play", volume_pct=50), 422)

    def test_service_mapping_is_explicit(self):
        self.assertEqual(_service_call("volume_set", {"volume_pct": 45}, MATSAL_PLAYER),
                         ("volume_set", {"entity_id": MATSAL_PLAYER, "volume_level": 0.45}))
        self.assertEqual(_service_call("volume_mute", {"is_muted": True}, MATSAL_PLAYER),
                         ("volume_mute", {"entity_id": MATSAL_PLAYER, "is_volume_muted": True}))

    def test_state_and_policy_rechecked_before_execute(self):
        p = self.plan()
        self.policy["version"] = 8
        self.denied(lambda: self.execute(p), 409)
        self.assertEqual(self.calls, [])


class MatsalMediaEndpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.policy = {"version": 1, "hash": "b" * 64, "entities": [{
            "entity_id": MATSAL_PLAYER, "read": True, "control": True,
            "commands": ["media_play", "media_pause", "volume_mute", "volume_set"],
        }]}
        self.registry = [{
            "entity_id": MATSAL_PLAYER, "disabled_by": None,
            "platform": "sonos", "device_id": "sonos-device",
        }]
        self.devices = [{
            "id": "sonos-device", "manufacturer": "Sonos", "model": "Era 100",
            "disabled_by": None,
        }]
        self.states = [{
            "entity_id": MATSAL_PLAYER, "state": "paused",
            "attributes": {"group_members": [MATSAL_PLAYER], "volume_level": 0.3, "is_volume_muted": False},
        }]
        self.calls = []
        app = FastAPI()
        def check_api(value):
            if value != "api-secret":
                raise HTTPException(status_code=401)
        def check_admin(value):
            if value != "admin-secret":
                raise HTTPException(status_code=403)
        async def read_registry():
            return self.registry, self.devices, []
        install_matsal_media_control(
            app, check_api, check_admin, lambda: self.policy, threading.RLock(),
            lambda: self.states, read_registry, Path(self.tmp.name),
            lambda service, payload: self.calls.append((service, payload)),
        )
        self.client = TestClient(app)

    def tearDown(self):
        self.tmp.cleanup()

    def headers(self):
        return {"X-API-Key": "api-secret", "X-Admin-Key": "admin-secret"}

    def test_http_endpoint_authentication(self):
        url = f"/api/media_players/{MATSAL_PLAYER}/command-plan"
        self.assertEqual(self.client.post(url, json={"command": "media_play"}).status_code, 401)
        self.assertEqual(self.client.post(url, json={"command": "media_play"}, headers={"X-API-Key": "api-secret"}).status_code, 403)

    def test_http_plan_and_execute_accepts_signed_token(self):
        url = f"/api/media_players/{MATSAL_PLAYER}"
        planned = self.client.post(url + "/command-plan", json={"command": "media_play"}, headers=self.headers())
        self.assertEqual(planned.status_code, 200, planned.text)
        token = planned.json()["plan_token"]
        executed = self.client.post(url + "/commands", json={"plan_token": token}, headers=self.headers())
        self.assertEqual(executed.status_code, 200, executed.text)
        self.assertEqual(executed.json()["status"], "dispatched")
        self.assertEqual(self.calls, [("media_play", {"entity_id": MATSAL_PLAYER})])

    def test_http_execute_rejects_missing_or_extra_fields(self):
        url = f"/api/media_players/{MATSAL_PLAYER}/commands"
        self.assertEqual(self.client.post(url, json={}, headers=self.headers()).status_code, 422)
        self.assertEqual(self.client.post(url, json={"plan_token": "1234567890", "extra": True}, headers=self.headers()).status_code, 422)

    def test_http_rejects_kitchen_target(self):
        url = "/api/media_players/media_player.kitchen/command-plan"
        response = self.client.post(url, json={"command": "media_play"}, headers=self.headers())
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
