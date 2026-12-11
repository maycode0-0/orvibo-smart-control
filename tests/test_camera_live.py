"""Camera platform selection, shared stills and unload/HA-stop lifecycle."""
import importlib
import asyncio
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch


def load_camera_module():
    root = Path(__file__).parents[1] / "custom_components" / "orvibo_smart_control"
    package_name = "orvibo_live_camera_platform_tests"
    if f"{package_name}.camera" in sys.modules:
        return sys.modules[f"{package_name}.camera"]
    package = types.ModuleType(package_name)
    package.__path__ = [str(root)]
    sys.modules[package_name] = package

    class Camera:
        def __init__(self):
            self.stream = None

        async def async_create_stream(self):
            return self.stream

    class CoordinatorEntity:
        def __init__(self, coordinator):
            self.coordinator = coordinator
            self.removers = []

        async def async_added_to_hass(self):
            pass

        async def async_will_remove_from_hass(self):
            pass

        def async_on_remove(self, callback):
            self.removers.append(callback)

        def async_write_ha_state(self):
            pass

    modules = {}
    for name, attrs in (
        ("homeassistant.components.camera", {"Camera": Camera, "CameraEntityFeature": types.SimpleNamespace(STREAM=2)}),
        ("homeassistant.components.ffmpeg", {"get_ffmpeg_manager": lambda hass: types.SimpleNamespace(binary="ffmpeg")} ),
        ("homeassistant.const", {"EVENT_HOMEASSISTANT_STOP": "homeassistant_stop"}),
        ("homeassistant.exceptions", {"PlatformNotReady": type("PlatformNotReady", (Exception,), {}), "HomeAssistantError": type("HomeAssistantError", (Exception,), {})}),
        ("homeassistant.helpers.aiohttp_client", {"async_get_clientsession": lambda hass: object()}),
        ("homeassistant.config_entries", {"ConfigEntry": object}),
        ("homeassistant.core", {"HomeAssistant": object}),
        ("homeassistant.helpers.entity_platform", {
            "AddEntitiesCallback": object, "async_get_current_platform": MagicMock(),
        }),
        ("homeassistant.helpers.event", {"async_track_time_interval": MagicMock(return_value=MagicMock())}),
        ("homeassistant.helpers.update_coordinator", {"CoordinatorEntity": CoordinatorEntity}),
        (f"{package_name}.coordinator", {"OrviboSmartControlCoordinator": object}),
    ):
        module = types.ModuleType(name)
        for key, value in attrs.items():
            setattr(module, key, value)
        modules[name] = module
    with patch.dict(sys.modules, modules):
        return importlib.import_module(f"{package_name}.camera")


class CameraLiveTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_camera_module()

    def platform(self, options=None):
        coordinator = types.SimpleNamespace(devices={
            "nvr": {"device_id": "nvr", "uid": "vendor-nvr", "device_type_raw": 162, "device_name": "录像机"},
            "other": {"device_id": "other", "device_type_raw": 14, "camera_type": 4},
            "lock": {"device_id": "lock", "device_type_raw": 522},
        }, register_lock_camera=MagicMock())
        hass = types.SimpleNamespace(data={"orvibo_smart_control": {"entry": coordinator}})
        removers = []
        entry = types.SimpleNamespace(entry_id="entry", options=options or {},
            async_on_unload=removers.append, removers=removers)
        return coordinator, hass, entry

    async def discovery_platform(self, initial):
        coordinator, hass, entry = self.platform({"selected_device_ids": ["nvr"]})
        bootstrap = types.SimpleNamespace(discover=AsyncMock(return_value=initial))
        entities = []
        cancel_timer = MagicMock()
        with patch.object(self.module, "LiveCameraBootstrap", return_value=bootstrap), \
                patch.object(self.module, "async_track_time_interval", return_value=cancel_timer, create=True) as timer:
            await self.module.async_setup_entry(hass, entry, entities.extend)
        timer.assert_called_once()
        self.assertEqual(timer.call_args.args[2].total_seconds(), 60)
        return coordinator, entry, entities, bootstrap, timer.call_args.args[1], cancel_timer

    def descriptions(self, *channels):
        return [self.module.LiveCameraDescription("nvr", "vendor-nvr", c, True) for c in channels]

    async def test_ptz_service_targets_live_channels_and_updates_discovered_capability(self):
        platform = self.module.async_get_current_platform.return_value
        platform.reset_mock()
        original = self.descriptions(1, 3)
        coordinator, entry, entities, bootstrap, refresh, _ = await self.discovery_platform(original)
        bootstrap.async_camera_ptz = AsyncMock()
        registrations = {
            name: (schema, handler)
            for name, schema, handler in (call.args for call in platform.async_register_entity_service.call_args_list)
        }
        schema, handler = registrations["camera_ptz"]
        call = types.SimpleNamespace(data={"direction": next(iter(schema.values()))("right")})
        live, playback, other, _ = entities
        supported = self.module.LiveCameraDescription("nvr", "vendor-nvr", 1, True, ptz_supported=True)
        bootstrap.discover.return_value = [supported, original[1]]
        await refresh(None)
        self.assertTrue(live.extra_state_attributes["ptz_supported"])
        self.assertNotIn("ptz_supported", playback.extra_state_attributes)
        await handler(live, call)
        bootstrap.async_camera_ptz.assert_awaited_once_with(original[0], "right")
        for entity in (playback, other):
            with self.assertRaises(self.module.HomeAssistantError):
                await handler(entity, call)
        coordinator.devices["nvr"]["uid"] = "replacement-vendor"
        with self.assertRaises(self.module.HomeAssistantError):
            await handler(live, call)
        self.assertEqual(bootstrap.async_camera_ptz.await_count, 1)
        for remove in entry.removers:
            remove()

    async def test_unload_cancels_ptz_command_before_releasing_entity(self):
        supported = self.module.LiveCameraDescription("nvr", "vendor-nvr", 1, True, ptz_supported=True)
        _, entry, (live, _), bootstrap, _, _ = await self.discovery_platform([supported])
        started = asyncio.Event()
        cleanup = asyncio.Event()

        async def move(*_args):
            try:
                started.set()
                await asyncio.Future()
            finally:
                cleanup.set()

        bootstrap.async_camera_ptz = move
        task = asyncio.create_task(live.async_camera_ptz("left"))
        await asyncio.wait_for(started.wait(), 2)
        await live.async_will_remove_from_hass()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(cleanup.is_set())
        for remove in entry.removers:
            remove()

    async def test_recovered_channel_is_added_once_without_starting_video(self):
        _, entry, entities, bootstrap, refresh, _ = await self.discovery_platform(self.descriptions(1))
        original = entities[:]
        bootstrap.discover.return_value = self.descriptions(1, 3, 3)
        await refresh(None)
        await refresh(None)
        self.assertEqual([e._description.channel_id for e in entities], [1, 1, 3, 3])
        self.assertEqual(entities[:2], original)
        self.assertEqual(len({e._attr_unique_id for e in entities}), 4)
        self.assertIs(entities[2]._playback, entities[3])
        self.assertTrue(all(e._bridge.diagnostics["connection_attempts"] == 0 for e in entities))
        for remove in entry.removers:
            remove()

    async def test_empty_or_failed_discovery_keeps_entities_and_retries_privately(self):
        _, entry, entities, bootstrap, refresh, _ = await self.discovery_platform(self.descriptions(1))
        original = entities[:]
        bootstrap.discover.return_value = []
        await refresh(None)
        self.assertEqual(entities, original)
        for error in (ValueError, OSError, TimeoutError):
            bootstrap.discover.side_effect = error("PRIVATE_TOKEN")
            with self.assertLogs(self.module._LOGGER, level="DEBUG") as logs:
                await refresh(None)
            self.assertNotIn("PRIVATE_TOKEN", repr(logs.output))
            self.assertEqual(entities, original)
        bootstrap.discover.side_effect = None
        bootstrap.discover.return_value = self.descriptions(1, 3)
        await refresh(None)
        self.assertEqual(len(entities), 4)
        for remove in entry.removers:
            remove()

    async def test_initially_empty_channel_list_can_recover(self):
        _, entry, entities, bootstrap, refresh, _ = await self.discovery_platform([])
        self.assertEqual(entities, [])
        bootstrap.discover.return_value = self.descriptions(3)
        await refresh(None)
        self.assertEqual([e._description.channel_id for e in entities], [3, 3])
        for remove in entry.removers:
            remove()

    async def test_overlapping_discovery_ticks_do_not_queue_or_duplicate(self):
        _, entry, entities, bootstrap, refresh, _ = await self.discovery_platform(self.descriptions(1))
        started, release = asyncio.Event(), asyncio.Event()

        async def discover(_devices):
            started.set()
            await release.wait()
            return self.descriptions(1, 3)

        bootstrap.discover.side_effect = discover
        task = asyncio.create_task(refresh(None))
        await started.wait()
        await refresh(None)
        self.assertEqual(bootstrap.discover.await_count, 2)
        release.set()
        await task
        self.assertEqual(len(entities), 4)
        for remove in entry.removers:
            remove()

    async def test_unload_cancels_discovery_and_prevents_late_entity_addition(self):
        for suppress_cancel in (False, True):
            with self.subTest(suppress_cancel=suppress_cancel):
                _, entry, entities, bootstrap, refresh, cancel_timer = await self.discovery_platform(self.descriptions(1))
                started = asyncio.Event()

                async def discover(_devices):
                    started.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        if not suppress_cancel:
                            raise
                    return self.descriptions(1, 3)

                bootstrap.discover.side_effect = discover
                task = asyncio.create_task(refresh(None))
                await started.wait()
                for remove in entry.removers:
                    remove()
                await asyncio.gather(task, return_exceptions=True)
                self.assertEqual(task.cancelled(), not suppress_cancel)
                cancel_timer.assert_called_once()
                await refresh(None)
                self.assertEqual(bootstrap.discover.await_count, 2)
                self.assertEqual(len(entities), 2)

    async def test_refresh_respects_current_selection_before_and_after_cloud_request(self):
        _, entry, entities, bootstrap, refresh, _ = await self.discovery_platform(self.descriptions(1))
        entry.options["selected_device_ids"] = ["other"]
        await refresh(None)
        self.assertEqual(bootstrap.discover.await_count, 1)
        entry.options["selected_device_ids"] = ["nvr"]
        started, release = asyncio.Event(), asyncio.Event()

        async def discover(devices):
            self.assertEqual(list(devices), ["nvr"])
            started.set()
            await release.wait()
            return self.descriptions(1, 3)

        bootstrap.discover.side_effect = discover
        task = asyncio.create_task(refresh(None))
        await started.wait()
        entry.options["selected_device_ids"] = ["other"]
        release.set()
        await task
        self.assertEqual(len(entities), 2)
        for remove in entry.removers:
            remove()

    async def test_changed_vendor_identity_does_not_duplicate_existing_unique_ids(self):
        coordinator, entry, entities, bootstrap, refresh, _ = await self.discovery_platform(self.descriptions(1))
        coordinator.devices["nvr"]["uid"] = "replacement-vendor"
        # A request started with the old UID cannot register a new channel later.
        bootstrap.discover.return_value = self.descriptions(1, 3)
        await refresh(None)
        self.assertEqual(len(entities), 2)
        bootstrap.discover.return_value = [
            self.module.LiveCameraDescription("nvr", "replacement-vendor", c, True)
            for c in (1, 3)
        ]
        await refresh(None)
        self.assertEqual(len(entities), 4)
        self.assertEqual(entities[0]._description.vendor_id, "vendor-nvr")
        self.assertEqual(entities[2]._description.vendor_id, "replacement-vendor")
        self.assertEqual(len({e._attr_unique_id for e in entities}), 4)
        for remove in entry.removers:
            remove()

    async def test_selected_nvr_gets_two_cameras_joined_to_existing_device(self):
        _, hass, entry = self.platform({"selected_device_ids": ["nvr"]})
        descriptors = [self.module.LiveCameraDescription("nvr", "vendor-nvr", c, True) for c in (1, 3)]
        bootstrap = types.SimpleNamespace(discover=AsyncMock(return_value=descriptors))
        entities = []
        with patch.object(self.module, "LiveCameraBootstrap", return_value=bootstrap):
            await self.module.async_setup_entry(hass, entry, entities.extend)
        self.assertEqual([e._description.channel_id for e in entities], [1, 1, 3, 3])
        self.assertEqual([e._attr_name for e in entities], ["录像机 通道 1", "录像机 通道 1 硬盘回放", "录像机 通道 3", "录像机 通道 3 硬盘回放"])
        self.assertEqual(entities[0].device_info["identifiers"], {("orvibo_smart_control", "nvr")})
        self.assertNotEqual(entities[0]._attr_unique_id, entities[1]._attr_unique_id)
        self.assertEqual(list(bootstrap.discover.call_args.args[0]), ["nvr"])

    async def test_selected_s1_gets_live_and_storage_card_playback_without_changing_nvr_ids(self):
        coordinator, hass, entry = self.platform({"selected_device_ids": ["s1"]})
        coordinator.devices["s1"] = {"device_id": "s1", "uid": "vendor-s1",
            "device_type_raw": 14, "camera_type": 9, "device_name": "巨目2K智能摄像机S1"}
        description = self.module.LiveCameraDescription("s1", "vendor-s1", 0, False)
        bootstrap = types.SimpleNamespace(discover=AsyncMock(return_value=[description]))
        entities = []
        with patch.object(self.module, "LiveCameraBootstrap", return_value=bootstrap):
            await self.module.async_setup_entry(hass, entry, entities.extend)
        self.assertEqual(len(entities), 2)
        live, playback = entities
        playback.entity_id = "camera.s1_sd"
        self.assertEqual(live._attr_unique_id, "orvibo_smart_control_live_s1_0")
        self.assertEqual(playback._attr_unique_id, "orvibo_smart_control_sd_s1_0")
        self.assertEqual(playback._attr_name, "巨目2K智能摄像机S1 存储卡回放")
        self.assertEqual(playback.device_info["identifiers"], {("orvibo_smart_control", "s1")})
        self.assertEqual(playback.extra_state_attributes["video_mode"], "sd_playback")
        self.assertEqual(playback.extra_state_attributes["recording_storage"], "sd_card")
        self.assertEqual(live.extra_state_attributes["playback_entity_id"], "camera.s1_sd")
        self.assertTrue(live.extra_state_attributes["playback_supported"])
        self.assertFalse(live.extra_state_attributes["hdd_playback_supported"])
        self.assertIsNone(live.extra_state_attributes["hdd_playback_entity_id"])
        self.assertEqual(list(bootstrap.discover.call_args.args[0]), ["s1"])
        nvr = self.module.LiveCameraDescription("nvr", "vendor-nvr", 3, True)
        old = self.module.OrviboHddCamera(coordinator, {}, nvr, bootstrap, "ffmpeg")
        self.assertEqual(old._attr_unique_id, "orvibo_smart_control_hdd_nvr_3")
        self.assertEqual(old.extra_state_attributes["video_mode"], "hdd_playback")

    async def test_deselected_nvr_and_other_sdk_do_not_start_cloud_discovery(self):
        _, hass, entry = self.platform({"selected_device_ids": ["other"]})
        entities = []
        with patch.object(self.module, "LiveCameraBootstrap") as bootstrap:
            await self.module.async_setup_entry(hass, entry, entities.extend)
        bootstrap.assert_not_called()
        self.assertEqual(entities, [])

    async def test_fluent_setting_applies_to_live_cameras_only(self):
        for setting, expected in (("fluent", "fluent"), ("default", "default"), ("bad", "default")):
            with self.subTest(setting=setting):
                _, hass, entry = self.platform({"selected_device_ids": ["nvr"], "camera_stream_quality": setting})
                description = self.module.LiveCameraDescription("nvr", "vendor-nvr", 3, True)
                bootstrap = types.SimpleNamespace(discover=AsyncMock(return_value=[description]))
                entities = []
                with patch.object(self.module, "LiveCameraBootstrap", return_value=bootstrap):
                    await self.module.async_setup_entry(hass, entry, entities.extend)
                live, playback = entities
                self.assertEqual(live._bridge.diagnostics["requested_quality"], expected)
                self.assertEqual(playback._bridge.diagnostics["source_mode"], "playback")
                self.assertIsNone(playback._bridge.diagnostics["requested_quality"])

    async def test_retry_does_not_add_partial_lock_entities(self):
        _, hass, entry = self.platform()
        bootstrap = types.SimpleNamespace(discover=AsyncMock(side_effect=ValueError("SECRET")))
        entities = []
        with patch.object(self.module, "LiveCameraBootstrap", return_value=bootstrap):
            with self.assertRaises(self.module.PlatformNotReady) as error:
                await self.module.async_setup_entry(hass, entry, entities.extend)
        self.assertNotIn("SECRET", str(error.exception))
        self.assertEqual(entities, [])
        self.assertEqual(entry.removers, [])

    async def test_lock_snapshot_can_restore_before_added_and_updates_state_when_loaded(self):
        coordinator, _, _ = self.platform()
        coordinator.lock_media = types.SimpleNamespace(unregister_camera=MagicMock())
        entity = self.module.OrviboLockSnapshotCamera(coordinator, coordinator.devices["lock"])
        entity.async_write_ha_state = MagicMock()
        coordinator.register_lock_camera.assert_called_once_with("lock", entity)
        await entity.async_set_image(b"restored")
        revision = entity.extra_state_attributes["snapshot_revision"]
        self.assertEqual(entity.camera_image(), b"restored")
        entity.async_write_ha_state.assert_not_called()
        entity.hass = object()
        await entity.async_set_image(b"new")
        self.assertGreater(entity.extra_state_attributes["snapshot_revision"], revision)
        self.assertEqual(entity.camera_image(), b"new")
        entity.async_write_ha_state.assert_called_once()
        await entity.async_will_remove_from_hass()
        coordinator.lock_media.unregister_camera.assert_called_once_with("lock", entity)

    def entity(self):
        description = self.module.LiveCameraDescription("nvr", "private-vendor", 1, True)
        bootstrap = types.SimpleNamespace(context=AsyncMock(return_value={"secret": "TOKEN"}))
        entity = self.module.OrviboLiveCamera(object(), {"device_name": "NVR"}, description, bootstrap, "ffmpeg")
        entity._bridge = types.SimpleNamespace(async_start=AsyncMock(return_value="http://127.0.0.1/private.ts"), async_prepare=AsyncMock(), async_close=AsyncMock(), last_stage="idle", diagnostics={})
        return entity

    async def test_stream_is_demand_driven_and_stills_share_ha_stream(self):
        entity = self.entity()
        self.assertTrue(entity.use_stream_for_stills)
        entity._bridge.async_start.assert_not_called()
        self.assertEqual(await entity.stream_source(), "http://127.0.0.1/private.ts")
        stream = types.SimpleNamespace(async_get_image=AsyncMock(return_value=b"jpeg"))
        entity.async_create_stream = AsyncMock(return_value=stream)
        self.assertEqual(await entity.async_camera_image(640, 360), b"jpeg")
        stream.async_get_image.assert_awaited_once_with(width=640, height=360)
        self.assertNotIn("private", repr(entity.extra_state_attributes))
        self.assertTrue(entity.extra_state_attributes["hdd_playback_supported"])

    async def test_remove_or_ha_stop_stops_stream_then_bridge_even_if_stream_fails(self):
        for error in (None, RuntimeError("stop failed")):
            entity = self.entity()
            order = []

            async def stop():
                order.append("stream")
                if error:
                    raise error

            async def close():
                order.append("bridge")

            entity.stream = types.SimpleNamespace(stop=stop, dynamic_stream_settings=types.SimpleNamespace(preload_stream=True))
            entity._bridge.async_close.side_effect = close
            if error:
                with self.assertRaises(RuntimeError):
                    await entity._async_stop()
            else:
                await entity.async_will_remove_from_hass()
            self.assertEqual(order, ["bridge", "stream"])
            self.assertFalse(entity.stream.dynamic_stream_settings.preload_stream)
            self.assertIsNone(await entity.stream_source())

    async def test_warmup_precedes_base_stream_creation_and_closed_cannot_restart(self):
        entity = self.entity()
        entity.stream = object()
        self.assertIs(await entity.async_create_stream(), entity.stream)
        entity._bridge.async_prepare.assert_awaited_once()
        entity._closed = True
        self.assertIsNone(await entity.async_create_stream())
        self.assertEqual(entity._bridge.async_prepare.await_count, 1)

    async def test_warmup_failure_does_not_expose_private_message(self):
        entity = self.entity()
        entity._bridge.async_prepare.side_effect = RuntimeError("TOKEN-SECRET")
        with self.assertRaises(self.module.HomeAssistantError) as error:
            await entity.async_create_stream()
        self.assertNotIn("TOKEN", str(error.exception))

    async def test_resolution_releases_old_stream_and_changes_only_the_target_channel(self):
        entity, other = self.entity(), self.entity()
        entity._description = self.module.LiveCameraDescription(
            "nvr", "private-vendor", 1, True, ((100, "标清 · 640×360"), (101, "高清 · 1920×1080")),
        )
        bridge = entity._bridge
        stream = types.SimpleNamespace(update_source=MagicMock(), stop=AsyncMock(), keepalive=True)
        entity.stream = stream
        service = self.module._async_set_stream_resolution
        with self.assertRaisesRegex(self.module.HomeAssistantError, "不支持"):
            await service(entity, types.SimpleNamespace(data={"resolution": "103"}))
        bridge.async_close.assert_not_awaited()
        self.assertNotIn("stream_resolution_options", other.extra_state_attributes)
        with patch.object(self.module.MeariVideoBridge, "async_start", AsyncMock(return_value="http://127.0.0.1/new.ts")):
            await service(entity, types.SimpleNamespace(data={"resolution": "101"}))
            bridge.async_close.assert_awaited_once()
            stream.update_source.assert_called_once_with("http://127.0.0.1/new.ts")
            stream.stop.assert_not_awaited()
            self.assertTrue(stream.keepalive)
            self.assertIs(entity.stream, stream)
            self.assertEqual(entity.extra_state_attributes["stream_resolution"], "101")
            self.assertEqual(entity._bridge._live_stream_id, 101)
            self.assertEqual(entity._bridge.diagnostics["connection_attempts"], 0)
            other._bridge.async_close.assert_not_awaited()
            await service(entity, types.SimpleNamespace(data={"resolution": "integration"}))
            self.assertIsNone(entity._bridge._live_stream_id)

    async def test_added_entity_registers_removable_ha_stop_callback(self):
        entity = self.entity()
        entity.hass = types.SimpleNamespace(bus=types.SimpleNamespace(async_listen_once=MagicMock(return_value="unsubscribe")))
        await entity.async_added_to_hass()
        event, callback = entity.hass.bus.async_listen_once.call_args.args
        self.assertEqual(event, "homeassistant_stop")
        self.assertEqual(entity.removers, ["unsubscribe"])
        await callback(object())
        entity._bridge.async_close.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
