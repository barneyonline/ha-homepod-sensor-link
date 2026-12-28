"""Optional name discovery must not delay fresh sensor startup."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta
from functools import partial
import json
import linecache
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohomekit.exceptions import AuthenticationError, IncorrectPairingIdError, InvalidSignatureError
from homeassistant import loader
from homeassistant.components import sensor as core_sensor
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.core import CoreState
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr, entity_registry as er, frame
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.entity_platform import EntityPlatform, async_get_platforms
from homeassistant.helpers.start import async_at_started

from custom_components import homepod_sensor_link as integration
from custom_components.homepod_sensor_link import coordinator as runtime_module, events
from custom_components.homepod_sensor_link import config_flow, onboarding, sensor
from custom_components.homepod_sensor_link.credentials import DOMAIN, public_targets
from custom_components.homepod_sensor_link.provisioning import make_owned
from custom_components.homepod_sensor_link.sensor import Measurement
from custom_components.homepod_sensor_link.engine import AuthenticationFailure, SafetyFailure
from custom_components.homepod_sensor_link.vault import Vault
import test_onboarding_v2 as fixtures
import test_runtime_failures as lifecycle
from test_boundary_failures import native_config


async def stall_until_cancelled(started):
    started.set()
    await asyncio.Event().wait()


class StartupFixture:
    asyncSetUp = fixtures.OnboardingTests.asyncSetUp
    asyncTearDown = fixtures.OnboardingTests.asyncTearDown
    network_boundary = lifecycle.RuntimeFailureTests.network_boundary
    make_runtime = fixtures.OnboardingTests.make_runtime

    async def prepare_entry(self):
        self.record["phase"] = "active"
        await self.vault.put(self.key, self.record)
        config = fixtures.entry({"device_keys": [self.key]})
        self.hass.config_entries._entries[config.entry_id] = config
        self.backend.read_ha.side_effect = None
        self.backend.read_ha.return_value = {"temperature": 21, "humidity": 45}
        return config

    async def prepare_mixed_entry(self):
        config = await self.prepare_entry()
        return config, await self.add_active_peer(config, "synthetic-peer")

    async def add_active_peer(self, config, accessory_id):
        peer = make_owned(accessory_id, self.target["accessory_key"], {})
        peer["recovery"] = False
        await self.vault.put(peer["entry_id"], {"target": peer, "phase": "active"})
        self.hass.config_entries.async_update_entry(
            config, data={"device_keys": [*config.data["device_keys"], peer["entry_id"]]}
        )
        return peer

    def enable_native_sensor_platform(self):
        (Path(self.directory.name) / "custom_components").symlink_to(Path(integration.__file__).resolve().parents[1])
        loader.async_setup(self.hass)
        frame.async_setup(self.hass)
        self.hass.config.skip_pip = True
        self.hass.config.components.update({"zeroconf", "http"})

    @contextmanager
    def native_network_boundary(self):
        controller = SimpleNamespace(async_start=AsyncMock(), async_stop=AsyncMock())
        with (
            patch.object(integration.zeroconf, "async_get_async_instance", AsyncMock()),
            patch.object(integration, "IpController", return_value=controller),
            patch.object(runtime_module, "HomeKitBackend", return_value=self.backend),
            patch.object(integration, "async_at_started", return_value=lambda: None),
        ):
            yield controller


class StartupPerformanceTests(StartupFixture, unittest.IsolatedAsyncioTestCase):
    async def add_sensors(self, config, platform):
        entities = []
        await sensor.async_setup_entry(self.hass, config, entities.extend)
        await platform.async_add_entities(entities)

    async def test_ready_measurements_publish_while_peer_waits_for_first_sample(self):
        self.enable_native_sensor_platform()
        config, peer = await self.prepare_mixed_entry()
        release = asyncio.Event()
        ready = asyncio.Event()
        first_states = []

        async def read(target):
            if target["entry_id"] == peer["entry_id"]:
                await release.wait()
            return {"temperature": 21, "humidity": 45}

        async def observe(event):
            state = event.data["new_state"]
            if state and state.attributes.get("device_class") in ("temperature", "humidity"):
                first_states.append(state.state)
                if len(first_states) == 2:
                    ready.set()

        self.backend.read_ha.side_effect = read
        with self.native_network_boundary():
            unsubscribe = self.hass.bus.async_listen("state_changed", observe)
            setup = asyncio.create_task(self.hass.config_entries.async_setup(config.entry_id))
            try:
                await asyncio.wait_for(ready.wait(), 2)
                release.set()
                self.assertTrue(await setup)
                await config.runtime_data.verify_publication(self.target)
                await config.runtime_data.verify_publication(peer)
                self.assertNotIn("unavailable", first_states)
            finally:
                release.set()
                unsubscribe()
                if config.state is ConfigEntryState.LOADED:
                    await self.hass.config_entries.async_unload(config.entry_id)

    async def test_all_offline_failure_survives_setup_retry(self):
        _, runtime = await self.make_runtime(recovery=False, phase="active")
        self.addAsyncCleanup(runtime.stop)
        self.backend.read_ha.side_effect = type("invalid name", (OSError,), {})()
        with self.assertRaises(ConfigEntryNotReady):
            await runtime.preflight()
        stored = (await runtime.store.async_load())[self.key]
        restored = runtime_module.DeviceState.restore(stored)
        self.assertEqual(restored.last_read_failure["type"], "Exception")
        self.assertEqual((restored.reads, restored.failures, restored.consecutive_failures), (1, 1, 1))
        runtime.engine.states[self.key] = restored
        with patch.object(runtime_module, "sleep", AsyncMock()):
            await runtime._retry_reads({self.key}, runtime_module.monotonic())
        self.assertEqual(restored.last_error_type, "Exception")
        self.assertNotIn("invalid name", json.dumps(runtime.public_snapshot()))
        restored = runtime_module.DeviceState.restore((await runtime.store.async_load())[self.key])
        first = restored.startup_since
        restored.begin_startup(first + 60)
        restored.record_success(first + 61, 25, "saved")
        restored.publication_verified(first + 62)
        recovered = runtime_module.DeviceState.restore(restored.public())
        self.assertEqual((recovered.reads, recovered.failures, recovered.consecutive_failures), (5, 4, 0))
        self.assertEqual((recovered.last_success_ms, recovered.last_success_route), (25, "saved"))
        self.assertEqual((recovered.first_read_ms, recovered.first_verified_ms), (61000, 62000))
        for invalid in (
            {"last_read_failure": {"payload": "private"}},
            {"last_success_route": "private"},
            {"first_read_ms": -1},
            {"reads": 0},
        ):
            with self.assertRaises(SafetyFailure):
                runtime_module.DeviceState.restore({**stored, **invalid})

    async def test_startup_retries_only_unreachable_peer_and_keeps_sanitised_failure(self):
        self.enable_native_sensor_platform()
        config, peer = await self.prepare_mixed_entry()
        attempts = []

        async def read(target):
            if target["entry_id"] == peer["entry_id"]:
                attempts.append(True)
                if len(attempts) < 4:
                    runtime_module.read_stage.set("sensor_read")
                    runtime_module.read_route.set("discovery")
                    raise TimeoutError("private test payload")
            return {"temperature": 21, "humidity": 45}

        self.backend.read_ha.side_effect = read
        with self.native_network_boundary(), patch.object(runtime_module, "sleep", AsyncMock()):
            self.assertTrue(await self.hass.config_entries.async_setup(config.entry_id))
            runtime = config.runtime_data
            try:
                await runtime.startup_refresh()
                await asyncio.wait_for(runtime.retry_task, 2)
                await runtime.verify_publication(peer)
                self.assertEqual(self.backend.read_ha.await_count, 5)
                state = runtime.coordinator.data[peer["entry_id"]]
                self.assertEqual(state["status"], "healthy")
                self.assertIsNone(state["last_error_type"])
                self.assertEqual((state["reads"], state["failures"], state["consecutive_failures"]), (4, 3, 0))
                self.assertGreaterEqual(state["first_read_ms"], state["last_success_ms"])
                self.assertGreaterEqual(state["first_verified_ms"], state["first_read_ms"])
                self.assertEqual(state["last_success_route"], "saved")
                self.assertEqual(state["last_read_failure"]["type"], "TimeoutError")
                self.assertEqual(state["last_read_failure"]["stage"], "sensor_read")
                self.assertEqual(state["last_read_failure"]["route"], "discovery")
                public = json.dumps(runtime.public_snapshot())
                self.assertIn("TimeoutError", public)
                self.assertNotIn("private test payload", public)
                self.backend.restore_missing.assert_not_awaited()
            finally:
                await self.hass.config_entries.async_unload(config.entry_id)

    async def test_read_retries_preserve_repair_budgets_and_stop_after_expiry(self):
        _, runtime = await self.make_runtime(recovery=False, phase="active")
        self.addAsyncCleanup(runtime.stop)
        state = runtime.engine.states[self.key]
        self.backend.read_ha.side_effect = OSError()
        runtime.publish(self.target, {"temperature": 21, "humidity": 45})
        with patch.object(runtime_module, "sleep", AsyncMock()):
            await runtime.update()
            await runtime.retry_task
            self.assertEqual(self.backend.read_ha.await_count, 4)
            runtime.readings.clear()
            exhausted = runtime.retry_task
            await runtime.update()
            self.assertIs(runtime.retry_task, exhausted)
            self.backend.read_ha.side_effect = AuthenticationFailure()
            await runtime._retry_reads({self.key}, runtime_module.monotonic())
            self.assertEqual(state.status, "authentication_failed")
            self.assertEqual(state.auth_failures, 0)
            self.assertEqual(state.attempts, [])
            state.status = "unreachable"
            runtime.records[self.key]["target"]["recovery"] = True
            self.backend.read_ha.side_effect = None
            self.backend.read_ha.return_value = {"temperature": 20, "humidity": 50}
            await runtime._retry_reads({self.key}, runtime_module.monotonic())
            self.assertEqual(state.status, "publication_unavailable")
            self.assertFalse(state.publication_pending)
            self.assertIsNone(state.first_verified_ms)
            self.assertEqual(state.publication_attempts, [])
            self.backend.restore_missing.assert_not_awaited()

    async def test_retry_failure_diagnostics_keep_frame_metadata_without_source_lookup(self):
        _, runtime = await self.make_runtime(recovery=False, phase="active")
        self.addAsyncCleanup(runtime.stop)
        state = runtime.engine.states[self.key]
        state.status = "unreachable"

        source = Path(self.directory.name) / "synthetic_retry_frame.py"
        code = "def fail():\n    raise OSError('synthetic failure contents')\n"
        source.write_text(code)
        namespace = {}
        exec(compile(code, str(source), "exec"), namespace)

        async def read(_target):
            namespace["fail"]()

        self.backend.read_ha.side_effect = read
        with (
            patch.object(runtime_module, "sleep", AsyncMock()),
            patch.object(linecache, "checkcache", wraps=linecache.checkcache) as checkcache,
        ):
            await runtime._retry_reads({self.key}, runtime_module.monotonic())
        self.assertFalse(any(call.args == (str(source),) for call in checkcache.call_args_list))
        self.assertEqual(state.last_error_type, "OSError")
        self.assertEqual(state.last_error_location, f"{source.name}:2:fail")
        self.assertEqual(state.failures, 3)

    async def prepare_published_runtime(self):
        config, runtime = await self.make_runtime(recovery=False, phase="active")
        self.addAsyncCleanup(runtime.stop)
        platform = fixtures.sensor_platform(self.hass, config)
        self.addAsyncCleanup(platform.async_reset)
        await self.add_sensors(config, platform)
        runtime.publish(self.target, {"temperature": 21, "humidity": 45})
        await runtime.verify_publication(self.target)
        return runtime

    async def test_snapshot_failure_withdraws_both_measurements_and_retains_retries(self):
        runtime = await self.prepare_published_runtime()
        self.backend.read_ha.side_effect = OSError()
        await runtime.update()
        self.assertIsNone(runtime.fresh_reading(self.key))
        self.assertIn(self.key, runtime._retry_keys)
        for entity_id in runtime.entities[self.key].values():
            self.assertEqual(self.hass.states.get(entity_id).state, "unavailable")
        self.backend.read_ha.side_effect = None
        self.backend.read_ha.return_value = {"temperature": 23, "humidity": 50}
        await runtime.update()
        for entity_id in runtime.entities[self.key].values():
            self.assertNotEqual(self.hass.states.get(entity_id).state, "unavailable")

    async def test_retry_persists_a_safety_block_and_updates_both_measurements(self):
        runtime = await self.prepare_published_runtime()
        runtime.engine.states[self.key].status = "unreachable"
        self.backend.read_ha.side_effect = SafetyFailure()
        with patch.object(runtime_module, "sleep", AsyncMock()):
            await runtime._retry_reads({self.key}, runtime_module.monotonic())
        self.backend.read_ha.assert_awaited_once()
        self.backend.restore_missing.assert_not_awaited()
        self.assertEqual(runtime.coordinator.data[self.key]["status"], "blocked")
        for entity_id in runtime.entities[self.key].values():
            self.assertEqual(self.hass.states.get(entity_id).state, "unavailable")
        await self.assert_persisted_block(True)

    async def assert_persisted_block(self, expected):
        loaded = await Vault(self.hass).load()
        self.assertEqual((await loaded.load_states()).get(self.key, {}).get("blocked", False), expected)

    async def test_cancellation_preserves_recorded_signature_failure_before_connect_returns(self):
        await self.check_cancelled_connection(InvalidSignatureError("test"), blocked=True)

    async def test_cancellation_allows_rediscovery_after_saved_address_mismatch(self):
        await self.check_cancelled_connection(IncorrectPairingIdError("test"), blocked=False)

    async def prepare_failed_connection(self):
        runtime = await self.prepare_published_runtime()
        runtime.backend = runtime_module.HomeKitBackend(Mock(), Mock())
        runtime.engine.states[self.key].status = "unreachable"
        return runtime

    async def check_cancelled_connection(self, error, *, blocked):
        runtime = await self.prepare_failed_connection()
        connecting = asyncio.Event()

        pairing = Mock(_ensure_connected=partial(stall_until_cancelled, connecting), shutdown=AsyncMock())
        pairing.connection.last_connector_error = error
        with patch("custom_components.homepod_sensor_link.backend.IpPairing", return_value=pairing):
            async with self.stalled_check(runtime, {self.key}, preflight=False):
                await connecting.wait()
        pairing.shutdown.assert_awaited_once()
        self.assertEqual(runtime.coordinator.data[self.key]["blocked"], blocked)
        await self.assert_persisted_block(blocked)

    async def test_preflight_cancelled_during_admin_preservation_keeps_rejection_and_checkpoint(self):
        # The accessory tests reuse this class's startup fixtures.
        from test_accessory import climate_services

        runtime = await self.prepare_published_runtime()
        runtime.backend = runtime_module.HomeKitBackend(Mock(), Mock())
        target = runtime.engine.targets[0]
        proof = [{"pairingId": target["ha_id"], "publicKey": target["ha_key"], "permissions": 0}]
        target["expected_pairings"] = proof
        await self.vault.put(self.key, runtime.records[self.key])
        connecting = asyncio.Event()

        sensor_session = Mock(_ensure_connected=AsyncMock(), shutdown=AsyncMock())
        sensor_session.list_accessories_and_characteristics = AsyncMock(
            return_value=[{"aid": 1, "services": climate_services()}]
        )
        sensor_session.get_characteristics = AsyncMock(return_value={(1, 5): {"value": 45}, (1, 3): {"value": 21}})
        admin = Mock(_ensure_connected=partial(stall_until_cancelled, connecting), shutdown=AsyncMock())
        admin.connection.last_connector_error = AuthenticationError("test")
        with patch("custom_components.homepod_sensor_link.backend.IpPairing", side_effect=[sensor_session, admin]):
            async with self.stalled_check(runtime, {self.key}, preflight=True):
                await connecting.wait()
        sensor_session.shutdown.assert_awaited_once()
        admin.shutdown.assert_awaited_once()
        await self.assert_persisted_block(True)
        loaded = await Vault(self.hass).load()
        self.assertEqual(loaded.record(self.key)["target"]["expected_pairings"], proof)

    async def test_retry_publishes_completion_after_early_identity_rejection(self):
        runtime = await self.prepare_failed_connection()
        state = runtime.engine.states[self.key]
        pairing = Mock(_ensure_connected=AsyncMock(side_effect=InvalidSignatureError("test")), shutdown=AsyncMock())
        pairing.connection.last_connector_error = None
        with (
            patch("custom_components.homepod_sensor_link.backend.IpPairing", return_value=pairing),
            patch.object(runtime_module, "sleep", AsyncMock()),
        ):
            await runtime._retry_reads({self.key}, runtime_module.monotonic())
        self.assertIsNotNone(state.last_completed)
        self.assertEqual(runtime.coordinator.data[self.key], state.public())
        self.assertEqual(state.failures, 1)
        self.assertTrue(state.blocked)

    async def test_retry_invalidates_before_shutdown_for_signature_failure(self):
        await self.check_stalled_shutdown(InvalidSignatureError("test"), preflight=False, blocked=True)

    async def test_retry_keeps_saved_address_mismatch_recoverable_during_shutdown(self):
        await self.check_stalled_shutdown(IncorrectPairingIdError("test"), preflight=False, blocked=False)

    async def test_preflight_persists_definitive_identity_failure_before_shutdown(self):
        await self.check_stalled_shutdown(InvalidSignatureError("test"), preflight=True, blocked=True)

    async def test_preflight_keeps_saved_address_mismatch_recoverable_during_shutdown(self):
        await self.check_stalled_shutdown(IncorrectPairingIdError("test"), preflight=True, blocked=False)

    @asynccontextmanager
    async def stalled_check(self, runtime, keys, *, preflight):
        save = runtime.save_state
        persisted = asyncio.Event()

        async def record_save(snapshot):
            await save(snapshot)
            persisted.set()

        with (
            patch.object(runtime_module, "sleep", AsyncMock()),
            patch.object(runtime, "save_state", side_effect=record_save),
        ):
            work = runtime.preflight() if preflight else runtime._retry_reads(keys, runtime_module.monotonic())
            task = asyncio.create_task(work)
            try:
                async with asyncio.timeout(2):
                    yield persisted
                    self.assertFalse(task.done())
            finally:
                task.cancel()
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)
            self.assertTrue(task.cancelled())

    async def check_stalled_shutdown(self, error, *, preflight, blocked):
        runtime = await self.prepare_failed_connection()
        closing = asyncio.Event()

        pairing = Mock(_ensure_connected=AsyncMock(side_effect=error), shutdown=partial(stall_until_cancelled, closing))
        pairing.connection.last_connector_error = None
        with patch("custom_components.homepod_sensor_link.backend.IpPairing", return_value=pairing):
            async with self.stalled_check(runtime, {self.key}, preflight=preflight) as persisted:
                await closing.wait()
                if blocked:
                    await persisted.wait()
                self.assertEqual(persisted.is_set(), blocked)
                self.assertEqual(runtime.coordinator.data[self.key]["blocked"], blocked)
                issue = ir.async_get(self.hass).async_get_issue(DOMAIN, "access_" + self.key)
                self.assertEqual(issue is not None, blocked)
                for entity_id in runtime.entities[self.key].values():
                    self.assertEqual(self.hass.states.get(entity_id).state == "unavailable", blocked)
        pairing.connection.transport.close.assert_called_once()
        await self.assert_persisted_block(blocked)

    async def prepare_retry_pair(self, runtime):
        peer = make_owned("retry-peer", self.target["accessory_key"], {})
        peer["recovery"] = False
        peer_key = peer["entry_id"]
        runtime.records[peer_key] = {"target": peer, "phase": "active"}
        await self.vault.put(peer_key, runtime.records[peer_key])
        runtime.sync_targets()
        keys = {self.key, peer_key}
        for key in keys:
            runtime.engine.states[key].status = "unreachable"
        return keys

    async def test_cancelled_retry_checkpoints_a_block_discovered_before_a_stalled_peer(self):
        await self.check_stalled_peer(preflight=False)

    async def test_preflight_checkpoints_discovery_rejection_before_stalled_peer(self):
        await self.check_stalled_peer(preflight=True)

    async def check_stalled_peer(self, *, preflight):
        runtime = await self.prepare_published_runtime()
        keys = await self.prepare_retry_pair(runtime)

        stalled = asyncio.Event()

        async def read(target):
            if target["entry_id"] == self.key:
                raise SafetyFailure()
            await stall_until_cancelled(stalled)

        self.backend.read_ha.side_effect = read
        async with self.stalled_check(runtime, keys, preflight=preflight) as persisted:
            await stalled.wait()
            await persisted.wait()
            await self.assert_persisted_block(True)
            for entity_id in runtime.entities[self.key].values():
                self.assertEqual(self.hass.states.get(entity_id).state, "unavailable")
        await self.assert_persisted_block(True)

    async def test_simultaneous_retry_blocks_share_a_durable_checkpoint(self):
        _, runtime = await self.make_runtime(recovery=False, phase="active")
        self.addAsyncCleanup(runtime.stop)
        keys = await self.prepare_retry_pair(runtime)
        self.backend.read_ha.side_effect = SafetyFailure
        with (
            patch.object(runtime_module, "sleep", AsyncMock()),
            patch.object(runtime, "save_state", wraps=runtime.save_state) as save,
        ):
            await runtime._retry_reads(keys, runtime_module.monotonic())
        save.assert_awaited_once()
        loaded = await Vault(self.hass).load()
        states = await loaded.load_states()
        for key in keys:
            self.assertTrue(states[key]["blocked"])

    async def test_shutdown_flushes_retry_diagnostics_before_controller_close(self):
        _, runtime = await self.make_runtime(recovery=False, phase="active")
        self.addAsyncCleanup(runtime.stop)
        runtime.engine.states[self.key].status = "unreachable"
        self.backend.read_ha.side_effect = OSError()
        between_attempts = asyncio.Event()

        async def sleep(_delay):
            if runtime.engine.states[self.key].failures:
                await stall_until_cancelled(between_attempts)

        with patch.object(runtime_module, "sleep", sleep):
            runtime.retry_task = asyncio.create_task(runtime._retry_reads({self.key}, runtime_module.monotonic()))
            try:
                await asyncio.wait_for(between_attempts.wait(), 2)
                self.assertNotIn(self.key, await self.vault.load_states())
            finally:
                await runtime.stop()
        loaded = await Vault(self.hass).load()
        self.assertEqual((await loaded.load_states())[self.key]["failures"], 1)

    async def test_sleeping_retry_rechecks_whether_the_device_was_paused(self):
        _, runtime = await self.make_runtime(recovery=False, phase="active")
        self.addAsyncCleanup(runtime.stop)
        runtime.engine.states[self.key].status = "unreachable"

        async def pause_during_sleep(_delay):
            await runtime.cancel_device(self.key)

        with patch.object(runtime_module, "sleep", pause_during_sleep):
            await runtime._retry_reads({self.key}, runtime_module.monotonic())
        self.assertTrue(self.vault.record(self.key)["cancelled"])
        self.backend.read_ha.assert_not_awaited()

    async def test_retry_offsets_skip_busy_or_overrun_slots_without_catching_up(self):
        _, runtime = await self.make_runtime(recovery=False, phase="active")
        self.addAsyncCleanup(runtime.stop)
        runtime.engine.states[self.key].status = "unreachable"
        clock = 0
        attempts = []

        async def advance(delay):
            nonlocal clock
            clock += delay

        async def slow_read(target):
            attempts.append(clock)
            await advance(25)
            raise TimeoutError

        self.backend.read_ha.side_effect = slow_read
        with patch.object(runtime_module, "monotonic", lambda: clock), patch.object(runtime_module, "sleep", advance):
            async with runtime.engine.lock:
                await runtime._retry_reads({self.key}, runtime_module.monotonic())
            self.assertEqual(attempts, [])
            self.assertEqual(clock, 60)
            clock = 0
            await runtime._retry_reads({self.key}, runtime_module.monotonic())
            self.assertEqual(attempts, [10, 60])
            self.backend.read_ha.side_effect = TimeoutError()
            clock = 0
            await runtime._retry_reads({self.key}, runtime_module.monotonic())
            self.assertEqual(clock, 60)
            self.assertEqual(self.backend.read_ha.await_count, 5)

    async def test_overrun_final_slot_still_saves_earlier_retry_diagnostics(self):
        _, runtime = await self.make_runtime(recovery=False, phase="active")
        self.addAsyncCleanup(runtime.stop)
        runtime.engine.states[self.key].status = "unreachable"
        clock = 0

        async def slow_read(target):
            nonlocal clock
            clock = 65
            raise TimeoutError

        self.backend.read_ha.side_effect = slow_read
        with (
            patch.object(runtime_module, "monotonic", lambda: clock),
            patch.object(runtime_module, "sleep", AsyncMock()),
            patch.object(runtime, "save_state", wraps=runtime.save_state) as save,
        ):
            await runtime._retry_reads({self.key}, 0)
        self.backend.read_ha.assert_awaited_once()
        save.assert_awaited_once()
        loaded = await Vault(self.hass).load()
        self.assertEqual((await loaded.load_states())[self.key]["failures"], 1)

    async def test_delayed_retry_task_and_late_wakeup_skip_missed_slots(self):
        _, runtime = await self.make_runtime(recovery=False, phase="active")
        self.addAsyncCleanup(runtime.stop)
        runtime.engine.states[self.key].status = "unreachable"
        clock = 12
        waits = []

        async def wake(delay):
            nonlocal clock
            waits.append(delay)
            clock += delay
            if clock == 30:
                clock = 59.9

        self.backend.read_ha.side_effect = TimeoutError
        with patch.object(runtime_module, "monotonic", lambda: clock), patch.object(runtime_module, "sleep", wake):
            await runtime._retry_reads({self.key}, 0)
        self.assertEqual(waits[0], 18)
        self.assertAlmostEqual(waits[1], 0.1)
        self.backend.read_ha.assert_awaited_once()

    async def test_poll_finishing_after_stop_cannot_create_a_retry(self):
        _, runtime = await self.make_runtime(recovery=False, phase="active")
        self.addAsyncCleanup(runtime.stop)
        self.backend.read_ha.side_effect = OSError()
        runtime.publish(self.target, {"temperature": 21, "humidity": 45})
        with patch.object(runtime.audit, "check", side_effect=runtime.stop):
            await runtime.update()
        self.assertTrue(runtime.closed)
        self.assertIsNone(runtime.retry_task)

    async def test_manual_poll_replaces_sleeping_retry_with_newly_unreachable_peer(self):
        self.enable_native_sensor_platform()
        config, peer = await self.prepare_mixed_entry()
        with self.native_network_boundary():
            self.assertTrue(await self.hass.config_entries.async_setup(config.entry_id))
            runtime = config.runtime_data
            try:
                await runtime.startup_refresh()
                offline = self.key

                async def read(target):
                    if target["entry_id"] == offline:
                        raise OSError()
                    return {"temperature": 22, "humidity": 46}

                sleeping = asyncio.Event()

                async def hold_first_timer(_delay):
                    sleeping.set()
                    await asyncio.Event().wait()

                self.backend.read_ha.side_effect = read
                with patch.object(runtime_module, "sleep", hold_first_timer):
                    await runtime.coordinator.async_refresh()
                    previous = runtime.retry_task
                    await asyncio.wait_for(sleeping.wait(), 2)
                offline = peer["entry_id"]
                with patch.object(runtime_module, "sleep", AsyncMock()):
                    await runtime.coordinator.async_refresh()
                    self.assertIsNot(runtime.retry_task, previous)
                    await asyncio.wait_for(runtime.retry_task, 2)
                self.assertTrue(previous.cancelled())
                self.assertEqual(runtime.engine.states[self.key].status, "healthy")
                self.assertEqual(runtime.engine.states[offline].consecutive_failures, 4)
            finally:
                await self.hass.config_entries.async_unload(config.entry_id)

    async def test_retry_journal_failure_raises_issue_and_stop_drains_sleep(self):
        _, runtime = await self.make_runtime(recovery=False, phase="active")
        self.addAsyncCleanup(runtime.stop)
        self.backend.read_ha.side_effect = SafetyFailure()
        runtime.engine.states[self.key].status = "unreachable"
        with (
            patch.object(runtime_module, "sleep", AsyncMock()),
            patch.object(runtime, "save_state", AsyncMock(side_effect=OSError())),
            patch.object(runtime, "_report_check_failure") as report,
        ):
            await runtime._retry_reads({self.key}, runtime_module.monotonic())
            report.assert_called_once()
        self.assertTrue(runtime.engine.states[self.key].blocked)
        runtime.engine.states[self.key].blocked = False
        self.backend.read_ha.side_effect = OSError()
        await runtime.startup_refresh()
        retry = runtime.retry_task
        await runtime.startup_refresh()
        self.assertIsNot(runtime.retry_task, retry)
        await asyncio.sleep(0)
        self.assertTrue(retry.cancelled())
        await runtime.stop()
        self.assertTrue(runtime.retry_task.cancelled())

    async def test_setup_and_healthy_reports_finish_before_a_stalled_preflight_peer(self):
        self.enable_native_sensor_platform()
        config, peer = await self.prepare_mixed_entry()
        outages = integration.ConnectionRepairs.for_entry(self.hass, config.entry_id)
        outages.lost(self.key, "Example HomePod")
        timer = outages.pending[self.key]
        begun, forwarded, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        forward_platforms = self.hass.config_entries.async_forward_entry_setups

        async def read(target):
            if target["entry_id"] == peer["entry_id"]:
                begun.set()
                await release.wait()
                raise OSError()
            return {"temperature": 21, "humidity": 45}

        async def forward(*args):
            await forward_platforms(*args)
            forwarded.set()

        self.backend.read_ha.side_effect = read
        with (
            self.native_network_boundary() as controller,
            patch.object(self.hass.config_entries, "async_forward_entry_setups", AsyncMock(side_effect=forward)) as fwd,
        ):
            setup = asyncio.create_task(self.hass.config_entries.async_setup(config.entry_id))
            try:
                async with asyncio.timeout(2):
                    await begun.wait()
                    await forwarded.wait()
                self.assertTrue(timer.cancelled())
                self.assertTrue(await asyncio.wait_for(asyncio.shield(setup), 2))
                self.assertIs(config.state, ConfigEntryState.LOADED)
                runtime = config.runtime_data
                await runtime.verify_publication(self.target)
                self.assertEqual(set(runtime.entities[self.key]), {"temperature", "humidity"})
                with self.assertRaises(OSError):
                    await runtime.verify_publication(peer)
                release.set()
                await asyncio.wait_for(runtime.preflight_task, 2)
                fwd.assert_awaited_once()
                self.assertEqual(self.backend.read_ha.await_count, 2)
                self.assertEqual(runtime.engine.states[peer["entry_id"]].status, "unreachable")
                self.assertEqual(runtime.coordinator.data[peer["entry_id"]]["status"], "unreachable")
                self.assertEqual(runtime.engine.states[self.key].auth_failures, 0)
                self.backend.restore_missing.assert_not_awaited()
                self.assertTrue(await self.hass.config_entries.async_unload(config.entry_id))
                self.assertFalse(async_get_platforms(self.hass, DOMAIN))
                self.assertEqual(runtime.measurement_listeners, {})
                self.assertEqual(runtime._startup_samples, {})
                self.assertNotIn(integration.OWNER, self.hass.data)
                controller.async_stop.assert_awaited_once()
            finally:
                release.set()
                await asyncio.gather(setup, return_exceptions=True)
                if config.state is ConfigEntryState.LOADED:
                    await self.hass.config_entries.async_unload(config.entry_id)

    async def test_slow_peer_publishes_after_core_starts_and_its_read_is_reused(self):
        self.enable_native_sensor_platform()
        self.hass.state = CoreState.not_running
        config, peer = await self.prepare_mixed_entry()
        release = asyncio.Event()

        async def read(target):
            if target["entry_id"] == peer["entry_id"]:
                await release.wait()
            return {"temperature": 21, "humidity": 45}

        self.backend.read_ha.side_effect = read
        with (
            patch.object(events.EventStream, "listen", side_effect=asyncio.Event().wait),
            self.native_network_boundary(),
            patch.object(integration, "async_at_started", async_at_started),
            patch.object(integration, "discover_devices", AsyncMock(return_value={})),
        ):
            try:
                self.assertTrue(await asyncio.wait_for(self.hass.config_entries.async_setup(config.entry_id), 2))
                runtime = config.runtime_data
                await asyncio.wait_for(self.hass.async_start(), 2)
                self.assertIs(self.hass.state, CoreState.running)
                self.assertFalse(runtime.preflight_task.done())
                with self.assertRaises(OSError):
                    await runtime.verify_publication(peer)
                release.set()
                await asyncio.wait_for(runtime.preflight_task, 2)
                await self.hass.async_block_till_done()
                await runtime.verify_publication(peer)
                self.assertEqual(runtime.engine.states[peer["entry_id"]].status, "healthy")
                self.assertEqual(self.backend.read_ha.await_count, 2)
                self.backend.restore_missing.assert_not_awaited()
            finally:
                release.set()
                if config.state is ConfigEntryState.LOADED:
                    await self.hass.config_entries.async_unload(config.entry_id)

    async def test_unload_cancels_stalled_preflight_before_stopping_controller(self):
        self.enable_native_sensor_platform()
        config, peer = await self.prepare_mixed_entry()
        draining, drained, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def read(target):
            if target["entry_id"] == peer["entry_id"]:
                try:
                    await asyncio.Event().wait()
                finally:
                    draining.set()
                    await release.wait()
                    drained.set()
            return {"temperature": 21, "humidity": 45}

        self.backend.read_ha.side_effect = read
        with self.native_network_boundary() as controller:
            self.assertTrue(await asyncio.wait_for(self.hass.config_entries.async_setup(config.entry_id), 2))
            runtime = config.runtime_data
            probes = runtime.preflight_task
            unload = asyncio.create_task(self.hass.config_entries.async_unload(config.entry_id))
            shutdown = None
            try:
                await asyncio.wait_for(draining.wait(), 2)
                # HA can cancel the entry's background tasks while unload is draining.
                probes.cancel()
                unload.cancel()
                shutdown = asyncio.create_task(runtime.stop())
                await asyncio.sleep(0)
                controller.async_stop.assert_not_awaited()
                self.assertFalse(unload.done())
                self.assertFalse(shutdown.done())
            finally:
                release.set()
                self.assertTrue(await asyncio.wait_for(unload, 2))
                if shutdown is not None:
                    await asyncio.wait_for(shutdown, 2)
            self.assertTrue(probes.cancelled())
            self.assertTrue(drained.is_set())
            self.assertNotIn(peer["entry_id"], runtime.readings)
            self.assertIs(config.state, ConfigEntryState.NOT_LOADED)
            self.assertNotIn(integration.OWNER, self.hass.data)
            controller.async_stop.assert_awaited_once()

    async def test_cancelled_setup_persists_identity_block_observed_during_initial_checkpoint(self):
        self.enable_native_sensor_platform()
        config, rejected = await self.prepare_mixed_entry()
        rejected_key = rejected["entry_id"]
        saving, reject_identity, identity_rejected = asyncio.Event(), asyncio.Event(), asyncio.Event()
        save_state = runtime_module.Runtime.save_state

        async def read(target):
            if target["entry_id"] == rejected_key:
                await reject_identity.wait()
                identity_rejected.set()
                raise SafetyFailure("synthetic_identity_validation_failed")
            return {"temperature": 21, "humidity": 45}

        async def save(runtime, snapshot):
            if not snapshot[rejected_key]["blocked"]:
                saving.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    # A write in progress can commit the older snapshot while draining.
                    await save_state(runtime, snapshot)
            else:
                await save_state(runtime, snapshot)

        self.backend.read_ha.side_effect = read
        with self.native_network_boundary(), patch.object(runtime_module.Runtime, "save_state", save):
            setup = asyncio.create_task(self.hass.config_entries.async_setup(config.entry_id))
            try:
                await asyncio.wait_for(saving.wait(), 2)
                with self.assertLogs(runtime_module.__name__, level="WARNING"):
                    reject_identity.set()
                    await asyncio.wait_for(identity_rejected.wait(), 2)
                self.assertTrue(config.runtime_data.engine.states[rejected_key].blocked)
            finally:
                setup.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(setup, 2)
        restored = await Vault(self.hass).load()
        self.assertTrue(restored.data["states"][rejected_key]["blocked"])

    async def test_unload_persists_late_identity_block_with_another_probe_stalled(self):
        self.enable_native_sensor_platform()
        config, stalled = await self.prepare_mixed_entry()
        rejected = await self.add_active_peer(config, "synthetic-rejected-peer")
        rejected_key = rejected["entry_id"]
        reject_identity, identity_rejected = asyncio.Event(), asyncio.Event()
        saving, release_save = asyncio.Event(), asyncio.Event()
        save_state = runtime_module.Runtime.save_state

        async def read(target):
            if target["entry_id"] == stalled["entry_id"]:
                await asyncio.Event().wait()
            if target["entry_id"] == rejected_key:
                await reject_identity.wait()
                identity_rejected.set()
                raise SafetyFailure("synthetic_identity_validation_failed")
            return {"temperature": 21, "humidity": 45}

        async def save(runtime, snapshot):
            if snapshot[rejected_key]["blocked"]:
                saving.set()
                await release_save.wait()
            await save_state(runtime, snapshot)

        self.backend.read_ha.side_effect = read
        with self.native_network_boundary(), patch.object(runtime_module.Runtime, "save_state", save):
            try:
                self.assertTrue(await asyncio.wait_for(self.hass.config_entries.async_setup(config.entry_id), 2))
                runtime = config.runtime_data
                probes = runtime.preflight_task
                with self.assertLogs(runtime_module.__name__, level="WARNING"):
                    reject_identity.set()
                    await asyncio.wait_for(identity_rejected.wait(), 2)
                self.assertTrue(runtime.engine.states[rejected_key].blocked)
                # Also exercise shutdown cancelling the task before unload begins.
                probes.cancel()
                unload = asyncio.create_task(self.hass.config_entries.async_unload(config.entry_id))
                try:
                    await asyncio.wait_for(saving.wait(), 2)
                    probes.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(unload.done())
                finally:
                    release_save.set()
                    self.assertTrue(await asyncio.wait_for(unload, 2))
                self.assertTrue(probes.cancelled())
            finally:
                if config.state is ConfigEntryState.LOADED:
                    await self.hass.config_entries.async_unload(config.entry_id)
        restored = await Vault(self.hass).load()
        self.assertTrue(restored.data["states"][rejected_key]["blocked"])

    async def test_failed_background_checkpoint_reports_a_repair_and_retries_on_unload(self):
        self.enable_native_sensor_platform()
        commit = self.vault._commit
        for retry_fails in (False, True):
            with self.subTest(retry_fails=retry_fails):
                config, peer = await self.prepare_mixed_entry()
                peer_key = peer["entry_id"]
                release = asyncio.Event()
                attempts = 0

                async def read(target):
                    if target["entry_id"] == peer_key:
                        await release.wait()
                        raise SafetyFailure("synthetic_identity_validation_failed")
                    return {"temperature": 21, "humidity": 45}

                async def write(data, index=None):
                    nonlocal attempts
                    attempts += 1
                    if attempts == 2 or (attempts == 3 and retry_fails):
                        raise OSError("synthetic journal failure")
                    await commit(data, index)

                self.backend.read_ha.side_effect = read
                with (
                    self.native_network_boundary() as controller,
                    patch.object(self.vault, "_commit", side_effect=write),
                ):
                    try:
                        self.assertTrue(
                            await asyncio.wait_for(self.hass.config_entries.async_setup(config.entry_id), 2)
                        )
                        self.assertEqual(attempts, 1)
                        runtime = config.runtime_data
                        with self.assertLogs(runtime_module.__name__, level="WARNING"):
                            release.set()
                            await asyncio.wait_for(runtime.preflight_task, 2)
                        self.assertIs(config.state, ConfigEntryState.LOADED)
                        await runtime.verify_publication(self.target)
                        self.assertTrue(runtime.coordinator.data[peer_key]["blocked"])
                        self.assertEqual(attempts, 2)
                        self.assertIsNotNone(ir.async_get(self.hass).async_get_issue(DOMAIN, "checks_unavailable"))
                    finally:
                        release.set()
                        if config.state is ConfigEntryState.LOADED:
                            self.assertTrue(await self.hass.config_entries.async_unload(config.entry_id))
                    self.assertEqual(attempts, 3)
                    controller.async_stop.assert_awaited_once()
                if not retry_fails:
                    restored = await Vault(self.hass).load()
                    self.assertTrue(restored.data["states"][peer_key]["blocked"])
                else:
                    self.backend.read_ha.reset_mock()
                    with self.native_network_boundary():
                        self.assertTrue(
                            await asyncio.wait_for(self.hass.config_entries.async_setup(config.entry_id), 2)
                        )
                        try:
                            self.assertTrue(config.runtime_data.engine.states[peer_key].blocked)
                            self.backend.read_ha.assert_awaited_once()
                        finally:
                            self.assertTrue(await self.hass.config_entries.async_unload(config.entry_id))
                    restored = await Vault(self.hass).load()
                    self.assertTrue(restored.data["states"][peer_key]["blocked"])
                ir.async_delete_issue(self.hass, DOMAIN, "checks_unavailable")

    async def test_failed_preflight_quiesces_queued_refresh_before_platform_teardown(self):
        config = await self.prepare_entry()
        self.hass.state = CoreState.running
        saving, fail_save = asyncio.Event(), asyncio.Event()
        refresh_waiting = asyncio.Event()
        unloading, finish_unload = asyncio.Event(), asyncio.Event()

        async def save(_runtime, _state):
            saving.set()
            await fail_save.wait()
            raise OSError("synthetic startup save failure")

        async def unload(*_args):
            unloading.set()
            await finish_unload.wait()
            return True

        with (
            self.network_boundary(),
            patch.object(runtime_module, "HomeKitBackend", return_value=self.backend),
            patch.object(runtime_module.Runtime, "save_state", save),
            patch.object(self.hass.config_entries, "async_unload_platforms", side_effect=unload),
        ):
            setup = asyncio.create_task(integration.async_setup_entry(self.hass, config))
            refresh = None
            try:
                await asyncio.wait_for(saving.wait(), 2)
                runtime = config.runtime_data
                check_all = runtime.engine.check_all

                async def check_when_unlocked(check_devices):
                    refresh_waiting.set()
                    await check_all(check_devices)

                with (
                    patch.object(runtime.engine, "check_all", side_effect=check_when_unlocked),
                    patch.object(runtime, "_check_devices", AsyncMock()) as check_devices,
                ):
                    refresh = asyncio.create_task(runtime.update())
                    await asyncio.wait_for(refresh_waiting.wait(), 2)
                    self.assertTrue(runtime.engine.lock.locked())
                    fail_save.set()
                    await asyncio.wait_for(unloading.wait(), 2)
                    await asyncio.wait_for(refresh, 2)
                    check_devices.assert_not_awaited()
                    self.assertTrue(runtime.stopped)

                finish_unload.set()
                with self.assertRaises(ConfigEntryNotReady):
                    await asyncio.wait_for(setup, 2)
            finally:
                fail_save.set()
                finish_unload.set()
                await asyncio.gather(setup, return_exceptions=True)
                if refresh is not None:
                    await asyncio.gather(refresh, return_exceptions=True)

    async def test_cancelled_setup_does_not_release_queued_checks_after_successful_final_save(self):
        config = await self.prepare_entry()
        self.hass.state = CoreState.running
        saving, finish_save, refresh_queued = asyncio.Event(), asyncio.Event(), asyncio.Event()
        check_devices = AsyncMock()

        async def save(_runtime, _state):
            saving.set()
            await finish_save.wait()
            self.hass.loop.call_soon(setup.cancel)

        async def refresh():
            refresh_queued.set()
            await config.runtime_data.engine.check_all(check_devices)

        with (
            self.network_boundary(),
            patch.object(runtime_module, "HomeKitBackend", return_value=self.backend),
            patch.object(runtime_module.Runtime, "save_state", save),
        ):
            setup = asyncio.create_task(integration.async_setup_entry(self.hass, config))
            update = None
            try:
                await asyncio.wait_for(saving.wait(), 2)
                update = asyncio.create_task(refresh())
                await asyncio.wait_for(refresh_queued.wait(), 2)
                finish_save.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(setup, 2)
                await asyncio.wait_for(update, 2)
                check_devices.assert_not_awaited()
            finally:
                finish_save.set()
                await asyncio.gather(setup, return_exceptions=True)
                if update is not None:
                    await asyncio.gather(update, return_exceptions=True)

    async def test_failed_setup_rolls_back_forwarding_and_drains_probes(self):
        for failure in ("forward", "journal", "cancel", "probe_cancelled", "rollback_refused", "rollback_failed"):
            with self.subTest(failure=failure):
                config, peer = await self.prepare_mixed_entry()
                platform = fixtures.sensor_platform(self.hass, config)
                probing, published, exited = asyncio.Event(), asyncio.Event(), asyncio.Event()
                finish_probe, finish_forward = asyncio.Event(), asyncio.Event()
                unloading, finish_unload = asyncio.Event(), asyncio.Event()

                async def read(target):
                    if target["entry_id"] != peer["entry_id"]:
                        await probing.wait()
                        return {"temperature": 21, "humidity": 45}
                    probing.set()
                    try:
                        await finish_probe.wait()
                        if failure == "probe_cancelled":
                            raise asyncio.CancelledError
                        raise OSError()
                    finally:
                        exited.set()

                async def forward(*_args):
                    await self.add_sensors(config, platform)
                    published.set()
                    if failure == "forward":
                        raise OSError()
                    if failure == "cancel":
                        await finish_forward.wait()

                async def unload(*_args):
                    self.assertTrue(exited.is_set())
                    if failure == "cancel":
                        self.assertTrue(finish_forward.is_set())
                        unloading.set()
                        await finish_unload.wait()
                    if failure == "rollback_refused":
                        return False
                    if failure == "rollback_failed":
                        raise OSError()
                    await platform.async_reset()
                    return True

                self.backend.read_ha.side_effect = read
                rollback_failed = failure in ("rollback_refused", "rollback_failed")
                journal = OSError() if failure == "journal" or rollback_failed else None
                with (
                    self.network_boundary() as controller,
                    patch.object(runtime_module, "HomeKitBackend", return_value=self.backend),
                    patch.object(runtime_module.Runtime, "save_state", AsyncMock(side_effect=journal)),
                    patch.object(self.hass.config_entries, "async_forward_entry_setups", side_effect=forward),
                    patch.object(
                        self.hass.config_entries, "async_unload_platforms", side_effect=unload
                    ) as unload_sensors,
                ):
                    setup = asyncio.create_task(integration.async_setup_entry(self.hass, config))
                    try:
                        await asyncio.wait_for(published.wait(), 2)
                        error = ConfigEntryNotReady
                        if journal or failure == "probe_cancelled":
                            finish_probe.set()
                        if failure == "probe_cancelled":
                            error = asyncio.CancelledError
                        if failure == "cancel":
                            error = asyncio.CancelledError
                            setup.cancel()
                            await asyncio.wait_for(exited.wait(), 2)
                            self.assertFalse(setup.done())
                            finish_forward.set()
                            await asyncio.wait_for(unloading.wait(), 2)
                            setup.cancel()
                            await asyncio.sleep(0)
                            self.assertFalse(setup.done())
                            finish_unload.set()
                        with self.assertRaises(error):
                            await asyncio.wait_for(setup, 2)
                        unload_sensors.assert_awaited_once()
                        controller.async_stop.assert_awaited_once()
                        self.assertEqual(config.runtime_data._startup_samples, {})
                        self.assertTrue(config.runtime_data.closed)
                        if rollback_failed:
                            self.assertEqual(self.hass.data[integration.OWNER], config.entry_id)
                        else:
                            self.assertEqual(platform.entities, {})
                            self.assertNotIn(integration.OWNER, self.hass.data)
                    finally:
                        finish_forward.set()
                        finish_probe.set()
                        finish_unload.set()
                        await asyncio.gather(setup, return_exceptions=True)
                        await platform.async_reset()
                        await config._async_process_on_unload(self.hass)
                        self.hass.data.pop(integration.OWNER, None)
                        await self.vault.remove(peer["entry_id"])

    async def test_optional_name_discovery_does_not_block_setup(self):
        config = await self.prepare_entry()
        release = asyncio.Event()

        async def slow_names(*_args, **_kwargs):
            await release.wait()

        with (
            self.network_boundary(),
            patch.object(runtime_module, "HomeKitBackend", return_value=self.backend),
            patch.object(integration, "discover_devices", AsyncMock(side_effect=slow_names)) as names,
        ):
            try:
                self.assertTrue(await asyncio.wait_for(integration.async_setup_entry(self.hass, config), 1))
                names.assert_not_awaited()
                self.backend.read_ha.assert_awaited_once()
                self.assertEqual(config.runtime_data.readings[self.key][1], {"temperature": 21, "humidity": 45})
            finally:
                release.set()
                runtime = getattr(config, "runtime_data", None)
                if runtime:
                    await runtime.stop()

    async def test_setup_retry_finishes_previous_rollback_before_forwarding(self):
        config = await self.prepare_entry()
        retry_owner = fixtures.entry({"device_keys": [self.key]})
        self.hass.config_entries._entries[retry_owner.entry_id] = retry_owner
        unload = AsyncMock(side_effect=[False, OSError(), False, True, True])
        with (
            self.network_boundary() as controller,
            patch.object(runtime_module, "HomeKitBackend", return_value=self.backend),
            patch.object(runtime_module.Runtime, "save_state", AsyncMock(side_effect=[OSError(), None])),
            patch.object(self.hass.config_entries, "async_forward_entry_setups", AsyncMock()) as forward,
            patch.object(self.hass.config_entries, "async_unload_platforms", unload),
        ):
            with self.assertRaises(ConfigEntryNotReady):
                await integration.async_setup_entry(self.hass, config)
            previous = config.runtime_data
            with self.assertRaises(ConfigEntryNotReady):
                await integration.async_setup_entry(self.hass, retry_owner)
            unload.assert_awaited_once()
            for _ in range(2):
                with self.assertRaises(ConfigEntryNotReady):
                    await integration.async_setup_entry(self.hass, config)
                forward.assert_awaited_once()
                controller.async_start.assert_awaited_once()
                self.assertIs(config.runtime_data, previous)
            try:
                self.assertTrue(await integration.async_setup_entry(self.hass, config))
                self.assertIsNot(config.runtime_data, previous)
                self.assertEqual(unload.await_count, 4)
                self.assertEqual(forward.await_count, 2)
                self.assertEqual(controller.async_start.await_count, 2)
                self.assertEqual(self.hass.data[integration.OWNER], config.entry_id)
                self.assertTrue(await integration.async_unload_entry(self.hass, config))
                self.assertNotIn(integration.OWNER, self.hass.data)
            finally:
                await config._async_process_on_unload(self.hass)
                await config.runtime_data.stop()

    async def test_setup_retry_finishes_the_previous_controller_shutdown(self):
        for forwarded in (False, True):
            with self.subTest(forwarded=forwarded):
                config = await self.prepare_entry()
                controller = SimpleNamespace(
                    async_start=AsyncMock(), async_stop=AsyncMock(side_effect=[OSError(), None, None])
                )
                journal = AsyncMock(side_effect=[OSError() if forwarded else None, None])
                if not forwarded:
                    self.backend.read_ha.side_effect = OSError()
                with (
                    self.network_boundary(controller),
                    patch.object(runtime_module, "HomeKitBackend", return_value=self.backend),
                    patch.object(runtime_module.Runtime, "save_state", journal),
                    patch.object(
                        self.hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
                    ) as unload,
                ):
                    with self.assertRaises(ConfigEntryNotReady):
                        await integration.async_setup_entry(self.hass, config)
                    previous = config.runtime_data
                    self.assertFalse(previous.closed)
                    self.assertEqual(self.hass.data[integration.OWNER], config.entry_id)
                    self.backend.read_ha.side_effect = None
                    try:
                        self.assertTrue(await integration.async_setup_entry(self.hass, config))
                        self.assertTrue(previous.closed)
                        self.assertIsNot(config.runtime_data, previous)
                        self.assertEqual(unload.await_count, int(forwarded))
                        self.assertEqual(controller.async_stop.await_count, 2)
                        self.assertTrue(await integration.async_unload_entry(self.hass, config))
                    finally:
                        await config._async_process_on_unload(self.hass)
                        await config.runtime_data.stop()

    async def test_cancelled_preflight_probe_cancels_and_drains_a_stalled_peer(self):
        _, runtime = await self.make_runtime(recovery=False)
        runtime.records[self.key]["phase"] = "active"
        peer = make_owned("disposable-stalled-peer", self.target["accessory_key"], {})
        runtime.records[peer["entry_id"]] = {"target": peer, "phase": "active"}
        runtime.sync_targets()
        entered, drained = asyncio.Event(), asyncio.Event()

        async def read(target):
            if target["entry_id"] == self.key:
                await entered.wait()
                raise asyncio.CancelledError
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                drained.set()

        self.backend.read_ha.side_effect = read
        try:
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(runtime.preflight(), 2)
            self.assertTrue(drained.is_set())
            self.assertFalse(runtime.engine.lock.locked())
            self.backend.restore_missing.assert_not_awaited()
        finally:
            await runtime.stop()

    async def prepare_refused_native_rollback(self):
        config = await self.prepare_entry()
        with (
            self.native_network_boundary(),
            patch.object(runtime_module.Runtime, "save_state", AsyncMock(side_effect=OSError())),
            patch.object(self.hass.config_entries, "async_unload_platforms", AsyncMock(return_value=False)),
        ):
            self.assertFalse(await self.hass.config_entries.async_setup(config.entry_id))
        self.assertEqual(config.state, ConfigEntryState.SETUP_RETRY)
        self.assertEqual(self.hass.data[integration.OWNER], config.entry_id)
        [platform] = [p for p in async_get_platforms(self.hass, DOMAIN) if p.config_entry is config]
        self.assertEqual(len(platform.entities), 3)
        measurements = config.runtime_data.entities[self.key]
        self.assertEqual(set(measurements), {"temperature", "humidity"})
        for entity_id in measurements.values():
            self.assertEqual(self.hass.states.get(entity_id).state, "unavailable")
        return config, platform

    async def test_native_retry_clears_platform_left_registered_by_partial_teardown(self):
        self.enable_native_sensor_platform()
        config = await self.prepare_entry()
        other_platform = fixtures.sensor_platform(self.hass, fixtures.entry())
        other_platform.async_prepare()
        destroy = EntityPlatform.async_destroy
        failed = False

        async def fail_first_destroy(platform):
            nonlocal failed
            if platform.config_entry is config and not failed:
                failed = True
                raise OSError("disposable teardown failure")
            await destroy(platform)

        try:
            with (
                self.native_network_boundary(),
                patch.object(runtime_module.Runtime, "save_state", AsyncMock(side_effect=[OSError(), None])),
                patch.object(EntityPlatform, "async_destroy", fail_first_destroy),
            ):
                with self.assertLogs(level="ERROR"):
                    self.assertFalse(await self.hass.config_entries.async_setup(config.entry_id))
                self.assertEqual(config.state, ConfigEntryState.SETUP_RETRY)
                [old_platform] = [p for p in async_get_platforms(self.hass, DOMAIN) if p.config_entry is config]
                self.assertEqual(len(old_platform.entities), 3)
                await config.async_setup_locked(self.hass)
                self.assertEqual(config.state, ConfigEntryState.LOADED)
                self.assertEqual(old_platform.entities, {})
                registered = async_get_platforms(self.hass, DOMAIN)
                self.assertNotIn(old_platform, registered)
                self.assertIn(other_platform, registered)
                await config.runtime_data.verify_publication(self.target)
                self.assertTrue(await self.hass.config_entries.async_unload(config.entry_id))
                self.assertEqual(async_get_platforms(self.hass, DOMAIN), [other_platform])
        finally:
            await other_platform.async_destroy()

    async def test_native_unload_finishes_refused_startup_rollback(self):
        self.enable_native_sensor_platform()
        for operation in ("unload", "remove", "remove_with_retry"):
            with self.subTest(operation=operation):
                config, platform = await self.prepare_refused_native_rollback()
                if operation == "unload":
                    self.assertTrue(await self.hass.config_entries.async_unload(config.entry_id))
                elif operation == "remove":
                    self.assertEqual(
                        await self.hass.config_entries.async_remove(config.entry_id), {"require_restart": False}
                    )
                else:
                    entered, release = asyncio.Event(), asyncio.Event()
                    core_unload = core_sensor.async_unload_entry
                    first_attempt = True

                    async def retry_unload(*args):
                        nonlocal first_attempt
                        if first_attempt:
                            first_attempt = False
                            raise OSError()
                        entered.set()
                        await release.wait()
                        await core_unload(*args)

                    with patch.object(core_sensor, "async_unload_entry", side_effect=retry_unload):
                        try:
                            await self.hass.config_entries.async_remove(config.entry_id)
                            await asyncio.wait_for(entered.wait(), 2)
                            self.assertEqual(self.vault.records(), {})
                            self.assertEqual(self.hass.data[integration.OWNER], config.entry_id)
                            self.assertIn(platform, async_get_platforms(self.hass, DOMAIN))
                        finally:
                            release.set()
                            await self.hass.async_block_till_done()
                await self.hass.async_block_till_done()
                self.assertEqual(config.state, ConfigEntryState.NOT_LOADED)
                self.assertEqual(platform.entities, {})
                self.assertNotIn(platform, async_get_platforms(self.hass, DOMAIN))
                self.assertNotIn(integration.OWNER, self.hass.data)

    async def test_native_replacement_retries_teardown_after_removed_entry(self):
        self.enable_native_sensor_platform()
        config, platform = await self.prepare_refused_native_rollback()
        with patch.object(core_sensor, "async_unload_entry", AsyncMock(side_effect=OSError())) as unload:
            await self.hass.config_entries.async_remove(config.entry_id)
            await self.hass.async_block_till_done()
            self.assertEqual(unload.await_count, 2)
            self.assertEqual(self.vault.records(), {})
            self.assertEqual(self.hass.data[integration.OWNER], config.entry_id)
            self.assertIn(platform, async_get_platforms(self.hass, DOMAIN))
            self.assertIsNone(self.hass.config_entries.async_get_entry(config.entry_id))
            replacement = await self.prepare_entry()
            with self.native_network_boundary():
                self.assertFalse(await self.hass.config_entries.async_setup(replacement.entry_id))
            self.assertEqual(replacement.state, ConfigEntryState.SETUP_RETRY)
            self.assertFalse(hasattr(replacement, "runtime_data"))
            self.assertEqual(unload.await_count, 3)

        with self.native_network_boundary():
            await replacement.async_setup_locked(self.hass)
        self.assertEqual(replacement.state, ConfigEntryState.LOADED)
        self.assertNotIn(platform, async_get_platforms(self.hass, DOMAIN))
        self.assertEqual(self.hass.data[integration.OWNER], replacement.entry_id)
        await replacement.runtime_data.verify_publication(self.target)
        self.assertTrue(await self.hass.config_entries.async_unload(replacement.entry_id))

    async def test_native_removal_retries_incomplete_storage_cleanup_before_provisioning(self):
        self.enable_native_sensor_platform()
        for failed_stage in ("vault", "legacy_state"):
            with self.subTest(failed_stage=failed_stage):
                config, platform = await self.prepare_refused_native_rollback()
                purge = self.vault.purge
                failure_pending = True

                async def purge_vault():
                    if failed_stage == "vault" and failure_pending:
                        raise OSError()
                    await purge()

                async def remove_state():
                    if failed_stage == "legacy_state" and failure_pending:
                        raise OSError()

                store = SimpleNamespace(async_remove=AsyncMock(side_effect=remove_state))
                with (
                    patch.object(self.vault, "purge", side_effect=purge_vault) as purge_mock,
                    patch.object(integration, "Store", return_value=store),
                ):
                    with self.assertLogs(level="ERROR"):
                        await self.hass.config_entries.async_remove(config.entry_id)
                    await self.hass.async_block_till_done()
                    self.assertIsNone(self.hass.config_entries.async_get_entry(config.entry_id))
                    self.assertNotIn(platform, async_get_platforms(self.hass, DOMAIN))
                    self.assertEqual(self.hass.data[integration.OWNER], config.entry_id)
                    self.assertEqual(bool(self.vault.records()), failed_stage == "vault")

                    flow = config_flow.HomePodSensorLinkFlow()
                    flow.hass, flow.context, flow.flow_id, flow.handler = self.hass, {"source": "user"}, "flow", DOMAIN
                    with patch.object(config_flow, "controller_session") as session:
                        self.assertEqual(await flow._prepare(), [])
                        session.assert_not_called()

                    accessory_id = self.target["accessory_id"].lower()
                    request = fixtures.current_request.set(fixtures.Request(peer="127.0.0.1"))
                    try:
                        with patch.object(
                            config_flow, "discover_devices", AsyncMock(return_value={accessory_id: {"name": "HomePod"}})
                        ) as discover:
                            self.assertEqual((await flow.async_step_user())["reason"], "previous_cleanup_failed")
                            discover.assert_not_awaited()
                            failure_pending = False
                            self.assertEqual((await flow.async_step_user())["step_id"], "devices")
                            self.assertIn(accessory_id, flow._discovered)
                    finally:
                        fixtures.current_request.reset(request)
                    self.assertEqual(self.vault.records(), {})
                    self.assertNotIn(integration.OWNER, self.hass.data)
                    if failed_stage == "legacy_state":
                        purge_mock.assert_awaited_once()

                replacement = await self.prepare_entry()
                with self.native_network_boundary():
                    self.assertTrue(await self.hass.config_entries.async_setup(replacement.entry_id))
                await replacement.runtime_data.verify_publication(self.target)
                self.assertEqual(
                    await self.hass.config_entries.async_remove(replacement.entry_id), {"require_restart": False}
                )

    async def test_provisioning_waiter_rechecks_cleanup_replaced_during_removal(self):
        self.enable_native_sensor_platform()
        config, _ = await self.prepare_refused_native_rollback()
        removing, release = asyncio.Event(), asyncio.Event()
        remove = integration._remove_entry

        async def paused_removal(*args):
            removing.set()
            await release.wait()
            await remove(*args)

        flow = config_flow.HomePodSensorLinkFlow()
        flow.hass = self.hass
        with (
            patch.object(integration, "_remove_entry", side_effect=paused_removal),
            patch.object(self.vault, "purge", AsyncMock(side_effect=OSError())) as purge,
            patch.object(config_flow, "controller_session") as session,
        ):
            removal = asyncio.create_task(self.hass.config_entries.async_remove(config.entry_id))
            preparing = None
            try:
                await asyncio.wait_for(removing.wait(), 2)
                self.assertIsNone(self.hass.config_entries.async_get_entry(config.entry_id))
                preparing = asyncio.create_task(flow._prepare())
                await asyncio.sleep(0)
                self.assertFalse(preparing.done())
                with self.assertLogs(level="ERROR"):
                    release.set()
                    await asyncio.wait_for(removal, 2)
                self.assertEqual(await asyncio.wait_for(preparing, 2), [])
                session.assert_not_called()
                await self.hass.async_block_till_done()
                self.assertEqual(purge.await_count, 3)
                self.assertIn(self.key, self.vault.records())
                self.assertEqual(self.hass.data[integration.OWNER], config.entry_id)
            finally:
                release.set()
                await asyncio.gather(removal, *([preparing] if preparing else []), return_exceptions=True)
        self.assertTrue(await integration.async_finish_removed_entry_cleanup(self.hass))

    async def test_native_removal_drains_rollback_and_vault_purge_when_cancelled(self):
        self.enable_native_sensor_platform()
        config, platform = await self.prepare_refused_native_rollback()
        other = native_config({})
        self.hass.config_entries._entries[other.entry_id] = other
        devices, entities = dr.async_get(self.hass), er.async_get(self.hass)
        native_device = devices.async_get_or_create(
            config_entry_id=other.entry_id, identifiers={(other.domain, "disposable-foreign")}
        )
        foreign = entities.async_get_or_create(
            "sensor", "other_platform", "foreign", config_entry=other, device_id=native_device.id
        )
        self.assertEqual(len(er.async_entries_for_config_entry(entities, config.entry_id)), 3)
        store = self.hass.config_entries._store
        await store.async_save(self.hass.config_entries._data_to_save())
        self.assertIn(config.entry_id, Path(store.path).read_text())
        entered, release = asyncio.Event(), asyncio.Event()
        core_unload = core_sensor.async_unload_entry

        async def blocked_unload(*args):
            entered.set()
            await release.wait()
            await core_unload(*args)

        with patch.object(core_sensor, "async_unload_entry", side_effect=blocked_unload):
            removal = asyncio.create_task(self.hass.config_entries.async_remove(config.entry_id))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertIsNone(self.hass.config_entries.async_get_entry(config.entry_id))
                self.assertTrue(self.vault.records())
                for _ in range(2):
                    removal.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(removal.done())
                release.set()
                self.assertEqual(await removal, {"require_restart": False})
            finally:
                release.set()
                await asyncio.gather(removal, return_exceptions=True)
        await self.hass.async_block_till_done()
        self.assertEqual(self.vault.records(), {})
        self.assertNotIn(integration.OWNER, self.hass.data)
        self.assertNotIn(platform, async_get_platforms(self.hass, DOMAIN))
        self.assertEqual(er.async_entries_for_config_entry(entities, config.entry_id), [])
        self.assertEqual(dr.async_entries_for_config_entry(devices, config.entry_id), [])
        self.assertEqual(devices.async_get(native_device.id).config_entry_id, other.entry_id)
        self.assertIsNotNone(entities.async_get(foreign.entity_id))
        self.hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
        await self.hass.async_block_till_done()
        self.assertEqual(
            [row["entry_id"] for row in json.loads(Path(store.path).read_text())["data"]["entries"]], [other.entry_id]
        )

    async def test_cold_start_runs_names_in_background_and_shutdown_drains_them(self):
        config = await self.prepare_entry()
        self.hass.state = CoreState.not_running
        begun, cancelled = asyncio.Event(), asyncio.Event()

        async def slow_names(*_args, **_kwargs):
            begun.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with (
            self.network_boundary(),
            patch.object(runtime_module, "HomeKitBackend", return_value=self.backend),
            patch.object(integration, "async_at_started", async_at_started),
            patch.object(integration, "discover_devices", AsyncMock(side_effect=slow_names)) as names,
        ):
            await integration.async_setup_entry(self.hass, config)
            runtime = config.runtime_data
            names.assert_not_awaited()
            with patch.object(runtime.coordinator, "async_refresh", AsyncMock()) as refresh:
                await asyncio.wait_for(self.hass.async_start(), 1)
                await asyncio.wait_for(begun.wait(), 1)
                refresh.assert_awaited_once()
            self.assertFalse(runtime.name_refresh_task.done())
            await runtime.stop()
            self.assertTrue(cancelled.is_set())
            self.assertTrue(runtime.name_refresh_task.done())
            self.assertTrue(runtime.closed)

    async def test_name_refresh_failure_and_stop_during_initial_refresh_are_safe(self):
        for stop_during_refresh in (False, True):
            with self.subTest(stop_during_refresh=stop_during_refresh):
                config = await self.prepare_entry()
                started = []
                with (
                    self.network_boundary(),
                    patch.object(runtime_module, "HomeKitBackend", return_value=self.backend),
                    patch.object(
                        integration,
                        "async_at_started",
                        side_effect=lambda hass, callback: started.append(callback) or (lambda: None),
                    ),
                    patch.object(integration, "refresh_names", AsyncMock(side_effect=OSError())) as names,
                ):
                    await integration.async_setup_entry(self.hass, config)
                    runtime = config.runtime_data

                    async def refresh():
                        if stop_during_refresh:
                            await runtime.stop()

                    with patch.object(runtime.coordinator, "async_refresh", side_effect=refresh):
                        await started[0](self.hass)
                    if stop_during_refresh:
                        self.assertIsNone(runtime.name_refresh_task)
                        names.assert_not_awaited()
                    else:
                        await runtime.name_refresh_task
                        names.assert_awaited_once()
                    await runtime.stop()
                self.hass.data.pop(integration.OWNER)

    async def test_unreachable_sensor_still_prevents_setup_without_name_discovery(self):
        self.enable_native_sensor_platform()
        config, _ = await self.prepare_mixed_entry()
        self.backend.read_ha.side_effect = OSError()
        with (
            self.native_network_boundary() as controller,
            patch.object(self.hass.config_entries, "async_forward_entry_setups", AsyncMock()) as forward,
            patch.object(integration, "refresh_names", AsyncMock()) as names,
        ):
            self.assertFalse(await asyncio.wait_for(self.hass.config_entries.async_setup(config.entry_id), 2))
        self.assertIs(config.state, ConfigEntryState.SETUP_RETRY)
        outages = config.runtime_data.connections
        self.assertEqual(len(outages.pending), 2)
        for key, timer in list(outages.pending.items()):
            timer.cancel()
            outages._elapsed(key, "Test HomePod")
        warning = ir.async_get(self.hass).async_get_issue(DOMAIN, "connection_lost")
        self.assertEqual(warning.translation_placeholders["count"], "2")
        self.assertEqual(self.backend.read_ha.await_count, 2)
        self.assertEqual(config.runtime_data.entities, {})
        self.assertEqual(config.runtime_data._startup_samples, {})
        controller.async_stop.assert_awaited_once()
        forward.assert_not_awaited()
        names.assert_not_awaited()
        self.backend.restore_missing.assert_not_awaited()
        self.assertNotIn(integration.OWNER, self.hass.data)

    async def test_stop_during_initial_refresh_does_not_launch_discovery_after_close(self):
        config = await self.prepare_entry()
        started = []

        async def discover(*_args):
            await asyncio.Event().wait()

        with (
            self.network_boundary(),
            patch.object(runtime_module, "HomeKitBackend", return_value=self.backend),
            patch.object(
                integration, "async_at_started", side_effect=lambda hass, cb: started.append(cb) or (lambda: None)
            ),
            patch.object(integration, "discover_devices", AsyncMock(side_effect=discover)) as discovery,
        ):
            await integration.async_setup_entry(self.hass, config)
            runtime = config.runtime_data
            try:
                with patch.object(runtime.coordinator, "async_refresh", side_effect=runtime.stop):
                    await started[0](self.hass)
                self.assertTrue(runtime.closed)
                discovery.assert_not_awaited()
                self.assertIsNone(runtime.name_refresh_task)
            finally:
                if runtime.name_refresh_task is not None:
                    runtime.name_refresh_task.cancel()
                    await asyncio.gather(runtime.name_refresh_task, return_exceptions=True)
                await runtime.stop()

    async def test_late_discovery_reply_during_stop_cannot_update_names(self):
        config = await self.prepare_entry()
        begun = asyncio.Event()
        started = []

        async def discover(*_args):
            begun.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return {self.target["accessory_id"]: {"friendly_name": "Late Test HomePod"}}

        with (
            self.network_boundary(),
            patch.object(runtime_module, "HomeKitBackend", return_value=self.backend),
            patch.object(
                integration, "async_at_started", side_effect=lambda hass, cb: started.append(cb) or (lambda: None)
            ),
            patch.object(integration, "discover_devices", AsyncMock(side_effect=discover)),
            patch.object(integration, "refresh_names", AsyncMock()) as refresh_names,
        ):
            await integration.async_setup_entry(self.hass, config)
            runtime = config.runtime_data
            try:
                with patch.object(runtime.coordinator, "async_refresh", AsyncMock()):
                    await started[0](self.hass)
                await asyncio.wait_for(begun.wait(), 1)
                await asyncio.wait_for(runtime.stop(), 1)
                self.assertTrue(runtime.closed)
                self.assertTrue(runtime.name_refresh_task.done())
                refresh_names.assert_not_awaited()
                self.assertEqual(self.vault.record(self.key)["name"], self.record["name"])
            finally:
                await runtime.stop()

    async def test_recent_preflight_is_used_only_for_initial_refresh(self):
        config = await self.prepare_entry()
        self.hass.state = CoreState.not_running
        with (
            patch.object(events.EventStream, "listen", side_effect=asyncio.Event().wait),
            self.network_boundary(),
            patch.object(runtime_module, "HomeKitBackend", return_value=self.backend),
            patch.object(integration, "async_at_started", async_at_started),
        ):
            await integration.async_setup_entry(self.hass, config)
            runtime = config.runtime_data
            platform = fixtures.sensor_platform(self.hass, config)
            try:
                await platform.async_add_entities(
                    [Measurement(runtime, runtime.targets[0], kind) for kind in ("temperature", "humidity")]
                )
                sample_time = runtime.readings[self.key][0]
                await self.hass.async_start()
                await self.hass.async_block_till_done()
                await runtime.name_refresh_task
                self.backend.read_ha.assert_awaited_once()
                self.assertEqual(runtime.readings[self.key][0], sample_time)
                self.assertEqual(runtime.engine.states[self.key].status, "healthy")
                self.backend.session = Mock(return_value=AsyncMock())
                await runtime.coordinator.async_refresh()
                self.backend.session.assert_called_once_with(runtime.targets[0])
                self.backend.read_ha.assert_awaited_once()
                self.backend.restore_missing.assert_not_awaited()
            finally:
                await platform.async_reset()
                await runtime.stop()

    async def test_name_discovery_does_not_hold_the_inventory_lock(self):
        config = await self.prepare_entry()
        begun, release = asyncio.Event(), asyncio.Event()
        started = []

        async def discover(*_args):
            begun.set()
            await release.wait()
            return {self.target["accessory_id"]: {"friendly_name": "Renamed Test HomePod"}}

        with (
            self.network_boundary(),
            patch.object(runtime_module, "HomeKitBackend", return_value=self.backend),
            patch.object(
                integration, "async_at_started", side_effect=lambda hass, cb: started.append(cb) or (lambda: None)
            ),
            patch.object(integration, "discover_devices", AsyncMock(side_effect=discover)),
            patch.object(onboarding, "discover_devices", AsyncMock(side_effect=AssertionError("duplicate discovery"))),
            patch.object(integration, "refresh_names", onboarding.refresh_names),
        ):
            await integration.async_setup_entry(self.hass, config)
            runtime = config.runtime_data
            try:
                with patch.object(runtime.coordinator, "async_refresh", AsyncMock()):
                    await started[0](self.hass)
                await asyncio.wait_for(begun.wait(), 1)
                self.assertFalse(runtime.engine.lock.locked())
                await asyncio.wait_for(runtime.remove_device(self.key), 1)
                release.set()
                await runtime.name_refresh_task
                self.assertNotIn(self.key, self.vault.records())
                self.assertNotIn(self.key, runtime.records)
            finally:
                release.set()
                await runtime.stop()

    async def test_name_discovery_preserves_policy_changes_made_while_browsing(self):
        config = await self.prepare_entry()
        begun, release = asyncio.Event(), asyncio.Event()
        started = []

        async def discover(*_args):
            begun.set()
            await release.wait()
            return {self.target["accessory_id"]: {"friendly_name": "Renamed Test HomePod"}}

        with (
            self.network_boundary(),
            patch.object(runtime_module, "HomeKitBackend", return_value=self.backend),
            patch.object(
                integration, "async_at_started", side_effect=lambda hass, cb: started.append(cb) or (lambda: None)
            ),
            patch.object(integration, "discover_devices", AsyncMock(side_effect=discover)),
            patch.object(integration, "refresh_names", onboarding.refresh_names),
        ):
            await integration.async_setup_entry(self.hass, config)
            runtime = config.runtime_data
            try:
                with patch.object(runtime.coordinator, "async_refresh", AsyncMock()):
                    await started[0](self.hass)
                await asyncio.wait_for(begun.wait(), 1)
                self.assertTrue(await asyncio.wait_for(runtime.set_recovery(self.key, False), 1))
                release.set()
                await runtime.name_refresh_task
                record = self.vault.record(self.key)
                self.assertEqual(record["name"], "Renamed Test HomePod")
                self.assertFalse(record["target"]["recovery"])
                self.assertNotIn("source", record["target"])
            finally:
                release.set()
                await runtime.stop()

    async def test_name_discovery_retries_generic_names_without_renaming_named_peers(self):
        config, peer = await self.prepare_mixed_entry()
        peer_key = peer["entry_id"]
        generic_name = "HomePodSensor 123456 AB12"
        await self.vault.rename_many({self.key: generic_name, peer_key: "HomePodSensor Studio"})
        registry = dr.async_get(self.hass)
        device = registry.async_get_or_create(
            config_entry_id=config.entry_id, identifiers={(DOMAIN, self.key)}, name=generic_name
        )
        registry.async_update_device(device.id, name_by_user="My Test HomePod")
        started = []
        retry_started, release_retry = asyncio.Event(), asyncio.Event()
        cancel_timer = Mock()
        clock = 0

        async def discover(_hass, *, hosts, name_accessories):
            self.assertEqual(name_accessories, {self.target["accessory_id"]})
            self.assertEqual(hosts, ["192.0.2.1"])
            retry_started.set()
            await release_retry.wait()
            return {
                self.target["accessory_id"]: {"friendly_name": "Verified Test HomePod"},
                peer["accessory_id"]: {"friendly_name": "Other Test Name"},
            }

        with (
            self.network_boundary(),
            patch.object(runtime_module, "HomeKitBackend", return_value=self.backend),
            patch.object(
                integration, "async_at_started", side_effect=lambda hass, cb: started.append(cb) or (lambda: None)
            ),
            patch.object(integration, "async_track_time_interval", create=True, return_value=cancel_timer) as timer,
            patch.object(integration, "discover_devices", AsyncMock(return_value={})) as discovery,
            patch.object(integration, "monotonic", lambda: clock),
            patch.object(integration, "refresh_names", onboarding.refresh_names),
        ):
            await integration.async_setup_entry(self.hass, config)
            runtime = config.runtime_data
            try:
                with patch.object(runtime.coordinator, "async_refresh", AsyncMock()):
                    await started[0](self.hass)
                await runtime.name_refresh_task
                self.assertEqual(self.vault.record(self.key)["name"], generic_name)
                timer.assert_called_once()
                _, tick, interval = timer.call_args.args
                self.assertEqual(interval, timedelta(minutes=5))
                now = datetime.now()

                discovery.side_effect = OSError()
                tick(now)
                await runtime.name_refresh_task
                self.assertEqual(discovery.await_count, 2)
                self.assertEqual(self.vault.record(self.key)["name"], generic_name)

                discovery.side_effect = None
                for minute in (5, 15, 35, 75, 135, 195):
                    with self.subTest(minute=minute):
                        task = runtime.name_refresh_task
                        clock = (minute - 1) * 60
                        tick(now)
                        self.assertIs(runtime.name_refresh_task, task)
                        clock = minute * 60
                        tick(now)
                        self.assertIsNot(runtime.name_refresh_task, task)
                        await runtime.name_refresh_task

                discovery.side_effect = discover
                # A named peer's hint changed even though the set of hosts did not.
                runtime.records[peer_key]["target"]["pairing"].update(AccessoryIP="192.0.2.1", AccessoryPort=12345)
                tick(now)
                await asyncio.wait_for(retry_started.wait(), 1)
                task = runtime.name_refresh_task
                self.assertFalse(runtime.engine.lock.locked())
                tick(now)
                self.assertIs(runtime.name_refresh_task, task)
                release_retry.set()
                await task
                self.assertEqual(self.vault.record(self.key)["name"], "Verified Test HomePod")
                self.assertEqual(runtime.records[self.key]["name"], "Verified Test HomePod")
                self.assertEqual(self.vault.record(peer_key)["name"], "HomePodSensor Studio")
                self.assertEqual(registry.async_get(device.id).name, "Verified Test HomePod")
                self.assertEqual(registry.async_get(device.id).name_by_user, "My Test HomePod")
                tick(now)
                self.assertIs(runtime.name_refresh_task, task)
                self.assertEqual(discovery.await_count, 9)
            finally:
                release_retry.set()
                await runtime.stop()
            cancel_timer.assert_called_once()

    async def test_relay_retry_requires_current_healthy_record_before_saving(self):
        self.record["name"] = "HomePodSensor"
        config = await self.prepare_entry()
        started = []
        match = {"address": "192.0.2.1", "port": 12345, "name": "Test Room"}
        identifier = self.target["accessory_id"].lower()
        with (
            self.network_boundary(),
            patch.object(runtime_module, "HomeKitBackend", return_value=self.backend),
            patch.object(
                integration, "async_at_started", side_effect=lambda hass, cb: started.append(cb) or (lambda: None)
            ),
            patch.object(integration, "async_track_time_interval") as timer,
            patch.object(integration, "discover_devices", AsyncMock(return_value={identifier: {"relay_match": match}})),
            patch.object(integration, "refresh_names", onboarding.refresh_names),
            patch.object(integration, "verify_relay_matches") as verify,
            patch.object(integration, "monotonic", side_effect=[0, 601, 1802]),
        ):
            await integration.async_setup_entry(self.hass, config)
            runtime = config.runtime_data
            try:
                with patch.object(runtime.coordinator, "async_refresh", AsyncMock()):
                    await started[0](self.hass)
                await runtime.name_refresh_task
                _, tick, _ = timer.call_args.args
                target = runtime.records[self.key]["target"]
                for status, checked, expected in (
                    ("unreachable", target, "HomePodSensor"),
                    ("healthy", dict(target), "HomePodSensor"),
                    ("healthy", target, "Test Room"),
                ):
                    runtime.engine.states[self.key].status = status
                    verify.return_value = {self.key: (checked, match)}
                    tick(datetime.now())
                    await runtime.name_refresh_task
                    self.assertEqual(self.key in verify.await_args.args[0], status == "healthy")
                    self.assertEqual(self.vault.record(self.key)["name"], expected)
                self.backend.restore_missing.assert_not_awaited()
            finally:
                await runtime.stop()

    async def test_startup_restores_only_inventory_already_accepted_by_its_entry(self):
        await self.assert_startup_recovers_inventory(listed=False)

    async def test_startup_restores_pins_for_already_listed_accepted_device(self):
        await self.assert_startup_recovers_inventory(listed=True)

    async def assert_startup_recovers_inventory(self, *, listed):
        config, peer = await self.prepare_mixed_entry()
        peer_key = peer["entry_id"]
        record = self.vault.record(peer_key)
        record["configured_entry_id"] = config.entry_id
        record["target"]["source"] = self.source
        record["source_pin"] = self.record["source_pin"]
        await self.vault.put(peer_key, record)
        orphan = make_owned("other-disposable-device", self.target["accessory_key"], {})
        orphan_key = orphan["entry_id"]
        await self.vault.put(orphan_key, {"target": orphan, "phase": "active", "configured_entry_id": "other-entry"})
        # Simulate the config entry still on disk when the initial pairing finished.
        keys = [self.key, peer_key] if listed else [self.key]
        self.hass.config_entries.async_update_entry(config, data={"device_keys": keys})
        with (
            self.network_boundary(),
            patch.object(runtime_module, "HomeKitBackend", return_value=self.backend),
            patch.object(integration, "async_at_started", return_value=lambda: None),
        ):
            await integration.async_setup_entry(self.hass, config)
            try:
                self.assertEqual(config.data["device_keys"], [self.key, peer_key])
                self.assertEqual(config.data["pins"][peer_key], public_targets([peer])[0])
                self.assertEqual(config.data["admin_pins"][peer_key], record["source_pin"])
                self.assertNotIn(orphan_key, config.runtime_data.records)
                self.backend.restore_missing.assert_not_awaited()
            finally:
                await config.runtime_data.stop()

    async def test_startup_rejects_mismatched_accepted_inventory_key(self):
        await self.assert_startup_rejects_mismatched_inventory(listed=False)

    async def test_startup_rejects_mismatched_accepted_pins_for_listed_device(self):
        await self.assert_startup_rejects_mismatched_inventory(listed=True)

    async def assert_startup_rejects_mismatched_inventory(self, *, listed):
        config, peer = await self.prepare_mixed_entry()
        peer_key = peer["entry_id"]
        record = self.vault.record(peer_key)
        record["configured_entry_id"] = config.entry_id
        record["target"]["entry_id"] = "wrong-disposable-key"
        await self.vault.put(peer_key, record)
        keys = [self.key, peer_key] if listed else [self.key]
        self.hass.config_entries.async_update_entry(config, data={"device_keys": keys})
        with self.network_boundary() as controller, self.assertRaises(ConfigEntryNotReady):
            await integration.async_setup_entry(self.hass, config)
        self.assertEqual(config.data["device_keys"], keys)
        controller.async_start.assert_not_awaited()

    async def test_expired_changed_missing_and_pending_preflight_samples_are_read_again(self):
        for reason in ("expired", "future", "identity_changed", "missing", "pending", "replaced", "no_preflight"):
            with self.subTest(reason=reason):
                # Keep provisioning and recovery from making unrelated reads.
                config, runtime = await self.make_runtime(recovery=False, phase="active")
                self.backend.read_ha.side_effect = None
                self.backend.read_ha.return_value = {"temperature": 21, "humidity": 45}
                target = runtime.engine.targets[0]
                try:
                    if reason != "no_preflight":
                        await runtime.preflight()
                        self.assertIn(self.key, runtime._startup_samples)
                        before = runtime.readings[self.key][0]
                    else:
                        before = runtime_module.dt_util.utcnow()
                    now = before
                    if reason == "expired":
                        now += timedelta(seconds=runtime_module.STARTUP_SAMPLE_MAX_AGE)
                    elif reason == "future":
                        now -= timedelta(seconds=1)
                    elif reason == "identity_changed":
                        target["pairing"]["AccessoryPort"] = 23456
                    elif reason == "missing":
                        runtime.readings.clear()
                    elif reason == "pending":
                        runtime.engine.states[self.key].publication_pending = True
                    elif reason == "replaced":
                        now += timedelta(seconds=1)
                        runtime.readings[self.key] = (now, {"temperature": 22, "humidity": 46})
                    self.backend.read_ha.reset_mock()
                    self.backend.read_ha.return_value = {"temperature": 23, "humidity": 47}
                    with (
                        patch.object(runtime_module.dt_util, "utcnow", return_value=now),
                        patch.object(runtime.engine, "verify_publication", AsyncMock()),
                    ):
                        await runtime.startup_refresh()
                    self.assertTrue(runtime.coordinator.last_update_success)
                    self.backend.read_ha.assert_awaited_once_with(target)
                    self.assertEqual(runtime.readings.get(self.key), (now, {"temperature": 23, "humidity": 47}))
                    expected_status = "publication_pending" if reason == "pending" else "healthy"
                    self.assertEqual(runtime.engine.states[self.key].status, expected_status)
                    self.assertEqual(runtime._startup_samples, {})
                    self.assertFalse(runtime._use_startup_samples)
                    self.backend.restore_missing.assert_not_awaited()
                finally:
                    await runtime.stop()
                    ir.async_get(self.hass).async_clear_config_entry(config.entry_id)
                    del self.hass.config_entries._entries[config.entry_id]
                    await self.vault.remove(self.key)

    async def test_preflight_failure_is_not_reused_or_counted_twice_as_authentication_evidence(self):
        config, runtime = await self.make_runtime()
        try:
            runtime.records[self.key]["phase"] = "active"
            self.backend.read_ha.reset_mock()
            self.backend.read_ha.side_effect = AuthenticationFailure()
            await runtime.preflight()
            self.assertEqual(runtime.engine.states[self.key].auth_failures, 0)
            await runtime.startup_refresh()
            self.assertEqual(self.backend.read_ha.await_count, 2)
            self.assertEqual(runtime.engine.states[self.key].auth_failures, 1)
            self.backend.restore_missing.assert_not_awaited()
        finally:
            await runtime.stop()

    async def test_late_sensor_registration_clears_pending_on_fresh_poll(self):
        config, runtime = await self.make_runtime(phase="active")
        platform = fixtures.sensor_platform(self.hass, config)
        self.backend.read_ha.side_effect = None
        self.backend.read_ha.return_value = {"temperature": 21, "humidity": 45}
        try:
            for index in range(4):
                target = make_owned(f"synthetic-peer-{index}", self.target["accessory_key"], {})
                target.update(source=self.source, recovery=True)
                key = target["entry_id"]
                runtime.records[key] = {**self.record, "target": target}
                await self.vault.put(key, runtime.records[key])
            runtime.sync_targets()
            await runtime.coordinator.async_refresh()
            self.assertEqual(len(runtime.engine.states), 5)
            self.assertTrue(all(state.status == "publication_pending" for state in runtime.engine.states.values()))
            await self.add_sensors(config, platform)
            self.backend.read_ha.reset_mock()
            await runtime.coordinator.async_refresh()
            for target in runtime.targets:
                key = target["entry_id"]
                await runtime.verify_publication(target)
                self.assertEqual(runtime.coordinator.data[key]["status"], "healthy")
                self.assertFalse(self.vault.data["states"][key]["publication_pending"])
            self.assertEqual(self.backend.read_ha.await_count, 5)
            self.backend.restore_missing.assert_not_awaited()
        finally:
            await platform.async_reset()
            await runtime.stop()

    async def test_missing_entity_reports_do_not_turn_preflight_into_healthy_publication(self):
        config, runtime = await self.make_runtime()
        try:
            self.backend.read_ha.reset_mock()
            self.backend.read_ha.side_effect = None
            self.backend.read_ha.return_value = {"temperature": 21, "humidity": 45}
            await runtime.preflight()
            await runtime.startup_refresh()
            self.assertEqual(runtime.engine.states[self.key].status, "publication_pending")
            self.assertGreater(self.backend.read_ha.await_count, 1)
            self.backend.restore_missing.assert_not_awaited()
        finally:
            await runtime.stop()

    async def test_cancelled_initial_refresh_discards_preflight_reuse(self):
        config, runtime = await self.make_runtime()
        try:
            self.backend.read_ha.side_effect = None
            self.backend.read_ha.return_value = {"temperature": 21, "humidity": 45}
            await runtime.preflight()
            with (
                patch.object(runtime.coordinator, "async_refresh", AsyncMock(side_effect=asyncio.CancelledError)),
                self.assertRaises(asyncio.CancelledError),
            ):
                await runtime.startup_refresh()
            self.assertEqual(runtime._startup_samples, {})
            self.assertFalse(runtime._use_startup_samples)
        finally:
            await runtime.stop()

    async def test_clock_correction_cannot_extend_preflight_sample_lifetime(self):
        config, runtime = await self.make_runtime()
        runtime.records[self.key]["phase"] = "active"
        self.backend.read_ha.reset_mock()
        self.backend.read_ha.side_effect = None
        self.backend.read_ha.return_value = {"temperature": 21, "humidity": 45}
        wall_clock = runtime_module.dt_util.utcnow()
        loop_clock = self.hass.loop.time
        elapsed = [0]
        try:
            with (
                patch.object(runtime_module.dt_util, "utcnow", return_value=wall_clock),
                patch.object(self.hass.loop, "time", side_effect=lambda: loop_clock() + elapsed[0]),
                patch.object(runtime.engine, "verify_publication", AsyncMock()),
            ):
                await runtime.preflight()
                elapsed[0] = runtime_module.STARTUP_SAMPLE_MAX_AGE + 1
                await runtime.startup_refresh()
                self.assertEqual(self.backend.read_ha.await_count, 2)
        finally:
            await runtime.stop()
