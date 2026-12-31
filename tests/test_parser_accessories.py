import base64
from dataclasses import replace

import pytest

from custom_components.robovac_mqtt.api.parser import update_state
from custom_components.robovac_mqtt.const import DPS_MAP
from custom_components.robovac_mqtt.models import AccessoryState, VacuumState
from custom_components.robovac_mqtt.proto.cloud.consumable_pb2 import (
    ConsumableResponse,
    ConsumableRuntime,
)
from custom_components.robovac_mqtt.utils import encode_message


def test_parse_accessories_status():
    """Test parsing of ACCESSORIES_STATUS (DPS 168)."""
    # Create sample ConsumableResponse with usage data
    response = ConsumableResponse(
        runtime=ConsumableRuntime(
            filter_mesh=ConsumableRuntime.Duration(duration=10),
            rolling_brush=ConsumableRuntime.Duration(duration=20),
            side_brush=ConsumableRuntime.Duration(duration=30),
            sensor=ConsumableRuntime.Duration(duration=40),
            scrape=ConsumableRuntime.Duration(duration=50),
            mop=ConsumableRuntime.Duration(duration=60),
            dustbag=ConsumableRuntime.Duration(duration=70),
            dirty_watertank=ConsumableRuntime.Duration(duration=80),
            dirty_waterfilter=ConsumableRuntime.Duration(duration=90),
            sewage_tank_filter=ConsumableRuntime.Duration(duration=100),
            cleaner=ConsumableRuntime.Duration(duration=110),
            fragrance=ConsumableRuntime.Duration(duration=120),
            maintenance=ConsumableRuntime.Maintenance(
                filter_mesh=ConsumableRuntime.Duration(duration=1),
                rolling_brush=ConsumableRuntime.Duration(duration=2),
                side_brush=ConsumableRuntime.Duration(duration=3),
                sensor=ConsumableRuntime.Duration(duration=4),
                filter_tray=ConsumableRuntime.Duration(duration=5),
                dirty_water_reservoir=ConsumableRuntime.Duration(duration=6),
            ),
        )
    )

    encoded_value = encode_message(response)
    dps = {DPS_MAP["ACCESSORIES_STATUS"]: encoded_value}

    state = VacuumState()
    new_state, _ = update_state(state, dps)

    acc = new_state.accessories
    assert acc.filter_usage == 10
    assert acc.main_brush_usage == 20
    assert acc.side_brush_usage == 30
    assert acc.sensor_usage == 40
    assert acc.scrape_usage == 50
    assert acc.mop_usage == 60
    assert acc.dustbag_usage == 70
    assert acc.dirty_watertank_usage == 80
    assert acc.dirty_waterfilter_usage == 90
    assert acc.sewage_tank_filter_usage == 100
    assert acc.cleaner_usage == 110
    assert acc.fragrance_usage == 120
    assert acc.filter_maintenance_usage == 1
    assert acc.main_brush_maintenance_usage == 2
    assert acc.side_brush_maintenance_usage == 3
    assert acc.sensor_maintenance_usage == 4
    assert acc.filter_tray_maintenance_usage == 5
    assert acc.dirty_water_reservoir_maintenance_usage == 6


def test_parse_accessories_maintenance_reset():
    """Test that a Maintenance reset clears only its own counter."""
    # Sent by a T210T on resetting the side brush's Maintenance countdown (#230).
    value = (
        "zQEKygEKBggfEBAYFRIGCB8QEBgVGgYIHxAQGBUiACoGCB8QEBgVMgYIExA5GAE6BBAlGAZa"
        "BggTEDkYAWIGCBMQORgBagYIExA5GAF6AIoBAJIBBggGEBEYLZoBBggfEBAYFaAB2MDWncq+"
        "uPgYqgEGCBMQORgBsgEAugEAwgJOCgYIHxAQGBUSABoGCB8QEBgVIgYIHxAQGBUyBBAlGAY6"
        "BggfEBAYFUIASgYIExA5GAFSBggTEDkYAVoAYgYIExA5GAFqBggTEDkYAXIA"
    )
    state = VacuumState(accessories=AccessoryState(side_brush_maintenance_usage=31))

    new_state, _ = update_state(state, {DPS_MAP["ACCESSORIES_STATUS"]: value})

    acc = new_state.accessories
    assert acc.side_brush_maintenance_usage == 0
    assert acc.side_brush_usage == 31
    assert acc.main_brush_maintenance_usage == 31


def test_parse_accessories_partial():
    """Test parsing of partial accessories data."""
    response = ConsumableResponse(
        runtime=ConsumableRuntime(
            side_brush=ConsumableRuntime.Duration(duration=100),
        )
    )

    encoded_value = encode_message(response)
    dps = {DPS_MAP["ACCESSORIES_STATUS"]: encoded_value}

    # Start with existing values
    initial_acc = AccessoryState(main_brush_usage=55)
    state = VacuumState(accessories=initial_acc)

    new_state, _ = update_state(state, dps)

    acc = new_state.accessories
    assert acc.side_brush_usage == 100
    assert acc.main_brush_usage == 55  # Should be preserved
    assert acc.filter_usage == 0  # Default


@pytest.mark.parametrize(
    ("wire_tag", "counter"),
    [
        (0x12, "side_brush_maintenance_usage"),
        (0x22, "sensor_maintenance_usage"),
        (0x3A, "swivel_wheel_maintenance_usage"),
        (0x42, "filter_tray_maintenance_usage"),
    ],
)
def test_x10_independent_maintenance_resets(wire_tag, counter):
    """X10 app resets send an empty duration at field 40.2, 40.4, 40.7 or 40.8."""
    before = AccessoryState(
        sensor_usage=61,
        scrape_usage=25,
        side_brush_maintenance_usage=25,
        sensor_maintenance_usage=3,
        swivel_wheel_maintenance_usage=25,
        filter_tray_maintenance_usage=1,
    )
    # Use the observed field numbers independently of the generated bindings.
    payload = base64.b64encode(bytes([7, 10, 5, 194, 2, 2, wire_tag, 0])).decode()
    state, _ = update_state(
        VacuumState(accessories=before), {DPS_MAP["ACCESSORIES_STATUS"]: payload}
    )
    assert state.accessories == replace(before, **{counter: 0})
