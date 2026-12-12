"""Durable device controls, removal reconciliation and timely HA reports."""

import asyncio
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import AsyncMock, patch

from homeassistant.components import persistent_notification
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components import homepod_sensor_link as integration
from custom_components.homepod_sensor_link import vault as storage
from custom_components.homepod_sensor_link.credentials import DOMAIN
from custom_components.homepod_sensor_link.engine import INTERVAL, SafetyFailure
from custom_components.homepod_sensor_link.provisioning import VerifiedRecovery
from custom_components.homepod_sensor_link.sensor import Measurement, RecoveryStatus
from custom_components.homepod_sensor_link.vault import MAX_RECORDS, Vault
import test_onboarding_v2 as fixtures
import test_quality_lifecycle as quality
import test_runtime_failures as failures
import test_startup_performance as startup


class DeviceLifecycleTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.OnboardingTests.asyncSetUp
    asyncTearDown = fixtures.OnboardingTests.asyncTearDown
    make_runtime = fixtures.OnboardingTests.make_runtime
    flow = quality.QualityLifecycleTests.flow
    flow_environment = fixtures.OnboardingTests.flow_environment
    network_boundary = failures.RuntimeFailureTests.network_boundary
    add_active_peer = startup.StartupPerformanceTests.add_active_peer

    def cancel_after_commit(self, operation="put"):
        write = getattr(self.vault, operation)

        async def interrupted(*args, **kwargs):
            await write(*args, **kwargs)
            raise asyncio.CancelledError

        return patch.object(self.vault, operation, interrupted)

    async def active(self):
        config, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        return config, runtime

    async def test_measurements_expire_independently_of_a_stalled_poll(self):
        config, runtime = await self.active()
        platform = fixtures.sensor_platform(self.hass, config)
        self.addAsyncCleanup(platform.async_reset)
        entities = [Measurement(runtime, self.target, kind) for kind in ("temperature", "humidity")]
        await platform.async_add_entities(entities)
        runtime.publish(self.target, {"temperature": 20, "humidity": 40})
        first = runtime._expiry[self.key]
        with patch.object(self.hass.loop, "call_later", wraps=self.hass.loop.call_later) as schedule:
            runtime.publish(self.target, {"temperature": 21, "humidity": 42})
        self.assertTrue(first.cancelled())
        delay, expire, key = schedule.call_args.args
        self.assertEqual(delay, 2 * INTERVAL)
        await runtime.verify_publication(self.target)
        expiry = runtime.readings[key][0] + timedelta(seconds=delay)
        with patch.object(dt_util, "utcnow", return_value=expiry):
            self.assertIsNone(runtime.fresh_reading(key))
        async with runtime.engine.lock:
            runtime._expiry[key].cancel()
            expire(key)
        for entity in entities:
            self.assertEqual(self.hass.states.get(entity.entity_id).state, "unavailable")
        runtime.publish(self.target, {"temperature": 22, "humidity": 44})
        await runtime.verify_publication(self.target)
        pending = runtime._expiry[key]
        await runtime.remove_device(key)
        self.assertTrue(pending.cancelled())
        self.assertFalse(runtime._expiry)

    def pending_pairing(self):
        self.target["expected_pairings"] = [
            {"pairingId": self.target["ha_id"], "publicKey": self.target["ha_key"], "permissions": 0}
        ]

    async def test_disable_waits_for_pairing_verification(self):
        self.pending_pairing()
        config, runtime = await self.active()
        before = self.vault.record(self.key)
        async with self.flow_environment():
            flow = self.flow(config, "reconfigure")
            await flow.async_step_manage({"device": self.key})
            result = await flow.async_step_manage_recovery_off({})
        self.assertEqual(result["errors"], {"base": "recovery_verification_pending"})
        self.assertEqual(runtime.records[self.key], before)
        self.assertEqual((await Vault(self.hass).load()).record(self.key), before)
        target = runtime.records[self.key]["target"]
        target.pop("expected_pairings")
        await runtime.persist_pairing_checkpoint(target)
        await runtime.set_recovery(self.key, False)
        self.assertNotIn("source", self.vault.record(self.key)["target"])

    async def test_failed_and_cancelled_policy_changes_keep_the_committed_policy(self):
        _, runtime = await self.active()
        for error in (OSError(), asyncio.CancelledError()):
            with patch.object(self.vault, "_commit", AsyncMock(side_effect=error)), self.assertRaises(type(error)):
                await runtime.set_recovery(self.key, False)
            self.assertTrue(runtime.engine.targets[0]["recovery"])
            self.assertIn("source", runtime.engine.targets[0])
            self.assertEqual(runtime.records[self.key], (await Vault(self.hass).load()).record(self.key))
        with self.cancel_after_commit(), self.assertRaises(asyncio.CancelledError):
            await runtime.set_recovery(self.key, False)
        self.assertFalse(runtime.engine.targets[0]["recovery"])
        self.assertNotIn("source", runtime.engine.targets[0])
        self.assertEqual(runtime.records[self.key], (await Vault(self.hass).load()).record(self.key))

    async def test_policy_change_cannot_replace_a_newer_record_during_verification(self):
        _, runtime = await self.make_runtime(recovery=False)
        self.addAsyncCleanup(runtime.stop)

        async def changed(_target):
            await self.vault.put(self.key, {**self.record, "cancelled": True})

        self.backend.inspect_recovery.side_effect = changed
        with self.assertRaisesRegex(SafetyFailure, "configured_inventory_changed"):
            await runtime.set_recovery(self.key, True)
        self.assertTrue(self.vault.record(self.key)["cancelled"])
        self.assertFalse(runtime.records[self.key]["target"]["recovery"])

    async def test_directory_sync_failure_reports_uncertainty_and_keeps_the_visible_policy(self):
        config, runtime = await self.active()
        with patch.object(storage.os, "fsync", side_effect=OSError()), self.assertRaises(OSError):
            await runtime.set_recovery(self.key, False)
        self.assertTrue(runtime.engine.targets[0]["recovery"])
        self.assertEqual((await Vault(self.hass).load()).record(self.key), runtime.records[self.key])
        async with self.flow_environment():
            flow = self.flow(config, "reconfigure")
            await flow.async_step_manage({"device": self.key})
            with patch.object(storage.os, "fsync", side_effect=[None, OSError()]):
                result = await flow.async_step_manage_recovery_off({})
        self.assertFalse(runtime.engine.targets[0]["recovery"])
        self.assertNotIn("source", runtime.engine.targets[0])
        self.assertEqual(result["reason"], "storage_sync_failed")
        await self.vault.save_states(runtime.engine.snapshot())
        self.assertEqual((await Vault(self.hass).load()).record(self.key), runtime.records[self.key])

    async def test_recovery_change_preserves_name_after_interrupted_directory_sync(self):
        _, runtime = await self.active()
        with (
            patch.object(storage.os, "fsync", side_effect=[None, OSError()]),
            self.assertRaises(storage.JournalSyncError),
        ):
            await self.vault.rename_many({self.key: "New name"})
        await runtime.set_recovery(self.key, False)
        saved = (await Vault(self.hass).load()).record(self.key)
        self.assertEqual(saved["name"], "New name")
        self.assertFalse(saved["target"]["recovery"])
        self.assertEqual(runtime.records[self.key], saved)

    async def test_directory_sync_failure_cannot_resurrect_a_removed_device(self):
        config, runtime = await self.active()
        with patch.object(storage.os, "fsync", side_effect=[None, OSError()]), self.assertRaises(OSError):
            await runtime.remove_device(self.key)
        self.assertNotIn(self.key, runtime.records)
        self.assertNotIn(self.key, config.data["device_keys"])
        await self.vault.save_states(runtime.engine.snapshot())
        self.assertTrue((await Vault(self.hass).load()).removal_committed(self.key, config.entry_id))

    async def test_resume_reports_unsynced_accepted_pairing_and_does_not_repeat_it(self):
        config, runtime = await self.make_runtime(phase="prepared")
        self.addAsyncCleanup(runtime.stop)
        async with self.flow_environment():
            flow = self.flow(config, "reconfigure")
            await flow.async_step_manage({"device": self.key})
            with patch.object(storage.os, "fsync", side_effect=[None, None, None, OSError()]):
                result = await flow.async_step_manage_resume({})
        self.assertEqual(result["reason"], "storage_sync_failed")
        saved = (await Vault(self.hass).load()).record(self.key)
        self.assertEqual(saved["phase"], "accepted")
        self.assertEqual(runtime.records[self.key], saved)
        self.backend.read_ha.side_effect = storage.JournalSyncError()
        with self.assertRaises(storage.JournalSyncError):
            await runtime.resume_device(self.key)
        self.backend.restore_missing.assert_awaited_once()

    async def test_directory_sync_failure_on_activation_keeps_new_policy_editable(self):
        config, runtime = await self.make_runtime()
        self.addAsyncCleanup(runtime.stop)
        platform = fixtures.sensor_platform(self.hass, config)
        self.addAsyncCleanup(platform.async_reset)
        await platform.async_add_entities(
            [Measurement(runtime, self.target, kind) for kind in ("temperature", "humidity")]
        )
        runtime.publish(self.target, {"temperature": 21, "humidity": 45})
        with (
            patch.object(storage.os, "fsync", side_effect=[None, OSError()]),
            self.assertRaises(storage.JournalSyncError),
        ):
            await runtime.finish_publication(self.key)
        self.assertEqual(runtime.records[self.key]["phase"], "active")
        await runtime.set_recovery(self.key, False)
        self.assertNotIn("source", self.vault.record(self.key)["target"])

    async def test_pause_queued_behind_reauthentication_keeps_the_new_record_paused(self):
        _, runtime = await self.make_runtime(phase="prepared")
        self.addAsyncCleanup(runtime.stop)
        updated = {**self.vault.record(self.key), "name": "New name"}
        async with self.vault.lock:
            saving = asyncio.create_task(self.vault.put(self.key, updated))
            await asyncio.sleep(0)
            pausing = asyncio.create_task(runtime.cancel_device(self.key))
            await asyncio.sleep(0)
        await asyncio.gather(saving, pausing)
        record = self.vault.record(self.key)
        self.assertEqual(record["name"], "New name")
        self.assertTrue(record["cancelled"])
        self.assertNotIn("authorised_boot", record)
        self.assertEqual(runtime.records[self.key], record)
        await runtime.update()
        self.backend.restore_missing.assert_not_awaited()

    async def test_resume_checks_block_and_persists_before_rejoining_poll(self):
        self.record["cancelled"] = True
        _, runtime = await self.active()
        state = runtime.engine.states[self.key]
        state.blocked = True
        with self.assertRaisesRegex(SafetyFailure, "safety_blocked"):
            await runtime.resume_device(self.key)
        state.blocked = False
        with patch.object(self.vault, "put", AsyncMock(side_effect=OSError())), self.assertRaises(OSError):
            await runtime.resume_device(self.key)
        self.assertTrue(runtime.records[self.key]["cancelled"])
        self.assertFalse(runtime.engine.targets)
        await runtime.resume_device(self.key)
        self.assertFalse(self.vault.record(self.key)["cancelled"])
        self.assertEqual(len(runtime.engine.targets), 1)

    async def test_forced_audit_publishes_without_resetting_poll_and_disable_clears_alert(self):
        config, runtime = await self.active()
        self.hass.data[integration.OWNER] = config.entry_id
        await integration.async_setup(self.hass, {})
        platform = fixtures.sensor_platform(self.hass, config)
        self.addAsyncCleanup(platform.async_reset)
        sensor = RecoveryStatus(runtime, self.target)
        await platform.async_add_entities([sensor])
        self.backend.inspect_recovery.side_effect = OSError()
        with patch.object(runtime.coordinator, "async_set_updated_data") as reset:
            result = await self.hass.services.async_call(
                DOMAIN, "check_recovery_access", {}, blocking=True, return_response=True
            )
            reset.assert_not_called()
        self.assertEqual(result["devices"][0]["recovery_status"], "unreachable")
        self.assertEqual(self.hass.states.get(sensor.entity_id).attributes["recovery_access_status"], "unreachable")
        registry = ir.async_get(self.hass)
        issue = "administrator_" + self.key
        self.assertIsNotNone(registry.async_get_issue(DOMAIN, issue))
        with patch.object(persistent_notification, "async_dismiss") as dismiss:
            await runtime.set_recovery(self.key, False)
            dismiss.assert_called_once_with(self.hass, DOMAIN + "_access_" + self.key)
        self.assertIsNone(registry.async_get_issue(DOMAIN, issue))
        self.assertNotIn("access_" + self.key, runtime.notifications)
        self.assertFalse(self.hass.states.get(sensor.entity_id).attributes["automatic_recovery"])
        self.assertEqual(await runtime.audit.check(force=True), [])

    async def test_entry_removal_dismisses_device_alerts_even_without_runtime(self):
        config, runtime = await self.active()
        await runtime.stop()
        del config.runtime_data
        with patch.object(persistent_notification, "async_dismiss") as dismiss:
            await integration.async_remove_entry(self.hass, config)
        for suffix in (self.key, "access_" + self.key):
            dismiss.assert_any_call(self.hass, DOMAIN + "_" + suffix)

    async def test_unloaded_removal_cancellation_finishes_only_committed_changes(self):
        config, runtime = await self.active()
        await runtime.stop()
        del config.runtime_data
        device = SimpleNamespace(identifiers={(DOMAIN, self.key)})
        with patch.object(self.vault, "_commit", AsyncMock(side_effect=asyncio.CancelledError())):
            with self.assertRaises(asyncio.CancelledError):
                await integration.async_remove_config_entry_device(self.hass, config, device)
        self.assertIn(self.key, config.data["device_keys"])
        entered, release = asyncio.Event(), threading.Event()
        write = storage._write

        def delayed(*args):
            self.hass.loop.call_soon_threadsafe(entered.set)
            release.wait(5)
            write(*args)

        with patch.object(storage, "_write", delayed):
            task = asyncio.create_task(integration.async_remove_config_entry_device(self.hass, config, device))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                task.cancel()
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(config.data["device_keys"], [])
        self.assertFalse((await Vault(self.hass).load()).records())

    async def test_startup_recognises_only_its_own_committed_removals(self):
        config, runtime = await self.active()
        await runtime.stop()
        del config.runtime_data
        peer = await self.add_active_peer(config, "synthetic-peer")
        stale = deepcopy(dict(config.data))
        await self.vault.remove(self.key, entry_id=config.entry_id)
        self.hass.data[DOMAIN + ".vault"] = await Vault(self.hass).load()
        with self.assertRaises(ConfigEntryNotReady):
            await integration.async_setup_entry(self.hass, fixtures.entry(stale))
        self.backend.read_ha.side_effect = None
        self.backend.read_ha.return_value = {"temperature": 20, "humidity": 40}
        with (
            self.network_boundary(),
            patch.object(integration.coordinator, "HomeKitBackend", return_value=self.backend),
        ):
            await integration.async_setup_entry(self.hass, config)
            self.addAsyncCleanup(config.runtime_data.stop)
        self.assertEqual(config.data["device_keys"], [peer["entry_id"]])
        self.assertNotIn(self.key, config.data["pins"])
        self.assertIn(peer["entry_id"], config.runtime_data.readings)

    async def test_removal_receipts_are_bounded_and_cannot_survive_readdition(self):
        await self.vault.put(self.key, self.record)
        self.vault.data["removals"] = {str(i): "old" for i in range(MAX_RECORDS)}
        await self.vault.remove(self.key, entry_id="example")
        self.assertEqual(len(self.vault.data["removals"]), MAX_RECORDS)
        self.assertTrue(self.vault.removal_committed(self.key, "example"))
        await self.vault.put(self.key, self.record)
        await self.vault.remove(self.key)
        self.assertFalse(self.vault.removal_committed(self.key, "example"))

    async def test_policy_change_preserves_reservation_when_resume_was_interrupted(self):
        self.record.pop("authorised_boot")
        _, runtime = await self.make_runtime(phase="prepared")
        self.addAsyncCleanup(runtime.stop)
        runtime.engine.clock = runtime.provisioner.clock = lambda: self.now[0]
        self.backend.pairing_present.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await runtime.resume_device(self.key)
        await runtime.set_recovery(self.key, False)
        self.assertEqual(self.vault.record(self.key)["onboarding_attempts"], [0])
        self.backend.pairing_present.side_effect = None
        self.now[0] = 1
        await runtime.resume_device(self.key)
        self.assertEqual(runtime.records[self.key]["error"], "pairing_rate_limit")
        self.backend.restore_missing.assert_not_awaited()

    async def test_cancelled_pause_stays_durable_after_policy_change(self):
        _, runtime = await self.make_runtime(phase="prepared")
        self.addAsyncCleanup(runtime.stop)
        with self.cancel_after_commit("pause"), self.assertRaises(asyncio.CancelledError):
            await runtime.cancel_device(self.key)
        self.assertTrue(runtime.records[self.key]["cancelled"])
        await runtime.set_recovery(self.key, False)
        await runtime.update()
        self.assertTrue(self.vault.record(self.key)["cancelled"])
        self.backend.restore_missing.assert_not_awaited()

    async def test_paused_device_prunes_old_automatic_attempts_without_onboarding_history(self):
        _, runtime = await self.active()
        runtime.engine.clock = lambda: 100000
        runtime.engine.states[self.key].attempts = [1, 100001]
        await runtime.cancel_device(self.key)
        self.assertEqual(runtime.coordinator.data[self.key]["attempts"], [100001])

    async def test_stale_policy_and_pause_cannot_overwrite_a_newer_record(self):
        _, runtime = await self.active()
        newer = {**self.vault.record(self.key), "cancelled": True}
        await self.vault.put(self.key, newer)
        with self.assertRaisesRegex(SafetyFailure, "configured_inventory_changed"):
            await runtime.set_recovery(self.key, False)
        self.assertEqual(self.vault.record(self.key), newer)
        await runtime.cancel_device(self.key)
        self.assertTrue(runtime.records[self.key]["cancelled"])
        await runtime.remove_device(self.key)
        await runtime.cancel_device(self.key)
        with self.assertRaisesRegex(SafetyFailure, "configured_inventory_changed"):
            await self.vault.pause(self.key)
        self.assertNotIn(self.key, self.vault.records())

    async def test_failed_pause_cannot_reactivate_an_invalid_administrator(self):
        self.record["source_pin"]["iOSPairingId"] = "different-disposable-admin"
        _, runtime = await self.active()
        self.assertEqual(runtime.records[self.key]["phase"], "blocked")
        with patch.object(self.vault, "pause", AsyncMock(side_effect=OSError())), self.assertRaises(OSError):
            await runtime.cancel_device(self.key)
        self.assertEqual(runtime.records[self.key]["phase"], "blocked")
        self.assertFalse(runtime.engine.targets)
        await runtime.update()
        self.backend.read_ha.assert_not_awaited()

    async def test_manual_audit_between_polls_expires_attempts_in_saved_and_public_snapshots(self):
        _, runtime = await self.active()
        runtime.engine.clock = lambda: 86401
        runtime.engine.states[self.key].attempts = [1, 86400]
        await runtime.audit.check(force=True)
        self.assertEqual(runtime.coordinator.data[self.key]["attempts"], [86400])
        self.assertEqual(runtime.public_snapshot()[0]["attempts"], [86400])
        self.assertEqual((await self.vault.load_states())[self.key]["attempts"], [86400])

    async def test_blocked_pending_device_shows_the_reason_in_status_and_resume(self):
        config, runtime = await self.make_runtime(phase="accepted")
        self.addAsyncCleanup(runtime.stop)
        state = runtime.engine.states[self.key]
        state.blocked, state.status = True, "blocked"
        runtime._publish_inventory()
        self.assertEqual(RecoveryStatus(runtime, self.target).native_value, "blocked")
        async with self.flow_environment():
            flow = self.flow(config, "reconfigure")
            await flow.async_step_manage({"device": self.key})
            result = await flow.async_step_manage_resume({})
        self.assertEqual(result["errors"], {"base": "safety_blocked"})
        self.backend.read_ha.assert_not_awaited()

    async def test_interrupted_import_commit_applies_the_durable_policy_before_raising(self):
        config, runtime = await self.active()
        verified = self.vault.record(self.key)
        await runtime.set_recovery(self.key, False)
        update = VerifiedRecovery(verified, self.vault.record_revision(self.key))
        with self.cancel_after_commit(), self.assertRaises(asyncio.CancelledError):
            await runtime.accept_inventory(dict(config.data), recovery=update)
        self.assertEqual(runtime.records[self.key], verified)
        self.assertEqual((await Vault(self.hass).load()).record(self.key), verified)
        self.assertTrue(runtime.engine.targets[0]["recovery"])

    async def test_enabling_after_rejection_persists_new_check_and_handles_diagnostic_failure(self):
        _, runtime = await self.make_runtime(phase="verified")
        self.addAsyncCleanup(runtime.stop)
        runtime.engine.states[self.key].recovery_status = "rejected"
        await runtime.set_recovery(self.key, False)
        await runtime.set_recovery(self.key, True)
        saved = await Vault(self.hass).load()
        self.assertEqual((await saved.load_states())[self.key]["recovery_status"], "verified")
        for failure in (OSError(), ValueError("private_file_required"), SafetyFailure("inventory_capacity")):
            await runtime.set_recovery(self.key, False)
            ir.async_delete_issue(self.hass, DOMAIN, "checks_unavailable")
            with patch.object(runtime.audit, "save", AsyncMock(side_effect=failure)):
                self.assertTrue(await runtime.set_recovery(self.key, True))
            self.assertTrue(runtime.records[self.key]["target"]["recovery"])
            self.assertTrue(self.vault.record(self.key)["target"]["recovery"])
            self.assertIsNotNone(ir.async_get(self.hass).async_get_issue(DOMAIN, "checks_unavailable"))

    async def test_disable_after_reauthentication_waits_for_pending_pairing(self):
        self.record.update(commissioned=True)
        self.pending_pairing()
        _, runtime = await self.make_runtime(phase="verified")
        self.addAsyncCleanup(runtime.stop)
        before = self.vault.record(self.key)
        with self.assertRaises(integration.coordinator.RecoveryVerificationPending):
            await runtime.set_recovery(self.key, False)
        self.assertEqual(runtime.records[self.key], before)
        self.assertEqual(self.vault.record(self.key), before)
