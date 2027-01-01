"""What the X8 map support must not change on other robots, and the model codes it knows."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.robovac_mqtt.api import tuya_mqtt as tm
from custom_components.robovac_mqtt.api.cloud import EufyLogin
from custom_components.robovac_mqtt.api.live_layers import TRACKED_LAYERS
from custom_components.robovac_mqtt.api.tuya_cloud import parse_device_schema
from custom_components.robovac_mqtt.coordinator import EufyCleanCoordinator
from custom_components.robovac_mqtt.legacy_settings import legacy_setting_entities

from .test_tuya_map import build_blob, packed_section
from .test_tuya_storage import PREFIX, UNLISTED_CONFIG, FakeStream
from .test_unread_map_edits import EDITS, make_robot_fixture  # noqa: F401
from .test_x8_live_map import (
    _record,
    burst,
    operation,
    push,
    ready,
    sent_zones,
    stream_for,
)

OLD = (0, 0, 50, 0, 50, 50, 0, 50)
NEW = (100, 100, 150, 100, 150, 150, 100, 150)


def serve_listed(robot, zone, listing):
    """A map file with ``zone``; ``listing`` None: the list request fails."""
    blob = build_blob(
        grid=b"\x00" * 1600, width=40, height=40, map_id=7, origin=(0, 0),
        sections=packed_section(3, [zone]),
    )

    def get(*_, **__):
        response = SimpleNamespace(status=200, content=FakeStream(blob))
        return MagicMock(
            __aenter__=AsyncMock(return_value=response), __aexit__=AsyncMock(return_value=False)
        )

    async def request(action, data=None, version="1.0"):
        if action.endswith("file.list"):
            if listing is None:
                raise TimeoutError
            return {"datas": listing}
        return UNLISTED_CONFIG if "storage" in action else None

    storage = robot._ensure_map_storage()
    storage._websession.get = MagicMock(side_effect=get)
    storage._client.request = AsyncMock(side_effect=request)


def listed(stamp):
    return [{"file": f"{PREFIX}/100-show_map_7", "time": stamp}]


@pytest.mark.asyncio
@pytest.mark.parametrize("listing", [None, []], ids=["request fails", "empty"])
async def test_a_missing_listing_does_not_bring_back_old_zones(make_robot, listing):
    before = make_robot("T2266")
    stream = await stream_for(before)
    serve_listed(before, OLD, listed(1_000))
    assert await before.async_ensure_legacy_map()
    push(stream, tm.MMI_FORBIDDEN_ZONES, _record(*OLD))
    # Changed in the app; the robot stored its map since.
    serve_listed(before, NEW, listed(9_000_000_000))
    assert await before.async_refresh_legacy_map()
    stored = json.loads(json.dumps(before._map_state_doc()))

    robot = make_robot("T2266")
    robot._async_store_doc = AsyncMock(return_value=stored)
    await robot.async_load_storage()
    serve_listed(robot, NEW, listing)
    held = robot._map_version
    await robot.async_ensure_legacy_map()
    robot._map_storage._websession.get.assert_not_called()
    assert robot._map_version == held
    await robot.async_set_nogo_zones(add_walls=[(0.1, 0.1, 0.2, 0.2)])
    assert [zone["x0"] for zone in sent_zones(robot)["forbiddenZones"]] == [NEW[0]]


@pytest.mark.asyncio
async def test_a_file_with_layers_is_not_overruled_by_live_data_of_the_last_start(make_robot):
    before = make_robot("T2266")
    stream = await stream_for(before)
    serve_listed(before, OLD, listed(1_000))
    assert await before.async_ensure_legacy_map()
    push(stream, tm.MMI_FORBIDDEN_ZONES, _record(*OLD))
    robot = make_robot("T2266")
    robot._async_store_doc = AsyncMock(
        return_value=json.loads(json.dumps(before._map_state_doc()))
    )
    await robot.async_load_storage()
    # Older than the live zones by its time, but read after the restart.
    serve_listed(robot, NEW, listed(2_000))
    assert await robot.async_refresh_legacy_map()
    await robot.async_set_nogo_zones(add_walls=[(0.1, 0.1, 0.2, 0.2)])
    assert [zone["x0"] for zone in sent_zones(robot)["forbiddenZones"]] == [NEW[0]]


@pytest.mark.asyncio
async def test_a_bare_file_after_one_with_layers_keeps_saves_back(make_robot):
    """The zones of the last start are gone, so they must not count as known."""
    before = make_robot("T2261")
    await before.async_ensure_legacy_map()
    before._map_has_layers = True
    before._live_layers.known = set(TRACKED_LAYERS)
    robot = make_robot("T2261")
    robot._async_store_doc = AsyncMock(
        return_value=json.loads(json.dumps(before._map_state_doc()))
    )
    await robot.async_load_storage()
    assert await robot.async_refresh_legacy_map()
    assert not robot._map_has_layers
    assert not robot.nogo_zones_supported


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["set_nogo_zones", "set_room_custom"])
@pytest.mark.parametrize("change", ["another map", "forgotten since"])
async def test_a_raw_command_waits_for_the_map_in_use(make_robot, name, change):
    robot, _ = await ready(make_robot)
    command = robot.build_device_command(name, **EDITS[name])
    if change == "another map":
        robot._map_switched = True
    else:
        robot._live_layers.forget()
    robot._async_deliver_command = AsyncMock()
    with pytest.raises(HomeAssistantError, match="Run a clean first"):
        await EufyCleanCoordinator.async_send_command(robot, command)
    robot._async_deliver_command.assert_not_called()
    rename = robot.build_device_command("rename_room", room_id=1, name="Hall")
    await EufyCleanCoordinator.async_send_command(robot, rename)
    robot._async_deliver_command.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["T2261", "T2266"])
async def test_a_damaged_name_table_is_dropped(make_robot, model):
    robot = make_robot(model)
    await robot.async_ensure_legacy_map()
    robot._on_legacy_meta(tm.MMI_ROOM_NAME, b"\x07\x12\x05Attic" + b"\x02\x08\x80")
    assert robot._legacy_room_names == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["set_nogo_zones", "set_room_custom"])
@pytest.mark.parametrize("found", ["an edit", "no answer", "nothing"])
async def test_a_raw_command_does_not_replace_what_the_app_changed(make_robot, name, found):
    robot, _ = await ready(make_robot)
    command = robot.build_device_command(name, **EDITS[name])
    method = "setNogoZones" if name == "set_nogo_zones" else "customRooms"
    if found == "an edit":
        robot.eufy_login.getCloudDevice.return_value = operation(method, 2)
    elif found == "no answer":
        robot.eufy_login.getCloudDevice.return_value = None
    robot._async_deliver_command = AsyncMock()
    if found == "nothing":
        await EufyCleanCoordinator.async_send_command(robot, command)
        robot._async_deliver_command.assert_awaited_once()
        return
    known = set(robot._live_layers.known)
    text = "Run a clean first" if found == "an edit" else "does not answer"
    with pytest.raises(HomeAssistantError, match=text):
        await EufyCleanCoordinator.async_send_command(robot, command)
    robot._async_deliver_command.assert_not_called()
    # Nothing was sent, so what was known still is.
    assert (robot._live_layers.known == known) is (found == "no answer")
    # A command that replaces nothing still goes out.
    rename = robot.build_device_command("rename_room", room_id=1, name="Hall")
    await EufyCleanCoordinator.async_send_command(robot, rename)
    switch = robot.build_device_command("set_custom_clean", **EDITS["set_custom_clean"])
    await EufyCleanCoordinator.async_send_command(robot, switch)
    assert robot._async_deliver_command.await_count == 2


@pytest.mark.parametrize("code", ["T2261EV", "T2262EV"])
def test_an_ev_model_keeps_its_code(make_robot, code):
    login = EufyLogin.__new__(EufyLogin)
    login.eufy_api_devices = [{"id": "dev1", "product": {"product_code": code}}]
    robot = make_robot(login.findModel("dev1")["deviceModel"])
    assert robot.device_model == code
    assert not robot._has_y_up_map
    assert {part.legacy_key for part in robot.profile.accessories.values()} == {
        "FM", "RB", "SB", "SS"
    }


@pytest.mark.parametrize("code", [["BoostIQ"], {"a": 1}, None, 7])
@pytest.mark.parametrize("mode", ["rw", 3, None, ["rw"]])
def test_an_odd_datapoint_list_does_not_stop_the_setup(make_robot, code, mode):
    robot = make_robot("T2261")
    robot.tuya_schema = parse_device_schema([
        {"id": 118, "code": code, "mode": mode, "property": {"type": "bool"}},
        {"id": 119, "code": "BoostIQ", "mode": mode, "property": {"type": "bool"}},
    ])
    for platform in ("switch", "number", "select", "sensor", "binary_sensor"):
        list(legacy_setting_entities(robot, platform))


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "moved"), [("T2261", 0), ("T2266", 5)])
async def test_a_taller_map_moves_what_is_drawn_on_it(make_robot, model, moved):
    """The held grid counts rows from the bottom, the T2266 from the top."""
    robot = make_robot(model)
    await robot.async_ensure_legacy_map()
    held = robot._map_data
    robot._robot_pixel, robot._previous_trail = (1, 1), [(0, 1)]
    robot._set_map_data(
        replace(held, height=held.height + 5, raw_pixels=held.raw_pixels + bytes(held.width * 5))
    )
    assert robot._robot_pixel == (1, 1 + moved)
    assert robot._previous_trail == [(0, 1 + moved)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "sent"), [("T2261", 0), ("T2262EV", 0), ("T2266", 1)])
@pytest.mark.parametrize("name", ["set_nogo_zones", "set_room_custom"])
async def test_an_x8_whose_map_was_never_read_is_not_overwritten(make_robot, model, sent, name):
    robot = make_robot(model)
    robot._async_store_doc = AsyncMock(return_value=None)
    await robot.async_load_storage()
    robot._async_deliver_command = AsyncMock()
    command = robot.build_device_command(name, **EDITS[name])
    await EufyCleanCoordinator.async_send_command(robot, command)
    assert robot._async_deliver_command.await_count == sent


@pytest.mark.asyncio
async def test_an_x8_still_cleans_and_learns_before_its_map_is_read(make_robot):
    robot = make_robot("T2261")
    assert robot.build_device_command("start_auto")
    assert robot.build_device_command("rename_room", room_id=1, name="Hall")
    assert await robot.async_ensure_legacy_map()
    burst(await stream_for(robot), zones=_record(*OLD), dock=_record(1, 1, 0))
    assert robot.nogo_zones_supported
