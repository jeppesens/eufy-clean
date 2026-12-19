"""Unit tests for api/tuya_map.py: Tuya Cloud T2278 SCAnkerMap/SCAnkerRoom decoding."""

from __future__ import annotations

import gzip
import struct
import zlib

import pytest

from custom_components.robovac_mqtt.api.map_render import MAX_MAP_PIXELS, render_map
from custom_components.robovac_mqtt.api.tuya_map import (
    TUYA_MAP_CHANNEL_DYNAMIC_DATA,
    TUYA_MAP_CHANNEL_MAP,
    TUYA_MAP_CHANNEL_PATH,
    TUYA_MAP_CHANNEL_RESTRICTED_ZONE,
    TUYA_MAP_CHANNEL_ROOM_OUTLINE,
    TUYA_MAP_CHANNEL_ROOM_PARAMS,
    decode_sc_anker_map,
    decode_sc_anker_room,
    decode_tuya_cloud_map,
    decode_tuya_cloud_path,
    decode_tuya_cloud_pose,
    fetch_tuya_cloud_map_channels,
    fetch_tuya_cloud_path,
    fetch_tuya_cloud_pose,
)
from custom_components.robovac_mqtt.const import (
    TUYA_PRODUCT_MODELS,
    uses_tuya_cloud_map,
)
from custom_components.robovac_mqtt.proto.cloud import common_pb2, stream_pb2
from custom_components.robovac_mqtt.utils import encode_varint

# ---------------------------------------------------------------------------
# Synthetic fixture builders
# ---------------------------------------------------------------------------


def _lz4_compress_literals_only(raw: bytes) -> bytes:
    """Minimal valid raw LZ4 block encoder (literals only) for synthetic tests."""
    if not raw:
        return b""
    n = len(raw)
    out = bytearray()
    if n < 15:
        out.append(n << 4)
    else:
        out.append(0xF0)
        rem = n - 15
        while rem >= 255:
            out.append(255)
            rem -= 255
        out.append(rem)
    out.extend(raw)
    return bytes(out)


def _frame_proto(msg) -> bytes:
    body = msg.SerializeToString()
    return encode_varint(len(body)) + body


def _build_sc_anker_map_bytes(
    *,
    size_x: int = 40,
    size_y: int = 30,
    v_min_x: int = 10,
    v_max_x: int = 29,
    v_min_y: int = 8,
    v_max_y: int = 21,
    map_head_id: int = 1,
    compress: bool = True,
) -> bytes:
    """Build a synthetic 84-byte SCAnkerMap header + signed int8 occupancy grid."""
    grid = bytearray(size_x * size_y)  # 0 = unknown
    for y in range(v_min_y, v_max_y + 1):
        for x in range(v_min_x, v_max_x + 1):
            idx = y * size_x + x
            if x in (v_min_x, v_max_x) or y in (v_min_y, v_max_y):
                # Wall (-128 as unsigned byte = 0x80)
                grid[idx] = 0x80
            else:
                # Free floor (127)
                grid[idx] = 127

    header = struct.pack(
        "<15i5fi",
        1700000000,  # taskBeginDate
        1700000100,  # mapUploadDate
        1,  # mapValid
        0,  # radian
        0,  # force
        0,  # cleanPath
        v_min_x,
        v_max_x,
        v_min_y,
        v_max_y,
        2021041401,  # mapVersion
        0,  # mapValueType
        map_head_id,
        size_x,
        size_y,
        -1.0,  # minX (m)
        -0.75,  # minY (m)
        1.0,  # maxX (m)
        0.75,  # maxY (m)
        0.05,  # resolution (m/px)
        len(grid),
    )
    payload = header + bytes(grid)
    return zlib.compress(payload) if compress else payload


def _build_sc_anker_room_bytes(
    chains: list[tuple[int, list[tuple[int, int]]]],
    *,
    compress: bool = True,
) -> bytes:
    """Build a synthetic SCAnkerRoom polygon payload."""
    parts = [struct.pack("<ii", 1700000100, len(chains))]
    for room_id, points in chains:
        parts.append(struct.pack("<ii", room_id, len(points)))
        for px, py in points:
            parts.append(struct.pack("<iii", px, py, 0))
    payload = b"".join(parts)
    return zlib.compress(payload) if compress else payload


def _build_full_tuya_channels() -> dict[int, bytes]:
    """Build synthetic T2278 channels 2, 4, 5, 6, 7."""
    # Crop box: x0=5, x1=34 (w=29), y0=4, y1=27 (h=23)
    sc_map_zlib = _build_sc_anker_map_bytes()
    ch2_msg = stream_pb2.Map(
        id=1,
        pixels=_lz4_compress_literals_only(sc_map_zlib),
        pixel_size=len(sc_map_zlib),
        info=stream_pb2.MapInfo(
            width=29,
            height=23,
            resolution=5,
            origin=common_pb2.Point(x=-75, y=-55),
            docks=[common_pb2.Pose(x=0, y=0, theta=0)],
        ),
        name="Main Floor",
    )

    # Two room polygons: raw roomId 10 -> id 1 (left half), raw roomId 11 -> id 2 (right half)
    sc_room_zlib = _build_sc_anker_room_bytes(
        [
            (10, [(11, 9), (19, 9), (19, 20), (11, 20)]),
            (11, [(20, 9), (28, 9), (28, 20), (20, 20)]),
        ]
    )
    ch4_msg = stream_pb2.RoomOutline(
        map_id=1,
        width=29,
        height=23,
        resolution=5,
        origin=common_pb2.Point(x=-75, y=-60),
        pixels=_lz4_compress_literals_only(sc_room_zlib),
        pixel_size=len(sc_room_zlib),
    )

    ch5_msg = stream_pb2.RoomParams(
        map_id=1,
        rooms=[
            stream_pb2.RoomParams.Room(id=1, name="Living Room"),
            stream_pb2.RoomParams.Room(id=2, name="Kitchen"),
        ],
    )

    ch6_msg = stream_pb2.RestrictedZone(
        map_id=1,
        virtual_walls=[
            common_pb2.Line(
                p0=common_pb2.Point(x=-20, y=-10),
                p1=common_pb2.Point(x=20, y=-10),
            )
        ],
        forbidden_zones=[
            common_pb2.Quadrangle(
                p0=common_pb2.Point(x=-10, y=0),
                p1=common_pb2.Point(x=10, y=0),
                p2=common_pb2.Point(x=10, y=15),
                p3=common_pb2.Point(x=-10, y=15),
            )
        ],
        ban_mop_zones=[
            common_pb2.Quadrangle(
                p0=common_pb2.Point(x=15, y=0),
                p1=common_pb2.Point(x=25, y=0),
                p2=common_pb2.Point(x=25, y=10),
                p3=common_pb2.Point(x=15, y=10),
            )
        ],
    )

    ch7_msg = stream_pb2.DynamicData(
        cur_pose=common_pb2.Pose(x=5, y=10, theta=157),
    )

    return {
        TUYA_MAP_CHANNEL_MAP: _frame_proto(ch2_msg),
        TUYA_MAP_CHANNEL_ROOM_OUTLINE: _frame_proto(ch4_msg),
        TUYA_MAP_CHANNEL_ROOM_PARAMS: _frame_proto(ch5_msg),
        TUYA_MAP_CHANNEL_RESTRICTED_ZONE: _frame_proto(ch6_msg),
        TUYA_MAP_CHANNEL_DYNAMIC_DATA: _frame_proto(ch7_msg),
    }


# ---------------------------------------------------------------------------
# Constants & model helpers
# ---------------------------------------------------------------------------


def test_t2278_product_model_and_cloud_map_helper():
    """T2278 productId is registered and flagged for Tuya Cloud map fetching."""
    assert TUYA_PRODUCT_MODELS["vbny2iyaapm4wtfx"] == "T2278"
    assert uses_tuya_cloud_map("T2278") is True
    assert uses_tuya_cloud_map("t2278") is True
    assert uses_tuya_cloud_map("T2080A") is False
    assert uses_tuya_cloud_map(None) is False


# ---------------------------------------------------------------------------
# SCAnkerRoom / SCAnkerMap low-level decoders
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("compress", [True, False])
def test_decode_sc_anker_room_valid(compress):
    raw = _build_sc_anker_room_bytes(
        [(10, [(1, 2), (3, 4), (5, 6)])], compress=compress
    )
    chains = decode_sc_anker_room(raw)
    assert chains == [(10, [(1, 2), (3, 4), (5, 6)])]


def test_decode_sc_anker_room_truncated():
    with pytest.raises(ValueError, match="too short"):
        decode_sc_anker_room(b"\x00\x01\x02")


def test_decode_sc_anker_map_crops_and_rasterizes_rooms():
    raw_map = _build_sc_anker_map_bytes()
    chains = [
        (10, [(11, 9), (19, 9), (19, 20), (11, 20)]),
        (11, [(20, 9), (28, 9), (28, 20), (20, 20)]),
    ]
    md, head_id = decode_sc_anker_map(
        raw_map,
        room_chains=chains,
        room_names={1: "Living Room", 2: "Kitchen"},
    )
    assert head_id == 1
    assert (md.width, md.height) == (29, 23)
    assert md.resolution == 5
    assert md.room_names == {1: "Living Room", 2: "Kitchen"}
    assert md.room_pixels is not None
    assert len(md.room_pixels) == 29 * 23

    # Verify a point inside Room 1 (full grid (15, 15) -> cropped (10, 11))
    cell_r1 = md.room_pixels[11 * md.width + 10]
    assert cell_r1 >> 2 == 1
    assert cell_r1 & 3 == 2

    # Verify a point inside Room 2 (full grid (24, 15) -> cropped (19, 11))
    cell_r2 = md.room_pixels[11 * md.width + 19]
    assert cell_r2 >> 2 == 2
    assert cell_r2 & 3 == 2

    # Verify wall pixel (full grid (10, 15) -> cropped (5, 11)) is NOT overwritten by room polygon
    cell_wall = md.room_pixels[11 * md.width + 5]
    assert cell_wall & 3 == 1


# ---------------------------------------------------------------------------
# Full multi-channel Tuya Cloud map pipeline
# ---------------------------------------------------------------------------


def test_decode_tuya_cloud_map_full_pipeline_and_render():
    channels = _build_full_tuya_channels()
    snap = decode_tuya_cloud_map(channels)
    assert snap is not None
    assert snap.map_id == 1
    assert snap.map_name == "Main Floor"
    assert snap.docks == [(0, 0, 0)]
    assert snap.pose == (5, 10, 157)
    assert [r["name"] for r in snap.rooms] == ["Living Room", "Kitchen"]

    md = snap.map_data
    assert (md.width, md.height) == (29, 23)
    assert (md.origin_x, md.origin_y) == (-75, -55)
    assert len(md.virtual_walls) == 1
    assert len(md.forbidden_zones) == 1
    assert len(md.ban_mop_zones) == 1

    # Tap-a-room lookup works in normalized image coordinates
    # Cropped (10, 11) in Y-up -> nx = 10/29, ny = (23 - 1 - 11)/23
    assert md.room_id_at_normalized(10 / 29, 11 / 23) == 1
    assert md.room_id_at_normalized(19 / 29, 11 / 23) == 2

    # Renders a valid PNG through the shared map_render pipeline
    png = render_map(md, max_px=256)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"


def test_decode_tuya_cloud_map_only_channel_2():
    """Works gracefully when optional channels 4/5/6/7 are absent."""
    channels = {TUYA_MAP_CHANNEL_MAP: _build_full_tuya_channels()[TUYA_MAP_CHANNEL_MAP]}
    snap = decode_tuya_cloud_map(channels)
    assert snap is not None
    assert snap.map_id == 1
    assert not snap.rooms
    assert snap.pose is None
    png = render_map(snap.map_data, max_px=128)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"


def test_decode_tuya_cloud_map_missing_channel_2_returns_none():
    assert decode_tuya_cloud_map({}) is None
    assert decode_tuya_cloud_map({TUYA_MAP_CHANNEL_MAP: b""}) is None


@pytest.mark.asyncio
async def test_fetch_tuya_cloud_map_channels_skips_optional_when_ch2_empty():
    called: list[int] = []

    async def fetcher(ch: int) -> bytes:
        called.append(ch)
        return b""

    assert await fetch_tuya_cloud_map_channels(fetcher) is None
    assert called == [TUYA_MAP_CHANNEL_MAP]


@pytest.mark.asyncio
async def test_fetch_tuya_cloud_map_channels_tolerates_optional_channel_errors():
    channels = _build_full_tuya_channels()

    async def fetcher(ch: int) -> bytes:
        if ch == TUYA_MAP_CHANNEL_RESTRICTED_ZONE:
            raise RuntimeError("transient error")
        return channels.get(ch, b"")

    fetched = await fetch_tuya_cloud_map_channels(fetcher)
    del channels[TUYA_MAP_CHANNEL_RESTRICTED_ZONE]
    assert fetched == channels


def test_decode_tuya_cloud_pose():
    ch7 = _build_full_tuya_channels()[TUYA_MAP_CHANNEL_DYNAMIC_DATA]
    assert decode_tuya_cloud_pose(ch7) == (5, 10, 157)
    assert decode_tuya_cloud_pose(b"") is None
    assert decode_tuya_cloud_pose(_frame_proto(stream_pb2.DynamicData())) is None


@pytest.mark.asyncio
async def test_fetch_tuya_cloud_pose_fetches_only_channel_7():
    channels = _build_full_tuya_channels()
    called: list[int] = []

    async def fetcher(ch: int) -> bytes:
        called.append(ch)
        return channels.get(ch, b"")

    pose = await fetch_tuya_cloud_pose(fetcher)
    assert pose == (5, 10, 157)
    assert called == [TUYA_MAP_CHANNEL_DYNAMIC_DATA]


def test_decode_sc_anker_map_rejects_empty_placeholder_during_relocalization():
    """Transient empty/default-bounds maps (e.g. undocking/docking) are rejected."""
    # Default 400x400 sentinel bounds (SCAnkerMap.java)
    header_sentinel = struct.pack(
        "<15i5fi",
        0, 0, 1, 0, 0, 0,
        400, 400, 400, 400,
        1, 0, 1, 800, 800,
        -20.0, -20.0, 20.0, 20.0, 0.05,
        800 * 800,
    )
    with pytest.raises(ValueError, match="Empty SCAnkerMap active bounds"):
        decode_sc_anker_map(header_sentinel + bytes(800 * 800))

    # Valid bounds but all pixels are 0 (unknown / transparent)
    header_blank = struct.pack(
        "<15i5fi",
        0, 0, 1, 0, 0, 0,
        10, 20, 10, 20,
        1, 0, 1, 40, 30,
        -1.0, -1.0, 1.0, 1.0, 0.05,
        40 * 30,
    )
    with pytest.raises(ValueError, match="no explored floor or wall pixels"):
        decode_sc_anker_map(header_blank + bytes(40 * 30))


def test_decode_tuya_cloud_map_converts_y_down_bounds_without_clipping_bottom():
    """Header vMinY/vMaxY are Y-down (sizeY - y); converting them preserves the bottom wall and matches MapInfo.origin."""
    # Asymmetric vertical content in Y-up rows [5..13] on a 30-row grid:
    # Y-down header bounds are v_min_y = 30 - 13 = 17, v_max_y = 30 - 5 = 25.
    size_x, size_y = 40, 30
    grid = bytearray(size_x * size_y)
    for y in range(5, 14):
        for x in range(10, 29):
            grid[y * size_x + x] = 0x80 if y == 5 else 127
    header = struct.pack(
        "<15i5fi",
        0, 0, 1, 0, 0, 0,
        10, 28, 17, 25,
        1, 0, 1, size_x, size_y,
        -1.0, -0.75, 1.0, 0.75, 0.05,
        size_x * size_y,
    )
    z = zlib.compress(header + bytes(grid))
    ch2_msg = stream_pb2.Map(
        id=1,
        pixels=_lz4_compress_literals_only(z),
        pixel_size=len(z),
        info=stream_pb2.MapInfo(
            width=28,
            height=18,
            resolution=5,
            origin=common_pb2.Point(x=-75, y=-75),
        ),
    )
    snap = decode_tuya_cloud_map({TUYA_MAP_CHANNEL_MAP: _frame_proto(ch2_msg)})
    assert snap is not None
    md = snap.map_data
    # y0 = 30 - (25 + 5) = 0, y1 = 30 - (17 - 5) = 18 -> origin_y = -75 (matches MapInfo.origin.y)
    assert (md.width, md.height) == (28, 18)
    assert (md.origin_x, md.origin_y) == (-75, -75)
    assert md.room_pixels is not None
    # Bottom wall at full-grid (15, 5) -> cropped (10, 5) is preserved (not clipped!)
    assert (md.room_pixels[5 * md.width + 10] & 3) == 1


def _pack_sign_mag(val: int) -> bytes:
    if val < 0:
        return (0x8000 | (-val)).to_bytes(2, "big")
    return val.to_bytes(2, "big")


def test_decode_tuya_cloud_path_sign_magnitude_and_flags():
    """Channel 3 uses 5-byte big-endian sign-magnitude (x, y) + stream.proto flags."""
    raw = b"".join([
        _pack_sign_mag(33) + _pack_sign_mag(0) + bytes([0x1C]),     # break + NAVIGATION (12)
        _pack_sign_mag(34) + _pack_sign_mag(-2) + bytes([0x0C]),    # NAVIGATION (12)
        _pack_sign_mag(29) + _pack_sign_mag(-1) + bytes([0x10]),    # break + SWEEP (0)
        _pack_sign_mag(-15) + _pack_sign_mag(-45) + bytes([0x00]),  # SWEEP (0)
        _pack_sign_mag(10) + _pack_sign_mag(20) + bytes([0x0F]),    # HIDE (15) -> skipped
        _pack_sign_mag(50) + _pack_sign_mag(60) + bytes([0x00]),    # SWEEP after HIDE -> break
    ])
    pts = decode_tuya_cloud_path(raw)
    assert pts == [
        (33, 0, 0x13),      # CompletePath.NAVI (3) | _PATH_NEW (0x10)
        (34, -2, 0x03),     # CompletePath.NAVI (3)
        (29, -1, 0x10),     # CompletePath.SWEEP (0) | _PATH_NEW (0x10)
        (-15, -45, 0x00),   # CompletePath.SWEEP (0)
        (50, 60, 0x10),     # CompletePath.SWEEP (0) | _PATH_NEW forced after HIDE
    ]
    assert not decode_tuya_cloud_path(b"")
    assert not decode_tuya_cloud_path(b"\x00\x01")


@pytest.mark.asyncio
async def test_fetch_tuya_cloud_path_and_snapshot_integration():
    raw_path = (
        _pack_sign_mag(10) + _pack_sign_mag(20) + bytes([0x10])
        + _pack_sign_mag(30) + _pack_sign_mag(-40) + bytes([0x00])
    )
    channels = _build_full_tuya_channels()
    channels[TUYA_MAP_CHANNEL_PATH] = raw_path
    called: list[int] = []

    async def fetcher(ch: int) -> bytes:
        called.append(ch)
        return channels.get(ch, b"")

    pts = await fetch_tuya_cloud_path(fetcher)
    assert pts == [(10, 20, 0x10), (30, -40, 0x00)]
    assert called == [TUYA_MAP_CHANNEL_PATH]

    snap = decode_tuya_cloud_map(channels)
    assert snap is not None
    assert snap.path == [(10, 20, 0x10), (30, -40, 0x00)]


# ---------------------------------------------------------------------------
# Damaged and unusual payloads
# ---------------------------------------------------------------------------


def _map_channel(payload: bytes, *, pixel_size: int | None = None, **fields) -> dict[int, bytes]:
    """Channel 2 around an already-compressed SCAnkerMap payload."""
    msg = stream_pb2.Map(
        pixels=_lz4_compress_literals_only(payload),
        pixel_size=len(payload) if pixel_size is None else pixel_size,
        **fields,
    )
    return {TUYA_MAP_CHANNEL_MAP: _frame_proto(msg)}


@pytest.mark.parametrize("channel", [
    TUYA_MAP_CHANNEL_ROOM_OUTLINE,
    TUYA_MAP_CHANNEL_ROOM_PARAMS,
    TUYA_MAP_CHANNEL_RESTRICTED_ZONE,
    TUYA_MAP_CHANNEL_DYNAMIC_DATA,
])
def test_damaged_optional_channel_keeps_the_map(channel):
    channels = _build_full_tuya_channels()
    channels[channel] = b"\x80"
    snap = decode_tuya_cloud_map(channels)
    assert snap is not None
    assert snap.map_id == 1
    # The other channels still count.
    if channel != TUYA_MAP_CHANNEL_ROOM_PARAMS:
        assert [r["name"] for r in snap.rooms] == ["Living Room", "Kitchen"]
    if channel != TUYA_MAP_CHANNEL_DYNAMIC_DATA:
        assert snap.pose == (5, 10, 157)


@pytest.mark.parametrize("channels", [
    {TUYA_MAP_CHANNEL_MAP: b"\x80"},  # not a protobuf message
    {TUYA_MAP_CHANNEL_MAP: _frame_proto(stream_pb2.Map(id=1))},  # no pixels
    _map_channel(b"\x78\x9cgarbage"),  # not a zlib stream
    _map_channel(b"short"),
    _map_channel(b"short", pixel_size=MAX_MAP_PIXELS * 2),
])
def test_damaged_map_channel_returns_none(channels):
    assert decode_tuya_cloud_map(channels) is None


@pytest.mark.parametrize("codec", [zlib, gzip])
def test_decompression_is_capped(codec):
    """A small payload cannot expand into more than the largest allowed map."""
    with pytest.raises(ValueError, match="exceeds maximum map size"):
        decode_sc_anker_map(codec.compress(bytes(MAX_MAP_PIXELS + 8192)))


def test_decode_sc_anker_map_accepts_gzip():
    raw = _build_sc_anker_map_bytes(compress=False)
    assert decode_sc_anker_map(gzip.compress(raw)) == decode_sc_anker_map(raw)


@pytest.mark.parametrize(("size_x", "size_y"), [(0, 30), (-1, 30), (MAX_MAP_PIXELS, 2)])
def test_decode_sc_anker_map_rejects_bad_dimensions(size_x, size_y):
    raw = bytearray(_build_sc_anker_map_bytes(compress=False))
    struct.pack_into("<2i", raw, 13 * 4, size_x, size_y)
    with pytest.raises(ValueError, match="Invalid SCAnkerMap dimensions"):
        decode_sc_anker_map(bytes(raw))


def test_decode_sc_anker_map_rejects_a_truncated_grid():
    raw = _build_sc_anker_map_bytes(compress=False)
    with pytest.raises(ValueError, match="length mismatch"):
        decode_sc_anker_map(raw[:-1])


@pytest.mark.parametrize(("raw", "error"), [
    (struct.pack("<ii", 0, -1), "Invalid SCAnkerRoom chain count"),
    (struct.pack("<ii", 0, 1), "Truncated SCAnkerRoom chain header"),
    (struct.pack("<iiii", 0, 1, 10, 2), "Truncated SCAnkerRoom points"),
    (struct.pack("<iiii", 0, 1, 10, -1), "Truncated SCAnkerRoom points"),
])
def test_decode_sc_anker_room_rejects_bad_counts(raw, error):
    with pytest.raises(ValueError, match=error):
        decode_sc_anker_room(raw)


def test_rooms_stored_in_the_grid_are_found_without_room_channels():
    """Grid values 10-59 are rooms 1-50; without names they get a generic one."""
    raw = bytearray(_build_sc_anker_map_bytes(compress=False))
    raw[84 + 15 * 40 + 15] = 12
    snap = decode_tuya_cloud_map(_map_channel(zlib.compress(bytes(raw))))
    assert snap is not None
    assert snap.rooms == [{"id": 3, "name": "Room 3"}]
    assert snap.map_data.room_pixels is not None
    assert (3 << 2) | 2 in snap.map_data.room_pixels


def test_room_outline_with_an_impossible_id_is_ignored():
    square = [(11, 9), (19, 9), (19, 20), (11, 20)]
    md, _ = decode_sc_anker_map(
        _build_sc_anker_map_bytes(), room_chains=[(-5, square), (500, square)]
    )
    assert md.room_names == {}


def test_unnamed_room_gets_a_fallback_name():
    channels = _build_full_tuya_channels()
    channels[TUYA_MAP_CHANNEL_ROOM_PARAMS] = _frame_proto(
        stream_pb2.RoomParams(rooms=[stream_pb2.RoomParams.Room(id=2, name=" ")])
    )
    snap = decode_tuya_cloud_map(channels)
    assert snap is not None
    assert snap.rooms[0]["name"].strip()


def test_dock_position_falls_back_to_the_second_dock_list():
    info = stream_pb2.MapInfo(
        docks_v2=[stream_pb2.MapInfo.Dock(pose=common_pb2.Pose(x=3, y=4, theta=5))]
    )
    snap = decode_tuya_cloud_map(_map_channel(_build_sc_anker_map_bytes(), info=info))
    assert snap is not None
    assert snap.docks == [(3, 4, 5)]
