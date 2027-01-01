"""The live map data of an X8: names, zones and room settings."""

import json
import struct
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

from custom_components.robovac_mqtt import coordinator
from custom_components.robovac_mqtt.api import tuya_mqtt as tm
from custom_components.robovac_mqtt.api.legacy_parser import _decode_raw_json
from custom_components.robovac_mqtt.api.tuya_map import parse_map_blob as tm_parse
from custom_components.robovac_mqtt.coordinator import EufyCleanCoordinator

from .test_tuya_map import old_header_blob
from .test_tuya_mqtt import _mmi_frame
from .test_unread_map_edits import make_robot_fixture  # noqa: F401

_MOD = "custom_components.robovac_mqtt.coordinator"
# Rooms 0 and 1; room 0 carries no id field.
_NAMES = b"\x07\x12\x05Attic" + b"\x08\x08\x01\x12\x04Barn"


async def stream_for(robot, *, subscribed=True):
    """Start the robot's live stream with a fake broker connection."""
    robot.hass.loop.call_soon_threadsafe = lambda func, *args: func(*args)
    robot.eufy_login.sendCloudCommand = AsyncMock()
    thing = robot.eufy_login.tuya_thing_client
    thing.sid, thing.login, thing.add_session_listener = "sid", AsyncMock(), MagicMock()
    with (
        patch(f"{_MOD}.build_connect_params", return_value=SimpleNamespace(sub_topic="t")),
        patch.object(tm.TuyaMobileMQTT, "start"),
        patch(f"{_MOD}.async_track_time_interval", return_value=MagicMock()),
    ):
        await robot.async_start_legacy_pose_stream()
    stream = robot._tuya_mqtt
    stream.connack_rc, stream.subscribed = 0, subscribed
    return stream


def push(stream, channel, body):
    stream._handle_message(None, None, SimpleNamespace(payload=_mmi_frame(channel, body)))


@pytest.mark.asyncio
async def test_live_names_reach_the_rooms(make_robot):
    robot = make_robot("T2261")
    stream = await stream_for(robot)
    await robot.async_ensure_legacy_map()
    for _ in range(2):
        push(stream, tm.MMI_ROOM_NAME, _NAMES)
        push(stream, tm.MMI_ROOM_NAME, b"")
    stream._handle_message(None, None, SimpleNamespace(payload=b"dev1-Attic"))

    assert [(room["id"], room["name"]) for room in robot.data.rooms] == [(0, "Attic"), (1, "Barn")]


@pytest.mark.asyncio
async def test_a_live_map_that_matches_the_file_is_not_fetched_again(make_robot):
    robot = make_robot("T2261EV")
    stream = await stream_for(robot)
    await robot.async_ensure_legacy_map()
    robot._spawn = MagicMock()
    robot._param_refetch_ts = -1e9
    push(stream, tm.MMI_PARAM, struct.pack("<2I4i", 40, 40, -64, -128, 0, 0))
    robot._spawn.assert_not_called()
    push(stream, tm.MMI_PARAM, struct.pack("<2I4i", 40, 40, -54, -128, 0, 0))
    robot._spawn.assert_called_once()
    robot._spawn.call_args.args[0].close()


@pytest.mark.asyncio
async def test_a_room_without_a_name_keeps_its_number(make_robot):
    robot = make_robot("T2261")
    stream = await stream_for(robot)
    await robot.async_ensure_legacy_map()
    push(stream, tm.MMI_ROOM_NAME, b"\x02\x12\x00" + b"\x08\x08\x01\x12\x04Barn")
    assert [room["name"] for room in robot.data.rooms] == ["Room 0", "Barn"]


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["T2261", "T2266"])
async def test_no_docked_robot_is_asked_for_its_map(make_robot, model):
    robot = make_robot(model)
    await stream_for(robot)
    await robot.async_ensure_legacy_map()
    await robot._async_legacy_map_keepalive()
    robot.eufy_login.sendCloudCommand.assert_not_called()


@pytest.mark.parametrize(("code", "granted"), [(1, True), (128, False)])
def test_a_refused_subscription_is_not_called_subscribed(code, granted):
    stream = tm.TuyaMobileMQTT(SimpleNamespace(sub_topic="t"), on_pose=lambda *a: None)
    stream._handle_subscribe(None, None, 1, [ReasonCode(PacketTypes.SUBACK, identifier=code)])
    assert stream.subscribed is granted


def _varint(value):
    out = b""
    while value > 0x7F:
        out += bytes([value & 0x7F | 0x80])
        value >>= 7
    return out + bytes([value])


def _record(*values):
    """One length-prefixed record of sint32 fields 1..n."""
    body = b"".join(
        bytes([(i << 3)]) + _varint(value * 2 if value >= 0 else -value * 2 - 1)
        for i, value in enumerate(values, 1)
    )
    return _varint(len(body)) + body


_ZONE = (-14, -28, 86, -28, 86, 72, -14, 72)
_WALL = (0, 0, 100, 150)
_DOCK = _record(100, 100, 0)


def burst(stream, **bodies):
    """What a robot sends when it starts to move: markers, then data, dock last."""
    channels = {
        "param": tm.MMI_PARAM, "walls": tm.MMI_VIRTUAL_WALL, "zones": tm.MMI_FORBIDDEN_ZONES,
        "names": tm.MMI_ROOM_NAME, "no_mop": tm.MMI_BAN_MOP_ZONES, "custom": tm.MMI_CUSTOM_ROOM,
        "dock": tm.MMI_DOCK_POSE,
    }
    for channel in channels.values():
        push(stream, channel, b"")
    for name, channel in channels.items():
        if name in bodies:
            push(stream, channel, bodies[name])


def sent_zones(robot):
    """The zone document of the last command."""
    (command,) = robot.async_send_command.await_args.args
    return _decode_raw_json(command["124"])["data"]


def as_points(values):
    return {f"{'xy'[i % 2]}{i // 2}": value for i, value in enumerate(values)}


async def loaded(make_robot, model="T2261"):
    robot = make_robot(model)
    stream = await stream_for(robot)
    await robot.async_ensure_legacy_map()
    return robot, stream


@pytest.mark.asyncio
async def test_a_save_keeps_the_zones_the_robot_already_had(make_robot):
    robot, stream = await loaded(make_robot)
    burst(stream, zones=_record(*_ZONE), walls=_record(*_WALL), dock=_DOCK)
    assert robot.nogo_zones_supported
    await robot.async_set_nogo_zones(add_ban_mop=[(0.25, 0.25, 0.5, 0.5)])
    doc = sent_zones(robot)
    assert doc["forbiddenZones"] == [as_points(_ZONE)]
    assert doc["virtualWallZones"] == [as_points(_WALL)]
    zone = doc["banMopZones"][0]
    assert (min(zone["x0"], zone["x2"]), max(zone["x0"], zone["x2"])) == (100 - 64, 200 - 64)
    assert (min(zone["y0"], zone["y2"]), max(zone["y0"], zone["y2"])) == (200 - 128, 300 - 128)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bodies", "known"),
    [
        ({}, False),
        ({"zones": _record(*_ZONE)}, False),
        ({"dock": _DOCK}, True),
        ({"zones": _record(*_ZONE)[:-3], "dock": _DOCK}, False),
        ({"zones": _record(*_ZONE) + _record(*range(1, 10)), "dock": _DOCK}, False),
        ({"zones": _record(*_ZONE) + _record(*_ZONE)[:-3], "dock": _DOCK}, False),
    ],
    ids=[
        "markers only", "burst not finished", "nothing stored", "cut off", "unread record",
        "second cut off",
    ],
)
async def test_zones_count_as_known_once_the_burst_is_complete(make_robot, bodies, known):
    robot, stream = await loaded(make_robot)
    burst(stream, **bodies)
    assert robot.nogo_zones_supported is known


@pytest.mark.asyncio
async def test_a_dock_pose_without_a_burst_proves_nothing(make_robot):
    robot, stream = await loaded(make_robot)
    push(stream, tm.MMI_DOCK_POSE, _DOCK)
    assert robot.nogo_zones_supported is False


@pytest.mark.asyncio
async def test_a_zone_removed_in_the_app_goes_away(make_robot):
    robot, stream = await loaded(make_robot)
    burst(stream, zones=_record(*_ZONE), dock=_DOCK)
    assert len(robot._map_data.forbidden_zones) == 1
    burst(stream, dock=_DOCK)
    assert robot._map_data.forbidden_zones == []
    assert robot.nogo_zones_supported


@pytest.mark.asyncio
async def test_a_map_file_with_layers_ignores_an_empty_channel(make_robot):
    robot, stream = await loaded(make_robot)
    robot._map_has_layers = True
    burst(stream, zones=_record(*_ZONE), dock=_DOCK)
    burst(stream, dock=_DOCK)
    assert len(robot._map_data.forbidden_zones) == 1


def operation(method, stamp, result="O"):
    return {"124": json.dumps({"method": method, "result": result, "timestamp": stamp})}


@pytest.mark.asyncio
async def test_a_zone_edit_in_the_app_stops_saves_until_the_next_burst(make_robot):
    robot, stream = await loaded(make_robot)
    burst(stream, dock=_DOCK)
    # The first report after a start is an old one.
    robot._handle_dps(operation("setNogoZones", 1))
    robot._handle_dps(operation("setNogoZones", 1))
    robot._handle_dps(operation("selectRoomsClean", 2))
    robot._own_map_operations = [("setNogoZones", time.monotonic() + 60)]
    robot._handle_dps(operation("setNogoZones", 3))
    assert robot.nogo_zones_supported
    robot._own_map_operations = [("setNogoZones", time.monotonic() - 1)]
    robot._handle_dps(operation("setNogoZones", 4))
    assert robot.nogo_zones_supported is False
    assert robot.legacy_room_config_supported
    burst(stream, dock=_DOCK)
    assert robot.nogo_zones_supported


@pytest.mark.asyncio
async def test_our_own_save_is_remembered_as_ours(make_robot):
    robot, _ = await loaded(make_robot)
    command = robot.build_device_command("rename_room", room_id=1, name="Hall")
    await EufyCleanCoordinator.async_send_command(robot, command)
    assert [method for method, _ in robot._own_map_operations] == ["renameRoom"]


@pytest.mark.asyncio
async def test_everything_live_survives_a_restart(make_robot):
    robot, stream = await loaded(make_robot)
    burst(
        stream, names=_NAMES, zones=_record(*_ZONE), custom=_record(1, 2, 3, 2, 1), dock=_DOCK
    )
    before = robot._map_data
    stored = json.loads(json.dumps(robot._map_state_doc()))

    again = make_robot("T2261")
    again._async_store_doc = AsyncMock(return_value=stored)
    await again.async_load_storage()
    assert again.data.rooms == robot.data.rooms
    assert again._map_has_layers is False
    # The start also downloads the file, which has none of this.
    assert await again.async_ensure_legacy_map()
    assert [room["name"] for room in again.data.rooms] == ["Attic", "Barn"]
    assert again.data.rooms == robot.data.rooms
    assert again._map_data.forbidden_zones == before.forbidden_zones
    assert again.nogo_zones_supported


@pytest.mark.asyncio
async def test_zones_stay_in_place_when_the_map_grows(make_robot):
    robot, stream = await loaded(make_robot)
    burst(stream, zones=_record(*_ZONE), dock=_DOCK)
    grown = old_header_blob([b"\x00" * 50] * 48, origin=(-114, -178))
    robot._map_storage.async_fetch_map = AsyncMock(return_value=tm_parse(grown, y_up=True))
    assert await robot.async_refresh_legacy_map()
    await robot.async_set_nogo_zones(add_walls=[(0.1, 0.1, 0.2, 0.2)])
    assert sent_zones(robot)["forbiddenZones"] == [as_points(_ZONE)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("cleaning", "kept"), [(False, False), (True, True)])
async def test_another_map_drops_what_belonged_to_the_last_one(make_robot, cleaning, kept):
    robot, stream = await loaded(make_robot)
    if cleaning:
        robot._clean_started_ts = 1.0
        robot.data.activity = "cleaning"
    burst(stream, names=_NAMES, zones=_record(*_ZONE), dock=_DOCK)
    other = tm_parse(old_header_blob([b"\x00" * 40] * 40))
    other.map_id = 8
    robot._map_storage.async_fetch_map = AsyncMock(return_value=other)
    assert await robot.async_refresh_legacy_map()
    assert robot.nogo_zones_supported is kept
    assert (robot.data.rooms[0]["name"] == "Attic") is kept
    assert bool(robot._map_data.forbidden_zones) is kept
    assert robot.resolve_map_id() == 8


@pytest.mark.asyncio
async def test_the_unlisted_map_is_fetched_again_after_a_clean(make_robot):
    robot, _ = await loaded(make_robot)
    robot.async_refresh_legacy_map = AsyncMock()
    await robot._async_legacy_map_freshness()
    robot.async_refresh_legacy_map.assert_awaited_once()
    robot._map_has_layers = True
    await robot._async_legacy_map_freshness()
    robot.async_refresh_legacy_map.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_file_places_the_dock_and_the_robot(make_robot):
    robot, _ = await loaded(make_robot)
    # Dock at (2, 1), lower left corner at (-64, -128).
    assert robot._map_data.dock_pixel == (7, 12)
    robot._on_legacy_pose(50, 30, 0)
    assert robot._robot_pixel == pytest.approx((11.4, 14.8))


@pytest.mark.asyncio
async def test_the_live_dock_does_not_move_the_dock_of_the_file(make_robot):
    robot, stream = await loaded(make_robot)
    from_file = robot._map_data.dock_pixel
    push(stream, tm.MMI_DOCK_POSE, _record(66, 129, 0))
    assert robot._map_data.dock_pixel == from_file


def custom(*rows):
    """The 0x70 body for rows of (room, water, fan, passes)."""
    out = b""
    for room, water, fan, times in rows:
        body = bytes([8, room * 2, 16, water + 1, 24, fan + 1, 32, times * 2])
        out += bytes([len(body)]) + body
    return out


def deliver(robot):
    """Send commands for real, to a fake cloud."""

    async def send(command, **kwargs):
        await EufyCleanCoordinator.async_send_command(robot, command, **kwargs)

    robot.eufy_login.sendCloudCommand = AsyncMock()
    robot.async_send_command = AsyncMock(side_effect=send)


async def restarted(make_robot, robot, before_load=None):
    """A new coordinator with the stored state of ``robot``."""
    stored = json.loads(json.dumps(robot._map_state_doc()))
    again = make_robot("T2261")
    again._async_store_doc = AsyncMock(return_value=stored)
    if before_load:
        again._handle_dps(before_load)
    await again.async_load_storage()
    return again


async def polled(robot, dps):
    robot.eufy_login.getCloudDevice = AsyncMock(return_value=dps)
    await robot._async_update_data()


@pytest.mark.asyncio
@pytest.mark.parametrize("connection", ["cloud", "local"])
@pytest.mark.parametrize(("result", "known"), [("O", True), ("F", False)])
async def test_the_answer_to_our_own_save(make_robot, connection, result, known):
    robot, stream = await loaded(make_robot)
    robot.connection_type = connection
    deliver(robot)
    robot._handle_dps(operation("selectRoomsClean", 1))
    burst(stream, zones=_record(*_ZONE), dock=_DOCK)
    await robot.async_set_nogo_zones(add_walls=[(0.1, 0.1, 0.2, 0.2)])
    robot._handle_dps(operation("setNogoZones", 2, result))
    assert robot.nogo_zones_supported is known
    # One answer per command: the next report is somebody else's edit.
    robot._handle_dps(operation("setNogoZones", 3))
    assert robot.nogo_zones_supported is False


@pytest.mark.asyncio
async def test_a_poll_brings_our_answer_and_then_an_app_edit(make_robot):
    robot, stream = await loaded(make_robot)
    robot.connection_type = "cloud"
    deliver(robot)
    await polled(robot, operation("selectRoomsClean", 1))
    burst(stream, zones=_record(*_ZONE), dock=_DOCK)
    await robot.async_set_nogo_zones(add_walls=[(0.1, 0.1, 0.2, 0.2)])
    ((_, until),) = robot._own_map_operations
    assert until - time.monotonic() > 2 * 30
    await polled(robot, operation("setNogoZones", 2))
    assert robot.nogo_zones_supported
    await polled(robot, operation("setNogoZones", 3))
    assert robot.nogo_zones_supported is False


@pytest.mark.asyncio
async def test_a_failed_send_does_not_claim_the_next_edit(make_robot):
    robot, stream = await loaded(make_robot)
    deliver(robot)
    robot._handle_dps(operation("selectRoomsClean", 1))
    burst(stream, dock=_DOCK)
    robot.connection_type = "cloud"
    robot.eufy_login.sendCloudCommand.side_effect = OSError
    with pytest.raises(HomeAssistantError):
        await robot.async_set_nogo_zones(add_walls=[(0.1, 0.1, 0.2, 0.2)])
    robot._handle_dps(operation("setNogoZones", 2))
    assert robot.nogo_zones_supported is False


def room_rows(robot):
    (command,) = robot.async_send_command.await_args.args
    return _decode_raw_json(command["124"])["data"]["property"]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["restart", "download", "names"])
async def test_our_own_room_settings_are_not_reverted(make_robot, how):
    robot, stream = await loaded(make_robot)
    burst(stream, names=_NAMES, custom=custom((0, 1, 1, 1), (1, 1, 1, 1)), dock=_DOCK)
    await robot.async_set_room_configs({0: {"fan_speed": "Max", "clean_times": 2}})
    first = room_rows(robot)
    if how == "restart":
        robot = await restarted(make_robot, robot)
        assert await robot.async_ensure_legacy_map()
    elif how == "download":
        assert await robot.async_refresh_legacy_map()
    else:
        push(stream, tm.MMI_ROOM_NAME, _NAMES)
    await robot.async_set_room_configs({1: {"water_level": "High"}})
    assert room_rows(robot)[0] == first[0]


@pytest.mark.asyncio
async def test_room_settings_removed_in_the_app_go_away(make_robot):
    robot, stream = await loaded(make_robot)
    burst(stream, names=_NAMES, custom=custom((0, 1, 1, 1), (1, 1, 1, 1)), dock=_DOCK)
    burst(stream, names=_NAMES, custom=custom((0, 1, 1, 1)), dock=_DOCK)
    assert [room["fan_speed"] for room in robot.data.rooms] == [1, -1]
    assert await robot.async_refresh_legacy_map()
    assert [room["fan_speed"] for room in robot.data.rooms] == [1, -1]
    burst(stream, dock=_DOCK)
    assert [room["fan_speed"] for room in robot.data.rooms] == [-1, -1]
    assert [room["name"] for room in robot.data.rooms] == ["Attic", "Barn"]


@pytest.mark.asyncio
@pytest.mark.parametrize("last", ["setNogoZones", "selectRoomsClean", "renameRoom"])
@pytest.mark.parametrize("early", [False, True], ids=["after the load", "before the load"])
async def test_any_operation_while_home_assistant_was_off_counts(make_robot, last, early):
    robot, stream = await loaded(make_robot)
    robot._handle_dps(operation("selectRoomsClean", 1))
    burst(stream, zones=_record(*_ZONE), dock=_DOCK)
    seen = operation(last, 3)
    again = await restarted(make_robot, robot, before_load=seen if early else None)
    if not early:
        assert again.nogo_zones_supported
        again._handle_dps(seen)
    assert again.nogo_zones_supported is False


@pytest.mark.asyncio
async def test_an_unchanged_operation_after_a_restart_keeps_the_zones(make_robot):
    robot, stream = await loaded(make_robot)
    robot._handle_dps(operation("setNogoZones", 1))
    burst(stream, dock=_DOCK)
    for early in (operation("setNogoZones", 1), None):
        again = await restarted(make_robot, robot, before_load=early)
        again._handle_dps(operation("setNogoZones", 1))
        again._handle_dps(operation("selectRoomsClean", 2))
        assert again.nogo_zones_supported


@pytest.mark.asyncio
async def test_the_first_operation_ever_seen_can_be_an_edit(make_robot):
    robot, stream = await loaded(make_robot)
    robot._async_store_doc = AsyncMock(return_value={})
    await robot.async_load_storage()
    burst(stream, dock=_DOCK)
    robot._handle_dps(operation("setNogoZones", 1))
    assert robot.nogo_zones_supported is False


@pytest.mark.asyncio
async def test_an_app_edit_during_the_burst_is_not_taken_as_empty(make_robot):
    robot, stream = await loaded(make_robot)
    robot._handle_dps(operation("selectRoomsClean", 1))
    burst(stream)
    robot._handle_dps(operation("setNogoZones", 2))
    push(stream, tm.MMI_DOCK_POSE, _DOCK)
    assert robot.nogo_zones_supported is False


@pytest.mark.asyncio
@pytest.mark.parametrize("new_client", [False, True])
async def test_a_reconnect_inside_a_burst_proves_nothing_empty(make_robot, new_client):
    robot, stream = await loaded(make_robot)
    burst(stream)
    if new_client:
        stream = await stream_for(robot)
    else:
        stream._handle_connect(MagicMock(), None, None, 0)
    push(stream, tm.MMI_DOCK_POSE, _DOCK)
    assert robot.nogo_zones_supported is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("version", "allowed"), [(None, False), ("100:listed", True)])
async def test_a_map_stored_by_an_older_version(make_robot, version, allowed):
    robot, _ = await loaded(make_robot)
    robot._map_version = version
    doc = robot._map_state_doc()
    del doc["legacy_live"]
    with patch.object(robot, "_map_state_doc", return_value=doc):
        again = await restarted(make_robot, robot)
    assert again.nogo_zones_supported is allowed


@pytest.mark.asyncio
async def test_another_map_after_a_restart_during_a_clean(make_robot):
    robot, stream = await loaded(make_robot)
    burst(stream, names=_NAMES, zones=_record(*_ZONE), dock=_DOCK)
    again = await restarted(make_robot, robot)
    again.data.activity = "cleaning"
    other = tm_parse(old_header_blob([b"\x00" * 40] * 40))
    other.map_id = 8
    again._ensure_map_storage().async_fetch_map = AsyncMock(return_value=other)
    assert await again.async_refresh_legacy_map()
    assert again.nogo_zones_supported is False
    assert again._map_data.forbidden_zones == []


@pytest.mark.asyncio
async def test_a_newer_listed_file_without_layers_is_taken(make_robot):
    robot, _ = await loaded(make_robot, "T2266")
    robot._map_version = "1:listed"
    robot._map_storage.last_map_version = "2:listed"
    robot._map_storage.async_fetch_map = AsyncMock(
        return_value=tm_parse(old_header_blob([b"\x00" * 40] * 40))
    )
    assert await robot.async_refresh_legacy_map()
    assert robot._map_version == "2:listed"


@pytest.mark.parametrize(
    ("body", "count"),
    [(b"", 0), (b"\x01a\x02bc", 2), (b"\x01a\x02b", None), (b"\x01a\x00", None), (b"\x80", None)],
)
def test_a_cut_off_body_has_no_record_count(body, count):
    assert tm.record_count(body) == count


async def ready(make_robot, connection="cloud"):
    """A robot whose zones and room settings are known."""
    robot, stream = await loaded(make_robot)
    robot.connection_type = connection
    deliver(robot)
    robot._handle_dps(operation("selectRoomsClean", 1))
    burst(
        stream, names=_NAMES, zones=_record(*_ZONE),
        custom=custom((0, 1, 1, 1), (1, 1, 1, 1)), dock=_DOCK,
    )
    robot.eufy_login.getCloudDevice = AsyncMock(return_value=operation("selectRoomsClean", 1))
    return robot, stream


def save(robot, kind):
    if kind == "zones":
        return robot.async_set_nogo_zones(add_walls=[(0.1, 0.1, 0.2, 0.2)])
    return robot.async_set_room_configs({0: {"fan_speed": "Max"}})


@pytest.mark.asyncio
@pytest.mark.parametrize("connection", ["cloud", "local"])
@pytest.mark.parametrize(("kind", "method"), [("zones", "setNogoZones"), ("rooms", "customRooms")])
async def test_a_save_first_looks_for_an_app_edit(make_robot, connection, kind, method):
    robot, _ = await ready(make_robot, connection)
    await save(robot, kind)
    robot.eufy_login.getCloudDevice.assert_awaited_with("dev1", force=True)
    robot.eufy_login.sendCloudCommand.assert_awaited_once()
    robot.eufy_login.getCloudDevice.return_value = operation(method, 2)
    await save(robot, kind)  # that was the answer to the first one
    robot.eufy_login.getCloudDevice.return_value = operation(method, 3)
    await save(robot, kind)
    assert robot.eufy_login.sendCloudCommand.await_count == 3
    # Unanswered so far: one of ours. After that answer, an edit is the app's.
    robot._handle_dps(operation(method, 4))
    robot.eufy_login.getCloudDevice.return_value = operation(method, 5)
    with pytest.raises(HomeAssistantError, match="changed in the eufy app"):
        await save(robot, kind)
    assert robot.eufy_login.sendCloudCommand.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["zones", "rooms"])
@pytest.mark.parametrize("answer", [{"return_value": None}, {"side_effect": OSError}])
async def test_no_save_without_an_answer_from_the_cloud(make_robot, kind, answer):
    robot, _ = await ready(make_robot)
    robot.eufy_login.getCloudDevice = AsyncMock(**answer)
    with pytest.raises(HomeAssistantError, match="could not check"):
        await save(robot, kind)
    robot.eufy_login.sendCloudCommand.assert_not_called()


@pytest.mark.asyncio
async def test_a_map_file_with_layers_needs_no_check(make_robot):
    robot, _ = await ready(make_robot)
    robot._map_has_layers = True
    await save(robot, "zones")
    await save(robot, "rooms")
    robot.eufy_login.getCloudDevice.assert_not_called()


@pytest.mark.asyncio
async def test_a_lan_robot_gets_app_edits_and_wear_from_the_cloud(make_robot):
    robot, _ = await ready(make_robot, "local")
    wear = json.dumps({"consumable": {"duration": {"SB": 7}}})
    robot.eufy_login.getCloudDevice.return_value = {
        **operation("setNogoZones", 2), "116": wear, "104": 12, "15": "Running",
    }
    await robot._async_poll_cloud_only()
    assert robot.nogo_zones_supported is False
    assert robot.data.accessories.side_brush_usage == 7
    # What the LAN reports itself is not taken from the slower cloud record.
    assert robot.data.battery_level != 12 and robot.data.activity != "cleaning"


@pytest.mark.asyncio
async def test_an_edit_counts_when_the_rest_cannot_be_read(make_robot):
    robot, _ = await ready(make_robot, "local")
    robot.eufy_login.getCloudDevice.return_value = operation("setNogoZones", 2)
    with patch.object(robot, "_parse_dps", side_effect=ValueError):
        await robot._async_poll_cloud_only()
    assert robot.nogo_zones_supported is False


@pytest.mark.asyncio
async def test_the_regular_read_is_for_lan_robots_with_a_bare_map(make_robot):
    robot, _ = await ready(make_robot, "cloud")
    await robot._async_poll_cloud_only()
    robot.connection_type, robot._map_has_layers = "local", True
    await robot._async_poll_cloud_only()
    robot.eufy_login.getCloudDevice.assert_not_called()


@pytest.mark.asyncio
async def test_failed_reads_back_off_and_recover(make_robot):
    robot, _ = await ready(make_robot, "local")
    cloud = robot.eufy_login.getCloudDevice = AsyncMock(return_value=None)
    waits = []
    for _ in range(5):
        await robot._async_poll_cloud_only()
        await robot._async_poll_cloud_only()  # too early
        waits.append(round(robot._cloud_only_next - time.monotonic()))
        robot._cloud_only_next = 0.0
    assert waits == [60, 120, 240, 300, 300]
    assert cloud.await_count == 5
    cloud.return_value = {"104": 90}
    await robot._async_poll_cloud_only()
    await robot._async_poll_cloud_only()
    assert cloud.await_count == 7
    cloud.return_value = None
    await robot._async_poll_cloud_only()
    assert round(robot._cloud_only_next - time.monotonic()) == 60


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["zones", "rooms"])
async def test_two_saves_get_two_answers(make_robot, second):
    robot, _ = await ready(make_robot)
    await save(robot, "zones")
    await save(robot, second)
    await polled(robot, operation("setNogoZones", 2))
    await polled(robot, operation("setNogoZones" if second == "zones" else "customRooms", 3))
    assert robot.nogo_zones_supported and robot.legacy_room_config_supported
    await polled(robot, operation("setNogoZones", 4))
    assert robot.nogo_zones_supported is False


@pytest.mark.asyncio
async def test_a_poll_that_saw_only_the_last_answer_ends_the_wait(make_robot):
    robot, _ = await ready(make_robot)
    await save(robot, "zones")
    await save(robot, "rooms")
    await polled(robot, operation("customRooms", 3))
    assert robot.nogo_zones_supported and robot.legacy_room_config_supported
    await polled(robot, operation("setNogoZones", 4))
    assert robot.nogo_zones_supported is False


@pytest.mark.asyncio
async def test_an_answer_that_never_came_is_not_waited_for_long(make_robot):
    robot, _ = await ready(make_robot)
    await save(robot, "zones")
    await save(robot, "zones")
    await polled(robot, operation("setNogoZones", 2))
    ((_, until),) = robot._own_map_operations
    assert 30 < until - time.monotonic() <= 40


@pytest.mark.asyncio
async def test_dropped_room_settings_reach_the_entities(make_robot):
    robot, stream = await ready(make_robot)
    robot.async_update_listeners = MagicMock()
    push(stream, tm.MMI_CUSTOM_ROOM, custom((0, 1, 1, 1)))
    assert robot.data.rooms[1]["fan_speed"] == -1
    robot.async_update_listeners.assert_called()


@pytest.mark.asyncio
async def test_a_connack_is_handled_before_the_burst_that_follows(make_robot):
    robot, _ = await loaded(make_robot)
    queue = []
    robot.hass.loop.call_soon_threadsafe = lambda func, *args: queue.append((func, args))
    stream = tm.TuyaMobileMQTT(
        MagicMock(sub_topic="t"),
        on_pose=robot._on_legacy_pose_threadsafe,
        on_meta=robot._on_legacy_meta_threadsafe,
        on_connect_result=robot._on_tuya_mqtt_connect_threadsafe,
    )
    queued_at_subscribe = []
    client = MagicMock()
    client.subscribe.side_effect = lambda *_, **__: queued_at_subscribe.append(len(queue))
    stream._handle_connect(client, None, None, 0)
    burst(stream, zones=_record(*_ZONE), dock=_DOCK)
    assert queued_at_subscribe == [1]
    for func, args in queue:
        func(*args)
    assert robot.nogo_zones_supported


def test_a_failing_connect_callback_does_not_stop_the_subscription():
    stream = tm.TuyaMobileMQTT(
        MagicMock(sub_topic="t"), on_pose=None,
        on_connect_result=MagicMock(side_effect=RuntimeError),
    )
    client = MagicMock()
    stream._handle_connect(client, None, None, 0)
    client.subscribe.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("connection", ["cloud", "local"])
@pytest.mark.parametrize(("kind", "method"), [("zones", "setNogoZones"), ("rooms", "customRooms")])
async def test_our_answer_is_read_before_an_app_edit_can_hide_it(
    make_robot, connection, kind, method
):
    robot, _ = await ready(make_robot, connection)
    started = []
    with patch.object(robot, "_spawn", side_effect=lambda coro, name: started.append(coro)):
        await save(robot, kind)
    assert len(started) == 1
    robot.eufy_login.getCloudDevice.return_value = operation(method, 2)
    with patch(f"{_MOD}._OWN_MAP_OPERATION_READ_DELAY", 0):
        await started[0]
    robot.eufy_login.getCloudDevice.assert_awaited_with("dev1", force=True)
    robot.eufy_login.getCloudDevice.return_value = operation(method, 3)
    with pytest.raises(HomeAssistantError, match="changed in the eufy app"):
        await save(robot, kind)


def test_our_answer_is_read_after_the_robot_and_before_the_next_poll():
    assert 6 < coordinator._OWN_MAP_OPERATION_READ_DELAY < 15


@pytest.mark.asyncio
async def test_a_map_file_with_layers_reads_no_answer(make_robot):
    robot, _ = await ready(make_robot)
    robot._map_has_layers = True
    with patch.object(robot, "_spawn") as spawn:
        await save(robot, "zones")
        await save(robot, "rooms")
    spawn.assert_not_called()


@pytest.mark.asyncio
async def test_a_good_read_before_a_save_ends_the_back_off(make_robot):
    robot, _ = await ready(make_robot, "local")
    robot.eufy_login.getCloudDevice.return_value = None
    await robot._async_poll_cloud_only()
    assert robot._cloud_only_next
    robot.eufy_login.getCloudDevice.return_value = {"104": 90}
    await save(robot, "zones")
    count = robot.eufy_login.getCloudDevice.await_count
    await robot._async_poll_cloud_only()
    assert robot.eufy_login.getCloudDevice.await_count == count + 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("connection", "timers"), [("local", 1), ("cloud", 0)])
async def test_the_cloud_read_runs_without_a_live_stream(make_robot, connection, timers):
    robot = make_robot("T2261")
    robot.connection_type = connection
    robot.eufy_login.tuya_thing_client = None
    with patch(f"{_MOD}.async_track_time_interval") as track:
        await robot.async_start_legacy_pose_stream()
        await robot.async_start_legacy_pose_stream()
    armed = [call.args[1] for call in track.call_args_list]
    assert armed == [robot._async_poll_cloud_only] * timers
    robot.async_shutdown_timers()
    assert track.return_value.call_count == timers


@pytest.mark.asyncio
async def test_a_revision_is_checked_after_the_cloud_read(make_robot):
    robot, stream = await ready(make_robot)
    revision = robot.map_geometry_revision

    async def read(*_args, **_kwargs):
        push(stream, tm.MMI_FORBIDDEN_ZONES, _record(0, 0, 50, 0, 50, 50, 0, 50))
        return operation("selectRoomsClean", 1)

    robot.eufy_login.getCloudDevice = AsyncMock(side_effect=read)
    with pytest.raises(HomeAssistantError, match="changed since"):
        await robot.async_set_nogo_zones(remove_forbidden=[0], expect_revision=revision)
    robot.eufy_login.sendCloudCommand.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "method"), [("zones", "setNogoZones"), ("rooms", "customRooms")])
async def test_two_quick_saves_do_not_hide_a_later_app_edit(make_robot, kind, method):
    robot, _ = await ready(make_robot, "local")
    cloud = robot.eufy_login.getCloudDevice
    with (
        patch(f"{_MOD}.time.monotonic") as clock,
        patch(f"{_MOD}.asyncio.sleep", AsyncMock()),
        patch.object(robot, "_spawn", side_effect=lambda coro, _name: coro.close()),
    ):
        clock.return_value = 1000.0
        await save(robot, kind)
        clock.return_value = 1004.0
        await save(robot, kind)
        # Neither answer is there at the first read: both are still waited for.
        clock.return_value = 1008.0
        await robot._async_read_own_answer()
        assert len(robot._own_map_operations) == 2
        cloud.return_value = operation(method, 3)  # the second one replaced the first
        clock.return_value = 1009.0
        await robot._async_read_own_answer()
        assert len(robot._own_map_operations) == 1
        clock.return_value = 1012.0
        await robot._async_read_own_answer()
        assert robot.nogo_zones_supported and robot.legacy_room_config_supported
        clock.return_value = 1020.0
        cloud.return_value = operation(method, 4)
        with pytest.raises(HomeAssistantError, match="changed in the eufy app"):
            await save(robot, kind)


@pytest.mark.asyncio
async def test_an_answer_to_an_earlier_save_does_not_end_the_wait(make_robot):
    robot, _ = await ready(make_robot, "local")
    with patch(f"{_MOD}._OWN_MAP_OPERATION_READ_DELAY", 0):
        await save(robot, "zones")
        robot.eufy_login.getCloudDevice.return_value = operation("setNogoZones", 2)
        await robot._async_read_own_answer()
        await save(robot, "zones")
        await robot._async_read_own_answer()
    robot._handle_dps(operation("setNogoZones", 3))
    assert robot.nogo_zones_supported
