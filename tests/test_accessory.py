"""Authenticated HomePod service metadata remains optional."""

from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from homeassistant.helpers import device_registry as dr, entity_registry as er
import test_startup_performance as startup
from custom_components.homepod_sensor_link.credentials import DOMAIN

from custom_components.homepod_sensor_link.accessory import AccessoryInfo, ClimateSample, parse_inventory


ACCESSORY_INFORMATION = "3E"
TEMPERATURE_SENSOR = "8A"
HUMIDITY_SENSOR = "82"
FIRMWARE_REVISION = "52"
HARDWARE_REVISION = "53"
CURRENT_TEMPERATURE = "11"
CURRENT_HUMIDITY = "10"
STATUS_ACTIVE = "75"
SERIAL_NUMBER = "30"


def characteristic(iid, kind, **extra):
    return {"type": kind, "iid": iid, "perms": ["pr"], **extra}


def climate_services():
    return [
        {
            "type": ACCESSORY_INFORMATION,
            "characteristics": [
                characteristic(1, FIRMWARE_REVISION, value="2.3.4"),
                characteristic(2, HARDWARE_REVISION, value="2"),
            ],
        },
        {
            "type": TEMPERATURE_SENSOR,
            "characteristics": [
                characteristic(3, CURRENT_TEMPERATURE),
                characteristic(4, STATUS_ACTIVE, value=True),
            ],
        },
        {
            "type": HUMIDITY_SENSOR,
            "characteristics": [characteristic(5, CURRENT_HUMIDITY), characteristic(6, STATUS_ACTIVE, value=0)],
        },
    ]


class AccessoryTest(TestCase):
    def setUp(self):
        self.services = climate_services()
        self.measurements = {(1, 3): "temperature", (1, 5): "humidity"}

    def parse_and_check_measurements(self):
        measurements, info = parse_inventory(
            [{"aid": 1, "services": self.services}, {"aid": 2, "services": [self.services[0]]}],
        )
        self.assertEqual(measurements, self.measurements)
        return info

    def test_same_type_scoped_to_matching_service_and_accessory(self):
        self.services.extend(
            [
                {"type": HUMIDITY_SENSOR, "characteristics": [characteristic(7, STATUS_ACTIVE, value=True)]},
                {
                    "type": ACCESSORY_INFORMATION,
                    "characteristics": [
                        characteristic(8, SERIAL_NUMBER, value="private"),
                        characteristic(9, FIRMWARE_REVISION, perms=["pw"]),
                    ],
                },
                {"type": "not a uuid", "characteristics": []},
                {"type": ACCESSORY_INFORMATION, "characteristics": [characteristic(0, HARDWARE_REVISION)]},
                {"characteristics": []},
            ]
        )
        self.assertEqual(
            self.parse_and_check_measurements(),
            AccessoryInfo(firmware="2.3.4", hardware="2", temperature_active=True, humidity_active=False),
        )

    def test_unknown_invalid_and_duplicate_values(self):
        self.services[0]["characteristics"][0]["value"] = "unexpected private text"
        self.services[0]["characteristics"].append(characteristic(10, HARDWARE_REVISION, value="3"))
        self.services[1]["characteristics"][1]["status"] = -70406
        self.services[2]["characteristics"][1]["value"] = 2
        self.assertEqual(self.parse_and_check_measurements(), AccessoryInfo())

    def test_missing_value_preserves_other_fields(self):
        del self.services[1]["characteristics"][1]["value"]
        self.assertEqual(
            self.parse_and_check_measurements(), AccessoryInfo(firmware="2.3.4", hardware="2", humidity_active=False)
        )


class DeviceDiagnosticsTests(IsolatedAsyncioTestCase):
    asyncSetUp = startup.StartupPerformanceTests.asyncSetUp
    asyncTearDown = startup.StartupPerformanceTests.asyncTearDown
    prepare_entry = startup.StartupPerformanceTests.prepare_entry
    enable_native_sensor_platform = startup.StartupPerformanceTests.enable_native_sensor_platform
    native_network_boundary = startup.StartupPerformanceTests.native_network_boundary

    async def test_registry_first_read_upgrade_activity_expiry_and_unload(self):
        self.enable_native_sensor_platform()
        config = await self.prepare_entry()
        climate = {"temperature": 21, "humidity": 42}
        self.backend.read_ha.return_value = ClimateSample(
            climate, AccessoryInfo(firmware="2.1", hardware="1", temperature_active=True, humidity_active=False)
        )
        with self.native_network_boundary():
            self.assertTrue(await self.hass.config_entries.async_setup(config.entry_id))
            try:
                runtime = config.runtime_data
                registry = dr.async_get(self.hass)
                device = registry.async_get_device_by_identifier((DOMAIN, self.key), config.entry_id)
                self.assertEqual((device.sw_version, device.hw_version), ("2.1", "1"))
                entities = er.async_get(self.hass)
                entries = er.async_entries_for_device(entities, device.id, include_disabled_entities=True)
                self.assertEqual(len(entries), 3)
                self.assertTrue(all(e.domain == "sensor" for e in entries))
                [access] = [e for e in entries if e.translation_key == "sensor_access"]

                def check_activity(temperature, humidity):
                    state = self.hass.states.get(access.entity_id)
                    self.assertEqual(state.state, "healthy")
                    self.assertIs(state.attributes["temperature_active"], temperature)
                    self.assertIs(state.attributes["humidity_active"], humidity)
                    self.assertNotIn("firmware", state.attributes)
                    self.assertNotIn("hardware", state.attributes)
                    public = runtime.public_snapshot()[0]
                    self.assertIs(public["temperature_active"], temperature)
                    self.assertIs(public["humidity_active"], humidity)

                await runtime.coordinator.async_refresh()
                check_activity(True, False)
                await runtime.verify_publication(self.target)
                with patch.object(registry, "async_update_device", wraps=registry.async_update_device) as update:
                    await runtime.coordinator.async_refresh()
                    update.assert_not_called()
                    self.backend.read_ha.return_value = ClimateSample(
                        climate, AccessoryInfo(firmware="2.2", temperature_active=False, humidity_active=True)
                    )
                    await runtime.coordinator.async_refresh()
                    update.assert_called_once()
                    device = registry.async_get(device.id)
                    self.assertEqual((device.sw_version, device.hw_version), ("2.2", "1"))
                    check_activity(False, True)
                with patch.object(registry, "async_update_device", side_effect=ValueError()):
                    self.backend.read_ha.return_value = ClimateSample(
                        climate, AccessoryInfo(firmware="2.3", temperature_active=True)
                    )
                    await runtime._retry_batch({self.key})
                    await self.hass.async_block_till_done()
                    await runtime.verify_publication(self.target)
                    check_activity(True, None)
                # A different HomePod can stall before the coordinator broadcasts.
                runtime.publish(self.target, ClimateSample(climate, AccessoryInfo(humidity_active=False)))
                await self.hass.async_block_till_done()
                check_activity(None, False)
                runtime._expiry[self.key].cancel()
                runtime._expire_reading(self.key)
                await self.hass.async_block_till_done()
                check_activity(None, None)
                self.backend.read_ha.return_value = ClimateSample(climate, AccessoryInfo())
                await runtime.coordinator.async_refresh()
                await runtime.verify_publication(self.target)
                check_activity(None, None)
                device = registry.async_get(device.id)
                self.assertEqual((device.sw_version, device.hw_version), ("2.2", "1"))
            finally:
                await self.hass.config_entries.async_unload(config.entry_id)
