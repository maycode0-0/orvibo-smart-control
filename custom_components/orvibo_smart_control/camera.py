"""Orvibo 门锁截图 camera 平台。

每把门锁一个 camera 实体，显示最近一次事件截图（门铃/撬锁/离家告警等）。
事件到达时 coordinator 后台下载图片并推送到实体，前端门锁卡片直接显示。

Meari XTS 摄像机和录像机通过私有视频桥接输出 H.264，供 HA Stream 播放。
门锁仍只提供事件快照；旧摄像机的 SEP2P 分支不能证明门锁猫眼协议。
"""

from __future__ import annotations

import logging
import asyncio
from datetime import timedelta
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.exceptions import HomeAssistantError, PlatformNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback, async_get_current_platform
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CAMERA_STREAM_QUALITIES, CONF_CAMERA_STREAM_QUALITY,
    DEFAULT_CAMERA_STREAM_QUALITY, DOMAIN,
)
from .camera_metadata import camera_stream_supported
from .meari_live import LiveCameraBootstrap, LiveCameraDescription
from .meari_ptz import PTZ_DIRECTIONS
from .meari_stream import MeariVideoBridge, _finish_uninterrupted
from .meari_transport.live_quality import EXPLICIT_STREAM_IDS
from .meari_hdd import DATA_KEY, async_query_hdd, validate_request
from .coordinator import OrviboSmartControlCoordinator
from .device_types import DeviceCategory, classify_device
from .selection import selected_device_ids

_LOGGER = logging.getLogger(__name__)
INTEGRATION_RESOLUTION = "integration"


async def _async_set_stream_resolution(entity: Camera, call: Any) -> None:
    if not isinstance(entity, OrviboLiveCamera) or isinstance(entity, OrviboHddCamera):
        raise HomeAssistantError("请选择欧瑞博实时摄像头实体")
    await entity.async_set_stream_resolution(call.data["resolution"])


async def _async_camera_ptz(entity: Camera, call: Any) -> None:
    if not isinstance(entity, OrviboLiveCamera) or isinstance(entity, OrviboHddCamera):
        raise HomeAssistantError("请选择欧瑞博实时摄像头实体")
    await entity.async_camera_ptz(call.data["direction"])


try:
    _PLACEHOLDER_IMAGE = (
        Path(__file__).with_name("snapshot_placeholder.png").read_bytes()
    )
except OSError:
    _PLACEHOLDER_IMAGE = None


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: OrviboSmartControlCoordinator = hass.data[DOMAIN][config_entry.entry_id]
    selected_ids = selected_device_ids(config_entry.options, coordinator.devices)
    entities = []
    for device_id, device in coordinator.devices.items():
        if device_id not in selected_ids:
            continue
        if classify_device(device) == DeviceCategory.DOOR_LOCK:
            entities.append(OrviboLockSnapshotCamera(coordinator, device))

    def selected_video_devices() -> dict[str, dict[str, Any]]:
        selected = selected_device_ids(config_entry.options, coordinator.devices)
        return {
            device_id: device for device_id, device in coordinator.devices.items()
            if device_id in selected and camera_stream_supported(device)
        }

    video_devices = selected_video_devices()
    if video_devices:
        platform = async_get_current_platform()
        platform.async_register_entity_service(
            "set_camera_stream_resolution",
            {vol.Required("resolution"): vol.In(
                (INTEGRATION_RESOLUTION, *map(str, sorted(EXPLICIT_STREAM_IDS))),
            )},
            _async_set_stream_resolution,
        )
        platform.async_register_entity_service(
            "camera_ptz",
            {vol.Required("direction"): vol.In(PTZ_DIRECTIONS)},
            _async_camera_ptz,
        )
        bootstrap = LiveCameraBootstrap(coordinator, async_get_clientsession(hass))
        try:
            descriptions = await bootstrap.discover(video_devices)
        except (ValueError, OSError, TimeoutError):
            # Raise before adding entities so a platform retry cannot duplicate locks.
            raise PlatformNotReady("摄像机设备或录像机通道清单暂时不可用，将自动重试") from None
        binary = get_ffmpeg_manager(hass).binary
        quality = config_entry.options.get(CONF_CAMERA_STREAM_QUALITY, DEFAULT_CAMERA_STREAM_QUALITY)
        if quality not in CAMERA_STREAM_QUALITIES:
            quality = DEFAULT_CAMERA_STREAM_QUALITY
        known_channels: dict[tuple[str, int], OrviboLiveCamera] = {}

        def new_cameras(descriptions: list[LiveCameraDescription]) -> list[OrviboLiveCamera]:
            current_devices = selected_video_devices()
            cameras = []
            for description in descriptions:
                key = (description.device_id, description.channel_id)
                device = current_devices.get(description.device_id)
                if device is None or device.get("uid") != description.vendor_id:
                    continue
                if known := known_channels.get(key):
                    if known._description.vendor_id == description.vendor_id:
                        known._update_ptz_support(description.ptz_supported)
                    continue
                live = OrviboLiveCamera(
                    coordinator, device, description, bootstrap, binary,
                    stream_quality=quality,
                )
                playback = OrviboHddCamera(
                    coordinator, device, description, bootstrap, binary,
                )
                live._playback = playback
                cameras.extend((live, playback))
                # Deduplicate by stable entity identity, even if vendor UID changes.
                known_channels[key] = live
            return cameras

        entities.extend(new_cameras(descriptions))
        discovery_task: asyncio.Task | None = None
        discovery_closed = False

        async def refresh_channels(_now: Any) -> None:
            nonlocal discovery_task
            if discovery_closed or discovery_task is not None:
                return
            devices = selected_video_devices()
            if not devices:
                return
            discovery_task = asyncio.current_task()
            try:
                descriptions = await bootstrap.discover(devices)
                if not discovery_closed:
                    if cameras := new_cameras(descriptions):
                        async_add_entities(cameras)
            except (ValueError, OSError, TimeoutError):
                # Do not discard working entities or log cloud credentials/errors.
                _LOGGER.debug("摄像机通道清单暂时不可用，将在下次发现时重试")
            finally:
                discovery_task = None

        cancel_timer = async_track_time_interval(hass, refresh_channels, timedelta(seconds=60))

        def stop_discovery() -> None:
            nonlocal discovery_closed
            discovery_closed = True
            cancel_timer()
            if discovery_task is not None:
                discovery_task.cancel()

        config_entry.async_on_unload(stop_discovery)
    if entities:
        async_add_entities(entities)


class OrviboLockSnapshotCamera(CoordinatorEntity, Camera):
    """门锁事件截图摄像头（静态快照，无实时流）。"""

    _attr_icon = "mdi:cctv"

    def __init__(self, coordinator: OrviboSmartControlCoordinator, device: dict[str, Any]):
        super().__init__(coordinator)
        Camera.__init__(self)
        self._device = device
        self._device_id = device.get("device_id", "")
        self._attr_unique_id = f"orvibo_smart_control_camera_{self._device_id}"
        self._attr_name = "门锁截图"
        self._attr_device_class = None
        self._image: bytes | None = None
        self._snapshot_revision = 0
        coordinator.register_lock_camera(self._device_id, self)

    def camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """返回最近一次事件截图；无截图时显示默认占位图。"""
        return self._image if self._image is not None else _PLACEHOLDER_IMAGE

    async def async_set_image(self, image: bytes | None) -> None:
        """事件到达时由 coordinator 推送最新截图。"""
        self._image = image
        self._snapshot_revision += 1
        if getattr(self, "hass", None) is not None:
            self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        manager = getattr(self.coordinator, "lock_media", None)
        if manager is not None:
            manager.unregister_camera(self._device_id, self)
        await super().async_will_remove_from_hass()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        # Camera state remains "idle" for stills. Changing an attribute also
        # refreshes last_updated, so dashboards reload newly persisted history.
        return {"snapshot_revision": self._snapshot_revision}

    @property
    def device_info(self) -> dict[str, Any]:
        """关联到门锁设备（与其他平台实体一致）。"""
        return {
            "identifiers": {(DOMAIN, self._device_id)},
            "name": self._device.get("device_name", "Orvibo Door Lock"),
            "manufacturer": "ORVIBO",
            "model": "Smart Lock",
            "sw_version": "1.0",
        }


class OrviboLiveCamera(CoordinatorEntity, Camera):
    """One selected Meari IPC or online NVR channel, using HA's HLS player."""

    _attr_icon = "mdi:cctv"
    _attr_supported_features = CameraEntityFeature.STREAM
    _attr_should_poll = False
    _attr_brand = "ORVIBO"

    def __init__(
        self, coordinator: OrviboSmartControlCoordinator, device: dict[str, Any],
        description: LiveCameraDescription, bootstrap: LiveCameraBootstrap,
        ffmpeg_binary: str,
        *, stream_quality: str = DEFAULT_CAMERA_STREAM_QUALITY,
    ) -> None:
        super().__init__(coordinator)
        Camera.__init__(self)
        self._device = device
        self._description = description
        self._attr_unique_id = (
            f"orvibo_smart_control_live_{description.device_id}_{description.channel_id}"
        )
        self._attr_name = (
            f"{device.get('device_name') or '录像机'} 通道 {description.channel_id}"
            if description.is_nvr else f"{device.get('device_name') or '摄像机'} 实时画面"
        )
        self._bootstrap = bootstrap
        self._ffmpeg_binary = ffmpeg_binary
        self._stream_quality = stream_quality
        self._live_stream_id: int | None = None
        self._stream_lock = asyncio.Lock()
        self._bridge = self._new_live_bridge(None)
        self._closed = False
        self._playback = None
        self._ptz_supported = description.ptz_supported
        self._ptz_lock = asyncio.Lock()
        self._ptz_task: asyncio.Task | None = None

    def _new_live_bridge(self, stream_id: int | None) -> MeariVideoBridge:
        return MeariVideoBridge(
            self._ffmpeg_binary, lambda: self._bootstrap.context(self._description),
            stream_quality=self._stream_quality, live_stream_id=stream_id,
        )

    def _update_ptz_support(self, supported: bool) -> None:
        if self._ptz_supported != supported:
            self._ptz_supported = supported
            if getattr(self, "hass", None) is not None:
                self.async_write_ha_state()

    async def async_camera_ptz(self, direction: str) -> None:
        async with self._ptz_lock:
            device = self.coordinator.devices.get(self._description.device_id, {})
            if self._closed or device.get("uid") != self._description.vendor_id:
                raise HomeAssistantError("摄像头已离线或设备已更换")
            if not self._ptz_supported:
                raise HomeAssistantError("当前摄像头或通道不支持云台控制")
            self._ptz_task = asyncio.create_task(
                self._bootstrap.async_camera_ptz(self._description, direction),
            )
            try:
                await self._ptz_task
            except ValueError as error:
                if str(error) == "ptz_unsupported":
                    self._update_ptz_support(False)
                    raise HomeAssistantError("当前摄像头或通道不支持云台控制") from None
                if str(error) == "ptz_stop_unconfirmed":
                    raise HomeAssistantError("云台停止命令未确认，可重新调用停止") from None
                raise HomeAssistantError("云台命令发送失败，请检查摄像头和云端连接") from None
            except (OSError, TimeoutError):
                raise HomeAssistantError("云台命令发送失败，请检查摄像头和云端连接") from None
            finally:
                self._ptz_task = None

    async def async_set_stream_resolution(self, resolution: str) -> None:
        """Replace the stream for this channel on the next playback request."""
        if resolution == INTEGRATION_RESOLUTION:
            stream_id = None
        else:
            stream_id = next((key for key, _ in self._description.resolutions if str(key) == resolution), None)
            if stream_id is None:
                raise HomeAssistantError("当前摄像头不支持此分辨率")
        async with self._stream_lock:
            if self._closed:
                raise HomeAssistantError("摄像头已离线")
            if stream_id == self._live_stream_id:
                return

            async def switch() -> None:
                bridge = self._new_live_bridge(stream_id)
                stream = self.stream
                if stream is not None:
                    # Keep the HA Stream object and its preload preference. Only
                    # bind localhost here; the stream reader starts the new feed.
                    source = await bridge.async_start()
                    try:
                        stream.update_source(source)
                    except Exception:
                        await bridge.async_close()
                        raise
                old, self._bridge = self._bridge, bridge
                self._live_stream_id = stream_id
                try:
                    await old.async_close()
                finally:
                    self.async_write_ha_state()

            await _finish_uninterrupted(switch())

    @property
    def use_stream_for_stills(self) -> bool:
        """Reuse HA's decoded keyframe instead of opening another P2P session."""
        return True

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None,
    ) -> bytes | None:
        stream = await self.async_create_stream()
        if stream is None:
            return None
        return await stream.async_get_image(width=width, height=height)

    async def async_create_stream(self):
        while not self._closed:
            async with self._stream_lock:
                bridge = self._bridge
            try:
                # Establish P2P before HA's source and PyAV open timeouts start.
                await bridge.async_prepare()
            except (ValueError, OSError, RuntimeError, TimeoutError):
                if bridge is self._bridge and not self._closed:
                    raise HomeAssistantError("摄像机暂时无法建立视频连接，请稍后重试") from None
            async with self._stream_lock:
                if not self._closed and bridge is self._bridge:
                    return await super().async_create_stream()
        return None

    async def stream_source(self) -> str | None:
        if self._closed:
            return None
        return await self._bridge.async_start()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self._async_stop,
        ))

    async def _async_stop(self, _event: Any = None) -> None:
        self._closed = True

        async def cleanup() -> None:
            if self._ptz_task is not None:
                task = self._ptz_task
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            async with self._stream_lock:
                await self._release_stream()

        await _finish_uninterrupted(cleanup())

    async def _release_stream(self, *, reset: bool = False) -> None:
        try:
            # Interrupt the localhost reader before joining HA's stream thread.
            await self._bridge.async_close()
        finally:
            stream = self.stream
            if reset:
                self.stream = None
            if stream is not None:
                settings = getattr(stream, "dynamic_stream_settings", None)
                if settings is not None:
                    settings.preload_stream = False
                elif hasattr(stream, "keepalive"):
                    stream.keepalive = False
                await stream.stop()

    async def async_will_remove_from_hass(self) -> None:
        await self._async_stop()
        await super().async_will_remove_from_hass()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "channel_id": self._description.channel_id,
            "video_transport": "meari_xts",
            "video_stage": self._bridge.last_stage,
            "output_codec": "h264",
            "audio_supported": False,
            "video_mode": "live",
            "ptz_supported": self._ptz_supported,
            "hdd_playback_supported": self._description.is_nvr,
            "hdd_playback_entity_id": (
                getattr(self._playback, "entity_id", None) if self._description.is_nvr else None
            ),
            "playback_supported": True,
            "playback_entity_id": getattr(self._playback, "entity_id", None),
            "recording_storage": "hdd" if self._description.is_nvr else "sd_card",
            **({
                "stream_resolution": INTEGRATION_RESOLUTION if self._live_stream_id is None else str(self._live_stream_id),
                "stream_resolution_options": {
                    INTEGRATION_RESOLUTION: "跟随集成设置",
                    **{str(key): label for key, label in self._description.resolutions},
                },
            } if self._description.resolutions else {}),
            "video_diagnostics": self._bridge.diagnostics,
        }

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, self._description.device_id)},
            "name": self._device.get("device_name") or "ORVIBO Camera",
            "manufacturer": "ORVIBO",
            "model": "NVR" if self._description.is_nvr else "Camera",
        }


class OrviboHddCamera(OrviboLiveCamera):
    """Demand driven HDD/SD player; choosing a timestamp creates a fresh session."""

    _attr_icon = "mdi:filmstrip"

    def __init__(self, coordinator, device, description, bootstrap, ffmpeg_binary):
        super().__init__(coordinator, device, description, bootstrap, ffmpeg_binary)
        storage = "hdd" if description.is_nvr else "sd"
        self._attr_unique_id = f"orvibo_smart_control_{storage}_{description.device_id}_{description.channel_id}"
        self._attr_name = (
            f"{device.get('device_name') or '录像机'} 通道 {description.channel_id} 硬盘回放"
            if description.is_nvr else f"{device.get('device_name') or '摄像机'} 存储卡回放"
        )
        self._position = None
        self._selection_lock = asyncio.Lock()
        self._query_task = None
        self._hdd_stage = "select_recording"
        self._bridge = self._new_bridge()

    def _new_bridge(self):
        async def context():
            if self._position is None:
                raise ValueError("hdd_selection_required")
            position = self._position
            result = await self._bootstrap.context(self._description)
            result["hdd"] = {"operation": "playback", "date": position}
            return result
        return MeariVideoBridge(self._ffmpeg_binary, context, source_mode="playback")

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.hass.data.setdefault(DATA_KEY, {})[self.entity_id] = self

    async def _release_player(self):
        await self._release_stream(reset=True)

    async def async_select_recording(self, date):
        request = validate_request({"operation": "playback", "date": date})
        async with self._selection_lock:
            if self._closed:
                raise ValueError("hdd_entity_unavailable")
            # Finish the entire transition if the service caller disconnects.
            async def select():
                await self._release_player()
                self._position = request["date"]
                self._bridge = self._new_bridge()
                self._hdd_stage = "playback_selected"
                self.async_write_ha_state()
            await _finish_uninterrupted(select())

    async def async_stop_recording(self):
        async with self._selection_lock:
            async def stop():
                self._position = None
                await self._release_player()
                self._hdd_stage = "select_recording"
                self.async_write_ha_state()
            await _finish_uninterrupted(stop())

    async def async_search_recordings(self, operation, date):
        request = validate_request({"operation": operation, "date": date})
        if operation not in ("month", "day"):
            raise ValueError("hdd_query_required")
        if self._closed:
            raise ValueError("hdd_entity_unavailable")
        if self._query_task is not None:
            return {"stage": "hdd_query_in_progress"}
        task = asyncio.current_task()
        self._query_task = task
        try:
            async with asyncio.timeout(110):
                context = await self._bootstrap.context(self._description)
                context["hdd"] = request
                return await async_query_hdd(context)
        except TimeoutError:
            return {"stage": "hdd_query_timeout"}
        finally:
            if self._query_task is task:
                self._query_task = None

    async def async_create_stream(self):
        if self._closed or self._position is None:
            return None
        bridge = self._bridge
        try:
            await bridge.async_prepare()
        except (ValueError, OSError, RuntimeError, TimeoutError):
            raise HomeAssistantError("录像回放暂时无法连接，请重新选择录像片段") from None
        async with self._selection_lock:
            if self._closed or self._position is None or self._bridge is not bridge:
                return None
            return await Camera.async_create_stream(self)

    async def stream_source(self):
        if self._closed or self._position is None:
            return None
        return await self._bridge.async_start()

    async def async_camera_image(self, width=None, height=None):
        # Dashboard thumbnails must not consume a selected playback session.
        return _PLACEHOLDER_IMAGE

    async def _async_stop(self, _event=None):
        self._closed = True
        registry = self.hass.data.get(DATA_KEY, {}) if getattr(self, "hass", None) else {}
        if registry.get(getattr(self, "entity_id", None)) is self:
            registry.pop(self.entity_id, None)
        async def stop():
            if self._query_task is not None and self._query_task is not asyncio.current_task():
                task = self._query_task
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            async with self._selection_lock:
                self._position = None
                await self._release_player()
        await _finish_uninterrupted(stop())

    @property
    def extra_state_attributes(self):
        return {
            "channel_id": self._description.channel_id,
            "video_mode": "hdd_playback" if self._description.is_nvr else "sd_playback",
            "video_transport": "meari_xts",
            "hdd_playback_supported": self._description.is_nvr,
            "playback_supported": True,
            "recording_storage": "hdd" if self._description.is_nvr else "sd_card",
            "audio_supported": False,
            "device_calendar_time": True, "recording_start": self._position,
            "video_stage": self._bridge.last_stage if self._position else self._hdd_stage,
            "video_diagnostics": self._bridge.diagnostics,
        }
