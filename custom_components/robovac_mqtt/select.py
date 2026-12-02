from __future__ import annotations

import copy
import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from ._orphan_cleanup import prune_orphan_entities
from .const import (
    AUTO_CLEAN_TIMES_MAX,
    AUTO_CLEAN_TIMES_MIN,
    DOMAIN,
    DRY_DURATION_MAP,
    EUFY_CLEAN_CLEANING_INTENSITIES,
    EUFY_CLEAN_CLEANING_MODES,
    EUFY_CLEAN_NOVEL_CLEAN_SPEED,
    EUFY_CLEAN_WATER_LEVELS,
    HEIGHT_DETECTION_MODES,
    LEGACY_CLEAN_SPEEDS,
    SCALAR_CLEAN_PATTERN_NAMES,
    SCALAR_SUCTION_LEVELS,
    VOICE_CATALOG,
)
from .coordinator import EufyCleanCoordinator
from .entity import API_TYPE_NOVEL, API_TYPE_SCALAR, filter_supported_entities

_LOGGER = logging.getLogger(__name__)


def _format_option_label(item: dict[str, Any], default_name: str) -> str:
    """Format a select option label as '<name> (ID: <id>)'."""
    return f"{item.get('name') or default_name} (ID: {item['id']})"


_MOP_INTENSITY_TO_WATER_LEVEL = {
    "Quiet": "Low",
    "Automatic": "Medium",
    "Max": "High",
}
_WATER_LEVEL_TO_MOP_INTENSITY = {
    value: key for key, value in _MOP_INTENSITY_TO_WATER_LEVEL.items()
}


def _optimistically_update_state(
    coordinator: EufyCleanCoordinator, **changes: Any
) -> None:
    """Optimistically update the coordinator state and notify listeners.

    If the device command fails silently, the UI will show the wrong state
    until the next DPS update from the device.
    """
    _LOGGER.debug(
        "Optimistically updating state for %s: %s",
        coordinator.device_name,
        changes,
    )
    new_data = replace(coordinator.data, **changes)
    coordinator.async_set_updated_data(new_data)


PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Setup select entities."""
    data = hass.data[DOMAIN][config_entry.entry_id]
    coordinators: list[EufyCleanCoordinator] = data["coordinators"]

    entities = []

    for coordinator in coordinators:
        _LOGGER.debug("Adding select entities for %s", coordinator.device_name)

        # Universal selects that work on every api type, including legacy:
        # SuctionLevelSelectEntity's set_fan_speed is a supported legacy command,
        # and CleaningPatternSelectEntity is scalar-only (dropped for legacy by
        # filter_supported_entities anyway).
        candidates = [
            SuctionLevelSelectEntity(coordinator),
            CleaningPatternSelectEntity(coordinator),
        ]

        # Novel-only selects. Legacy (Tuya Cloud plain-value) devices cannot
        # drive these: their commands route to build_legacy_command, which
        # returns {} and is silently dropped — so a legacy device would show
        # functional-looking but no-op dropdowns. filter_supported_entities does
        # NOT exclude them because effective_api_type buckets "legacy" as
        # "novel", so guard explicitly (matching number/button/sensor).
        if coordinator.api_type != "legacy":
            candidates += [
                CleaningModeSelectEntity(coordinator),
                WaterLevelSelectEntity(coordinator),
                MopIntensitySelectEntity(coordinator),
                CleaningIntensitySelectEntity(coordinator),
                HeightDetectionSelectEntity(coordinator),
                DockSelectEntity(
                    coordinator,
                    "wash_frequency_mode",
                    "Wash Frequency Mode",
                    list(_WASH_FREQ_MODES),
                    lambda cfg: _WASH_FREQ_MODES_BY_PROTO.get(
                        cfg.get("wash", {}).get("wash_freq", {}).get("mode", "ByPartition"),
                        "ByRoom",
                    ),
                    _set_wash_freq_mode,
                    icon="mdi:calendar-sync",
                ),
                DockSelectEntity(
                    coordinator,
                    "dry_duration",
                    "Dry Duration",
                    list(DRY_DURATION_MAP.values()),
                    _get_dry_duration,
                    _set_dry_duration,
                    icon="mdi:timer-sand",
                ),
                DockSelectEntity(
                    coordinator,
                    "auto_empty_mode",
                    "Auto Empty Mode",
                    ["Smart", "15 min", "30 min", "45 min", "60 min"],
                    _get_collect_dust_mode,
                    _set_collect_dust_mode,
                    icon="mdi:delete-restore",
                ),
                VoiceSelectEntity(coordinator),
            ]

        # Transport-based hiding (complementary to api-type gating):
        # Scene data is delivered through Eufy's encrypted P2P channel which
        # only the MQTT transport receives — skip on Tuya transports rather
        # than expose permanently-`unknown` UI.
        if coordinator.connection_type == "mqtt":
            candidates.append(SceneSelectEntity(coordinator))
            candidates.append(MapSelectEntity(coordinator))
        # The S1 Pro stores its whole-house passes in DPS 154 (CleanTimes);
        # only verified over Tuya.
        if coordinator.tuya_transport:
            candidates.append(CleaningTimesSelectEntity(coordinator))
        # The room list comes with the map, or from a manual {room_id: name}
        # override supplied through the options flow.
        if coordinator.receives_map or coordinator.room_name_overrides:
            candidates.append(RoomSelectEntity(coordinator))

        entities.extend(filter_supported_entities(coordinator, candidates))

    # Prune registry orphans (e.g., scene/clean_room entities registered by an
    # older build but no longer created on Tuya transports).
    prune_orphan_entities(
        hass,
        config_entry.entry_id,
        coordinators,
        added_unique_ids={e.unique_id for e in entities if e.unique_id},
        platform="select",
    )

    async_add_entities(entities)


# Wash-frequency option -> WashCfg.BackwashFreq.Mode. The S1 Pro washes by area.
_WASH_FREQ_MODES = {"ByRoom": "ByPartition", "ByTime": "ByTime", "ByArea": "ByArea"}
_WASH_FREQ_MODES_BY_PROTO = {proto: option for option, proto in _WASH_FREQ_MODES.items()}


def _set_wash_freq_mode(cfg: dict[str, Any], val: str) -> None:
    """Helper to set wash freq mode."""
    if "wash" not in cfg:
        cfg["wash"] = {}
    if "wash_freq" not in cfg["wash"]:
        cfg["wash"]["wash_freq"] = {}
    cfg["wash"]["wash_freq"]["mode"] = _WASH_FREQ_MODES[val]


def _get_dry_duration(cfg: dict[str, Any]) -> str:
    """Helper to get dry duration."""
    dry = cfg.get("dry", {})
    level = dry.get("duration", {}).get("level", "SHORT")
    return DRY_DURATION_MAP.get(level, "3h")


def _set_dry_duration(cfg: dict[str, Any], val: str) -> None:
    """Helper to set dry duration."""
    # Find key by value
    for level, display in DRY_DURATION_MAP.items():
        if display == val:
            if "dry" not in cfg:
                cfg["dry"] = {}
            if "duration" not in cfg["dry"]:
                cfg["dry"]["duration"] = {}
            cfg["dry"]["duration"]["level"] = level
            return


def _get_collect_dust_mode(cfg: dict[str, Any]) -> str:
    """Helper to get collect dust mode."""
    mode = cfg.get("collectdust_v2", {}).get("mode", {})
    val = mode.get("value", "BY_TASK")

    if val in (2, "2", "BY_TASK"):
        return "Smart"

    if val == "BY_TIME":
        time = mode.get("time", 15)
        return f"{time} min"

    return "Smart"


def _set_collect_dust_mode(cfg: dict[str, Any], val: str) -> None:
    """Helper to set collect dust mode."""
    if "collectdust_v2" not in cfg:
        cfg["collectdust_v2"] = {}
    if "mode" not in cfg["collectdust_v2"]:
        cfg["collectdust_v2"]["mode"] = {}

    if val == "Smart":
        cfg["collectdust_v2"]["mode"]["value"] = 2
    else:
        try:
            minutes = int(val.split(" ")[0])
            cfg["collectdust_v2"]["mode"]["value"] = 1
            cfg["collectdust_v2"]["mode"]["time"] = minutes
        except (ValueError, IndexError):
            pass


class DockSelectEntity(CoordinatorEntity[EufyCleanCoordinator], SelectEntity):
    """Configuration select for Dock/Station settings.

    Station features; scalar (Tuya) vacuum-only devices like the G50 have no
    station.
    """

    supported_api_types = (API_TYPE_NOVEL,)

    def __init__(
        self,
        coordinator: EufyCleanCoordinator,
        id_suffix: str,
        name_suffix: str,
        options: list[str],
        getter: Callable[[dict[str, Any]], str],
        setter: Callable[[dict[str, Any], str], None],
        icon: str | None = None,
    ) -> None:
        """Initialize the dock select entity."""
        super().__init__(coordinator)
        self._id_suffix = id_suffix
        self._getter = getter
        self._setter = setter
        self._attr_options = options
        self._attr_unique_id = f"{coordinator.device_id}_{id_suffix}"
        self._attr_has_entity_name = True
        self._attr_name = name_suffix
        self._attr_entity_category = EntityCategory.CONFIG
        if icon:
            self._attr_icon = icon

        self._attr_device_info = coordinator.device_info

    @property
    def current_option(self) -> str | None:
        """Return the current selected option."""
        cfg = self.coordinator.data.dock_auto_cfg
        if not cfg:
            return None
        try:
            return self._getter(cfg)
        except Exception as e:
            _LOGGER.debug("Error getting select option for %s: %s", self.name, e)
            return None

    @property
    def available(self) -> bool:
        """Return whether the entity is available."""
        return super().available and bool(self.coordinator.data.dock_auto_cfg)

    async def async_select_option(self, option: str) -> None:
        """Change the selected option."""
        if not self.coordinator.data.dock_auto_cfg:
            raise HomeAssistantError("Dock configuration not yet received from device")
        cfg = copy.deepcopy(self.coordinator.data.dock_auto_cfg)
        self._setter(cfg, option)

        command = self.coordinator.build_device_command("set_auto_cfg", cfg=cfg)
        await self.coordinator.async_send_command(command)


class SceneSelectEntity(CoordinatorEntity[EufyCleanCoordinator], SelectEntity):
    """Select entity for choosing and triggering cleaning scenes."""

    supported_api_types = (API_TYPE_NOVEL,)

    def __init__(self, coordinator: EufyCleanCoordinator) -> None:
        """Initialize scene select."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.device_id}_scene_select"
        self._attr_has_entity_name = True
        self._attr_name = "Scene/Task"
        self._attr_icon = "mdi:play-circle-outline"

        self._attr_device_info = coordinator.device_info

    _PLACEHOLDER = "None"

    @property
    def options(self) -> list[str]:
        """Return available tasks with a placeholder as the first entry."""
        opts = [self._PLACEHOLDER] + [
            _format_option_label(s, "Task") for s in self.coordinator.data.scenes
        ]
        # If the active scene is not in the list, append it so HA does not log a warning.
        current = self.current_option
        if current and current != self._PLACEHOLDER and current not in opts:
            opts.append(current)
        return opts

    @property
    def current_option(self) -> str | None:
        """Return the currently active task, or the placeholder when idle."""
        current_id = self.coordinator.data.current_scene_id
        if current_id > 0:
            for scene in self.coordinator.data.scenes:
                if scene["id"] == current_id:
                    return _format_option_label(scene, "Task")

            if self.coordinator.data.current_scene_name:
                return f"{self.coordinator.data.current_scene_name} (ID: {current_id})"

        return self._PLACEHOLDER

    async def async_select_option(self, option: str) -> None:
        """Trigger the selected task."""
        if option == self._PLACEHOLDER:
            return

        scenes = self.coordinator.data.scenes
        scene = next(
            (s for s in scenes if _format_option_label(s, "Task") == option),
            None,
        )
        if not scene:
            _LOGGER.error("Task '%s' not found", option)
            return

        scene_id = scene["id"]
        _LOGGER.info("Triggering scene '%s' (ID: %s)", option, scene_id)

        command = self.coordinator.build_device_command("scene_clean", scene_id=scene_id)
        await self.coordinator.async_send_command(command)
        self.coordinator.set_active_scene(scene_id, scene.get("name"))

        self.async_write_ha_state()


class RoomSelectEntity(CoordinatorEntity[EufyCleanCoordinator], SelectEntity):
    """Select entity for choosing and triggering room cleaning.

    Two data sources for the room list, in priority order:

    1. ``coordinator.room_name_overrides`` — manual ``{room_id: name}`` mapping
       supplied via the options flow. Used on transports that can't deliver
       the room list from the device (Tuya cloud / local Tuya), and also
       useful as an MQTT-side override if the device's auto-supplied names
       are wrong or unfriendly.
    2. ``coordinator.data.rooms`` — names received via the MQTT/P2P
       MultiMapsManageResponse / RoomParams stream.
    """

    supported_api_types = (API_TYPE_NOVEL,)

    def __init__(self, coordinator: EufyCleanCoordinator) -> None:
        """Initialize room select."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.device_id}_room_select"
        self._attr_has_entity_name = True
        self._attr_name = "Clean Room"
        self._attr_icon = "mdi:door-open"

        self._attr_device_info = coordinator.device_info

    _PLACEHOLDER = "None"

    def _override_rooms(self) -> list[dict[str, Any]]:
        """Return manual overrides as a [{id, name}] list (sorted by ID for stable ordering)."""
        overrides = self.coordinator.room_name_overrides
        if not overrides:
            return []
        return [{"id": rid, "name": name} for rid, name in sorted(overrides.items())]

    def _active_rooms(self) -> list[dict[str, Any]]:
        """Choose between override and P2P-derived rooms (overrides win)."""
        if rooms := self._override_rooms():
            return rooms
        return self.coordinator.data.rooms

    @property
    def options(self) -> list[str]:
        """Return available rooms with a placeholder as the first entry."""
        return [self._PLACEHOLDER] + [
            _format_option_label(r, "Room") for r in self._active_rooms()
        ]

    @property
    def current_option(self) -> str | None:
        """Return active room if cleaning, otherwise the placeholder."""
        active_ids = set(self.coordinator.data.active_room_ids)
        if active_ids:
            for r in self._active_rooms():
                if r.get("id") in active_ids:
                    return _format_option_label(r, "Room")
        return self._PLACEHOLDER

    async def async_select_option(self, option: str) -> None:
        """Trigger cleaning of the selected room."""
        if option == self._PLACEHOLDER:
            return

        rooms = self._active_rooms()
        room = next(
            (r for r in rooms if _format_option_label(r, "Room") == option),
            None,
        )
        if not room:
            _LOGGER.error("Room '%s' not found", option)
            return

        room_id = room["id"]
        # Manual override wins, then the discovered map_id, then 1.
        map_id = self.coordinator.resolve_map_id()
        _LOGGER.info(
            "Triggering cleaning for room '%s' (ID: %s, Map ID: %s)",
            option,
            room_id,
            map_id,
        )

        command = self.coordinator.build_device_command("room_clean", room_ids=[room_id], map_id=map_id)
        await self.coordinator.async_send_command(command)
        self.coordinator.set_active_cleaning_targets(room_ids=[room_id])

        self.async_write_ha_state()


class MapSelectEntity(CoordinatorEntity[EufyCleanCoordinator], SelectEntity):
    """Writable map switcher ("Switch Map").

    Distinct from the read-only "Active Map" *sensor*: this is the selector you
    use to change maps. Options accumulate as the robot visits maps — the map id
    arrives reliably over the DPS state stream (the same signal the Active Map
    sensor tracks), so every map the robot has been on is appended and becomes
    switchable, shown as ``Map (ID: <id>)``. A friendly name is layered in when
    that map's ``MapDescription`` is seen on the biz stream — the device only
    emits it when you rename the map in the app (a plain switch or view carries
    only the id), after which the name is persisted with the id. Bulk enumeration
    (``MAP_GET_ALL``) is P2P-only, so this is a learn-as-seen list.

    Selecting an option sends ``map_load``. NOTE: the robot pose does not
    re-localize onto the new map until the vacuum next MOVES — see the
    ``map_load`` service docs for the single-room-clean workaround.
    """

    supported_api_types = (API_TYPE_NOVEL,)

    def __init__(self, coordinator: EufyCleanCoordinator) -> None:
        """Initialize the map switcher select."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.device_id}_map_select"
        self._attr_has_entity_name = True
        self._attr_name = "Switch Map"
        self._attr_icon = "mdi:map-outline"
        self._attr_device_info = coordinator.device_info

    def _known_maps(self) -> dict[int, str]:
        """Discovered ``{map_id: name}``, including the active map id if unnamed."""
        maps = dict(self.coordinator.last_seen_maps or {})
        active = self.coordinator.data.map_id
        if active and active not in maps:
            maps[active] = ""  # id-only; label falls back to "Map (ID: <id>)"
        return maps

    @property
    def options(self) -> list[str]:
        """Return discovered maps as labels, sorted by id for stable ordering."""
        return [
            _format_option_label({"id": mid, "name": name}, "Map")
            for mid, name in sorted(self._known_maps().items())
        ]

    @property
    def current_option(self) -> str | None:
        """Return the active map's label."""
        active = self.coordinator.data.map_id
        if not active:
            return None
        return _format_option_label(
            {"id": active, "name": self._known_maps().get(active, "")}, "Map"
        )

    @property
    def available(self) -> bool:
        """Available once at least one map has been discovered."""
        return super().available and bool(self._known_maps())

    async def async_select_option(self, option: str) -> None:
        """Switch the active map to the selected one via ``map_load``."""
        target = next(
            (
                mid
                for mid, name in self._known_maps().items()
                if _format_option_label({"id": mid, "name": name}, "Map") == option
            ),
            None,
        )
        if target is None:
            raise HomeAssistantError(f"Unknown map option: {option}")

        command = self.coordinator.build_device_command("map_load", cloud_mapid=target)
        if not command:
            raise HomeAssistantError("map_load is not supported on this device")
        await self.coordinator.async_send_command(command)
        self.async_write_ha_state()


_SUCTION_LEVELS = [speed.value for speed in EUFY_CLEAN_NOVEL_CLEAN_SPEED]


# pylint: disable=no-self-use
class _StateBackedSelectEntity(CoordinatorEntity[EufyCleanCoordinator], SelectEntity):
    """Base class for selects backed by coordinator state and a device command."""

    _command_name: str
    _command_arg_name: str
    _state_field: str
    _available_field: str | None = None
    _log_label: str

    def __init__(
        self, coordinator: EufyCleanCoordinator, unique_id_suffix: str
    ) -> None:
        """Initialize the state-backed select entity."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.device_id}_{unique_id_suffix}"
        self._attr_device_info = coordinator.device_info

    @property
    def current_option(self) -> str | None:
        """Return the current selected option."""
        return self._state_to_option(getattr(self.coordinator.data, self._state_field))

    @property
    def available(self) -> bool:
        """Return whether the entity is available."""
        return super().available and (
            self._available_field is None
            or self._available_field in self.coordinator.data.received_fields
        )

    def _state_to_option(self, value: str | None) -> str | None:
        """Map the coordinator state value to a select option."""
        return value

    def _option_to_state(self, option: str) -> str:
        """Map a select option to the coordinator state value."""
        return option

    def _command_kwargs(self, state_value: Any) -> dict[str, Any]:
        """Keyword arguments of the device command that sets *state_value*."""
        return {self._command_arg_name: state_value}

    async def async_select_option(self, option: str) -> None:
        """Change the selected option."""
        if option not in self.options:
            _LOGGER.warning("%s '%s' not supported", self._log_label, option)
            return

        state_value = self._option_to_state(option)
        await self.coordinator.async_send_command(
            self.coordinator.build_device_command(
                self._command_name, **self._command_kwargs(state_value)
            )
        )
        _optimistically_update_state(
            self.coordinator,
            **{self._state_field: state_value},
        )
        self.async_write_ha_state()


class SuctionLevelSelectEntity(_StateBackedSelectEntity):
    """Select entity for adjusting suction level.

    Hidden until a fan speed value is reported from DPS 154 (novel) or DPS 102 (legacy).
    """

    _attr_has_entity_name = True
    _attr_name = "Suction Level"
    _attr_icon = "mdi:fan"
    _attr_entity_category = EntityCategory.CONFIG
    _command_name = "set_fan_speed"
    _command_arg_name = "fan_speed"
    _state_field = "fan_speed"
    _available_field = "fan_speed"
    _log_label = "Suction level"

    def __init__(self, coordinator: EufyCleanCoordinator) -> None:
        """Initialize suction level select."""
        super().__init__(coordinator, "suction_level")
        # scalar-protocol devices (DPS 118) and Tuya-transport protobuf robots
        # (DPS 159) expose BoostIQ as a separate switch, so their suction list is
        # the four levels without Boost_IQ. legacy (Tuya Cloud) devices use the
        # plain Tuya speed strings.
        if coordinator.api_type == "scalar" or coordinator.tuya_transport:
            self._attr_options = SCALAR_SUCTION_LEVELS
        elif coordinator.api_type == "legacy":
            self._attr_options = list(LEGACY_CLEAN_SPEEDS)
        else:
            self._attr_options = _SUCTION_LEVELS


class CleaningModeSelectEntity(_StateBackedSelectEntity):
    """Select entity for adjusting cleaning mode.

    Hidden until a cleaning mode value is reported from DPS 154.
    """

    supported_api_types = (API_TYPE_NOVEL,)

    _attr_has_entity_name = True
    _attr_name = "Cleaning Mode"
    _attr_icon = "mdi:spray-bottle"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = EUFY_CLEAN_CLEANING_MODES
    _command_name = "set_cleaning_mode"
    _command_arg_name = "clean_mode"
    _state_field = "cleaning_mode"
    _available_field = None
    _log_label = "Cleaning mode"

    def __init__(self, coordinator: EufyCleanCoordinator) -> None:
        """Initialize cleaning mode select."""
        super().__init__(coordinator, "cleaning_mode")


class CleaningPatternSelectEntity(_StateBackedSelectEntity):
    """Select entity for the cleaning path pattern (Arranged/Random).

    scalar-protocol only (DPS 154 int). Distinct from CleaningModeSelectEntity, which is
    the X-series Vacuum/Mop axis. Hidden until a pattern value is reported.
    """

    supported_api_types = (API_TYPE_SCALAR,)

    _attr_has_entity_name = True
    _attr_name = "Cleaning Pattern"
    _attr_icon = "mdi:vector-polyline"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = list(SCALAR_CLEAN_PATTERN_NAMES.values())
    _command_name = "set_cleaning_pattern"
    _command_arg_name = "pattern"
    _state_field = "cleaning_pattern"
    _available_field = "cleaning_pattern"
    _log_label = "Cleaning pattern"

    def __init__(self, coordinator: EufyCleanCoordinator) -> None:
        """Initialize cleaning pattern select."""
        super().__init__(coordinator, "cleaning_pattern")


class WaterLevelSelectEntity(_StateBackedSelectEntity):
    """Select entity for adjusting global mop water level.

    This entity and MopIntensitySelectEntity both control the device's
    water level — WaterLevelSelectEntity uses the raw device names
    (Low/Medium/High) while MopIntensitySelectEntity uses Matter-
    compatible aliases (Quiet/Automatic/Max).  Both are intentional:
    the Matter bridge discovers MopIntensitySelectEntity.
    """

    supported_api_types = (API_TYPE_NOVEL,)

    _attr_has_entity_name = True
    _attr_name = "Water Level"
    _attr_icon = "mdi:water"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = EUFY_CLEAN_WATER_LEVELS
    _command_name = "set_water_level"
    _command_arg_name = "water_level"
    _state_field = "mop_water_level"
    _available_field = None
    _log_label = "Water level"

    def __init__(self, coordinator: EufyCleanCoordinator) -> None:
        """Initialize water level select."""
        super().__init__(coordinator, "water_level")


class MopIntensitySelectEntity(_StateBackedSelectEntity):
    """Select entity for mop water level, modeled as Matter MopIntensity.

    In Matter, MopIntensity defines values like 'Quiet', 'Standard', 'Max'.
    Eufy water levels ('Low', 'Medium', 'High') are mapped to these names
    to align with standard Matter enums, even though 'Quiet' is not a
    typical word for water level. 'Automatic' maps to 'Medium' as a safe fallback.
    """

    supported_api_types = (API_TYPE_NOVEL,)

    _attr_has_entity_name = True
    _attr_name = "Mop Intensity"
    _attr_icon = "mdi:water"
    _attr_options = ["Quiet", "Automatic", "Max"]
    _attr_entity_category = EntityCategory.CONFIG
    _command_name = "set_water_level"
    _command_arg_name = "water_level"
    _state_field = "mop_water_level"
    _available_field = None
    _log_label = "Mop intensity"

    def __init__(self, coordinator: EufyCleanCoordinator) -> None:
        """Initialize mop intensity select."""
        super().__init__(coordinator, "mop_intensity")

    def _state_to_option(self, value: str | None) -> str | None:
        """Map the device water level to the Matter-facing intensity option."""
        if value is None:
            return None
        return _WATER_LEVEL_TO_MOP_INTENSITY.get(value)

    def _option_to_state(self, option: str) -> str:
        """Map the Matter-facing intensity option to the device water level."""
        return _MOP_INTENSITY_TO_WATER_LEVEL.get(option, option)


class CleaningIntensitySelectEntity(_StateBackedSelectEntity):
    """Select entity for adjusting global cleaning intensity."""

    supported_api_types = (API_TYPE_NOVEL,)

    _attr_has_entity_name = True
    _attr_name = "Cleaning Intensity"
    _attr_icon = "mdi:tune-vertical"
    _attr_options = EUFY_CLEAN_CLEANING_INTENSITIES
    _command_name = "set_cleaning_intensity"
    _command_arg_name = "cleaning_intensity"
    _state_field = "cleaning_intensity"
    _available_field = None
    _log_label = "Cleaning intensity"

    def __init__(self, coordinator: EufyCleanCoordinator) -> None:
        """Initialize cleaning intensity select."""
        super().__init__(coordinator, "cleaning_intensity")


class CleaningTimesSelectEntity(_StateBackedSelectEntity):
    """Whole-house passes (x1/x2) the robot stores, on Tuya-transport robots.

    The S1 Pro ignores AutoClean.clean_times of start_auto: its passes are a
    stored setting (CleanTimes in DPS 154) that the Eufy app changes too.
    """

    supported_api_types = (API_TYPE_NOVEL,)

    _attr_has_entity_name = True
    _attr_name = "Cleaning Times"
    _attr_icon = "mdi:repeat"
    _attr_options = [
        str(passes) for passes in range(AUTO_CLEAN_TIMES_MIN, AUTO_CLEAN_TIMES_MAX + 1)
    ]
    _command_name = "set_clean_times"
    _command_arg_name = "clean_times"
    _state_field = "clean_times"
    _available_field = "clean_times"
    _log_label = "Cleaning times"

    def __init__(self, coordinator: EufyCleanCoordinator) -> None:
        """Initialize cleaning times select."""
        super().__init__(coordinator, "clean_times")

    def _state_to_option(self, value: Any) -> str | None:
        """Map the stored pass count to its option."""
        return str(value)

    def _option_to_state(self, option: str) -> Any:
        """Map an option to the pass count."""
        return int(option)

    def _command_kwargs(self, state_value: Any) -> dict[str, Any]:
        """Send the room and spot passes back unchanged with the new count."""
        data = self.coordinator.data
        return {
            "clean_times": state_value,
            "select_rooms": data.clean_times_select_rooms,
            "spot_clean": data.clean_times_spot,
        }


class HeightDetectionSelectEntity(_StateBackedSelectEntity):
    """How readily the robot treats low furniture edges as obstacles (S1 Pro)."""

    supported_api_types = (API_TYPE_NOVEL,)

    _attr_has_entity_name = True
    _attr_name = "Height Detection"
    _attr_icon = "mdi:arrow-collapse-vertical"
    _attr_options = list(HEIGHT_DETECTION_MODES.values())
    _command_name = "set_height_detection"
    _command_arg_name = "mode"
    _state_field = "height_detection"
    _available_field = "height_detection"
    _log_label = "Height detection"

    def __init__(self, coordinator: EufyCleanCoordinator) -> None:
        """Initialize height detection select."""
        super().__init__(coordinator, "height_detection")


_VOICE_OPTIONS = [label for label, _ in VOICE_CATALOG.values()]
_VOICE_LABEL_TO_SET_ID = {label: set_id for set_id, (label, _) in VOICE_CATALOG.items()}


class VoiceSelectEntity(CoordinatorEntity[EufyCleanCoordinator], SelectEntity):
    """Select entity for voice/language pack selection (novel-protocol, DPS 162)."""

    supported_api_types = (API_TYPE_NOVEL,)

    _attr_has_entity_name = True
    _attr_name = "Voice"
    _attr_icon = "mdi:account-voice"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = _VOICE_OPTIONS

    def __init__(self, coordinator: EufyCleanCoordinator) -> None:
        """Initialize voice select."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.device_id}_voice"
        self._attr_device_info = coordinator.device_info

    @property
    def available(self) -> bool:
        return super().available and "voice" in self.coordinator.data.received_fields

    @property
    def current_option(self) -> str | None:
        """Return the label for the current voice pack."""
        entry = VOICE_CATALOG.get(self.coordinator.data.voice_set_id)
        return entry[0] if entry else None

    async def async_select_option(self, option: str) -> None:
        """Change the active voice pack."""
        set_id = _VOICE_LABEL_TO_SET_ID.get(option)
        if set_id is None:
            _LOGGER.warning("Unknown voice option '%s'", option)
            return

        command = self.coordinator.build_device_command("set_voice", set_id=set_id)
        if not command:
            return

        await self.coordinator.async_send_command(command)
        _optimistically_update_state(self.coordinator, voice_set_id=set_id)
        self.async_write_ha_state()
