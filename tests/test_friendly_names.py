"""Synthetic AirPlay discovery, conservative matching and HA name overrides."""

import asyncio
from copy import deepcopy
from datetime import timedelta
import ipaddress
import logging
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.entity_platform import EntityPlatform
from zeroconf import ServiceStateChange
from zeroconf.asyncio import AsyncServiceInfo

from custom_components.homepod_sensor_link import names, onboarding, vault
from custom_components.homepod_sensor_link.credentials import DOMAIN
from custom_components.homepod_sensor_link.sensor import Measurement
from test_boundary_failures import native_config
from discovery_helpers import empty_browse, simulated_browse
import test_onboarding_v2 as fixtures


def candidate(addresses):
    return {"name": "HomePodSensor disposable", "endpoint": {"AccessoryIPs": addresses}}


def airplay_candidate(name, *addresses):
    return {"instance": names.dns_name_key(f"{name}.{names.AIRPLAY_TYPE}"), "name": name, "addresses": set(addresses)}


def wire_info(kind, label, address="192.0.2.1", identifier="one", model="HomePod"):
    return AsyncServiceInfo(
        kind,
        f"{label}.{kind}",
        server="test-device.local.",
        port=12345,
        addresses=[ipaddress.ip_address(address).packed],
        properties={"id": identifier, "md": model, "model": model},
    )


def fresh_services():
    return [wire_info(onboarding.HAP_TYPE, "HomePodSensor disposable")], [wire_info(names.AIRPLAY_TYPE, "Test Room")]


class StalledBrowser:
    def __init__(self):
        self.started = asyncio.Event()
        self.closing = asyncio.Event()
        self.closed = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def wait_started(self):
        await asyncio.wait_for(self.started.wait(), 2)

    async def browse(self, _hass):
        self.started.set()
        try:
            await asyncio.Future()
        finally:
            await self.async_cancel()

    async def async_cancel(self):
        self.closing.set()
        await self.release.wait()
        self.closed.set()


class MatchingTests(unittest.TestCase):
    def test_unique_addresses_support_ipv4_ipv6_and_multiple_interfaces(self):
        found = {"one": {"192.0.2.1", "2001:db8::1"}, "two": {"192.0.2.2"}}
        services = [
            airplay_candidate("Test Room One", "2001:db8::1"),
            airplay_candidate("Test Room Two", "192.0.2.2"),
        ]
        self.assertEqual(names.friendly_names(found, services), {"one": "Test Room One", "two": "Test Room Two"})

    def test_no_match_missing_endpoint_and_ambiguity_in_either_direction_keep_names(self):
        found = {
            "one": {"192.0.2.1"},
            "two": {"192.0.2.2"},
            "three": {"192.0.2.2"},
            "absent": {"192.0.2.3"},
            "native-only": set(),
        }
        services = [
            airplay_candidate("First", "192.0.2.1"),
            airplay_candidate("Duplicate", "192.0.2.1"),
            airplay_candidate("Shared", "192.0.2.2"),
        ]
        before = deepcopy(found)
        self.assertEqual(names.friendly_names(found, services), {})
        self.assertEqual(found, before)
        self.assertEqual(names.friendly_names(found, []), {})


class NameDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.OnboardingTests.asyncSetUp
    asyncTearDown = fixtures.OnboardingTests.asyncTearDown
    make_runtime = fixtures.OnboardingTests.make_runtime

    async def test_browse_resolves_only_homepods_and_closes_listener(self):
        browser = SimpleNamespace(async_cancel=AsyncMock())
        labels = ("Test Room", "unresolved", "invalid", "unrelated", "missing-model", "blank", "removed")
        services = {label: f"{label}.{names.AIRPLAY_TYPE}" for label in labels}
        services["blank"] = " ." + names.AIRPLAY_TYPE
        requested = set()

        def start(_zc, kind, *, handlers):
            self.assertEqual(kind, names.AIRPLAY_TYPE)
            for name in services.values():
                self.hass.loop.call_soon(handlers[0], None, kind, name, ServiceStateChange.Added)
            self.hass.loop.call_soon(handlers[0], None, kind, services["Test Room"], ServiceStateChange.Updated)
            self.hass.loop.call_soon(handlers[0], None, kind, services["removed"], ServiceStateChange.Removed)
            return browser

        class Info:
            def __init__(self, kind, name):
                self.name = name
                self.decoded_properties = {"model": "AudioAccessory5,1"}
                if name == services["unrelated"]:
                    self.decoded_properties = {"model": "AppleTV14,1"}
                if name == services["missing-model"]:
                    self.decoded_properties = {"model": None}

            async def async_request(self, _zc, timeout):
                requested.add(self.name)
                if self.name == services["invalid"]:
                    raise ValueError("untrusted advertisement")
                return self.name != services["unresolved"]

            def ip_addresses_by_version(self, version):
                return [ipaddress.ip_address("192.0.2.1")]

        with simulated_browse(start, Info):
            result = await names.discover_airplay(self.hass)
        self.assertEqual(
            result, [{"instance": f"test room.{names.AIRPLAY_TYPE}", "name": "Test Room", "addresses": {"192.0.2.1"}}]
        )
        self.assertNotIn(services["removed"], requested)
        browser.async_cancel.assert_awaited_once()

        browser.async_cancel.side_effect = OSError("cleanup failed")
        with empty_browse(browser):
            self.assertEqual(await names.discover_airplay(self.hass), [])
            with (
                patch.object(names.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError)),
                self.assertRaises(asyncio.CancelledError),
            ):
                await names.discover_airplay(self.hass)

    async def test_optional_discovery_failure_and_cancellation_cleanup(self):
        with patch.object(names.zeroconf, "async_get_async_instance", AsyncMock(side_effect=OSError())):
            self.assertEqual(await names.discover_airplay(self.hass), [])
        browser = SimpleNamespace(async_cancel=AsyncMock())
        with (
            empty_browse(browser),
            patch.object(names.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError)),
            self.assertRaises(asyncio.CancelledError),
        ):
            await names.discover_airplay(self.hass)
        browser.async_cancel.assert_awaited_once()

    async def test_failed_hap_browse_drains_airplay_before_returning(self):
        browser = StalledBrowser()

        async def fail(_hass, _hosts, _vetoes):
            await browser.wait_started()
            raise OSError("synthetic browse failure")

        with (
            patch.object(onboarding, "_discover_candidates", fail),
            patch.object(onboarding, "discover_airplay", browser.browse),
            self.assertRaisesRegex(OSError, "synthetic browse failure"),
        ):
            await onboarding.discover_devices(self.hass)
        self.assertTrue(browser.closed.is_set())

    async def test_cancellation_during_normal_browser_close_waits_for_listener_removal(self):
        for module, browse in ((onboarding, onboarding._discover_candidates), (names, names.discover_airplay)):
            with self.subTest(module=module.__name__):
                browser = StalledBrowser()
                browser.release.clear()
                with empty_browse(browser):
                    await self.assert_close_survives_cancellation(browser, asyncio.create_task(browse(self.hass)))

    async def assert_close_survives_cancellation(self, browser, task):
        try:
            await asyncio.wait_for(browser.closing.wait(), 2)
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
        finally:
            browser.release.set()
            await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(task.cancelled())
        self.assertTrue(browser.closed.is_set())

    async def test_repeated_parent_cancellation_waits_for_browser_cleanup(self):
        browser = StalledBrowser()
        browser.release.clear()
        with (
            patch.object(onboarding, "_discover_candidates", self.wait_for_cancel),
            patch.object(onboarding, "discover_airplay", browser.browse),
        ):
            task = asyncio.create_task(onboarding.discover_devices(self.hass))
            await browser.wait_started()
            task.cancel()
            await self.assert_close_survives_cancellation(browser, task)

    @staticmethod
    async def wait_for_cancel(*args):
        await asyncio.Future()

    async def test_cancelled_confirmation_drains_other_service(self):
        browser = StalledBrowser()

        async def discover(hosts, kind=onboarding.HAP_TYPE, *, collect_all, strict, relay_vetoes):
            if kind == names.AIRPLAY_TYPE:
                await browser.wait_started()
                asyncio.current_task().cancel()
                await asyncio.sleep(0)
            return await browser.browse(hosts)

        with patch.object(names, "discover_hosts", discover), self.assertRaises(asyncio.CancelledError):
            await names.confirmed_names({"one": {"192.0.2.1"}}, [], accessories={"one"})
        self.assertTrue(browser.closed.is_set())

    async def test_discovery_uses_fresh_addresses_without_native_adoption(self):
        native = native_config({"AccessoryPairingID": "one", "AccessoryIP": "192.0.2.99"})
        self.hass.config_entries._entries[native.entry_id] = native
        fresh = {"one": candidate(["192.0.2.1"]), "unmatched": candidate(["192.0.2.2"])}
        with (
            patch.object(
                onboarding,
                "_discover_candidates",
                AsyncMock(return_value=(fresh, {"one": {"192.0.2.1"}, "unmatched": {"192.0.2.2"}})),
            ),
            patch.object(
                onboarding,
                "discover_airplay",
                AsyncMock(return_value=[airplay_candidate("Test Room", "192.0.2.1")]),
            ),
            patch.object(names, "discover_hosts", AsyncMock(side_effect=fresh_services())),
        ):
            result = await onboarding.discover_devices(self.hass)
        self.assertEqual(result["one"]["name"], "Test Room")
        self.assertNotIn("native_entry_id", result["one"])
        self.assertEqual(result["unmatched"]["name"], "HomePodSensor disposable")

    async def test_cached_sensor_address_cannot_persist_another_homepods_name(self):
        await self.vault.put(self.key, self.record)
        records = self.vault.records()
        identifier = self.target["accessory_id"]
        hap, airplay = fresh_services()
        hap = [wire_info(onboarding.HAP_TYPE, "Other sensor", identifier="different-homepod")]
        found = {identifier: candidate(["192.0.2.1"])}
        with (
            patch.object(
                onboarding, "_discover_candidates", AsyncMock(return_value=(found, {identifier: {"192.0.2.1"}}))
            ),
            patch.object(
                onboarding,
                "discover_airplay",
                AsyncMock(return_value=[airplay_candidate("Test Room", "192.0.2.1")]),
            ),
            patch.object(names, "discover_hosts", AsyncMock(side_effect=[hap, airplay])),
            patch.object(self.vault, "rename_many", AsyncMock()) as save,
        ):
            await onboarding.refresh_names(self.hass, records, self.vault)
        save.assert_not_awaited()
        self.assertEqual(records[self.key]["name"], self.record["name"])
        self.assertEqual(self.vault.record(self.key)["name"], self.record["name"])

    async def test_confirmation_requires_both_current_services_and_keeps_ambiguity(self):
        candidates = {"one": {"192.0.2.1"}}
        services = [airplay_candidate("Test Room", "192.0.2.1")]
        hap, airplay = fresh_services()
        cases = (
            ([], airplay),
            (hap, []),
            ([wire_info(onboarding.HAP_TYPE, "Invalid", model="Other speaker")], airplay),
            ([AsyncServiceInfo(onboarding.HAP_TYPE, "Incomplete." + onboarding.HAP_TYPE)], airplay),
            (hap, [wire_info(names.AIRPLAY_TYPE, "Renamed Room")]),
            (hap, [wire_info(names.AIRPLAY_TYPE, "Other speaker", model="AppleTV14,1")]),
            (hap, airplay + [wire_info(names.AIRPLAY_TYPE, "Second Room")]),
            (hap + [wire_info(onboarding.HAP_TYPE, "Second sensor", identifier="two")], airplay),
        )
        for answers in cases:
            with (
                self.subTest(answers=len(answers[0])),
                patch.object(names, "discover_hosts", AsyncMock(side_effect=answers)),
            ):
                self.assertEqual(await names.confirmed_names(candidates, services), {})
        with patch.object(names, "discover_hosts", AsyncMock()) as discover:
            self.assertEqual(await names.confirmed_names(candidates, []), {})
            discover.assert_not_awaited()

    async def test_dual_stack_confirmation_merges_duplicate_services(self):
        candidates = {"one": {"192.0.2.1", "2001:db8::1"}}
        services = [airplay_candidate("Test Room", "192.0.2.1")]
        hap, airplay = fresh_services()
        hap.append(wire_info(onboarding.HAP_TYPE, "HomePodSensor disposable", address="2001:db8::1"))
        airplay.append(wire_info(names.AIRPLAY_TYPE, "Test Room", address="2001:db8::1"))
        with patch.object(names, "discover_hosts", AsyncMock(side_effect=[hap, airplay])) as discover:
            self.assertEqual(await names.confirmed_names(candidates, services), {"one": "Test Room"})
            self.assertEqual(discover.await_args_list[0].args, (["192.0.2.1", "2001:db8::1"],))
            self.assertEqual(discover.await_args_list[1].args, (["192.0.2.1", "2001:db8::1"], names.AIRPLAY_TYPE))

    async def test_confirmation_includes_peer_evidence_across_large_address_sets(self):
        earlier = [f"192.0.2.{index}" for index in range(1, 70)]
        happy = "198.51.100.1"
        candidates = {"one": set(earlier), "two": {happy}}
        services = [
            airplay_candidate("Test Room", earlier[0]),
            airplay_candidate("Another Test Room", happy),
        ]
        for accessories in (None, {"two"}):
            with patch.object(names, "discover_hosts", AsyncMock(return_value=[])) as discover:
                await names.confirmed_names(candidates, services, accessories=accessories)
                expected = [*sorted(earlier), happy]
                self.assertEqual([call.args[0] for call in discover.await_args_list], [expected, expected])

    async def test_targeted_name_confirmation_checks_for_fresh_peer_ambiguity(self):
        candidates = {"one": {"192.0.2.1"}, "two": {"192.0.2.2"}}
        services = [
            airplay_candidate("Test Room", "192.0.2.1"),
            airplay_candidate("Other Test Room", "192.0.2.2"),
        ]
        hap, airplay = fresh_services()
        hap.append(wire_info(onboarding.HAP_TYPE, "Other test sensor", identifier="two"))
        with patch.object(names, "discover_hosts", AsyncMock(side_effect=[hap, airplay])) as discover:
            self.assertEqual(
                await names.confirmed_names(candidates, services, accessories={"one"}, hint_hosts=["192.0.2.3"]), {}
            )
        self.assertEqual(discover.await_args_list[0].args, (["192.0.2.1", "192.0.2.2", "192.0.2.3"],))
        self.assertEqual(
            discover.await_args_list[1].args, (["192.0.2.1", "192.0.2.2", "192.0.2.3"], names.AIRPLAY_TYPE)
        )

    async def test_retry_can_confirm_airplay_name_that_was_missing_from_multicast(self):
        address = "192.0.2.1"
        candidates = {"one": {address}}
        hap, airplay = fresh_services()
        with (
            patch.object(names, "discover_hosts", AsyncMock(side_effect=[hap, airplay])) as discover,
            patch.object(names, "friendly_names", wraps=names.friendly_names) as match,
        ):
            self.assertEqual(await names.confirmed_names(candidates, [], accessories={"one"}), {"one": "Test Room"})
            self.assertEqual(match.call_count, 2)  # Fresh evidence and combined ambiguity check.
        self.assertEqual(discover.await_args_list[1].args, ([address], names.AIRPLAY_TYPE))

        ambiguous = [airplay_candidate(name, address) for name in ("Test Room", "Other Test Room")]
        with patch.object(names, "discover_hosts", AsyncMock(side_effect=[hap, airplay])):
            self.assertEqual(await names.confirmed_names(candidates, ambiguous, accessories={"one"}), {})

        cached_peer = {**candidates, "two": {address}}
        with patch.object(names, "discover_hosts", AsyncMock(side_effect=[hap, airplay])):
            self.assertEqual(await names.confirmed_names(cached_peer, [], accessories={"one"}), {})

        cached_endpoint = {"one": {"192.0.2.2"}}
        with patch.object(names, "discover_hosts", AsyncMock(side_effect=[hap, airplay])):
            self.assertEqual(await names.confirmed_names(cached_endpoint, ambiguous[1:], accessories={"one"}), {})

        same_label = names.airplay_service(wire_info(names.AIRPLAY_TYPE, " Test Room"))
        with patch.object(names, "discover_hosts", AsyncMock(side_effect=[hap, airplay])):
            self.assertEqual(await names.confirmed_names(candidates, [same_label], accessories={"one"}), {})

    async def test_retry_can_name_a_configured_device_absent_from_preliminary_discovery(self):
        address = "192.0.2.1"
        hap, airplay = fresh_services()
        with (
            patch.object(onboarding, "_discover_candidates", AsyncMock(return_value=({}, {}))),
            patch.object(names, "discover_hosts", AsyncMock(side_effect=[hap, airplay])) as discover,
        ):
            found = await onboarding.discover_devices(self.hass, [address], name_accessories={"one"})
        self.assertEqual(found, {"one": {"name": "Test Room", "friendly_name": "Test Room"}})
        self.assertEqual(discover.await_args_list[0].args, ([address],))

    async def test_distinct_unicode_airplay_instances_do_not_collapse_into_one_match(self):
        candidates = {"one": {"192.0.2.1"}}
        hap, _ = fresh_services()
        airplay = [wire_info(names.AIRPLAY_TYPE, label) for label in ("Straße", "Strasse")]
        with patch.object(names, "discover_hosts", AsyncMock(side_effect=[hap, airplay])):
            self.assertEqual(await names.confirmed_names(candidates, [], accessories={"one"}), {})

    async def test_refresh_persists_names_and_retains_them_when_no_longer_matched(self):
        identifier = self.target["accessory_id"]
        discovered = {identifier: {"friendly_name": "Test Room"}}
        for entry_id in (None, "disposable-entry"):
            await self.vault.put(self.key, self.record)
            records = self.vault.records()
            with patch.object(onboarding, "discover_devices", AsyncMock(return_value=discovered)):
                await onboarding.refresh_names(self.hass, records, self.vault, entry_id=entry_id)
        self.assertEqual(records[self.key]["name"], "Test Room")
        self.assertEqual(self.vault.record(self.key)["name"], "Test Room")
        with patch.object(self.vault, "rename_many", AsyncMock()) as save:
            for result in (discovered, {identifier: {"name": "HomePodSensor disposable"}}, {}):
                with patch.object(onboarding, "discover_devices", AsyncMock(return_value=result)):
                    await onboarding.refresh_names(self.hass, records, self.vault)
            with patch.object(onboarding, "discover_devices", AsyncMock(side_effect=OSError())):
                await onboarding.refresh_names(self.hass, records, self.vault)
            save.assert_not_awaited()
        self.assertEqual(records[self.key]["name"], "Test Room")
        with (
            patch.object(onboarding, "discover_devices", AsyncMock(side_effect=asyncio.CancelledError)),
            self.assertRaises(asyncio.CancelledError),
        ):
            await onboarding.refresh_names(self.hass, records, self.vault)

    async def test_existing_entities_keep_manual_device_entity_names_and_ids(self):
        config, runtime = await self.make_runtime(recovery=False)
        registry, entities = dr.async_get(self.hass), er.async_get(self.hass)
        device = registry.async_get_or_create(
            config_entry_id=config.entry_id, identifiers={(DOMAIN, self.key)}, name="HomePodSensor disposable"
        )
        registry.async_update_device(device.id, name_by_user="My Test HomePod")
        entity = entities.async_get_or_create(
            "sensor",
            DOMAIN,
            self.key + "_temperature",
            config_entry=config,
            device_id=device.id,
            suggested_object_id="keep_temperature_history",
        )
        entities.async_update_entity(entity.entity_id, name="My Test Temperature")
        with patch.object(
            onboarding,
            "discover_devices",
            AsyncMock(return_value={self.target["accessory_id"]: {"friendly_name": "Test Room"}}),
        ):
            await onboarding.refresh_names(self.hass, runtime.records, self.vault, entry_id=config.entry_id)
        self.assertEqual(registry.async_get(device.id).name, "Test Room")
        self.assertEqual(registry.async_get(device.id).name_by_user, "My Test HomePod")
        platform = EntityPlatform(
            hass=self.hass,
            logger=logging.getLogger(__name__),
            domain="sensor",
            platform_name=DOMAIN,
            platform=None,
            scan_interval=timedelta(seconds=300),
            entity_namespace=None,
        )
        platform.config_entry = config
        sensor = Measurement(runtime, self.target, "temperature")
        try:
            await platform.async_add_entities([sensor])
            self.assertEqual(sensor.entity_id, entity.entity_id)
            updated = registry.async_get(device.id)
            self.assertEqual(updated.name, "Test Room")
            self.assertEqual(updated.name_by_user, "My Test HomePod")
            self.assertEqual(entities.async_get(entity.entity_id).name, "My Test Temperature")
            self.assertEqual(self.hass.states.get(entity.entity_id).name, "My Test HomePod My Test Temperature")
        finally:
            await platform.async_reset()
            await runtime.stop()

    async def test_refresh_commits_all_names_once_without_copying_credentials(self):
        for count in (1, 16, 64):
            with self.subTest(devices=count):
                records = {
                    str(i): {**self.record, "target": {**self.target, "accessory_id": f"test-{i}", "entry_id": str(i)}}
                    for i in range(count)
                }
                self.vault.data["records"] = deepcopy(records)
                targets = {key: record["target"] for key, record in self.vault.data["records"].items()}
                discovered = {f"test-{i}": {"friendly_name": f"Room {i}"} for i in range(count)}
                with (
                    patch.object(vault, "_write", wraps=vault._write) as write,
                    patch.object(vault.os, "fsync", wraps=vault.os.fsync) as fsync,
                ):
                    await onboarding.refresh_names(self.hass, records, self.vault, discovered=discovered)
                    await onboarding.refresh_names(self.hass, records, self.vault, discovered=discovered)
                    write.assert_called_once()
                    self.assertEqual(fsync.call_count, 2)
                restored = await vault.Vault(self.hass).load()
                self.assertEqual(restored.records(), records)
                for key, target in targets.items():
                    self.assertIs(self.vault.data["records"][key]["target"], target)
                    self.assertEqual(records[key]["name"], f"Room {key}")

    async def test_stale_runtime_name_syncs_without_rewriting_current_vault(self):
        await self.vault.put(self.key, self.record)
        records = self.vault.records()
        await self.vault.rename_many({self.key: "Test Room"})
        discovered = {self.target["accessory_id"]: {"friendly_name": "Test Room"}}
        with patch.object(self.vault, "_commit") as commit:
            await onboarding.refresh_names(self.hass, records, self.vault, discovered=discovered)
            commit.assert_not_awaited()
        self.assertEqual(records[self.key]["name"], "Test Room")

    async def test_failed_name_commit_preserves_runtime_and_vault(self):
        await self.vault.put(self.key, self.record)
        records = self.vault.records()
        discovered = {self.target["accessory_id"]: {"friendly_name": "Test Room"}}
        with patch.object(self.vault, "_commit", side_effect=OSError()), self.assertRaises(OSError):
            await onboarding.refresh_names(self.hass, records, self.vault, discovered=discovered)
        self.assertEqual(records[self.key], self.record)
        self.assertEqual(self.vault.record(self.key), self.record)

    async def test_refresh_merges_only_names_and_cannot_recreate_removed_journal_records(self):
        for removed in (False, True):
            await self.vault.put(self.key, self.record)
            records = self.vault.records()
            if removed:
                await self.vault.remove(self.key)
            else:
                updated = self.vault.record(self.key)
                updated["target"]["recovery"] = False
                updated["target"].pop("source")
                updated["phase"] = "verified"
                await self.vault.put(self.key, updated)
            await onboarding.refresh_names(
                self.hass,
                records,
                self.vault,
                discovered={self.target["accessory_id"]: {"friendly_name": "Test Room"}},
            )
            if removed:
                self.assertNotIn(self.key, self.vault.records())
                self.assertEqual(records[self.key]["name"], self.record["name"])
            else:
                stored = self.vault.record(self.key)
                self.assertEqual(stored["name"], "Test Room")
                self.assertFalse(stored["target"]["recovery"])
                self.assertNotIn("source", stored["target"])
                self.assertEqual(stored["phase"], "verified")

    async def test_relay_needs_fresh_same_host_pair_and_pinned_session(self):
        identifier = self.target["accessory_id"].lower()
        address = "192.0.2.1"
        candidates = {identifier: {address}}
        service = airplay_candidate("Test Room", address)
        sensor = wire_info(onboarding.HAP_TYPE, "Sensor", identifier=identifier)
        speaker = wire_info(names.AIRPLAY_TYPE, "Test Room")
        browser = SimpleNamespace(async_cancel=AsyncMock())
        client = SimpleNamespace(zeroconf=object(), async_close=AsyncMock())

        def start(_zc, kind, *, handlers):
            info = sensor if kind == onboarding.HAP_TYPE else speaker
            handlers[0](None, kind, info.name, ServiceStateChange.Added)
            return browser

        with (
            simulated_browse(start, None),
            patch.object(names, "AsyncZeroconf", return_value=client),
            patch.object(names.resolution, "resolve_service", AsyncMock(side_effect=[sensor, speaker])),
            patch.object(onboarding, "_discover_candidates", AsyncMock(return_value=({identifier: {}}, candidates))),
            patch.object(onboarding, "discover_airplay", AsyncMock(return_value=[service])),
            patch.object(names, "discover_hosts", AsyncMock(return_value=[])),
        ):
            found = await onboarding.discover_devices(self.hass, [address], name_accessories={identifier})
        client.async_close.assert_awaited_once()
        match = {"name": "Test Room", "address": address, "port": 12345}
        self.assertEqual(found, {identifier: {"relay_match": match}})
        backend = onboarding.HomeKitBackend(None, None)
        records = {self.key: self.record}
        with patch.object(backend, "_session") as session:
            transport = session.return_value.__aenter__.return_value.connection.transport
            transport.get_extra_info = lambda _: (address, 12345)
            verified = await onboarding.verify_relay_matches(records, found, backend)
            self.assertEqual(verified, {self.key: (self.target, match)})
            self.assertIs(session.call_args.args[1], False)
            transport.get_extra_info = lambda _: ("192.0.2.2", 12345)
            self.assertFalse(await onboarding.verify_relay_matches(records, found, backend))
            session.return_value.__aexit__.side_effect = OSError()
            transport.get_extra_info = lambda _: (address, 12345)
            self.assertFalse(await onboarding.verify_relay_matches(records, found, backend))
            found[identifier]["relay_match"]["port"] += 1
            self.assertFalse(await onboarding.verify_relay_matches(records, found, backend))
            self.assertEqual(session.call_count, 3)

        with (
            simulated_browse(start, None),
            patch.object(names, "AsyncZeroconf", return_value=client),
            patch.object(names.resolution, "resolve_service", AsyncMock(return_value=None)),
            self.assertRaises(OSError),
        ):
            await names._fresh_services()
        self.assertEqual(client.async_close.await_count, 2)

    async def test_relay_vetoes_stale_conflicting_or_partial_replies(self):
        hap, airplay = fresh_services()
        other = wire_info(names.AIRPLAY_TYPE, "Test Room")
        other.server = "another.local."
        candidates = {"one": {"192.0.2.1"}}
        services = [airplay_candidate("Test Room", "192.0.2.1")]
        for fresh in (
            (hap, []),
            ([], airplay),
            (hap * 2, airplay),
            (hap + [wire_info(onboarding.HAP_TYPE, "Peer", "192.0.2.2", "other")], airplay),
            (hap, airplay + [wire_info(names.AIRPLAY_TYPE, "Other", "192.0.2.2")]),
            (hap, [other]),
            (hap, airplay * 2),
            (hap, [wire_info(names.AIRPLAY_TYPE, "Changed")]),
            OSError(),
        ):
            relay = {}
            with (
                patch.object(names, "discover_hosts", AsyncMock(return_value=[])),
                patch.object(names, "_fresh_services", AsyncMock(side_effect=[fresh])),
            ):
                self.assertFalse(await names.confirmed_names(candidates, services, relay=relay))
                self.assertFalse(relay)
        for direct in ((hap, []), ([], airplay)):
            with (
                patch.object(names, "discover_hosts", AsyncMock(side_effect=direct)),
                patch.object(names, "_fresh_services", AsyncMock()) as scan,
            ):
                self.assertFalse(await names.confirmed_names(candidates, services, relay={}))
                scan.assert_not_awaited()

    async def test_direct_sender_vetoes_relay_even_when_it_advertises_another_address(self):
        address = "192.0.2.1"

        async def respond(hosts, kind=onboarding.HAP_TYPE, *, collect_all, strict, relay_vetoes):
            if kind == names.AIRPLAY_TYPE:
                self.assertTrue(strict)
                relay_vetoes.add(address)
                return [wire_info(kind, "Different Room", "192.0.2.2")]
            return []

        with (
            patch.object(names, "discover_hosts", respond),
            patch.object(names, "_fresh_services", AsyncMock()) as scan,
        ):
            relay = {}
            result = await names.confirmed_names(
                {"one": {address}}, [airplay_candidate("Test Room", address)], relay=relay
            )
            self.assertFalse(result)
            self.assertFalse(relay)
            scan.assert_not_awaited()

    async def test_initial_direct_response_survives_silent_confirmation(self):
        address = "192.0.2.1"
        hap, _ = fresh_services()

        async def preliminary(hosts, *, strict, relay_vetoes):
            self.assertTrue(strict)
            relay_vetoes.add(address)
            return hap

        with (
            empty_browse(SimpleNamespace(async_cancel=AsyncMock())),
            patch.object(onboarding, "discover_hosts", preliminary),
            patch.object(
                onboarding, "discover_airplay", AsyncMock(return_value=[airplay_candidate("Test Room", address)])
            ),
            patch.object(names, "discover_hosts", AsyncMock(return_value=[])),
            patch.object(names, "_fresh_services", AsyncMock()) as scan,
        ):
            found = await onboarding.discover_devices(self.hass, [address], name_accessories={"one"})
        self.assertNotIn("relay_match", found["one"])
        self.assertNotIn("friendly_name", found["one"])
        scan.assert_not_awaited()
