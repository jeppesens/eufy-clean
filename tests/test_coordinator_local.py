"""Coordinator tests for the local-Tuya transport path.

Complements test_coordinator.py which covers MQTT and cloud transports.
"""

# pylint: disable=redefined-outer-name

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.robovac_mqtt.api.local_tuya import LocalTuyaError
from custom_components.robovac_mqtt.coordinator import (
    _CLOUD_POLL_INTERVAL,
    EufyCleanCoordinator,
)


@pytest.fixture
def mock_hass():
    return MagicMock()


@pytest.fixture
def mock_login():
    login = MagicMock()
    login.openudid = "test_udid"
    login.checkLogin = AsyncMock()
    # No Tuya cloud session: the P2P map feed stays off unless a test opts in.
    login.tuya_client = None
    return login


def _device_info(connection_type: str | None = None, **extra) -> dict:
    base = {
        "deviceId": "testdeviceid0000000000",
        "deviceModel": "T2080A",
        "deviceName": "S1 Pro",
    }
    if connection_type is not None:
        base["connection_type"] = connection_type
    base.update(extra)
    return base


def test_connection_type_local_when_overridden(mock_hass, mock_login):
    """Explicit connection_type='local' from device_info overrides defaults."""
    info = _device_info(
        connection_type="local",
        local_key="k" * 16,
        local_host="192.168.1.50",
    )
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, info)
    assert coordinator.connection_type == "local"
    assert coordinator._local_key == "k" * 16
    assert coordinator._local_host == "192.168.1.50"
    # Local push: no polling interval should be set
    assert coordinator._base_poll_interval is None


def test_connection_type_falls_back_to_cloud_without_local_creds(
    mock_hass, mock_login
):
    """mqtt:False with no local creds → cloud polling."""
    info = _device_info(mqtt=False)
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, info)
    assert coordinator.connection_type == "cloud"


def test_connection_type_defaults_to_mqtt_when_unspecified(
    mock_hass, mock_login
):
    """Backward compatibility: mqtt key absent → mqtt (matches pre-PR behaviour)."""
    info = _device_info()  # no mqtt, no connection_type
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, info)
    assert coordinator.connection_type == "mqtt"


@pytest.mark.asyncio
async def test_initialize_local_falls_back_on_connect_failure(
    mock_hass, mock_login
):
    """If LocalTuyaClient.connect() raises, we should silently fall back to cloud."""
    info = _device_info(
        connection_type="local",
        local_key="k" * 16,
        local_host="192.168.1.50",
    )
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, info)
    coordinator.async_load_storage = AsyncMock()

    failing_client = MagicMock()
    failing_client.set_on_message = MagicMock()
    failing_client.connect = AsyncMock(side_effect=LocalTuyaError("no route"))

    with patch(
        "custom_components.robovac_mqtt.coordinator.LocalTuyaClient",
        return_value=failing_client,
    ):
        await coordinator.initialize()

    assert coordinator.connection_type == "cloud"
    assert coordinator.client is None  # local client should have been cleared
    # Polling must be re-armed for the cloud fallback to actually poll.
    assert coordinator._base_poll_interval == _CLOUD_POLL_INTERVAL
    assert coordinator.update_interval == _CLOUD_POLL_INTERVAL


@pytest.mark.asyncio
async def test_initialize_local_success_uses_local_client(
    mock_hass, mock_login
):
    """Successful local init should set up the LocalTuyaClient and not poll."""
    info = _device_info(
        connection_type="local",
        local_key="k" * 16,
        local_host="192.168.1.50",
    )
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, info)
    coordinator.async_load_storage = AsyncMock()

    fake_client = MagicMock()
    fake_client.set_on_message = MagicMock()
    fake_client.connect = AsyncMock()
    fake_client.send_command = AsyncMock()

    with patch(
        "custom_components.robovac_mqtt.coordinator.LocalTuyaClient",
        return_value=fake_client,
    ) as cls:
        await coordinator.initialize()

    cls.assert_called_once_with(
        device_id="testdeviceid0000000000",
        local_key="k" * 16,
        host="192.168.1.50",
        version=3.3,
    )
    fake_client.connect.assert_awaited_once()
    assert coordinator.client is fake_client
    assert coordinator.connection_type == "local"


@pytest.mark.asyncio
async def test_send_command_routes_to_local_client(mock_hass, mock_login):
    """async_send_command should hand off to LocalTuyaClient.send_command."""
    info = _device_info(
        connection_type="local",
        local_key="k" * 16,
        local_host="192.168.1.50",
    )
    coordinator = EufyCleanCoordinator(mock_hass, mock_login, info)

    fake_client = MagicMock()
    fake_client.send_command = AsyncMock()
    coordinator.client = fake_client

    await coordinator.async_send_command({"154": "BgoEIgIIAg=="})
    fake_client.send_command.assert_awaited_once_with({"154": "BgoEIgIIAg=="})


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "is_t2278"), [("T2278", True), ("T2080A", False)])
async def test_local_robots_start_their_own_map_source(
    mock_hass, mock_login, model, is_t2278
):
    """The T2278 fetches its map from Tuya Cloud; every other robot keeps the P2P feed."""
    mock_login.tuya_client = MagicMock()
    mock_hass.async_create_task = MagicMock()
    info = _device_info("local", local_key="k" * 16, local_host="192.168.1.50")
    coordinator = EufyCleanCoordinator(
        mock_hass, mock_login, {**info, "deviceModel": model}
    )
    coordinator.async_load_storage = AsyncMock()
    coordinator.async_refresh_tuya_cloud_map = MagicMock()
    coordinator._async_fetch_voice_packages = MagicMock()
    coordinator._start_p2p_feed = MagicMock()

    with patch(
        "custom_components.robovac_mqtt.coordinator.LocalTuyaClient",
        return_value=MagicMock(connect=AsyncMock()),
    ):
        await coordinator.initialize()

    assert coordinator.async_refresh_tuya_cloud_map.called is is_t2278
    assert coordinator._async_fetch_voice_packages.called is is_t2278
    assert coordinator._start_p2p_feed.called is not is_t2278
