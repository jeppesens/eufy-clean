from __future__ import annotations

import copy
import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from homeassistant.components.number import NumberEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import EufyCleanCoordinator
from .entity import API_TYPE_NOVEL, dock_feature_key, filter_supported_entities

_LOGGER = logging.getLogger(__name__)


PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Setup number entities."""
    data = hass.data[DOMAIN][config_entry.entry_id]
    coordinators: list[EufyCleanCoordinator] = data["coordinators"]

    entities = []

    for coordinator in coordinators:
        _LOGGER.debug("Adding number entities for %s", coordinator.device_name)

        # Dock number entities require protobuf DPS (novel/scalar); legacy
        # (Tuya Cloud plain-value) devices have no station support.
        if coordinator.api_type == "legacy":
            continue

        entities.extend(
            filter_supported_entities(
                coordinator,
                [
                    DockNumberEntity(
                        coordinator,
                        "wash_frequency_value",
                        "Wash Frequency Value (Time)",
                        15,
                        25,
                        1,  # step
                        lambda cfg: cfg.get("wash", {})
                        .get("wash_freq", {})
                        .get("time_or_area", {})
                        .get("value", 15),
                        _set_wash_freq_value,
                        icon="mdi:clock-time-four-outline",
                        requires_key=dock_feature_key(coordinator, "wash"),
                    ),
                    VolumeNumberEntity(coordinator),
                ],
            )
        )

    async_add_entities(entities)


def _set_wash_freq_value(cfg: dict[str, Any], val: float) -> None:
    """Helper to set wash freq value."""
    # Ensure structure exists
    if "wash" not in cfg:
        cfg["wash"] = {}
    if "wash_freq" not in cfg["wash"]:
        cfg["wash"]["wash_freq"] = {}
    if "time_or_area" not in cfg["wash"]["wash_freq"]:
        cfg["wash"]["wash_freq"]["time_or_area"] = {}

    cfg["wash"]["wash_freq"]["time_or_area"]["value"] = int(val)


class DockNumberEntity(CoordinatorEntity[EufyCleanCoordinator], NumberEntity):
    """Number entity for Dock settings.

    Station/mop features; scalar (Tuya) vacuum-only devices like the G50 have
    no station.
    """

    supported_api_types = (API_TYPE_NOVEL,)

    def __init__(
        self,
        coordinator: EufyCleanCoordinator,
        id_suffix: str,
        name: str,
        min_val: float,
        max_val: float,
        step_val: float,
        getter: Callable[[dict[str, Any]], float],
        setter: Callable[[dict[str, Any], float], None],
        icon: str | None = None,
        requires_key: str | None = None,
    ) -> None:
        """Initialize the dock number entity."""
        super().__init__(coordinator)
        self._id_suffix = id_suffix
        self._requires_key = requires_key
        self._attr_unique_id = f"{coordinator.device_id}_{id_suffix}"
        self._attr_has_entity_name = True
        self._attr_name = name
        self._attr_native_min_value = min_val
        self._attr_native_max_value = max_val
        self._attr_native_step = step_val
        self._getter = getter
        self._setter = setter
        if icon:
            self._attr_icon = icon

        self._attr_device_info = coordinator.device_info
        self._attr_entity_category = EntityCategory.CONFIG

    @property
    def available(self) -> bool:
        """Return whether the entity is available."""
        cfg = self.coordinator.data.dock_auto_cfg
        if not cfg:
            return False
        if self._requires_key and self._requires_key not in cfg:
            return False
        return super().available

    @property
    def native_value(self) -> float | None:
        """Return the value."""
        cfg = self.coordinator.data.dock_auto_cfg
        if not cfg:
            return None
        try:
            return self._getter(cfg)
        except Exception as e:
            _LOGGER.debug("Error getting number value for %s: %s", self.name, e)
            return None

    async def async_set_native_value(self, value: float) -> None:
        """Set the value."""
        if not self.coordinator.data.dock_auto_cfg:
            raise HomeAssistantError("Dock configuration not yet received from device")
        cfg = copy.deepcopy(self.coordinator.data.dock_auto_cfg)
        self._setter(cfg, value)

        command = self.coordinator.build_device_command("set_auto_cfg", cfg=cfg)
        await self.coordinator.async_send_command(command)


class VolumeNumberEntity(CoordinatorEntity[EufyCleanCoordinator], NumberEntity):
    """Voice volume control (novel: DPS 161 0-100; scalar: DPS 111 0-10 *10)."""

    _attr_has_entity_name = True
    _attr_name = "Voice Volume"
    _attr_icon = "mdi:volume-high"
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 10
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: EufyCleanCoordinator) -> None:
        """Initialize the volume number entity."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.device_id}_volume"
        self._attr_device_info = coordinator.device_info

    @property
    def available(self) -> bool:
        return super().available and "volume" in self.coordinator.data.received_fields

    @property
    def native_value(self) -> float | None:
        """Return the current volume percentage."""
        return self.coordinator.data.volume

    async def async_set_native_value(self, value: float) -> None:
        """Set the volume (percentage, rounded to nearest 10%)."""
        pct = max(0, min(100, round(value / 10) * 10))
        command = self.coordinator.build_device_command("set_volume", volume=pct)
        await self.coordinator.async_send_command(command)
        self.coordinator.async_set_updated_data(
            replace(self.coordinator.data, volume=pct)
        )
