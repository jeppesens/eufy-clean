"""The map file an X8 announces on its device topic."""

import json
import struct
import zlib
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from custom_components.robovac_mqtt.api import tuya_mqtt as tm

from .test_tuya_map import old_header_blob
from .test_tuya_storage import FakeStream
from .test_unread_map_edits import make_robot_fixture  # noqa: F401
from .test_x8_live_map import _DOCK, _NAMES, burst, push, sent_zones, stream_for

KEY = "0123456789abcdef"
TOPIC = "smart/mb/in/dev1"
PATH = "/common/dev1/layout/pushed.bin"
ROWS = [b"\x00" * 40] * 20 + [b"\x04" * 40] * 20
ORIGIN = (-64, -128)
NAMES = bytes([6, 2, 0, 5]) + b"Den" + bytes([1, 6]) + b"Hall"
ZONE = bytes([3, 1]) + struct.pack(">8h", 0, 0, 50, 0, 50, 50, 0, 50)


def message(version, body, key=KEY):
    """``body`` as the robot's cloud sends it in protocol ``version``."""
    plain = json.dumps(body).encode()
    counters = struct.pack(">II", 5, 1)
    if version == "2.2":
        pad = 16 - len(plain) % 16
        enc = Cipher(algorithms.AES(key.encode()), modes.ECB()).encryptor()
        signed = counters + enc.update(plain + bytes([pad]) * pad) + enc.finalize()
        return b"2.2" + struct.pack(">I", zlib.crc32(signed)) + signed
    header, nonce = b"2.3" + counters + b"\x00", b"n" * 12
    return header + nonce + AESGCM(key.encode()).encrypt(nonce, plain, header)


def announcement(path=PATH):
    return {"protocol": 601, "t": 1, "data": {"mapPath": path, "mapType": 0}}


@pytest.mark.parametrize("version", ["2.2", "2.3"])
def test_reads_both_message_versions(version):
    payload = message(version, announcement())
    decoded = tm.decode_device_message(payload, KEY)
    assert decoded is not None and tm.pushed_map_path(decoded) == PATH
    assert tm.decode_device_message(payload, "another-key-0000") is None
    for at in (4, 9, len(payload) - 1):
        broken = bytearray(payload)
        broken[at] ^= 1
        assert tm.decode_device_message(bytes(broken), KEY) is None


@pytest.mark.parametrize("payload", [b"", b"2.2", b"2.3", b"2.1abc", b"2.3" + b"x" * 40])
def test_junk_is_not_a_message(payload):
    assert tm.decode_device_message(payload, KEY) is None


@pytest.mark.parametrize("key", ["", "short"])
@pytest.mark.parametrize("version", ["2.2", "2.3"])
def test_an_unusable_key_reads_nothing(version, key):
    assert tm.decode_device_message(message(version, announcement()), key) is None


@pytest.mark.parametrize(
    "body",
    [
        {**announcement(), "protocol": 4}, {"protocol": 601}, {"protocol": 601, "data": []},
        announcement(None), announcement("/"),
    ],
)
def test_only_an_announcement_gives_a_path(body):
    assert tm.pushed_map_path(body) is None


async def robot_with_stream(make_robot, model="T2261"):
    robot = make_robot(model)
    robot._local_key = KEY
    stream = await stream_for(robot)
    await robot.async_ensure_legacy_map()
    robot._spawn = MagicMock()
    return robot, stream


def serve(robot, trailer=b""):
    """What the storage returns from now on."""
    session = robot._map_storage._websession
    response = session.get.return_value.__aenter__.return_value
    response.content = FakeStream(old_header_blob(ROWS, trailer=trailer, origin=ORIGIN))
    return session


async def announce(robot, stream, body=None):
    """Deliver a device message and run the load it starts."""
    payload = message("2.3", body or announcement())
    stream._handle_message(None, None, SimpleNamespace(topic=TOPIC, payload=payload))
    for call in robot._spawn.call_args_list:
        await call.args[0]
    robot._spawn.reset_mock()


@pytest.mark.asyncio
async def test_an_announced_file_brings_names_and_zones(make_robot):
    robot, stream = await robot_with_stream(make_robot)
    assert [room["name"] for room in robot.data.rooms] == ["Room 0", "Room 1"]
    session = serve(robot, NAMES + ZONE)
    client = robot._map_storage._client
    client.request.reset_mock()
    await announce(robot, stream)

    assert f"{PATH}?" in session.get.call_args.args[0]
    # Neither the listing nor the layers of the last clean are read again.
    asked = [call.args[0] for call in client.request.call_args_list]
    assert not [name for name in asked if "file.list" in name or "media" in name]
    assert [room["name"] for room in robot.data.rooms] == ["Den", "Hall"]
    assert robot._map_data.room_names == {0: "Den", 1: "Hall"}
    assert len(robot._map_data.forbidden_zones) == 1
    assert robot._live_layers.known == set()


@pytest.mark.asyncio
async def test_a_later_bare_file_keeps_names_and_zones(make_robot):
    robot, stream = await robot_with_stream(make_robot)
    serve(robot, NAMES + ZONE)
    await announce(robot, stream)
    zones = robot._map_data.forbidden_zones
    serve(robot)
    assert await robot.async_refresh_legacy_map()
    assert [room["name"] for room in robot.data.rooms] == ["Den", "Hall"]
    assert robot._map_data.room_names == {0: "Den", 1: "Hall"}
    assert robot._map_data.forbidden_zones == zones


@pytest.mark.asyncio
@pytest.mark.parametrize(("pushed", "names"), [(True, ["Den", "Hall"]), (False, ["Attic", "Barn"])])
async def test_live_names_win_over_a_file_unless_it_was_just_announced(make_robot, pushed, names):
    robot, stream = await robot_with_stream(make_robot)
    push(stream, tm.MMI_ROOM_NAME, _NAMES)
    serve(robot, NAMES)
    if pushed:
        await announce(robot, stream)
    else:
        await robot.async_refresh_legacy_map()
    assert [room["name"] for room in robot.data.rooms] == names


@pytest.mark.asyncio
@pytest.mark.parametrize("pushed", [True, False])
async def test_live_zones_win_over_a_file(make_robot, pushed):
    robot, stream = await robot_with_stream(make_robot)
    push(stream, tm.MMI_FORBIDDEN_ZONES, b"\x04\x08\x02\x10\x04" * 2)
    assert len(robot._map_data.forbidden_zones) == 2
    serve(robot, ZONE)
    if pushed:
        await announce(robot, stream)
    else:
        await robot.async_refresh_legacy_map()
    assert len(robot._map_data.forbidden_zones) == 2


@pytest.mark.asyncio
async def test_an_ordinary_file_does_not_open_zone_saving(make_robot):
    robot, _ = await robot_with_stream(make_robot)
    serve(robot, NAMES + ZONE)
    await robot.async_refresh_legacy_map()
    assert len(robot._map_data.forbidden_zones) == 1
    assert robot._live_layers.known == set()


@pytest.mark.asyncio
async def test_a_file_announced_during_a_load_is_read_after_it(make_robot):
    robot, stream = await robot_with_stream(make_robot)
    storage, inner = robot._map_storage, robot._map_storage.async_fetch_map

    async def fetch(*args):
        storage.async_fetch_map = inner
        stream._handle_message(
            None, None, SimpleNamespace(topic=TOPIC, payload=message("2.2", announcement()))
        )
        assert await robot._spawn.call_args.args[0] is False
        robot._spawn.reset_mock()
        return await inner(*args)

    storage.async_fetch_map = fetch
    session = serve(robot)
    assert await robot.async_refresh_legacy_map()
    serve(robot, NAMES)
    robot._spawn.assert_called_once()
    assert await robot._spawn.call_args.args[0]
    assert f"{PATH}?" in session.get.call_args.args[0]
    assert [room["name"] for room in robot.data.rooms] == ["Den", "Hall"]


@pytest.mark.asyncio
async def test_other_device_messages_load_nothing(make_robot):
    robot, stream = await robot_with_stream(make_robot)
    frames = stream.frames
    for body in ({"protocol": 4, "data": {}}, {"protocol": 4}, {"protocol": "Den"}):
        payload = message("2.3", body)
        stream._handle_message(None, None, SimpleNamespace(topic=TOPIC, payload=payload))
    stream._handle_message(None, None, SimpleNamespace(topic=TOPIC, payload=b"junk"))
    robot._spawn.assert_not_called()
    assert stream.frames == frames


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "key", "topic"),
    [("T2261", KEY, TOPIC), ("T2262EV", KEY, TOPIC), ("T2266", KEY, None), ("T2261", None, None)],
)
async def test_only_an_x8_with_a_key_listens_to_its_device_topic(make_robot, model, key, topic):
    robot = make_robot(model)
    robot._local_key = key
    assert (await stream_for(robot))._device_topic == topic


def test_a_device_topic_that_ends_the_connection_is_given_up():
    stream = tm.TuyaMobileMQTT(
        SimpleNamespace(sub_topic="live"), on_pose=lambda *a: None, device_topic=TOPIC
    )
    client = MagicMock()
    client.subscribe.return_value = (0, 8)

    def topics():
        return [call.args[0] for call in client.subscribe.call_args_list]

    stream._handle_connect(client, None, None, 0)
    # Its answer says nothing about the live stream.
    stream._handle_subscribe(client, None, 8, [])
    assert stream.subscribed is False
    stream._handle_subscribe(client, None, 7, [])
    assert stream.subscribed is True
    stream._handle_connect(client, None, None, 0)
    assert topics() == ["live", TOPIC] * 2
    stream._handle_connect(client, None, None, 0)
    stream._handle_connect(client, None, None, 0)
    assert topics() == ["live", TOPIC] * 2 + ["live"] * 2


def test_a_failing_handler_does_not_reach_the_network_thread():
    stream = tm.TuyaMobileMQTT(
        SimpleNamespace(), on_pose=lambda *a: None, device_topic=TOPIC, local_key=KEY,
        on_device_message=MagicMock(side_effect=RuntimeError),
    )
    stream._handle_message(None, None, SimpleNamespace(topic=TOPIC, payload=b"junk"))
    stream._on_device_message.assert_called_once_with(None)


@pytest.mark.asyncio
async def test_a_known_zone_is_not_replaced_by_an_announced_file(make_robot):
    robot, stream = await robot_with_stream(make_robot)
    burst(stream, dock=_DOCK)
    for at in (0.1, 0.4):
        await robot.async_set_nogo_zones(add_forbidden=[(at, at, at + 0.1, at + 0.1)])
    for call in robot._spawn.call_args_list:
        call.args[0].close()
    robot._spawn.reset_mock()
    robot.async_send_command.reset_mock()
    # The file of the first save arrives after the second one.
    serve(robot, ZONE)
    await announce(robot, stream)
    await robot.async_set_nogo_zones(add_forbidden=[(0.7, 0.7, 0.8, 0.8)])
    assert len(sent_zones(robot)["forbiddenZones"]) == 3


@pytest.mark.asyncio
async def test_an_announced_file_never_opens_zone_saving(make_robot):
    robot, stream = await robot_with_stream(make_robot)
    wall = bytes([2, 1]) + struct.pack(">4h", 0, 0, 50, 60)
    serve(robot, ZONE + bytes([8]) + ZONE[1:] + wall)
    await announce(robot, stream)
    shown = robot._map_data
    assert [len(shown.forbidden_zones), len(shown.ban_mop_zones), len(shown.virtual_walls)] == [1] * 3
    assert not robot.nogo_zones_supported


@pytest.mark.asyncio
async def test_a_newer_stored_file_replaces_the_names_and_zones_of_an_older_one(make_robot):
    robot, _ = await robot_with_stream(make_robot)
    serve(robot, NAMES + ZONE)
    await robot.async_refresh_legacy_map()
    serve(robot, NAMES.replace(b"Den", b"Gym") + bytes([3, 2]) + ZONE[2:] * 2)
    await robot.async_refresh_legacy_map()
    assert [room["name"] for room in robot.data.rooms] == ["Gym", "Hall"]
    assert len(robot._map_data.forbidden_zones) == 2


@pytest.mark.asyncio
async def test_announced_names_and_zones_are_no_cloud_copy(make_robot):
    robot, stream = await robot_with_stream(make_robot)
    robot._cloud_channels = {tm.MMI_ROOM_NAME, tm.MMI_FORBIDDEN_ZONES}
    serve(robot, NAMES + ZONE)
    await announce(robot, stream)
    assert robot._cloud_channels == set()


@pytest.mark.asyncio
async def test_the_last_file_announced_during_a_load_is_read_once(make_robot):
    robot, _ = await robot_with_stream(make_robot)
    storage, inner = robot._map_storage, robot._map_storage.async_fetch_map

    async def fetch(*args):
        storage.async_fetch_map = inner
        for path in ("/older", PATH, None):
            assert await robot.async_refresh_legacy_map(pushed_path=path) is False
        return await inner(*args)

    storage.async_fetch_map = fetch
    session = serve(robot)
    assert await robot.async_refresh_legacy_map()
    serve(robot, NAMES)
    robot._spawn.assert_called_once()
    load = robot._spawn.call_args.args[0]
    robot._spawn.reset_mock()
    assert await load
    assert f"{PATH}?" in session.get.call_args.args[0]
    robot._spawn.assert_not_called()


@pytest.mark.asyncio
async def test_each_announced_file_gets_fresh_credentials(make_robot):
    robot, stream = await robot_with_stream(make_robot)
    client = robot._map_storage._client
    client.request.reset_mock()
    for trailer in (NAMES, NAMES, NAMES + ZONE):
        serve(robot, trailer)
        await announce(robot, stream)
    asked = [call.args[0] for call in client.request.call_args_list]
    assert len([name for name in asked if name.endswith("storage.config.get")]) == 3


@pytest.mark.asyncio
async def test_a_path_that_cannot_be_signed_loads_nothing(make_robot):
    robot, stream = await robot_with_stream(make_robot)
    session = serve(robot, NAMES)
    session.get.reset_mock()
    await announce(robot, stream, announcement("/\ud800"))
    session.get.assert_not_called()
    assert [room["name"] for room in robot.data.rooms] == ["Room 0", "Room 1"]


@pytest.mark.parametrize("failed", [True, False])
def test_an_answer_for_the_device_topic_leaves_the_live_one(failed):
    stream = tm.TuyaMobileMQTT(
        SimpleNamespace(sub_topic="live"), on_pose=lambda *a: None, device_topic=TOPIC
    )
    client = MagicMock()
    client.subscribe.return_value = (0, 8)
    stream._handle_connect(client, None, None, 0)
    stream._handle_subscribe(client, None, 7, [SimpleNamespace(is_failure=False)])
    stream._handle_subscribe(client, None, 8, [SimpleNamespace(is_failure=failed)])
    assert stream.subscribed is True


@pytest.mark.asyncio
async def test_each_known_kind_is_kept_on_its_own(make_robot):
    robot, stream = await robot_with_stream(make_robot)
    push(stream, tm.MMI_VIRTUAL_WALL, b"\x04\x08\x02\x10\x04" * 2)
    walls = robot._map_data.virtual_walls
    assert robot._live_layers.known == {tm.MMI_VIRTUAL_WALL} and len(walls) == 2
    serve(robot, ZONE + bytes([2, 1]) + struct.pack(">4h", 0, 0, 50, 60))
    await announce(robot, stream)
    assert len(robot._map_data.forbidden_zones) == 1
    assert robot._map_data.virtual_walls == walls


@pytest.mark.asyncio
async def test_an_announced_file_without_credentials_changes_nothing(make_robot):
    robot, stream = await robot_with_stream(make_robot)
    session = serve(robot, NAMES)
    session.get.reset_mock()
    robot._map_storage._client.request.side_effect = RuntimeError
    await announce(robot, stream)
    session.get.assert_not_called()
    assert [room["name"] for room in robot.data.rooms] == ["Room 0", "Room 1"]
