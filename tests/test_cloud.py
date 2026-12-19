"""Unit tests for the cloud login module."""

import asyncio
import logging
import unittest.mock
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.robovac_mqtt.api import cloud as cloud_mod
from custom_components.robovac_mqtt.api.cloud import EufyLogin, EufyLoginError
from custom_components.robovac_mqtt.api.tuya_cloud import TuyaCloudError


def _make_login(
    mqtt_credentials=None,
    eufy_api_devices=None,
) -> EufyLogin:
    """Create an EufyLogin with a mocked eufyApi."""
    with patch(
        "custom_components.robovac_mqtt.api.cloud.EufyHTTPClient", autospec=True
    ):
        login = EufyLogin("user@example.com", "password123", "open-udid", websession=MagicMock())
    login.eufyApi = MagicMock()
    login.eufyApi.login = AsyncMock(
        return_value={"mqtt": {"endpoint": "mqtt.example.com"}}
    )
    login.eufyApi.get_device_list = AsyncMock(return_value=[])
    login.eufyApi.get_cloud_device_list = AsyncMock(return_value=[])
    if mqtt_credentials is not None:
        login.mqtt_credentials = mqtt_credentials
    if eufy_api_devices is not None:
        login.eufy_api_devices = eufy_api_devices
    return login


@pytest.mark.asyncio
async def test_check_login_uses_mqtt_credentials():
    """When mqtt_credentials is None, checkLogin() calls login().
    When mqtt_credentials is already set, checkLogin() does NOT call login()."""
    login = _make_login(mqtt_credentials=None)

    await login.checkLogin()
    login.eufyApi.login.assert_called_once()

    # Reset and set credentials
    login.eufyApi.login.reset_mock()
    login.mqtt_credentials = {"endpoint": "mqtt.example.com"}

    await login.checkLogin()
    login.eufyApi.login.assert_not_called()


def test_check_api_type_novel():
    """checkApiType returns 'novel' when DPS contains a known key (e.g. '153')."""
    assert EufyLogin.checkApiType({"153": "some_value"}) == "novel"


def test_check_api_type_legacy():
    """checkApiType returns 'legacy' when DPS contains no known keys."""
    assert EufyLogin.checkApiType({"999": "value"}) == "legacy"


def test_check_api_type_scalar():
    """Scalar (Tuya, e.g. G50) devices reuse protobuf DPS numbers with int values.

    A key-presence check would misclassify these as 'novel'; value-shape
    classification must return 'scalar'.
    """
    # Real G50 snapshot shape: 153/154 present as plain ints
    assert EufyLogin.checkApiType({"153": 0, "154": 2, "104": 86}) == "scalar"
    # 154 int alone
    assert EufyLogin.checkApiType({"154": 2}) == "scalar"
    # Numeric strings are scalar too
    assert EufyLogin.checkApiType({"154": "2"}) == "scalar"
    # Scalar-only state DPS 15 is a positive signal
    assert EufyLogin.checkApiType({"15": 5}) == "scalar"
    # Genuine protobuf base64 stays novel even alongside scalar-looking keys
    assert EufyLogin.checkApiType({"153": "CgYIBRABGAU="}) == "novel"


def test_find_model_found():
    """findModel returns device info with invalid=False for a known device."""
    login = _make_login(
        eufy_api_devices=[
            {
                "id": "DEV001",
                "product": {"product_code": "T2261", "name": "X8 Pro"},
                "alias_name": "Living Room Vacuum",
                "device_model": "T2261",
            }
        ]
    )

    result = login.findModel("DEV001")

    assert result["deviceId"] == "DEV001"
    assert result["deviceModel"] == "T2261"
    assert result["deviceName"] == "Living Room Vacuum"
    assert result["invalid"] is False


def test_find_model_not_found():
    """findModel returns invalid=True and empty strings for unknown device."""
    login = _make_login(eufy_api_devices=[])

    result = login.findModel("UNKNOWN")

    assert result["deviceId"] == "UNKNOWN"
    assert result["deviceModel"] == ""
    assert result["deviceName"] == ""
    assert result["invalid"] is True


def test_find_model_empty_product_code():
    """When product_code is empty, findModel falls back to device_model."""
    login = _make_login(
        eufy_api_devices=[
            {
                "id": "DEV002",
                "product": {"product_code": "", "name": "Some Vacuum"},
                "alias_name": "Kitchen Vacuum",
                "device_model": "T2210",
            }
        ]
    )

    result = login.findModel("DEV002")

    assert result["deviceModel"] == "T2210"
    assert result["deviceName"] == "Kitchen Vacuum"
    assert result["invalid"] is False


def test_find_model_aiot_fallback_when_v2_empty():
    """When V2 device list is empty, fall back to AIOT data from get_device_list.

    Reproduces the bug where accounts that only have devices registered through
    the modern Eufy Clean app (not the legacy EufyHome app) get an empty V2
    device list, causing every AIOT device to be marked invalid and filtered
    out — leaving the integration with zero discovered vacuums.
    """
    login = _make_login(eufy_api_devices=[])

    aiot_device = {
        "device_sn": "ACN4A00F46300847",
        "device_model": "T2081",
        "device_name": "Robovac",
        "alias_name": None,
    }
    result = login.findModel("ACN4A00F46300847", aiot_device=aiot_device)

    assert result["deviceId"] == "ACN4A00F46300847"
    assert result["deviceModel"] == "T2081"
    assert result["deviceName"] == "Robovac"
    assert result["invalid"] is False


def test_find_model_aiot_fallback_prefers_alias_name():
    """The AIOT fallback prefers alias_name (user-set) over device_name."""
    login = _make_login(eufy_api_devices=[])

    aiot_device = {
        "device_sn": "DEV003",
        "device_model": "T2080",
        "device_name": "Robovac",
        "alias_name": "Upstairs Vacuum",
    }
    result = login.findModel("DEV003", aiot_device=aiot_device)

    assert result["deviceName"] == "Upstairs Vacuum"


def test_find_model_aiot_fallback_invalid_without_model():
    """When neither V2 nor AIOT supply a model code, the device stays invalid."""
    login = _make_login(eufy_api_devices=[])

    aiot_device = {
        "device_sn": "DEV004",
        "device_model": "",
        "device_name": "Mystery Device",
    }
    result = login.findModel("DEV004", aiot_device=aiot_device)

    assert result["deviceModel"] == ""
    assert result["invalid"] is True


def test_find_model_v2_takes_precedence_over_aiot(caplog):
    """When V2 has the device, its richer metadata wins over the AIOT fallback.

    The raw model codes are debug-logged, so a collapsed variant shows (#107).
    """
    login = _make_login(
        eufy_api_devices=[
            {
                "id": "DEV005",
                "product": {"product_code": "T2261xx", "name": "X8 Pro"},
                "alias_name": "From V2",
                "device_model": "T2261",
            }
        ]
    )

    aiot_device = {
        "device_sn": "DEV005",
        "device_model": "T2081",
        "device_name": "From AIOT",
    }
    with caplog.at_level(logging.DEBUG):
        result = login.findModel("DEV005", aiot_device=aiot_device)

    assert result["deviceModel"] == "T2261"
    assert result["deviceName"] == "From V2"
    assert result["deviceModelName"] == "X8 Pro"
    assert (
        "Device DEV005: raw model codes: V2 product_code='T2261xx', "
        "V2 device_model='T2261', AIOT device_model='T2081'"
    ) in caplog.text


def test_find_model_six_char_product_code():
    """findModel preserves full product code for 6-char codes like T2080A (S1 Pro)."""
    login = _make_login(
        eufy_api_devices=[
            {
                "id": "DEV003",
                "product": {"product_code": "T2080A", "name": "S1 Pro"},
                "alias_name": "S1 Pro Vacuum",
                "device_model": "T2080A",
            }
        ]
    )

    result = login.findModel("DEV003")

    assert result["deviceModel"] == "T2080A"


def test_find_model_truncation_fallback():
    """findModel falls back to first 5 chars if full code is not in EUFY_CLEAN_DEVICES."""
    login = _make_login(
        eufy_api_devices=[
            {
                "id": "DEV004",
                "product": {"product_code": "T2261X", "name": "X8 Pro Variant"},
                "alias_name": "Hallway Vacuum",
                "device_model": "T2261X",
            }
        ]
    )

    result = login.findModel("DEV004")

    # T2261X not in EUFY_CLEAN_DEVICES, but T2261 is -> falls back to T2261
    assert result["deviceModel"] == "T2261"
    assert result["deviceName"] == "Hallway Vacuum"
    assert result["invalid"] is False


# ── Tuya Cloud login ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_tuya_login_eu_success():
    """tuya_login succeeds on EU region."""
    login = _make_login()
    login._eufy_user_id = "test_user_123"

    with patch(
        "custom_components.robovac_mqtt.api.cloud.TuyaCloudClient"
    ) as MockClient:
        mock_instance = MockClient.return_value
        mock_instance.login = AsyncMock(return_value="session_id")

        await login.tuya_login()

    assert login.tuya_client is mock_instance
    MockClient.assert_called_once_with("EU", websession=unittest.mock.ANY)


@pytest.mark.asyncio
async def test_tuya_login_eu_fails_us_succeeds():
    """tuya_login falls back to US when EU fails."""
    login = _make_login()
    login._eufy_user_id = "test_user_123"

    call_count = 0

    def make_client(region, **kwargs):
        nonlocal call_count
        call_count += 1
        mock = MagicMock()
        if region == "EU":
            mock.login = AsyncMock(side_effect=TuyaCloudError("ERR", "EU failed"))
        else:
            mock.login = AsyncMock(return_value="us_session")
        return mock

    with patch(
        "custom_components.robovac_mqtt.api.cloud.TuyaCloudClient",
        side_effect=make_client,
    ):
        await login.tuya_login()

    assert login.tuya_client is not None
    assert call_count == 2


@pytest.mark.asyncio
async def test_tuya_login_skips_without_user_id():
    """tuya_login does nothing when no Eufy user_id is available."""
    login = _make_login()
    login._eufy_user_id = None

    await login.tuya_login()

    assert login.tuya_client is None


@pytest.mark.asyncio
async def test_login_stores_user_id():
    """login() should store the Eufy user_id from the session."""
    login = _make_login()
    login.eufyApi.login = AsyncMock(
        return_value={
            "mqtt": {"endpoint": "mqtt.example.com"},
            "session": {"user_id": "eu_123", "access_token": "tok"},
        }
    )

    await login.login({"mqtt": True})

    assert login._eufy_user_id == "eu_123"


# ── Cloud device discovery ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_cloud_devices_populates_list():
    """getCloudDevices should find devices not in MQTT list."""
    login = _make_login(
        eufy_api_devices=[
            {
                "id": "cloud_dev_1",
                "product": {"product_code": "T2210xxx", "name": "G30"},
                "alias_name": "Cloud Vacuum",
                "device_model": "T2210",
            }
        ]
    )
    login.mqtt_devices = [
        {"deviceId": "mqtt_dev_1", "deviceName": "MQTT Vacuum"}
    ]

    mock_tuya = MagicMock()
    mock_tuya.get_device_list = AsyncMock(
        return_value=[
            {"devId": "cloud_dev_1", "dps": {"15": "Running", "104": 80}},
        ]
    )
    login.tuya_client = mock_tuya

    await login.getCloudDevices()

    assert len(login.cloud_devices) == 1
    assert login.cloud_devices[0]["deviceId"] == "cloud_dev_1"
    assert login.cloud_devices[0]["mqtt"] is False


@pytest.mark.asyncio
async def test_get_cloud_devices_skips_mqtt_duplicates():
    """Devices already in MQTT list should be excluded from cloud list."""
    login = _make_login(
        eufy_api_devices=[
            {
                "id": "shared_dev",
                "product": {"product_code": "T2261xxx", "name": "X8"},
                "alias_name": "Shared Vacuum",
                "device_model": "T2261",
            }
        ]
    )
    login.mqtt_devices = [
        {"deviceId": "shared_dev", "deviceName": "Shared Vacuum"}
    ]

    mock_tuya = MagicMock()
    mock_tuya.get_device_list = AsyncMock(
        return_value=[
            {"devId": "shared_dev", "dps": {"153": "something"}},
        ]
    )
    login.tuya_client = mock_tuya

    await login.getCloudDevices()

    assert len(login.cloud_devices) == 0


@pytest.mark.asyncio
async def test_get_cloud_devices_skips_invalid_models():
    """Cloud devices not in eufy_api_devices should be skipped."""
    login = _make_login(eufy_api_devices=[])
    login.mqtt_devices = []

    mock_tuya = MagicMock()
    mock_tuya.get_device_list = AsyncMock(
        return_value=[{"devId": "unknown_dev", "dps": {"15": "Running"}}]
    )
    login.tuya_client = mock_tuya

    await login.getCloudDevices()

    assert len(login.cloud_devices) == 0


@pytest.mark.asyncio
async def test_get_cloud_devices_no_tuya_client():
    """getCloudDevices does nothing when tuya_client is None."""
    login = _make_login()
    login.tuya_client = None

    await login.getCloudDevices()

    assert len(login.cloud_devices) == 0


# ── Cloud device polling and commands ───────────────────────────────


@pytest.mark.asyncio
async def test_get_cloud_device_delegates_to_tuya():
    """getCloudDevice should call tuya_client.get_device."""
    login = _make_login()
    mock_tuya = MagicMock()
    mock_tuya.get_device = AsyncMock(return_value={"15": "Charging", "104": 100})
    login.tuya_client = mock_tuya

    result = await login.getCloudDevice("dev_123")

    assert result == {"15": "Charging", "104": 100}
    mock_tuya.get_device.assert_called_once_with("dev_123")


@pytest.mark.asyncio
async def test_send_cloud_command_delegates_to_tuya():
    """sendCloudCommand should call tuya_client.send_command."""
    login = _make_login()
    mock_tuya = MagicMock()
    mock_tuya.send_command = AsyncMock()
    login.tuya_client = mock_tuya

    await login.sendCloudCommand("dev_123", {"2": True})

    mock_tuya.send_command.assert_called_once_with("dev_123", {"2": True})


@pytest.mark.asyncio
async def test_get_cloud_device_no_tuya_client():
    """getCloudDevice returns None when no Tuya client."""
    login = _make_login()
    login.tuya_client = None

    result = await login.getCloudDevice("dev_123")

    assert result is None


# ── Cloud re-login on SID expiration ──────────────────────────────


@pytest.mark.asyncio
async def test_get_cloud_device_relogins_on_failure():
    """getCloudDevice should re-login and retry on TuyaCloudError."""
    login = _make_login()
    login._eufy_user_id = "test_user"
    mock_tuya = MagicMock()
    # First call fails, second (after re-login) succeeds
    mock_tuya.get_device = AsyncMock(
        side_effect=[
            TuyaCloudError("EXPIRED", "Session expired"),
            {"15": "Running", "104": 50},
        ]
    )
    mock_tuya.sid = "old_sid"
    login.tuya_client = mock_tuya

    with patch.object(login, "tuya_login", new_callable=AsyncMock) as mock_relogin:
        result = await login.getCloudDevice("dev_123")

    mock_relogin.assert_called_once()
    assert result == {"15": "Running", "104": 50}
    assert mock_tuya.get_device.call_count == 2


@pytest.mark.asyncio
async def test_get_cloud_device_relogin_also_fails():
    """getCloudDevice returns None when re-login also fails."""
    login = _make_login()
    login._eufy_user_id = "test_user"
    mock_tuya = MagicMock()
    mock_tuya.get_device = AsyncMock(
        side_effect=TuyaCloudError("EXPIRED", "Session expired")
    )
    mock_tuya.sid = "old_sid"
    login.tuya_client = mock_tuya

    with patch.object(
        login, "tuya_login", new_callable=AsyncMock,
        side_effect=TuyaCloudError("LOGIN_FAIL", "Bad credentials"),
    ):
        result = await login.getCloudDevice("dev_123")

    assert result is None


@pytest.mark.asyncio
async def test_send_cloud_command_relogins_on_failure():
    """sendCloudCommand should re-login and retry on TuyaCloudError."""
    login = _make_login()
    login._eufy_user_id = "test_user"
    mock_tuya = MagicMock()
    # First call fails, second (after re-login) succeeds
    mock_tuya.send_command = AsyncMock(
        side_effect=[TuyaCloudError("EXPIRED", "Session expired"), None]
    )
    mock_tuya.sid = "old_sid"
    login.tuya_client = mock_tuya

    with patch.object(login, "tuya_login", new_callable=AsyncMock) as mock_relogin:
        await login.sendCloudCommand("dev_123", {"2": True})

    mock_relogin.assert_called_once()
    assert mock_tuya.send_command.call_count == 2


@pytest.mark.asyncio
async def test_send_cloud_command_relogin_also_fails():
    """sendCloudCommand raises EufyLoginError when re-login also fails."""
    login = _make_login()
    login._eufy_user_id = "test_user"
    mock_tuya = MagicMock()
    mock_tuya.send_command = AsyncMock(
        side_effect=TuyaCloudError("EXPIRED", "Session expired")
    )
    mock_tuya.sid = "old_sid"
    login.tuya_client = mock_tuya

    with patch.object(
        login, "tuya_login", new_callable=AsyncMock,
        side_effect=TuyaCloudError("LOGIN_FAIL", "Bad credentials"),
    ):
        with pytest.raises(EufyLoginError, match="Failed to send cloud command"):
            await login.sendCloudCommand("dev_123", {"2": True})


# ── AIOT-empty device reconstruction (PR #122 unified-app login) ─────


@pytest.mark.asyncio
async def test_get_devices_constructs_from_cloud_when_aiot_empty():
    """Unified-app (v2) accounts return an empty AIOT device list; getDevices
    must reconstruct entries from the cloud device list so MQTT setup still
    discovers the device (regression guard for PR #122)."""
    login = _make_login()
    login.eufyApi.get_cloud_device_list = AsyncMock(
        return_value=[
            {
                "id": "cloud_only_dev",
                "product": {"product_code": "T2080A", "name": "S1 Pro"},
                "alias_name": "S1 Pro",
                "device_model": "T2080A",
            }
        ]
    )
    login.eufyApi.get_device_list = AsyncMock(return_value=[])  # AIOT empty

    await login.getDevices()

    assert len(login.mqtt_devices) == 1
    dev = login.mqtt_devices[0]
    assert dev["deviceId"] == "cloud_only_dev"
    assert dev["deviceModel"] == "T2080A"
    # Reconstructed entries carry an empty dps -> classified legacy.
    assert dev["apiType"] == "legacy"


# The scale that became a vacuum in #121; its appliance, when sent, is "Scale".
_SCALE_PRODUCT = {"product_code": "eufy T9149", "name": "Smart Scale P2 Pro"}


@pytest.mark.parametrize(
    ("scale_product", "vacuum_product"),
    [
        pytest.param(
            {**_SCALE_PRODUCT, "appliance": "Scale"},
            {"product_code": "T2351", "name": "X10 Pro Omni", "appliance": "Cleaning"},
            id="appliance",
        ),
        pytest.param(
            _SCALE_PRODUCT,
            {"product_code": "T2351", "name": "X10 Pro Omni"},
            id="no-appliance",
        ),
        # A cleaning appliance whose model code is not in EUFY_CLEAN_DEVICES.
        pytest.param(
            {**_SCALE_PRODUCT, "appliance": "Scale"},
            {"product_code": "T2999", "name": "New Robovac", "appliance": "Cleaning"},
            id="appliance-unknown-model",
        ),
        # A record with "product": null is skipped, not a crash.
        pytest.param(
            None,
            {"product_code": "T2351", "name": "X10 Pro Omni", "appliance": "Cleaning"},
            id="product-null",
        ),
    ],
)
@pytest.mark.asyncio
async def test_get_devices_reconstructs_only_vacuums(scale_product, vacuum_product):
    """#121: the cloud list holds every eufy product on the account, so with an
    empty AIOT list only the robot vacuum is reconstructed — a smart scale must
    not become vacuum.smart_scale_p2_pro."""
    login = _make_login()
    cloud_list = [
        {"id": "scale_dev", "product": scale_product, "alias_name": "Scale"},
        {"id": "vacuum_dev", "product": vacuum_product, "alias_name": "Robovac"},
    ]
    login.eufyApi.get_cloud_device_list = AsyncMock(return_value=cloud_list)
    login.eufyApi.get_device_list = AsyncMock(return_value=[])  # AIOT empty

    await login.getDevices()

    assert [d["deviceId"] for d in login.mqtt_devices] == ["vacuum_dev"]
    assert login.mqtt_devices[0]["deviceModel"] == vacuum_product["product_code"]
    # Only the reconstruction is filtered: findModel() still matches Tuya
    # records against the full cloud list by id.
    assert login.eufy_api_devices == cloud_list


# ── Tuya-discovered device model resolution (issue #131) ─────────────


def test_find_model_tuya_fallback_by_product_id(monkeypatch):
    """A Tuya device whose devId isn't in the v2 list resolves via productId."""
    monkeypatch.setattr(cloud_mod, "TUYA_PRODUCT_MODELS", {"prod_s1pro": "T2080A"})
    login = _make_login(eufy_api_devices=[])

    result = login.findModel(
        "tuya_devid",
        tuya_device={"productId": "prod_s1pro", "localKey": "k", "name": "Vac"},
    )

    assert result["deviceModel"] == "T2080A"
    assert result["invalid"] is False


def test_find_model_tuya_fallback_name_embedded_code():
    """Falls back to a model code embedded in the Tuya device name."""
    login = _make_login(eufy_api_devices=[])

    result = login.findModel(
        "tuya_devid",
        tuya_device={"name": "Eufy S1 Pro T2080A", "localKey": "k"},
    )

    assert result["deviceModel"] == "T2080A"
    assert result["invalid"] is False


def test_find_model_tuya_unknown_model_but_localkey_kept():
    """A localKey-bearing device with an unresolvable model is kept, not skipped."""
    login = _make_login(eufy_api_devices=[])

    result = login.findModel(
        "tuya_devid",
        tuya_device={"productId": "unmapped", "localKey": "k", "name": "Mystery"},
    )

    assert result["deviceModel"] == ""
    assert result["invalid"] is False  # kept because a localKey is present


def test_find_model_tuya_no_model_no_localkey_invalid():
    """Without a resolvable model or a localKey, the Tuya device stays invalid."""
    login = _make_login(eufy_api_devices=[])

    result = login.findModel("tuya_devid", tuya_device={"name": "x"})

    assert result["invalid"] is True


@pytest.mark.asyncio
async def test_get_cloud_devices_keeps_localkey_device_with_unknown_model():
    """#131 regression: an S1-Pro-like device with a localKey but no v2 match
    is KEPT in cloud_devices (previously it was wrongly skipped)."""
    login = _make_login(eufy_api_devices=[])
    login.mqtt_devices = []

    mock_tuya = MagicMock()
    mock_tuya.get_device_list = AsyncMock(
        return_value=[
            {
                "devId": "s1pro_dev",
                "localKey": "secret_key",
                "name": "S1 Pro",
                "dps": {"15": "Running"},
            }
        ]
    )
    login.tuya_client = mock_tuya

    await login.getCloudDevices()

    assert len(login.cloud_devices) == 1
    dev = login.cloud_devices[0]
    assert dev["deviceId"] == "s1pro_dev"
    assert dev["local_key"] == "secret_key"
    assert dev["mqtt"] is False


def test_find_model_aiot_fallback_preserves_six_char_code():
    """AIOT fallback must resolve T2080A (S1 Pro), not truncate it to T2080 (S1)."""
    login = _make_login(eufy_api_devices=[])

    result = login.findModel(
        "DEVX",
        aiot_device={
            "device_sn": "DEVX",
            "device_model": "T2080A",
            "device_name": "S1 Pro",
        },
    )

    assert result["deviceModel"] == "T2080A"
    assert result["invalid"] is False


def test_resolve_tuya_model_name_token_requires_exact_match():
    """A name token sharing only a 5-char prefix must not false-match a model."""
    login = _make_login(eufy_api_devices=[])

    # 'T22610' starts with the known prefix 'T2261' but is not a real model.
    result = login.findModel(
        "tuya_devid",
        tuya_device={"name": "My T22610 device", "localKey": "k"},
    )

    # Kept (localKey present) but with NO wrongly-inferred model.
    assert result["deviceModel"] == ""
    assert result["invalid"] is False


# ── Tuya device vs reconstructed MQTT placeholder (issue #131 beta) ──


@pytest.mark.asyncio
async def test_tuya_device_supersedes_reconstructed_mqtt_placeholder():
    """#131: when AIOT is empty, the device reconstructed as a legacy-MQTT
    placeholder must be SUPERSEDED by the matching Tuya cloud device (carrying
    its localKey) so it uses the Tuya cloud/local path — not left stuck on the
    MQTT path the S1 Pro can't answer."""
    login = _make_login()
    # The home-api cloud list returns the S1 Pro; its id matches the Tuya devId
    # (both are Tuya-backed).
    login.eufyApi.get_cloud_device_list = AsyncMock(
        return_value=[
            {
                "id": "s1pro_dev",
                "product": {"product_code": "T2080A", "name": "S1 Pro"},
                "alias_name": "S1 Pro",
                "device_model": "T2080A",
            }
        ]
    )
    login.eufyApi.get_device_list = AsyncMock(return_value=[])  # AIOT empty

    await login.getDevices()
    # Reconstructed as a placeholder MQTT device.
    assert len(login.mqtt_devices) == 1
    assert login.mqtt_devices[0]["reconstructed"] is True

    mock_tuya = MagicMock()
    mock_tuya.get_device_list = AsyncMock(
        return_value=[
            {
                "devId": "s1pro_dev",
                "localKey": "secret",
                "name": "S1 Pro",
                "dps": {"15": "Running"},
            }
        ]
    )
    login.tuya_client = mock_tuya

    await login.getCloudDevices()

    # Placeholder gone; device is now a Tuya cloud device with its local key.
    assert not login.mqtt_devices
    assert len(login.cloud_devices) == 1
    dev = login.cloud_devices[0]
    assert dev["deviceId"] == "s1pro_dev"
    assert dev["deviceModel"] == "T2080A"
    assert dev["mqtt"] is False
    assert dev["local_key"] == "secret"
    # DPS 15 here is a status string ("Running") -> a Tuya Cloud legacy device,
    # not scalar; it must use the legacy parser/command builder.
    assert dev["apiType"] == "legacy"


@pytest.mark.asyncio
async def test_confirmed_mqtt_device_not_superseded_by_tuya_duplicate():
    """A genuine MQTT device (real AIOT dps, not reconstructed) keeps the MQTT
    push path even if Tuya Cloud also lists the same id."""
    login = _make_login(
        eufy_api_devices=[
            {
                "id": "x8_dev",
                "product": {"product_code": "T2261", "name": "X8 Pro"},
                "alias_name": "X8",
                "device_model": "T2261",
            }
        ]
    )
    login.eufyApi.get_cloud_device_list = AsyncMock(
        return_value=login.eufy_api_devices
    )
    # AIOT returns the device with real protobuf dps -> a confirmed MQTT device.
    login.eufyApi.get_device_list = AsyncMock(
        return_value=[{"device_sn": "x8_dev", "dps": {"153": "CgYIBRABGAU="}}]
    )

    await login.getDevices()
    assert len(login.mqtt_devices) == 1
    assert login.mqtt_devices[0].get("reconstructed") is False

    mock_tuya = MagicMock()
    mock_tuya.get_device_list = AsyncMock(
        return_value=[{"devId": "x8_dev", "localKey": "k", "dps": {}}]
    )
    login.tuya_client = mock_tuya

    await login.getCloudDevices()

    # MQTT (push) device kept; the Tuya duplicate is not added.
    assert len(login.mqtt_devices) == 1
    assert not login.cloud_devices


def test_check_api_type_dps15_string_is_legacy_int_is_scalar():
    """DPS 15 as a status string is a Tuya Cloud legacy device; as an int it is
    the scalar (G50) status."""
    # Tuya Cloud legacy (S1 Pro) reports a word status -> legacy.
    assert EufyLogin.checkApiType({"15": "Running"}) == "legacy"
    assert EufyLogin.checkApiType({"15": "Charging"}) == "legacy"
    # Scalar (G50) reports an int (or numeric string) status -> scalar.
    assert EufyLogin.checkApiType({"15": 5}) == "scalar"
    assert EufyLogin.checkApiType({"15": "5"}) == "scalar"


@pytest.mark.asyncio
async def test_tuya_duplicate_record_added_once():
    """A Tuya list that repeats the same devId must yield a single cloud device."""
    login = _make_login(eufy_api_devices=[])
    login.mqtt_devices = []
    mock_tuya = MagicMock()
    mock_tuya.get_device_list = AsyncMock(
        return_value=[
            {"devId": "dup_dev", "localKey": "k", "name": "S1 Pro", "dps": {}},
            {"devId": "dup_dev", "localKey": "k", "name": "S1 Pro", "dps": {}},
        ]
    )
    login.tuya_client = mock_tuya

    await login.getCloudDevices()

    assert len(login.cloud_devices) == 1
    assert login.cloud_devices[0]["deviceId"] == "dup_dev"


@pytest.mark.asyncio
async def test_tuya_supersedes_placeholder_on_id_mismatch_single_robot():
    """#131 edge: one reconstructed placeholder + one localKey Tuya device whose
    devId differs (Eufy cloud id != Tuya devId) is the same physical robot, so
    the placeholder is dropped — not left as a second coordinator."""
    login = _make_login()
    login.eufyApi.get_cloud_device_list = AsyncMock(
        return_value=[
            {
                "id": "eufy_id",  # Eufy cloud id
                "product": {"product_code": "T2080A", "name": "S1 Pro"},
                "alias_name": "S1 Pro",
                "device_model": "T2080A",
            }
        ]
    )
    login.eufyApi.get_device_list = AsyncMock(return_value=[])  # AIOT empty
    await login.getDevices()
    assert len(login.mqtt_devices) == 1  # reconstructed placeholder

    mock_tuya = MagicMock()
    mock_tuya.get_device_list = AsyncMock(
        return_value=[
            {"devId": "tuya_devid", "localKey": "k", "name": "S1 Pro", "dps": {}}
        ]
    )
    login.tuya_client = mock_tuya

    await login.getCloudDevices()

    # Placeholder dropped; only the Tuya cloud device remains (one robot).
    assert not login.mqtt_devices
    assert len(login.cloud_devices) == 1
    assert login.cloud_devices[0]["deviceId"] == "tuya_devid"
    assert login.cloud_devices[0]["local_key"] == "k"


# ── Non-vacuum Tuya products on the same account (issue #148) ────────

# The Tuya record from #148: "eufy S1200", most likely eufy's robot lawn mower.
_IGNORED_TUYA_RECORD = {
    "devId": "mower_devid",
    "productId": "zv0iudtdybehgecu",
    "localKey": "k",
    "name": "eufy S1200",
    "dps": {"153": "CgIIAQ==", "173": 1, "176": 0, "177": 0},
}
# Its own Eufy cloud record (same id as the Tuya devId). Listed as a cleaning
# appliance, it is reconstructed as a placeholder of its own.
_IGNORED_CLOUD_RECORD = {
    "id": "mower_devid",
    "product": {"name": "eufy S1200", "appliance": "Cleaning"},
}


@pytest.mark.asyncio
async def test_get_cloud_devices_skips_ignored_tuya_product():
    """#148: "eufy S1200" (most likely eufy's robot lawn mower) shares the Tuya
    home and carries a localKey, but is not a vacuum: it must not get a
    coordinator."""
    login = _make_login(eufy_api_devices=[])
    login.mqtt_devices = [
        {"deviceId": "x10_dev", "deviceName": "X10", "reconstructed": False}
    ]
    mock_tuya = MagicMock()
    mock_tuya.get_device_list = AsyncMock(return_value=[_IGNORED_TUYA_RECORD])
    login.tuya_client = mock_tuya

    await login.getCloudDevices()

    assert not login.cloud_devices
    assert [d["deviceId"] for d in login.mqtt_devices] == ["x10_dev"]


@pytest.mark.parametrize(
    "ignored_cloud_record",
    [
        pytest.param(None, id="devid-mismatch"),
        pytest.param(_IGNORED_CLOUD_RECORD, id="devid-match"),
    ],
)
@pytest.mark.asyncio
async def test_ignored_tuya_product_does_not_replace_reconstructed_placeholder(
    ignored_cloud_record,
):
    """#148: an ignored product must not count as "the single Tuya robot" and
    make getCloudDevices drop the account's reconstructed vacuum placeholder.
    A placeholder of its own is dropped instead."""
    login = _make_login()
    cloud_list = [
        {
            "id": "eufy_id",
            "product": {"product_code": "T2351", "name": "X10 Pro Omni"},
            "alias_name": "X10",
            "device_model": "T2351",
        }
    ]
    if ignored_cloud_record:
        cloud_list.append(ignored_cloud_record)
    login.eufyApi.get_cloud_device_list = AsyncMock(return_value=cloud_list)
    login.eufyApi.get_device_list = AsyncMock(return_value=[])  # AIOT empty
    await login.getDevices()
    assert [d["deviceId"] for d in login.mqtt_devices] == [r["id"] for r in cloud_list]
    assert all(d["reconstructed"] for d in login.mqtt_devices)

    mock_tuya = MagicMock()
    mock_tuya.get_device_list = AsyncMock(return_value=[_IGNORED_TUYA_RECORD])
    login.tuya_client = mock_tuya

    await login.getCloudDevices()

    assert not login.cloud_devices
    assert [d["deviceId"] for d in login.mqtt_devices] == ["eufy_id"]


@pytest.mark.asyncio
async def test_ignored_tuya_product_placeholder_drop_keeps_safety_net():
    """#148: dropping an ignored product's own placeholder is not a supersede,
    so the single-robot safety net still pairs the one vacuum placeholder with
    its Tuya device when their ids differ (#131)."""
    login = _make_login()
    login.eufyApi.get_cloud_device_list = AsyncMock(
        return_value=[
            {
                "id": "eufy_id",
                "product": {"product_code": "T2080A", "name": "S1 Pro"},
                "alias_name": "S1 Pro",
                "device_model": "T2080A",
            },
            _IGNORED_CLOUD_RECORD,
        ]
    )
    login.eufyApi.get_device_list = AsyncMock(return_value=[])  # AIOT empty
    await login.getDevices()
    assert len(login.mqtt_devices) == 2  # both reconstructed

    mock_tuya = MagicMock()
    mock_tuya.get_device_list = AsyncMock(
        return_value=[
            {"devId": "tuya_devid", "localKey": "k", "name": "S1 Pro", "dps": {}},
            _IGNORED_TUYA_RECORD,
        ]
    )
    login.tuya_client = mock_tuya

    await login.getCloudDevices()

    assert not login.mqtt_devices
    assert [d["deviceId"] for d in login.cloud_devices] == ["tuya_devid"]


@pytest.mark.asyncio
async def test_get_rtc_config_relogins_and_reads_the_new_client():
    """The RTC fetch must follow a re-login: a client captured at startup keeps a dead sid."""
    login = _make_login()
    old = MagicMock()
    old.sid = "old"
    old.get_rtc_config = AsyncMock(side_effect=TuyaCloudError("EXPIRED", "Session expired"))
    new = MagicMock()
    new.get_rtc_config = AsyncMock(return_value={"device_password": "pw"})
    login.tuya_client = old

    async def relogin():
        login.tuya_client = new

    with patch.object(login, "tuya_login", AsyncMock(side_effect=relogin)) as mock_relogin:
        assert await login.get_rtc_config("dev_123") == {"device_password": "pw"}

    mock_relogin.assert_awaited_once()
    assert old.sid is None
    new.get_rtc_config.assert_awaited_once_with("dev_123")
    # Later calls use the replacement without logging in again.
    mock_relogin.reset_mock()
    await login.get_rtc_config("dev_123")
    mock_relogin.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_rtc_config_raises_when_there_is_no_session():
    login = _make_login()
    login.tuya_client = None
    with pytest.raises(TuyaCloudError):
        await login.get_rtc_config("dev_123")


@pytest.mark.asyncio
async def test_get_media_detail_logs_in_once_for_concurrent_failures():
    """Channels failing together share one login; the old session stays usable until then."""
    login = _make_login()
    old = MagicMock(sid="old")
    old.get_media_detail = AsyncMock(side_effect=TuyaCloudError("EXPIRED", "Session expired"))
    new = MagicMock(sid="new")
    new.get_media_detail = AsyncMock(side_effect=lambda _dev, ch, **_kw: bytes([ch]))
    login.tuya_client = old

    async def relogin():
        assert old.sid == "old"
        await asyncio.sleep(0)
        login.tuya_client = new

    with patch.object(login, "tuya_login", AsyncMock(side_effect=relogin)) as mock_relogin:
        result = await asyncio.gather(
            login.get_media_detail("dev", 3), login.get_media_detail("dev", 7)
        )

    assert result == [b"\x03", b"\x07"]
    mock_relogin.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_media_detail_does_not_log_in_on_every_failing_poll():
    """A channel that keeps failing must not disturb the account's other Tuya robots."""
    login = _make_login()
    client = MagicMock(sid="sid")
    client.get_media_detail = AsyncMock(side_effect=TuyaCloudError("DENIED", "no"))
    login.tuya_client = client

    with patch.object(login, "tuya_login", AsyncMock()) as mock_relogin, patch.object(
        cloud_mod.time, "monotonic", return_value=1000.0
    ) as clock:
        for _ in range(5):
            with pytest.raises(TuyaCloudError, match="DENIED"):
                await login.get_media_detail("dev", 7)
        assert mock_relogin.await_count == 1
        assert client.sid == "sid"

        clock.return_value += cloud_mod._MEDIA_RELOGIN_INTERVAL
        with pytest.raises(TuyaCloudError, match="DENIED"):
            await login.get_media_detail("dev", 7)
        assert mock_relogin.await_count == 2


@pytest.mark.asyncio
async def test_get_media_detail_raises_when_there_is_no_session():
    login = _make_login()
    with pytest.raises(TuyaCloudError, match="NO_SESSION"):
        await login.get_media_detail("dev", 2)


@pytest.mark.asyncio
async def test_get_voice_packages_uses_the_eufy_session():
    login = _make_login()
    login.eufyApi.get_voice_packages = AsyncMock(return_value=[{"id": 1}])
    assert await login.get_voice_packages("dev") == [{"id": 1}]
    login.eufyApi.get_voice_packages.assert_awaited_once_with("dev")
