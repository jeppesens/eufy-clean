from unittest.mock import MagicMock

import pytest
from homeassistant.core import HomeAssistant

from custom_components.robovac_mqtt.api.parser import update_state
from custom_components.robovac_mqtt.const import (
    ACCESSORY_MAX_LIFE,
    DOMAIN,
    DPS_MAP,
    MODEL_ACCESSORY_MAX_LIFE,
)
from custom_components.robovac_mqtt.models import AccessoryState, VacuumState
from custom_components.robovac_mqtt.sensor import async_setup_entry


async def test_accessory_sensors_setup(hass: HomeAssistant):
    """Test that accessory sensors are set up correctly."""
    entry = MagicMock()
    entry.entry_id = "test_entry"

    coordinator = MagicMock()
    coordinator.device_name = "RoboVac"
    coordinator.device_id = "test_device"
    coordinator.device_info = {}

    # Mock state with some usage
    acc_state = AccessoryState(
        main_brush_usage=100,  # Max 360
        side_brush_usage=50,  # Max 200
        filter_usage=0,  # Max 150
    )
    coordinator.data = VacuumState(accessories=acc_state)

    hass.data[DOMAIN] = {"test_entry": {"coordinators": [coordinator]}}

    added_entities = []

    def async_add_entities(entities):
        added_entities.extend(entities)

    await async_setup_entry(hass, entry, async_add_entities)

    # Find rolling brush sensor
    rb_sensor = next(
        e for e in added_entities if e._attr_name == "Rolling Brush Remaining"
    )
    max_main = ACCESSORY_MAX_LIFE["main_brush_usage"]
    assert rb_sensor.native_value == max_main - 100
    assert rb_sensor.extra_state_attributes["usage_hours"] == 100
    assert rb_sensor.extra_state_attributes["total_life_hours"] == max_main

    # Find side brush sensor
    sb_sensor = next(
        e for e in added_entities if e._attr_name == "Side Brush Remaining"
    )
    max_side = ACCESSORY_MAX_LIFE["side_brush_usage"]
    assert sb_sensor.native_value == max_side - 50

    # Verify negative handling (over usage)
    coordinator.data.accessories.main_brush_usage = 400
    assert rb_sensor.native_value == 0  # Should be 0, not -40 (max(0, ...))


@pytest.mark.parametrize(
    ("model", "usage", "expected"),
    [
        # Values reported by an L60 SES.
        (
            "T2277",
            AccessoryState(
                filter_usage=30,
                main_brush_usage=31,
                side_brush_usage=21,
                sensor_usage=138,
                dustbag_usage=171,
            ),
            {
                "Filter Remaining": (170, 200),
                "Rolling Brush Remaining": (329, 360),
                "Side Brush Remaining": (229, 250),
                "Dust Bag Remaining": (1269, 1440),
            },
        ),
        # Values reported by an Omni E35 (#186). Its table doesn't list the
        # scrape and dustbag counters, so they get no sensor.
        (
            "T210M",
            AccessoryState(
                filter_usage=27,
                main_brush_usage=27,
                side_brush_usage=27,
                sensor_usage=27,
                scrape_usage=1,
                mop_usage=19,
                dustbag_usage=1,
                dirty_waterfilter_usage=19,
            ),
            {
                "Filter Remaining": (333, 360),
                "Rolling Brush Remaining": (153, 180),
                "Side Brush Remaining": (153, 180),
                "Sensor Remaining": (93, 120),
                "Mopping Cloth Remaining": (41, 60),
                "Sewage Tank Filter Remaining": (161, 180),
            },
        ),
        # X10 Pro Omni: legacy counters can be exhausted after an app reset.
        (
            "T2351",
            AccessoryState(
                main_brush_usage=152,
                filter_usage=152,
                side_brush_usage=25,
                sensor_usage=61,
                scrape_usage=25,
                side_brush_maintenance_usage=6,
                sensor_maintenance_usage=2,
                swivel_wheel_maintenance_usage=25,
                filter_tray_maintenance_usage=3,
            ),
            {
                "Filter Remaining": (208, 360),
                "Rolling Brush Remaining": (28, 180),
                "Side Brush Remaining": (155, 180),
                "Sensor Remaining": (58, 60),
                "Cleaning Tray Remaining": (27, 30),
                "Brush Guard Remaining": (155, 180),
                "Mopping Cloth Remaining": (180, 180),
                "Side Brush Maintenance Remaining": (24, 30),
                "Swivel Wheel Maintenance Remaining": (35, 60),
            },
        ),
        # Omni S2 Pro (#230), with a different usage for each part.
        (
            "T210T",
            AccessoryState(
                filter_usage=1,
                main_brush_usage=2,
                side_brush_usage=3,
                mop_usage=4,
                sewage_tank_filter_usage=5,
                cleaner_usage=6,
                fragrance_usage=7,
                filter_maintenance_usage=8,
                main_brush_maintenance_usage=9,
                side_brush_maintenance_usage=10,
                sensor_maintenance_usage=11,
                filter_tray_maintenance_usage=12,
                dirty_water_reservoir_maintenance_usage=13,
            ),
            {
                "Filter Remaining": (359, 360),
                "Rolling Brush Remaining": (358, 360),
                "Side Brush Remaining": (177, 180),
                "Mopping Cloth Remaining": (176, 180),
                "Sewage Tank Filter Remaining": (355, 360),
                "Cleaner Remaining": (84, 90),
                "Fragrance Remaining": (53, 60),
                "Filter Maintenance Remaining": (172, 180),
                "Rolling Brush Maintenance Remaining": (51, 60),
                "Side Brush Maintenance Remaining": (50, 60),
                "Sensor Maintenance Remaining": (349, 360),
                "Filter Tray Maintenance Remaining": (18, 30),
                "Dirty Water Reservoir Maintenance Remaining": (17, 30),
            },
        ),
    ],
)
async def test_accessory_sensors_model_override(
    hass: HomeAssistant,
    model: str,
    usage: AccessoryState,
    expected: dict[str, tuple[int, int]],
):
    """A model with its own lifespan table gets exactly those accessories."""
    entry = MagicMock()
    entry.entry_id = "test_entry"

    coordinator = MagicMock()
    coordinator.device_name = "RoboVac"
    coordinator.device_id = "test_device"
    coordinator.device_info = {}
    coordinator.device_model = model
    coordinator.api_type = "novel"
    coordinator.data = VacuumState(accessories=usage)

    # A second, default-table vacuum set up after it must not leak its
    # lifespans into the first one's sensors.
    other = MagicMock()
    other.device_name = "Other"
    other.device_id = "other_device"
    other.device_info = {}
    other.device_model = "T2262"
    other.api_type = "novel"
    other.data = VacuumState(accessories=AccessoryState())

    hass.data[DOMAIN] = {"test_entry": {"coordinators": [coordinator, other]}}

    added_entities: list = []
    await async_setup_entry(hass, entry, added_entities.extend)

    remaining = {
        e._attr_name: e
        for e in added_entities
        if e.coordinator is coordinator and e._attr_name.endswith("Remaining")
    }
    # (remaining, total) hours, as the app shows them for the same device.
    assert {
        name: (e.native_value, e.extra_state_attributes["total_life_hours"])
        for name, e in remaining.items()
    } == expected

    if model == "T2351":
        # A partial DPS report is different from a reset (explicit zero).
        sensor = remaining["Sensor Remaining"]
        tray = remaining["Cleaning Tray Remaining"]
        assert sensor.unique_id == "test_device_sensor_remaining"
        assert tray.unique_id == "test_device_scrape_remaining"
        assert sensor.extra_state_attributes["usage_hours"] == 2
        assert tray.extra_state_attributes["usage_hours"] == 3
        guard = remaining["Brush Guard Remaining"]
        assert guard.unique_id == "test_device_brush_guard_remaining"
        assert guard.extra_state_attributes["usage_hours"] == 25
        coordinator.data.accessories.scrape_usage = 0
        assert guard.native_value == 180
        assert tray.native_value == 27
        coordinator.data = VacuumState(
            accessories=AccessoryState(sensor_usage=61, scrape_usage=25)
        )
        for timer in (sensor, tray, remaining["Swivel Wheel Maintenance Remaining"]):
            assert timer.native_value is None
            assert not timer.extra_state_attributes
        coordinator.data.accessories.sensor_maintenance_usage = 0
        coordinator.data.accessories.filter_tray_maintenance_usage = 0
        assert sensor.native_value == 60
        assert tray.native_value == 30
        assert guard.native_value == 155


async def test_accessory_sensors_default_table_has_no_per_model_parts(
    hass: HomeAssistant,
):
    """Models without an override keep the default accessories.

    The dust bag and sewage tank filter only exist in per-model tables.
    """
    entry = MagicMock()
    entry.entry_id = "test_entry"

    coordinator = MagicMock()
    coordinator.device_name = "RoboVac"
    coordinator.device_id = "test_device"
    coordinator.device_info = {}
    coordinator.device_model = "T2262"
    coordinator.api_type = "novel"
    coordinator.data = VacuumState(accessories=AccessoryState())

    hass.data[DOMAIN] = {"test_entry": {"coordinators": [coordinator]}}

    added_entities: list = []
    await async_setup_entry(hass, entry, added_entities.extend)

    names = {e._attr_name for e in added_entities}
    assert {n for n in names if n.endswith("Remaining")} == {
        "Filter Remaining",
        "Rolling Brush Remaining",
        "Side Brush Remaining",
        "Sensor Remaining",
        "Cleaning Tray Remaining",
        "Mopping Cloth Remaining",
    }


def test_x10_accessory_snapshot():
    """Compare a T2351 DPS 168 report with the paired Accessory Services screen."""
    # Captured on an X10 Pro Omni with the device timestamp removed.
    value = (
        "cwpxCgIIGRIDCJgBGgMImAEiAggZKgAyADoDCLoQWgBiAGoAegCKAQCaAQMImAHC"
        "AkIKBBAlGBQSBggZEBEYFBoGCBkQERgUIgIQCDIGCCEQEhg1OgYIGRARGBRCAhAB"
        "SgIQAVICEAFaAhABYgIQAWoCEAE="
    )
    state, _ = update_state(
        VacuumState(accessories=AccessoryState(sensor_maintenance_usage=59)),
        {DPS_MAP["ACCESSORIES_STATUS"]: value},
    )
    assert state.accessories.sensor_maintenance_usage == 0
    assert state.accessories.filter_tray_maintenance_usage == 0
    assert state.accessories.scrape_usage == 25
    life = MODEL_ACCESSORY_MAX_LIFE["T2351"]
    for field, remaining in {
        "main_brush_usage": 28,
        "filter_usage": 208,
        "side_brush_maintenance_usage": 5,
        "swivel_wheel_maintenance_usage": 35,
        "mop_usage": 180,
    }.items():
        assert life[field] - getattr(state.accessories, field) == remaining


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            "TApKCgIIEhICCBIaAggSIgIIEioCCBIyAggPOgMI/wtqAggPmgECCBLCAiEKAggSEgIIEhoCCBIiAggSMgMI/ws6AggSQgIID2ICCA8=",
            {
                "Filter Remaining": 342,
                "Rolling Brush Remaining": 162,
                "Side Brush Remaining": 162,
                "Brush Guard Remaining": 162,
                "Mopping Cloth Remaining": 165,
                "Filter Maintenance Remaining": 0,
                "Rolling Brush Maintenance Remaining": 12,
                "Side Brush Maintenance Remaining": 12,
                "Cleaning Tray Remaining": 15,
                "Sensor Remaining": 42,
                "Swivel Wheel Maintenance Remaining": 42,
            },
        ),
        # Filter, sensors and tray cleaned at different times.
        (
            "TApKCgIIKxICCCsaAggrIgIIKyoCCCsyAggrOgMImA9qAggemgECCB/CAiEKAggJEgIIHxoCCB8iAggfMgMImA86AggfQgIIAmICCB4=",
            {
                "Filter Remaining": 317,
                "Rolling Brush Remaining": 137,
                "Side Brush Remaining": 137,
                "Brush Guard Remaining": 137,
                "Mopping Cloth Remaining": 137,
                "Filter Maintenance Remaining": 6,
                "Rolling Brush Maintenance Remaining": 0,
                "Side Brush Maintenance Remaining": 0,
                "Cleaning Tray Remaining": 28,
                "Sensor Remaining": 29,
                "Swivel Wheel Maintenance Remaining": 29,
            },
        ),
    ],
)
async def test_c20_accessory_snapshots(
    hass: HomeAssistant, value: str, expected: dict[str, int]
):
    """Two T2280 DPS 168 reports match the app's Maintain and Replace tabs.

    Captured on two Omni C20s with the device timestamp removed.
    """
    entry = MagicMock()
    entry.entry_id = "test_entry"

    coordinator = MagicMock()
    coordinator.device_name = "RoboVac"
    coordinator.device_id = "test_device"
    coordinator.device_info = {}
    coordinator.device_model = "T2280"
    coordinator.api_type = "novel"
    coordinator.data, _ = update_state(
        VacuumState(), {DPS_MAP["ACCESSORIES_STATUS"]: value}
    )

    hass.data[DOMAIN] = {"test_entry": {"coordinators": [coordinator]}}

    added_entities: list = []
    await async_setup_entry(hass, entry, added_entities.extend)

    assert {
        e._attr_name: e.native_value
        for e in added_entities
        if e._attr_name.endswith("Remaining")
    } == expected


def test_s1_pro_lifespans_come_from_the_model_table():
    """S1 Pro lifespans come from the Eufy app's accessory table; no tray."""
    s1 = MODEL_ACCESSORY_MAX_LIFE["T2080A"]
    assert s1["filter_usage"] == 60 and s1["sensor_usage"] == 360
    assert "scrape_usage" not in s1  # no cleaning tray on the S1 Pro
    assert "T2080" not in MODEL_ACCESSORY_MAX_LIFE  # plain S1 is a different robot
