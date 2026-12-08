"""Verify Models entities, schedule controls and API failure isolation."""

from datetime import UTC, datetime
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from test_session_and_devices import ROOT, load_objects
from test_restart_coordinator import coordinator


class CoordinatorEntity:
    def __class_getitem__(cls, _):
        return cls

    def __init__(self, value):
        self.coordinator = value

    @property
    def available(self):
        return self.coordinator.last_update_success


class ModelsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.namespace = load_objects("entity.py", {"CrealityCloudEntity", "CrealityCloudModelsEntity"}, {
            "CoordinatorEntity": CoordinatorEntity, "CrealityCloudCoordinator": object,
            "DeviceInfo": dict, "DOMAIN": "creality_cloud_dev",
        })
        self.sensors = load_objects("sensor.py", {"CrealityCloudModelsSensor", "CrealityCloudTaskProgressSensor",
            "parse_datetime", "progress_value", "progress_attributes", "MODELS_SENSOR_KEYS", "TASK_PROGRESS_KEYS"}, {
            **self.namespace, "SensorEntity": type("SensorEntity", (), {}),
            "SensorDeviceClass": SimpleNamespace(TIMESTAMP="timestamp"), "datetime": datetime,
        })
        self.switches = load_objects("switch.py", {"CrealityCloudModelsScheduleSwitch"}, {
            **self.namespace, "SwitchEntity": type("SwitchEntity", (), {}),
            "SwitchEntityDescription": SimpleNamespace, "CrealityCloudApiError": ConnectionError,
            "HomeAssistantError": RuntimeError,
        })
        self.models = {
            "defaultCategory": {"category": "Impresoras 3D", "subcategory": "Otro"},
            "availableCount": 7, "lastModel": {"name": "Diseño último", "id": "42", "url": "https://example.com/42"},
            "lastUploadAt": "2026-10-25T08:00:00Z", "nextUploadAt": "2026-10-26T08:00:00Z",
            "uploadsToday": 2, "enabled": True, "dailyLimit": 5, "timezone": "Europe/Madrid",
        }
        self.cc = SimpleNamespace(data={"models": self.models}, last_update_success=True,
                                  async_set_models_enabled=AsyncMock())
        self.entry = SimpleNamespace(entry_id="existing", data={"url": "http://ha:8088"},
            runtime_data=SimpleNamespace(coordinator=self.cc, account_device_id="account-device"))

    def sensor(self, key):
        return self.sensors["CrealityCloudModelsSensor"](self.entry, key)

    def test_model_values_and_separate_device_linked_to_existing_account(self):
        values = {key: self.sensor(key).native_value for key in self.sensors["MODELS_SENSOR_KEYS"]}
        self.assertEqual(values, {
            "default_category": "Impresoras 3D / Otro", "available": 7,
            "last_model_upload": "Diseño último", "last_upload": datetime(2026, 10, 25, 8, tzinfo=UTC),
            "next_upload": datetime(2026, 10, 26, 8, tzinfo=UTC), "uploads_today": 2, "progress": "2/5",
        })
        entity = self.sensor("available")
        self.assertEqual(entity._attr_unique_id, "existing_models_available")
        self.assertEqual(entity.device_info["identifiers"], {("creality_cloud_dev", "existing:models")})
        self.assertEqual(entity.device_info["via_device_id"], "account-device")
        self.assertEqual(entity.device_info["model"], "Creality Cloud Models")

    def test_task_progress_uses_remote_limit_and_original_execution_time(self):
        task = {"dailyCount": 0, "dailyLimit": 1, "configuredDailyLimit": 6, "enabled": True,
                "lastRunAt": "2026-12-08T10:56:38Z", "lastStatus": "failed", "lastMessage": "Publicado"}
        self.cc.data["tasks"] = {"comments": task}
        sensor = self.sensors["CrealityCloudTaskProgressSensor"](self.entry, "comments")
        self.assertEqual(sensor._attr_unique_id, "existing_progress_comments")
        self.assertTrue(sensor.available)
        self.assertEqual(sensor.native_value, "0/1")
        self.assertIsNone(sensor.extra_state_attributes["available_in_cloud"])
        self.assertIsNone(sensor.extra_state_attributes["missing_days"])
        task.update(dailyCount=1, lastStatus="success", availableInCloud=True, missingDays=0,
                    availabilityCheckedAt="2026-12-08T11:02:00Z")
        self.assertEqual(sensor.native_value, "1/1")
        self.assertEqual(sensor.extra_state_attributes, {
            "daily_count": 1, "daily_limit": 1, "enabled": True, "available_in_cloud": True,
            "availability_checked_at": "2026-12-08T11:02:00Z", "missing_days": 0,
            "last_run_at": "2026-12-08T10:56:38Z", "last_status": "success", "last_message": "Publicado",
        })
        task.update(dailyCount=0, dailyLimit=0, availableInCloud=False, missingDays=2)
        self.assertTrue(sensor.available)
        self.assertFalse(sensor.extra_state_attributes["available_in_cloud"])
        self.assertEqual(sensor.native_value, "0/0")
        task.pop("dailyLimit")
        self.assertIsNone(sensor.native_value)
        self.cc.last_update_success = False
        self.assertFalse(sensor.available)
        self.cc.last_update_success = True
        self.cc.data["tasks"].clear()
        self.assertFalse(sensor.available)

    async def test_setup_registers_one_translated_progress_sensor_per_module_and_account(self):
        setup = load_objects("sensor.py", {"async_setup_entry"}, {
            **self.sensors, "ACCOUNT_SENSORS": (), "callback": lambda fn: fn,
        })["async_setup_entry"]
        keys = {"checkin", "print", "downloads", "comments", "boosts", "likes", "makenow", "collections"}
        self.cc.data["tasks"] = {key: {"dailyCount": 0, "dailyLimit": 1} for key in keys}
        self.cc.async_add_listener = lambda fn: fn
        all_ids = set()
        for account in ("first", "second"):
            added = []
            entry = SimpleNamespace(entry_id=account, runtime_data=self.entry.runtime_data, async_on_unload=lambda fn: None)
            await setup(None, entry, added.extend)
            progress = [s for s in added if s._attr_icon == "mdi:progress-check"]
            ids = {s._attr_unique_id for s in progress}
            self.assertEqual(len(progress), 9)
            self.assertEqual(ids, {f"{account}_progress_{key}" for key in keys} | {f"{account}_models_progress"})
            self.assertTrue(all_ids.isdisjoint(ids))
            all_ids.update(ids)
            for path in ("strings.json", "translations/en.json", "translations/es.json"):
                translated = json.loads((ROOT / path).read_text(encoding="utf-8"))["entity"]["sensor"]
                self.assertTrue(all(translated[s._attr_translation_key]["name"] for s in progress))

    def test_upload_progress_keeps_attempt_and_delivery_timestamps_separate(self):
        sensor = self.sensor("progress")
        self.models.update(lastStatus="failed", lastMessage="Error")
        self.assertEqual(sensor.extra_state_attributes["last_upload_at"], self.models["lastUploadAt"])
        self.assertIsNone(sensor.extra_state_attributes["last_run_at"])
        self.assertIsNone(sensor.extra_state_attributes["available_in_cloud"])
        self.models.update(lastRunAt="2026-10-25T09:00:00Z", availableInCloud=False, enabled=True)
        self.assertEqual(sensor.extra_state_attributes["last_run_at"], self.models["lastRunAt"])
        self.assertEqual(sensor.extra_state_attributes["last_status"], "failed")
        self.assertTrue(sensor.available)
        self.assertFalse(sensor.extra_state_attributes["available_in_cloud"])
        self.cc.data["models"] = None
        self.assertFalse(sensor.available)
        self.assertIsNone(sensor.native_value)

    def test_unknown_timestamps_offline_models_and_zero_are_distinct(self):
        self.models.update(lastUploadAt="bad", nextUploadAt="2026-10-25T08:00:00", uploadsToday=0)
        self.assertIsNone(self.sensor("last_upload").native_value)
        self.assertIsNone(self.sensor("next_upload").native_value)
        self.assertEqual(self.sensor("uploads_today").native_value, 0)
        self.models.update(enabled=False, nextUploadAt="2026-10-25T08:00:00Z")
        self.assertIsNone(self.sensor("next_upload").native_value)
        self.assertTrue(self.sensor("uploads_today").available)
        self.cc.data["models"] = None
        self.assertFalse(self.sensor("uploads_today").available)
        self.assertIsNone(self.sensor("uploads_today").native_value)

    def test_long_model_name_keeps_full_name_in_attributes(self):
        self.models["lastModel"]["name"] = "á" * 300
        entity = self.sensor("last_model_upload")
        self.assertEqual(len(entity.native_value), 255)
        self.assertEqual(len(entity.extra_state_attributes["name"]), 300)

    async def test_switch_calls_toggle_not_schedule_replacement_and_reports_errors(self):
        switch = self.switches["CrealityCloudModelsScheduleSwitch"](self.entry)
        self.assertEqual(switch.device_info, self.sensor("available").device_info)
        self.assertTrue(switch.is_on)
        await switch.async_turn_off()
        self.cc.async_set_models_enabled.assert_awaited_once_with(False)
        await switch.async_turn_on()
        self.cc.async_set_models_enabled.assert_awaited_with(True)
        self.cc.async_set_models_enabled.side_effect = ConnectionError("Configure schedule first")
        with self.assertRaisesRegex(RuntimeError, "Configure schedule first"):
            await switch.async_turn_on()


class ModelsCoordinatorTests(unittest.IsolatedAsyncioTestCase):
    async def test_models_failure_or_wrong_account_preserves_account_and_printers(self):
        for models in (coordinator.CrealityCloudApiError("HTTP 404"), {"accountId": "other", "models": {}},
                       {"accountId": "42", "models": {"uploadsToday": 3}}):
            with self.subTest(models=models):
                api = SimpleNamespace(async_status=AsyncMock(return_value={"account": {"userId": "42"}, "printers": [{"id": "p1"}]}),
                                      async_events=AsyncMock(return_value=[]), async_models=AsyncMock())
                if isinstance(models, Exception):
                    api.async_models.side_effect = models
                else:
                    api.async_models.return_value = models
                entry = SimpleNamespace(entry_id="test", options={})
                cc = coordinator.CrealityCloudCoordinator(SimpleNamespace(), entry, api)
                state = await cc._async_update_data()
                self.assertEqual(state["account"]["userId"], "42")
                self.assertEqual(state["printers"], [{"id": "p1"}])
                self.assertEqual(state["models"], {"uploadsToday": 3} if isinstance(models, dict) and models["accountId"] == "42" else None)

    async def test_toggle_refreshes_after_success_and_preserves_error(self):
        api = SimpleNamespace(async_set_models_enabled=AsyncMock())
        cc = coordinator.CrealityCloudCoordinator(SimpleNamespace(), SimpleNamespace(entry_id="test"), api)
        cc.async_request_refresh = AsyncMock()
        await cc.async_set_models_enabled(False)
        api.async_set_models_enabled.assert_awaited_once_with(False)
        cc.async_request_refresh.assert_awaited_once()
        cc.async_request_refresh.reset_mock()
        api.async_set_models_enabled.side_effect = coordinator.CrealityCloudApiError("Invalid schedule")
        with self.assertRaises(coordinator.CrealityCloudApiError):
            await cc.async_set_models_enabled(True)
        cc.async_request_refresh.assert_not_awaited()
