"""The X8 lists saved maps; the one in use is a fixed file."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.robovac_mqtt.api import tuya_mqtt as tm
from custom_components.robovac_mqtt.api.tuya_map import TuyaMapError, parse_map_blob

from .test_tuya_map import old_header_blob
from .test_tuya_storage import PREFIX, UNLISTED_CONFIG, FakeStream
from .test_unread_map_edits import make_robot_fixture  # noqa: F401
from .test_x8_live_map import _NAMES, push, stream_for
from .test_x8_pushed_map import NAMES, ORIGIN, ROWS, ZONE, announce, robot_with_stream

SAVED = f"{PREFIX}/100-show_map_7"
TRAIL = b"\x04" * 30
GREEN = bytes([6, 1, 0, 7]) + b"Green"


def saved_file(trailer=NAMES, map_id=7, trail=TRAIL, tail=b"_"):
    """A saved map: 64 bytes of text, the map, the trail."""
    body = map_id.to_bytes(2, "big") + old_header_blob(ROWS, trailer=trailer, origin=ORIGIN)[2:]
    head = b"1700000100_1700000900_13_25_%d_%d" % (len(body), len(trail)) + tail
    return head.ljust(64, b"\0") + body + trail


def serve(robot, current=b"", saved=b"", listing=None, status=200):
    """Answer by path: the map in use, the saved one. Returns the paths asked for."""
    asked = []
    storage = robot._ensure_map_storage()
    files = {"lay.bin": current or old_header_blob(ROWS, origin=ORIGIN), "show_map_7": saved}

    def get(url, **_):
        path = url.split("?")[0]
        asked.append(path.rsplit("/", 1)[1].split("-")[-1])
        found = asked[-1] in files
        response = SimpleNamespace(
            status=status if asked[-1] != "lay.bin" else 200,
            content=FakeStream(files[asked[-1]] if found else b""),
        )
        return MagicMock(
            __aenter__=AsyncMock(return_value=response), __aexit__=AsyncMock(return_value=False)
        )

    async def request(action, data=None, version="1.0"):
        if action.endswith("file.list"):
            return {"datas": [{"file": SAVED, "time": 5}] if listing is None else listing}
        return UNLISTED_CONFIG if "storage" in action else None

    storage._websession.get = MagicMock(side_effect=get)
    storage._client.request = AsyncMock(side_effect=request)
    return asked


def names_of(robot):
    return [room["name"] for room in robot.data.rooms]


@pytest.mark.parametrize("trail", [b"", TRAIL])
@pytest.mark.parametrize("tail", [b"_", b"_a", b"_b_2", b""])
def test_reads_a_saved_map(trail, tail):
    parsed = parse_map_blob(saved_file(trail=trail, tail=tail), y_up=True)
    assert parsed.map_id == 7 and parsed.room_names == {0: "Den", 1: "Hall"}


@pytest.mark.parametrize(
    "head", [b"1_2_3_4_0_0_", b"1_2_3_4_99999999_0_", b"1_2_3_4_50_99999999_", b"1_2_3_4_5_"]
)
def test_wrong_lengths_are_refused(head):
    with pytest.raises(TuyaMapError):
        parse_map_blob(head.ljust(64, b"\0") + old_header_blob(ROWS)[:40], y_up=True)


def test_a_map_longer_than_the_file_is_refused():
    body = old_header_blob(ROWS, origin=ORIGIN)
    size = 64 + len(body) + len(TRAIL)
    for claimed in range(size - len(TRAIL) - 5, 2 * size):
        head = b"1_2_3_4_%d_%d_" % (claimed, len(TRAIL))
        with pytest.raises(TuyaMapError, match="shorter than its text"):
            parse_map_blob(head.ljust(64, b"\0") + body + TRAIL, y_up=True)


def test_only_the_x8_skips_the_text():
    assert parse_map_blob(saved_file(), top_down=True).map_id == 7
    with pytest.raises(TuyaMapError):
        parse_map_blob(saved_file())


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["T2261", "T2262", "T2261EV"])
async def test_the_map_in_use_is_loaded_not_a_listed_one(make_robot, model):
    robot = make_robot(model)
    asked = serve(robot, saved=b"\0" * 64)
    assert await robot.async_ensure_legacy_map()
    assert asked[0] == "lay.bin" and len(robot.data.rooms) == 2
    assert await robot._map_storage.async_map_version("dev1") is None


@pytest.mark.asyncio
async def test_another_robot_still_loads_the_listed_map(make_robot):
    robot = make_robot("T2266")
    asked = serve(robot, saved=old_header_blob(ROWS, origin=ORIGIN))
    assert await robot.async_ensure_legacy_map()
    assert asked == ["show_map_7"]


@pytest.mark.asyncio
async def test_a_listed_map_held_from_before_does_not_block_the_one_in_use(make_robot):
    robot = make_robot("T2261")
    serve(robot)
    await robot.async_ensure_legacy_map()
    robot._map_version = f"5:{SAVED}"
    assert await robot.async_refresh_legacy_map()


@pytest.mark.asyncio
async def test_names_come_from_the_saved_copy(make_robot):
    robot = make_robot("T2261")
    asked = serve(robot, saved=saved_file(NAMES + ZONE))
    drawn = []
    robot._rerender_map = lambda: drawn.append(dict(robot._map_data.room_names))
    assert await robot.async_ensure_legacy_map()
    assert drawn[-1] == {0: "Den", 1: "Hall"}
    assert asked == ["lay.bin", "show_map_7"]
    assert names_of(robot) == ["Den", "Hall"]
    assert robot._map_data.room_names == {0: "Den", 1: "Hall"}
    # Zones of a saved map are never held.
    assert robot._map_data.forbidden_zones == [] and robot._live_layers.known == set()
    # A later copy brings a rename; one that is gone keeps the names.
    serve(robot, saved=saved_file(GREEN))
    assert await robot.async_refresh_legacy_map()
    assert names_of(robot)[0] == "Green"
    serve(robot, status=404)
    assert await robot.async_refresh_legacy_map()
    assert names_of(robot)[0] == "Green"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("saved", "listing"),
    [
        (saved_file(map_id=8), None),
        (saved_file(b""), None),
        (saved_file(bytes([6, 1, 9, 5]) + b"Old"), None),
        (b"\0" * 64, None),
        (b"", []),
        (b"", [{"file": f"{PREFIX}/layout/lay.bin", "time": 5}]),
    ],
    ids=["another map", "no names", "unmapped room", "empty file", "none listed", "layout only"],
)
async def test_a_saved_copy_of_no_use_changes_nothing(make_robot, saved, listing):
    robot = make_robot("T2261")
    asked = serve(robot, saved=saved, listing=listing)
    assert await robot.async_ensure_legacy_map()
    assert asked == ["lay.bin"] + ["show_map_7"] * (listing is None)
    assert names_of(robot) == ["Room 0", "Room 1"]


@pytest.mark.asyncio
async def test_a_room_that_is_gone_is_not_named(make_robot):
    robot = make_robot("T2261")
    serve(robot, current=old_header_blob([b"\x00" * 40] * 40, origin=ORIGIN), saved=saved_file())
    await robot.async_ensure_legacy_map()
    assert names_of(robot) == ["Den"]


@pytest.mark.asyncio
async def test_the_cloud_layer_is_asked_before_the_saved_copy(make_robot):
    robot = make_robot("T2261")
    asked = serve(robot, saved=saved_file(GREEN))
    robot._map_storage.async_map_layers = AsyncMock(return_value={tm.MMI_ROOM_NAME: _NAMES})
    await robot.async_ensure_legacy_map()
    assert asked == ["lay.bin"] and names_of(robot) == ["Attic", "Barn"]


@pytest.mark.asyncio
async def test_a_live_table_without_names_changes_nothing(make_robot):
    robot, stream = await robot_with_stream(make_robot)
    push(stream, tm.MMI_ROOM_NAME, _NAMES)
    push(stream, tm.MMI_ROOM_NAME, b"\x00")
    assert robot._legacy_room_names == {0: "Attic", 1: "Barn"}


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["live", "announced"])
async def test_names_the_robot_sent_win_over_the_saved_copy(make_robot, source):
    robot, stream = await robot_with_stream(make_robot)
    if source == "live":
        push(stream, tm.MMI_ROOM_NAME, _NAMES)
    else:
        serve(robot, current=old_header_blob(ROWS, trailer=NAMES, origin=ORIGIN))
        body = {"protocol": 601, "data": {"mapPath": f"{PREFIX}/layout/lay.bin"}}
        await announce(robot, stream, body)
    held = names_of(robot)
    assert held != ["Room 0", "Room 1"]
    asked = serve(robot, saved=saved_file(GREEN))
    assert await robot.async_refresh_legacy_map()
    assert asked == ["lay.bin"] and names_of(robot) == held


@pytest.mark.asyncio
async def test_live_names_replace_those_of_the_saved_copy(make_robot):
    robot = make_robot("T2261")
    serve(robot, saved=saved_file())
    await robot.async_ensure_legacy_map()
    push(await stream_for(robot), tm.MMI_ROOM_NAME, _NAMES)
    assert names_of(robot) == ["Attic", "Barn"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["map", "names", "closing"])
async def test_a_saved_copy_that_arrives_late_is_not_used(make_robot, change):
    robot = make_robot("T2261")
    serve(robot, listing=[])
    await robot.async_ensure_legacy_map()
    stream = await stream_for(robot)
    saved = parse_map_blob(saved_file(), y_up=True)

    async def fetch(_device, _map_id):
        if change == "map":
            robot._blob_map_id = 8
        elif change == "names":
            push(stream, tm.MMI_ROOM_NAME, _NAMES)
        else:
            robot._closing = True
        return saved

    robot._map_storage.async_fetch_saved_map = fetch
    await robot._async_read_saved_names(robot._map_storage, 7)
    assert "Den" not in names_of(robot)
    assert tm.MMI_ROOM_NAME not in robot._cloud_channels


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["map file", "cloud layer"])
async def test_names_of_the_map_in_use_win_over_the_saved_copy(make_robot, source):
    robot = make_robot("T2261")
    current = old_header_blob(ROWS, trailer=NAMES if source == "map file" else b"", origin=ORIGIN)
    current = b"\x00\x07" + current[2:]
    serve(robot, current=current, saved=saved_file(GREEN))
    if source == "cloud layer":
        robot._map_storage.async_map_layers = AsyncMock(return_value={tm.MMI_ROOM_NAME: _NAMES})
    await robot.async_ensure_legacy_map()
    held = names_of(robot)
    # The next read of the layers fails.
    robot._map_storage.async_map_layers = AsyncMock(return_value={})
    await robot.async_refresh_legacy_map()
    assert names_of(robot) == held and "Green" not in held
    assert len(robot._map_data.room_names) == 2


@pytest.mark.asyncio
async def test_a_later_copy_brings_a_rename_after_a_restart(make_robot):
    before = make_robot("T2261")
    serve(before, saved=saved_file())
    await before.async_ensure_legacy_map()
    robot = make_robot("T2261")
    robot._restore_live_map_data(before._live_map_data_doc())
    serve(robot, saved=saved_file(GREEN))
    await robot.async_ensure_legacy_map()
    assert names_of(robot)[0] == "Green"


@pytest.mark.asyncio
async def test_cloud_names_read_meanwhile_win_over_a_late_saved_copy(make_robot):
    robot = make_robot("T2261")
    serve(robot, listing=[])
    await robot.async_ensure_legacy_map()

    async def fetch(_device, _map_id):
        robot._on_legacy_meta(tm.MMI_ROOM_NAME, _NAMES, live=False)
        robot._cloud_channels.add(tm.MMI_ROOM_NAME)
        return parse_map_blob(saved_file(), y_up=True)

    robot._map_storage.async_fetch_saved_map = fetch
    await robot._async_read_saved_names(robot._map_storage, 7)
    assert names_of(robot) == ["Attic", "Barn"]


@pytest.mark.asyncio
async def test_the_same_names_sent_live_end_the_saved_copy(make_robot):
    robot = make_robot("T2261")
    serve(robot, saved=saved_file(bytes([6, 2, 0, 7]) + b"Attic" + bytes([1, 6]) + b"Barn"))
    await robot.async_ensure_legacy_map()
    push(await stream_for(robot), tm.MMI_ROOM_NAME, _NAMES)
    assert robot._map_data.room_names == {0: "Attic", 1: "Barn"}
    serve(robot, saved=saved_file(GREEN))
    await robot.async_refresh_legacy_map()
    assert names_of(robot) == ["Attic", "Barn"]


@pytest.mark.asyncio
async def test_the_same_names_in_the_cloud_layer_end_the_saved_copy(make_robot):
    robot = make_robot("T2261")
    serve(robot, saved=saved_file(bytes([6, 2, 0, 7]) + b"Attic" + bytes([1, 6]) + b"Barn"))
    await robot.async_ensure_legacy_map()
    serve(robot, saved=saved_file(GREEN))
    robot._map_storage.async_map_layers = AsyncMock(return_value={tm.MMI_ROOM_NAME: _NAMES})
    await robot.async_refresh_legacy_map()
    assert names_of(robot) == ["Attic", "Barn"]


@pytest.mark.asyncio
async def test_a_later_copy_is_used_after_a_room_is_gone(make_robot):
    robot = make_robot("T2261")
    serve(robot, saved=saved_file())
    await robot.async_ensure_legacy_map()
    one_room = old_header_blob([b"\x00" * 40] * 40, origin=ORIGIN)
    serve(robot, current=one_room, saved=saved_file(GREEN))
    await robot.async_refresh_legacy_map()
    assert names_of(robot) == ["Green"]


@pytest.mark.asyncio
async def test_a_failed_cloud_read_does_not_bring_the_saved_copy_back(make_robot):
    robot = make_robot("T2261")
    serve(robot, saved=saved_file(bytes([6, 2, 0, 7]) + b"Attic" + bytes([1, 6]) + b"Barn"))
    await robot.async_ensure_legacy_map()
    for layers in ({tm.MMI_ROOM_NAME: _NAMES}, {}):
        serve(robot, saved=saved_file(GREEN))
        robot._map_storage.async_map_layers = AsyncMock(return_value=layers)
        await robot.async_refresh_legacy_map()
        assert names_of(robot) == ["Attic", "Barn"]


@pytest.mark.asyncio
async def test_a_cloud_table_without_names_does_not_block_a_later_copy(make_robot):
    robot = make_robot("T2261")
    serve(robot, saved=saved_file())
    await robot.async_ensure_legacy_map()
    serve(robot, saved=saved_file(GREEN))
    for layers, first in (({tm.MMI_ROOM_NAME: b"\x00"}, "Den"), ({}, "Green")):
        robot._map_storage.async_map_layers = AsyncMock(return_value=layers)
        await robot.async_refresh_legacy_map()
        assert names_of(robot)[0] == first


@pytest.mark.asyncio
async def test_another_map_with_the_same_names_keeps_its_own(make_robot):
    robot = make_robot("T2261")
    serve(robot, saved=saved_file())
    await robot.async_ensure_legacy_map()
    other = (8).to_bytes(2, "big") + old_header_blob(ROWS, trailer=NAMES, origin=ORIGIN)[2:]
    serve(robot, current=other, saved=saved_file(GREEN, map_id=8), listing=[
        {"file": SAVED, "time": 5, "extend": "MAP_8"}
    ])
    await robot.async_refresh_legacy_map()
    assert names_of(robot) == ["Den", "Hall"]


@pytest.mark.asyncio
async def test_a_room_that_returns_gets_its_name_again(make_robot):
    robot = make_robot("T2261")
    serve(robot, saved=saved_file())
    await robot.async_ensure_legacy_map()
    one_room = old_header_blob([b"\x00" * 40] * 40, origin=ORIGIN)
    serve(robot, current=one_room, saved=b"\0" * 64)
    await robot.async_refresh_legacy_map()
    serve(robot, saved=saved_file())
    await robot.async_refresh_legacy_map()
    assert names_of(robot) == ["Den", "Hall"]


@pytest.mark.asyncio
async def test_the_same_names_announced_end_the_saved_copy(make_robot):
    robot, stream = await robot_with_stream(make_robot)
    serve(robot, saved=saved_file())
    await robot.async_refresh_legacy_map()
    assert names_of(robot) == ["Den", "Hall"]
    current = b"\x00\x07" + old_header_blob(ROWS, trailer=NAMES, origin=ORIGIN)[2:]
    serve(robot, current=current)
    body = {"protocol": 601, "data": {"mapPath": f"{PREFIX}/layout/lay.bin"}}
    await announce(robot, stream, body)
    serve(robot, saved=saved_file(GREEN))
    await robot.async_refresh_legacy_map()
    assert names_of(robot) == ["Den", "Hall"]


@pytest.mark.asyncio
@pytest.mark.parametrize("frame", [b"\0", b"\x02\x08\x01", b"\xff\xff\xff"])
async def test_a_live_table_without_names_does_not_block_a_later_copy(make_robot, frame):
    robot = make_robot("T2261")
    serve(robot, saved=saved_file())
    await robot.async_ensure_legacy_map()
    push(await stream_for(robot), tm.MMI_ROOM_NAME, frame)
    serve(robot, saved=saved_file(GREEN))
    await robot.async_refresh_legacy_map()
    assert names_of(robot)[0] == "Green"


@pytest.mark.asyncio
@pytest.mark.parametrize("names", [GREEN, NAMES], ids=["other names", "the same names"])
async def test_names_that_appear_in_the_map_file_replace_those_of_the_copy(make_robot, names):
    robot = make_robot("T2261")
    serve(robot, saved=saved_file())
    await robot.async_ensure_legacy_map()
    map_id = robot._blob_map_id.to_bytes(2, "big")
    current = map_id + old_header_blob(ROWS, trailer=names, origin=ORIGIN)[2:]
    first = "Green" if names is GREEN else "Den"
    for saved in (saved_file(), saved_file(bytes([6, 1, 0, 5]) + b"Old")):
        serve(robot, current=current, saved=saved)
        await robot.async_refresh_legacy_map()
        assert names_of(robot)[0] == robot._map_data.room_names[0] == first


@pytest.mark.asyncio
async def test_an_empty_cloud_layer_keeps_names_of_the_map_file(make_robot):
    robot = make_robot("T2261")
    serve(robot, saved=saved_file())
    await robot.async_ensure_legacy_map()
    map_id = robot._blob_map_id.to_bytes(2, "big")
    serve(robot, current=map_id + old_header_blob(ROWS, trailer=NAMES, origin=ORIGIN)[2:])
    robot._map_storage.async_map_layers = AsyncMock(return_value={tm.MMI_ROOM_NAME: b""})
    await robot.async_refresh_legacy_map()
    assert names_of(robot) == ["Den", "Hall"]
    assert tm.MMI_ROOM_NAME not in robot._cloud_channels


@pytest.mark.asyncio
async def test_cloud_names_stay_when_the_map_file_gets_names(make_robot):
    robot = make_robot("T2261")
    serve(robot, listing=[])
    robot._map_storage.async_map_layers = AsyncMock(return_value={tm.MMI_ROOM_NAME: _NAMES})
    await robot.async_ensure_legacy_map()
    map_id = robot._blob_map_id.to_bytes(2, "big")
    serve(robot, current=map_id + old_header_blob(ROWS, trailer=NAMES, origin=ORIGIN)[2:])
    robot._map_storage.async_map_layers = AsyncMock(return_value={})
    await robot.async_refresh_legacy_map()
    assert names_of(robot) == ["Attic", "Barn"]
