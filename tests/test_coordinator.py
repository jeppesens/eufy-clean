"""Unit tests for the EufyCleanCoordinator."""

import io
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed
from PIL import Image

from custom_components.robovac_mqtt.api.map_render import render_map
from custom_components.robovac_mqtt.api.map_stream import MapData
from custom_components.robovac_mqtt.api.tuya_cloud import TuyaCloudError
from custom_components.robovac_mqtt.api.tuya_map import TuyaCloudMapSnapshot
from custom_components.robovac_mqtt.const import DPS_MAP, WORK_STATE_REMOTE_CTRL
from custom_components.robovac_mqtt.coordinator import EufyCleanCoordinator
from custom_components.robovac_mqtt.models import VacuumState
from custom_components.robovac_mqtt.proto.cloud import common_pb2, stream_pb2
from custom_components.robovac_mqtt.proto.cloud.control_pb2 import ModeCtrlRequest
from custom_components.robovac_mqtt.utils import decode, encode_varint

# pylint: disable=redefined-outer-name


@pytest.fixture
def mock_hass():
    """Mock the Home Assistant object."""
    return MagicMock()


@pytest.fixture
def mock_login():
    """Mock the EufyLogin object."""
    login = MagicMock()
    login.openudid = "test_udid"
    login.checkLogin = AsyncMock()
    return login


def test_coordinator_init(mock_hass, mock_login):
    """Test coordinator initialization."""
    device_info = {
        "deviceId": "test_id",
        "deviceModel": "T2118",
        "deviceName": "Test Vac",
        "dps": {"152": "test_dps"},  # Some initial DPS
    }

    with patch(
        "custom_components.robovac_mqtt.coordinator.update_state"
    ) as mock_update:
        mock_update.return_value = (VacuumState(battery_level=100), {})

        coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)

        assert coordinator.device_id == "test_id"
        assert coordinator.device_name == "Test Vac"
        # Verify initial DPS processing
        mock_update.assert_called_once()
        assert coordinator.data.battery_level == 100


def _coordinator_with_map(mock_hass, mock_login, map_data):
    """Build a coordinator and pin its decoded map data (skips MQTT)."""
    device_info = {
        "deviceId": "test_id",
        "deviceModel": "T2118",
        "deviceName": "Test Vac",
        "dps": {},
    }
    with patch(
        "custom_components.robovac_mqtt.coordinator.update_state"
    ) as mock_update:
        mock_update.return_value = (VacuumState(), {})
        coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)
    coordinator._map_data = map_data  # pylint: disable=protected-access
    return coordinator


def test_normalized_rects_to_quads_cm_no_map(mock_hass, mock_login):
    """With no map decoded yet, the helper returns [] so callers no-op."""
    coordinator = _coordinator_with_map(mock_hass, mock_login, None)
    assert not coordinator.normalized_rects_to_quads_cm([(0.0, 0.0, 1.0, 1.0)])


def test_normalized_rects_to_quads_cm_orientation(mock_hass, mock_login):
    """A normalized rect maps to a world-cm rectangle with the Y-flip baked in."""
    md = MapData(
        raw_pixels=b"",
        width=400,
        height=300,
        origin_x=-1500,
        origin_y=-1000,
        resolution=5,
    )
    coordinator = _coordinator_with_map(mock_hass, mock_login, md)

    quads = coordinator.normalized_rects_to_quads_cm([(0.0, 0.0, 1.0, 1.0)])
    assert len(quads) == 1
    tl, tr, br, bl = quads[0]

    # Axis-aligned rectangle.
    assert tl[0] == bl[0] and tr[0] == br[0]
    assert tl[1] == tr[1] and bl[1] == br[1]
    # X grows left->right across the image.
    assert tl[0] < tr[0]
    # World Y DECREASES top->bottom of the image (render Y-flip).
    assert tl[1] > bl[1]
    # Exact spot-check of the unambiguous top-left corner
    # (nx=0 -> origin_x; ny=0 -> origin_y + (height-1)*res).
    assert tl == (-1500, -1000 + (300 - 1) * 5)


def test_normalized_rects_to_quads_cm_skips_malformed(mock_hass, mock_login):
    """A rect that isn't four numbers is skipped; valid ones still convert."""
    md = MapData(
        raw_pixels=b"", width=100, height=100, origin_x=0, origin_y=0, resolution=10
    )
    coordinator = _coordinator_with_map(mock_hass, mock_login, md)

    quads = coordinator.normalized_rects_to_quads_cm(
        [(0.0, 0.0, 0.5), (0.0, 0.0, 0.5, 0.5)]  # first has only 3 values
    )
    assert len(quads) == 1


@pytest.mark.asyncio
async def test_coordinator_initialize_success(mock_hass, mock_login):
    """Test successful initialization of the coordinator."""
    device_info = {
        "deviceId": "test_id",
        "deviceModel": "T2118",
        "deviceName": "Test Vac",
    }

    mock_login.mqtt_credentials = {
        "user_id": "uid",
        "app_name": "app",
        "thing_name": "thing",
        "certificate_pem": "cert",
        "private_key": "key",
        "endpoint_addr": "endpoint",
    }

    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)

    with patch(
        "custom_components.robovac_mqtt.coordinator.EufyCleanClient"
    ) as mock_client_cls:
        mock_client = mock_client_cls.return_value
        mock_client.connect = AsyncMock()

        await coordinator.initialize()

        mock_login.checkLogin.assert_not_called()  # Creds existed
        mock_client_cls.assert_called_once()
        mock_client.connect.assert_called_once()
        assert coordinator.client == mock_client


@pytest.mark.asyncio
async def test_coordinator_initialize_failed_creds(mock_hass, mock_login):
    """Test initialization failure when no credentials."""
    device_info = {
        "deviceId": "test_id",
        "deviceModel": "T2118",
        "deviceName": "Test Vac",
    }
    mock_login.mqtt_credentials = None

    # Even after checkLogin, still None
    async def side_effect_check():
        mock_login.mqtt_credentials = None

    mock_login.checkLogin.side_effect = side_effect_check

    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)

    with pytest.raises(UpdateFailed):
        await coordinator.initialize()

    mock_login.checkLogin.assert_called_once()


def test_handle_mqtt_message(mock_hass, mock_login):
    """Test handling of MQTT messages."""
    device_info = {
        "deviceId": "test_id",
        "deviceModel": "T2118",
        "deviceName": "Test Vac",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)
    coordinator.async_set_updated_data = MagicMock()

    # Create dummy payload: {"payload": {"data": {"dps_key": "dps_val"}}}
    payload_str = '{"payload": {"data": {"101": "val"}}}'
    payload_bytes = payload_str.encode()

    with patch(
        "custom_components.robovac_mqtt.coordinator.update_state"
    ) as mock_update:
        new_state = VacuumState(battery_level=50)
        mock_update.return_value = (new_state, {})

        coordinator._handle_mqtt_message(payload_bytes)

        mock_update.assert_called()
        coordinator.async_set_updated_data.assert_called_with(new_state)


def test_remember_map_id_seeds_and_dedupes(mock_hass, mock_login):
    """A visited map id is recorded once and persisted; re-seeing it or a
    non-positive/missing id is a no-op (cheap to call on every state)."""
    device_info = {
        "deviceId": "test_id",
        "deviceModel": "T2118",
        "deviceName": "Test Vac",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)
    coordinator.async_save_maps = MagicMock()

    coordinator._remember_map_id(4)
    assert coordinator.last_seen_maps == {4: ""}
    assert coordinator.async_save_maps.call_count == 1

    # Already known -> no re-write, no extra save.
    coordinator._remember_map_id(4)
    assert coordinator.last_seen_maps == {4: ""}
    assert coordinator.async_save_maps.call_count == 1

    # Non-positive / missing ids are ignored.
    coordinator._remember_map_id(0)
    coordinator._remember_map_id(None)
    assert coordinator.last_seen_maps == {4: ""}
    assert coordinator.async_save_maps.call_count == 1


@pytest.mark.asyncio
async def test_async_forget_map_prunes_and_persists(mock_hass, mock_login):
    """forget_map drops a known id, persists, and refreshes listeners so the Switch Map
    selector stops offering it; an unknown id is a no-op (returns False, no extra work)."""
    device_info = {
        "deviceId": "test_id",
        "deviceModel": "T2118",
        "deviceName": "Test Vac",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)
    coordinator.last_seen_maps = {6: "Home", 7: "Spare", 11: ""}
    coordinator.async_save_maps = AsyncMock()
    coordinator.async_update_listeners = MagicMock()

    removed = await coordinator.async_forget_map(6)
    assert removed is True
    assert coordinator.last_seen_maps == {7: "Spare", 11: ""}
    coordinator.async_save_maps.assert_awaited_once()
    coordinator.async_update_listeners.assert_called_once()

    # Unknown id -> no removal, no extra save/refresh.
    removed = await coordinator.async_forget_map(99)
    assert removed is False
    assert coordinator.last_seen_maps == {7: "Spare", 11: ""}
    coordinator.async_save_maps.assert_awaited_once()
    coordinator.async_update_listeners.assert_called_once()


def test_handle_mqtt_message_seeds_startup_map(mock_hass, mock_login):
    """The map active at STARTUP is persisted even though it never arrives as a
    map_id 'change' — regression for the selector dropping it after a switch."""
    device_info = {
        "deviceId": "test_id",
        "deviceModel": "T2118",
        "deviceName": "Test Vac",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)
    coordinator.async_set_updated_data = MagicMock()
    coordinator.async_save_maps = MagicMock()

    payload_bytes = b'{"payload": {"data": {"101": "val"}}}'
    with patch(
        "custom_components.robovac_mqtt.coordinator.update_state"
    ) as mock_update:
        # changes == {} -> the startup map_id is NOT flagged as changed.
        mock_update.return_value = (VacuumState(map_id=4), {})
        coordinator._handle_mqtt_message(payload_bytes)

    assert coordinator.last_seen_maps == {4: ""}
    coordinator.async_save_maps.assert_called_once()


def test_handle_mqtt_message_switch_keeps_prior_map(mock_hass, mock_login):
    """Start on map 4, then switch to 6 in the app: both stay in the selector.
    (The reported bug was 4 disappearing until it was switched back to.)"""
    device_info = {
        "deviceId": "test_id",
        "deviceModel": "T2118",
        "deviceName": "Test Vac",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)
    coordinator.async_set_updated_data = MagicMock()
    coordinator.async_save_maps = MagicMock()

    payload_bytes = b'{"payload": {"data": {"101": "val"}}}'
    with patch(
        "custom_components.robovac_mqtt.coordinator.update_state"
    ) as mock_update:
        mock_update.return_value = (VacuumState(map_id=4), {})  # startup on 4
        coordinator._handle_mqtt_message(payload_bytes)
        mock_update.return_value = (VacuumState(map_id=6), {"map_id": 6})  # switch
        coordinator._handle_mqtt_message(payload_bytes)

    assert coordinator.last_seen_maps == {4: "", 6: ""}


@pytest.mark.asyncio
async def test_async_send_command(mock_hass, mock_login):
    """Test sending commands."""
    device_info = {
        "deviceId": "test_id",
        "deviceModel": "T2118",
        "deviceName": "Test Vac",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)

    # Mock client
    mock_client = MagicMock()
    mock_client.send_command = AsyncMock()
    coordinator.client = mock_client

    cmd = {"some": "cmd"}
    await coordinator.async_send_command(cmd)

    mock_client.send_command.assert_called_with(cmd)


def test_async_shutdown_timers_cancels_both(mock_hass, mock_login):
    """Test that async_shutdown_timers cancels dock and segment timers."""
    device_info = {
        "deviceId": "test_id",
        "deviceModel": "T2118",
        "deviceName": "Test Vac",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)

    mock_dock_cancel = MagicMock()
    mock_segment_cancel = MagicMock()
    coordinator._dock_idle_cancel = mock_dock_cancel
    coordinator._segment_update_cancel = mock_segment_cancel

    coordinator.async_shutdown_timers()

    mock_dock_cancel.assert_called_once()
    mock_segment_cancel.assert_called_once()
    assert coordinator._dock_idle_cancel is None
    assert coordinator._segment_update_cancel is None


def test_async_shutdown_timers_noop_when_no_timers(mock_hass, mock_login):
    """Test async_shutdown_timers is safe with no active timers."""
    device_info = {
        "deviceId": "test_id",
        "deviceModel": "T2118",
        "deviceName": "Test Vac",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)

    assert coordinator._dock_idle_cancel is None
    assert coordinator._segment_update_cancel is None

    # Should not raise
    coordinator.async_shutdown_timers()

    assert coordinator._dock_idle_cancel is None
    assert coordinator._segment_update_cancel is None


@pytest.mark.asyncio
async def test_async_send_command_no_client_raises(mock_hass, mock_login):
    """Test that sending command with no client raises HomeAssistantError."""
    device_info = {
        "deviceId": "test_id",
        "deviceModel": "T2118",
        "deviceName": "Test Vac",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)
    coordinator.client = None

    with pytest.raises(HomeAssistantError, match="no connection available"):
        await coordinator.async_send_command({"some": "cmd"})


@pytest.mark.asyncio
async def test_async_send_command_empty_dict_ignored(mock_hass, mock_login):
    """Test that sending empty command dict is silently ignored."""
    device_info = {
        "deviceId": "test_id",
        "deviceModel": "T2118",
        "deviceName": "Test Vac",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)
    mock_client = MagicMock()
    mock_client.send_command = AsyncMock()
    coordinator.client = mock_client

    await coordinator.async_send_command({})


@pytest.mark.asyncio
async def test_async_send_command_wraps_exception_in_ha_error(mock_hass, mock_login):
    """Test that generic exceptions from MQTT send are wrapped in HomeAssistantError."""
    device_info = {
        "deviceId": "test_id",
        "deviceModel": "T2118",
        "deviceName": "Test Vac",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)
    mock_client = MagicMock()
    mock_client.send_command = AsyncMock(side_effect=OSError("Connection lost"))
    coordinator.client = mock_client

    with pytest.raises(HomeAssistantError, match="Failed to send command"):
        await coordinator.async_send_command({"some": "cmd"})


# ── Cloud/Legacy coordinator tests ─────────────────────────────────


def test_coordinator_cloud_init(mock_hass, mock_login):
    """Cloud coordinator should set connection_type and update_interval."""
    device_info = {
        "deviceId": "cloud_dev",
        "deviceModel": "T2210",
        "deviceName": "Cloud Vac",
        "mqtt": False,
        "apiType": "legacy",
        "dps": {"15": "Running", "104": 80},
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)

    assert coordinator.connection_type == "cloud"
    assert coordinator.api_type == "legacy"
    assert coordinator.update_interval is not None
    assert coordinator.data.activity == "cleaning"
    assert coordinator.data.battery_level == 80


def test_coordinator_mqtt_novel_init(mock_hass, mock_login):
    """MQTT novel coordinator should have no polling interval."""
    device_info = {
        "deviceId": "mqtt_dev",
        "deviceModel": "T2261",
        "deviceName": "MQTT Vac",
        "mqtt": True,
        "apiType": "novel",
    }

    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)

    assert coordinator.connection_type == "mqtt"
    assert coordinator.api_type == "novel"
    assert coordinator.update_interval is None


def test_parse_dps_legacy(mock_hass, mock_login):
    """_parse_dps should use legacy parser for legacy api_type."""
    device_info = {
        "deviceId": "dev1",
        "deviceModel": "T2210",
        "deviceName": "Vac",
        "apiType": "legacy",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)

    new_state, _ = coordinator._parse_dps({"104": 42})
    assert new_state.battery_level == 42


def test_parse_dps_novel(mock_hass, mock_login):
    """_parse_dps should use novel parser for novel api_type."""
    device_info = {
        "deviceId": "dev1",
        "deviceModel": "T2261",
        "deviceName": "Vac",
        "apiType": "novel",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)

    # DPS 163 is novel battery level (plain int)
    new_state, _ = coordinator._parse_dps({"163": 75})
    assert new_state.battery_level == 75


@pytest.mark.parametrize(
    ("connection_type", "has_p2p", "expected"),
    [
        ("mqtt", False, True),
        ("local", True, True),
        ("local", False, False),
        ("cloud", False, False),
    ],
)
def test_receives_map(mock_hass, mock_login, connection_type, has_p2p, expected):
    """A map arrives over Eufy MQTT or the local P2P feed, never over Tuya Cloud polling."""
    device_info = {
        "deviceId": "dev1",
        "deviceModel": "T2080A",
        "deviceName": "Vac",
        "apiType": "novel",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)
    coordinator.connection_type = connection_type
    coordinator.p2p = MagicMock() if has_p2p else None

    assert coordinator.receives_map is expected


@pytest.mark.parametrize(
    ("connection_type", "has_tuya_client", "expected"),
    [
        ("cloud", True, True),
        ("local", True, True),
        ("cloud", False, False),
        ("mqtt", True, True),
    ],
)
def test_receives_map_t2278_tuya_cloud(
    mock_hass, mock_login, connection_type, has_tuya_client, expected
):
    """T2278 receives maps via Tuya Cloud media.detail when a Tuya session exists."""
    mock_login.tuya_client = MagicMock() if has_tuya_client else None
    device_info = {
        "deviceId": "dev_t2278",
        "deviceModel": "T2278",
        "deviceName": "L60 Hybrid SES",
        "apiType": "novel",
        "connection_type": connection_type,
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)
    assert coordinator.receives_map is expected


def test_apply_tuya_cloud_map_updates_rooms_and_renders(mock_hass, mock_login):
    """Applying a TuyaCloudMapSnapshot populates map data, rooms, dock, pose, and renders."""
    mock_login.tuya_client = MagicMock()
    mock_hass.async_create_task = MagicMock(side_effect=lambda coro: coro.close())
    device_info = {
        "deviceId": "dev_t2278",
        "deviceModel": "T2278",
        "deviceName": "L60 Hybrid SES",
        "apiType": "novel",
        "connection_type": "cloud",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)
    coordinator._rerender_map = MagicMock()
    coordinator.async_set_updated_data = MagicMock(
        side_effect=lambda s: setattr(coordinator, "data", s)
    )

    md = MapData(
        raw_pixels=b"",
        width=20,
        height=20,
        origin_x=0,
        origin_y=0,
        resolution=5,
        room_pixels=bytes([(1 << 2) | 2]) * 400,
        room_outline_width=20,
        room_outline_height=20,
        room_names={1: "Living Room", 2: "Kitchen"},
    )
    snap = TuyaCloudMapSnapshot(
        map_data=md,
        map_id=3,
        map_name="Downstairs",
        rooms=[{"id": 1, "name": "Living Room"}, {"id": 2, "name": "Kitchen"}],
        docks=[(10, 15, 0)],
        pose=(20, 25, 90),
    )

    with patch("custom_components.robovac_mqtt.coordinator.async_call_later"):
        coordinator._apply_tuya_cloud_map(snap)

    assert coordinator._map_data is md
    assert coordinator._dock_pixel == (2, 3)
    assert coordinator._robot_pixel == (4, 5)
    assert coordinator.data.map_id == 3
    assert coordinator.data.rooms == [
        {"id": 1, "name": "Living Room"},
        {"id": 2, "name": "Kitchen"},
    ]
    assert coordinator.last_seen_maps[3] == "Downstairs"
    coordinator._rerender_map.assert_called_once()


def test_build_device_command_legacy(mock_hass, mock_login):
    """build_device_command should use legacy builder for legacy api_type."""
    device_info = {
        "deviceId": "dev1",
        "deviceModel": "T2210",
        "deviceName": "Vac",
        "apiType": "legacy",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)

    cmd = coordinator.build_device_command("start_auto")
    assert cmd == {"2": True, "5": "auto"}


def test_build_device_command_novel(mock_hass, mock_login):
    """build_device_command should use novel builder for novel api_type."""
    device_info = {
        "deviceId": "dev1",
        "deviceModel": "T2261",
        "deviceName": "Vac",
        "apiType": "novel",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)

    cmd = coordinator.build_device_command("find_robot", active=True)
    # Novel find_robot uses DPS 160
    assert "160" in cmd


def test_build_device_command_caller_model_wins(mock_hass, mock_login):
    """A model passed by the caller wins over the coordinator's own, so this
    T2080A gets one-based room order. The coordinator's own model is covered by
    test_s1_pro_room_command_uses_its_model_context."""
    device_info = {
        "deviceId": "dev1",
        "deviceModel": "T2080A",
        "deviceName": "Vac",
        "apiType": "novel",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)

    cmd = coordinator.build_device_command(
        "room_clean", room_ids=[6, 2], map_id=1, model="T2351"
    )
    rooms = decode(ModeCtrlRequest, cmd[DPS_MAP["PLAY_PAUSE"]]).select_rooms_clean.rooms
    assert [(room.id, room.order) for room in rooms] == [(6, 1), (2, 2)]


@pytest.mark.asyncio
async def test_cloud_send_command(mock_hass, mock_login):
    """Cloud coordinator should send commands via Tuya Cloud."""
    device_info = {
        "deviceId": "cloud_dev",
        "deviceModel": "T2210",
        "deviceName": "Cloud Vac",
        "mqtt": False,
        "apiType": "legacy",
    }
    mock_login.sendCloudCommand = AsyncMock()
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)

    await coordinator.async_send_command({"2": True})
    mock_login.sendCloudCommand.assert_called_once_with("cloud_dev", {"2": True})


@pytest.mark.asyncio
async def test_cloud_initialize(mock_hass, mock_login):
    """Cloud coordinator should initialize without MQTT client."""
    device_info = {
        "deviceId": "cloud_dev",
        "deviceModel": "T2210",
        "deviceName": "Cloud Vac",
        "mqtt": False,
        "apiType": "legacy",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)

    await coordinator.initialize()

    assert coordinator.client is None


@pytest.mark.asyncio
async def test_cloud_update_data(mock_hass, mock_login):
    """Cloud coordinator should poll via Tuya Cloud API."""
    device_info = {
        "deviceId": "cloud_dev",
        "deviceModel": "T2210",
        "deviceName": "Cloud Vac",
        "mqtt": False,
        "apiType": "legacy",
    }
    mock_login.getCloudDevice = AsyncMock(
        return_value={"15": "Charging", "104": 100}
    )
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)

    result = await coordinator._async_update_data()

    assert result.battery_level == 100
    assert result.activity == "docked"
    mock_login.getCloudDevice.assert_called_once_with("cloud_dev")


# ── Cloud polling backoff ─────────────────────────────────────────


def _make_cloud_coordinator(mock_hass, mock_login):
    """Helper to create a cloud/legacy coordinator."""
    device_info = {
        "deviceId": "cloud_dev",
        "deviceModel": "T2210",
        "deviceName": "Cloud Vac",
        "mqtt": False,
        "apiType": "legacy",
    }
    return EufyCleanCoordinator(mock_hass, mock_login, device_info)


@pytest.mark.asyncio
async def test_cloud_poll_failure_increments_counter(mock_hass, mock_login):
    """Poll failure should increment consecutive failure counter."""
    mock_login.getCloudDevice = AsyncMock(return_value=None)
    coordinator = _make_cloud_coordinator(mock_hass, mock_login)

    await coordinator._async_update_data()

    assert coordinator._consecutive_cloud_failures == 1


@pytest.mark.asyncio
async def test_cloud_poll_success_resets_counter(mock_hass, mock_login):
    """Successful poll should reset failure counter and restore interval."""
    mock_login.getCloudDevice = AsyncMock(return_value=None)
    coordinator = _make_cloud_coordinator(mock_hass, mock_login)
    base_interval = coordinator.update_interval

    # Simulate 3 failures
    for _ in range(3):
        await coordinator._async_update_data()
    assert coordinator._consecutive_cloud_failures == 3
    assert coordinator.update_interval > base_interval

    # Now succeed
    mock_login.getCloudDevice = AsyncMock(
        return_value={"15": "Charging", "104": 100}
    )
    await coordinator._async_update_data()

    assert coordinator._consecutive_cloud_failures == 0
    assert coordinator.update_interval == base_interval


@pytest.mark.asyncio
async def test_cloud_poll_backoff_increases_interval(mock_hass, mock_login):
    """Each failure should increase the polling interval."""
    mock_login.getCloudDevice = AsyncMock(return_value=None)
    coordinator = _make_cloud_coordinator(mock_hass, mock_login)
    base_interval = coordinator.update_interval

    await coordinator._async_update_data()
    interval_after_1 = coordinator.update_interval

    await coordinator._async_update_data()
    interval_after_2 = coordinator.update_interval

    assert interval_after_1 > base_interval
    assert interval_after_2 > interval_after_1


@pytest.mark.asyncio
async def test_cloud_poll_raises_after_threshold(mock_hass, mock_login):
    """After threshold consecutive failures, UpdateFailed should be raised."""
    mock_login.getCloudDevice = AsyncMock(return_value=None)
    coordinator = _make_cloud_coordinator(mock_hass, mock_login)

    # First 4 failures return stale data
    for _ in range(4):
        result = await coordinator._async_update_data()
        assert isinstance(result, VacuumState)

    # 5th failure should raise
    with pytest.raises(UpdateFailed, match="unreachable after 5"):
        await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_cloud_poll_backoff_caps_at_max(mock_hass, mock_login):
    """Backoff interval should not exceed 5 minutes."""
    mock_login.getCloudDevice = AsyncMock(return_value=None)
    coordinator = _make_cloud_coordinator(mock_hass, mock_login)

    # Run up to threshold - 1 failures (before UpdateFailed)
    for _ in range(4):
        await coordinator._async_update_data()

    assert coordinator.update_interval <= timedelta(minutes=5)


def test_resolve_map_id_priority(mock_hass, mock_login, caplog):
    """resolve_map_id: per-map override > all-maps override > device-reported
    id > 1, with a lone per-map override in place of the 1 until a map id is
    reported.

    Overrides exist because some devices (T2080A / S1 Pro) report their cloud
    map id on the UniversalData DPS, which the firmware rejects in
    SelectRoomsClean — the user can pin the local map id instead.
    """
    device_info = {
        "deviceId": "test_id",
        "deviceModel": "T2080A",
        "deviceName": "Test Vac",
        "dps": {},
    }
    with patch(
        "custom_components.robovac_mqtt.coordinator.update_state"
    ) as mock_update:
        mock_update.return_value = (VacuumState(), {})
        coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)

    # Nothing known yet -> firmware default (first saved map).
    assert coordinator.resolve_map_id() == 1
    # Device-reported id is used when present...
    coordinator.data.map_id = 2154
    assert coordinator.resolve_map_id() == 2154
    # ...a per-map override for another map leaves it alone, and the log names
    # the reported id so the user knows which line to add...
    coordinator.map_id_overrides = {3001: 2}
    assert coordinator.resolve_map_id() == 2154
    assert "'2154: <local id>'" in caplog.text
    # ...the all-maps override wins over the reported id, and the unmatched map
    # is still named in the log...
    caplog.clear()
    coordinator.map_id_override = 1
    assert coordinator.resolve_map_id() == 1
    assert "'2154: <local id>'" in caplog.text
    # ...and an override for the reported map wins over everything.
    coordinator.data.map_id = 3001
    assert coordinator.resolve_map_id() == 2

    # No map id reported yet (e.g. just after setup, before DPS 165): the log
    # says so, and a lone per-map line is used instead of the 1...
    coordinator.data.map_id = 0
    coordinator.map_id_override = None
    assert coordinator.resolve_map_id() == 2
    assert "No map id reported yet" in caplog.text
    # ...but with several lines the current map is unknown, so 1 stays.
    coordinator.map_id_overrides = {3001: 2, 2154: 3}
    assert coordinator.resolve_map_id() == 1


def test_map_id_override_from_device_info(mock_hass, mock_login):
    """The map-id overrides plumbed through device_info land on the coordinator."""
    device_info = {
        "deviceId": "test_id",
        "deviceModel": "T2080A",
        "deviceName": "Test Vac",
        "dps": {},
        "map_id_override": 1,
        "map_id_overrides": {2154: 2},
    }
    with patch(
        "custom_components.robovac_mqtt.coordinator.update_state"
    ) as mock_update:
        mock_update.return_value = (VacuumState(), {})
        coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)
    assert coordinator.map_id_override == 1
    assert coordinator.map_id_overrides == {2154: 2}


@pytest.fixture
def current_room_coordinator():
    coord = EufyCleanCoordinator(
        MagicMock(), MagicMock(),
        {"deviceId": "test", "deviceName": "Vacuum cleaner", "deviceModel": "T2351"},
    )
    # Asymmetric mask catches accidental Y inversion; left/right room split.
    coord._map_data = MapData(
        raw_pixels=b"", width=4, height=3, resolution=1,
        room_pixels=bytes(rid << 2 for rid in [7, 7, 8, 8, 7, 7, 8, 8, 9, 9, 9, 9]),
        room_outline_width=4, room_outline_height=3,
        room_names={7: "Bathroom", 8: "Hallway", 9: "Living Room"},
    )
    return coord


@pytest.mark.parametrize("pixel,expected", [
    ((0, 0), (7, "Bathroom")), ((3, 0), (8, "Hallway")),
    ((0, 2), (9, "Living Room")), ((3, 2), (9, "Living Room")),
    (None, (None, None)), ((-1, 0), (None, None)), ((4, 0), (None, None)),
])
def test_physical_room(current_room_coordinator, pixel, expected):
    coordinator = current_room_coordinator
    coordinator._robot_pixel = pixel
    coordinator.data.robot_position_x = 14522
    coordinator.data.robot_position_y = 2410
    coordinator.data.active_room_ids = [8]
    assert coordinator.current_room() == expected


def test_missing_map_or_mask(current_room_coordinator):
    coordinator = current_room_coordinator
    coordinator._robot_pixel = (0, 0)
    coordinator._map_data.room_pixels = None
    assert coordinator.current_room() == (None, None)
    coordinator._map_data = None
    assert coordinator.current_room() == (None, None)


@pytest.mark.parametrize("width,height", [(0, 3), (4, 0), (-1, 3)])
def test_invalid_dimensions(current_room_coordinator, width, height):
    coordinator = current_room_coordinator
    coordinator._robot_pixel = (0, 0)
    coordinator._map_data.width = width
    coordinator._map_data.height = height
    assert coordinator.current_room() == (None, None)


def test_only_room_changes_signal(current_room_coordinator):
    coordinator = current_room_coordinator
    coordinator.async_update_listeners = MagicMock()
    with patch("custom_components.robovac_mqtt.coordinator.async_dispatcher_send") as send:
        coordinator._robot_pixel = (0, 0)
        coordinator._update_current_room()
        coordinator._robot_pixel = (1, 1)
        coordinator._update_current_room()
        assert send.call_count == 1
        coordinator._robot_pixel = (2, 1)
        coordinator._update_current_room()
        assert send.call_count == 2
        coordinator._map_data.room_names[8] = "Renamed Hallway"
        coordinator._update_current_room()
        assert send.call_count == 3
        coordinator._robot_pixel = None
        coordinator._update_current_room()
        assert send.call_count == 4
        coordinator._update_current_room()
        assert send.call_count == 4
        coordinator.async_update_listeners.assert_not_called()


def test_current_room_name_fallback(current_room_coordinator):
    coordinator = current_room_coordinator
    coordinator._robot_pixel = (0, 0)
    coordinator._map_data.room_names.clear()
    assert coordinator.current_room() == (7, None)
    coordinator.data.rooms = [{"id": 7, "name": "Bathroom"}]
    assert coordinator.current_room() == (7, "Bathroom")


def test_calibration_points_match_the_renderer(mock_hass, mock_login):
    """World-cm <-> image-pixel pairs follow the renderer's Y-flip and scale."""
    coordinator = EufyCleanCoordinator(
        mock_hass, mock_login, {"deviceId": "d", "deviceModel": "T2080A", "deviceName": "S1"}
    )
    assert coordinator.calibration_points() is None
    md = MapData(raw_pixels=b"\xaa" * 50, width=20, height=10, origin_x=-100, origin_y=-50, resolution=5)
    coordinator._map_data = md
    coordinator.map_image = render_map(md, max_px=200)
    assert Image.open(io.BytesIO(coordinator.map_image)).size == (200, 100)
    points = coordinator.calibration_points()
    assert points[0] == {"vacuum": {"x": -100, "y": -50}, "map": {"x": 5.0, "y": 95.0}}
    # +500 cm in x = +100 grid cells; +500 cm in y moves up the image.
    assert points[1]["map"] == {"x": 1005.0, "y": 95.0}
    assert points[2]["map"] == {"x": 5.0, "y": -905.0}


def test_remote_control_is_not_treated_as_the_robot_moving_for_p2p():
    """Manual control must not trigger the continuously moving map retry policy."""

    class _Stub:
        data = VacuumState(activity="cleaning", status_code=3)

    stub = _Stub()
    assert EufyCleanCoordinator._robot_is_moving(stub) is True
    stub.data = VacuumState(activity="cleaning", status_code=WORK_STATE_REMOTE_CTRL)
    assert EufyCleanCoordinator._robot_is_moving(stub) is False
    stub.data = VacuumState(activity="docked", status_code=0)
    assert EufyCleanCoordinator._robot_is_moving(stub) is False


def test_s1_pro_remote_command_uses_its_model_context(mock_hass, mock_login):
    device_info = {
        "deviceId": "dev1", "deviceModel": "T2080A", "deviceName": "Vac", "apiType": "novel",
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)
    assert coordinator.build_device_command("remote_move", direction="left") == {"155": "BBICCAM="}
    assert coordinator.build_device_command("remote_move", direction="brake") == {"155": "AhIA"}


@pytest.mark.parametrize("connection_type", ["local", "cloud"])
def test_s1_pro_room_command_uses_its_model_context(mock_hass, mock_login, connection_type):
    """Room entities need no model override to get the T2080A's zero-based slots."""
    device_info = {
        "deviceId": "dev1", "deviceModel": "T2080A", "deviceName": "Vac",
        "apiType": "novel", "connection_type": connection_type,
    }
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, device_info)
    command = coordinator.build_device_command("room_clean", room_ids=[6, 2], map_id=7)
    rooms = decode(ModeCtrlRequest, command["152"]).select_rooms_clean.rooms
    assert [(room.id, room.order) for room in rooms] == [(6, 0), (2, 1)]


@pytest.mark.asyncio
async def test_t2278_pose_polling_lifecycle_and_heading(mock_hass, mock_login):
    """T2278 polls pose (ch 7) and path (ch 3) while active and stops when docked."""
    coord = EufyCleanCoordinator(
        mock_hass,
        mock_login,
        {
            "deviceId": "dev-t2278",
            "deviceModel": "T2278",
            "deviceName": "L60",
            "connection_type": "local",
        },
    )
    coord._map_data = MapData(
        raw_pixels=b"",
        width=40,
        height=40,
        origin_x=-100,
        origin_y=-100,
        resolution=5,
        room_pixels=bytes([1 << 2 | 2] * 1600),
        room_outline_width=40,
        room_outline_height=40,
        room_names={1: "Living Room"},
    )
    coord._rerender_map = MagicMock()

    cancel = MagicMock()
    with patch(
        "custom_components.robovac_mqtt.coordinator.async_call_later",
        return_value=cancel,
    ) as call_later:
        # Docked -> no pose timer scheduled
        coord.data = VacuumState(activity="docked")
        coord._sync_tuya_pose_polling()
        call_later.assert_not_called()

        # Cleaning -> schedules 5s pose poll
        coord.data = VacuumState(activity="cleaning")
        coord._sync_tuya_pose_polling()
        assert call_later.call_count == 1
        assert coord._tuya_pose_poll_cancel is cancel

        # Returning or remote control -> stays active
        coord.data = VacuumState(activity="idle", status_code=WORK_STATE_REMOTE_CTRL)
        coord._sync_tuya_pose_polling()
        cancel.assert_not_called()

        # Back to docked -> cancels timer
        coord.data = VacuumState(activity="docked")
        coord._sync_tuya_pose_polling()
        cancel.assert_called_once()
        assert coord._tuya_pose_poll_cancel is None

    # Channel 7 pose poll updates pixel, heading (rad), trail, and triggers rerender
    coord.data = VacuumState(activity="cleaning")
    pose_bytes = stream_pb2.DynamicData(
        cur_pose=common_pb2.Pose(x=0, y=0, theta=157)
    ).SerializeToString()
    framed = encode_varint(len(pose_bytes)) + pose_bytes
    # No Channel 3 path yet, so the trail is built from the polled poses.
    channels = {7: framed, 3: b""}
    mock_login.get_media_detail = AsyncMock(side_effect=lambda _dev, ch: channels[ch])

    await coord._async_poll_tuya_cloud_pose()
    assert sorted(c.args for c in mock_login.get_media_detail.await_args_list) == [
        ("dev-t2278", 3),
        ("dev-t2278", 7),
    ]
    assert coord._robot_pixel == (20, 20)
    assert coord._robot_heading == pytest.approx(1.57)
    assert coord._robot_trail == [(20, 20)]
    assert coord._rerender_map.call_count == 1

    # Rotating in place (same pixel, new theta) still triggers rerender
    pose_rot = stream_pb2.DynamicData(
        cur_pose=common_pb2.Pose(x=0, y=0, theta=314)
    ).SerializeToString()
    channels[7] = encode_varint(len(pose_rot)) + pose_rot
    await coord._async_poll_tuya_cloud_pose()
    assert coord._robot_heading == pytest.approx(3.14)
    assert coord._rerender_map.call_count == 2

    # Relocating far away (> max_step) restarts the trail instead of freezing it
    coord._apply_tuya_cloud_pose((90, 90, 0))  # pixel (38, 38), dist ~25.5 > 40//3=13
    assert coord._robot_trail == [(38, 38)]
    coord._apply_tuya_cloud_pose((70, 90, 0))  # pixel (34, 38), dist 4 <= 13
    assert coord._robot_trail == [(38, 38), (34, 38)]

    # Cloud polling clears the trail when a new clean starts after error -> docked
    coord.connection_type = "cloud"
    coord.data = VacuumState(activity="error")
    mock_login.getCloudDevice = AsyncMock(return_value={"153": ""})
    coord._parse_dps = MagicMock(return_value=(VacuumState(activity="docked"), {}))
    coord.async_refresh_tuya_cloud_map = AsyncMock()
    await coord._async_update_data()
    assert coord._dock_arrival_time is None

    coord.data = VacuumState(activity="docked")
    coord._parse_dps = MagicMock(return_value=(VacuumState(activity="cleaning"), {}))
    await coord._async_update_data()
    assert coord._robot_trail == []

    # Cloud polling records dock arrival even when 30s poll skips 'returning'
    coord.data = VacuumState(activity="cleaning")
    coord._parse_dps = MagicMock(return_value=(VacuumState(activity="docked"), {}))
    await coord._async_update_data()
    assert coord._dock_arrival_time is not None


@pytest.mark.asyncio
async def test_t2278_map_switch_clears_stale_overlays_and_queues_forced_refresh(
    mock_hass, mock_login
):
    """Map switch clears stale trail/dock/pose/rooms; forced refresh during fetch queues one retry."""
    mock_login.tuya_client = MagicMock()
    created_coros = []

    def _capture_task(coro):
        created_coros.append(coro)
        coro.close()

    mock_hass.async_create_task = MagicMock(side_effect=_capture_task)
    coord = EufyCleanCoordinator(
        mock_hass,
        mock_login,
        {
            "deviceId": "dev-t2278",
            "deviceModel": "T2278",
            "deviceName": "L60",
            "connection_type": "cloud",
        },
    )
    coord._rerender_map = MagicMock()
    coord.async_set_updated_data = MagicMock(
        side_effect=lambda s: setattr(coord, "data", s)
    )

    md1 = MapData(
        raw_pixels=b"",
        width=20,
        height=20,
        origin_x=0,
        origin_y=0,
        resolution=5,
        room_pixels=bytes([(1 << 2) | 2]) * 400,
        room_outline_width=20,
        room_outline_height=20,
        room_names={1: "Living Room"},
    )
    snap1 = TuyaCloudMapSnapshot(
        map_data=md1,
        map_id=1,
        rooms=[{"id": 1, "name": "Living Room"}],
        docks=[(10, 15, 0)],
        pose=(20, 25, 90),
    )
    with patch("custom_components.robovac_mqtt.coordinator.async_call_later"):
        coord._apply_tuya_cloud_map(snap1)
    coord._robot_trail = [(4, 5), (6, 7)]

    # Switch to map 2 with different origin and no docks/pose/rooms
    md2 = MapData(
        raw_pixels=b"",
        width=30,
        height=30,
        origin_x=-50,
        origin_y=-50,
        resolution=5,
        room_pixels=bytes([(1 << 2) | 2]) * 900,
        room_outline_width=30,
        room_outline_height=30,
    )
    snap2 = TuyaCloudMapSnapshot(map_data=md2, map_id=2)
    with patch("custom_components.robovac_mqtt.coordinator.async_call_later"):
        coord._apply_tuya_cloud_map(snap2)

    assert coord._robot_trail == []
    assert coord._dock_pixel is None
    assert coord._robot_pixel is None
    assert coord._robot_heading is None
    assert coord.data.map_id == 2
    assert coord.data.rooms == []

    # Forced refresh while a fetch is in-flight sets pending flag and schedules follow-up
    coord._tuya_map_fetching = True
    await coord.async_refresh_tuya_cloud_map(force=True)
    assert coord._tuya_map_refresh_pending is True

    # Reset and run real refresh path through async_add_executor_job
    coord._tuya_map_fetching = False
    coord._tuya_map_refresh_pending = False
    mock_hass.async_add_executor_job = AsyncMock(return_value=snap1)
    with patch(
        "custom_components.robovac_mqtt.coordinator.fetch_tuya_cloud_map_channels",
        new_callable=AsyncMock,
        return_value={2: b"raw"},
    ), patch("custom_components.robovac_mqtt.coordinator.async_call_later"):
        await coord.async_refresh_tuya_cloud_map(force=True)
    mock_hass.async_add_executor_job.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "is_t2278"), [("T2278", True), ("T2080A", False)])
async def test_cloud_voice_packs_are_t2278_only(mock_hass, mock_login, model, is_t2278):
    """Other models keep the static voice catalog."""
    mock_hass.async_create_task = MagicMock(side_effect=lambda coro: coro.close())
    mock_hass.async_add_executor_job = AsyncMock(side_effect=lambda fn: fn())
    mock_hass.config_entries.async_get_entry.return_value.options = {}
    coord = EufyCleanCoordinator(
        mock_hass,
        mock_login,
        {
            "deviceId": "dev",
            "deviceModel": model,
            "deviceName": "Vac",
            "connection_type": "cloud",
        },
    )
    coord.async_load_storage = AsyncMock()
    coord._async_fetch_voice_packages = MagicMock()
    await coord._initialize_cloud()
    assert coord._async_fetch_voice_packages.called is is_t2278

    coord._map_data = MapData(raw_pixels=b"", width=4, height=4)
    with patch(
        "custom_components.robovac_mqtt.coordinator.render_map", return_value=b""
    ) as render, patch(
        "custom_components.robovac_mqtt.coordinator.async_dispatcher_send"
    ):
        await coord._async_rerender_map()
    assert render.call_args.kwargs["max_px"] == 512


@pytest.mark.asyncio
async def test_fetch_voice_packages_builds_the_catalog(mock_hass, mock_login):
    """Unusable packs are skipped, duplicate names get their id, failures keep the catalog."""
    coord = _coordinator_with_map(mock_hass, mock_login, None)
    usable = {"url": "https://example.com/v.zip", "md5": "abc"}
    mock_login.get_voice_packages = AsyncMock(
        return_value=[
            {"id": "501", "name": "English", "version": "2", **usable},
            {"id": 502, "name": "English", **usable},
            {"id": 503, "name": "No download"},
            {"name": "No id", **usable},
        ]
    )
    await coord._async_fetch_voice_packages()
    assert {k: v["name"] for k, v in coord.voice_catalog.items()} == {
        501: "English",
        502: "English (502)",
    }
    assert coord.voice_catalog[501]["version"] == 2

    mock_login.get_voice_packages.side_effect = RuntimeError("offline")
    await coord._async_fetch_voice_packages()
    assert set(coord.voice_catalog) == {501, 502}


@pytest.fixture
def t2278(mock_hass, mock_login):
    """A cleaning T2278 with a 40x40 map, whose channels are set per test."""
    mock_login.tuya_client = MagicMock()
    mock_login.get_media_detail = AsyncMock(return_value=b"")
    mock_hass.async_create_task = MagicMock(side_effect=lambda coro: coro.close())
    coord = EufyCleanCoordinator(
        mock_hass,
        mock_login,
        {
            "deviceId": "dev",
            "deviceModel": "T2278",
            "deviceName": "L60",
            "connection_type": "cloud",
        },
    )
    coord._map_data = MapData(
        raw_pixels=b"", width=40, height=40, origin_x=-100, origin_y=-100, resolution=5
    )
    coord.data = VacuumState(activity="cleaning")
    coord._rerender_map = MagicMock()
    return coord


_CALL_LATER = "custom_components.robovac_mqtt.coordinator.async_call_later"
_FETCH_CHANNELS = (
    "custom_components.robovac_mqtt.coordinator.fetch_tuya_cloud_map_channels"
)


def test_pose_timer_repeats_until_the_robot_stops(t2278):
    """Each tick polls and reschedules while cleaning; once docked it ends."""
    t2278._async_poll_tuya_cloud_pose = AsyncMock()
    with patch(_CALL_LATER) as call_later:
        t2278._on_tuya_pose_poll_timer(None)
        t2278._async_poll_tuya_cloud_pose.assert_called_once()
        call_later.assert_called_once()

        t2278.data = VacuumState(activity="docked")
        t2278._on_tuya_pose_poll_timer(None)
        t2278._async_poll_tuya_cloud_pose.assert_called_once()
        call_later.assert_called_once()
    assert t2278._tuya_pose_poll_cancel is None


@pytest.mark.asyncio
async def test_pose_and_path_polls_fail_independently(t2278, mock_login):
    """One failing channel does not lose the other, and the path replaces the trail."""
    path = bytes([0, 10, 0, 20, 0x10, 0, 30, 0, 20, 0])
    pose = stream_pb2.DynamicData(
        cur_pose=common_pb2.Pose(x=0, y=0, theta=157)
    ).SerializeToString()
    channels: dict = {3: path, 7: TuyaCloudError("DENIED", "no")}

    async def fetch(_dev, channel):
        if isinstance(channels[channel], Exception):
            raise channels[channel]
        return channels[channel]

    mock_login.get_media_detail = fetch
    t2278._robot_trail = [(1, 1)]

    await t2278._async_poll_tuya_cloud_pose()
    assert t2278._tuya_path == [(10, 20, 0x10), (30, 20, 0)]
    assert t2278._robot_trail == []
    assert t2278._robot_pixel is None
    t2278._rerender_map.assert_called_once()

    channels.update({3: TuyaCloudError("DENIED", "no"), 7: pose})
    await t2278._async_poll_tuya_cloud_pose()
    assert t2278._robot_pixel == (20, 20)
    assert len(t2278._tuya_path) == 2

    # Without a map there is nothing to place a pose on.
    t2278._map_data = None
    mock_login.get_media_detail = AsyncMock()
    await t2278._async_poll_tuya_cloud_pose()
    mock_login.get_media_detail.assert_not_called()


def test_pose_outside_the_map_hides_the_robot(t2278):
    """A pose off the grid removes the marker instead of leaving it stale."""
    t2278._robot_pixel = (3, 3)
    assert t2278._apply_tuya_cloud_pose((9000, 0, 0)) is True
    assert t2278._robot_pixel is None
    assert t2278._apply_tuya_cloud_pose((9000, 0, 0)) is False


@pytest.mark.asyncio
async def test_failed_refresh_keeps_the_map_and_runs_the_queued_one(t2278, mock_hass):
    """A failing fetch leaves the old map and still honours a refresh asked for meanwhile."""
    before = t2278._map_data

    async def fail(_fetcher):
        await t2278.async_refresh_tuya_cloud_map(force=True)  # arrives mid-fetch
        raise RuntimeError("offline")

    with patch(_FETCH_CHANNELS, side_effect=fail):
        await t2278.async_refresh_tuya_cloud_map(force=True)

    assert t2278._map_data is before
    assert t2278._tuya_map_fetching is False
    assert t2278._tuya_map_refresh_pending is False
    mock_hass.async_create_task.assert_called_once()


@pytest.mark.asyncio
async def test_unforced_refresh_waits_for_the_interval(t2278, mock_hass):
    """Routine cloud polls reuse a recent map; a forced refresh does not."""
    mock_hass.async_add_executor_job = AsyncMock(return_value=None)
    t2278._last_tuya_map_fetch = 1000.0
    with patch(_FETCH_CHANNELS, AsyncMock(return_value=None)) as fetch, patch(
        "custom_components.robovac_mqtt.coordinator.time.monotonic", return_value=1001.0
    ):
        await t2278.async_refresh_tuya_cloud_map()
        fetch.assert_not_called()
        await t2278.async_refresh_tuya_cloud_map(force=True)
        fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_map_fetch_finishing_after_unload_does_not_restart_polling(
    t2278, mock_hass
):
    """Unloading stops the timer, and a fetch still in flight must not bring it back."""
    cancel = MagicMock()
    t2278._tuya_pose_poll_cancel = cancel
    snapshot = TuyaCloudMapSnapshot(map_data=MapData(raw_pixels=b"", width=4, height=4))
    mock_hass.async_add_executor_job = AsyncMock(return_value=snapshot)

    async def unload_during_fetch(_fetcher):
        t2278.async_shutdown_timers()
        return {2: b"raw"}

    with patch(_FETCH_CHANNELS, side_effect=unload_during_fetch) as fetch, patch(
        _CALL_LATER
    ) as call_later:
        await t2278.async_refresh_tuya_cloud_map(force=True)
        t2278._sync_tuya_pose_polling()
        await t2278.async_refresh_tuya_cloud_map(force=True)

    cancel.assert_called_once()
    call_later.assert_not_called()
    assert fetch.call_count == 1
    assert t2278._tuya_pose_poll_cancel is None
    assert t2278._map_data is not snapshot.map_data


@pytest.mark.parametrize(
    ("model", "connection_type", "refreshes"),
    [("T2278", "local", True), ("T2278", "mqtt", False), ("T2351", "mqtt", False)],
)
def test_pushed_activity_change_refreshes_only_the_cloud_map(
    mock_hass, mock_login, model, connection_type, refreshes
):
    """A pushed state change fetches a new map only where it comes from Tuya Cloud."""
    mock_login.tuya_client = MagicMock()
    coord = EufyCleanCoordinator(
        mock_hass,
        mock_login,
        {
            "deviceId": "dev",
            "deviceModel": model,
            "deviceName": "Vac",
            "connection_type": connection_type,
        },
    )
    coord.async_set_updated_data = MagicMock()
    coord.async_refresh_tuya_cloud_map = MagicMock()
    new_state = VacuumState(activity="cleaning")
    coord._parse_dps = MagicMock(return_value=(new_state, {"activity": "cleaning"}))

    coord._handle_mqtt_message(b'{"payload": {"data": {"153": "x"}}}')

    coord.async_set_updated_data.assert_called_once()
    assert coord.async_refresh_tuya_cloud_map.called is refreshes


@pytest.mark.asyncio
async def test_cloud_path_is_drawn_in_grid_coordinates(t2278, mock_hass):
    """A Channel 3 path wins over the pose trail and keeps its flags."""
    mock_hass.async_add_executor_job = AsyncMock(side_effect=lambda fn: fn())
    mock_hass.config_entries.async_get_entry.return_value.options = {}
    t2278._robot_trail = [(1, 1), (5, 5)]
    snapshot = TuyaCloudMapSnapshot(map_data=t2278._map_data, path=[(0, 0, 16), (50, 0, 0)])
    with patch(_CALL_LATER):
        t2278._apply_tuya_cloud_map(snapshot)
    with patch(
        "custom_components.robovac_mqtt.coordinator.render_map", return_value=b""
    ) as render, patch("custom_components.robovac_mqtt.coordinator.async_dispatcher_send"):
        await t2278._async_rerender_map()

    overlay = render.call_args.args[1]
    assert overlay.path == [(20, 20, 16), (30, 20, 0)]
    assert overlay.max_path_step_cm == 60.0


def test_growing_map_keeps_the_cloud_path(t2278):
    """New floor found mid-clean must not wipe the line; another map must."""
    path = [(0, 0, 16), (50, 0, 0)]
    t2278._tuya_path = list(path)
    t2278.data = VacuumState(activity="cleaning", map_id=1)
    t2278.async_set_updated_data = MagicMock()
    grown = MapData(raw_pixels=b"", width=60, height=60, origin_x=-150, origin_y=-150)
    with patch(_CALL_LATER):
        t2278._apply_tuya_cloud_map(TuyaCloudMapSnapshot(map_data=grown, map_id=1))
        assert t2278._tuya_path == path
        t2278._apply_tuya_cloud_map(TuyaCloudMapSnapshot(map_data=grown, map_id=2))
    assert t2278._tuya_path == []


@pytest.mark.asyncio
async def test_cloud_poll_error_is_not_a_dock_visit(t2278, mock_login):
    """Going into error drops the dock arrival time, so the next clean starts a new trail."""
    t2278._dock_arrival_time = 1.0
    t2278.async_refresh_tuya_cloud_map = MagicMock()
    mock_login.getCloudDevice = AsyncMock(return_value={"153": ""})
    t2278._parse_dps = MagicMock(return_value=(VacuumState(activity="error"), {}))
    await t2278._async_update_data()
    assert t2278._dock_arrival_time is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "activity", "robot", "shown", "status"),
    [
        ("T2278", "idle", (30, 5), (30, 5), None),  # gave up on the way home
        ("T2278", "idle", (8, 5), (5, 5), "charging"),  # asleep in the dock
        ("T2278", "idle", None, (5, 5), "charging"),
        ("T2278", "docked", (30, 5), (5, 5), "charging"),
        ("T2351", "idle", (30, 5), (5, 5), "charging"),  # other models: unchanged
    ],
)
async def test_idle_robot_away_from_its_dock_is_not_drawn_in_it(
    t2278, mock_hass, model, activity, robot, shown, status
):
    mock_hass.async_add_executor_job = AsyncMock(side_effect=lambda fn: fn())
    mock_hass.config_entries.async_get_entry.return_value.options = {}
    t2278.device_model = model
    t2278.data = VacuumState(activity=activity, battery_level=50)
    t2278._dock_pixel = (5, 5)
    t2278._robot_pixel = robot
    with patch(
        "custom_components.robovac_mqtt.coordinator.render_map", return_value=b""
    ) as render, patch("custom_components.robovac_mqtt.coordinator.async_dispatcher_send"):
        await t2278._async_rerender_map()

    overlay = render.call_args.args[1]
    assert overlay.robot == shown
    assert overlay.robot_status == status


def test_docked_robot_forgets_the_pose_from_before_docking(t2278):
    """Otherwise it would look stranded as soon as it falls asleep in the dock."""
    t2278.data = VacuumState(activity="docked")
    t2278._robot_pixel = (30, 5)
    with patch(_CALL_LATER):
        t2278._apply_tuya_cloud_map(
            TuyaCloudMapSnapshot(map_data=t2278._map_data, docks=[(0, 0, 0)])
        )
    assert t2278._robot_pixel == t2278._dock_pixel == (20, 20)
