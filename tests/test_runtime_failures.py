"""Lifecycle failure isolation, service availability and actual runtime boundaries."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiohomekit.exceptions import UnpairedError
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components import homepod_sensor_link as integration
from custom_components.homepod_sensor_link import coordinator as runtime_module
from custom_components.homepod_sensor_link.backend import (
    RecoveryIdentityRejected,
    SensorIdentityMismatch,
    ListPairingsPermissionDenied,
)
from custom_components.homepod_sensor_link.engine import (
    COOLDOWN,
    GRACE,
    AuthenticationFailure,
    DeviceState,
    IncompleteSample,
    SafetyFailure,
)
from custom_components.homepod_sensor_link.audit import AuditResult
from custom_components.homepod_sensor_link.accessory import SensorInventoryChanged
from custom_components.homepod_sensor_link.credentials import DOMAIN, public_targets
from custom_components.homepod_sensor_link.vault import Vault
import test_onboarding_v2 as fixtures
from test_boundary_failures import native_config


class RuntimeFailureTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.OnboardingTests.asyncSetUp
    asyncTearDown = fixtures.OnboardingTests.asyncTearDown
    make_runtime = fixtures.OnboardingTests.make_runtime

    @contextmanager
    def network_boundary(self, controller=None):
        controller = controller or SimpleNamespace(async_start=AsyncMock(), async_stop=AsyncMock())
        with (
            patch.object(integration.zeroconf, "async_get_async_instance", AsyncMock()),
            patch.object(integration, "IpController", return_value=controller),
            patch.object(integration, "async_at_started", return_value=lambda: None),
            patch.object(self.hass.config_entries, "async_forward_entry_setups", AsyncMock()),
        ):
            yield controller

    async def test_services_exist_without_loaded_entry_and_use_current_runtime_after_reload(self):
        await integration.async_setup(self.hass, {})
        for name in ("check_now", "check_recovery_access"):
            with self.assertRaises(ServiceValidationError):
                await self.hass.services.async_call(DOMAIN, name, {}, blocking=True, return_response=True)
        config, runtime = await self.make_runtime()
        self.hass.data[integration.OWNER] = config.entry_id
        try:
            with (
                patch.object(runtime.coordinator, "async_refresh", AsyncMock()) as refresh,
                patch.object(runtime.audit, "check", AsyncMock()) as audit,
            ):
                for name in ("check_now", "check_recovery_access"):
                    response = await self.hass.services.async_call(
                        DOMAIN, name, {}, blocking=True, return_response=True
                    )
                    self.assertIn("devices", response)
                refresh.assert_awaited_once()
                audit.assert_awaited_once_with(force=True)
            runtime.stopped = True
            with self.assertRaises(ServiceValidationError):
                await self.hass.services.async_call(DOMAIN, "check_now", {}, blocking=True)
        finally:
            await runtime.stop()

    async def test_setup_rejects_version_inventory_and_public_admin_pin_changes(self):
        with self.assertRaises(ConfigEntryNotReady):
            await integration.async_setup_entry(self.hass, native_config({}))
        await self.vault.put(self.key, self.record)
        invalid = [
            {"device_keys": [self.key, self.key]},
            {"device_keys": ["missing"]},
            {"device_keys": [self.key], "pins": {self.key: {"changed": True}}},
            {"device_keys": [self.key], "admin_pins": {self.key: {"changed": True}}},
        ]
        for data in invalid:
            with self.subTest(keys=list(data)), self.assertRaises(ConfigEntryNotReady):
                await integration.async_setup_entry(self.hass, fixtures.entry(data))
            self.assertNotIn(integration.OWNER, self.hass.data)
        duplicate = deepcopy(self.record)
        duplicate["target"]["entry_id"] = "second"
        await self.vault.put("second", duplicate)
        with self.assertRaises(ConfigEntryNotReady):
            await integration.async_setup_entry(self.hass, fixtures.entry({"device_keys": [self.key, "second"]}))

    async def test_setup_failures_drain_controller_preserve_primary_cancel_and_keep_busy_owner(self):
        await self.vault.put(self.key, self.record)
        config = fixtures.entry({"device_keys": [self.key]})
        for primary, cleanup in ((OSError(), None), (asyncio.CancelledError(), OSError())):
            controller = SimpleNamespace(
                async_start=AsyncMock(side_effect=primary), async_stop=AsyncMock(side_effect=cleanup)
            )
            with (
                self.network_boundary(controller),
                self.assertRaises(
                    type(primary) if isinstance(primary, asyncio.CancelledError) else ConfigEntryNotReady
                ),
            ):
                await integration.async_setup_entry(self.hass, config)
            controller.async_stop.assert_awaited_once()
            self.assertNotIn(integration.OWNER, self.hass.data)
        fake = SimpleNamespace(
            initialize=AsyncMock(side_effect=OSError()),
            stop=AsyncMock(side_effect=OSError()),
            stop_preflight=AsyncMock(),
            discard_startup_readings=lambda: None,
            closed=False,
        )
        with (
            self.network_boundary(),
            patch.object(integration, "Runtime", return_value=fake),
            self.assertRaises(ConfigEntryNotReady),
        ):
            await integration.async_setup_entry(self.hass, config)
        self.assertEqual(self.hass.data[integration.OWNER], config.entry_id)
        self.assertFalse(hasattr(config, "runtime_data"))
        fake.closed = True
        fake.stop.side_effect = None
        with (
            self.network_boundary(),
            patch.object(integration, "Runtime", return_value=fake),
            self.assertRaises(ConfigEntryNotReady),
        ):
            await integration.async_setup_entry(self.hass, config)
        self.assertEqual(fake.initialize.await_count, 2)
        self.assertEqual(fake.stop.await_count, 3)
        self.assertNotIn(integration.OWNER, self.hass.data)

    async def test_start_stop_hooks_and_failed_unload_keep_services_and_owner_consistent(self):
        await integration.async_setup(self.hass, {})
        await self.vault.put(self.key, self.record)
        config = fixtures.entry({"device_keys": [self.key]})
        self.hass.config_entries._entries[config.entry_id] = config
        started = []
        with (
            self.network_boundary(),
            patch.object(runtime_module, "HomeKitBackend", return_value=self.backend),
            patch.object(
                integration,
                "async_at_started",
                side_effect=lambda hass, callback: started.append(callback) or (lambda: None),
            ),
        ):
            await integration.async_setup_entry(self.hass, config)
            runtime = config.runtime_data
            with patch.object(runtime.coordinator, "async_refresh", AsyncMock()) as refresh:
                await started[0](self.hass)
                refresh.assert_awaited_once()
            with patch.object(self.hass.config_entries, "async_unload_platforms", AsyncMock(return_value=False)):
                self.assertFalse(await integration.async_unload_entry(self.hass, config))
                self.assertFalse(runtime.stopped)
            await self.hass.async_stop(force=True)
            self.assertTrue(runtime.closed)
            # A startup callback already queued before unload cannot restart
            # the watchdog or polling after the runtime has been stopped.
            with (
                patch.object(runtime.watchdog, "start") as start_watchdog,
                patch.object(runtime.coordinator, "async_refresh", AsyncMock()) as refresh,
            ):
                await started[0](self.hass)
                start_watchdog.assert_not_called()
                refresh.assert_not_awaited()
            with patch.object(self.hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)):
                with patch.object(runtime, "stop", AsyncMock(side_effect=OSError())), self.assertRaises(OSError):
                    await integration.async_unload_entry(self.hass, config)
                self.assertEqual(self.hass.data[integration.OWNER], config.entry_id)
                await integration.async_unload_entry(self.hass, config)
            self.assertNotIn(integration.OWNER, self.hass.data)

    async def test_unloaded_device_removal_cleans_only_pinned_inventory_and_rejects_busy_owner(self):
        await self.vault.put(self.key, self.record)
        config = fixtures.entry(
            {
                "device_keys": [self.key],
                "pins": {self.key: public_targets([self.target])[0]},
                "admin_pins": {self.key: self.record["source_pin"]},
            }
        )
        self.hass.config_entries._entries[config.entry_id] = config
        invalid = SimpleNamespace(identifiers={})
        self.assertFalse(await integration.async_remove_config_entry_device(self.hass, config, invalid))
        device = SimpleNamespace(identifiers={(DOMAIN, self.key)})
        self.hass.data[integration.OWNER] = "other"
        self.assertFalse(await integration.async_remove_config_entry_device(self.hass, config, device))
        self.hass.data.pop(integration.OWNER)
        self.assertTrue(await integration.async_remove_config_entry_device(self.hass, config, device))
        self.assertEqual(config.data, {"device_keys": [], "pins": {}, "admin_pins": {}})
        self.assertEqual(self.vault.records(), {})
        await integration.async_remove_entry(self.hass, config)

    async def test_runtime_policy_state_and_private_storage_fail_closed(self):
        with self.assertRaises(SafetyFailure):
            Vault(self.hass).records()
        config, runtime = await self.make_runtime()
        try:
            for field, value in (("recovery", "enabled"), ("cancelled", "false")):
                record = deepcopy(self.record)
                if field == "recovery":
                    record["target"][field] = value
                else:
                    record[field] = value
                await self.vault.put(self.key, record)
                with self.assertRaises(SafetyFailure):
                    await runtime.initialize()
            record = deepcopy(self.record)
            record["phase"] = "needs_credentials"
            await self.vault.put(self.key, record)
            await runtime.initialize()
            self.assertEqual(runtime.engine.targets, [])
            record["phase"] = "verified"
            record["target"].pop("source")
            await self.vault.put(self.key, record)
            await runtime.initialize()
            self.assertEqual(runtime.records[self.key]["phase"], "blocked")
            with (
                patch.object(runtime.store, "async_load", AsyncMock(return_value=[])),
                self.assertRaises(SafetyFailure),
            ):
                await runtime.initialize()
        finally:
            await runtime.stop()

    async def test_pending_resume_policy_removal_and_native_freshness_paths(self):
        config, runtime = await self.make_runtime()
        try:
            runtime.records[self.key]["phase"] = "prepared"
            returned = deepcopy(runtime.records[self.key])
            with (
                patch.object(
                    runtime.provisioner,
                    "inspect",
                    AsyncMock(return_value=(returned, {"temperature": 20, "humidity": 40})),
                ),
                patch.object(runtime, "finish_publication", AsyncMock()) as finish,
            ):
                await runtime.resume_device(self.key)
                self.assertIn(self.key, runtime.readings)
                finish.assert_awaited_once()
            runtime.records[self.key]["target"].pop("source")
            self.assertFalse(await runtime.set_recovery(self.key, True))
            runtime.records[self.key]["target"]["source"] = self.source
            await self.vault.put(self.key, runtime.records[self.key])
            self.assertTrue(await runtime.set_recovery(self.key, True))
            runtime.records[self.key]["phase"] = "active"
            await self.vault.put(self.key, runtime.records[self.key])
            self.assertTrue(await runtime.set_recovery(self.key, False))
            self.assertNotIn("source", runtime.records[self.key]["target"])
            await runtime.remove_device("not-managed")
            runtime.entities[self.key] = {"temperature": "sensor.disposable_t", "humidity": "sensor.disposable_h"}
            runtime.readings[self.key] = (dt_util.utcnow(), {"temperature": 20, "humidity": 40})
            with self.assertRaises(OSError):
                await runtime.verify_publication(self.target)
            with (
                patch.object(runtime, "read_target", AsyncMock()),
                patch.object(runtime, "verify_publication", AsyncMock()) as verify,
            ):
                await runtime.refresh_publication(self.target)
                verify.assert_awaited_once()
            runtime.stopped = True
            await runtime.update()
        finally:
            await runtime.stop()

    async def test_failed_automatic_repair_alerts_and_successful_retry_clears_it_silently(self):
        _, runtime = await self.make_runtime(phase="active")
        engine = runtime.engine
        failure_id = "access_" + self.key
        updates = []

        @callback
        def record_update(update_type, notifications):
            updates.extend((update_type, notification_id) for notification_id in notifications)

        unsubscribe = persistent_notification.async_register_callback(self.hass, record_update)
        try:
            self.backend.restore_missing.side_effect = [OSError(), True]
            with (
                patch.object(engine, "clock") as clock,
                patch.object(engine, "refresh_publication", AsyncMock()),
                patch.object(engine, "verify_publication", AsyncMock()),
            ):
                for elapsed in (0, GRACE / 2, GRACE):
                    clock.return_value = engine.started + elapsed
                    await engine.check_all()
                await self.hass.async_block_till_done()
                self.assertEqual(engine.states[self.key].status, "repair_failed")
                self.assertEqual(updates, [])
                self.assertEqual(
                    ir.async_get(self.hass).async_get_issue(DOMAIN, failure_id).translation_key, "repair_failed"
                )

                self.backend.read_ha.side_effect = [AuthenticationFailure(), {"temperature": 20, "humidity": 40}]
                clock.return_value += COOLDOWN
                await engine.check_all()
                await self.hass.async_block_till_done()
                self.assertEqual(engine.states[self.key].status, "healthy")
                self.assertEqual(engine.states[self.key].repairs, 1)
                self.assertEqual(updates, [])
                self.assertIsNone(ir.async_get(self.hass).async_get_issue(DOMAIN, failure_id))
        finally:
            unsubscribe()
            await runtime.stop()

    async def test_access_repairs_use_friendly_names_and_no_notification(self):
        _, runtime = await self.make_runtime()
        self.addAsyncCleanup(runtime.stop)
        state = DeviceState(status="blocked", blocked=True, reason="identity_validation_failed")
        registry = ir.async_get(self.hass)
        with (
            patch.object(persistent_notification, "async_create") as create,
            patch.object(runtime_module, "create_issue", wraps=runtime_module.create_issue) as repair,
        ):
            await runtime.notify(self.target, state, False)
            await runtime.notify(self.target, state, False)
            repair.assert_called_once()
            issue = registry.async_get_issue(DOMAIN, "access_" + self.key)
            self.assertEqual(issue.translation_placeholders, {"name": "Disposable HomePod"})
            state.status = "healthy"
            await runtime.notify(self.target, state, True)
            self.assertIsNone(registry.async_get_issue(DOMAIN, "access_" + self.key))
            state.recovery_status = "unreachable"
            await runtime.notify_access(self.target, AuditResult.UNREACHABLE)
            await runtime.notify_access(self.target, AuditResult.UNREACHABLE)
            self.assertIsNone(registry.async_get_issue(DOMAIN, "administrator_" + self.key))
            create.assert_not_called()

    async def test_outages_have_independent_grace_and_share_one_warning(self):
        config, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        config._async_set_state(self.hass, ConfigEntryState.LOADED, None)
        registry = ir.async_get(self.hass)

        def warning():
            return registry.async_get_issue(DOMAIN, "connection_lost")

        peer = {"entry_id": "peer"}
        runtime.records["peer"] = {"name": "Second HomePod"}
        state = runtime.engine.states[self.key]
        state.status = "unreachable"
        with patch.object(self.hass.loop, "call_later") as schedule:
            probe_context = ContextVar("probe_context")
            with probe_context.set("synthetic probe"):
                runtime._check_completed(self.key)
            await runtime.notify(self.target, state, False)
            schedule.assert_called_once()
            self.assertNotIn(probe_context, schedule.call_args.kwargs["context"])
            first = schedule.call_args.args
            self.assertEqual(first[0], 900)
            await runtime.notify(peer, state, False)
            second = schedule.call_args.args
        self.assertIsNone(warning())
        first[1](*first[2:])
        self.assertEqual(warning().severity, ir.IssueSeverity.WARNING)
        self.assertEqual(warning().translation_key, "connection_lost")
        self.assertEqual(warning().translation_placeholders["names"], "Disposable HomePod")
        second[1](*second[2:])
        self.assertEqual(warning().translation_key, "connections_lost")
        self.assertEqual(
            warning().translation_placeholders, {"names": "Disposable HomePod, Second HomePod", "count": "2"}
        )
        await runtime.notify(peer, DeviceState(status="healthy"), True)
        self.assertEqual(warning().translation_placeholders["names"], "Disposable HomePod")
        state.status = "authentication_failed"
        runtime._check_completed(self.key)
        self.assertIsNone(warning())
        issue = registry.async_get_issue(DOMAIN, "access_" + self.key)
        self.assertEqual(issue.translation_key, "authentication_failed")
        self.assertEqual(issue.severity, ir.IssueSeverity.ERROR)
        self.backend.restore_missing.assert_not_awaited()

    async def test_transient_outage_and_shutdown_cancel_pending_warnings(self):
        _, runtime = await self.make_runtime(phase="active")
        self.backend.read_ha.side_effect = OSError()
        runtime.engine.states[self.key].last_verified = runtime.engine.clock()
        await runtime.engine.check_all()
        timer = runtime.connections.pending[self.key]
        await runtime.notify(self.target, DeviceState(status="healthy"), True)
        self.assertTrue(timer.cancelled())
        await runtime.engine.check_all()
        timer = runtime.connections.pending[self.key]
        await runtime.stop()
        self.assertTrue(timer.cancelled())
        self.assertIsNone(ir.async_get(self.hass).async_get_issue(DOMAIN, "connection_lost"))

    async def expire_outage(self, runtime):
        with patch.object(self.hass.loop, "call_later") as schedule:
            await runtime.notify(self.target, DeviceState(status="unreachable"), False)
        delay, callback, *args = schedule.call_args.args
        self.assertEqual(delay, 900)
        callback(*args)

    async def test_offline_warning_survives_unload_and_clears_on_pause(self):
        config, runtime = await self.make_runtime(phase="active")
        config._async_set_state(self.hass, ConfigEntryState.LOADED, None)
        registry = ir.async_get(self.hass)
        devices = dr.async_get(self.hass)
        device = devices.async_get_or_create(
            config_entry_id=config.entry_id, identifiers={(DOMAIN, self.key)}, name="Test"
        )
        devices.async_update_device(device.id, name_by_user="Example Speaker")
        await self.expire_outage(runtime)
        await runtime.stop()
        issue = registry.async_get_issue(DOMAIN, "connection_lost")
        self.assertEqual(issue.translation_placeholders["names"], "Example Speaker")
        replacement = runtime_module.Runtime(
            self.hass, config, [self.target], SimpleNamespace(async_stop=AsyncMock()), None, self.vault
        )
        replacement.backend = self.backend
        await replacement.initialize()
        self.addAsyncCleanup(replacement.stop)
        await replacement.cancel_device(self.key)
        self.assertIsNone(registry.async_get_issue(DOMAIN, "connection_lost"))

    async def test_unloaded_entry_ignores_expired_grace(self):
        _, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        await self.expire_outage(runtime)
        self.assertFalse(runtime.connections.pending)
        self.assertIsNone(ir.async_get(self.hass).async_get_issue(DOMAIN, "connection_lost"))

    async def test_failure_while_stop_drains_engine_cannot_rearm_alerts(self):
        _, runtime = await self.make_runtime(phase="active")
        entered = asyncio.Event()
        release = asyncio.Event()

        async def read(_target):
            entered.set()
            await release.wait()
            raise OSError()

        self.backend.read_ha.side_effect = read
        check = asyncio.create_task(runtime.engine.check_all())
        await asyncio.wait_for(entered.wait(), 2)
        stop = asyncio.create_task(runtime.stop())
        await asyncio.sleep(0)
        self.assertTrue(runtime.stopped)
        release.set()
        await asyncio.gather(stop, check)
        self.assertFalse(runtime.connections.pending)

    async def test_pending_incomplete_sample_ends_outage_without_accepting_measurements(self):
        _, runtime = await self.make_runtime(phase="accepted")
        self.addAsyncCleanup(runtime.stop)
        self.backend.read_ha.side_effect = OSError()
        await runtime.update()
        timer = runtime.connections.pending[self.key]
        self.backend.read_ha.side_effect = IncompleteSample()
        await runtime.update()
        self.assertTrue(timer.cancelled())
        self.assertEqual(runtime.records[self.key]["phase"], "accepted")
        self.assertEqual(runtime.records[self.key]["error"], "onboarding_incomplete")
        self.assertNotIn(self.key, runtime.readings)
        self.backend.restore_missing.assert_not_awaited()

    async def test_pending_identity_block_replaces_connection_timer(self):
        _, runtime = await self.make_runtime(phase="accepted")
        self.addAsyncCleanup(runtime.stop)
        self.backend.read_ha.side_effect = OSError()
        await runtime.update()
        timer = runtime.connections.pending[self.key]
        self.backend.read_ha.side_effect = SafetyFailure()
        await runtime.update()
        self.assertTrue(timer.cancelled())
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, "access_" + self.key)
        self.assertEqual(issue.translation_key, "sensor_access")
        self.assertEqual(issue.severity, ir.IssueSeverity.ERROR)
        self.backend.restore_missing.assert_not_awaited()

    async def test_rejected_automatic_recovery_prompts_reauth_and_keeps_safety_block(self):
        config, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        engine = runtime.engine
        state = engine.states[self.key]
        state.recovery_status = "verified"
        state.recovery_last_checked = engine.started
        self.backend.restore_missing.side_effect = RecoveryIdentityRejected()
        with patch.object(engine, "clock") as clock, patch.object(ConfigEntry, "async_start_reauth") as start:
            for elapsed in (0, GRACE / 2, GRACE, GRACE * 2):
                clock.return_value = engine.started + elapsed
                await engine.check_all()
            start.assert_called_once_with(self.hass)
        self.assertTrue(state.blocked)
        self.assertEqual(state.recovery_status, "rejected")
        self.backend.restore_missing.assert_awaited_once()
        registry = ir.async_get(self.hass)
        self.assertEqual(
            registry.async_get_issue(DOMAIN, "administrator_" + self.key).translation_key, "administrator_access"
        )
        self.assertEqual(registry.async_get_issue(DOMAIN, "access_" + self.key).translation_key, "pairing_blocked")
        await runtime.audit.accept_verified([(self.target, state.recovery_last_checked + 1)])
        self.assertIsNone(registry.async_get_issue(DOMAIN, "administrator_" + self.key))
        self.assertTrue(state.blocked)

        # An offline audit cannot turn the old safety block into a fresh rejection.
        self.backend.inspect_recovery.side_effect = OSError()
        await runtime.audit.check(force=True)
        self.assertEqual(state.recovery_status, "unreachable")
        await runtime.stop()
        replacement = runtime_module.Runtime(
            self.hass, config, [self.target], SimpleNamespace(async_stop=AsyncMock()), None, self.vault
        )
        self.addAsyncCleanup(replacement.stop)
        with patch.object(ConfigEntry, "async_start_reauth") as start:
            await replacement.initialize()
            start.assert_not_called()
        self.assertIsNone(registry.async_get_issue(DOMAIN, "administrator_" + self.key))
        self.assertTrue(replacement.is_blocked(self.key))

    async def test_admin_audit_sensor_identity_mismatch_does_not_request_reauth(self):
        _, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        self.backend.inspect_recovery.side_effect = SensorIdentityMismatch()
        with patch.object(ConfigEntry, "async_start_reauth") as start:
            await runtime.audit.check(force=True)
            start.assert_not_called()
        registry = ir.async_get(self.hass)
        self.assertEqual(registry.async_get_issue(DOMAIN, "administrator_" + self.key).translation_key, "sensor_access")
        self.backend.inspect_recovery.side_effect = None
        self.backend.inspect_recovery.return_value = {}
        await runtime.audit.check(force=True)
        self.assertIsNone(registry.async_get_issue(DOMAIN, "administrator_" + self.key))

    async def test_pending_resume_rejected_administrator_still_blocks_pairing(self):
        _, runtime = await self.make_runtime(phase="accepted")
        self.addAsyncCleanup(runtime.stop)
        self.backend.pairing_present.side_effect = RecoveryIdentityRejected()
        with patch.object(ConfigEntry, "async_start_reauth") as start:
            await runtime.resume_device(self.key)
            start.assert_called_once_with(self.hass)
        self.assertTrue(runtime.is_blocked(self.key))
        self.backend.restore_missing.assert_not_awaited()

    async def test_blocked_resume_restores_reauth_only_until_verified(self):
        config, runtime = await self.make_runtime(phase="accepted")
        self.backend.pairing_present.side_effect = RecoveryIdentityRejected()
        with patch.object(ConfigEntry, "async_start_reauth"):
            await runtime.resume_device(self.key)
        await runtime.stop()
        registry = ir.async_get(self.hass)
        issue_id = "administrator_" + self.key
        ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        for rejected in (True, False):
            runtime = runtime_module.Runtime(
                self.hass, config, [self.target], SimpleNamespace(async_stop=AsyncMock()), None, self.vault
            )
            runtime.backend = self.backend
            with patch.object(ConfigEntry, "async_start_reauth") as start:
                await runtime.initialize()
                self.assertEqual(start.call_count, int(rejected))
            self.assertTrue(runtime.is_blocked(self.key))
            self.assertEqual(registry.async_get_issue(DOMAIN, issue_id) is not None, rejected)
            if rejected:
                state = runtime.engine.states[self.key]
                await runtime.audit.accept_verified([(self.target, state.recovery_last_checked + 1)])
            await runtime.stop()

    async def test_paused_device_does_not_restart_reauth(self):
        config, runtime = await self.make_runtime(phase="accepted")
        self.backend.pairing_present.side_effect = RecoveryIdentityRejected()
        with patch.object(ConfigEntry, "async_start_reauth") as start:
            await runtime.resume_device(self.key)
            await runtime.cancel_device(self.key)
            await runtime.stop()
            replacement = runtime_module.Runtime(
                self.hass, config, [self.target], SimpleNamespace(async_stop=AsyncMock()), None, self.vault
            )
            self.addAsyncCleanup(replacement.stop)
            await replacement.initialize()
            start.assert_called_once_with(self.hass)
        self.assertIsNone(ir.async_get(self.hass).async_get_issue(DOMAIN, "administrator_" + self.key))

    async def test_cancelled_preservation_keeps_rejection_before_shutdown(self):
        _, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        runtime.engine.states[self.key].recovery_status = "verified"

        async def cancelled_read(target):
            runtime_module.session_rejected.get()(RecoveryIdentityRejected())
            raise asyncio.CancelledError

        self.backend.read_ha.side_effect = cancelled_read
        with patch.object(ConfigEntry, "async_start_reauth") as start:
            with self.assertRaises(asyncio.CancelledError):
                await runtime.preflight()
            start.assert_called_once_with(self.hass)
        self.assertIsNotNone(ir.async_get(self.hass).async_get_issue(DOMAIN, "administrator_" + self.key))
        saved = (await self.vault.load_states())[self.key]
        self.assertEqual(saved["reason"], "recovery_identity_rejected")
        self.assertEqual(saved["recovery_status"], "rejected")

    async def test_rejected_administrator_during_preflight_blocks_and_starts_reauth(self):
        config, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        self.backend.read_ha.side_effect = RecoveryIdentityRejected()
        with patch.object(ConfigEntry, "async_start_reauth") as start:
            await runtime.preflight()
            start.assert_called_once_with(self.hass)
        self.assertTrue(runtime.is_blocked(self.key))
        self.assertEqual(runtime.engine.states[self.key].reason, "recovery_identity_rejected")
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, "access_" + self.key)
        self.assertEqual(issue.translation_key, "pairing_blocked")
        self.backend.restore_missing.assert_not_awaited()

        await runtime.stop()
        registry = ir.async_get(self.hass)
        ir.async_delete_issue(self.hass, DOMAIN, "administrator_" + self.key)
        replacement = runtime_module.Runtime(
            self.hass, config, [self.target], SimpleNamespace(async_stop=AsyncMock()), None, self.vault
        )
        self.addAsyncCleanup(replacement.stop)
        with patch.object(ConfigEntry, "async_start_reauth") as start:
            await replacement.initialize()
            start.assert_called_once_with(self.hass)
        self.assertIsNotNone(registry.async_get_issue(DOMAIN, "administrator_" + self.key))
        self.assertTrue(replacement.is_blocked(self.key))

    async def test_malformed_pairing_list_does_not_request_new_credentials(self):
        _, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        self.backend.inspect_recovery.side_effect = SafetyFailure("invalid_pairing_list")
        with patch.object(ConfigEntry, "async_start_reauth") as start:
            await runtime.audit.check(force=True)
            start.assert_not_called()
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, "administrator_" + self.key)
        self.assertEqual(issue.translation_key, "pairing_blocked")

    async def test_permission_denial_is_attributed_only_to_administrator_operations(self):
        _, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        self.target["expected_pairings"] = [{}]
        self.backend.read_ha.side_effect = UnpairedError("synthetic sensor failure")
        self.backend.restore_missing.side_effect = ListPairingsPermissionDenied("synthetic denial")
        with patch.object(ConfigEntry, "async_start_reauth") as start:
            with self.assertRaises(UnpairedError):
                await runtime.read_target(self.target)
            start.assert_not_called()
            with self.assertRaises(ListPairingsPermissionDenied):
                await runtime.engine.backend.restore_missing(self.target)
            start.assert_called_once_with(self.hass)
        await runtime.notify(self.target, DeviceState(status="unreachable", reason="event_stream_unavailable"), False)
        self.assertIn(self.key, runtime.connections.pending)

    async def test_unknown_audit_exception_is_sanitised(self):
        class PrivateFailure(Exception):
            pass

        _, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        self.backend.inspect_recovery.side_effect = PrivateFailure("private message")
        result = await runtime.audit.check(force=True)
        self.assertEqual(result[0]["error_type"], "Exception")
        self.assertEqual(runtime.public_snapshot()[0]["recovery_error"], "Exception")
        self.assertEqual((await self.vault.load_states())[self.key]["recovery_error"], "Exception")

    async def test_verified_login_clears_authentication_error_when_publication_is_unavailable(self):
        _, runtime = await self.make_runtime(recovery=False, phase="active")
        self.addAsyncCleanup(runtime.stop)
        registry = ir.async_get(self.hass)
        await runtime.engine.check_all()
        self.assertEqual(
            registry.async_get_issue(DOMAIN, "access_" + self.key).translation_key, "authentication_failed"
        )
        self.backend.read_ha.side_effect = None
        self.backend.read_ha.return_value = {"temperature": 23, "humidity": 50}
        await runtime.engine.check_all()
        self.assertEqual(runtime.engine.states[self.key].status, "publication_unavailable")
        self.assertIsNone(registry.async_get_issue(DOMAIN, "access_" + self.key))

    async def test_same_identity_failure_from_both_checks_has_one_repair(self):
        _, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        registry = ir.async_get(self.hass)
        self.backend.read_ha.side_effect = SensorIdentityMismatch()
        self.backend.inspect_recovery.side_effect = SensorIdentityMismatch()
        with patch.object(ConfigEntry, "async_start_reauth") as start:
            await runtime.audit.check(force=True)
            await runtime.engine.check_all()
            self.assertIsNone(registry.async_get_issue(DOMAIN, "administrator_" + self.key))
            self.backend.inspect_recovery.side_effect = OSError()
            await runtime.audit.check(force=True)
            self.backend.inspect_recovery.side_effect = SensorIdentityMismatch()
            await runtime.audit.check(force=True)
            self.assertIsNone(registry.async_get_issue(DOMAIN, "administrator_" + self.key))
            self.assertEqual(registry.async_get_issue(DOMAIN, "access_" + self.key).translation_key, "sensor_access")
            start.assert_not_called()

    async def test_inventory_change_is_not_an_identity_failure(self):
        _, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        self.backend.read_ha.side_effect = SensorInventoryChanged()
        await runtime.engine.check_all()
        self.assertTrue(runtime.is_blocked(self.key))
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, "access_" + self.key)
        self.assertEqual(issue.translation_key, "inventory_changed")

    async def test_permission_denial_during_preservation_does_not_start_outage(self):
        _, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        await runtime.preflight()
        registry = ir.async_get(self.hass)
        self.assertIsNotNone(registry.async_get_issue(DOMAIN, "access_" + self.key))
        state = runtime.engine.states[self.key]
        state.auth_failures, state.auth_since = 2, runtime.engine.started - GRACE
        runtime.records[self.key]["target"]["expected_pairings"] = [{}]
        self.backend.read_ha.side_effect = ListPairingsPermissionDenied("synthetic denial")
        with patch.object(ConfigEntry, "async_start_reauth") as start:
            await runtime.preflight()
            self.assertEqual((state.auth_failures, state.auth_since), (0, None))
            self.assertEqual(state.status, "publication_unavailable")
            self.assertIsNone(registry.async_get_issue(DOMAIN, "access_" + self.key))
            self.assertIsNotNone(registry.async_get_issue(DOMAIN, "administrator_" + self.key))
            self.assertIn("expected_pairings", runtime.records[self.key]["target"])
            runtime.records[self.key]["name"] = "Renamed speaker"
            await runtime.engine.check_all()
            admin = registry.async_get_issue(DOMAIN, "administrator_" + self.key)
            self.assertEqual(admin.translation_placeholders["name"], "Renamed speaker")
            start.assert_called_once_with(self.hass)
        self.assertFalse(runtime.connections.pending)
        self.backend.read_ha.side_effect = OSError()
        await runtime.engine.check_all()
        self.assertIn(self.key, runtime.connections.pending)

    async def test_only_verified_preservation_clears_the_administrator_rejection(self):
        _, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        self.backend.inspect_recovery.side_effect = RecoveryIdentityRejected()
        with patch.object(ConfigEntry, "async_start_reauth"):
            await runtime.audit.check(force=True)
        self.backend.inspect_recovery.side_effect = OSError()
        await runtime.audit.check(force=True)
        target = runtime.records[self.key]["target"]
        registry = ir.async_get(self.hass)
        self.backend.read_ha.side_effect = None
        self.backend.read_ha.return_value = {"temperature": 23, "humidity": 50}
        await runtime.read_target(target)
        self.assertIsNotNone(registry.async_get_issue(DOMAIN, "administrator_" + self.key))

        async def preserve(current):
            current.pop("expected_pairings")
            return {"temperature": 23, "humidity": 50}

        target["expected_pairings"] = [{}]
        self.backend.read_ha.side_effect = preserve
        await runtime.read_target(target)
        self.assertIsNone(registry.async_get_issue(DOMAIN, "administrator_" + self.key))
        self.assertEqual(runtime.engine.states[self.key].recovery_status, "verified")

    async def test_setup_only_administrator_rejection_does_not_start_ineligible_reauth(self):
        _, runtime = await self.make_runtime(recovery=False, phase="accepted")
        self.addAsyncCleanup(runtime.stop)
        self.backend.pairing_present.side_effect = RecoveryIdentityRejected()
        with patch.object(ConfigEntry, "async_start_reauth") as start:
            await runtime.resume_device(self.key)
            start.assert_not_called()
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, "administrator_" + self.key)
        self.assertEqual(issue.translation_key, "setup_access")
        self.assertTrue(runtime.is_blocked(self.key))

    async def test_old_stream_reason_cannot_clear_an_unresolved_authentication_error(self):
        _, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        runtime.engine.states[self.key].reason = "event_stream_unavailable"
        registry = ir.async_get(self.hass)
        await runtime.engine.check_all()
        issue = registry.async_get_issue(DOMAIN, "access_" + self.key)
        self.assertEqual(issue.translation_key, "authentication_failed")
        await runtime.engine.check_all()
        self.assertIs(registry.async_get_issue(DOMAIN, "access_" + self.key), issue)

    async def test_rejected_login_after_pairing_keeps_the_publication_checkpoint(self):
        _, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        engine = runtime.engine
        state = engine.states[self.key]
        registry = ir.async_get(self.hass)
        with patch.object(engine, "clock") as clock:
            for elapsed in (0, GRACE / 2, GRACE):
                clock.return_value = engine.started + elapsed
                await engine.check_all()
            self.assertEqual(state.status, "repair_failed")
            self.assertTrue(state.pending_pairing_added)
            self.assertEqual(
                registry.async_get_issue(DOMAIN, "access_" + self.key).translation_key, "authentication_failed"
            )
            self.backend.read_ha.side_effect = None
            self.backend.read_ha.return_value = {"temperature": 23, "humidity": 50}
            clock.return_value += GRACE
            with patch.object(engine, "refresh_publication", AsyncMock(side_effect=AuthenticationFailure())):
                await engine.check_all()
            self.assertEqual(state.status, "publication_pending")
            self.assertTrue(state.pending_pairing_added)
            self.assertEqual(
                registry.async_get_issue(DOMAIN, "access_" + self.key).translation_key, "authentication_failed"
            )
            self.backend.restore_missing.assert_awaited_once()

    async def test_pending_sensor_read_timeouts_keep_one_outage_and_pairing_checkpoint(self):
        _, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        engine = runtime.engine
        state = engine.states[self.key]
        sample = {"temperature": 23, "humidity": 50}
        self.backend.read_ha.side_effect = [AuthenticationFailure()] * 3 + [TimeoutError(), sample, OSError()]
        with patch.object(engine, "clock") as clock:
            for elapsed in (0, GRACE / 2, GRACE):
                clock.return_value = engine.started + elapsed
                await engine.check_all()
            timer = runtime.connections.pending[self.key]
            self.assertEqual(state.status, "repair_failed")
            clock.return_value += GRACE
            await engine.check_all()
            self.assertIs(runtime.connections.pending[self.key], timer)
            self.assertIsNone(runtime.fresh_reading(self.key))
            self.assertTrue(state.pending_pairing_added)
            self.assertTrue(state.publication_pending)
            self.backend.restore_missing.assert_awaited_once()
