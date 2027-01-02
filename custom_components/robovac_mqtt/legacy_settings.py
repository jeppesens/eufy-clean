"""Entities for plain settings and states of legacy (Tuya cloud) robots.

A robot gets an entity only for a data point its own Tuya schema lists, found by
code because the numbers differ between products.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.number import NumberEntity
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import SIGNAL_STRENGTH_DECIBELS_MILLIWATT, EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import API_TYPE_LEGACY
from .coordinator import EufyCleanCoordinator


class _LegacySettingEntity(CoordinatorEntity[EufyCleanCoordinator]):
    """One data point, shown and written as the robot reports it."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EufyCleanCoordinator,
        dps_id: str,
        id_suffix: str,
        name: str,
        icon: str,
    ) -> None:
        super().__init__(coordinator)
        self._dps_id = dps_id
        self._attr_unique_id = f"{coordinator.device_id}_{id_suffix}"
        self._attr_name = name
        self._attr_icon = icon
        self._attr_device_info = coordinator.device_info

    @property
    def _value(self) -> Any:
        return self.coordinator.data.raw_dps.get(self._dps_id)

    @property
    def available(self) -> bool:
        """Only once the robot has reported the data point."""
        return super().available and self._value is not None

    async def _write(self, value: Any) -> None:
        await self.coordinator.async_send_command({self._dps_id: value})
        data = self.coordinator.data
        self.coordinator.async_set_updated_data(
            replace(data, raw_dps={**data.raw_dps, self._dps_id: value})
        )


class LegacySwitch(_LegacySettingEntity, SwitchEntity):
    """A bool data point the robot accepts writes to."""

    _attr_entity_category = EntityCategory.CONFIG

    @property
    def is_on(self) -> bool:
        return self._value is True

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._write(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._write(False)


class LegacyNumber(_LegacySettingEntity, NumberEntity):
    """An integer data point with the limits of its schema."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_step = 1

    def __init__(self, coordinator: EufyCleanCoordinator, dps_id: str, *args: str) -> None:
        super().__init__(coordinator, dps_id, *args)
        schema = coordinator.tuya_schema[dps_id]
        self._attr_native_min_value = schema["min"]
        self._attr_native_max_value = schema["max"]

    @property
    def native_value(self) -> float | None:
        value = self._value
        return value if isinstance(value, (int, float)) else None

    async def async_set_native_value(self, value: float) -> None:
        await self._write(round(value))


class LegacySelect(_LegacySettingEntity, SelectEntity):
    """An enum data point with the values of its schema."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: EufyCleanCoordinator, dps_id: str, *args: str) -> None:
        super().__init__(coordinator, dps_id, *args)
        self._attr_options = list(coordinator.tuya_schema[dps_id]["range"])

    @property
    def current_option(self) -> str | None:
        return self._value if self._value in self.options else None

    async def async_select_option(self, option: str) -> None:
        await self._write(option)


class LegacyBinarySensor(_LegacySettingEntity, BinarySensorEntity):
    """A read-only bool data point."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def is_on(self) -> bool:
        return self._value is True


class LegacySignalSensor(_LegacySettingEntity, SensorEntity):
    """The robot's Wi-Fi signal."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT

    @property
    def native_value(self) -> float | None:
        value = self._value
        return value if isinstance(value, (int, float)) else None


# Schema code: (platform, entity class, unique id suffix, name, icon).
_SETTINGS: dict[str, tuple[str, type[_LegacySettingEntity], str, str, str]] = {
    "BoostIQ": ("switch", LegacySwitch, "boost_iq", "BoostIQ", "mdi:car-turbocharger"),
    "Loudness": ("number", LegacyNumber, "volume", "Voice Volume", "mdi:volume-high"),
    "MopWater": ("select", LegacySelect, "water_level", "Water Level", "mdi:water"),
    "CleanType": ("select", LegacySelect, "clean_type", "Clean Type", "mdi:broom"),
    "waterTankStatus": (
        "binary_sensor", LegacyBinarySensor, "water_tank", "Water Tank", "mdi:cup-water",
    ),
    "mopStatus": ("binary_sensor", LegacyBinarySensor, "mop_attached", "Mop", "mdi:water-check"),
    "rssi": ("sensor", LegacySignalSensor, "wifi_signal", "Wi-Fi Signal", "mdi:wifi"),
}


_SCHEMA_TYPES: dict[type[_LegacySettingEntity], str] = {
    LegacySwitch: "bool",
    LegacyBinarySensor: "bool",
    LegacyNumber: "value",
    LegacySignalSensor: "value",
    LegacySelect: "enum",
}


def _usable(cls: type[_LegacySettingEntity], desc: dict[str, Any]) -> bool:
    """Whether the schema gives this kind of entity what it needs."""
    if desc.get("type") != _SCHEMA_TYPES[cls]:
        return False
    if issubclass(cls, (LegacySwitch, LegacyNumber, LegacySelect)) and "w" not in (
        desc.get("mode") or ""
    ):
        return False
    if cls is LegacyNumber:
        low, high = desc.get("min"), desc.get("max")
        return isinstance(low, (int, float)) and isinstance(high, (int, float)) and low < high
    if cls is LegacySelect:
        return bool(desc.get("range"))
    return True


def legacy_setting_entities(coordinator: EufyCleanCoordinator, platform: str) -> list[Any]:
    """The setting entities of one platform for this robot."""
    if coordinator.api_type != API_TYPE_LEGACY:
        return []
    return [
        cls(coordinator, dps_id, suffix, name, icon)
        for dps_id, desc in coordinator.tuya_schema.items()
        if desc.get("code") in _SETTINGS
        for kind, cls, suffix, name, icon in (_SETTINGS[desc["code"]],)
        if kind == platform and _usable(cls, desc)
    ]


def unread_setting_ids(coordinators: Iterable[EufyCleanCoordinator]) -> set[str]:
    """Unique ids of the settings of robots whose schema could not be read.

    A failed schema request must not cost these entities their registry entries.
    """
    return {
        f"{coordinator.device_id}_{suffix}"
        for coordinator in coordinators
        if coordinator.api_type == API_TYPE_LEGACY and not coordinator.tuya_schema
        for _, _, suffix, _, _ in _SETTINGS.values()
    }
