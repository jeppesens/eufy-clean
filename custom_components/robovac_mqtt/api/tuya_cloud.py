"""Tuya Cloud API client for legacy Eufy devices.

Ported from the upstream martijnpoppen/eufy-clean TypeScript SDK
(src/lib/TuyaCloud.js + src/api/TuyaCloudApi.ts).

Uses HMAC-SHA256 request signing and RSA-encrypted loginEx flow.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import random
import string
import time
import uuid
from typing import Any

import aiohttp
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from ..const import (
    TUYA_API_ET_VERSION,
    TUYA_CERT_SIGN,
    TUYA_CLIENT_ID,
    TUYA_REGIONS,
    TUYA_SECRET,
    TUYA_SECRET2,
)

_LOGGER = logging.getLogger(__name__)

_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15)

# Fields included in the HMAC signature (order matters for sorting)
_SIGN_FIELDS = frozenset({
    "a", "v", "lat", "lon", "lang", "deviceId", "imei", "imsi",
    "appVersion", "ttid", "isH5", "h5Token", "os", "clientId",
    "postData", "time", "requestId", "n4h5", "sid", "sp", "et",
})

# AES key/iv used in loginEx password derivation (hardcoded in upstream)
_AES_KEY = bytes([36, 78, 109, 138, 86, 172, 135, 145, 36, 67, 45, 139, 108, 188, 162, 196])
_AES_IV = bytes([119, 36, 86, 242, 167, 102, 76, 243, 57, 44, 53, 151, 233, 62, 87, 71])


class TuyaCloudError(Exception):
    """Tuya Cloud API error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"Tuya API error {code}: {message}")
        self.code = code
        self.message = message


def _md5(data: str) -> str:
    """MD5 hash a string, return hex digest."""
    return hashlib.md5(data.encode()).hexdigest()


def _mobile_hash(data: str) -> str:
    """MD5 + character shuffle used by Tuya for postData signing.

    Rearranges MD5 hex digest: [8:16] + [0:8] + [24:32] + [16:24]
    """
    h = _md5(data)
    return h[8:16] + h[0:8] + h[24:32] + h[16:24]


def _hmac_sign(key: str, message: str) -> str:
    """HMAC-SHA256 sign a message."""
    return hmac.new(key.encode(), message.encode(), hashlib.sha256).hexdigest()


class TuyaCloudClient:
    """Async Tuya Cloud API client."""

    def __init__(
        self,
        region: str,
        websession: aiohttp.ClientSession,
    ) -> None:
        self.region = region
        self.endpoint = TUYA_REGIONS.get(region, TUYA_REGIONS["EU"])
        self.sid: str | None = None
        # Match upstream JS: randomize('a0', 44) — 44-char lowercase alphanumeric
        self._device_id = "".join(
            random.choices(string.ascii_lowercase + string.digits, k=44)
        )
        self._websession = websession
        self._hmac_key = f"{TUYA_CERT_SIGN}_{TUYA_SECRET2}_{TUYA_SECRET}"

    async def login(self, eufy_user_id: str) -> str:
        """Login via Tuya's loginEx flow using the Eufy user_id.

        1. Request a token + RSA public key
        2. Encrypt password using AES + RSA
        3. Authenticate and get session ID
        """
        uid = f"eh-{eufy_user_id}"
        # The uid alone is enough to log in (passwd is derived from it); never log it.
        _LOGGER.debug("Tuya login starting for region %s", self.region)

        # Step 1: Get token and RSA public key
        token_result = await self.request(
            "tuya.m.user.uid.token.create",
            data={"countryCode": self.region, "uid": uid},
            requires_sid=False,
        )

        public_key_n = token_result["publicKey"]
        exponent = int(token_result["exponent"])
        token = token_result["token"]
        _LOGGER.debug(
            "Tuya token received: publicKey length=%d, first8=%s, last8=%s, "
            "exponent=%d, is_hex=%s",
            len(public_key_n), public_key_n[:8], public_key_n[-8:],
            exponent, _is_hex(public_key_n),
        )

        # Step 2: Encrypt password
        encrypted_pass = _encrypt_password(uid, public_key_n, exponent)

        # Step 3: Login with encrypted password
        login_result = await self.request(
            "tuya.m.user.uid.password.login",
            data={
                "countryCode": self.region,
                "uid": uid,
                "createGroup": True,
                "passwd": encrypted_pass,
                "ifencrypt": 1,
                "options": {"group": 1},
                "token": token,
            },
            requires_sid=False,
        )

        # Handle region redirect
        domain = login_result.get("domain", {})
        mobile_api_url = domain.get("mobileApiUrl")
        if mobile_api_url and not self.endpoint.startswith(mobile_api_url):
            self.endpoint = mobile_api_url + "/api.json"
            self.region = domain.get("regionCode", self.region)
            _LOGGER.debug("Tuya redirected to region %s: %s", self.region, self.endpoint)

        self.sid = login_result["sid"]
        _LOGGER.debug("Tuya login successful, sid obtained for region %s", self.region)
        return login_result["sid"]

    async def request(
        self,
        action: str,
        data: dict[str, Any] | None = None,
        *,
        version: str = "1.0",
        requires_sid: bool = True,
        gid: str | None = None,
    ) -> Any:
        """Make a signed request to the Tuya Cloud API."""
        _LOGGER.debug("Tuya request: action=%s, requires_sid=%s", action, requires_sid)
        if requires_sid and not self.sid:
            raise TuyaCloudError("NO_SID", "Must call login() first")

        now = int(time.time())

        params: dict[str, Any] = {
            "a": action,
            "deviceId": self._device_id,
            "sdkVersion": "3.0.0cAnker",
            "os": "Android",
            "lang": "en",
            "appVersion": "3.8.5",
            "v": version,
            "clientId": TUYA_CLIENT_ID,
            "time": now,
            "et": TUYA_API_ET_VERSION,
            "ttid": "android",
            "appRnVersion": "5.11",
            "platform": "Android",
            "requestId": str(uuid.uuid4()),
        }

        if data is not None:
            params["postData"] = json.dumps(data, separators=(",", ":"))

        if gid is not None:
            params["gid"] = gid

        if requires_sid:
            params["sid"] = self.sid

        # Sign the request
        params["sign"] = self._sign(params)

        # Query parameters and signing inputs contain credentials; never log them.
        session = self._websession
        async with session.get(
            self.endpoint, params=params, timeout=_REQUEST_TIMEOUT
        ) as resp:
            body = await resp.json(content_type=None)

        if body.get("success") is False:
            error_code = body.get("errorCode", "UNKNOWN")
            error_msg = body.get("errorMsg", "Unknown error")
            _LOGGER.debug("Tuya API error: action=%s, code=%s, msg=%s", action, error_code, error_msg)
            raise TuyaCloudError(error_code, error_msg)

        _LOGGER.debug("Tuya request succeeded: action=%s", action)
        return body.get("result")

    async def get_device_list(self) -> list[dict[str, Any]]:
        """Fetch all devices from Tuya Cloud (groups + shared)."""
        groups = await self.request("tuya.m.location.list")
        all_devices: list[dict[str, Any]] = []

        for group in groups or []:
            gid = group.get("groupId")
            if not gid:
                continue

            devices = await self.request(
                "tuya.m.my.group.device.list", gid=gid
            )
            all_devices.extend(devices or [])
            _LOGGER.debug("Tuya group %s: %d devices", gid, len(devices or []))
            break  # Upstream only processes first group

        # Shared devices are account-level, not group-scoped
        shared = await self.request("tuya.m.my.shared.device.list")
        all_devices.extend(shared or [])

        _LOGGER.debug("Tuya get_device_list: total %d devices", len(all_devices))
        return all_devices

    async def get_rtc_config(self, device_id: str) -> dict[str, Any] | None:
        """Fetch the P2P/RTC config for one device.

        Returns ``{"device_password", "ice_config", "session"}`` where
        ``ice_config`` holds the offer's ``token`` (the ICE servers), ``tcp_token``
        and ``log``. The conversation-0 credential is derived from
        ``device_password``; the ICE servers are required for the device to gather
        its host candidate.

        ``session`` is the pre-session the cloud has just reserved on the robot
        (``sessionId``, ICE credentials, AES key, ``uid``). **Every call reserves a
        slot on the robot for about ten hours and it is only released by using it**:
        a session that does not adopt it leaves the slot taken, and enough of those
        make the robot refuse every session. So fetch only when a session is about
        to be opened, and open it with this ``session``.
        """
        result = await self.request("m.ipc.v4.rtc.config.get", {"devId": device_id}, version="1.0")
        if not result:
            return None
        p2p = result.get("p2pConfig", {}) or {}
        return {
            "device_password": result.get("password", ""),
            "ice_config": {
                "token": p2p.get("ices", []),
                "tcp_token": p2p.get("tcpRelay", {}),
                "log": p2p.get("log", {}),
            },
            "session": p2p.get("session") or {},
        }

    async def get_media_detail(
        self,
        device_id: str,
        map_id: int | str,
        sub_record_id: str = "1",
    ) -> bytes:
        """Fetch paginated hex chunks from ``tuya.m.device.media.detail`` v3.0.

        Returns the hex-decoded concatenation of ``dataList``, or ``b""`` when
        the channel has no data.
        """
        start = "0"
        hex_parts: list[str] = []
        for _ in range(32):
            result = await self.request(
                "tuya.m.device.media.detail",
                data={
                    "devId": device_id,
                    "mapId": str(map_id),
                    "start": start,
                    "size": 3000,
                    "datatype": "0",
                    "subRecordId": sub_record_id,
                },
                version="3.0",
            )
            if not result:
                break
            for item in result.get("dataList") or []:
                if item:
                    hex_parts.append(str(item))
            if not result.get("hasNext"):
                break
            next_start = str(result.get("startRow") or "")
            if not next_start or next_start == start:
                break
            start = next_start
        else:
            _LOGGER.warning(
                "Tuya media detail %s/%s reached 32-page pagination cap; payload may be truncated",
                device_id,
                map_id,
            )
        joined = "".join(hex_parts).strip()
        return bytes.fromhex(joined) if joined else b""

    async def get_device(self, device_id: str) -> dict[str, Any] | None:
        """Poll a single device's state (DPS) from Tuya Cloud."""
        devices = await self.get_device_list()
        for device in devices:
            if device.get("devId") == device_id:
                dps = device.get("dps", {})
                _LOGGER.debug("Tuya get_device %s: found, %d DPS keys", device_id, len(dps))
                return dps
        _LOGGER.debug("Tuya get_device %s: not found in %d devices", device_id, len(devices))
        return None

    async def send_command(
        self, device_id: str, dps: dict[str, Any]
    ) -> None:
        """Send a DPS command to a device via Tuya Cloud."""
        _LOGGER.debug("Tuya send_command to %s: %s", device_id, dps)
        await self.request(
            "tuya.m.device.dp.publish",
            data={"dps": dps, "devId": device_id, "gwId": device_id},
        )

    def _sign(self, params: dict[str, Any]) -> str:
        """Build HMAC-SHA256 signature for request parameters."""
        sorted_keys = sorted(params.keys())
        parts: list[str] = []

        for key in sorted_keys:
            if key not in _SIGN_FIELDS or key == "sign":
                continue
            value = params.get(key)
            if value is None or value == "":
                continue

            if key == "postData":
                parts.append(f"{key}={_mobile_hash(str(value))}")
            else:
                parts.append(f"{key}={value}")

        sign_str = "||".join(parts)
        return _hmac_sign(self._hmac_key, sign_str)


def _encrypt_password(uid: str, public_key_n: str, exponent: int) -> str:
    """Encrypt password for Tuya loginEx using AES-CBC + RSA.

    1. AES-128-CBC encrypt the uid (zero-padded to 16-byte boundary)
    2. MD5 the uppercase hex of the encrypted uid
    3. RSA encrypt that MD5 with the server's public key
    """
    # AES-128-CBC encrypt uid
    padded_len = 16 * math.ceil(len(uid) / 16)
    padded_uid = uid.rjust(padded_len, "0")

    cipher = Cipher(
        algorithms.AES(_AES_KEY),
        modes.CBC(_AES_IV),
        backend=default_backend(),
    )
    encryptor = cipher.encryptor()
    encrypted = encryptor.update(padded_uid.encode()) + encryptor.finalize()
    encrypted_hex = encrypted.hex().upper()

    # MD5 the encrypted hex
    password_md5 = _md5(encrypted_hex)

    # RSA encrypt with public key (no padding, raw RSA)
    is_hex = _is_hex(public_key_n)
    n = int(public_key_n, 16) if is_hex else int(public_key_n)
    e = exponent

    # Raw RSA: m^e mod n
    m = int.from_bytes(password_md5.encode(), "big")
    c = pow(m, e, n)

    # Convert to hex, zero-padded to key size.
    # For hex keys: use the hex string length to preserve leading zeros (upstream behavior)
    # For decimal keys: calculate size from the modulus bit length
    if is_hex:
        key_size = len(public_key_n) // 2
    else:
        # Decimal key: use bit length of n to determine byte size
        key_size = (n.bit_length() + 7) // 8

    return c.to_bytes(key_size, "big").hex()


def _is_hex(s: str) -> bool:
    """Check if a string is a hex number (contains a-f/A-F characters)."""
    # A string is hex if it contains hex digits beyond 0-9
    # Pure decimal strings should return False
    return bool(set(s.lower()) & set('abcdef'))
