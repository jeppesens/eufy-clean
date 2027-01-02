"""Settings and consumables of robots on the legacy protocol."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.robovac_mqtt.api.legacy_parser import update_state_legacy
from custom_components.robovac_mqtt.const import API_TYPE_LEGACY, API_TYPE_NOVEL
from custom_components.robovac_mqtt.coordinator import EufyCleanCoordinator
from custom_components.robovac_mqtt.legacy_settings import (
    legacy_setting_entities,
    unread_setting_ids,
)
from custom_components.robovac_mqtt.models import VacuumState
from custom_components.robovac_mqtt.profiles import get_device_profile

_BOOL = {"type": "bool", "mode": "rw", "range": [], "min": None, "max": None}
SCHEMA = {
    "18": {**_BOOL, "code": "BoostIQ"},
    "11": {**_BOOL, "code": "Loudness", "type": "value", "min": 0, "max": 100},
    "5": {**_BOOL, "code": "MopWater", "type": "enum", "range": ["Low", "High"]},
    "27": {**_BOOL, "code": "waterTankStatus", "mode": "ro"},
    "34": {**_BOOL, "code": "rssi", "type": "value", "mode": "ro"},
    "99": {**_BOOL, "code": "somethingElse"},
}
PLATFORMS = ("switch", "number", "select", "binary_sensor", "sensor")


@pytest.fixture(name="robot")
def robot_fixture():
    coordinator = EufyCleanCoordinator(
        MagicMock(), MagicMock(),
        {
            "deviceId": "dev1", "deviceModel": "T2261", "deviceName": "X8",
            "dps": {}, "apiType": "legacy", "tuya_schema": SCHEMA,
        },
    )
    coordinator.async_send_command = AsyncMock()
    with patch.object(coordinator, "async_update_listeners"):
        yield coordinator


def entity(robot, platform):
    (found,) = legacy_setting_entities(robot, platform)
    return found


def test_only_listed_data_points_become_entities(robot):
    assert {p: len(legacy_setting_entities(robot, p)) for p in PLATFORMS} == dict.fromkeys(
        PLATFORMS, 1
    )
    robot.tuya_schema = {}
    assert not any(legacy_setting_entities(robot, p) for p in PLATFORMS)
    robot.tuya_schema, robot.api_type = SCHEMA, API_TYPE_NOVEL
    assert not any(legacy_setting_entities(robot, p) for p in PLATFORMS)


@pytest.mark.parametrize(
    ("platform", "dps", "change"),
    [
        ("switch", "18", {"mode": "ro"}),
        ("number", "11", {"max": None}),
        ("number", "11", {"max": "100"}),
        ("number", "11", {"max": 0}),
        ("switch", "18", {"type": "enum"}),
        ("binary_sensor", "27", {"type": "enum"}),
        ("sensor", "34", {"type": "string"}),
        ("select", "5", {"range": []}),
    ],
)
def test_a_setting_its_entity_cannot_handle_gets_none(robot, platform, dps, change):
    robot.tuya_schema = {dps: {**SCHEMA[dps], **change}}
    assert legacy_setting_entities(robot, platform) == []


def test_a_failed_schema_request_keeps_the_registry_entries(robot):
    assert unread_setting_ids([robot]) == set()
    ids = {e.unique_id for p in PLATFORMS for e in legacy_setting_entities(robot, p)}
    robot.tuya_schema = {}
    assert ids < unread_setting_ids([robot])
    robot.api_type = API_TYPE_NOVEL
    assert unread_setting_ids([robot]) == set()


def test_values_are_shown_once_reported(robot):
    found = {platform: entity(robot, platform) for platform in PLATFORMS}
    assert not any(e.available for e in found.values())
    robot._handle_dps({"18": True, "11": 40, "5": "High", "27": False, "34": -61})
    assert all(e.available for e in found.values())
    assert found["switch"].is_on is True
    assert found["number"].native_value == 40
    assert found["select"].current_option == "High"
    assert found["binary_sensor"].is_on is False
    assert found["sensor"].native_value == -61


def test_a_changed_setting_reaches_the_entities_and_a_repeat_does_not(robot):
    with patch.object(robot, "async_set_updated_data", wraps=robot.async_set_updated_data) as told:
        robot._handle_dps({"11": 40})
        robot._handle_dps({"11": 40})
        robot._handle_dps({"99": True})
    assert told.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform", "call", "args", "sent"),
    [
        ("switch", "async_turn_on", (), {"18": True}),
        ("switch", "async_turn_off", (), {"18": False}),
        ("number", "async_set_native_value", (35.0,), {"11": 35}),
        ("select", "async_select_option", ("Low",), {"5": "Low"}),
    ],
)
async def test_a_write_sends_the_value_and_shows_it(robot, platform, call, args, sent):
    await getattr(entity(robot, platform), call)(*args)
    robot.async_send_command.assert_awaited_once_with(sent)
    assert sent.items() <= robot.data.raw_dps.items()


@pytest.mark.parametrize("model", ["T2261", "T2262"])
def test_the_x8_counts_the_accessories_the_app_lists(model):
    profile = get_device_profile(model, API_TYPE_LEGACY)
    assert {s.legacy_key: s.max_life_hours for s in profile.accessories.values()} == {
        "FM": 200, "RB": 450, "SB": 250, "SS": 35,
    }
    usage = {"SB": 1, "RB": 2, "FM": 3, "SS": 4, "SP": 5}
    state, _ = update_state_legacy(
        VacuumState(), {"116": json.dumps({"consumable": {"duration": usage}})}
    )
    del usage["SP"]
    assert {
        s.legacy_key: getattr(state.accessories, s.attr_name)
        for s in profile.accessories.values()
    } == usage


def test_the_x8_on_mqtt_keeps_its_own_profile():
    profile = get_device_profile("T2261", API_TYPE_NOVEL)
    assert not any(spec.legacy_key for spec in profile.accessories.values())
