import asyncio
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ha_lovable_bridge"))

from media_players_read import (  # noqa: E402
    MediaPlayersReader,
    _approved_group_members,
    _bool_or_none,
    _non_negative_number,
    _timestamp,
    _volume_percent,
    install_media_players_read,
)


def _check_api_key(key: str):
    if key != "secret":
        raise HTTPException(status_code=401, detail="Unauthorized")


def _make_client(policy, states, registry=None, devices=None, areas=None, states_error=None, registry_error=None):
    app = FastAPI()
    lock = threading.Lock()

    def read_policy():
        return policy

    def read_states():
        if states_error is not None:
            raise states_error
        return states

    async def read_registry():
        if registry_error is not None:
            raise registry_error
        return (registry or [], devices or [], areas or [])

    install_media_players_read(app, _check_api_key, read_policy, lock, read_states, read_registry)
    return app, TestClient(app)


def test_requires_api_key():
    _, client = _make_client({"entities": []}, [])
    response = client.get("/api/media_players")
    assert response.status_code == 401
    response = client.get("/api/media_players", headers={"X-API-Key": "wrong"})
    assert response.status_code == 401


def test_no_control_routes_registered():
    app, _ = _make_client({"entities": []}, [])
    paths_and_methods = {
        (route.path, tuple(sorted(route.methods or ())))
        for route in app.routes
        if getattr(route, "path", "").startswith("/api/")
    }
    assert paths_and_methods == {("/api/media_players", ("GET",))}


def test_empty_allowlist_skips_ha_calls():
    app = FastAPI()
    read_states = MagicMock(side_effect=AssertionError("should not be called"))
    read_registry = MagicMock(side_effect=AssertionError("should not be called"))
    install_media_players_read(
        app,
        _check_api_key,
        lambda: {"entities": [{"entity_id": "media_player.matsal", "read": False}]},
        threading.Lock(),
        read_states,
        read_registry,
    )
    client = TestClient(app)
    res = client.get("/api/media_players", headers={"X-API-Key": "secret"})
    assert res.status_code == 200
    assert res.json() == {"count": 0, "media_players": []}
    read_states.assert_not_called()
    read_registry.assert_not_called()


def test_returns_only_approved_media_players_and_filters_group_members():
    policy = {
        "entities": [
            {"entity_id": "media_player.unnamed_room_unnamed_room_2", "read": True},
            {"entity_id": "media_player.kok", "read": False},
            {"entity_id": "light.taklampa", "read": True},
        ]
    }
    registry = [
        {
            "entity_id": "media_player.unnamed_room_unnamed_room_2",
            "device_id": "dev_matsal",
            "area_id": None,
            "name": None,
            "original_name": "Matsal",
        }
    ]
    devices = [
        {
            "id": "dev_matsal",
            "area_id": "matsal",
            "manufacturer": "Sonos",
            "model": "Era 100 SL",
        }
    ]
    areas = [{"area_id": "matsal", "name": "Matsal"}]
    states = [
        {
            "entity_id": "media_player.unnamed_room_unnamed_room_2",
            "state": "playing",
            "attributes": {
                "friendly_name": "Matsal",
                "media_title": "Morgonmusik",
                "media_artist": "Testartist",
                "media_album_name": "Testalbum",
                "media_duration": 215,
                "media_position": 42.5,
                "media_position_updated_at": "2027-01-02T15:00:00+00:00",
                "volume_level": 0.346,
                "is_volume_muted": False,
                "group_members": [
                    "media_player.unnamed_room_unnamed_room_2",
                    "media_player.kok",  # NOT approved -> must be filtered out
                    "media_player.unknown_speaker",  # NOT approved -> must be filtered out
                    "media_player.unnamed_room_unnamed_room_2",  # duplicate
                    123,  # malformed
                ],
            },
        },
        {
            "entity_id": "media_player.kok",
            "state": "playing",
            "attributes": {"friendly_name": "Kök", "volume_level": 0.5},
        },
    ]

    _, client = _make_client(policy, states, registry, devices, areas)
    res = client.get("/api/media_players", headers={"X-API-Key": "secret"})
    assert res.status_code == 200
    body = res.json()
    assert body["count"] == 1
    item = body["media_players"][0]
    assert item == {
        "entity_id": "media_player.unnamed_room_unnamed_room_2",
        "friendly_name": "Matsal",
        "area_id": "matsal",
        "area_name": "Matsal",
        "manufacturer": "Sonos",
        "model": "Era 100 SL",
        "available": True,
        "state": "playing",
        "media_title": "Morgonmusik",
        "media_artist": "Testartist",
        "media_album_name": "Testalbum",
        "media_duration": 215.0,
        "media_position": 42.5,
        "media_position_updated_at": "2027-01-02T15:00:00+00:00",
        "volume_level": 35,
        "is_volume_muted": False,
        "group_members": ["media_player.unnamed_room_unnamed_room_2"],
    }


def test_unavailable_and_malformed_values_fail_closed():
    policy = {
        "entities": [
            {"entity_id": "media_player.matsal", "read": True},
            {"entity_id": "media_player.altan", "read": True},
        ]
    }
    states = [
        {
            "entity_id": "media_player.matsal",
            "state": "unavailable",
            "attributes": {
                "volume_level": 1.5,
                "is_volume_muted": "yes",
                "media_duration": -10,
                "media_position": True,
                "media_position_updated_at": "not-a-timestamp",
                "media_title": "   ",
                "group_members": "invalid",
            },
        },
        {
            "entity_id": "media_player.altan",
            "state": "unknown",
            "attributes": {
                "volume_level": float("nan"),
            },
        },
    ]
    _, client = _make_client(policy, states)
    res = client.get("/api/media_players", headers={"X-API-Key": "secret"})
    assert res.status_code == 200
    items = {item["entity_id"]: item for item in res.json()["media_players"]}

    matsal = items["media_player.matsal"]
    assert matsal["available"] is False
    assert matsal["state"] is None
    assert matsal["volume_level"] is None
    assert matsal["is_volume_muted"] is None
    assert matsal["media_duration"] is None
    assert matsal["media_position"] is None
    assert matsal["media_position_updated_at"] is None
    assert matsal["media_title"] is None
    assert matsal["group_members"] == []

    altan = items["media_player.altan"]
    assert altan["available"] is False
    assert altan["state"] is None
    assert altan["volume_level"] is None


def test_duplicate_state_and_registry_entries_fail_closed():
    policy = {"entities": [{"entity_id": "media_player.matsal", "read": True}]}
    registry = [
        {"entity_id": "media_player.matsal", "area_id": "matsal", "name": "Copy 1"},
        {"entity_id": "media_player.matsal", "area_id": "kok", "name": "Copy 2"},
    ]
    states = [
        {"entity_id": "media_player.matsal", "state": "playing", "attributes": {"volume_level": 0.4}},
        {"entity_id": "media_player.matsal", "state": "paused", "attributes": {"volume_level": 0.8}},
    ]
    _, client = _make_client(policy, states, registry)
    res = client.get("/api/media_players", headers={"X-API-Key": "secret"})
    assert res.status_code == 200
    item = res.json()["media_players"][0]
    assert item["available"] is False
    assert item["state"] is None
    assert item["area_id"] is None
    assert item["volume_level"] is None


def test_ha_errors_and_invalid_payloads_return_502():
    policy = {"entities": [{"entity_id": "media_player.matsal", "read": True}]}

    _, client = _make_client(policy, [], states_error=RuntimeError("boom"))
    assert client.get("/api/media_players", headers={"X-API-Key": "secret"}).status_code == 502

    _, client = _make_client(policy, [], registry_error=RuntimeError("boom"))
    assert client.get("/api/media_players", headers={"X-API-Key": "secret"}).status_code == 502

    _, client = _make_client(policy, "not-a-list")
    assert client.get("/api/media_players", headers={"X-API-Key": "secret"}).status_code == 502


def test_helper_edge_cases():
    assert _volume_percent(0) == 0
    assert _volume_percent(1) == 100
    assert _volume_percent(0.25) == 25
    assert _volume_percent(True) is None
    assert _volume_percent(-0.01) is None
    assert _volume_percent(1.01) is None
    assert _volume_percent(float("inf")) is None
    assert _bool_or_none(True) is True
    assert _bool_or_none(False) is False
    assert _bool_or_none(1) is None
    assert _non_negative_number(0) == 0.0
    assert _non_negative_number(-1) is None
    assert _non_negative_number(False) is None
    assert _non_negative_number(float("nan")) is None
    assert _timestamp("2027-01-02T12:00:00+00:00") == "2027-01-02T12:00:00+00:00"
    assert _timestamp("2027-01-02") is None
    assert _approved_group_members(["media_player.a", "media_player.b"], {"media_player.a"}) == ["media_player.a"]
    assert asyncio.run(
        MediaPlayersReader(lambda: {"entities": "bad"}, threading.Lock(), lambda: [], lambda: ([], [], [])).list_media_players()
    ) == {"count": 0, "media_players": []}
