from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import time
from dataclasses import replace
from datetime import timedelta
from functools import partial
from typing import Any

from homeassistant.components.persistent_notification import (
    async_create as pn_async_create,
)
from homeassistant.components.persistent_notification import (
    async_dismiss as pn_async_dismiss,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import (
    CONNECTION_NETWORK_MAC,
    DeviceInfo,
    format_mac,
)
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api.client import EufyCleanClient
from .api.cloud import EufyLogin
from .api.commands import build_command
from .api.legacy_commands import build_legacy_command
from .api.legacy_parser import update_state_legacy
from .api.local_tuya import LocalTuyaClient, LocalTuyaError
from .api.map_render import MapOverlay, render_map
from .api.map_stream import (
    MapData,
    parse_biz_protocol41,
    try_decode_as_dynamic_data,
    try_extract_map_data,
    try_extract_map_description,
)
from .api.p2p.mapdata import CHANGED_MAP, CHANGED_POSE, CHANGED_ROOMS, CHANGED_ZONES
from .api.p2p.mapimage import build_map_data, build_overlay, world_to_grid
from .api.parser import update_state
from .api.tuya_map import (
    TuyaCloudMapSnapshot,
    decode_tuya_cloud_map,
    fetch_tuya_cloud_map_channels,
    fetch_tuya_cloud_path,
    fetch_tuya_cloud_pose,
)
from .const import (
    CONF_MAP_MAX_PX,
    CONF_NOTIFY_DESKTOP,
    CONF_NOTIFY_MOBILE_SERVICE,
    CONF_ROBOT_STYLE,
    DEFAULT_MAP_MAX_PX,
    DEFAULT_NOTIFY_DESKTOP,
    DEFAULT_NOTIFY_MOBILE_SERVICE,
    DEFAULT_ROBOT_STYLE,
    DOMAIN,
    WORK_STATE_REMOTE_CTRL,
    is_s1_pro,
    uses_tuya_cloud_map,
)
from .errors import screen_error_code
from .models import VacuumState
from .p2p_map import P2PMapFeed
from .video_stream import RobotVideo

_LOGGER = logging.getLogger(__name__)

_CLOUD_POLL_INTERVAL = timedelta(seconds=30)
_MAX_BACKOFF_INTERVAL = timedelta(minutes=5)
_FAILURE_THRESHOLD = 5  # Raise UpdateFailed after this many consecutive failures
_TUYA_CLOUD_MAP_IDLE_INTERVAL = 3600.0
_TUYA_CLOUD_POSE_POLL_INTERVAL = 5.0
# An idle robot further than this from its dock is stranded, not asleep in it.
_DOCK_RADIUS_CM = 75


def _px_dist(a: tuple[int, int], b: tuple[int, int]) -> float:
    """Euclidean distance between two pixel coords."""
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5


class EufyCleanCoordinator(DataUpdateCoordinator[VacuumState]):
    """Coordinator to manage Eufy Clean device connection and state."""

    def __init__(
        self,
        hass: HomeAssistant,
        eufy_login: EufyLogin,
        device_info: dict[str, Any],
        config_entry: ConfigEntry | None = None,
    ) -> None:
        """Initialize coordinator."""
        self.entry_id = config_entry.entry_id if config_entry else ""
        self.device_id = device_info["deviceId"]
        self.device_model = device_info["deviceModel"]
        # DPS protocol ("novel" protobuf / "scalar" Tuya-int / "legacy"),
        # classified cloud-side by EufyLogin.checkApiType from the initial
        # snapshot. Determines both the parser and the command builder.
        self.api_type: str = device_info.get("apiType", "novel")
        self.device_name = device_info["deviceName"]
        self.serial_number = device_info.get("deviceId")  # Usually deviceId is SN
        self.firmware_version = device_info.get("softVersion")
        self.eufy_login = eufy_login

        # Connection type determines transport. Three options:
        #   "mqtt"  — Anker AIOT MQTT (push, novel devices on the new Eufy app)
        #   "local" — direct Tuya LAN socket (push, requires local_key + LAN reachability)
        #   "cloud" — Tuya Cloud REST polling (legacy / fallback)
        # Preserve historical default: mqtt-unspecified means mqtt (so MQTT
        # devices, and tests that don't set the field, behave as before).
        if device_info.get("connection_type"):
            self.connection_type: str = device_info["connection_type"]
        elif device_info.get("mqtt", True):
            self.connection_type = "mqtt"
        else:
            self.connection_type = "cloud"

        # Local Tuya credentials (only populated when connection_type=="local")
        self._local_key: str | None = device_info.get("local_key")
        self._local_host: str | None = device_info.get("local_host")
        self._local_version: float = float(device_info.get("local_version", 3.3))
        # Manual room ID -> name overrides for transports that can't deliver
        # the room list from the device (Tuya cloud / local Tuya). Empty dict
        # = no overrides, RoomSelectEntity falls back to P2P-derived names.
        self.room_name_overrides: dict[int, str] = dict(
            device_info.get("room_name_overrides") or {}
        )
        # Manual map-id override for room/zone clean commands. Needed on
        # devices whose UniversalData DPS reports the cloud map id while the
        # firmware only accepts the local map id (see CONF_MAP_ID in const.py).
        self.map_id_override: int | None = device_info.get("map_id_override")
        # Per-map overrides keyed by the map id the device reports.
        self.map_id_overrides: dict[int, int] = dict(
            device_info.get("map_id_overrides") or {}
        )

        update_interval = _CLOUD_POLL_INTERVAL if self.connection_type == "cloud" else None

        _LOGGER.debug(
            "Coordinator created: device=%s, model=%s, api_type=%s, connection=%s, poll=%s",
            self.device_id, self.device_model, self.api_type, self.connection_type, update_interval,
        )

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{self.device_name}",
            config_entry=config_entry,
            update_interval=update_interval,
        )

        self.client: EufyCleanClient | LocalTuyaClient | None = None
        self.data = VacuumState(device_model=self.device_model, api_type=self.api_type)
        self._consecutive_cloud_failures: int = 0
        self._base_poll_interval: timedelta | None = update_interval
        self._dock_idle_cancel: CALLBACK_TYPE | None = (
            None  # Timer for dock IDLE debounce
        )
        self._segment_update_cancel: CALLBACK_TYPE | None = (
            None  # Timer for segment updates debounce
        )
        self._pending_dock_status: str | None = None
        self.last_seen_segments: list[Any] | None = None
        # Discovered saved maps {cloud_mapid: name}, learned from MapDescription
        # frames on the biz/ stream and persisted; backs the Active Map selector.
        self.last_seen_maps: dict[int, str] = {}
        self._store = Store(hass, 1, f"{DOMAIN}.{self.device_id}")
        self._map_data_chan_id: int | None = None
        self._map_data: MapData | None = None
        self._robot_pixel: tuple[int, int] | None = None
        self._robot_heading: float | None = None
        self._current_room: tuple[int | None, str | None] = (None, None)
        self._robot_trail: list[tuple[int, int]] = []
        self._dock_pixel: tuple[int, int] | None = None
        self._dock_arrival_time: float | None = None
        self._last_robot_render: float = 0.0
        self.map_image: bytes | None = None
        self._render_task: asyncio.Task | None = None
        self._last_notified_error_code: int = 0
        self._last_map_save: float = 0.0
        # Live map/rooms/path over the local P2P channel (local Tuya robots only).
        self.p2p: P2PMapFeed | None = None
        self.video: RobotVideo | None = None
        self._p2p_render_cancel: CALLBACK_TYPE | None = None
        self._last_p2p_render: float = 0.0
        self._restore_p2p: dict[str, Any] | None = None
        self._last_tuya_map_fetch: float = 0.0
        self._tuya_map_fetching: bool = False
        self._tuya_map_refresh_pending: bool = False
        self._tuya_map_stopped = False
        self._tuya_pose_poll_cancel: CALLBACK_TYPE | None = None
        self._tuya_pose_fetching: bool = False
        self._tuya_path: list[tuple[int, int, int]] = []
        self.voice_catalog: dict[int, dict[str, Any]] = {}

        if dps := device_info.get("dps"):
            self.data, _ = self._parse_dps(dps)
            # Use the product name from the device itself (DPS 169) if the
            # cloud API only returned a generic placeholder like "Robovac".
            if self.data.product_name and self.device_name.lower() in (
                "robovac", "eufy robovac", ""
            ):
                self.device_name = self.data.product_name

    def _parse_dps(self, dps: dict[str, Any]) -> tuple[VacuumState, dict[str, Any]]:
        """Dispatch DPS parsing based on api_type.

        Novel (protobuf) and scalar (Tuya-int) DPS are both handled by
        update_state, which branches internally on state.api_type; legacy
        (Tuya Cloud plain-value) devices use the dedicated legacy parser.
        """
        if self.api_type == "legacy":
            return update_state_legacy(self.data, dps)
        return update_state(self.data, dps)

    def resolve_map_id(self) -> int:
        """Return the map id to use in room/zone clean commands.

        Priority: the user's override for the reported map, then their
        override for all maps (both from the options flow), then the last
        device-reported map id, then 1 (the firmware default for the first
        saved map). Before any map id is reported, a single per-map override
        is used instead of that 1. Overrides exist because some devices
        (T2080A) report their cloud map id, which room commands reject.
        """
        reported = self.data.map_id
        if reported in self.map_id_overrides:
            return self.map_id_overrides[reported]
        if self.map_id_overrides:
            # Warn even when the all-maps override applies: without an Active
            # Map sensor (Tuya transports) the log is the only place the user
            # sees which reported id needs a line.
            if reported:
                _LOGGER.warning(
                    "Map %s has no map id override; if room cleans fail, add a "
                    "'%s: <local id>' line to the device options",
                    reported,
                    reported,
                )
            else:
                _LOGGER.warning(
                    "No map id reported yet, so the per-map map id overrides "
                    "can't be matched"
                )
        if self.map_id_override:
            return self.map_id_override
        if not reported and len(self.map_id_overrides) == 1:
            # Nothing reported yet (e.g. just after setup): the user's only
            # per-map line is a better guess than the first-map default.
            return next(iter(self.map_id_overrides.values()))
        return reported or 1

    def build_device_command(self, command: str, **kwargs: Any) -> dict[str, Any]:
        """Build a DPS command dict appropriate for this device's API type.

        Legacy devices use the plain-value builder; novel and scalar devices
        share build_command, which branches internally on api_type and is passed
        the device model (unless the caller passes one) for per-model encodings
        such as the room order.
        """
        if self.api_type == "legacy":
            return build_legacy_command(command, **kwargs)
        kwargs.setdefault("model", self.device_model)
        return build_command(
            command, api_type=self.api_type, tuya_transport=self.tuya_transport, **kwargs
        )

    @property
    def tuya_transport(self) -> bool:
        """True for protobuf robots using the Tuya DP schema (S1 Pro, L60/T2278).

        Their Tuya DP schema types a few DPS differently from the MQTT robots:
        suction (158) is an enum string and BoostIQ is its own boolean DPS (159).
        """
        return (
            self.api_type == "novel"
            and self.connection_type in ("local", "cloud")
            and (is_s1_pro(self.device_model) or uses_tuya_cloud_map(self.device_model))
        )

    @property
    def uses_tuya_cloud_map(self) -> bool:
        """True when this device fetches its map via Tuya Cloud media.detail."""
        return (
            self.connection_type in ("cloud", "local")
            and uses_tuya_cloud_map(self.device_model)
            and self.eufy_login.tuya_client is not None
        )

    @property
    def receives_map(self) -> bool:
        """True when a map can arrive: over Eufy MQTT, local P2P, or Tuya Cloud.

        Standard Tuya Cloud polling carries no map, and on local Tuya the P2P
        feed only runs when _start_p2p_feed could start it (Tuya 3.3 and a
        cloud session). Models in TUYA_CLOUD_MAP_MODELS (e.g. T2278) fetch
        their map over Tuya Cloud media.detail.
        """
        return (
            self.connection_type == "mqtt"
            or self.p2p is not None
            or self.uses_tuya_cloud_map
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info."""
        info = DeviceInfo(
            identifiers={(DOMAIN, self.device_id)},
            name=self.device_name,
            manufacturer="Eufy",
            model=self.device_model,
            serial_number=self.serial_number,
            sw_version=self.firmware_version,
        )
        # Add MAC address from DPS 169 DeviceInfo if available
        if mac := self.data.device_mac:
            info["connections"] = {(CONNECTION_NETWORK_MAC, format_mac(mac))}
        return info

    async def initialize(self) -> None:
        """Initialize connection to the device."""
        _LOGGER.debug("Initializing %s via %s", self.device_name, self.connection_type)
        if self.connection_type == "cloud":
            await self._initialize_cloud()
        elif self.connection_type == "local":
            await self._initialize_local()
        else:
            await self._initialize_mqtt()

    async def _fall_back_to_cloud(self) -> None:
        """Switch this coordinator to cloud polling and initialize it."""
        self.connection_type = "cloud"
        self.update_interval = _CLOUD_POLL_INTERVAL
        self._base_poll_interval = _CLOUD_POLL_INTERVAL
        await self._initialize_cloud()

    async def _initialize_local(self) -> None:
        """Initialize a direct local-Tuya socket connection.

        Falls back to cloud polling if the local socket can't be opened —
        the device may be on a different network segment, the local key may be
        wrong, or the dock may be temporarily off-line.
        """
        if not self._local_key or not self._local_host:
            _LOGGER.warning(
                "Local Tuya requested for %s but local_key/host missing; "
                "falling back to cloud polling",
                self.device_name,
            )
            await self._fall_back_to_cloud()
            return

        _LOGGER.info(
            "Initializing local Tuya for %s (host=%s, version=%s)",
            self.device_name, self._local_host, self._local_version,
        )
        self.client = LocalTuyaClient(
            device_id=self.device_id,
            local_key=self._local_key,
            host=self._local_host,
            version=self._local_version,
        )
        self.client.set_on_message(self._handle_mqtt_message)
        try:
            await self.client.connect()
        except (LocalTuyaError, OSError, TimeoutError) as e:
            _LOGGER.warning(
                "Local Tuya connect failed for %s (%s); falling back to cloud polling",
                self.device_name, e,
            )
            self.client = None
            await self._fall_back_to_cloud()
            return
        await self.async_load_storage()
        if self.uses_tuya_cloud_map:
            self.hass.async_create_task(self._async_fetch_voice_packages())
            self._sync_tuya_pose_polling()
            self.hass.async_create_task(self.async_refresh_tuya_cloud_map(force=True))
        else:
            self._start_p2p_feed()

    def _start_p2p_feed(self) -> None:
        """Start the live P2P map feed (rooms, map, path, pose) for local Tuya robots.

        Needs the RTC config (``device_password`` + ICE servers) from Tuya Cloud;
        without a Tuya cloud session the feed is skipped and manual room
        overrides still work.
        """
        if self.p2p is None:
            if not self.eufy_login.tuya_client or not self._local_key or not self._local_host:
                _LOGGER.debug("P2P map feed unavailable for %s (no Tuya session)", self.device_name)
                return
            if self._local_version != 3.3:
                # The signalling only speaks Tuya 3.3 framing. On 3.4/3.5 every
                # attempt would fetch an RTC config, reserve a session on the
                # robot and then fail, and unused reservations make it refuse
                # every session, the Eufy app's included.
                _LOGGER.debug(
                    "P2P map feed unavailable for %s (needs Tuya 3.3, configured %s)",
                    self.device_name,
                    self._local_version,
                )
                return
            self.p2p = P2PMapFeed(
                self.hass,
                host=self._local_host,
                local_key=self._local_key,
                device_id=self.device_id,
                rtc_config=lambda: self.eufy_login.get_rtc_config(self.device_id),
                is_active=self._robot_is_moving,
                on_change=self._on_p2p_change,
                name=self.device_name,
            )
            if self._restore_p2p:
                self.p2p.restore(self._restore_p2p)
                self._restore_p2p = None
        if self.p2p.state.has_map:
            self._apply_p2p_map({CHANGED_MAP, CHANGED_ROOMS})
        self.p2p.start()

    def _robot_is_moving(self) -> bool:
        # Manual control is reserved for camera viewing; do not keep reopening
        # map sessions as though it were an automated clean.
        return (
            self.data.activity in ("cleaning", "returning")
            and self.data.status_code != WORK_STATE_REMOTE_CTRL
        )

    @callback
    def _on_p2p_change(self, changed: set[str]) -> None:
        self._apply_p2p_map(changed)
        if CHANGED_POSE in changed or CHANGED_MAP in changed:
            self._update_current_room()

    @callback
    def _apply_p2p_map(self, changed: set[str]) -> None:
        """Fold a P2P map update into coordinator state and schedule a render."""
        assert self.p2p is not None
        state = self.p2p.state
        if changed & {CHANGED_MAP, CHANGED_ROOMS, CHANGED_ZONES}:
            self._map_data = build_map_data(state)
            if self._map_data is None:
                self.map_image = None
                async_dispatcher_send(self.hass, f"{DOMAIN}_{self.device_id}_map_updated")
        if CHANGED_ROOMS in changed:
            rooms = [{"id": r["id"], "name": r["name"] or f"Room {r['id'] + 1}"} for r in state.rooms]
            if rooms != self.data.rooms or state.map_id != self.data.map_id:
                self.async_set_updated_data(
                    replace(
                        self.data,
                        rooms=rooms,
                        map_id=state.map_id,
                        received_fields=self.data.received_fields | {"rooms", "map_id"},
                    )
                )
                if self._segment_update_cancel:
                    self._segment_update_cancel()
                self._segment_update_cancel = async_call_later(
                    self.hass, 2.0, self._async_commit_segment_changes
                )
        self._schedule_p2p_render()

    def _schedule_p2p_render(self) -> None:
        """Render at most every 1.5 s; the robot streams every ~2 s while moving."""
        if self._map_data is None or self._p2p_render_cancel is not None:
            return
        wait = max(0.0, 1.5 - (time.monotonic() - self._last_p2p_render))

        @callback
        def _fire(_now: Any) -> None:
            self._p2p_render_cancel = None
            self._last_p2p_render = time.monotonic()
            self._rerender_map()

        self._p2p_render_cancel = async_call_later(self.hass, wait, _fire)

    async def async_stop_p2p(self) -> None:
        if self.p2p is not None:
            # Video's shutdown frees the session slot; the feed must not take it.
            self.p2p.begin_stop()
        if self.video is not None:
            await self.video.stop()
        if self._p2p_render_cancel:
            self._p2p_render_cancel()
            self._p2p_render_cancel = None
        if self.p2p is not None:
            await self.p2p.stop()

    async def _initialize_mqtt(self) -> None:
        """Initialize MQTT connection."""
        try:
            if not self.eufy_login.mqtt_credentials:
                await self.eufy_login.checkLogin()

            creds = self.eufy_login.mqtt_credentials
            if not creds:
                raise UpdateFailed("Failed to retrieve MQTT credentials")

            self.client = EufyCleanClient(
                device_id=self.device_id,
                user_id=creds["user_id"],
                app_name=creds["app_name"],
                thing_name=creds["thing_name"],
                access_key="",  # Unused
                ticket="",  # Unused
                openudid=self.eufy_login.openudid,
                certificate_pem=creds["certificate_pem"],
                private_key=creds["private_key"],
                device_model=self.device_model,
                endpoint=creds["endpoint_addr"],
            )

            self.client.set_on_message(self._handle_mqtt_message)
            self.client.set_on_biz_message(self._handle_biz_message)
            await self.client.connect()
            await self.async_load_storage()

        except Exception as e:
            _LOGGER.error(
                "Failed to initialize MQTT coordinator for %s: %s", self.device_name, e
            )
            raise

    async def _initialize_cloud(self) -> None:
        """Initialize cloud polling connection."""
        _LOGGER.info(
            "Initializing cloud polling for %s (interval: %s)",
            self.device_name,
            _CLOUD_POLL_INTERVAL,
        )
        await self.async_load_storage()
        if self.uses_tuya_cloud_map:
            self.hass.async_create_task(self._async_fetch_voice_packages())
            self._sync_tuya_pose_polling()
            self.hass.async_create_task(self.async_refresh_tuya_cloud_map(force=True))

    async def _async_fetch_voice_packages(self) -> None:
        """Load the device-specific voice pack catalog from Eufy Cloud."""
        try:
            packs = await self.eufy_login.get_voice_packages(self.device_id)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Voice catalog fetch failed for %s: %s", self.device_name, exc)
            return
        if not packs:
            return
        catalog: dict[int, dict[str, Any]] = {}
        seen_names: set[str] = set()
        for pack in packs:
            try:
                pid = int(pack["id"])
                url = str(pack.get("url") or "")
                md5 = str(pack.get("md5") or "")
                name = str(pack.get("name") or f"Voice {pid}").strip()
                if not url or not md5:
                    continue
                if name in seen_names:
                    name = f"{name} ({pid})"
                seen_names.add(name)
                catalog[pid] = {
                    "id": pid,
                    "name": name,
                    "url": url,
                    "md5": md5,
                    "version": int(pack.get("version") or 0),
                    "size": int(pack.get("size") or 0),
                }
            except (KeyError, TypeError, ValueError):
                continue
        if catalog:
            self.voice_catalog = catalog
            _LOGGER.debug(
                "Loaded %d voice packs for %s", len(catalog), self.device_name
            )
            self.async_update_listeners()

    async def async_refresh_tuya_cloud_map(self, *, force: bool = False) -> None:
        """Fetch and decode the Tuya Cloud multi-channel map (e.g. T2278)."""
        if not self.uses_tuya_cloud_map or self._tuya_map_stopped:
            return
        if self._tuya_map_fetching:
            if force:
                self._tuya_map_refresh_pending = True
            return
        now = time.monotonic()
        if (
            not force
            and self._last_tuya_map_fetch
            and (now - self._last_tuya_map_fetch) < _TUYA_CLOUD_MAP_IDLE_INTERVAL
        ):
            return

        self._tuya_map_fetching = True
        try:
            channels = await fetch_tuya_cloud_map_channels(
                lambda ch: self.eufy_login.get_media_detail(self.device_id, ch)
            )
            snapshot = (
                await self.hass.async_add_executor_job(decode_tuya_cloud_map, channels)
                if channels
                else None
            )
            if snapshot is not None and not self._tuya_map_stopped:
                self._last_tuya_map_fetch = time.monotonic()
                self._apply_tuya_cloud_map(snapshot)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "Tuya Cloud map refresh failed for %s: %s", self.device_name, exc
            )
        finally:
            self._tuya_map_fetching = False
            if self._tuya_map_refresh_pending:
                self._tuya_map_refresh_pending = False
                self.hass.async_create_task(
                    self.async_refresh_tuya_cloud_map(force=True)
                )

    def _is_tuya_cloud_pose_active(self) -> bool:
        """Return True when a Tuya Cloud map device should poll Channel 7 live pose."""
        return (
            self.data.activity in ("cleaning", "returning")
            or self.data.status_code == WORK_STATE_REMOTE_CTRL
        )

    @callback
    def _sync_tuya_pose_polling(self, *, active: bool | None = None) -> None:
        """Start or stop lightweight pose and path polling based on robot activity."""
        if not self.uses_tuya_cloud_map or self._tuya_map_stopped:
            return
        should_poll = self._is_tuya_cloud_pose_active() if active is None else active
        if should_poll:
            if self._tuya_pose_poll_cancel is None:
                self._tuya_pose_poll_cancel = async_call_later(
                    self.hass, _TUYA_CLOUD_POSE_POLL_INTERVAL, self._on_tuya_pose_poll_timer
                )
        elif self._tuya_pose_poll_cancel is not None:
            self._tuya_pose_poll_cancel()
            self._tuya_pose_poll_cancel = None

    @callback
    def _on_tuya_pose_poll_timer(self, _now: Any) -> None:
        """Poll Channel 7 live pose while active and reschedule."""
        self._tuya_pose_poll_cancel = None
        if not self._is_tuya_cloud_pose_active():
            return
        self.hass.async_create_task(self._async_poll_tuya_cloud_pose())
        self._tuya_pose_poll_cancel = async_call_later(
            self.hass, _TUYA_CLOUD_POSE_POLL_INTERVAL, self._on_tuya_pose_poll_timer
        )

    async def _async_poll_tuya_cloud_pose(self) -> None:
        """Fetch Channel 7 (pose) and Channel 3 (path) while the robot is active."""
        if (
            not self.uses_tuya_cloud_map
            or self._tuya_pose_fetching
            or self._map_data is None
        ):
            return
        self._tuya_pose_fetching = True
        try:
            fetcher = partial(self.eufy_login.get_media_detail, self.device_id)
            pose_res, path_res = await asyncio.gather(
                fetch_tuya_cloud_pose(fetcher),
                fetch_tuya_cloud_path(fetcher),
                return_exceptions=True,
            )
            path_changed = False
            if isinstance(path_res, list) and path_res and path_res != self._tuya_path:
                self._tuya_path = path_res
                self._robot_trail.clear()
                path_changed = True
            elif isinstance(path_res, BaseException):
                _LOGGER.debug(
                    "Tuya Cloud path poll failed for %s: %s", self.device_name, path_res
                )

            rendered = False
            if isinstance(pose_res, tuple):
                rendered = self._apply_tuya_cloud_pose(pose_res)
            elif isinstance(pose_res, BaseException):
                _LOGGER.debug(
                    "Tuya Cloud pose poll failed for %s: %s", self.device_name, pose_res
                )

            if path_changed and not rendered:
                self._rerender_map()
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "Tuya Cloud pose poll failed for %s: %s", self.device_name, exc
            )
        finally:
            self._tuya_pose_fetching = False

    @callback
    def _apply_tuya_cloud_pose(self, pose: tuple[int, int, int]) -> bool:
        """Apply a Channel 7 (x, y, theta) pose update and re-render if changed."""
        rx, ry, theta = pose
        robot_px = self._pose_to_pixel(rx, ry)
        heading = theta / 100.0
        if robot_px is not None:
            if self.data.activity == "cleaning" and not self._tuya_path:
                if not self._robot_trail:
                    self._robot_trail.append(robot_px)
                else:
                    d = _px_dist(self._robot_trail[-1], robot_px)
                    max_step = (
                        max(self._map_data.width, self._map_data.height) // 3
                        if self._map_data
                        else 400
                    )
                    if d > max_step:
                        # Robot was relocated or resumed far from the previous trail;
                        # restart the trail here rather than freezing or drawing through walls.
                        self._robot_trail = [robot_px]
                    elif d >= 3:
                        self._robot_trail.append(robot_px)
            if robot_px != self._robot_pixel or heading != self._robot_heading:
                self._robot_pixel = robot_px
                self._robot_heading = heading
                self._rerender_map()
                return True
        elif self._robot_pixel is not None:
            self._robot_pixel = None
            self._robot_heading = None
            self._rerender_map()
            return True
        return False

    @callback
    def _apply_tuya_cloud_map(self, snapshot: TuyaCloudMapSnapshot) -> None:
        """Fold a decoded Tuya Cloud map snapshot into coordinator state and render."""
        prev_map = self._map_data
        prev_map_id = self.data.map_id
        map_switched = bool(
            snapshot.map_id and prev_map_id and snapshot.map_id != prev_map_id
        )
        grid_changed = prev_map is not None and (
            prev_map.origin_x != snapshot.map_data.origin_x
            or prev_map.origin_y != snapshot.map_data.origin_y
            or prev_map.width != snapshot.map_data.width
            or prev_map.height != snapshot.map_data.height
            or prev_map.resolution != snapshot.map_data.resolution
        )
        self._map_data = snapshot.map_data

        if map_switched or grid_changed:
            self._robot_trail.clear()
            if map_switched:
                # The path is in world cm, so a map that merely grew keeps it.
                self._tuya_path = []
            if not snapshot.docks:
                self._dock_pixel = None
            if snapshot.pose is None:
                self._robot_pixel = None
                self._robot_heading = None

        if snapshot.path:
            self._tuya_path = list(snapshot.path)
            self._robot_trail.clear()

        if snapshot.docks:
            dx, dy, _theta = snapshot.docks[0]
            self._dock_pixel = self._pose_to_pixel(dx, dy)

        if snapshot.pose is not None:
            rx, ry, theta = snapshot.pose
            self._robot_pixel = self._pose_to_pixel(rx, ry)
            self._robot_heading = theta / 100.0 if self._robot_pixel is not None else None
        if self.data.activity == "docked" and self._dock_pixel is not None:
            # The last pose may predate docking; don't look stranded once asleep.
            self._robot_pixel = self._dock_pixel

        if snapshot.map_id:
            self._remember_map_id(snapshot.map_id)
            if snapshot.map_name and self.last_seen_maps.get(snapshot.map_id) != snapshot.map_name:
                self.last_seen_maps[snapshot.map_id] = snapshot.map_name
                self.hass.async_create_task(self.async_save_maps())

        new_map_id = snapshot.map_id or self.data.map_id
        if snapshot.rooms:
            rooms = [{"id": r["id"], "name": r["name"]} for r in snapshot.rooms]
            if rooms != self.data.rooms or new_map_id != self.data.map_id:
                self.async_set_updated_data(
                    replace(
                        self.data,
                        rooms=rooms,
                        map_id=new_map_id,
                        received_fields=self.data.received_fields | {"rooms", "map_id"},
                    )
                )
                if self._segment_update_cancel:
                    self._segment_update_cancel()
                self._segment_update_cancel = async_call_later(
                    self.hass, 2.0, self._async_commit_segment_changes
                )
        elif map_switched:
            self.async_set_updated_data(
                replace(
                    self.data,
                    rooms=[],
                    map_id=new_map_id,
                    received_fields=self.data.received_fields | {"rooms", "map_id"},
                )
            )
            if self._segment_update_cancel:
                self._segment_update_cancel()
            self._segment_update_cancel = async_call_later(
                self.hass, 2.0, self._async_commit_segment_changes
            )

        self._rerender_map()
        self._sync_tuya_pose_polling()

    @callback
    def _handle_mqtt_message(self, payload: bytes) -> None:
        """Handle incoming MQTT message bytes."""
        try:
            # Parse MQTT wrapper and extract DPS data
            parsed = json.loads(payload.decode("utf-8", errors="replace"))
            payload_data = parsed.get("payload", {})
            # Payload can be a nested JSON string or a dict
            if isinstance(payload_data, str):
                payload_data = json.loads(payload_data)

            if dps := payload_data.get("data"):
                # Calculate new state based on connection
                prev_activity = self.data.activity
                prev_map_id = self.data.map_id
                new_state, changes = self._parse_dps(dps)

                if "error_code" in changes:
                    if new_state.error_code != 0:
                        self._notify_error(new_state.error_code, new_state.error_message)
                    elif self.data.error_code != 0:
                        self._clear_error_notification()

                _rerender_after_update = False
                # WorkStatus pushes always carry `activity`, so compare: at the
                # station the raw state flips between wash and charge while the
                # activity stays "docked", and each poke opens a session.
                if (
                    new_state.activity != prev_activity
                    and self.p2p is not None
                    and new_state.status_code != WORK_STATE_REMOTE_CTRL
                ):
                    self.p2p.poke()
                elif (
                    self.uses_tuya_cloud_map
                    and (
                        new_state.activity != prev_activity
                        or (bool(new_state.map_id) and new_state.map_id != prev_map_id)
                    )
                ):
                    self.hass.async_create_task(
                        self.async_refresh_tuya_cloud_map(force=True)
                    )
                if "activity" in changes:
                    # Clear trail when a new cleaning session starts, but preserve it
                    # when the robot briefly docks to empty its bin and then resumes
                    # (dock visits under 10 minutes are treated as a pause, not a new session).
                    if new_state.activity == "cleaning" and prev_activity != "cleaning":
                        brief_dock_visit = (
                            self._dock_arrival_time is not None
                            and time.monotonic() - self._dock_arrival_time < 600
                        )
                        if not brief_dock_visit:
                            self._robot_trail.clear()
                            self._robot_pixel = None
                            _LOGGER.debug("New cleaning session — trail cleared for %s", self.device_name)
                        self._dock_arrival_time = None
                    # Capture dock position when robot docks or enters idle/sleep in dock
                    elif new_state.activity in ("docked", "idle") and self._robot_pixel is not None:
                        if self._dock_arrival_time is None:
                            self._dock_arrival_time = time.monotonic()
                        if self._dock_pixel != self._robot_pixel and self._rests_in_dock():
                            self._dock_pixel = self._robot_pixel
                            _LOGGER.debug("Dock position captured at %s for %s", self._dock_pixel, self.device_name)
                    # Schedule re-render after state update so _get_robot_status() sees
                    # the new activity (calling it here would read stale self.data).
                    if self._map_data is not None:
                        _rerender_after_update = True

                # Battery reaching 100% clears the charging badge — re-render so the
                # map updates without waiting for an activity change.
                if (
                    "battery_level" in changes
                    and new_state.activity in ("docked", "idle")
                    and self._map_data is not None
                ):
                    _rerender_after_update = True

                # Only consider debounce if dock_status was explicitly set in this message
                # This prevents messages without dock info (like DPS 154) from
                # incorrectly resetting the debounce timer
                if "dock_status" in changes:
                    new_dock = changes["dock_status"]

                    # Determine the status we are currently "heading towards"
                    target_dock = (
                        self._pending_dock_status
                        if self._pending_dock_status
                        else self.data.dock_status
                    )

                    # If the reported dock status differs from our target,
                    # restart the debounce timer
                    if new_dock != target_dock:
                        _LOGGER.debug(
                            "Dock status change: %s -> %s (committed: %s). Restarting debounce.",
                            target_dock,
                            new_dock,
                            self.data.dock_status,
                        )
                        if self._dock_idle_cancel:
                            _LOGGER.debug("Cancelling existing debounce timer.")
                            self._dock_idle_cancel()

                        self._pending_dock_status = new_dock
                        self._dock_idle_cancel = async_call_later(
                            self.hass, 2.0, self._async_commit_dock_status
                        )

                # Always update the rest of the state immediately
                # But force dock_status to remain at the currently visible value
                # until the timer fires
                effective_current_status = self.data.dock_status
                state_to_publish = replace(
                    new_state, dock_status=effective_current_status
                )

                # Remember every visited map id so the Switch Map selector can switch
                # to any map the robot has been on — including the one active at
                # STARTUP, which never arrives as a map_id "change" and so was
                # previously dropped from the selector until the robot switched to it
                # again. Seeding the current map on every state (not only on a change)
                # fixes that; the helper no-ops once the id is known, so it stays cheap.
                # map_id rides this DPS path reliably (the signal the Active Map sensor
                # tracks); the friendly name is layered in from the biz MapDescription
                # stream when seen, else the option shows as "Map (ID: <id>)".
                self._remember_map_id(new_state.map_id)

                self.async_set_updated_data(state_to_publish)
                self._sync_tuya_pose_polling()

                # Re-render now that self.data reflects the new activity/dock state.
                if _rerender_after_update:
                    self._rerender_map()

                # Check for segment changes if rooms were updated (debounced)
                if "rooms" in changes:
                    if self._segment_update_cancel:
                        self._segment_update_cancel()
                    self._segment_update_cancel = async_call_later(
                        self.hass, 2.0, self._async_commit_segment_changes
                    )

        except Exception as e:
            _LOGGER.warning("Error handling MQTT message: %s", e)

    @callback
    def _handle_biz_message(self, payload: bytes) -> None:
        """Handle incoming biz/ MQTT message (map stream data)."""
        _LOGGER.debug(
            "biz/ message received (%d bytes) for %s: %s",
            len(payload),
            self.device_name,
            payload[:300],
        )
        result = parse_biz_protocol41(payload)
        if result is None:
            _LOGGER.debug("biz/ message not a map stream, skipping")
            return

        channel_id, hex_data = result
        _LOGGER.debug("biz/ protocol-41 channel_id=%d, hex_len=%d", channel_id, len(hex_data))

        # Map discovery: a small single-shot MapDescription frame carries the
        # active map's id + friendly name (delivered on a map switch). Capture it
        # for the Active Map selector, persist, and notify entities.
        desc = try_extract_map_description(hex_data)
        if desc is not None:
            map_id, name = desc
            if self.last_seen_maps.get(map_id) != name:
                self.last_seen_maps[map_id] = name
                _LOGGER.debug(
                    "Discovered map %d = %r for %s", map_id, name, self.device_name
                )
                self.async_update_listeners()
                self.hass.async_create_task(self.async_save_maps())
            return

        # Small channels (<200 hex chars = ~100 bytes): try as robot pose (DynamicData).
        if len(hex_data) < 200:
            pose = try_decode_as_dynamic_data(hex_data)
            if pose is not None:
                robot_px = self._pose_to_pixel(pose[0], pose[1])
                if robot_px is not None:
                    # Only accumulate trail during active cleaning — poses that arrive
                    # while returning or docked would create through-wall lines on resume.
                    if self.data.activity == "cleaning":
                        if not self._robot_trail:
                            self._robot_trail.append(robot_px)
                        else:
                            d = _px_dist(self._robot_trail[-1], robot_px)
                            max_step = (
                                max(self._map_data.width, self._map_data.height) // 10
                                if self._map_data else 400
                            )
                            if 3 <= d <= max_step:
                                self._robot_trail.append(robot_px)
                    if robot_px != self._robot_pixel:
                        self._robot_pixel = robot_px
                        self._update_current_room()
                        now = time.monotonic()
                        if now - self._last_robot_render >= 2.0 and self._map_data is not None:
                            self._last_robot_render = now
                            self._rerender_map()
                else:
                    self._robot_pixel = None
                    self._update_current_room()
            return

        # Large channels: try as map data.
        # Always attempt for: the cached map channel, unknown channel, or any >15 KB channel
        # (map arrives on a different channel during cleaning vs. map editing).
        is_map_candidate = (
            self._map_data_chan_id is None
            or channel_id == self._map_data_chan_id
            or len(hex_data) > 15000
        )
        if not is_map_candidate:
            return

        map_data = try_extract_map_data(hex_data)
        if map_data is None:
            return

        if self._map_data_chan_id != channel_id:
            self._map_data_chan_id = channel_id
            _LOGGER.debug(
                "Discovered map channel %d for %s", channel_id, self.device_name
            )

        # Preserve cached RoomOutline + zone/name data from the last MapBackup
        # when a plain Map update arrives (plain Map has none of these).
        if self._map_data is not None and map_data.room_pixels is None:
            map_data.room_pixels = self._map_data.room_pixels
            map_data.room_outline_width = self._map_data.room_outline_width
            map_data.room_outline_height = self._map_data.room_outline_height
            map_data.room_outline_origin_x = self._map_data.room_outline_origin_x
            map_data.room_outline_origin_y = self._map_data.room_outline_origin_y
            map_data.room_names = self._map_data.room_names
            map_data.virtual_walls = self._map_data.virtual_walls
            map_data.forbidden_zones = self._map_data.forbidden_zones
            map_data.ban_mop_zones = self._map_data.ban_mop_zones

        self._map_data = map_data
        self._rerender_map()

    def calibration_points(self) -> list[dict[str, dict[str, float]]] | None:
        """Three world-cm <-> image-pixel pairs for the current map image.

        The format map cards read (``calibration_source: camera``) to convert
        between the PNG and the robot's coordinate frame. Mirrors the renderer:
        the image spans the grid exactly, Y-flipped, sampled at cell centres.
        """
        md, png = self._map_data, self.map_image
        if md is None or not png or len(png) < 24 or png[12:16] != b"IHDR":
            return None
        out_w = int.from_bytes(png[16:20], "big")
        scale = out_w / md.width
        res = md.resolution or 5

        def to_image(wx: float, wy: float) -> dict[str, float]:
            gx, gy = (wx - md.origin_x) / res, (wy - md.origin_y) / res
            return {"x": round((gx + 0.5) * scale, 2), "y": round((md.height - 0.5 - gy) * scale, 2)}

        span = 100 * res
        points = ((md.origin_x, md.origin_y), (md.origin_x + span, md.origin_y), (md.origin_x, md.origin_y + span))
        return [{"vacuum": {"x": x, "y": y}, "map": to_image(x, y)} for x, y in points]

    def _pose_to_pixel(self, x_cm: int, y_cm: int) -> tuple[int, int] | None:
        """Convert robot pose (cm) to map pixel coordinates."""
        if self._map_data is None:
            return None
        res = self._map_data.resolution or 5
        px = round((x_cm - self._map_data.origin_x) / res)
        py = round((y_cm - self._map_data.origin_y) / res)
        if 0 <= px < self._map_data.width and 0 <= py < self._map_data.height:
            return px, py
        return None

    def normalized_rects_to_quads_cm(
        self, rects: list[Any]
    ) -> list[list[tuple[int, int]]]:
        """Convert normalized rectangles on the rendered map image to world-cm quads.

        Each rect is ``(x0, y0, x1, y1)`` in fractions (0-1) of the rendered map
        image, origin at the TOP-LEFT (HA camera-image convention).  Returns one
        4-corner quadrilateral per rect in centimetres (the device world frame),
        ready for ``build_zone_clean_command``.  Returns ``[]`` if no map has been
        received yet.

        This is the exact inverse of ``render_map``'s forward transform.  The
        render scale cancels out — normalized coords are already relative to the
        scaled output, so only the grid dimensions, resolution and the baked-in
        Y-flip remain::

            wx = origin_x + nx * width  * res
            wy = origin_y + (height - 1 - ny * height) * res
        """
        md = self._map_data
        if md is None:
            return []
        res = md.resolution or 5
        w, h = md.width, md.height

        def _to_cm(nx: float, ny: float) -> tuple[int, int]:
            nx = min(max(float(nx), 0.0), 1.0)
            ny = min(max(float(ny), 0.0), 1.0)
            wx = md.origin_x + nx * w * res
            wy = md.origin_y + (h - 1 - ny * h) * res
            return round(wx), round(wy)

        quads: list[list[tuple[int, int]]] = []
        for rect in rects:
            try:
                x0, y0, x1, y1 = (float(v) for v in rect)
            except (TypeError, ValueError):
                _LOGGER.warning("Ignoring malformed zone rect: %s", rect)
                continue
            lo_x, hi_x = sorted((x0, x1))
            lo_y, hi_y = sorted((y0, y1))
            quads.append(
                [
                    _to_cm(lo_x, lo_y),  # top-left
                    _to_cm(hi_x, lo_y),  # top-right
                    _to_cm(hi_x, hi_y),  # bottom-right
                    _to_cm(lo_x, hi_y),  # bottom-left
                ]
            )
        return quads

    def room_id_at_normalized(self, nx: float, ny: float) -> tuple[int | None, str | None]:
        """Resolve the (room id, name) under a normalized point on the rendered map.

        ``(nx, ny)`` are fractions (0-1) of the rendered map image — the same
        coordinates the bundled card taps with. Returns ``(None, None)`` when no
        map has been decoded yet or the point falls outside any room.
        """
        md = self._map_data
        if md is None:
            return None, None
        rid = md.room_id_at_normalized(nx, ny)
        if rid is None:
            return None, None
        return rid, md.room_names.get(rid)

    def current_room(self) -> tuple[int | None, str | None]:
        """Resolve the physical room from the live map pose, not DPS coordinates."""
        md = self._map_data
        pixel = self._robot_pixel
        if pixel is None and self.p2p is not None and self.p2p.state.pose is not None and md is not None:
            # Local-Tuya robots have no MQTT pose stream; use the P2P pose.
            gx, gy = world_to_grid(md, self.p2p.state.pose.x, self.p2p.state.pose.y)
            pixel = (math.floor(gx), math.floor(gy))
        if md is None or pixel is None or md.width <= 0 or md.height <= 0:
            return None, None
        px, py = pixel
        if not (0 <= px < md.width and 0 <= py < md.height):
            return None, None
        nx = px / md.width
        ny = (md.height - 1 - py) / md.height
        room_id, room_name = self.room_id_at_normalized(nx, ny)
        if room_id is not None and not room_name:
            room_name = next(
                (room.get("name") for room in self.data.rooms if room.get("id") == room_id),
                None,
            )
        return room_id, room_name

    @callback
    def _update_current_room(self) -> None:
        """Notify only room subscribers when the resolved ID or name changes."""
        room = self.current_room()
        if room != self._current_room:
            self._current_room = room
            async_dispatcher_send(
                self.hass, f"{DOMAIN}_{self.device_id}_current_room_updated"
            )

    def _rests_in_dock(self) -> bool:
        """Return True unless a Tuya Cloud pose shows the robot idle away from its dock.

        "idle" normally covers sleep/standby in the dock, but a robot that could
        not get home reports it too. Other models are assumed to be in the dock.
        """
        if (
            not self.uses_tuya_cloud_map
            or self.data.activity == "docked"
            or self._map_data is None
            or self._robot_pixel is None
            or self._dock_pixel is None
        ):
            return True
        distance = _px_dist(self._robot_pixel, self._dock_pixel)
        return distance * (self._map_data.resolution or 5) <= _DOCK_RADIUS_CM

    def _get_robot_status(self) -> str | None:
        """Return a status badge string for the current dock/activity state."""
        dock = self.data.dock_status
        activity = self.data.activity
        if dock == "Washing":
            return "washing"
        if dock == "Drying":
            return "drying"
        if dock == "Emptying dust":
            return "emptying"
        if dock in ("Adding clean water", "Recycling waste water", "Making disinfectant", "Cutting hair"):
            return "station"
        if activity in ("docked", "idle") and self._rests_in_dock():
            # "idle" covers sleep/standby while the robot rests in the dock.
            batt = self.data.battery_level
            if batt is not None and batt >= 100:
                return None  # full battery — no charging badge
            return "charging"
        return None

    def _rerender_map(self) -> None:
        """Schedule an async map re-render, cancelling any in-flight render."""
        self._update_current_room()
        if self._map_data is None:
            return
        if self._render_task and not self._render_task.done():
            self._render_task.cancel()
        self._render_task = self.hass.async_create_task(self._async_rerender_map())

    async def _async_rerender_map(self) -> None:
        """Re-render the PNG in a thread executor so PIL does not block the event loop."""
        if self._map_data is None:
            return
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        opts = entry.options if entry else {}
        max_px = int(opts.get(CONF_MAP_MAX_PX, DEFAULT_MAP_MAX_PX))
        robot_style = opts.get(CONF_ROBOT_STYLE, DEFAULT_ROBOT_STYLE)
        map_data = self._map_data
        robot_status = self._get_robot_status()
        at_dock = self.data.activity == "docked" or bool(self.data.charging)

        if self.p2p is not None and self.p2p.state.has_map:
            overlay = build_overlay(
                map_data,
                self.p2p.state,
                robot_status=robot_status,
                robot_style=robot_style,
                docked=at_dock,
                cleaning=self.data.activity == "cleaning",
            )
        else:
            # MQTT / Tuya Cloud pose stream: pixel-space robot + trail; when docked
            # show the robot at the known dock pixel rather than its last pose.
            docked_at_dock = (
                self.data.activity in ("docked", "idle")
                and self._dock_pixel is not None
                and self._rests_in_dock()
            )
            robot_px = self._dock_pixel if docked_at_dock else self._robot_pixel
            if self._tuya_path:
                path_pts = [
                    (*world_to_grid(map_data, x, y), flags)
                    for x, y, flags in self._tuya_path
                ]
                max_step_cm = 60.0
            else:
                path_pts = [(x, y, 0) for x, y in self._robot_trail]
                # Pose samples arrive every ~2 s, so steps are far longer than
                # the P2P/Channel-3 path's; keep joining them as the old renderer did.
                max_step_cm = 400 * (map_data.resolution or 5)
            overlay = MapOverlay(
                robot=robot_px,
                robot_heading=None if docked_at_dock else self._robot_heading,
                robot_status=robot_status,
                robot_style=robot_style,
                dock=self._dock_pixel,
                path=path_pts,
                max_path_step_cm=max_step_cm,
            )

        def _render() -> bytes:
            return render_map(map_data, overlay, max_px=max_px)

        try:
            png = await self.hass.async_add_executor_job(_render)
        except asyncio.CancelledError:
            return
        except ValueError as err:  # e.g. an oversized or empty map
            _LOGGER.warning("Could not render the map for %s: %s", self.device_name, err)
            return
        self.map_image = png
        _LOGGER.debug("Map image updated (%d bytes PNG) for %s", len(png), self.device_name)
        self.hass.async_create_task(self._async_save_map_image())
        async_dispatcher_send(self.hass, f"{DOMAIN}_{self.device_id}_map_updated")

    @callback
    def _async_commit_dock_status(self, _now: Any) -> None:
        """Commit the pending dock status."""
        _LOGGER.debug(
            "Debounce timer fired. Committing status: %s", self._pending_dock_status
        )
        self._dock_idle_cancel = None
        final_dock = self._pending_dock_status
        self._pending_dock_status = None

        if final_dock is None:
            _LOGGER.warning("Pending dock status was None when timer fired!")
            return

        # Apply the final dock status to the current data
        committed_state = replace(self.data, dock_status=final_dock)
        self.async_set_updated_data(committed_state)
        if self._map_data is not None:
            self._rerender_map()

    @callback
    def _async_commit_segment_changes(self, _now: Any) -> None:
        """Commit segment changes."""
        self._segment_update_cancel = None
        async_dispatcher_send(self.hass, f"{DOMAIN}_{self.device_id}_rooms_updated")

    def _notify_error(self, code: int, message: str) -> None:
        """Fire error notifications through configured channels."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        opts = entry.options if entry else {}
        title = f"{self.device_name} Error"
        msg = f"Error {screen_error_code(code, self.device_model)}: {message}"
        if opts.get(CONF_NOTIFY_DESKTOP, DEFAULT_NOTIFY_DESKTOP):
            pn_async_create(
                self.hass,
                message=msg,
                title=title,
                notification_id=f"{DOMAIN}_{self.device_id}_error",
            )
        if code != self._last_notified_error_code:
            self._last_notified_error_code = code
            mobile_svc = opts.get(CONF_NOTIFY_MOBILE_SERVICE, DEFAULT_NOTIFY_MOBILE_SERVICE).strip()
            if mobile_svc:
                self.hass.async_create_task(
                    self.hass.services.async_call(
                        "notify", mobile_svc,
                        {"title": title, "message": msg},
                        blocking=False,
                    )
                )

    def _clear_error_notification(self) -> None:
        """Dismiss the persistent error notification when error clears."""
        self._last_notified_error_code = 0
        pn_async_dismiss(self.hass, notification_id=f"{DOMAIN}_{self.device_id}_error")

    def async_shutdown_timers(self) -> None:
        """Cancel active debounce timers (call before teardown)."""
        # A map fetch still in flight must not start the pose timer again.
        self._tuya_map_stopped = True
        if self._dock_idle_cancel:
            self._dock_idle_cancel()
            self._dock_idle_cancel = None
        if self._segment_update_cancel:
            self._segment_update_cancel()
            self._segment_update_cancel = None
        if self._tuya_pose_poll_cancel:
            self._tuya_pose_poll_cancel()
            self._tuya_pose_poll_cancel = None
        self._clear_error_notification()

    @callback
    def set_active_cleaning_targets(
        self,
        room_ids: list[int] | None = None,
        zone_count: int = 0,
    ) -> None:
        """Set active cleaning targets on state (called when HA sends commands)."""
        rooms = self.data.rooms
        if room_ids:
            room_lookup = {r["id"]: r.get("name", f"Room {r['id']}") for r in rooms}
            names = [room_lookup.get(rid, f"Room {rid}") for rid in room_ids]
            new_state = replace(
                self.data,
                active_room_ids=room_ids,
                active_room_names=", ".join(names),
                active_zone_count=0,
                current_scene_id=0,
                current_scene_name=None,
                received_fields=self.data.received_fields | {"active_room_ids"},
            )
        else:
            new_state = replace(
                self.data,
                active_room_ids=[],
                active_room_names="",
                active_zone_count=zone_count,
                current_scene_id=0,
                current_scene_name=None,
                received_fields=self.data.received_fields | {"active_room_ids"},
            )
        self.async_set_updated_data(new_state)

    @callback
    def set_active_scene(self, scene_id: int, scene_name: str | None) -> None:
        """Set the active cleaning scene on state."""
        new_state = replace(
            self.data,
            current_scene_id=scene_id,
            current_scene_name=scene_name,
            active_room_ids=[],
            active_room_names="",
            active_zone_count=0,
        )
        self.async_set_updated_data(new_state)

    async def async_send_command(
        self, command_dict: dict[str, Any], *, wait: bool = True
    ) -> None:
        """Send command to device.

        ``wait=False`` is honoured by the local Tuya transport only (see
        ``LocalTuyaClient.send_command``); other transports always wait.
        """
        if not command_dict:
            _LOGGER.debug("Ignoring empty command for %s", self.device_name)
            return
        _LOGGER.debug(
            "Sending command to %s via %s: %s",
            self.device_name, self.connection_type, command_dict,
        )
        try:
            if self.connection_type == "cloud":
                await self.eufy_login.sendCloudCommand(self.device_id, command_dict)
            elif self.client:
                if isinstance(self.client, LocalTuyaClient):
                    await self.client.send_command(command_dict, wait=wait)
                else:
                    await self.client.send_command(command_dict)
            else:
                raise HomeAssistantError(
                    f"Cannot send command to {self.device_name}: no connection available"
                )
        except HomeAssistantError:
            raise
        except Exception as e:
            raise HomeAssistantError(
                f"Failed to send command to {self.device_name}: {e}"
            ) from e

    async def _async_update_data(self) -> VacuumState:
        """Fetch data from API endpoint.

        For MQTT devices, we rely on push updates.
        For cloud devices, poll via Tuya Cloud API with exponential backoff.
        """
        if self.connection_type == "cloud":
            _LOGGER.debug("Cloud poll starting for %s", self.device_name)
            try:
                dps = await self.eufy_login.getCloudDevice(self.device_id)
                if dps:
                    prev_activity = self.data.activity
                    prev_map_id = self.data.map_id
                    new_state, _ = self._parse_dps(dps)
                    self._on_cloud_success()
                    if self.uses_tuya_cloud_map:
                        activity_changed = new_state.activity != prev_activity
                        map_changed = bool(new_state.map_id) and new_state.map_id != prev_map_id
                        if activity_changed:
                            if new_state.activity == "cleaning":
                                brief_dock_visit = (
                                    self._dock_arrival_time is not None
                                    and time.monotonic() - self._dock_arrival_time < 600
                                )
                                if not brief_dock_visit:
                                    self._robot_trail.clear()
                                    self._robot_pixel = None
                                self._dock_arrival_time = None
                            elif new_state.activity in ("docked", "idle"):
                                if (
                                    prev_activity in ("cleaning", "returning")
                                    and self._dock_arrival_time is None
                                ):
                                    self._dock_arrival_time = time.monotonic()
                                elif prev_activity == "error":
                                    self._dock_arrival_time = None
                            elif new_state.activity == "error":
                                self._dock_arrival_time = None
                            if self._map_data is not None:
                                self._rerender_map()
                        self._sync_tuya_pose_polling(
                            active=(
                                new_state.activity in ("cleaning", "returning")
                                or new_state.status_code == WORK_STATE_REMOTE_CTRL
                            )
                        )
                        self.hass.async_create_task(
                            self.async_refresh_tuya_cloud_map(
                                force=activity_changed or map_changed
                            )
                        )
                    return new_state
            except Exception as e:
                _LOGGER.warning(
                    "Error polling cloud device %s: %s", self.device_name, e
                )

            # Poll returned None or raised — count as failure
            self._on_cloud_failure()
            if self._consecutive_cloud_failures >= _FAILURE_THRESHOLD:
                raise UpdateFailed(
                    f"Cloud device {self.device_name} unreachable after "
                    f"{self._consecutive_cloud_failures} consecutive failures"
                )

        return self.data

    def _on_cloud_success(self) -> None:
        """Reset failure counter and restore base poll interval."""
        if self._consecutive_cloud_failures > 0:
            _LOGGER.debug(
                "Cloud device %s recovered after %d failure(s)",
                self.device_name,
                self._consecutive_cloud_failures,
            )
        self._consecutive_cloud_failures = 0
        if self._base_poll_interval:
            self.update_interval = self._base_poll_interval

    def _on_cloud_failure(self) -> None:
        """Increment failure counter and apply exponential backoff."""
        self._consecutive_cloud_failures += 1
        if self._base_poll_interval:
            backoff = self._base_poll_interval * (
                2 ** min(self._consecutive_cloud_failures, 4)
            )
            self.update_interval = min(backoff, _MAX_BACKOFF_INTERVAL)
            _LOGGER.debug(
                "Cloud device %s: failure %d, next poll in %s",
                self.device_name,
                self._consecutive_cloud_failures,
                self.update_interval,
            )

    async def async_load_storage(self) -> None:
        """Load data from storage."""
        if data := await self._store.async_load():
            self.last_seen_segments = data.get("last_seen_segments")
            _LOGGER.debug(
                "Loaded %s segments from storage for %s",
                len(self.last_seen_segments) if self.last_seen_segments else 0,
                self.device_name,
            )
            self.last_seen_maps = {
                int(k): v for k, v in (data.get("last_seen_maps") or {}).items()
            }
            if map_b64 := data.get("map_image_png"):
                self.map_image = base64.b64decode(map_b64)
                _LOGGER.debug(
                    "Loaded cached map image (%d bytes) for %s",
                    len(self.map_image),
                    self.device_name,
                )
            if trail := data.get("robot_trail"):
                self._robot_trail = [tuple(p) for p in trail]
                _LOGGER.debug(
                    "Loaded robot trail (%d points) for %s",
                    len(self._robot_trail),
                    self.device_name,
                )
            if dp := data.get("dock_pixel"):
                self._dock_pixel = tuple(dp)
            if (p2p := data.get("p2p")) and self.p2p is None and self.connection_type == "local":
                self._restore_p2p = p2p
            if md_raw := data.get("map_data"):
                try:
                    self._map_data = MapData(
                        raw_pixels=base64.b64decode(md_raw["raw_pixels"]),
                        width=md_raw["width"],
                        height=md_raw["height"],
                        origin_x=md_raw["origin_x"],
                        origin_y=md_raw["origin_y"],
                        resolution=md_raw["resolution"],
                        room_pixels=base64.b64decode(md_raw["room_pixels"]) if md_raw.get("room_pixels") else None,
                        room_outline_width=md_raw.get("room_outline_width", 0),
                        room_outline_height=md_raw.get("room_outline_height", 0),
                        room_outline_origin_x=md_raw.get("room_outline_origin_x", 0),
                        room_outline_origin_y=md_raw.get("room_outline_origin_y", 0),
                        room_names={int(k): v for k, v in md_raw.get("room_names", {}).items()},
                        virtual_walls=[(tuple(w[0]), tuple(w[1])) for w in md_raw.get("virtual_walls", [])],
                        forbidden_zones=[[tuple(p) for p in zone] for zone in md_raw.get("forbidden_zones", [])],
                        ban_mop_zones=[[tuple(p) for p in zone] for zone in md_raw.get("ban_mop_zones", [])],
                    )
                    _LOGGER.debug("Loaded map data from storage for %s", self.device_name)
                except Exception as exc:
                    _LOGGER.warning("Failed to restore map data for %s: %s", self.device_name, exc)

    async def _async_save_map_image(self) -> None:
        """Persist the current map image, trail, and raw map data to storage (debounced)."""
        if self.map_image is None:
            return
        now = time.monotonic()
        if now - self._last_map_save < 30:
            return
        self._last_map_save = now
        data = await self._store.async_load() or {}
        data["map_image_png"] = base64.b64encode(self.map_image).decode()
        data["robot_trail"] = list(self._robot_trail)
        if self._dock_pixel is not None:
            data["dock_pixel"] = list(self._dock_pixel)
        if self.p2p is not None and self.p2p.state.has_map:
            data["p2p"] = self.p2p.dump()
        if self._map_data is not None:
            md = self._map_data
            data["map_data"] = {
                "raw_pixels": base64.b64encode(md.raw_pixels).decode(),
                "width": md.width,
                "height": md.height,
                "origin_x": md.origin_x,
                "origin_y": md.origin_y,
                "resolution": md.resolution,
                "room_pixels": base64.b64encode(md.room_pixels).decode() if md.room_pixels else None,
                "room_outline_width": md.room_outline_width,
                "room_outline_height": md.room_outline_height,
                "room_outline_origin_x": md.room_outline_origin_x,
                "room_outline_origin_y": md.room_outline_origin_y,
                "room_names": {str(k): v for k, v in md.room_names.items()},
                "virtual_walls": [[list(p) for p in wall] for wall in md.virtual_walls],
                "forbidden_zones": [[list(p) for p in zone] for zone in md.forbidden_zones],
                "ban_mop_zones": [[list(p) for p in zone] for zone in md.ban_mop_zones],
            }
        await self._store.async_save(data)

    async def async_save_segments(self, segments_payload: list[dict[str, Any]]) -> None:
        """Save segments to storage."""
        self.last_seen_segments = segments_payload
        data = await self._store.async_load() or {}
        data["last_seen_segments"] = segments_payload
        await self._store.async_save(data)
        _LOGGER.debug(
            "Saved %s segments to storage for %s",
            len(segments_payload),
            self.device_name,
        )

    def _remember_map_id(self, map_id: int | None) -> None:
        """Record a visited map id into ``last_seen_maps`` (id-only; the friendly name
        is layered in later from the biz ``MapDescription`` stream) and persist it.

        The single path both a live DPS ``map_id`` change and the map active at startup
        go through. The startup map never arrives as a "change", so seeding the current
        map on every state is what keeps it in the Switch Map selector after switching
        away. No-op for a missing / non-positive id or one already known, so it is cheap
        to call on every state update.
        """
        if map_id and map_id > 0 and map_id not in self.last_seen_maps:
            self.last_seen_maps[map_id] = ""
            self.hass.async_create_task(self.async_save_maps())

    async def async_save_maps(self) -> None:
        """Persist discovered saved-map id→name to storage."""
        data = await self._store.async_load() or {}
        data["last_seen_maps"] = {str(k): v for k, v in self.last_seen_maps.items()}
        await self._store.async_save(data)
        _LOGGER.debug(
            "Saved %s discovered maps to storage for %s",
            len(self.last_seen_maps),
            self.device_name,
        )

    async def async_forget_map(self, cloud_mapid: int) -> bool:
        """Drop a map id from ``last_seen_maps``, persist, and refresh listeners so the
        Switch Map selector stops offering it.

        For maps that no longer exist on the device — deleted in the app or wiped by a
        factory reset — which otherwise linger forever: the list is learn-as-seen and the
        device exposes no authoritative map list to auto-reconcile against. Local only;
        nothing is sent to the robot. Returns True if a map was removed.
        """
        if self.last_seen_maps.pop(cloud_mapid, None) is None:
            return False
        await self.async_save_maps()
        self.async_update_listeners()
        _LOGGER.debug("Forgot map %d for %s", cloud_mapid, self.device_name)
        return True
