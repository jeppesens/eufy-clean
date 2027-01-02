"""Map edits stay off where the stored zones and room settings are not read."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.robovac_mqtt.api.live_layers import TRACKED_LAYERS
from custom_components.robovac_mqtt.coordinator import EufyCleanCoordinator
from custom_components.robovac_mqtt.profiles import is_x8_hybrid

from .test_tuya_map import old_header_blob
from .test_tuya_storage import PREFIX, UNLISTED_CONFIG, make_storage, with_media

EDITS = {
    "set_nogo_zones": {"forbidden_zones": [], "ban_mop_zones": [], "virtual_walls": []},
    "set_room_custom": {
        "map_id": 7,
        "complete": True,
        "room_config": [
            {"room_id": 1, "fan_speed": "Max", "water_level": "High", "clean_times": 1}
        ],
    },
    "set_custom_clean": {"map_id": 7, "active": True},
    "set_room_order": {"map_id": 7, "room_ids": [1, 0]},
    "rename_room": {"room_id": 1, "name": "Kitchen"},
}


@pytest.fixture(name="make_robot")
def make_robot_fixture():
    """A legacy robot and its map: the layout file of an X8, a listed one of another."""
    hass = MagicMock()

    async def run(func, *args):
        return func(*args)

    hass.async_add_executor_job = run
    listing: dict[str, list] = {"datas": []}
    source = with_media(
        make_storage(
            listing=listing,
            storage_config=UNLISTED_CONFIG,
            blob=old_header_blob(
                [b"\x00" * 40] * 20 + [b"\x04" * 40] * 20, origin=(-64, -128)
            ),
        ),
        None,
    )

    def build(model: str) -> EufyCleanCoordinator:
        if not is_x8_hybrid(model):
            listing["datas"] = [{"file": f"{PREFIX}/100-show_map_7", "time": 100}]
        robot = EufyCleanCoordinator(
            hass,
            MagicMock(tuya_thing_client=source._client),
            {
                "deviceId": "dev1", "deviceModel": model, "deviceName": "X8",
                "dps": {}, "apiType": "legacy",
            },
        )
        robot._rerender_map = MagicMock()  # type: ignore[method-assign]
        robot.async_send_command = AsyncMock()  # type: ignore[method-assign]
        robot._timing_version = 1  # an X8 that offers per-room settings
        # A record without a map operation: nothing was changed elsewhere.
        robot.eufy_login.getCloudDevice = AsyncMock(return_value={"104": 90})  # type: ignore[method-assign]
        return robot

    base = "custom_components.robovac_mqtt.coordinator."
    with (
        patch(base + "async_get_clientsession", return_value=source._websession),
        patch(base + "async_dispatcher_send"),
    ):
        yield build


@pytest.mark.asyncio
async def test_a_loaded_map_takes_no_zone_or_room_edit(make_robot):
    robot = make_robot("T2261")
    assert await robot.async_ensure_legacy_map()
    assert [room["id"] for room in robot.data.rooms] == [0, 1]
    assert robot.nogo_zones_supported is False
    with pytest.raises(HomeAssistantError, match="has not reported its stored zones"):
        await robot.async_set_nogo_zones(add_forbidden=[(0.1, 0.1, 0.3, 0.3)])
    assert robot.legacy_room_config_supported is False
    assert await robot.async_set_room_configs({0: {"fan_speed": "Max"}}) is False
    robot.async_send_command.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", EDITS)
async def test_only_commands_that_replace_unread_layers_are_held(make_robot, command):
    robot = make_robot("T2261")
    assert await robot.async_ensure_legacy_map()
    held = command in ("set_nogo_zones", "set_room_custom")
    assert bool(robot.build_device_command(command, **EDITS[command])) is not held
    robot._live_layers.known |= TRACKED_LAYERS
    assert robot.build_device_command(command, **EDITS[command])


def test_a_map_file_with_layers_takes_every_edit(make_robot):
    robot = make_robot("T2266")
    assert robot.nogo_zones_supported
    for command, fields in EDITS.items():
        assert robot.build_device_command(command, **fields)


@pytest.mark.asyncio
async def test_no_map_is_read_without_a_tuya_session(make_robot):
    robot = make_robot("T2261")
    robot.eufy_login = MagicMock(tuya_thing_client=None, tuya_client=None)
    assert await robot.async_refresh_legacy_map() is False
