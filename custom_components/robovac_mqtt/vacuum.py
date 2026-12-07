from __future__ import annotations

import asyncio
import logging
import math
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from homeassistant.components.vacuum import (
    StateVacuumEntity,
    VacuumActivity,
    VacuumEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    HomeAssistant,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_platform
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.issue_registry import (
    IssueSeverity,
    async_create_issue,
    async_delete_issue,
)
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api.commands import REMOTE_DIRECTIONS, build_command
from .const import (
    DOMAIN,
    EUFY_CLEAN_NOVEL_CLEAN_SPEED,
    JOB_TASK_STATUSES,
    LEGACY_CLEAN_SPEEDS,
    SCALAR_SUCTION_LEVELS,
    WORK_STATE_REMOTE_CTRL,
)
from .coordinator import EufyCleanCoordinator
from .errors import error_attributes

if TYPE_CHECKING:
    from homeassistant.components.vacuum import Segment
else:
    try:
        from homeassistant.components.vacuum import Segment
    except ImportError:
        # Fallback for HA < 2026.3
        @dataclass
        class Segment:
            """Fallback Segment dataclass (matches HA 2026.3 signature)."""

            id: str
            name: str
            group: str | None = None


def _serialize_segments(segments: list[Segment]) -> list[dict[str, Any]]:
    """Serialize segments for storage in config entry."""
    return [{"id": s.id, "name": s.name, "group": s.group} for s in segments]


def _deserialize_segments(data: list[dict[str, Any]]) -> list[Segment]:
    """Deserialize segments from config entry storage."""
    return [
        Segment(id=str(s["id"]), name=s["name"], group=s.get("group")) for s in data
    ]


def _segments_to_attributes(segments: list[Segment]) -> list[dict[str, str]]:
    """Convert segments into HA state attributes used by Matter support."""
    attributes: list[dict[str, Any]] = []
    for segment in segments:
        segment_id: str | int = segment.id
        if isinstance(segment_id, str) and segment_id.isdigit():
            segment_id = int(segment_id)
        attributes.append({"id": segment_id, "name": segment.name})
    return attributes


def _rooms_to_attributes(rooms: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Convert coordinator room data into state attributes."""
    if not rooms:
        return []

    result: list[dict[str, Any]] = []
    for room in rooms:
        if "id" not in room:
            continue
        raw_id = room["id"]
        room_id = int(raw_id) if str(raw_id).isdigit() else raw_id
        name = room.get("name") or f"Room {raw_id}"
        result.append({"id": room_id, "name": name})
    return result


def _segment_name_map(segments: list[Segment]) -> dict[str, str]:
    """Return comparable segment id-to-name mapping."""
    return {segment.id: segment.name for segment in segments}


_LOGGER = logging.getLogger(__name__)

# The app resends a drive command every 500 ms while its joystick is held.
_REMOTE_REPEAT_SECONDS = 0.5
_REMOTE_MAX_SECONDS = 10.0

# CLEAN_AREA was added in HA 2026.3; fall back gracefully on older installs
_CLEAN_AREA_FEATURE = getattr(VacuumEntityFeature, "CLEAN_AREA", None)

_BASE_SUPPORTED_FEATURES = (
    VacuumEntityFeature.START
    | VacuumEntityFeature.PAUSE
    | VacuumEntityFeature.STOP
    | VacuumEntityFeature.STATE
    | VacuumEntityFeature.FAN_SPEED
    | VacuumEntityFeature.RETURN_HOME
    | VacuumEntityFeature.SEND_COMMAND
    | VacuumEntityFeature.LOCATE
    | VacuumEntityFeature.CLEAN_SPOT
)

_ACTIVITY_MAP: dict[str, VacuumActivity] = {
    "cleaning": VacuumActivity.CLEANING,
    "docked": VacuumActivity.DOCKED,
    "charging": VacuumActivity.DOCKED,
    "error": VacuumActivity.ERROR,
    "returning": VacuumActivity.RETURNING,
    "idle": VacuumActivity.IDLE,
    "paused": VacuumActivity.PAUSED,
}


PARALLEL_UPDATES = 1


def _finite(value: float) -> float:
    if not math.isfinite(value):
        raise vol.Invalid("must be a finite number")
    return value


# A room id and a map-frame coordinate (cm), bounded to what the protobufs carry.
_ROOM_ID = vol.All(vol.Coerce(int), vol.Range(min=0, max=0xFFFF))
_MAP_CM = vol.All(vol.Coerce(float), _finite, vol.Range(min=-100_000, max=100_000))

# Task statuses that refuse start_mapping on a docked robot: a job paused at the
# dock, or "Cleaning", which a robot reports while the dock washes or dries its
# mop with the job still under way (WorkStatus CLEANING, docked).
_MAPPING_BLOCKED_TASK_STATUSES = (*JOB_TASK_STATUSES, "Cleaning")


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up vacuum entities for Eufy Clean devices."""
    data = hass.data[DOMAIN][config_entry.entry_id]
    coordinators: list[EufyCleanCoordinator] = data["coordinators"]

    entities = []
    for coordinator in coordinators:
        _LOGGER.debug("Adding vacuum entity for %s", coordinator.device_name)
        entities.append(RoboVacMQTTEntity(coordinator, config_entry))

    async_add_entities(entities)

    # Response service used by the bundled card to resolve a tapped map point to a
    # room id (tap-a-room-on-the-map selection). Registered once per platform setup;
    # async_register_entity_service de-dupes across config entries.
    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(
        "room_at_point",
        {
            vol.Required("x"): vol.All(vol.Coerce(float), vol.Range(min=0, max=1)),
            vol.Required("y"): vol.All(vol.Coerce(float), vol.Range(min=0, max=1)),
        },
        "async_room_at_point",
        supports_response=SupportsResponse.ONLY,
    )
    # Manual drive: repeats the move like the app's joystick (every 500 ms), then
    # brakes. See async_remote_drive.
    platform.async_register_entity_service(
        "remote_drive",
        {
            vol.Required("direction"): vol.In(list(REMOTE_DIRECTIONS)),
            vol.Optional("duration", default=1.0): vol.All(
                vol.Coerce(float), vol.Range(min=0, max=_REMOTE_MAX_SECONDS)
            ),
        },
        "async_remote_drive",
    )
    # Switch the active map to another saved multi-map by its cloud map id
    # (novel/protobuf devices only). See async_map_load / build_map_load_command
    # for the pose-re-localization caveat.
    platform.async_register_entity_service(
        "map_load",
        {
            vol.Required("cloud_mapid"): vol.All(vol.Coerce(int), vol.Range(min=1)),
            vol.Optional("seq", default=1): vol.All(vol.Coerce(int), vol.Range(min=0)),
        },
        "async_map_load",
    )
    # Build a new map (explore without cleaning), then tidy its rooms.
    platform.async_register_entity_service(
        "start_mapping",
        {vol.Optional("replace_map", default=False): cv.boolean},
        "async_start_mapping",
    )
    platform.async_register_entity_service("save_map", {}, "async_save_map")
    platform.async_register_entity_service(
        "rename_room",
        {
            vol.Required("room_id"): _ROOM_ID,
            vol.Required("name"): vol.All(cv.string, vol.Length(min=1, max=40)),
        },
        "async_rename_room",
    )
    platform.async_register_entity_service(
        "merge_rooms",
        {
            vol.Required("room_ids"): vol.All(
                cv.ensure_list, [_ROOM_ID], vol.Length(min=2, max=64)
            ),
        },
        "async_merge_rooms",
    )
    platform.async_register_entity_service(
        "divide_room",
        {
            vol.Required("room_id"): _ROOM_ID,
            vol.Required("points"): vol.All(
                cv.ensure_list,
                [vol.ExactSequence([_MAP_CM, _MAP_CM])],
                vol.Length(min=2, max=2),
            ),
        },
        "async_divide_room",
    )
    # Prune a saved map from the learn-as-seen Switch Map list (a map deleted on the
    # device or left over after a factory reset). Local-only; the active map can't be
    # forgotten. See async_forget_map.
    platform.async_register_entity_service(
        "forget_map",
        {
            vol.Required("cloud_mapid"): vol.All(vol.Coerce(int), vol.Range(min=1)),
        },
        "async_forget_map",
    )


class RoboVacMQTTEntity(CoordinatorEntity[EufyCleanCoordinator], StateVacuumEntity):
    """Eufy Clean Vacuum Entity."""

    _attr_has_entity_name = True
    _attr_name = None

    def __init__(
        self, coordinator: EufyCleanCoordinator, config_entry: ConfigEntry | None = None
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._attr_unique_id = coordinator.device_id
        self._config_entry = config_entry
        self._remote_driving = False
        self._remote_stop = asyncio.Event()

        self._attr_device_info = coordinator.device_info

        # Scalar (G50) suction is Quiet/Standard/Turbo/Max; BoostIQ is a separate
        # switch (DPS 118), not a 5th fan speed.
        if coordinator.api_type == "scalar" or coordinator.tuya_transport:
            self._attr_fan_speed_list: list[str] = list(SCALAR_SUCTION_LEVELS)
        elif coordinator.api_type == "legacy":
            self._attr_fan_speed_list = list(LEGACY_CLEAN_SPEEDS)
        else:
            self._attr_fan_speed_list = [
                speed.value for speed in EUFY_CLEAN_NOVEL_CLEAN_SPEED
            ]
        # Initialize last seen segments if this is the first time and segments are available
        if config_entry:
            self._initialize_last_seen_segments()

    async def async_added_to_hass(self) -> None:
        """Run when entity about to be added to hass."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{DOMAIN}_{self.coordinator.device_id}_rooms_updated",
                self._check_for_segment_changes,
            )
        )

    def _initialize_last_seen_segments(self) -> None:
        """Initialize last seen segments if not already stored and segments are available."""
        if self.stored_last_seen_segments is None:
            current_segments = self._get_room_segments()
            if current_segments:
                self._store_last_seen_segments(current_segments)
                _LOGGER.info(
                    "Initialized last seen segments for %s: %d segments",
                    self.coordinator.device_name,
                    len(current_segments),
                )

    def _get_room_segments(self) -> list[Segment]:
        """Return segments derived from the latest mapped rooms."""
        rooms = self.coordinator.data.rooms or []
        return [
            Segment(id=str(room["id"]), name=room.get("name") or f"Room {room['id']}")
            for room in rooms
            if "id" in room
        ]

    def _get_extra_room_attributes(self) -> list[dict[str, str]]:
        """Return room attributes derived from current segments."""
        return _rooms_to_attributes(self.coordinator.data.rooms)

    def _get_extra_segment_attributes(self) -> list[dict[str, Any]]:
        """Return segment attributes derived from current segments."""
        return _segments_to_attributes(self._get_room_segments())

    def _get_segments_issue_id(self) -> str:
        """Return the repair issue id for segment changes."""
        return f"segments_changed_{self.coordinator.device_id}"

    def _has_config_entry(self) -> bool:
        """Return whether config-entry-backed segment persistence is available."""
        return self._config_entry is not None

    def _get_room_clean_defaults(self) -> dict[str, Any]:
        """Return default room-clean parameters derived from coordinator state.

        "Standard" fan speed and "Vacuum" cleaning mode are intentionally omitted
        because they represent the device's factory defaults — sending them would
        needlessly force CUSTOMIZE mode when GENERAL mode produces the same result.
        """
        defaults: dict[str, Any] = {}

        if (
            self.coordinator.data.fan_speed
            and self.coordinator.data.fan_speed != "Standard"
        ):
            defaults["fan_speed"] = self.coordinator.data.fan_speed

        if (
            self.coordinator.data.cleaning_mode
            and self.coordinator.data.cleaning_mode != "Vacuum"
        ):
            defaults["clean_mode"] = self.coordinator.data.cleaning_mode

        if "mop_water_level" in self.coordinator.data.received_fields:
            defaults["water_level"] = self.coordinator.data.mop_water_level

        if "cleaning_intensity" in self.coordinator.data.received_fields:
            defaults["clean_intensity"] = self.coordinator.data.cleaning_intensity

        return defaults

    def _merge_room_clean_defaults(self, params: dict[str, Any]) -> dict[str, Any]:
        """Merge caller params with coordinator-derived room-clean defaults."""
        merged = dict(params)
        defaults = self._get_room_clean_defaults()

        explicit_custom_keys = (
            "fan_speed",
            "water_level",
            "clean_times",
            "clean_mode",
            "clean_intensity",
            "edge_mopping",
        )
        has_explicit_custom = any(
            merged.get(key) is not None for key in explicit_custom_keys
        )

        if has_explicit_custom:
            return merged

        for key, value in defaults.items():
            merged.setdefault(key, value)

        return merged

    async def _async_send_room_clean(
        self,
        room_ids: list[int],
        map_id: int,
        mode: str = "GENERAL",
    ) -> None:
        """Send a room-clean command."""
        command_kwargs: dict[str, Any] = {"room_ids": room_ids, "map_id": map_id}
        if mode != "GENERAL":
            command_kwargs["mode"] = mode

        command = self.coordinator.build_device_command("room_clean", **command_kwargs)
        self.coordinator.set_active_cleaning_targets(room_ids=room_ids)
        await self.coordinator.async_send_command(command)

    async def _async_send_room_custom(
        self,
        room_config: list[dict[str, Any]] | list[int],
        map_id: int,
        **kwargs: Any,
    ) -> None:
        """Send room customization parameters."""
        command = self.coordinator.build_device_command(
            "set_room_custom",
            room_config=room_config,
            map_id=map_id,
            **kwargs,
        )
        await self.coordinator.async_send_command(command)

    async def _async_handle_room_clean(self, params: dict[str, Any]) -> None:
        """Handle room_clean command with optional custom parameters."""
        map_id = params.get("map_id") or self.coordinator.resolve_map_id()

        # New-style: 'rooms' is a list of dicts with per-room config
        rooms_config = params.get("rooms")

        if rooms_config and isinstance(rooms_config, list):
            # Extract and validate IDs for the clean command
            room_ids: list[int] = []
            valid_rooms: list[dict[str, Any]] = []
            for r in rooms_config:
                if not isinstance(r, dict) or "id" not in r:
                    continue
                try:
                    room_ids.append(int(r["id"]))
                    valid_rooms.append(r)
                except (ValueError, TypeError):
                    _LOGGER.warning("Skipping room with invalid id: %s", r.get("id"))

            if not room_ids:
                return

            # 1. Configure Room Params (Pass the list of dicts)
            await self._async_send_room_custom(valid_rooms, map_id)

            # 2. Start Clean with Custom Mode
            await self._async_send_room_clean(room_ids, map_id, mode="CUSTOMIZE")
            return

        # Legacy-style: 'room_ids' list of ints (or one id) + optional global params
        if "room_ids" not in params:
            return

        raw_ids = params["room_ids"]
        if isinstance(raw_ids, (int, float, str)):
            raw_ids = [raw_ids]  # a single id, as in `room_ids: 3`
        room_ids = []
        for rid in raw_ids:
            try:
                room_ids.append(int(rid))
            except (ValueError, TypeError):
                _LOGGER.warning("Skipping room with invalid id: %s", rid)

        if not room_ids:
            return

        merged_params = self._merge_room_clean_defaults(params)

        fan_speed = merged_params.get("fan_speed")
        water_level = merged_params.get("water_level")
        clean_times = merged_params.get("clean_times")
        clean_mode = merged_params.get("clean_mode")
        clean_intensity = merged_params.get("clean_intensity")
        edge_mopping = merged_params.get("edge_mopping")

        has_explicit_custom = (
            any(
                v is not None
                for v in [
                    fan_speed,
                    water_level,
                    clean_times,
                    clean_mode,
                    clean_intensity,
                ]
            )
            or edge_mopping is not None
        )

        if has_explicit_custom:
            # 1. Configure Room Params
            await self._async_send_room_custom(
                room_ids,
                map_id,
                fan_speed=fan_speed,
                water_level=water_level,
                clean_times=clean_times,
                clean_mode=clean_mode,
                clean_intensity=clean_intensity,
                edge_mopping=edge_mopping,
            )

            # 2. Start Clean with Custom Mode
            await self._async_send_room_clean(room_ids, map_id, mode="CUSTOMIZE")
            return

        # 1. Start Clean with GENERAL Mode
        await self._async_send_room_clean(room_ids, map_id)

    async def _async_handle_zone_clean(self, params: dict[str, Any]) -> None:
        """Handle a zone_clean command.

        ``params['zones']`` is a list of normalized rectangles ``(x0, y0, x1, y1)``
        in fractions (0-1) of the rendered map image.  They are converted to
        world-cm quadrilaterals against the current map and dispatched as a
        select-zones clean (mirrors ``_async_handle_room_clean``).
        """
        rects = params.get("zones") or params.get("rects")
        if not rects or not isinstance(rects, list):
            _LOGGER.warning("zone_clean called without a 'zones' list of rectangles")
            return

        quads_cm = self.coordinator.normalized_rects_to_quads_cm(rects)
        if not quads_cm:
            if not self.coordinator.receives_map:
                connection_type = self.coordinator.connection_type
                raise HomeAssistantError(
                    f"zone_clean needs the map, which {self.coordinator.device_name} "
                    f"does not receive over its Tuya ({connection_type}) connection; "
                    "use room_clean instead"
                )
            raise HomeAssistantError(
                "zone_clean: no map available yet (run a clean once so the map "
                "populates) or all rectangles were invalid — nothing sent"
            )

        map_id = params.get("map_id") or self.coordinator.resolve_map_id()
        clean_times = int(params.get("clean_times", 1))

        command = self.coordinator.build_device_command(
            "zone_clean",
            zones_cm=quads_cm,
            map_id=map_id,
            clean_times=clean_times,
        )
        if not command:
            return

        self.coordinator.set_active_cleaning_targets(zone_count=len(quads_cm))
        await self.coordinator.async_send_command(command)

    async def async_clean_segments(self, segment_ids: list[str], **kwargs: Any) -> None:
        """Clean specific segments with current custom parameters."""
        room_ids = [
            int(segment_id) for segment_id in segment_ids if segment_id.isdigit()
        ]

        if not room_ids:
            return

        # Use the same room_clean handling logic that supports custom parameters
        params = {"room_ids": room_ids}
        await self._async_handle_room_clean(params)

    async def async_room_at_point(self, x: float, y: float) -> ServiceResponse:
        """Resolve which room sits under a normalized (0-1) point on the rendered map.

        Backs the bundled card's tap-a-room-on-the-map selection. ``x``/``y`` are
        fractions of the rendered map image (top-left origin). Returns
        ``{"room_id": int, "room_name": str}``; ``room_id`` -1 means "no room
        there" (0 is a valid room id on some robots).
        """
        room_id, room_name = self.coordinator.room_id_at_normalized(x, y)
        if room_id is None:
            return {"room_id": -1, "room_name": ""}
        return {"room_id": room_id, "room_name": room_name or ""}

    async def async_remote_drive(self, direction: str, duration: float = 1.0) -> None:
        """Drive by hand for ``duration`` seconds, then brake.

        The robot only keeps moving while the command is repeated, so a single
        service call becomes a bounded run: safe against a lost connection or a
        stuck automation. ``brake`` (or a zero duration) just stops.
        """
        coordinator = self.coordinator
        if coordinator.api_type != "novel":
            raise HomeAssistantError("Manual drive needs a protobuf (novel) robot")
        if direction not in REMOTE_DIRECTIONS or not math.isfinite(duration) or not 0 <= duration <= _REMOTE_MAX_SECONDS:
            raise HomeAssistantError("Choose a valid direction and a finite duration between 0 and 10 seconds")
        if direction != "brake" and duration > 0:
            if coordinator.data.status_code != WORK_STATE_REMOTE_CTRL:
                raise HomeAssistantError("Enable manual control before driving the robot")
            if self._remote_driving:
                raise HomeAssistantError("A manual drive is already running; brake before starting another")
            command = coordinator.build_device_command("remote_move", direction=direction)
            self._remote_driving = True
            self._remote_stop.clear()
            try:
                loop = asyncio.get_running_loop()
                end = loop.time() + duration
                while not self._remote_stop.is_set() and coordinator.data.status_code == WORK_STATE_REMOTE_CTRL:
                    await coordinator.async_send_command(command, wait=False)
                    if loop.time() + _REMOTE_REPEAT_SECONDS >= end:
                        # Wait out the rest so the brake goes out at `end`, not a
                        # repeat interval early; a brake call still ends it sooner.
                        with suppress(TimeoutError):
                            await asyncio.wait_for(
                                self._remote_stop.wait(), max(0.0, end - loop.time())
                            )
                        break
                    with suppress(TimeoutError):
                        await asyncio.wait_for(self._remote_stop.wait(), _REMOTE_REPEAT_SECONDS)
            finally:
                try:
                    await coordinator.async_send_command(
                        coordinator.build_device_command("remote_move", direction="brake"),
                        wait=False,
                    )
                finally:
                    self._remote_driving = False
            return
        self._remote_stop.set()
        await coordinator.async_send_command(
            coordinator.build_device_command("remote_move", direction="brake"),
            wait=False,
        )

    async def _async_map_command(self, what: str, command: str, **kwargs: Any) -> None:
        """Build and send a map-management command (protobuf robots only)."""
        if self.coordinator.api_type != "novel":
            raise HomeAssistantError(
                f"{what} needs a protobuf (novel) Eufy robot, "
                f"not api_type={self.coordinator.api_type}"
            )
        try:
            built = self.coordinator.build_device_command(command, **kwargs)
        except (TypeError, ValueError, OverflowError) as err:
            raise HomeAssistantError(f"{what}: invalid parameters ({err})") from err
        if not built:
            raise HomeAssistantError(f"{what}: invalid parameters")
        await self.coordinator.async_send_command(built)

    async def async_start_mapping(self, replace_map: bool = False) -> None:
        """Explore the whole floor without cleaning to build a new map.

        A new map can replace the current one (rooms, names, zones), so it needs
        replace_map when rooms exist, and the robot must be on the dock or idle
        with no job pending. A mid-clean mop wash or a recharge-and-resume also
        reads as docked, so the task status is checked too.
        """
        data = self.coordinator.data
        if data.activity not in ("docked", "charging", "idle"):
            raise HomeAssistantError(
                f"start_mapping: the robot is {data.activity}; dock it or stop it first"
            )
        if data.task_status in _MAPPING_BLOCKED_TASK_STATUSES:
            raise HomeAssistantError(
                f"start_mapping: a job is still pending ({data.task_status}); "
                "let it finish or stop it first"
            )
        if data.rooms and not replace_map:
            raise HomeAssistantError(
                "start_mapping: this robot already has a map with rooms, which a new "
                "mapping run may replace; set replace_map: true to go ahead"
            )
        await self._async_map_command("start_mapping", "start_mapping")

    async def async_save_map(self) -> None:
        """Save the robot's current map, as the app does after a mapping run."""
        await self._async_map_command("save_map", "map_save")

    async def async_rename_room(self, room_id: int, name: str) -> None:
        """Rename a room on the current map."""
        await self._async_map_command(
            "rename_room", "rename_room",
            map_id=self.coordinator.resolve_map_id(), room_id=room_id, name=name,
        )

    async def async_merge_rooms(self, room_ids: list[int]) -> None:
        """Merge adjacent rooms on the current map."""
        await self._async_map_command(
            "merge_rooms", "merge_rooms",
            map_id=self.coordinator.resolve_map_id(), room_ids=room_ids,
        )

    async def async_divide_room(self, room_id: int, points: list[list[float]]) -> None:
        """Split a room along a line given in world cm."""
        await self._async_map_command(
            "divide_room", "divide_room",
            map_id=self.coordinator.resolve_map_id(), room_id=room_id,
            points_cm=[(p[0], p[1]) for p in points],
        )

    async def async_map_load(self, cloud_mapid: int, seq: int = 1) -> None:
        """Switch the active map to a saved multi-map by its cloud map id.

        Loads the target map and its room list immediately. The robot re-localizes
        onto the new map only when it next MOVES — see the ``map_load`` service
        docs for the workaround: a single-room clean (via a script or the card's
        room list) is the most reliable way to ground the pose; avoid map-tap or
        zone targeting until the frame re-grounds. Multi-map switching is a novel
        (protobuf) feature; scalar/legacy devices have no multi-map.
        """
        if self.coordinator.api_type != "novel":
            raise HomeAssistantError(
                "Switching maps is only supported on novel (protobuf) devices, "
                f"not api_type={self.coordinator.api_type}"
            )
        command = self.coordinator.build_device_command(
            "map_load", cloud_mapid=int(cloud_mapid), seq=int(seq)
        )
        if not command:
            raise HomeAssistantError(
                "Failed to build map_load command "
                "(unsupported device or invalid map id)"
            )
        await self.coordinator.async_send_command(command)

    async def async_forget_map(self, cloud_mapid: int) -> None:
        """Remove a saved map from the Switch Map list (``last_seen_maps``).

        For maps that no longer exist on the device — deleted in the app or wiped by a
        factory reset — which otherwise linger in the selector forever (the list is
        learn-as-seen; the device exposes no authoritative map list to reconcile
        against). Local only: nothing is sent to the robot. The ACTIVE map can't be
        forgotten (it would immediately re-seed); forgetting an unknown id is a no-op.
        """
        cloud_mapid = int(cloud_mapid)
        if cloud_mapid == self.coordinator.data.map_id:
            raise HomeAssistantError(
                f"Cannot forget map {cloud_mapid} — it is the active map."
            )
        await self.coordinator.async_forget_map(cloud_mapid)

    @property
    def supported_features(self) -> VacuumEntityFeature:
        """Return the features supported by the vacuum."""
        supported_features = _BASE_SUPPORTED_FEATURES
        if self.coordinator.api_type == "scalar":
            # Vacuum-only Tuya device (e.g. G50): no maps/areas and no spot clean.
            # Drop CLEAN_SPOT (unsupported) and never advertise CLEAN_AREA, so the
            # UI doesn't offer "cleaning by area" (there are no rooms to map).
            return supported_features & ~VacuumEntityFeature.CLEAN_SPOT
        if _CLEAN_AREA_FEATURE is not None and self.coordinator.api_type != "legacy":
            supported_features |= _CLEAN_AREA_FEATURE
        return supported_features

    @property
    def activity(self) -> VacuumActivity | None:
        """Return the current vacuum activity."""
        activity = self.coordinator.data.activity
        if activity in _ACTIVITY_MAP:
            return _ACTIVITY_MAP[activity]
        return None

    @property
    def fan_speed(self) -> str | None:
        """Return the fan speed of the vacuum."""
        return self.coordinator.data.fan_speed

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        data = self.coordinator.data
        rooms = self._get_extra_room_attributes()
        segments = self._get_extra_segment_attributes()
        return {
            "cleaning_time": data.cleaning_time,
            "cleaning_area": data.cleaning_area,
            "task_status": data.task_status,
            "trigger_source": data.trigger_source,
            **error_attributes(data),
            "error_message": data.error_message,
            "warn_codes": data.warn_codes,
            "status_code": data.status_code,
            "work_mode": data.work_mode,
            "active_room_ids": data.active_room_ids,
            "active_zone_count": data.active_zone_count,
            "rooms": rooms,
            "segments": segments,
        }

    async def async_return_to_base(self, **kwargs: Any) -> None:
        """Set the vacuum cleaner to return to the dock."""
        await self.coordinator.async_send_command(
            self.coordinator.build_device_command("return_to_base")
        )

    async def async_start(self, **kwargs: Any) -> None:
        """Start or resume the cleaning task."""
        if self.activity == VacuumActivity.PAUSED:
            await self.coordinator.async_send_command(
                self.coordinator.build_device_command("play")
            )
        else:
            await self.coordinator.async_send_command(
                self.coordinator.build_device_command("start_auto")
            )

    async def async_pause(self, **kwargs: Any) -> None:
        """Pause the cleaning task."""
        await self.coordinator.async_send_command(
            self.coordinator.build_device_command("pause")
        )

    async def async_stop(self, **kwargs: Any) -> None:
        """Stop the cleaning task."""
        await self.coordinator.async_send_command(
            self.coordinator.build_device_command("stop")
        )

    async def async_clean_spot(self, **kwargs: Any) -> None:
        """Perform a spot clean-up."""
        await self.coordinator.async_send_command(
            self.coordinator.build_device_command("clean_spot")
        )

    async def async_locate(self, **kwargs: Any) -> None:
        """Locate the vacuum cleaner."""
        await self.coordinator.async_send_command(
            self.coordinator.build_device_command("find_robot", active=True)
        )

    async def async_set_fan_speed(self, fan_speed: str, **kwargs: Any) -> None:
        """Set fan speed."""
        if fan_speed not in self.fan_speed_list:
            raise ValueError(f"Fan speed {fan_speed} not supported")

        await self.coordinator.async_send_command(
            self.coordinator.build_device_command("set_fan_speed", fan_speed=fan_speed)
        )

    async def async_get_segments(self) -> list[Segment]:
        """Return list of cleanable segments."""
        return self._get_room_segments()

    @property
    def stored_last_seen_segments(self) -> list[Segment] | None:
        """Return segments as seen by the user, when last mapping the areas."""
        stored_segments = self.coordinator.last_seen_segments
        if stored_segments is None:
            return None
        return _deserialize_segments(stored_segments)

    @callback
    def async_create_segments_issue(self) -> None:
        """Create a repair issue when vacuum segments have changed."""
        if not self._has_config_entry():
            _LOGGER.warning("Cannot create segments issue: no config entry available")
            return
        async_create_issue(
            hass=self.coordinator.hass,
            domain=DOMAIN,
            issue_id=self._get_segments_issue_id(),
            is_fixable=False,
            severity=IssueSeverity.WARNING,
            translation_key="segments_changed",
            translation_placeholders={"device_name": self.coordinator.device_name},
        )

    async def async_send_command(
        self,
        command: str,
        params: dict[str, Any] | list[Any] | None = None,
        **kwargs: Any,
    ) -> None:
        """Send a raw command to the vacuum."""
        if command == "scene_clean":
            if isinstance(params, dict) and "scene_id" in params:
                scene_id = params["scene_id"]
                scene_name = next(
                    (
                        scene.get("name")
                        for scene in self.coordinator.data.scenes
                        if scene["id"] == scene_id
                    ),
                    None,
                )
                await self.coordinator.async_send_command(
                    self.coordinator.build_device_command(
                        "scene_clean", scene_id=scene_id
                    )
                )
                self.coordinator.set_active_scene(scene_id, scene_name)
            return

        if command == "room_clean" and isinstance(params, dict):
            await self._async_handle_room_clean(params)
            return

        if command == "zone_clean" and isinstance(params, dict):
            await self._async_handle_zone_clean(params)
            return

        # Handle Apple Home app_segment_clean command: a list of room ids (int,
        # str or float from JSON), cleaned like room_clean's room_ids.
        if command == "app_segment_clean" and isinstance(params, list):
            await self._async_handle_room_clean({"room_ids": params})
            return

        command_kwargs: dict[str, Any] = {}
        if isinstance(params, dict):
            command_kwargs.update(params)
        command_kwargs.update(kwargs)
        # Route raw service commands through the device's DPS protocol too, so
        # e.g. vacuum.send_command "pause" emits a scalar write on scalar
        # (Tuya) devices. build_device_command applies the coordinator's
        # detected api_type itself; an explicit api_type in params overrides it
        # — but ONLY for novel/scalar devices. A legacy (Tuya Cloud plain-value)
        # device can't speak protobuf, so it always uses build_device_command
        # (build_legacy_command) regardless of any api_type override.
        if "api_type" in command_kwargs and self.coordinator.api_type != "legacy":
            command_dict = build_command(command, **command_kwargs)
        else:
            command_kwargs.pop("api_type", None)
            command_dict = self.coordinator.build_device_command(
                command, **command_kwargs
            )
        if command_dict:
            await self.coordinator.async_send_command(command_dict)
            return

        _LOGGER.warning(
            "Command %s with params %s generated an empty payload (invalid parameters).",
            command,
            params,
        )

    @callback
    def _check_for_segment_changes(self) -> None:
        """Check for segment changes and create issue if needed."""
        if not self._has_config_entry():
            # Cannot create issues without config entry
            return
        current_segments = self._get_room_segments()
        last_seen = self.stored_last_seen_segments

        if last_seen is None:
            # No previous mapping stored — silently record the baseline so future
            # changes can be detected.  Do NOT raise an issue here; the user has
            # not yet had a chance to configure area mapping.
            if current_segments:
                _LOGGER.info(
                    "First time detecting segments for %s: storing baseline (%d segments)",
                    self.coordinator.device_name,
                    len(current_segments),
                )
                self._store_last_seen_segments(current_segments)
            return

        # Compare segment IDs and names
        current_dict = _segment_name_map(current_segments)
        last_dict = _segment_name_map(last_seen)

        if current_dict != last_dict:
            _LOGGER.info(
                "Segment changes detected for %s: creating repair issue",
                self.coordinator.device_name,
            )
            self.async_create_segments_issue()

    @callback
    def _store_last_seen_segments(self, segments: list[Segment]) -> None:
        """Store the current segments as last seen and clear any existing issue."""
        serialized_segments = _serialize_segments(segments)
        # Fire-and-forget: storage errors are logged by HA's task runner.
        # The race window for rapid segment updates is small (debounced by 2s
        # in the coordinator) and acceptable for this non-critical persistence.
        self.coordinator.hass.async_create_task(
            self.coordinator.async_save_segments(serialized_segments)
        )
        # Clear any existing segment change issue
        async_delete_issue(
            hass=self.coordinator.hass,
            domain=DOMAIN,
            issue_id=self._get_segments_issue_id(),
        )
        _LOGGER.info(
            "Updated last seen segments for %s: %d segments stored",
            self.coordinator.device_name,
            len(segments),
        )
