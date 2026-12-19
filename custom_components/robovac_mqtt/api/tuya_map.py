"""Decode Tuya Cloud ``tuya.m.device.media.detail`` multi-channel map payloads.

Models such as the T2278 (L60 Hybrid SES) serve their LiDAR floor map, room
polygons, room names, restricted zones, and live robot pose over Tuya Cloud
HTTPS (``tuya.m.device.media.detail`` v3.0) using varint-framed
``proto.cloud.stream.*`` messages whose pixel payloads wrap LZ4 → zlib →
``SCAnkerMap`` / ``SCAnkerRoom`` binary grids.
"""

from __future__ import annotations

import asyncio
import logging
import struct
import zlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from google.protobuf.message import DecodeError
from PIL import Image, ImageDraw

from ..proto.cloud import stream_pb2
from ..proto.cloud.p2pdata_pb2 import CompletePath
from ..utils import decode_varint
from .map_render import MAX_MAP_PIXELS, MAX_ROOM_ID
from .map_stream import (
    _ROOM_SCENE_NAMES,
    MapData,
    _lz4_block_decompress,
    _quad_points,
)

_LOGGER = logging.getLogger(__name__)

# Tuya Cloud media.detail mapId channels verified on T2278 (L60 Hybrid SES)
TUYA_MAP_CHANNEL_MAP = 2
TUYA_MAP_CHANNEL_PATH = 3
TUYA_MAP_CHANNEL_ROOM_OUTLINE = 4
TUYA_MAP_CHANNEL_ROOM_PARAMS = 5
TUYA_MAP_CHANNEL_RESTRICTED_ZONE = 6
TUYA_MAP_CHANNEL_DYNAMIC_DATA = 7

_OPTIONAL_CHANNELS = (
    TUYA_MAP_CHANNEL_PATH,
    TUYA_MAP_CHANNEL_ROOM_OUTLINE,
    TUYA_MAP_CHANNEL_ROOM_PARAMS,
    TUYA_MAP_CHANNEL_RESTRICTED_ZONE,
    TUYA_MAP_CHANNEL_DYNAMIC_DATA,
)

_SC_ANKER_MAP_HEADER_SIZE = 84
_SC_ANKER_ROOM_HEADER_SIZE = 8
_MAX_DECOMPRESSED_BYTES = MAX_MAP_PIXELS + 4096
_MAX_PATH_POINTS = 20000

# stream.proto PathPoint low-nibble types that represent transit/return rather
# than active cleaning (7=GO_CHARGE_IN_WORK, 8=GO_CHARGE, 9=GO_WASH_IN_WORK,
# 10=GO_WASH, 12=NAVIGATION, 14=RETURN_START_POINT; 15=HIDE).
_STREAM_PATH_TRANSIT_TYPES = frozenset({7, 8, 9, 10, 12, 14})
_STREAM_PATH_HIDE = 15
_PATH_NEW_FLAG = 0x10

# Encoded room_pixels bytes matching map_render._outline_palette (rid << 2 | kind)
_OUTLINE_UNKNOWN = 60 << 2  # kind=0 (transparent)
_OUTLINE_FLOOR = (61 << 2) | 2  # kind=2 (unassigned explored floor)
_OUTLINE_WALL = (62 << 2) | 1  # kind=1 (wall / obstacle)


@dataclass
class TuyaCloudMapSnapshot:
    """Decoded Tuya Cloud multi-channel map snapshot."""

    map_data: MapData
    map_id: int = 0
    map_name: str = ""
    rooms: list[dict[str, Any]] = field(default_factory=list)
    docks: list[tuple[int, int, int]] = field(default_factory=list)
    pose: tuple[int, int, int] | None = None
    path: list[tuple[int, int, int]] = field(default_factory=list)


def _strip_varint_frame(raw: bytes) -> bytes:
    """Strip leading base-128 varint length prefix if present."""
    if not raw:
        return raw
    try:
        length, pos = decode_varint(raw, 0)
    except (IndexError, ValueError):
        return raw
    if 0 < length <= len(raw) - pos:
        return raw[pos : pos + length]
    return raw


def _decompress_lz4(payload: bytes, expected_size: int) -> bytes:
    if expected_size and len(payload) != expected_size:
        if expected_size < 0 or expected_size > _MAX_DECOMPRESSED_BYTES:
            raise ValueError(f"Unreasonable LZ4 expected_size: {expected_size}")
        return _lz4_block_decompress(payload, expected_size)
    return payload


def _decompress_zlib_or_gzip(raw: bytes) -> bytes:
    if len(raw) >= 2:
        if raw[:2] == b"\x1f\x8b":
            decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
            out = decomp.decompress(raw, _MAX_DECOMPRESSED_BYTES + 1)
            if len(out) > _MAX_DECOMPRESSED_BYTES or decomp.unconsumed_tail:
                raise ValueError("Gzip payload exceeds maximum map size")
            return out
        if raw[0] == 0x78 and raw[1] in (0x01, 0x5E, 0x9C, 0xDA):
            decomp = zlib.decompressobj()
            out = decomp.decompress(raw, _MAX_DECOMPRESSED_BYTES + 1)
            if len(out) > _MAX_DECOMPRESSED_BYTES or decomp.unconsumed_tail:
                raise ValueError("Zlib payload exceeds maximum map size")
            return out
    return raw


def decode_sc_anker_room(raw: bytes) -> list[tuple[int, list[tuple[int, int]]]]:
    """Decode a zlib/gzip-compressed or raw ``SCAnkerRoom`` polygon payload.

    Returns a list of ``(room_id, [(x, y), ...])`` chains in full-grid pixel
    coordinates. Raw ``room_id`` values in ``10..59`` map to ``room_id - 9``.
    """
    unpacked = _decompress_zlib_or_gzip(raw)
    if len(unpacked) < _SC_ANKER_ROOM_HEADER_SIZE:
        raise ValueError(f"SCAnkerRoom too short: {len(unpacked)} bytes")

    _map_upload_date, chain_len = struct.unpack_from("<ii", unpacked, 0)
    if chain_len < 0:
        raise ValueError(f"Invalid SCAnkerRoom chain count: {chain_len}")

    pos = _SC_ANKER_ROOM_HEADER_SIZE
    chains: list[tuple[int, list[tuple[int, int]]]] = []
    for _ in range(chain_len):
        if pos + 8 > len(unpacked):
            raise ValueError("Truncated SCAnkerRoom chain header")
        room_id, point_count = struct.unpack_from("<ii", unpacked, pos)
        pos += 8
        if point_count < 0 or pos + point_count * 12 > len(unpacked):
            raise ValueError(f"Truncated SCAnkerRoom points for room {room_id}")
        points: list[tuple[int, int]] = []
        for _ in range(point_count):
            px, py, _val = struct.unpack_from("<iii", unpacked, pos)
            pos += 12
            points.append((px, py))
        chains.append((room_id, points))
    return chains


def decode_sc_anker_map(
    raw: bytes,
    *,
    room_chains: list[tuple[int, list[tuple[int, int]]]] | None = None,
    room_names: dict[int, str] | None = None,
    virtual_walls: list[tuple[tuple[int, int], tuple[int, int]]] | None = None,
    forbidden_zones: list[list[tuple[int, int]]] | None = None,
    ban_mop_zones: list[list[tuple[int, int]]] | None = None,
    info_resolution: int | None = None,
) -> tuple[MapData, int]:
    """Decode a zlib/gzip-compressed or raw ``SCAnkerMap`` into ``(MapData, map_head_id)``.

    The output ``MapData`` stores the cropped Y-up grid in ``room_pixels`` using
    the standard ``(room_id << 2) | pixel_type`` encoding so :func:`render_map`,
    :meth:`MapData.room_id_at_normalized`, and zone conversion work natively.
    """
    unpacked = _decompress_zlib_or_gzip(raw)
    if len(unpacked) < _SC_ANKER_MAP_HEADER_SIZE:
        raise ValueError(f"SCAnkerMap too short: {len(unpacked)} bytes")

    (
        _task_begin_date,
        _map_upload_date,
        _map_valid,
        _radian,
        _force,
        _clean_path,
        v_min_x,
        v_max_x,
        v_min_y,
        v_max_y,
        _map_version,
        _map_value_type,
        map_head_id,
        size_x,
        size_y,
        min_x,
        min_y,
        _max_x,
        _max_y,
        resolution_m,
        map_data_len,
    ) = struct.unpack_from("<15i5fi", unpacked, 0)

    if size_x <= 0 or size_y <= 0 or size_x * size_y > MAX_MAP_PIXELS:
        raise ValueError(f"Invalid SCAnkerMap dimensions: {size_x}x{size_y}")
    if v_min_x >= v_max_x or v_min_y >= v_max_y:
        raise ValueError(
            f"Empty SCAnkerMap active bounds: x=[{v_min_x}, {v_max_x}] y=[{v_min_y}, {v_max_y}]"
        )
    if map_data_len < 0 or len(unpacked) < _SC_ANKER_MAP_HEADER_SIZE + map_data_len:
        raise ValueError(
            f"SCAnkerMap length mismatch: {len(unpacked)} < {map_data_len} + {_SC_ANKER_MAP_HEADER_SIZE}"
        )

    pixels_raw = memoryview(unpacked)[
        _SC_ANKER_MAP_HEADER_SIZE : _SC_ANKER_MAP_HEADER_SIZE + map_data_len
    ]

    # Crop to active bounding box with 5 px margin (SCAnkerTool.handleAnkerDeducte).
    # Note: SCAnkerMap pixel rows are stored Y-up (row 0 = minY), whereas vMinY/vMaxY
    # in the header are measured from the top (sizeY - y). Convert Y bounds to Y-up.
    x0 = max(0, v_min_x - 5)
    x1 = min(size_x, v_max_x + 5)
    y0 = max(0, size_y - (v_max_y + 5))
    y1 = min(size_y, size_y - (v_min_y - 5))
    crop_w = max(1, x1 - x0)
    crop_h = max(1, y1 - y0)

    outline = bytearray([_OUTLINE_UNKNOWN]) * (crop_w * crop_h)
    seen_rooms: set[int] = set()
    has_content = False

    # SCAnkerMap is already Y-up (row 0 = minY), matching MapData / render_map.
    for y in range(crop_h):
        src_y = y0 + y
        if src_y < 0 or src_y >= size_y:
            continue
        src_row = src_y * size_x
        dst_row = y * crop_w
        for x in range(crop_w):
            src_x = x0 + x
            if src_x < 0 or src_x >= size_x:
                continue
            src_idx = src_row + src_x
            if src_idx >= map_data_len:
                continue
            val = pixels_raw[src_idx]
            # Convert unsigned byte to signed int8
            if val >= 128:
                val -= 256
            if val in (-128, -1, -9):
                outline[dst_row + x] = _OUTLINE_WALL
                has_content = True
            elif val == 0:
                outline[dst_row + x] = _OUTLINE_UNKNOWN
            elif 10 <= val <= 59:
                rid = val - 9
                if rid <= MAX_ROOM_ID:
                    outline[dst_row + x] = (rid << 2) | 2
                    seen_rooms.add(rid)
                else:
                    outline[dst_row + x] = _OUTLINE_FLOOR
                has_content = True
            else:
                outline[dst_row + x] = _OUTLINE_FLOOR
                has_content = True

    if not has_content:
        raise ValueError("Empty SCAnkerMap (no explored floor or wall pixels)")

    # Rasterize SCAnkerRoom polygon chains onto free floor pixels.
    if room_chains:
        mask_img = Image.new("L", (crop_w, crop_h), 0)
        draw = ImageDraw.Draw(mask_img)
        for raw_rid, points in room_chains:
            rid = (raw_rid - 9) if raw_rid >= 10 else raw_rid
            if rid < 0 or rid > MAX_ROOM_ID:
                continue
            seen_rooms.add(rid)
            poly = [(px - x0, py - y0) for px, py in points]
            if len(poly) >= 3:
                # Encode rid + 1 so room_id 0 is distinguishable from empty mask 0.
                draw.polygon(poly, fill=rid + 1)
        mask_bytes = mask_img.tobytes()
        for i in range(crop_w * crop_h):
            m = mask_bytes[i]
            if m != 0 and (outline[i] & 3) == 2:
                outline[i] = ((m - 1) << 2) | 2

    res_cm = info_resolution if info_resolution else (round(resolution_m * 100) or 5)
    # Cropped Y-up grid row 0 is full-grid row y0 = sizeY - (vMaxY + 5), which
    # matches MapInfo.origin and keeps all world-cm overlays aligned with pixels.
    res_m = resolution_m if resolution_m > 0 else (res_cm / 100.0)
    origin_x = round((min_x + x0 * res_m) * 100)
    origin_y = round((min_y + y0 * res_m) * 100)

    resolved_names = dict(room_names or {})
    for rid in sorted(seen_rooms):
        resolved_names.setdefault(rid, f"Room {rid}")

    outline_bytes = bytes(outline)
    map_data = MapData(
        raw_pixels=b"",
        width=crop_w,
        height=crop_h,
        origin_x=origin_x,
        origin_y=origin_y,
        resolution=res_cm,
        room_pixels=outline_bytes,
        room_outline_width=crop_w,
        room_outline_height=crop_h,
        room_outline_origin_x=origin_x,
        room_outline_origin_y=origin_y,
        room_names=resolved_names,
        virtual_walls=list(virtual_walls or []),
        forbidden_zones=list(forbidden_zones or []),
        ban_mop_zones=list(ban_mop_zones or []),
    )
    return map_data, map_head_id


def decode_tuya_cloud_path(raw: bytes) -> list[tuple[int, int, int]]:
    """Decode a Tuya Cloud Channel 3 cleaning trajectory into ``(x_cm, y_cm, flags)``.

    Channel 3 stores packed 5-byte records: 2-byte big-endian sign-magnitude X,
    2-byte big-endian sign-magnitude Y (both in world centimetres), and 1-byte
    ``stream.proto`` PathPoint flags. Output flags are normalised to
    ``CompletePath`` types (preserving bit 4 ``_PATH_NEW``) so ``render_map``
    draws transit/return segments dimmer than active cleaning runs.
    """
    if len(raw) < 5:
        return []
    points: list[tuple[int, int, int]] = []
    pending_break = False
    for pos in range(0, len(raw) - 4, 5):
        raw_flags = raw[pos + 4]
        kind = raw_flags & 0x0F
        if kind == _STREAM_PATH_HIDE:
            pending_break = True
            continue
        rx = (raw[pos] << 8) | raw[pos + 1]
        ry = (raw[pos + 2] << 8) | raw[pos + 3]
        x = -(rx & 0x7FFF) if (rx & 0x8000) else rx
        y = -(ry & 0x7FFF) if (ry & 0x8000) else ry
        norm_kind = (
            CompletePath.NAVI if kind in _STREAM_PATH_TRANSIT_TYPES else CompletePath.SWEEP
        )
        norm_flags = norm_kind | (
            _PATH_NEW_FLAG if (raw_flags & _PATH_NEW_FLAG) or pending_break else 0
        )
        pending_break = False
        points.append((x, y, norm_flags))
    return points[-_MAX_PATH_POINTS:]


def decode_tuya_cloud_pose(raw: bytes) -> tuple[int, int, int] | None:
    """Decode a Tuya Cloud Channel 7 (``DynamicData``) robot pose into ``(x, y, theta)``."""
    if not raw:
        return None
    try:
        dyn = stream_pb2.DynamicData()
        dyn.ParseFromString(_strip_varint_frame(raw))
        if dyn.cur_pose.x != 0 or dyn.cur_pose.y != 0 or dyn.cur_pose.theta != 0:
            return (dyn.cur_pose.x, dyn.cur_pose.y, dyn.cur_pose.theta)
    except (DecodeError, ValueError) as exc:
        _LOGGER.debug("Failed to decode Tuya DynamicData (ch 7): %s", exc)
    return None


def decode_tuya_cloud_map(channels: Mapping[int, bytes]) -> TuyaCloudMapSnapshot | None:
    """Decode Tuya Cloud media.detail channels ``{2, 4, 5, 6, 7}`` into a snapshot.

    Returns ``None`` if Channel 2 (``proto.cloud.stream.Map``) is missing or
    cannot be decoded.
    """
    raw_ch2 = channels.get(TUYA_MAP_CHANNEL_MAP)
    if not raw_ch2:
        return None

    rooms: list[dict[str, Any]] = []
    room_names: dict[int, str] = {}
    room_chains: list[tuple[int, list[tuple[int, int]]]] | None = None
    virtual_walls: list[tuple[tuple[int, int], tuple[int, int]]] = []
    forbidden_zones: list[list[tuple[int, int]]] = []
    ban_mop_zones: list[list[tuple[int, int]]] = []
    pose: tuple[int, int, int] | None = None
    path: list[tuple[int, int, int]] = []

    # Channel 5: RoomParams (room IDs and user-assigned names)
    if raw_ch5 := channels.get(TUYA_MAP_CHANNEL_ROOM_PARAMS):
        try:
            rp = stream_pb2.RoomParams()
            rp.ParseFromString(_strip_varint_frame(raw_ch5))
            for room in rp.rooms:
                name = room.name.strip()
                if not name:
                    name = _ROOM_SCENE_NAMES.get(room.scene.type, f"Room {room.id}")
                room_names[room.id] = name
                rooms.append(
                    {
                        "id": room.id,
                        "name": name,
                        "order": room.order.value,
                        "scene": room.scene.type,
                    }
                )
        except (DecodeError, ValueError) as exc:
            _LOGGER.debug("Failed to decode Tuya RoomParams (ch 5): %s", exc)

    # Channel 4: RoomOutline (LZ4 -> zlib -> SCAnkerRoom polygon chains)
    if raw_ch4 := channels.get(TUYA_MAP_CHANNEL_ROOM_OUTLINE):
        try:
            ro = stream_pb2.RoomOutline()
            ro.ParseFromString(_strip_varint_frame(raw_ch4))
            if ro.pixels:
                ro_raw = _decompress_lz4(ro.pixels, ro.pixel_size)
                room_chains = decode_sc_anker_room(ro_raw)
        except (DecodeError, ValueError, zlib.error, OSError) as exc:
            _LOGGER.debug("Failed to decode Tuya RoomOutline (ch 4): %s", exc)

    # Channel 6: RestrictedZone (virtual walls, forbidden zones, ban-mop zones)
    if raw_ch6 := channels.get(TUYA_MAP_CHANNEL_RESTRICTED_ZONE):
        try:
            rz = stream_pb2.RestrictedZone()
            rz.ParseFromString(_strip_varint_frame(raw_ch6))
            for wall in rz.virtual_walls:
                virtual_walls.append(((wall.p0.x, wall.p0.y), (wall.p1.x, wall.p1.y)))
            for zone in rz.forbidden_zones:
                forbidden_zones.append(_quad_points(zone))
            for zone in rz.ban_mop_zones:
                ban_mop_zones.append(_quad_points(zone))
        except (DecodeError, ValueError) as exc:
            _LOGGER.debug("Failed to decode Tuya RestrictedZone (ch 6): %s", exc)

    # Channel 3: Cleaning path (packed 5-byte sign-magnitude records)
    if raw_ch3 := channels.get(TUYA_MAP_CHANNEL_PATH):
        path = decode_tuya_cloud_path(raw_ch3)

    # Channel 7: DynamicData (live robot Pose)
    if raw_ch7 := channels.get(TUYA_MAP_CHANNEL_DYNAMIC_DATA):
        pose = decode_tuya_cloud_pose(raw_ch7)

    # Channel 2: Map (LZ4 -> zlib -> SCAnkerMap + MapInfo)
    try:
        map_msg = stream_pb2.Map()
        map_msg.ParseFromString(_strip_varint_frame(raw_ch2))
        if not map_msg.pixels:
            return None
        decompressed = _decompress_lz4(map_msg.pixels, map_msg.pixel_size)
        has_info = map_msg.HasField("info")
        info_resolution = map_msg.info.resolution if has_info and map_msg.info.resolution else None

        map_data, map_head_id = decode_sc_anker_map(
            decompressed,
            room_chains=room_chains,
            room_names=room_names,
            virtual_walls=virtual_walls,
            forbidden_zones=forbidden_zones,
            ban_mop_zones=ban_mop_zones,
            info_resolution=info_resolution,
        )
    except (DecodeError, ValueError, zlib.error, OSError) as exc:
        _LOGGER.debug("Failed to decode Tuya Map (ch 2): %s", exc)
        return None

    docks: list[tuple[int, int, int]] = []
    if map_msg.HasField("info"):
        docks = [(d.x, d.y, d.theta) for d in map_msg.info.docks]
        if not docks:
            docks = [(d.pose.x, d.pose.y, d.pose.theta) for d in map_msg.info.docks_v2]

    if not rooms and map_data.room_names:
        rooms = [
            {"id": rid, "name": name}
            for rid, name in sorted(map_data.room_names.items())
        ]

    map_id = map_msg.id or map_msg.map_id or map_head_id
    map_name = map_msg.name.strip()

    return TuyaCloudMapSnapshot(
        map_data=map_data,
        map_id=map_id,
        map_name=map_name,
        rooms=rooms,
        docks=docks,
        pose=pose,
        path=path,
    )


async def fetch_tuya_cloud_map_channels(
    fetcher: Callable[[int], Awaitable[bytes]],
) -> dict[int, bytes] | None:
    """Fetch raw channels 2, 4, 5, 6, 7 using ``fetcher(channel_id)``."""
    raw_map = await fetcher(TUYA_MAP_CHANNEL_MAP)
    if not raw_map:
        return None

    channels: dict[int, bytes] = {TUYA_MAP_CHANNEL_MAP: raw_map}
    results = await asyncio.gather(
        *(fetcher(ch) for ch in _OPTIONAL_CHANNELS),
        return_exceptions=True,
    )
    for ch, res in zip(_OPTIONAL_CHANNELS, results, strict=True):
        if isinstance(res, BaseException):
            _LOGGER.debug("Optional Tuya map channel %d fetch failed: %s", ch, res)
        elif res:
            channels[ch] = res

    return channels


async def fetch_tuya_cloud_map(
    fetcher: Callable[[int], Awaitable[bytes]],
) -> TuyaCloudMapSnapshot | None:
    """Fetch channels 2, 4, 5, 6, 7 using ``fetcher(channel_id)`` and decode them."""
    channels = await fetch_tuya_cloud_map_channels(fetcher)
    if not channels:
        return None
    return decode_tuya_cloud_map(channels)


async def fetch_tuya_cloud_pose(
    fetcher: Callable[[int], Awaitable[bytes]],
) -> tuple[int, int, int] | None:
    """Fetch only Channel 7 (``DynamicData``) and decode the live robot pose."""
    raw_pose = await fetcher(TUYA_MAP_CHANNEL_DYNAMIC_DATA)
    return decode_tuya_cloud_pose(raw_pose)


async def fetch_tuya_cloud_path(
    fetcher: Callable[[int], Awaitable[bytes]],
) -> list[tuple[int, int, int]]:
    """Fetch Channel 3 and decode the cleaning trajectory."""
    raw_path = await fetcher(TUYA_MAP_CHANNEL_PATH)
    return decode_tuya_cloud_path(raw_path) if raw_path else []
