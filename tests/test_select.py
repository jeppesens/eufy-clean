"""Unit tests for the Select entities."""

# pylint: disable=redefined-outer-name

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError

from custom_components.robovac_mqtt.const import VOICE_CATALOG
from custom_components.robovac_mqtt.coordinator import EufyCleanCoordinator
from custom_components.robovac_mqtt.models import VacuumState
from custom_components.robovac_mqtt.select import (
    CleaningIntensitySelectEntity,
    CleaningModeSelectEntity,
    DockSelectEntity,
    HeightDetectionSelectEntity,
    MapSelectEntity,
    MopIntensitySelectEntity,
    RoomSelectEntity,
    SceneSelectEntity,
    SuctionLevelSelectEntity,
    VoiceSelectEntity,
    WaterLevelSelectEntity,
    async_setup_entry,
)


@pytest.fixture
def mock_coordinator():
    """Mock the coordinator."""
    coordinator = MagicMock(spec=EufyCleanCoordinator)
    coordinator.data = VacuumState()
    coordinator.device_id = "test_device"
    coordinator.device_name = "Test Device"
    coordinator.device_model = "T2118"
    coordinator.api_type = "novel"
    coordinator.async_send_command = AsyncMock()
    coordinator.build_device_command = MagicMock(return_value={"cmd": "val"})
    coordinator.set_active_scene = MagicMock()
    coordinator.set_active_cleaning_targets = MagicMock()
    coordinator.last_update_success = True
    # Manual room overrides default empty — falls through to coordinator.data.rooms
    coordinator.room_name_overrides = {}
    return coordinator


def test_dock_select_entity(mock_coordinator):
    """Test DockSelectEntity."""
    # Setup initial state
    mock_coordinator.data.dock_auto_cfg = {
        "wash": {"wash_freq": {"mode": "ByPartition"}}
    }

    # Helper functions from select.py
    def _get_wash_freq(cfg):
        mode = cfg.get("wash", {}).get("wash_freq", {}).get("mode", "ByPartition")
        return "ByRoom" if mode == "ByPartition" else "ByTime"

    def _set_wash_freq(cfg, val):
        if "wash" not in cfg:
            cfg["wash"] = {}
        if "wash_freq" not in cfg["wash"]:
            cfg["wash"]["wash_freq"] = {}

        mode = "ByPartition" if val == "ByRoom" else "ByTime"
        cfg["wash"]["wash_freq"]["mode"] = mode

    entity = DockSelectEntity(
        mock_coordinator,
        "wash_frequency_mode",
        "Wash Frequency Mode",
        ["ByRoom", "ByTime"],
        _get_wash_freq,
        _set_wash_freq,
        "mdi:calendar-sync",
    )

    # Test properties
    assert entity.name == "Wash Frequency Mode"
    assert entity.unique_id == "test_device_wash_frequency_mode"
    assert entity.icon == "mdi:calendar-sync"
    assert entity.entity_category == EntityCategory.CONFIG
    assert entity.options == ["ByRoom", "ByTime"]
    assert entity.current_option == "ByRoom"


@pytest.mark.asyncio
async def test_dock_select_entity_async(mock_coordinator):
    """Test DockSelectEntity async methods."""
    # Setup
    mock_coordinator.data.dock_auto_cfg = {
        "wash": {"wash_freq": {"mode": "ByPartition"}}
    }

    model = {"val": "A"}

    def getter(cfg):
        return model["val"]

    def setter(cfg, val):
        model["val"] = val
        cfg["val"] = val

    entity = DockSelectEntity(
        mock_coordinator, "test_select", "Test Select", ["A", "B"], getter, setter
    )

    # Mock data
    mock_coordinator.data.dock_auto_cfg = {"val": "A"}

    # Mock hass for entity
    entity.hass = MagicMock()
    entity.async_write_ha_state = MagicMock()

    assert entity.current_option == "A"

    await entity.async_select_option("B")

    # Verify setter called (model updated)
    assert model["val"] == "B"

    # Verify command sent
    mock_coordinator.build_device_command.assert_called_with("set_auto_cfg", cfg={"val": "B"})
    mock_coordinator.async_send_command.assert_called_with({"cmd": "val"})


@pytest.mark.asyncio
async def test_scene_select_entity(mock_coordinator):
    """Test SceneSelectEntity."""
    mock_coordinator.data.scenes = [
        {"id": 1, "name": "Scene 1", "type": 1},
        {"id": 2, "name": "Scene 2", "type": 2},
    ]

    entity = SceneSelectEntity(mock_coordinator)
    entity.hass = MagicMock()
    entity.async_write_ha_state = MagicMock()

    assert entity.name == "Scene/Task"
    assert entity.options == ["None", "Scene 1 (ID: 1)", "Scene 2 (ID: 2)"]
    assert entity.current_option == "None"

    await entity.async_select_option("Scene 2 (ID: 2)")

    mock_coordinator.build_device_command.assert_called_with("scene_clean", scene_id=2)
    mock_coordinator.async_send_command.assert_called_with({"cmd": "val"})
    mock_coordinator.set_active_scene.assert_called_with(2, "Scene 2")


@pytest.mark.asyncio
async def test_room_select_entity(mock_coordinator):
    """Test RoomSelectEntity."""
    mock_coordinator.data.rooms = [
        {"id": 10, "name": "Kitchen"},
        {"id": 12, "name": "Living Room"},
    ]
    # The reported (cloud) map id differs from the resolved one, so the
    # assertion below fails if the select bypasses resolve_map_id().
    mock_coordinator.data.map_id = 2154
    mock_coordinator.resolve_map_id.return_value = 1

    entity = RoomSelectEntity(mock_coordinator)
    entity.hass = MagicMock()
    entity.async_write_ha_state = MagicMock()

    assert entity.name == "Clean Room"
    assert entity.options == ["None", "Kitchen (ID: 10)", "Living Room (ID: 12)"]
    assert entity.current_option == "None"

    await entity.async_select_option("Kitchen (ID: 10)")

    mock_coordinator.build_device_command.assert_called_with(
        "room_clean", room_ids=[10], map_id=1
    )
    mock_coordinator.async_send_command.assert_called_with({"cmd": "val"})
    mock_coordinator.set_active_cleaning_targets.assert_called_with(room_ids=[10])


@pytest.mark.asyncio
async def test_cleaning_mode_select_entity(mock_coordinator):
    """Test CleaningModeSelectEntity sends a command."""
    mock_coordinator.data.cleaning_mode = "Vacuum"

    entity = CleaningModeSelectEntity(mock_coordinator)
    entity.hass = MagicMock()
    entity.async_write_ha_state = MagicMock()

    await entity.async_select_option("Mop")

    mock_coordinator.build_device_command.assert_called_with(
        "set_cleaning_mode", clean_mode="Mop"
    )
    mock_coordinator.async_send_command.assert_called_with({"cmd": "val"})


@pytest.mark.asyncio
async def test_water_level_select_entity(mock_coordinator):
    """Test WaterLevelSelectEntity sends a command."""
    mock_coordinator.data.mop_water_level = "Medium"
    mock_coordinator.data.received_fields = {"mop_water_level"}

    entity = WaterLevelSelectEntity(mock_coordinator)
    entity.hass = MagicMock()
    entity.async_write_ha_state = MagicMock()

    await entity.async_select_option("High")

    mock_coordinator.build_device_command.assert_called_with(
        "set_water_level", water_level="High"
    )
    mock_coordinator.async_send_command.assert_called_with({"cmd": "val"})


@pytest.mark.asyncio
async def test_cleaning_intensity_select_entity(mock_coordinator):
    """Test CleaningIntensitySelectEntity sends a command."""
    mock_coordinator.data.cleaning_intensity = "Normal"
    mock_coordinator.data.received_fields = {"cleaning_intensity"}

    entity = CleaningIntensitySelectEntity(mock_coordinator)
    entity.hass = MagicMock()
    entity.async_write_ha_state = MagicMock()

    await entity.async_select_option("Quick")

    mock_coordinator.build_device_command.assert_called_with(
        "set_cleaning_intensity", cleaning_intensity="Quick"
    )
    mock_coordinator.async_send_command.assert_called_with({"cmd": "val"})


def test_mop_intensity_select_entity_entity_category(mock_coordinator):
    """Test MopIntensitySelectEntity has CONFIG entity category."""
    entity = MopIntensitySelectEntity(mock_coordinator)

    assert entity.entity_category == EntityCategory.CONFIG
    assert entity.name == "Mop Intensity"
    assert entity.options == ["Quiet", "Automatic", "Max"]


def test_mop_intensity_select_entity_mapping(mock_coordinator):
    """Test MopIntensitySelectEntity option to state mapping."""
    entity = MopIntensitySelectEntity(mock_coordinator)

    # Test option to state mapping
    assert entity._option_to_state("Quiet") == "Low"
    assert entity._option_to_state("Automatic") == "Medium"
    assert entity._option_to_state("Max") == "High"

    # Test state to option mapping
    assert entity._state_to_option("Low") == "Quiet"
    assert entity._state_to_option("Medium") == "Automatic"
    assert entity._state_to_option("High") == "Max"
    assert entity._state_to_option("Unknown") is None  # unmapped values return None


@pytest.mark.asyncio
async def test_mop_intensity_select_entity_async(mock_coordinator):
    """Test MopIntensitySelectEntity sends correct command."""
    mock_coordinator.data.mop_water_level = "Medium"
    mock_coordinator.data.received_fields = {"mop_water_level"}

    entity = MopIntensitySelectEntity(mock_coordinator)
    entity.hass = MagicMock()
    entity.async_write_ha_state = MagicMock()

    await entity.async_select_option("Max")

    # Should map "Max" to "High" for the device command
    mock_coordinator.build_device_command.assert_called_with(
        "set_water_level", water_level="High"
    )
    mock_coordinator.async_send_command.assert_called_with({"cmd": "val"})


@pytest.mark.asyncio
async def test_dock_select_deepcopy_no_mutation(mock_coordinator):
    """Test that async_select_option does not mutate coordinator.data.dock_auto_cfg."""
    original_cfg = {"wash": {"wash_freq": {"mode": "ByPartition"}}}
    mock_coordinator.data.dock_auto_cfg = original_cfg

    def getter(cfg):
        return (
            "ByRoom"
            if cfg.get("wash", {}).get("wash_freq", {}).get("mode") == "ByPartition"
            else "ByTime"
        )

    def setter(cfg, val):
        if "wash" not in cfg:
            cfg["wash"] = {}
        if "wash_freq" not in cfg["wash"]:
            cfg["wash"]["wash_freq"] = {}
        cfg["wash"]["wash_freq"]["mode"] = (
            "ByPartition" if val == "ByRoom" else "ByTime"
        )

    entity = DockSelectEntity(
        mock_coordinator,
        "wash_frequency_mode",
        "Wash Frequency Mode",
        ["ByRoom", "ByTime"],
        getter,
        setter,
    )
    entity.hass = MagicMock()
    entity.async_write_ha_state = MagicMock()

    await entity.async_select_option("ByTime")

    # Original config should be unchanged (deepcopy prevents mutation)
    assert original_cfg["wash"]["wash_freq"]["mode"] == "ByPartition"


def test_dock_select_unavailable_no_cfg(mock_coordinator):
    """Test dock select is unavailable when dock_auto_cfg is empty."""
    mock_coordinator.data.dock_auto_cfg = {}
    mock_coordinator.last_update_success = True

    entity = DockSelectEntity(
        mock_coordinator,
        "test_select",
        "Test Select",
        ["A", "B"],
        lambda cfg: "A",
        lambda cfg, val: None,
    )

    assert entity.available is False


def test_scene_select_current_option_with_id(mock_coordinator):
    """Test current_option includes ID even for duplicate scene names."""
    mock_coordinator.data.scenes = [
        {"id": 1, "name": "Clean"},
        {"id": 2, "name": "Clean"},
    ]
    mock_coordinator.data.current_scene_id = 2
    mock_coordinator.data.current_scene_name = "Clean"

    entity = SceneSelectEntity(mock_coordinator)
    assert entity.current_option == "Clean (ID: 2)"


# -- Select Entity Availability Tests --


def test_suction_level_unavailable_without_fan_speed(mock_coordinator):
    """SuctionLevelSelectEntity should be unavailable until fan_speed is tracked."""
    mock_coordinator.data.received_fields = set()
    mock_coordinator.last_updated = None

    entity = SuctionLevelSelectEntity(mock_coordinator)
    assert entity.available is False


def test_suction_level_available_with_fan_speed(mock_coordinator):
    """SuctionLevelSelectEntity should be available once fan_speed is tracked."""
    mock_coordinator.data.received_fields = {"fan_speed"}
    mock_coordinator.last_updated = None

    entity = SuctionLevelSelectEntity(mock_coordinator)
    assert entity.available is True


@pytest.mark.asyncio
async def test_legacy_coordinator_excludes_novel_only_selects():
    """Legacy (Tuya Cloud) devices must not get novel-only selects whose
    commands silently no-op — only the universal SuctionLevel select."""
    coordinator = MagicMock(spec=EufyCleanCoordinator)
    coordinator.device_id = "legacy_dev"
    coordinator.device_name = "Legacy Vac"
    coordinator.device_model = "T2210"
    coordinator.api_type = "legacy"
    coordinator.connection_type = "cloud"
    coordinator.receives_map = False
    coordinator.room_name_overrides = {}
    coordinator.data = VacuumState()
    coordinator.last_update_success = True

    hass = MagicMock()
    config_entry = MagicMock()
    config_entry.entry_id = "legacy_entry"
    hass.data = {"robovac_mqtt": {"legacy_entry": {"coordinators": [coordinator]}}}

    added_entities: list = []
    with patch("custom_components.robovac_mqtt.select.prune_orphan_entities"):
        await async_setup_entry(hass, config_entry, added_entities.extend)

    classes = {type(e).__name__ for e in added_entities}
    for novel_only in (
        "CleaningModeSelectEntity",
        "WaterLevelSelectEntity",
        "MopIntensitySelectEntity",
        "CleaningIntensitySelectEntity",
        "DockSelectEntity",
        "VoiceSelectEntity",
    ):
        assert novel_only not in classes, f"{novel_only} should be hidden on legacy"
    # The universal suction-level select stays (set_fan_speed works on legacy).
    assert "SuctionLevelSelectEntity" in classes


# ---------------------------------------------------------------------------
# MapSelectEntity — map switching + learn-as-seen discovery
# ---------------------------------------------------------------------------


def _active_map_entity(mock_coordinator, maps, active_id):
    """Build a MapSelectEntity with discovered maps + an active map id."""
    mock_coordinator.last_seen_maps = maps
    data = VacuumState()
    data.map_id = active_id
    mock_coordinator.data = data
    return MapSelectEntity(mock_coordinator)


def test_active_map_options_and_current(mock_coordinator):
    """Discovered maps become '<name> (ID: <id>)' options; current tracks map_id."""
    entity = _active_map_entity(mock_coordinator, {6: "My home", 7: "Testing map"}, 6)
    assert entity.options == ["My home (ID: 6)", "Testing map (ID: 7)"]
    assert entity.current_option == "My home (ID: 6)"


def test_active_map_unnamed_active_falls_back(mock_coordinator):
    """The active map, seen by id only, shows as 'Map (ID: <id>)'."""
    entity = _active_map_entity(mock_coordinator, {}, 6)
    assert entity.options == ["Map (ID: 6)"]
    assert entity.current_option == "Map (ID: 6)"


def test_active_map_empty_when_nothing_known(mock_coordinator):
    """No discovered maps and no active id -> no options, no current."""
    entity = _active_map_entity(mock_coordinator, {}, 0)
    assert entity.options == []
    assert entity.current_option is None


@pytest.mark.asyncio
async def test_active_map_select_sends_map_load(mock_coordinator):
    """Selecting a map resolves its id and sends map_load."""
    entity = _active_map_entity(mock_coordinator, {6: "My home"}, 7)
    mock_coordinator.build_device_command = MagicMock(return_value={"172": "x"})
    entity.async_write_ha_state = MagicMock()

    await entity.async_select_option("My home (ID: 6)")

    mock_coordinator.build_device_command.assert_called_once_with(
        "map_load", cloud_mapid=6
    )
    mock_coordinator.async_send_command.assert_awaited_once_with({"172": "x"})


@pytest.mark.asyncio
async def test_active_map_select_unknown_raises(mock_coordinator):
    """Selecting an option that maps to no known id raises."""
    entity = _active_map_entity(mock_coordinator, {6: "My home"}, 6)
    entity.async_write_ha_state = MagicMock()
    with pytest.raises(HomeAssistantError):
        await entity.async_select_option("Nope (ID: 99)")


@pytest.mark.asyncio
async def test_height_detection_select_sends_and_reflects_the_mode():
    coordinator = MagicMock()
    coordinator.device_id = "dev"
    coordinator.data = VacuumState(height_detection="Medium", received_fields={"height_detection"})
    coordinator.last_update_success = True
    coordinator.async_send_command = AsyncMock()
    coordinator.build_device_command = MagicMock(return_value={"176": "x"})
    entity = HeightDetectionSelectEntity(coordinator)
    entity.hass = MagicMock()
    entity.async_write_ha_state = MagicMock()

    assert entity.options == ["Safe", "Medium", "Free"]
    assert entity.current_option == "Medium"
    await entity.async_select_option("Free")
    coordinator.build_device_command.assert_called_once_with("set_height_detection", mode="Free")
    await entity.async_select_option("Turbo")  # unsupported: ignored
    assert coordinator.build_device_command.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("from_cloud", [True, False])
async def test_voice_select_prefers_the_cloud_catalog(mock_coordinator, from_cloud):
    """Cloud voice packs replace the static list; without them the static list is used."""
    if from_cloud:
        set_id, label = 501, "Español"
        pack = {"id": set_id, "name": label, "url": "https://example.com/es", "md5": "ab"}
        mock_coordinator.voice_catalog = {set_id: pack}
        labels = [label]
    else:
        set_id, label, pack = 1201, VOICE_CATALOG[1201][0], None
        mock_coordinator.voice_catalog = {}
        labels = [name for name, _ in VOICE_CATALOG.values()]
    mock_coordinator.data.voice_set_id = set_id
    entity = VoiceSelectEntity(mock_coordinator)
    entity.hass = MagicMock()
    entity.async_write_ha_state = MagicMock()

    assert entity.options == labels
    assert entity.current_option == label
    await entity.async_select_option(label)
    mock_coordinator.build_device_command.assert_called_once_with(
        "set_voice", set_id=set_id, voice_pack=pack
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "dock_cfg", "available"),
    [
        ("T2351", {}, False),
        ("T2351", {"collectdust_v2": {}}, True),  # other models: any dock config will do
        ("T2278", {"collectdust_v2": {}}, False),
        ("T2278", {"wash": {}, "dry": {}}, True),
    ],
)
async def test_wash_dry_selects_gated_on_t2278_only(
    mock_coordinator, model, dock_cfg, available
):
    """Wash/dry selects wait for their own dock config field on the T2278 only."""
    mock_coordinator.connection_type = "mqtt"
    mock_coordinator.device_model = model
    mock_coordinator.data.dock_auto_cfg = dock_cfg
    hass = MagicMock()
    hass.data = {"robovac_mqtt": {"entry": {"coordinators": [mock_coordinator]}}}
    added: list = []
    await async_setup_entry(hass, MagicMock(entry_id="entry"), added.extend)

    by_name = {e.name: e for e in added}
    for name in ("Wash Frequency Mode", "Dry Duration"):
        assert by_name[name].available is available
