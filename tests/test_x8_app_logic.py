"""The T2261/T2262 family follows the eufy app: positions, commands, cloud layers."""

import asyncio
import base64
import io
import json
import time
import zlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from PIL import Image

from custom_components.robovac_mqtt.api import tuya_mqtt as tm
from custom_components.robovac_mqtt.api.legacy_commands import build_legacy_command
from custom_components.robovac_mqtt.api.legacy_parser import (
    _decode_raw_json,
    update_state_legacy,
)
from custom_components.robovac_mqtt.api.map_geometry import build_map_static
from custom_components.robovac_mqtt.api.map_stream import (
    blob_to_cell,
    cell_to_blob,
    map_data_from_tuya_map,
    render_map_png,
)
from custom_components.robovac_mqtt.api.tuya_map import parse_map_blob
from custom_components.robovac_mqtt.coordinator import EufyCleanCoordinator
from custom_components.robovac_mqtt.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.robovac_mqtt.models import VacuumState
from custom_components.robovac_mqtt.profiles import is_x8_hybrid
from custom_components.robovac_mqtt.proto.cloud.app_device_info_pb2 import DeviceInfo
from custom_components.robovac_mqtt.select import RoomSelectEntity
from custom_components.robovac_mqtt.vacuum import RoboVacMQTTEntity

from .test_tuya_map import old_header_blob
from .test_unread_map_edits import make_robot_fixture  # noqa: F401
from .test_x8_live_map import (
    _DOCK,
    _NAMES,
    _WALL,
    _ZONE,
    _record,
    burst,
    custom,
    loaded,
    push,
    restarted,
)

_MOD = "custom_components.robovac_mqtt.coordinator"
_OTHER_NAMES = b"\x06\x12\x04Loft" + b"\x08\x08\x01\x12\x04Shed"


def method_of(command):
    return _decode_raw_json(command["124"])["method"]


@pytest.mark.parametrize("model", ["T2261", "T2261A", "T2261EV", "T2262", "T2262_77"])
def test_the_family(model):
    assert is_x8_hybrid(model)


@pytest.mark.parametrize("model", ["", "T2266", "T2276", "T2080"])
def test_not_the_family(model):
    assert not is_x8_hybrid(model)


# ── Positions ───────────────────────────────────────────────────────


@pytest.mark.parametrize("y_up", [False, True])
def test_positions_convert_both_ways(y_up):
    frame = {"origin_x": -370, "origin_y": -520, "height": 90, "y_up": y_up}
    assert cell_to_blob(*blob_to_cell(33, -47, **frame), **frame) == pytest.approx((33, -47))


def test_the_app_formula():
    """Column (x - ox) / 10; from the top of the picture height - (y - oy) / 10."""
    col, row = blob_to_cell(30, 40, origin_x=-370, origin_y=-520, height=90, y_up=True)
    assert col == 40
    assert 90 - 1 - row == 90 - 56


def test_the_t2266_formula():
    col, row = blob_to_cell(30, 40, origin_x=370, origin_y=520, height=90, y_up=False)
    assert (col, 90 - 1 - row) == (40, 56)


@pytest.mark.asyncio
@pytest.mark.parametrize(("col", "file_row", "room"), [(3, 1, 0), (30, 18, 0), (5, 22, 1), (38, 38, 1)])
async def test_the_robot_stands_on_the_room_the_file_has_there(make_robot, col, file_row, room):
    """The file counts cells from its origin, and so does the position."""
    robot, _ = await loaded(make_robot)
    robot._on_legacy_pose(-64 + col * 10 + 5, -128 + file_row * 10 + 5, 0)
    px, py = robot._robot_pixel
    md = robot._map_data
    # As the renderer places a dot: rows from the bottom, the picture from the top.
    assert md.room_id_at_normalized(px / md.width, (md.height - 1 - py) / md.height) == room


@pytest.mark.asyncio
async def test_a_position_outside_the_map_is_not_shown(make_robot):
    robot, _ = await loaded(make_robot)
    for x, y in ((-65, 0), (0, -129), (400, 0), (0, 400)):
        robot._on_legacy_pose(x, y, 0)
        assert robot._robot_pixel is None


@pytest.mark.asyncio
async def test_the_robot_needs_no_dock(make_robot):
    robot, _ = await loaded(make_robot)
    robot._map_data.dock_pixel = None
    robot._on_legacy_pose(0, 0, 0)
    assert robot._robot_pixel == pytest.approx((6.4, 11.8))


@pytest.mark.asyncio
async def test_zones_come_back_as_they_were_read(make_robot):
    robot, stream = await loaded(make_robot)
    burst(stream, zones=_record(*_ZONE), dock=_DOCK)
    (shown,) = robot._map_data.forbidden_zones
    points = [(_ZONE[i], _ZONE[i + 1]) for i in range(0, 8, 2)]
    assert robot._zone_quads_to_blob_units([shown]) == [points]


@pytest.mark.asyncio
async def test_a_grown_map_keeps_the_robot_in_its_room(make_robot):
    robot, _ = await loaded(make_robot)
    robot._on_legacy_pose(100, 50, 0)
    before = robot._robot_pixel
    robot._previous_trail = [(10, 20)]
    # Five columns and three rows more, before the old ones.
    rows = [b"\xff" * 45] * 3 + [b"\xff" * 5 + b"\x00" * 40] * 40
    grown = map_data_from_tuya_map(
        parse_map_blob(old_header_blob(rows, origin=(-114, -158)), y_up=True)
    )
    robot._set_map_data(grown)
    assert robot._robot_pixel == pytest.approx((before[0] + 5, before[1] + 3))
    assert robot._previous_trail == [(15, 23)]


@pytest.mark.asyncio
async def test_a_map_stored_with_the_old_rules_loses_only_the_previous_trail(make_robot):
    robot, _ = await loaded(make_robot)
    robot._map_data.y_up = False
    robot._map_data.origin_x = robot._map_data.origin_y = 0
    robot._previous_trail = [(10, 30)]
    robot._robot_trail_raw.extend([(0, 0, 0), (50, 0, 0)])
    await robot.async_refresh_legacy_map()
    assert robot._map_data.y_up
    assert robot._previous_trail == []
    assert robot._robot_trail == [pytest.approx((6.4, 11.8)), pytest.approx((11.4, 11.8))]


@pytest.mark.asyncio
async def test_room_outlines_lie_on_the_rooms(make_robot):
    robot, _ = await loaded(make_robot)
    robot._legacy_room_polygons = {0: [(0, 0), (100, 0), (100, 50)]}
    robot._apply_legacy_room_polygons()
    assert [pytest.approx(p) for p in robot._map_data.room_polygons[0]] == [
        (6.4, 11.8), (16.4, 11.8), (16.4, 16.8)
    ]


@pytest.mark.asyncio
async def test_the_x8_frame_message_is_not_read(make_robot):
    """It has another form than the T2266's, whose reader would see a new map in it."""
    robot, stream = await loaded(make_robot)
    push(stream, tm.MMI_PARAM, bytes(range(1, 25)))
    assert robot._legacy_map_param is None


@pytest.mark.asyncio
async def test_the_trail_is_placed_again_when_only_the_rules_changed(make_robot):
    robot, _ = await loaded(make_robot)
    robot._map_data.y_up = False
    robot._robot_trail_raw.append((0, 0, 0))
    await robot.async_refresh_legacy_map()
    assert robot._robot_trail == [pytest.approx((6.4, 11.8))]


# ── Commands ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("command", "method"), [("start_auto", "autoClean"), ("clean_spot", "spot")]
)
def test_the_x8_cleans_by_map_operation(make_robot, command, method):
    built = make_robot("T2261").build_device_command(command, clean_times=2)
    assert list(built) == ["124"]
    doc = _decode_raw_json(built["124"])
    assert (doc["method"], doc["data"]) == (method, {"cleanTimes": 2})
    assert doc["timestamp"] > 1e12


@pytest.mark.parametrize(
    ("command", "mode"), [("start_auto", "auto"), ("clean_spot", "Spot")]
)
def test_the_t2266_cleans_as_before(make_robot, command, mode):
    assert make_robot("T2266").build_device_command(command) == {"2": True, "5": mode}


_CLEAN_SCHEMA = {
    "2": {"code": "power_go"},
    "5": {"code": "mode", "range": ["auto", "room", "zone", "spot"]},
    "116": {"code": "areaClean", "type": "raw"},
    "124": {"code": "mapOperations", "type": "raw"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize(("command", "mode"), [("start_auto", "auto"), ("clean_spot", "spot")])
async def test_a_lan_x8_starts_without_the_cloud(make_robot, command, mode):
    robot = make_robot("T2261")
    robot.connection_type, robot.tuya_schema = "local", _CLEAN_SCHEMA
    robot.client = AsyncMock()
    robot.eufy_login = MagicMock(tuya_client=None)
    await EufyCleanCoordinator.async_send_command(robot, robot.build_device_command(command))
    robot.client.send_command.assert_awaited_once_with({"2": True, "5": mode})
    assert robot.eufy_login.mock_calls == []
    # After a fall-back to the cloud it is the app's command again.
    robot.connection_type = "cloud"
    assert list(robot.build_device_command(command)) == ["124"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "command", "activity", "stops"),
    [
        ("T2261", "start_auto", "returning", True),
        ("T2261", "start_auto", "docked", False),
        ("T2261", "start_auto", "cleaning", False),
        ("T2261", "clean_spot", "returning", False),
        ("T2261", "return_to_base", "returning", False),
        ("T2266", "start_auto", "returning", False),
    ],
)
async def test_a_returning_lan_x8_is_stopped_first(make_robot, model, command, activity, stops):
    robot = make_robot(model)
    robot.connection_type, robot.data.activity = "local", activity
    robot.eufy_login.getCloudDevice = AsyncMock(side_effect=OSError)
    robot._async_deliver_command = AsyncMock()
    built = robot.build_device_command(command)
    with patch(f"{_MOD}.asyncio.sleep", AsyncMock()) as sleep:
        await EufyCleanCoordinator.async_send_command(robot, built)
    sent = [call.args[0] for call in robot._async_deliver_command.await_args_list]
    assert sent == ([{"2": False}] if stops else []) + [built]
    assert [call.args[0] for call in sleep.await_args_list] == ([0.5] if stops else [])
    robot.eufy_login.getCloudDevice.assert_not_called()


@pytest.mark.parametrize(
    ("command", "method", "mode"),
    [("start_auto", "autoClean", "auto"), ("clean_spot", "spot", "spot")],
)
def test_a_lan_x8_keeps_the_number_of_passes(make_robot, command, method, mode):
    robot = make_robot("T2261")
    robot.connection_type, robot.tuya_schema = "local", _CLEAN_SCHEMA
    doc = _decode_raw_json(robot.build_device_command(command, clean_times=2)["124"])
    assert (doc["method"], doc["data"]) == (method, {"cleanTimes": 2})
    for once in (1, "1", 0, None):
        assert robot.build_device_command(command, clean_times=once) == {"2": True, "5": mode}


@pytest.mark.parametrize(
    ("model", "passes", "sent"), [("T2262", 3, 3), ("T2261", "2", 2), ("T2266", 2, None)]
)
def test_which_lan_robot_sends_passes(make_robot, model, passes, sent):
    robot = make_robot(model)
    robot.connection_type = "local"
    built = robot.build_device_command("start_auto", clean_times=passes)
    if sent is None:
        assert built == {"2": True, "5": "auto"}
    else:
        assert _decode_raw_json(built["124"])["data"] == {"cleanTimes": sent}


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", [True, False])
async def test_the_stop_waits_and_the_lan_start_keeps_wait(make_robot, wait):
    robot = make_robot("T2261")
    robot.connection_type, robot.data.activity = "local", "returning"
    robot._async_deliver_command = AsyncMock()
    with patch(f"{_MOD}.asyncio.sleep", AsyncMock()):
        await EufyCleanCoordinator.async_send_command(
            robot, robot.build_device_command("start_auto"), wait=wait
        )
    waits = [call.kwargs["wait"] for call in robot._async_deliver_command.await_args_list]
    assert waits == [True, wait]


@pytest.mark.asyncio
async def test_a_refused_lan_start_sends_the_robot_home(make_robot):
    robot, sent = await sending(make_robot, "returning", failing=("5",))
    robot.connection_type = "local"
    with patch(f"{_MOD}.asyncio.sleep", AsyncMock()), pytest.raises(HomeAssistantError):
        await EufyCleanCoordinator.async_send_command(
            robot, robot.build_device_command("start_auto")
        )
    assert sent == [{"2": False}, {"2": True, "5": "auto"}, {"101": True}]


_WEAR = json.dumps({"consumable": {"duration": {"SB": 7, "RB": 8, "FM": 9, "SS": 3, "TR": 1}}})


@pytest.mark.asyncio
@pytest.mark.parametrize("connection", ["cloud", "local"])
async def test_the_x8_wear_is_read_by_number(make_robot, connection):
    robot = make_robot("T2261")
    robot.connection_type, robot.tuya_schema = connection, _CLEAN_SCHEMA
    robot.eufy_login.getCloudDevice = AsyncMock(return_value={"116": _WEAR})
    await robot._async_read_cloud_only()
    used = robot.data.accessories
    assert (used.side_brush_usage, used.main_brush_usage, used.filter_usage, used.sensor_usage) == (
        7, 8, 9, 3,
    )
    assert "accessories" in robot.data.received_fields


@pytest.mark.parametrize(
    ("model", "schema", "dps", "read"),
    [
        ("T2262", _CLEAN_SCHEMA, {"116": _WEAR}, True),
        ("T2266", _CLEAN_SCHEMA, {"116": _WEAR}, False),
        # A robot that names its datapoint is taken at its word.
        ("T2261", {"150": {"code": "consumables"}}, {"150": _WEAR}, True),
        ("T2261", {"150": {"code": "consumables"}}, {"116": _WEAR}, False),
        ("T2261", _CLEAN_SCHEMA, {"116": json.dumps({"areaClean": {}})}, False),
    ],
)
def test_which_datapoint_holds_the_wear(model, schema, dps, read):
    state, _ = update_state_legacy(VacuumState(device_model=model), dps, schema)
    assert ("accessories" in state.received_fields) is read


@pytest.mark.parametrize("command", ["start_auto", "clean_spot"])
def test_a_robot_without_map_operations_uses_the_work_mode(command):
    built = build_legacy_command(command, schema={"5": {}, "2": {}}, by_map_op=True)
    assert set(built) == {"2", "5"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "command", "activity", "stops", "waits"),
    [
        ("T2261", "start_auto", "returning", True, [0.5]),
        ("T2261", "fast_mapping", "returning", True, [0.5]),
        ("T2261", "fast_mapping", "cleaning", True, [0.5]),
        ("T2261", "fast_mapping", "paused", True, [0.5]),
        ("T2261", "fast_mapping", "docked", False, []),
        ("T2261", "start_auto", "paused", False, []),
        ("T2261", "clean_spot", "returning", False, []),
        ("T2261", "start_auto", "cleaning", False, []),
        ("T2261", "start_auto", "docked", False, []),
        ("T2266", "fast_mapping", "returning", False, []),
    ],
)
async def test_a_busy_x8_is_stopped_first(
    make_robot, model, command, activity, stops, waits
):
    robot = make_robot(model)
    robot.data.activity = activity
    robot._async_deliver_command = AsyncMock()
    with patch(f"{_MOD}.asyncio.sleep", AsyncMock()) as sleep:
        await EufyCleanCoordinator.async_send_command(robot, robot.build_device_command(command))
    sent = [call.args[0] for call in robot._async_deliver_command.await_args_list]
    assert sent[:-1] == ([{"2": False}] if stops else [])
    assert "124" in sent[-1]
    assert [call.args[0] for call in sleep.await_args_list] == waits


# ── Status ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("model", "dps", "status"),
    [
        ("T2261", {"15": "Running", "5": "fast_mapping"}, "Mapping"),
        ("T2261", {"15": "Running", "5": "auto"}, "Running"),
        ("T2261", {"15": "Recharge", "5": "fast_mapping"}, "Recharge"),
        ("T2266", {"15": "Running", "5": "fast_mapping"}, "Running"),
    ],
)
def test_a_mapping_run_is_named(model, dps, status):
    state, _ = update_state_legacy(VacuumState(device_model=model), dps)
    assert state.task_status == status


def test_the_work_mode_may_come_first():
    state, _ = update_state_legacy(VacuumState(device_model="T2261"), {"5": "fast_mapping"})
    state, _ = update_state_legacy(state, {"15": "Running"})
    assert (state.activity, state.task_status) == ("cleaning", "Mapping")


# ── Cloud layers ────────────────────────────────────────────────────


async def with_layers(make_robot, layers, model="T2261"):
    robot, stream = await loaded(make_robot, model)
    robot._map_storage.async_map_layers = AsyncMock(return_value=layers)
    await robot.async_refresh_legacy_map()
    return robot, stream


def names_of(robot):
    return [room["name"] for room in robot.data.rooms]


_LAYERS = {
    tm.MMI_ROOM_NAME: _NAMES,
    tm.MMI_FORBIDDEN_ZONES: _record(*_ZONE),
    tm.MMI_VIRTUAL_WALL: _record(*_WALL),
    tm.MMI_BAN_MOP_ZONES: _record(*_ZONE),
    tm.MMI_POSE: _record(100, 50, 0),
    tm.MMI_CUSTOM_ROOM: custom((1, 2, 3, 2)),
}


@pytest.mark.asyncio
async def test_cloud_layers_are_shown_and_never_saved_over(make_robot):
    robot, _ = await with_layers(make_robot, _LAYERS)
    assert names_of(robot) == ["Attic", "Barn"]
    assert len(robot._map_data.forbidden_zones) == len(robot._map_data.virtual_walls) == 1
    assert robot._robot_pixel == pytest.approx((16.4, 16.8))
    # A save replaces what the robot stores, and only the robot can tell that.
    assert robot._live_layers.known == set()
    assert robot.nogo_zones_supported is False
    assert robot.legacy_room_config_supported is False
    assert len(robot._map_data.ban_mop_zones) == 1 and robot._map_data.dock_pixel is not None


@pytest.mark.asyncio
async def test_the_robots_own_word_beats_the_cloud(make_robot):
    robot, stream = await loaded(make_robot)
    burst(stream, names=_NAMES, dock=_DOCK)
    robot._on_legacy_pose(0, 0, 0)
    pose = robot._robot_pixel
    robot._map_storage.async_map_layers = AsyncMock(
        return_value={**_LAYERS, tm.MMI_ROOM_NAME: _OTHER_NAMES}
    )
    await robot.async_refresh_legacy_map()
    assert names_of(robot) == ["Attic", "Barn"]
    assert robot._map_data.forbidden_zones == []
    assert robot._robot_pixel == pose
    # The burst said that no room has settings of its own.
    assert [room["fan_speed"] for room in robot.data.rooms] == [-1, -1]


@pytest.mark.asyncio
async def test_a_live_zone_outlives_the_cloud_copy_it_replaced(make_robot):
    robot, stream = await with_layers(make_robot, {tm.MMI_FORBIDDEN_ZONES: _record(*_ZONE)})
    push(stream, tm.MMI_FORBIDDEN_ZONES, _record(*_ZONE))
    robot._map_storage.async_map_layers = AsyncMock(return_value={tm.MMI_FORBIDDEN_ZONES: b""})
    await robot.async_refresh_legacy_map()
    assert len(robot._map_data.forbidden_zones) == 1


@pytest.mark.asyncio
async def test_an_empty_burst_beats_what_the_cloud_gave_before(make_robot):
    zones = {tm.MMI_FORBIDDEN_ZONES: _record(*_ZONE)}
    robot, stream = await with_layers(make_robot, zones)
    burst(stream, dock=_DOCK)
    robot._live_layers.forget()
    await robot.async_refresh_legacy_map()
    assert robot._map_data.forbidden_zones == []


@pytest.mark.asyncio
async def test_a_newer_cloud_copy_replaces_an_older_one_until_the_robot_speaks(make_robot):
    robot, stream = await with_layers(make_robot, {tm.MMI_ROOM_NAME: _NAMES})
    robot._map_storage.async_map_layers.return_value = {tm.MMI_ROOM_NAME: _OTHER_NAMES}
    await robot.async_refresh_legacy_map()
    assert names_of(robot) == ["Loft", "Shed"]
    push(stream, tm.MMI_ROOM_NAME, _NAMES)
    await robot.async_refresh_legacy_map()
    assert names_of(robot) == ["Attic", "Barn"]


@pytest.mark.asyncio
async def test_where_a_layer_came_from_survives_a_restart(make_robot):
    robot, _ = await with_layers(make_robot, {tm.MMI_ROOM_NAME: _NAMES})
    again = await restarted(make_robot, robot)
    assert names_of(again) == ["Attic", "Barn"]
    assert again._cloud_channels == {tm.MMI_ROOM_NAME}
    assert again._map_data.y_up


@pytest.mark.asyncio
async def test_only_the_x8_asks_for_cloud_layers(make_robot):
    robot, _ = await with_layers(make_robot, _LAYERS, "T2266")
    robot._map_storage.async_map_layers.assert_not_called()


# ── Per-room settings and the cloud record ──────────────────────────


def device_info(timing):
    info = DeviceInfo()
    info.proto_info.timing.version = timing
    info.product_name = "x8"
    body = info.SerializeToString()
    return base64.b64encode(bytes([len(body)]) + body).decode()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("record", "offered"),
    [({}, False), ({"169": device_info(0)}, False), ({"169": device_info(1)}, True),
     ({"169": "?"}, False)],
    ids=["no field", "version 0", "version 1", "not readable"],
)
async def test_room_settings_follow_the_timing_version(make_robot, record, offered):
    robot, stream = await loaded(make_robot)
    robot._timing_version = 0
    burst(stream, dock=_DOCK)
    robot._read_x8_record(record)
    assert robot.room_settings_supported is offered
    assert robot.legacy_room_config_supported is offered
    if not offered:
        with pytest.raises(HomeAssistantError, match="no suction, water or repeat"):
            await robot.async_set_room_configs({0: {"fan_speed": "Max"}})
        robot.async_send_command.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "passes"),
    [
        ({"room_ids": [0, 1]}, 1),
        ({"room_ids": [0, 1], "clean_times": 2}, 2),
        ({"rooms": [{"id": 0, "clean_times": 2}, {"id": 1, "clean_times": 2}]}, 2),
        ({"rooms": [{"id": 0}, {"id": 1}]}, 1),
        ({"rooms": [{"id": 0, "clean_times": 2}, {"id": 1}]}, None),
        ({"room_ids": [0], "fan_speed": "Max"}, None),
        ({"rooms": [{"id": 0, "water_level": "High"}]}, None),
    ],
)
async def test_a_room_clean_takes_one_count_for_all_rooms(make_robot, params, passes):
    robot, _ = await loaded(make_robot)
    robot._timing_version = 0
    vacuum = RoboVacMQTTEntity(robot, None)
    if passes is None:
        with pytest.raises(ServiceValidationError, match="one clean_times for all rooms"):
            await vacuum.async_send_command("room_clean", params)
        robot.async_send_command.assert_not_called()
        return
    await vacuum.async_send_command("room_clean", params)
    (command,) = robot.async_send_command.await_args.args
    assert method_of(command) == "selectRoomsClean"
    ids = params.get("room_ids") or [room["id"] for room in params["rooms"]]
    assert _decode_raw_json(command["124"])["data"] == {"roomIds": ids, "cleanTimes": passes}


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [0, 1])
async def test_the_card_gets_room_options_only_where_they_exist(make_robot, version):
    robot, _ = await loaded(make_robot)
    robot._timing_version = version
    options = RoboVacMQTTEntity(robot, None).extra_state_attributes["room_clean_options"]
    assert bool(options) is bool(version)


@pytest.mark.asyncio
async def test_a_cloud_poll_reads_the_record(make_robot):
    robot, _ = await loaded(make_robot)
    robot._timing_version = 0
    robot.connection_type = "cloud"
    robot.eufy_login.getCloudDevice.return_value = {"104": 90, "169": device_info(2)}
    await robot._async_update_data()
    assert robot.room_settings_supported


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [0, 1])
async def test_the_room_select_lists_settings_only_where_they_exist(make_robot, version):
    robot, _ = await loaded(make_robot)
    robot._timing_version = version
    assert bool(RoomSelectEntity(robot).extra_state_attributes) is bool(version)


def test_other_robots_keep_their_room_settings(make_robot):
    robot = make_robot("T2266")
    robot._timing_version = 0
    assert robot.room_settings_supported


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "form", "keys"),
    [
        (None, "missing", "not readable"),
        (json.dumps({"consumable": {"duration": {"SB": 5, "RB": 7}}}), "str[48]", ["RB", "SB"]),
        (json.dumps({"consumable": "x"}), "str[19]", "not readable"),
        (json.dumps({"consumable": {"duration": [1]}}), "str[33]", "not readable"),
        (7, "int[1]", "not readable"),
    ],
)
async def test_the_cloud_record_is_described_without_its_values(make_robot, value, form, keys):
    robot = make_robot("T2261")
    robot.eufy_login.getCloudDevice.return_value = {
        "104": 90, "secret": "s3cret", **({} if value is None else {"116": value})
    }
    await robot._async_read_cloud_only()
    assert robot.cloud_record["consumables_field"] == "116"
    assert (robot.cloud_record["consumables"], robot.cloud_record["consumables_keys"]) == (
        form, keys
    )
    assert "s3cret" not in str(robot.cloud_record)


async def diagnostics_of(robot):
    entry = MagicMock(entry_id="entry", data={})
    robot.hass.data = {"robovac_mqtt": {"entry": {"coordinators": [robot]}}}
    return (await async_get_config_entry_diagnostics(robot.hass, entry))["devices"][0]


@pytest.mark.asyncio
async def test_diagnostics_describe_the_datapoints_and_hold_no_value(make_robot):
    robot, _ = await with_layers(make_robot, _LAYERS)
    robot.tuya_schema = {
        "5": {"code": "mode", "mode": "rw", "type": "enum", "range": ["auto", "room"]}
    }
    robot.data.raw_dps = {"5": "s3cret-value", "104": 90}
    wear = json.dumps({"consumable": {"duration": {"SB": 4242, "my home": 1}}})
    robot.eufy_login.getCloudDevice.return_value = {
        "116": wear, "169": device_info(3), "170": "s3cret-value"
    }
    await robot._async_read_cloud_only()

    shown = await diagnostics_of(robot)
    assert shown["datapoints"] == robot.tuya_schema
    assert shown["reported_datapoints"] == ["104", "116", "5"]
    assert shown["cloud_record"] == {
        "fields": ["116", "169", "170"], "consumables_field": "116",
        "consumables": f"str[{len(wear)}]", "consumables_keys": ["?", "SB"],
        "timing_version": 3,
    }
    assert shown["cloud_layers"] == {
        str(channel): len(body) for channel, body in _LAYERS.items()
    }
    text = json.dumps(shown)
    for private in ("s3cret", "4242", "my home", "Attic", "Barn"):
        assert private not in text


@pytest.mark.asyncio
async def test_diagnostics_tell_unread_from_empty(make_robot):
    robot = make_robot("T2261")
    before = await diagnostics_of(robot)
    assert (before["cloud_record"], before["cloud_layers"]) == (None, None)
    robot._map_storage = MagicMock(async_map_layers=AsyncMock(return_value={}))
    await robot._async_read_cloud_layers()
    assert (await diagnostics_of(robot))["cloud_layers"] == {}


@pytest.mark.asyncio
async def test_diagnostics_show_the_latest_record(make_robot):
    robot = make_robot("T2261")
    robot._read_x8_record({"104": 90})
    robot._read_x8_record({"104": 90, "116": "{}"})
    assert (await diagnostics_of(robot))["cloud_record"]["fields"] == ["104", "116"]

# ── Edges ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_position_on_the_edge_stays_on_the_map(make_robot):
    robot, _ = await loaded(make_robot)
    robot._on_legacy_pose(-64 + 399, -128 + 1, 0)
    px, py = robot._robot_pixel
    assert (px, py) == (39, 0)
    assert robot.current_room()[0] == 0


@pytest.mark.asyncio
async def test_a_grown_map_without_a_dock_places_the_trail_from_raw(make_robot):
    robot, _ = await loaded(make_robot)
    robot._robot_trail_raw.extend([(0, 0, 0), (50, 0, 1)])
    robot._robot_trail, robot._robot_trail_types = [(1.0, 1.0)], [0]
    grown = old_header_blob([b"\x00" * 45] * 43, origin=(-114, -158))
    grown = grown[:12] + b"\xff\xf6\xff\xf6" + grown[16:]
    robot._set_map_data(map_data_from_tuya_map(parse_map_blob(grown, y_up=True)))
    assert robot._robot_trail == [pytest.approx((11.4, 14.8)), pytest.approx((16.4, 14.8))]
    assert robot._robot_trail_types == [0, 1]


@pytest.mark.asyncio
async def test_a_restart_during_a_clean_places_the_trail_without_a_dock(make_robot):
    robot, _ = await loaded(make_robot)
    robot._map_data.dock_pixel = robot._dock_pixel = None
    robot._robot_trail, robot._robot_trail_raw = [(1.0, 1.0)], [(0, 0, 0), (50, 0, 1)]
    stored = json.loads(json.dumps(robot._map_state_doc()))
    again = make_robot("T2261")
    again.data.activity = "cleaning"
    again._async_store_doc = AsyncMock(return_value=stored)
    await again.async_load_storage()
    assert again._robot_trail == [pytest.approx((6.4, 11.8)), pytest.approx((11.4, 11.8))]


@pytest.mark.asyncio
async def test_a_robot_closed_while_the_cloud_answers_changes_nothing(make_robot):
    robot, _ = await loaded(make_robot)

    async def layers(_device_id):
        robot._closing = True
        return _LAYERS

    robot._map_storage.async_map_layers = layers
    await robot.async_refresh_legacy_map()
    assert names_of(robot) == ["Room 0", "Room 1"]
    assert robot._map_data.forbidden_zones == []
    assert robot._cloud_channels == set()


@pytest.mark.asyncio
async def test_an_unreadable_device_info_keeps_the_known_version(make_robot):
    robot = make_robot("T2261")
    robot._read_x8_record({"169": device_info(1)})
    robot._read_x8_record({"169": "?"})
    robot._read_x8_record({"104": 90})
    assert robot.room_settings_supported
    robot._read_x8_record({"169": device_info(0)})
    assert not robot.room_settings_supported


# ── Saves and other models ──────────────────────────────────────────


def _file_of(map_id):
    parsed = parse_map_blob(
        old_header_blob([b"\x00" * 40] * 20 + [b"\x04" * 40] * 20, origin=(-64, -128)),
        y_up=True,
    )
    parsed.map_id = map_id
    return parsed


@pytest.mark.asyncio
@pytest.mark.parametrize("layer", [{tm.MMI_ROOM_NAME: _NAMES}, {tm.MMI_CUSTOM_ROOMS_ENABLED: b"\x02\x08\x01"}])
async def test_a_cloud_copy_does_not_carry_room_settings_to_another_map(make_robot, layer):
    robot, stream = await loaded(make_robot)
    burst(stream, custom=custom((1, 2, 3, 2)), dock=_DOCK)
    robot._legacy_rooms_ts = 1000.0
    robot.data.activity, robot._clean_started_ts = "cleaning", 2000.0
    robot._map_storage.async_map_layers = AsyncMock(return_value=layer)
    for map_id in (7, 8):
        robot._map_storage.async_fetch_map = AsyncMock(return_value=_file_of(map_id))
        assert await robot.async_refresh_legacy_map()
    assert tm.MMI_CUSTOM_ROOM not in robot._live_layers.known
    assert robot.legacy_room_config_supported is False


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["start_auto", "clean_spot"])
async def test_a_clean_does_not_hide_an_edit_made_in_the_app(make_robot, command):
    robot, stream = await loaded(make_robot)
    burst(stream, dock=_DOCK)
    record = {"124": json.dumps({"method": "autoClean", "timestamp": 1})}
    robot._handle_dps(dict(record))
    record["124"] = json.dumps({"method": "setNogoZones", "timestamp": 2})

    async def read(_device_id, force=False):
        return dict(record)

    async def send(_device_id, sent):
        record.update(sent)

    robot.connection_type = "cloud"
    robot.eufy_login.getCloudDevice, robot.eufy_login.sendCloudCommand = read, send
    await EufyCleanCoordinator.async_send_command(robot, robot.build_device_command(command))
    with pytest.raises(HomeAssistantError):
        await robot.async_set_nogo_zones(add_walls=[(0.1, 0.1, 0.2, 0.2)])


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["T2266", "T2276", "T2261EV"])
async def test_a_file_without_magic_keeps_the_t2266_frame_on_other_models(make_robot, model):
    robot, _ = await loaded(make_robot, model)
    assert robot._map_data.y_up is False


@pytest.mark.asyncio
@pytest.mark.parametrize("activity", ["returning", "cleaning"])
async def test_a_mapping_run_waits_after_the_stop(make_robot, activity):
    """DeviceControlBusiness.stateConfirm: stopClean, 500 ms, quickMapping."""
    robot = make_robot("T2261")
    robot.data.activity = activity
    robot._async_deliver_command = AsyncMock()
    with patch(f"{_MOD}.asyncio.sleep", AsyncMock()) as sleep:
        await EufyCleanCoordinator.async_send_command(
            robot, robot.build_device_command("fast_mapping")
        )
    sent = [call.args[0] for call in robot._async_deliver_command.await_args_list]
    assert (sent[0], len(sent)) == ({"2": False}, 2)
    sleep.assert_awaited_once_with(0.5)


@pytest.mark.asyncio
async def test_a_newer_file_without_zones_does_not_erase_the_known_ones(make_robot):
    robot, stream = await loaded(make_robot)
    burst(stream, zones=_record(*_ZONE), dock=_DOCK)
    robot._map_storage.last_map_version = "99999999999:x/1-show_map_7"
    robot._map_storage.async_fetch_map = AsyncMock(return_value=_file_of(7))
    assert await robot.async_refresh_legacy_map()
    assert robot.nogo_zones_supported
    assert len(robot._map_data.forbidden_zones) == 1


async def sending(make_robot, activity, failing=()):
    """A robot whose sends are recorded; those holding a key of ``failing`` fail."""
    robot = make_robot("T2261")
    robot.data.activity = activity
    sent = []

    async def deliver(command, *, wait):
        sent.append(command)
        if set(failing) & set(command):
            raise HomeAssistantError("refused")

    robot._async_deliver_command = deliver
    return robot, sent


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["start_auto", "fast_mapping"])
async def test_without_the_cloud_a_returning_robot_is_not_stopped(make_robot, command):
    robot, sent = await sending(make_robot, "returning")
    robot.eufy_login.getCloudDevice = AsyncMock(side_effect=OSError)
    with pytest.raises(HomeAssistantError, match="does not answer"):
        await EufyCleanCoordinator.async_send_command(robot, robot.build_device_command(command))
    assert sent == []
    assert robot._own_map_operations == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("activity", "failing", "after"),
    [
        ("returning", ("124",), [{"101": True}]),
        ("returning", ("124", "101"), [{"101": True}]),
        ("cleaning", ("124",), []),
    ],
)
async def test_a_robot_stopped_for_nothing_goes_home(make_robot, activity, failing, after):
    robot, sent = await sending(make_robot, activity, failing)
    with (
        patch(f"{_MOD}.asyncio.sleep", AsyncMock()),
        pytest.raises(HomeAssistantError, match="refused"),
    ):
        await EufyCleanCoordinator.async_send_command(
            robot, robot.build_device_command("fast_mapping")
        )
    assert sent[0] == {"2": False}
    assert "124" in sent[1]
    assert sent[2:] == after


@pytest.mark.asyncio
async def test_without_the_cloud_a_clean_makes_the_zones_unknown(make_robot):
    robot, stream = await loaded(make_robot)
    burst(stream, dock=_DOCK)
    robot._async_deliver_command = AsyncMock()
    robot.eufy_login.getCloudDevice = AsyncMock(side_effect=OSError)
    await EufyCleanCoordinator.async_send_command(robot, robot.build_device_command("start_auto"))
    robot._async_deliver_command.assert_awaited_once()
    assert robot._live_layers.known == set()


@pytest.mark.asyncio
async def test_the_cloud_adds_no_room_that_is_not_on_the_map(make_robot):
    stray = b"\x05\x08\x05\x12\x01X"
    robot, _ = await with_layers(
        make_robot,
        {tm.MMI_ROOM_NAME: _NAMES + stray, tm.MMI_CUSTOM_ROOM: custom((1, 2, 3, 2), (5, 2, 3, 2))},
    )
    assert names_of(robot) == ["Attic", "Barn"]


@pytest.mark.asyncio
async def test_a_zone_the_cloud_no_longer_has_disappears(make_robot):
    robot, _ = await with_layers(make_robot, _LAYERS)
    robot._map_storage.async_map_layers.return_value = {
        tm.MMI_FORBIDDEN_ZONES: b"", tm.MMI_CUSTOM_ROOM: b""
    }
    await robot.async_refresh_legacy_map()
    assert robot._map_data.forbidden_zones == []
    assert tm.MMI_FORBIDDEN_ZONES in robot._cloud_channels
    assert [room["fan_speed"] for room in robot.data.rooms] == [-1, -1]
    # Not answered is not the same as empty.
    assert len(robot._map_data.virtual_walls) == 1


@pytest.mark.asyncio
async def test_an_empty_cloud_layer_leaves_what_the_robot_told(make_robot):
    robot, stream = await loaded(make_robot)
    burst(stream, zones=_record(*_ZONE), dock=_DOCK)
    robot._map_storage.async_map_layers = AsyncMock(return_value={tm.MMI_FORBIDDEN_ZONES: b""})
    await robot.async_refresh_legacy_map()
    assert len(robot._map_data.forbidden_zones) == 1


@pytest.mark.asyncio
async def test_the_cleaning_order_does_not_hide_the_cloud_settings(make_robot):
    robot, _ = await loaded(make_robot)
    robot._remember_legacy_room_custom({0: {"id": 0, "clean_order": 1}})
    robot._map_storage.async_map_layers = AsyncMock(
        return_value={tm.MMI_CUSTOM_ROOM: custom((0, 2, 3, 2))}
    )
    await robot.async_refresh_legacy_map()
    assert robot.data.rooms[0]["fan_speed"] >= 0


@pytest.mark.asyncio
async def test_slow_cloud_layers_hold_up_nothing(make_robot):
    robot, _ = await loaded(make_robot)
    asked, answer = asyncio.Event(), asyncio.Event()

    async def slow(_device_id):
        asked.set()
        await answer.wait()
        return {tm.MMI_ROOM_NAME: _OTHER_NAMES}

    robot._rerender_map.reset_mock()
    robot._map_storage.async_map_layers = slow
    first = asyncio.create_task(robot.async_refresh_legacy_map())
    await asked.wait()
    robot._rerender_map.assert_called()
    robot._map_storage.async_map_layers = AsyncMock(return_value={tm.MMI_ROOM_NAME: _NAMES})
    assert await robot.async_refresh_legacy_map()
    answer.set()
    assert await first
    # The older answer came last and is not used.
    assert names_of(robot) == ["Attic", "Barn"]


@pytest.mark.asyncio
async def test_cloud_layers_of_the_previous_map_are_not_used(make_robot):
    robot, _ = await loaded(make_robot)

    async def layers(_device_id):
        robot._blob_map_id = 8
        return _LAYERS

    robot._map_storage.async_map_layers = layers
    await robot.async_refresh_legacy_map()
    assert names_of(robot) == ["Room 0", "Room 1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("file_row", "room"), [(0, 0), (19, 0), (20, 1), (39, 1)])
async def test_the_current_room_is_the_one_under_the_robot(make_robot, file_row, room):
    robot, _ = await loaded(make_robot)
    robot._on_legacy_pose(-64 + 125, -128 + file_row * 10 + 5, 0)
    assert robot.current_room()[0] == room


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "kept"), [("T2261", False), ("T2261EV", True), ("T2266", True)])
async def test_a_map_stored_in_the_other_frame_is_read_again(make_robot, model, kept):
    robot, _ = await loaded(make_robot, model)
    robot._map_data.y_up, robot._map_version = False, "1:x"
    stored = json.loads(json.dumps(robot._map_state_doc()))
    again = make_robot(model)
    again._async_store_doc = AsyncMock(return_value=stored)
    await again.async_load_storage()
    assert (again._map_version == "1:x") is kept


@pytest.mark.asyncio
async def test_another_map_shows_no_zone_from_the_cloud_copy_of_the_last(make_robot):
    robot, _ = await with_layers(make_robot, _LAYERS)
    assert robot._map_data.forbidden_zones
    robot.data.activity, robot._clean_started_ts = "cleaning", 1.0
    robot._map_storage.async_fetch_map = AsyncMock(return_value=_file_of(8))
    robot._map_storage.async_map_layers.return_value = {}
    assert await robot.async_refresh_legacy_map()
    assert robot._map_data.forbidden_zones == []
    assert robot._cloud_channels == set()


@pytest.mark.asyncio
async def test_a_newer_file_without_settings_keeps_the_known_ones(make_robot):
    robot, stream = await loaded(make_robot)
    burst(stream, custom=custom((1, 2, 3, 2)), dock=_DOCK)
    before = robot.data.rooms[1]["fan_speed"]
    assert before >= 0
    robot._map_storage.last_map_version = "99999999999:x/1-show_map_7"
    robot._map_storage.async_fetch_map = AsyncMock(return_value=_file_of(7))
    assert await robot.async_refresh_legacy_map()
    assert robot.data.rooms[1]["fan_speed"] == before


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "top"), [("T2261", 1), ("T2266", 1), ("T2261EV", 0)])
async def test_the_first_row_of_the_file_is_at_the_top_on_ev_models_only(make_robot, model, top):
    robot, _ = await loaded(make_robot, model)
    assert robot._map_data.room_id_at_normalized(0.5, 0.01) == top

# ── Another map, unread edits, the picture ──────────────────────────


async def _new_map_during_a_clean(robot, *reads):
    """Refreshes during a clean: pairs of map id and cloud layers."""
    for map_id, layers in reads:
        robot._map_storage.async_map_layers = AsyncMock(return_value=layers)
        robot._map_storage.async_fetch_map = AsyncMock(return_value=_file_of(map_id))
        assert await robot.async_refresh_legacy_map()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("channel", "body"), [(tm.MMI_ROOM_NAME, _NAMES), (tm.MMI_CUSTOM_ROOMS_ENABLED, b"\x02\x08\x01")]
)
@pytest.mark.parametrize("source", ["cloud, then empty", "robot"])
async def test_no_room_settings_reach_another_map(make_robot, channel, body, source):
    robot, stream = await loaded(make_robot)
    burst(stream, custom=custom((1, 2, 3, 2)), dock=_DOCK)
    robot.data.activity, robot._clean_started_ts = "cleaning", time.time()
    if source == "robot":
        push(stream, channel, body)
        await _new_map_during_a_clean(robot, (8, {}))
    else:
        await _new_map_during_a_clean(robot, (7, {channel: body}), (7, {channel: b""}), (8, {}))
    assert tm.MMI_CUSTOM_ROOM not in robot._live_layers.known
    assert [room["fan_speed"] for room in robot.data.rooms] == [-1, -1]
    assert await robot.async_set_room_configs({0: {"fan_speed": "Max"}}) is False
    robot.async_send_command.assert_not_called()


@pytest.mark.asyncio
async def test_settings_the_robot_sent_in_this_clean_stay(make_robot):
    robot, stream = await loaded(make_robot)
    robot.data.activity, robot._clean_started_ts = "cleaning", time.time() - 1
    burst(stream, custom=custom((1, 2, 3, 2)), dock=_DOCK)
    await _new_map_during_a_clean(robot, (8, {}))
    assert robot.legacy_room_config_supported
    assert robot.data.rooms[1]["fan_speed"] >= 0


@pytest.mark.asyncio
async def test_the_cloud_is_used_again_after_an_empty_answer(make_robot):
    settings = {tm.MMI_CUSTOM_ROOM: custom((0, 2, 3, 2))}
    robot, _ = await with_layers(make_robot, {tm.MMI_ROOM_NAME: _NAMES, **settings})
    robot._map_storage.async_map_layers.return_value = {
        tm.MMI_ROOM_NAME: b"", tm.MMI_CUSTOM_ROOM: b""
    }
    await robot.async_refresh_legacy_map()
    robot._map_storage.async_map_layers.return_value = {tm.MMI_ROOM_NAME: _OTHER_NAMES, **settings}
    await robot.async_refresh_legacy_map()
    assert names_of(robot) == ["Loft", "Shed"]
    assert robot.data.rooms[0]["fan_speed"] >= 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "fields"),
    [
        ("set_custom_clean", {"map_id": 7, "active": True}),
        ("set_room_custom", {"map_id": 7, "complete": True, "room_config": [
            {"room_id": 1, "fan_speed": "Max", "water_level": "High", "clean_times": 1}]}),
    ],
)
async def test_a_raw_room_command_does_not_hide_an_edit(make_robot, command, fields):
    robot, stream = await loaded(make_robot)
    burst(stream, dock=_DOCK)
    robot._handle_dps({"124": json.dumps({"method": "autoClean", "timestamp": 1})})
    robot.eufy_login.getCloudDevice = AsyncMock(
        return_value={"124": json.dumps({"method": "setNogoZones", "timestamp": 2})}
    )
    robot._async_deliver_command = AsyncMock()
    await EufyCleanCoordinator.async_send_command(
        robot, robot.build_device_command(command, **fields)
    )
    robot._async_deliver_command.assert_awaited_once()
    assert not robot.nogo_zones_supported


async def on_map_seven(make_robot):
    """A robot that told its zones for map 7, and whose downloads are held back."""
    robot, stream = await loaded(make_robot)
    robot._storage_loaded = True
    burst(stream, zones=_record(*_ZONE), dock=_DOCK)
    robot._handle_dps(operation("autoClean", 1))
    robot._spawn = MagicMock(side_effect=lambda coro, _name: coro.close())
    return robot, stream


def operation(method, stamp, result="O"):
    return {"124": json.dumps({"method": method, "result": result, "timestamp": stamp})}


async def refused(robot, dps, match):
    robot.eufy_login.getCloudDevice = AsyncMock(return_value=dps)
    with pytest.raises(HomeAssistantError, match=match):
        await robot.async_set_nogo_zones(add_walls=[(0.1, 0.1, 0.2, 0.2)])
    robot.async_send_command.assert_not_called()


@pytest.mark.asyncio
async def test_a_map_change_seen_before_a_save_refuses_it(make_robot):
    robot, _ = await on_map_seven(make_robot)
    await refused(robot, operation("loadMap", 2), "changed in the")


@pytest.mark.asyncio
async def test_no_save_while_the_file_of_the_new_map_is_missing(make_robot):
    robot, stream = await on_map_seven(make_robot)
    robot._handle_dps(operation("loadMap", 2))
    robot._spawn.assert_called_once()
    burst(stream, dock=_DOCK)
    assert robot.nogo_zones_supported
    # A late file of the old map changes nothing.
    robot._map_storage.async_fetch_map = AsyncMock(return_value=_file_of(7))
    assert await robot.async_refresh_legacy_map()
    await refused(robot, operation("loadMap", 2), "another map")
    robot._map_storage.async_fetch_map = AsyncMock(return_value=_file_of(8))
    assert await robot.async_refresh_legacy_map()
    assert not robot._map_switched


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [None, "99999999999:x/1-show_map_7"])
@pytest.mark.parametrize(("found", "switched"), [(True, False), (False, True)])
async def test_the_file_stored_after_a_clean_is_the_loaded_map(
    make_robot, found, switched, listed
):
    """Loading another map and the first one again ends on the same id."""
    robot, _ = await on_map_seven(make_robot)
    robot._handle_dps(operation("loadMap", 2))
    robot._handle_dps(operation("loadMap", 3))
    with patch(f"{_MOD}.async_call_later", return_value=MagicMock()):
        robot._handle_dps({"15": "Running"})
        robot._schedule_legacy_map_freshness_checks()
    robot._map_storage.async_map_version = AsyncMock(return_value=listed)
    robot._map_storage.async_fetch_map = AsyncMock(return_value=_file_of(7) if found else None)
    await robot._async_legacy_map_freshness()
    assert robot._map_switched is switched


@pytest.mark.asyncio
async def test_a_map_change_counts_once(make_robot):
    robot, _ = await on_map_seven(make_robot)
    robot._handle_dps(operation("loadMap", 2))
    robot._map_storage.async_fetch_map = AsyncMock(return_value=_file_of(8))
    assert await robot.async_refresh_legacy_map()
    robot._handle_dps(operation("autoClean", 3))
    assert not robot._map_switched
    assert [call.args[1] for call in robot._spawn.call_args_list].count("map_refresh") == 1


@pytest.mark.asyncio
async def test_a_refused_map_change_is_none(make_robot):
    robot, _ = await on_map_seven(make_robot)
    robot._handle_dps(operation("loadMap", 2, "F"))
    assert not robot._map_switched
    robot._spawn.assert_not_called()


@pytest.mark.asyncio
async def test_a_map_change_with_layers_in_the_file_needs_no_guard(make_robot):
    robot, _ = await on_map_seven(make_robot)
    robot._map_has_layers = True
    robot._handle_dps(operation("loadMap", 2))
    assert not robot._map_switched


# ── Faults and suction ──────────────────────────────────────────────


@pytest.mark.parametrize("model", ["T2261", "T2262EV"])
@pytest.mark.parametrize("status", ["standby", "Sleeping", "Locating"])
def test_a_fault_of_a_standing_x8_is_shown(model, status):
    state, _ = update_state_legacy(VacuumState(device_model=model), {"15": status, "106": 3})
    assert state.activity == "error"
    state, _ = update_state_legacy(state, {"104": 80})
    assert state.activity == "error"
    state, _ = update_state_legacy(state, {"106": 0})
    assert state.activity == {"Locating": "cleaning"}.get(status, "idle")


@pytest.mark.parametrize(
    ("model", "status", "activity"),
    [("T2261", "Running", "cleaning"), ("T2261", "Charging", "docked"), ("T2266", "standby", "idle")],
)
def test_other_states_with_an_error_code_stay(model, status, activity):
    state, _ = update_state_legacy(VacuumState(device_model=model), {"15": status, "106": 3})
    assert state.activity == activity


@pytest.mark.parametrize(("dps_id", "shown"), [("101", "docked"), ("131", "idle")])
def test_homing_and_manual_driving_hide_a_fault(dps_id, shown):
    state = VacuumState(device_model="T2261")
    state, _ = update_state_legacy(state, {"15": "standby", "106": 3})
    state, _ = update_state_legacy(state, {dps_id: True})
    assert state.activity == shown
    state, _ = update_state_legacy(state, {dps_id: False})
    assert state.activity == "error"


@pytest.mark.parametrize("model", ["T2261", "T2262EV"])
@pytest.mark.parametrize("status", ["standby", "Sleeping"])
def test_a_standing_x8_that_was_sent_home_is_docked(model, status):
    state, _ = update_state_legacy(VacuumState(device_model=model), {"15": status, "101": True})
    assert (state.activity, state.charging) == ("docked", False)
    state, _ = update_state_legacy(state, {"104": 80})
    assert state.activity == "docked"
    state, _ = update_state_legacy(state, {"101": False})
    assert state.activity == "idle"


@pytest.mark.parametrize(
    ("model", "dps", "activity"),
    [
        ("T2261", {"15": "Running", "101": True}, "cleaning"),
        ("T2261", {"15": "Recharge", "101": True}, "returning"),
        ("T2261", {"15": "Locating", "101": True}, "cleaning"),
        ("T2261", {"15": "standby", "101": True, "131": True}, "idle"),
        ("T2261", {"15": "standby"}, "idle"),
        ("T2266", {"15": "standby", "101": True}, "idle"),
    ],
)
def test_other_states_of_a_robot_sent_home_stay(model, dps, activity):
    state, _ = update_state_legacy(VacuumState(device_model=model), dps)
    assert state.activity == activity


def test_a_fault_that_comes_later_is_shown():
    state, _ = update_state_legacy(VacuumState(device_model="T2261"), {"15": "standby"})
    state, _ = update_state_legacy(state, {"106": 3})
    assert state.activity == "error"
    state, _ = update_state_legacy(state, {"15": "Running", "106": 0})
    assert state.activity == "cleaning"


@pytest.mark.parametrize(
    ("model", "speeds"),
    [("T2261", ["Max", "Turbo", "Standard", "Quiet"]),
     ("T2266", ["Max", "Turbo", "Standard", "Quiet", "speed5", "speed6"])],
)
def test_an_x8_offers_the_suction_levels_of_the_app(make_robot, model, speeds):
    robot = make_robot(model)
    declared = ["Max", "Turbo", "Standard", "Quiet", "speed5", "speed6"]
    robot.tuya_schema = {"102": {"code": "CleanSpeed", "type": "Enum", "range": declared}}
    assert robot.legacy_fan_speeds == speeds


@pytest.mark.asyncio
async def test_names_from_the_cloud_reach_the_picture(make_robot):
    robot, _ = await loaded(make_robot)
    drawn = []
    robot._rerender_map = lambda: drawn.append(dict(robot._map_data.room_names))
    robot._map_storage.async_map_layers = AsyncMock(return_value={tm.MMI_ROOM_NAME: _NAMES})
    await robot.async_refresh_legacy_map()
    assert drawn[-1] == {0: "Attic", 1: "Barn"}


@pytest.mark.asyncio
async def test_a_zone_gone_from_the_cloud_does_not_come_back(make_robot):
    robot, _ = await with_layers(make_robot, _LAYERS)
    robot._map_storage.async_map_layers.return_value = {tm.MMI_FORBIDDEN_ZONES: b""}
    await robot.async_refresh_legacy_map()
    robot._map_storage.async_map_layers.return_value = {}
    await robot.async_refresh_legacy_map()
    assert robot._map_data.forbidden_zones == []


@pytest.mark.asyncio
async def test_a_zone_gone_from_the_cloud_leaves_the_picture(make_robot):
    robot, _ = await with_layers(make_robot, _LAYERS)
    drawn = []
    robot._rerender_map = lambda: drawn.append(len(robot._map_data.forbidden_zones))
    robot._map_storage.async_map_layers.return_value = {tm.MMI_FORBIDDEN_ZONES: b""}
    await robot.async_refresh_legacy_map()
    assert drawn[-1] == 0


@pytest.mark.asyncio
async def test_a_robot_that_reports_the_stop_still_goes_home(make_robot):
    robot, sent = await sending(make_robot, "returning", ("124",))

    async def stopped(_seconds):
        robot.data.activity = "idle"

    with patch(f"{_MOD}.asyncio.sleep", stopped), pytest.raises(HomeAssistantError):
        await EufyCleanCoordinator.async_send_command(
            robot, robot.build_device_command("start_auto")
        )
    assert sent[-1] == {"101": True}


@pytest.mark.asyncio
async def test_a_failed_download_asks_for_no_layers(make_robot):
    robot, _ = await with_layers(make_robot, _LAYERS)
    robot._map_storage.async_map_layers.reset_mock()
    robot._map_storage.async_fetch_map = AsyncMock(return_value=None)
    assert await robot.async_refresh_legacy_map() is False
    robot._map_storage.async_map_layers.assert_not_called()


@pytest.mark.asyncio
async def test_a_save_reads_the_cloud_record_once(make_robot):
    robot, stream = await loaded(make_robot)
    burst(stream, dock=_DOCK)
    robot._async_deliver_command = AsyncMock()
    robot._spawn = lambda coro, _name: coro.close()
    robot.async_send_command = lambda command, **kw: EufyCleanCoordinator.async_send_command(robot, command, **kw)
    robot.eufy_login.getCloudDevice.reset_mock()
    await robot.async_set_nogo_zones(add_walls=[(0.1, 0.1, 0.2, 0.2)])
    robot.eufy_login.getCloudDevice.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("activity", "after"), [("returning", [{"101": True}]), ("cleaning", [])]
)
async def test_a_call_cancelled_after_the_stop_sends_the_robot_home(make_robot, activity, after):
    robot, sent = await sending(make_robot, activity)
    with (
        patch(f"{_MOD}.asyncio.sleep", AsyncMock(side_effect=asyncio.CancelledError)),
        pytest.raises(asyncio.CancelledError),
    ):
        await EufyCleanCoordinator.async_send_command(
            robot, robot.build_device_command("fast_mapping")
        )
    assert sent == [{"2": False}, *after]


@pytest.mark.asyncio
async def test_a_call_cancelled_while_sending_leaves_the_run(make_robot):
    robot = make_robot("T2261")
    robot.data.activity = "returning"
    robot._async_deliver_command = AsyncMock(side_effect=[None, asyncio.CancelledError])
    with patch(f"{_MOD}.asyncio.sleep", AsyncMock()), pytest.raises(asyncio.CancelledError):
        await EufyCleanCoordinator.async_send_command(
            robot, robot.build_device_command("start_auto")
        )
    assert robot._async_deliver_command.await_count == 2


@pytest.mark.asyncio
async def test_forgotten_layers_are_told_and_stored(make_robot):
    robot, stream = await loaded(make_robot)
    burst(stream, dock=_DOCK)
    robot._async_deliver_command = AsyncMock()
    robot.eufy_login.getCloudDevice = AsyncMock(side_effect=OSError)
    robot.async_update_listeners, robot._schedule_map_state_save = MagicMock(), MagicMock()
    await EufyCleanCoordinator.async_send_command(robot, robot.build_device_command("start_auto"))
    robot.async_update_listeners.assert_called()
    robot._schedule_map_state_save.assert_called()


@pytest.mark.asyncio
async def test_a_merged_room_does_not_stay_from_the_cloud_copy(make_robot):
    robot, _ = await with_layers(make_robot, _LAYERS)
    assert names_of(robot) == ["Attic", "Barn"]
    robot._map_storage.async_fetch_map = AsyncMock(
        return_value=parse_map_blob(
            old_header_blob([b"\x00" * 40] * 40, origin=(-64, -128)), y_up=True
        )
    )
    await robot.async_refresh_legacy_map()
    assert names_of(robot) == ["Attic"]


@pytest.mark.asyncio
async def test_no_settings_told_in_this_clean_stay_known(make_robot):
    robot, stream = await loaded(make_robot)
    robot.data.activity, robot._clean_started_ts = "cleaning", time.time() - 1
    burst(stream, names=_NAMES, dock=_DOCK)
    await _new_map_during_a_clean(robot, (8, {}))
    assert tm.MMI_CUSTOM_ROOM in robot._live_layers.known


# ── A fault during a clean, a map change after one ──────────────────


async def _stuck_in_a_clean(make_robot):
    robot, _ = await loaded(make_robot)
    robot._notify_error = robot._clear_error_notification = MagicMock()
    robot._handle_dps({"15": "Running", "106": 0})
    robot._robot_trail = [(1.0, 1.0), (2.0, 2.0), (3.0, 3.0)]
    robot._handle_dps({"15": "standby", "106": 3})
    assert robot.data.activity == "error"
    return robot


@pytest.mark.asyncio
@pytest.mark.parametrize("between", [[], [{"106": 0}]], ids=["at once", "code cleared first"])
async def test_a_freed_x8_goes_on_with_the_same_clean(make_robot, between):
    with patch(f"{_MOD}.async_call_later", return_value=MagicMock()):
        robot = await _stuck_in_a_clean(make_robot)
        for dps in (*between, {"15": "Running", "106": 0}):
            robot._handle_dps(dps)
    assert robot.data.activity == "cleaning"
    assert len(robot._robot_trail) == 3
    assert robot._previous_trail == []


@pytest.mark.asyncio
async def test_a_clean_that_ends_in_a_fault_has_its_map_read(make_robot):
    with patch(f"{_MOD}.async_call_later", return_value=MagicMock()) as later:
        robot = await _stuck_in_a_clean(make_robot)
        robot._handle_dps({"15": "Charging", "106": 0})
    assert later.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("during", [False, True], ids=["before the check", "during its download"])
async def test_the_check_of_an_earlier_clean_does_not_end_a_map_change(make_robot, during):
    robot, _ = await on_map_seven(make_robot)
    robot._map_storage.async_map_version = AsyncMock(return_value=None)
    robot._map_storage.async_map_layers = AsyncMock(return_value={})
    with patch(f"{_MOD}.async_call_later", return_value=MagicMock()):
        robot._handle_dps({"15": "Running"})
        robot._handle_dps({"15": "Charging"})
    if not during:
        robot._handle_dps(operation("loadMap", 2))

    async def old_file(*_args):
        if during:
            robot._handle_dps(operation("loadMap", 2))
        return _file_of(7)

    robot._map_storage.async_fetch_map = old_file
    await robot._async_legacy_map_freshness()
    assert robot._map_switched


def test_a_paused_x8_that_was_locating_stays_paused():
    state = VacuumState(device_model="T2261")
    for dps in ({"15": "Locating"}, {"122": "Pause"}, {"104": 80}):
        state, _ = update_state_legacy(state, dps)
    assert state.activity == "paused"


@pytest.mark.asyncio
async def test_another_map_with_layers_keeps_the_live_data(make_robot):
    robot, _ = await loaded(make_robot, "T2266")
    robot._map_data.dock_pixel = None
    robot._legacy_room_names, robot._legacy_rooms_ts = {0: "Attic"}, 1.0
    file = _file_of(8)
    file.has_layers = True
    robot._map_storage.async_fetch_map = AsyncMock(return_value=file)
    assert await robot.async_refresh_legacy_map()
    assert robot._legacy_room_names == {0: "Attic"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "before", "fault"),
    [("T2261", "Sleeping", {"15": "standby", "106": 3}), ("T2266", "Running", {"15": "Fault"})],
)
async def test_only_a_fault_during_an_x8_clean_is_a_stop(make_robot, model, before, fault):
    robot, _ = await loaded(make_robot, model)
    robot._notify_error = MagicMock()
    robot._handle_dps({"15": before})
    robot._dock_arrival_time = None
    with patch(f"{_MOD}.async_call_later", return_value=MagicMock()) as later:
        robot._handle_dps(fault)
    assert robot.data.activity == "error"
    assert robot._dock_arrival_time is None
    later.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("moves", "switched"),
    [
        ([{"15": "Recharge"}, {"15": "Charging"}], True),
        ([{"15": "Locating"}, {"15": "standby"}], True),
        ([{"15": "Running"}, {"15": "Recharge"}, {"15": "Charging"}], False),
    ],
    ids=["sent home", "located", "cleaned"],
)
async def test_only_a_clean_ends_a_map_change(make_robot, moves, switched):
    robot, _ = await on_map_seven(make_robot)
    robot._map_storage.async_map_version = AsyncMock(return_value=None)
    robot._map_storage.async_map_layers = AsyncMock(return_value={})
    robot._map_storage.async_fetch_map = AsyncMock(return_value=_file_of(7))
    robot._handle_dps(operation("loadMap", 2))
    with patch(f"{_MOD}.async_call_later", return_value=MagicMock()):
        for dps in moves:
            robot._handle_dps(dps)
    await robot._async_legacy_map_freshness()
    assert robot._map_switched is switched


@pytest.mark.asyncio
async def test_a_clean_that_ends_during_the_download_does_not_end_a_map_change(make_robot):
    robot, _ = await on_map_seven(make_robot)
    robot._map_storage.async_map_version = AsyncMock(return_value=None)
    robot._map_storage.async_map_layers = AsyncMock(return_value={})
    robot._handle_dps(operation("loadMap", 2))
    robot._handle_dps({"15": "Running"})

    async def old_file(*_args):
        robot._handle_dps({"15": "Charging"})
        return _file_of(7)

    robot._map_storage.async_fetch_map = old_file
    with patch(f"{_MOD}.async_call_later", return_value=MagicMock()):
        await robot._async_legacy_map_freshness()
    assert robot._map_switched


_FLOOR, _OBSTACLE, _VOID = (200, 160, 130), (20, 20, 20), (30, 30, 30)


@pytest.mark.parametrize(
    ("cell", "colour", "room"),
    [
        (2 << 2, _FLOOR, 2),
        (2 << 2 | 1, _OBSTACLE, 2),
        (2 << 2 | 2, _VOID, None),
        (2 << 2 | 3, _VOID, None),
        (31 << 2 | 1, _OBSTACLE, 31),
        (0xF9, _OBSTACLE, None),
        (0xFF, _VOID, None),
    ],
)
def test_obstacles_and_cut_outs_in_a_room_are_not_painted_as_floor(cell, colour, room):
    rows = [bytearray([2 << 2] * 40) for _ in range(40)]
    for row in rows[24:32]:
        row[16:24] = bytes([cell] * 8)
    map_data = map_data_from_tuya_map(
        parse_map_blob(old_header_blob([bytes(row) for row in rows]), y_up=True)
    )
    map_data.room_names = {}
    image = Image.open(io.BytesIO(render_map_png(map_data, max_px=400))).convert("RGB")
    # Rows are stored bottom up: the block is in the upper half of the picture.
    assert image.getpixel((200, 120)) == colour
    assert image.getpixel((200, 280)) == image.getpixel((40, 120)) == _FLOOR
    assert map_data.room_id_at_normalized(0.5, 0.3) == room
    assert map_data.room_id_at_normalized(0.5, 0.7) == 2

    sent = build_map_static(map_data, revision=1)
    occupancy, rooms = (
        zlib.decompress(base64.b64decode(sent[key]))[28 * 40 + 20]
        for key in ("occupancy", "rooms_grid")
    )
    assert rooms == (0 if room is None else room + 1)
    assert occupancy & 3 == {_FLOOR: 2, _OBSTACLE: 1, _VOID: 0}[colour]
    assert bool(occupancy >> 2) is (room is not None and colour == _OBSTACLE)
