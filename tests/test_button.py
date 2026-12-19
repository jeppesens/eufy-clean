"""Unit tests for RoboVacButton entities."""

# pylint: disable=redefined-outer-name

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.robovac_mqtt.button import RoboVacButton, async_setup_entry
from custom_components.robovac_mqtt.models import VacuumState
from custom_components.robovac_mqtt.proto.cloud.consumable_pb2 import (
    ConsumableRequest,
)


@pytest.fixture
def mock_coordinator():
    """Mock the coordinator."""
    coordinator = MagicMock()
    coordinator.device_id = "test_id"
    coordinator.device_name = "Test Vac"
    coordinator.device_model = "T2118"
    coordinator.api_type = "novel"
    coordinator.data = VacuumState()
    coordinator.async_send_command = AsyncMock()
    coordinator.build_device_command = MagicMock(return_value={"cmd": "val"})
    return coordinator


@pytest.mark.asyncio
async def test_button_press(mock_coordinator):
    """Test button press sends correct command."""
    entity = RoboVacButton(
        mock_coordinator,
        "Empty Dust Bin",
        "_empty_dust_bin",
        "collect_dust",
        "mdi:delete",
    )
    entity.hass = MagicMock()

    assert entity.name == "Empty Dust Bin"
    assert entity.unique_id == "test_id_empty_dust_bin"
    assert entity.icon == "mdi:delete"

    await entity.async_press()

    mock_coordinator.build_device_command.assert_called_with("collect_dust")
    mock_coordinator.async_send_command.assert_called_with({"cmd": "val"})


@pytest.mark.asyncio
async def test_button_reset_accessory(mock_coordinator):
    """Test button with kwargs (reset accessory)."""
    entity = RoboVacButton(
        mock_coordinator,
        "Reset Filter",
        "_reset_filter",
        "reset_accessory",
        "mdi:air-filter",
        reset_type=ConsumableRequest.FILTER_MESH,
    )

    await entity.async_press()

    mock_coordinator.build_device_command.assert_called_with(
        "reset_accessory", reset_type=ConsumableRequest.FILTER_MESH
    )
    mock_coordinator.async_send_command.assert_called_with({"cmd": "val"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "dock_cfg", "available"),
    [
        ("T2351", {}, True),  # other models: not gated on the dock config
        ("T2278", {}, False),
        ("T2278", {"wash": {}, "dry": {}}, True),
    ],
)
async def test_wash_dry_buttons_gated_on_t2278_only(
    mock_coordinator, model, dock_cfg, available
):
    """Wash/dry buttons wait for the dock's auto config on the T2278 only."""
    mock_coordinator.device_model = model
    mock_coordinator.last_update_success = True
    mock_coordinator.data.dock_auto_cfg = dock_cfg
    hass = MagicMock()
    hass.data = {"robovac_mqtt": {"entry": {"coordinators": [mock_coordinator]}}}
    added: list = []
    await async_setup_entry(hass, MagicMock(entry_id="entry"), added.extend)

    by_name = {e.name: e for e in added}
    for name in ("Dry Mop", "Wash Mop", "Stop Dry Mop"):
        assert by_name[name].available is available
