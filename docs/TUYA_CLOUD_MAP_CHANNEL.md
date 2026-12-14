# Tuya Cloud Map Channel (`tuya.m.device.media.detail` + `SCAnkerMap` / `SCAnkerRoom`)

Clean-room protocol notes for Tuya-transport Eufy vacuums that deliver live LiDAR maps, room geometry, room names, restricted zones, and robot pose over **Tuya Cloud HTTPS** rather than the Tuya P2P v4 channel documented in [`P2P_MAP_CHANNEL.md`](P2P_MAP_CHANNEL.md).

Verified against the unified **eufy** Android app (`com.oceanwing.battery.cam` v`6.1.40_33274`) and live captures on an **eufy Clean L60 Hybrid SES (`T2278`, Tuya `productId: vbny2iyaapm4wtfx`)**.

---

## 1. Transport Endpoint

T2278 does **not** open a Tuya P2P v4 session for map data. Instead, `TuyaHelper.requestMapData` (`com.anker.tuya_sdk.helper.TuyaHelper`) queries the standard signed Tuya mobile API:

- **Action**: `tuya.m.device.media.detail`
- **Version**: `3.0`
- **POST payload**:
  ```json
  {
    "devId": "<tuya_device_id>",
    "mapId": "<channel_id>",
    "start": "0",
    "size": 3000,
    "datatype": "0",
    "subRecordId": "1"
  }
  ```
- **Pagination**: Concatenate all hex strings in `result.dataList`. While `result.hasNext` is `true`, repeat with `start = result.startRow`. Decode the concatenated hex string to raw bytes.

---

## 2. Channel (`mapId`) Layout

Each channel payload is a **varint-length-prefixed Protobuf message** (`proto/cloud/stream.proto`):

| `mapId` | Protobuf Message | Inner Encoding | Contents |
|---|---|---|---|
| `2` | `proto.cloud.stream.Map` | `pixels` (field 4, `pixel_size` = field 5): **raw LZ4 block → ZLIB (`0x78 0x9C`) → `SCAnkerMap`** | 84-byte little-endian header + occupancy grid, plus `MapInfo` (field 6: `origin`, `docks`, `width`, `height`, `resolution`) and `name` (field 7) |
| `3` | Path stream | Binary trajectory | Cleaning path points |
| `4` | `proto.cloud.stream.RoomOutline` | `pixels` (field 7, `pixel_size` = field 8): **raw LZ4 block → ZLIB (`0x78 0x9C`) → `SCAnkerRoom`** | Room contour polygon chains (`roomId` `10..59`) |
| `5` | `proto.cloud.stream.RoomParams` | Plain protobuf | Room IDs (`1..N`) and user-assigned room names |
| `6` | `proto.cloud.stream.RestrictedZone` | Plain protobuf | Virtual walls, forbidden zones, and no-mop zones |
| `7` | `proto.cloud.stream.DynamicData` | Plain protobuf | Live robot `Pose(x, y, theta)` |

---

## 3. Binary Structures (`com.sc.scankersdk`)

### 3.1 `SCAnkerMap` (Channel 2, after LZ4 → ZLIB)

Little-endian 84-byte header followed by `mapDataLength` (`sizeX * sizeY`) signed `int8` pixels:

| Offset | Size | Type | Field | Notes |
|---|---|---|---|---|
| `0x00` | 4 | `int32_le` | `taskBeginDate` | Unix timestamp |
| `0x04` | 4 | `int32_le` | `mapUploadDate` | Matches `SCAnkerRoom.mapUploadDate` |
| `0x08` | 4 | `int32_le` | `mapValid` | `1` when valid |
| `0x0C` | 4 | `int32_le` | `radian` | Rotation |
| `0x10` | 4 | `int32_le` | `force` | — |
| `0x14` | 4 | `int32_le` | `cleanPath` | — |
| `0x18` | 4 | `int32_le` | `vMinX` | Active bounding box min X (cropped with `-5` margin) |
| `0x1C` | 4 | `int32_le` | `vMaxX` | Active bounding box max X (cropped with `+5` margin) |
| `0x20` | 4 | `int32_le` | `vMinY` | Active bounding box min Y (cropped with `-5` margin) |
| `0x24` | 4 | `int32_le` | `vMaxY` | Active bounding box max Y (cropped with `+5` margin) |
| `0x28` | 4 | `int32_le` | `mapVersion` | e.g. `2021041401` |
| `0x2C` | 4 | `int32_le` | `mapValueType` | `0` |
| `0x30` | 4 | `int32_le` | `mapHeadId` | Map ID |
| `0x34` | 4 | `int32_le` | `sizeX` | Full grid width |
| `0x38` | 4 | `int32_le` | `sizeY` | Full grid height |
| `0x3C` | 4 | `float32_le` | `minX` | World min X (meters) |
| `0x40` | 4 | `float32_le` | `minY` | World min Y (meters) |
| `0x44` | 4 | `float32_le` | `maxX` | World max X (meters) |
| `0x48` | 4 | `float32_le` | `maxY` | World max Y (meters) |
| `0x4C` | 4 | `float32_le` | `resolution` | Meters/pixel (typically `0.05`) |
| `0x50` | 4 | `int32_le` | `mapDataLength` | `sizeX * sizeY` |
| `0x54` | `N` | `int8[N]` | `data` | `0` = unknown, `127` = free floor, `-128` / `-1` / `-9` = wall/obstacle |

### 3.2 `SCAnkerRoom` (Channel 4, after LZ4 → ZLIB)

| Offset | Size | Type | Field | Notes |
|---|---|---|---|---|
| `0x00` | 4 | `int32_le` | `mapUploadDate` | Matches `SCAnkerMap.mapUploadDate` |
| `0x04` | 4 | `int32_le` | `chainLength` | Number of room chains |
| repeated `chainLength`×: | | | | |
| `+0` | 4 | `int32_le` | `roomId` | `10..59`; maps to `RoomParams.Room.id` via `roomId - 9` |
| `+4` | 4 | `int32_le` | `pointCount` | Number of contour points `M` |
| `+8` | `12*M` | `(int32_le, int32_le, int32_le)[M]` | `points` | `(x, y, value)` in full-grid `(sizeX, sizeY)` coordinates |

---

## 4. Integration Mapping

In `custom_components/robovac_mqtt/api/tuya_map.py`:
- `SCAnkerMap` pixel rows are Y-up (`row 0 = minY`), while `vMinY`/`vMaxY` in the header are measured from the top (`sizeY - y`), so the Y-up crop is `[vMinX - 5, vMaxX + 5] × [sizeY - (vMaxY + 5), sizeY - (vMinY - 5)]` matching `MapInfo.origin` and `api/map_render.py`.
- `SCAnkerRoom` polygons are rasterized onto free floor pixels and encoded into `MapData.room_pixels` as `(room_id << 2) | pixel_type`.
- `RoomParams` (Channel 5), `RestrictedZone` (Channel 6), and `DynamicData` (Channel 7) populate `MapData.rooms`, `virtual_walls`, `forbidden_zones`, `ban_mop_zones`, and `robot_pose` so the existing Home Assistant map camera and room entities work without model-specific UI logic.
