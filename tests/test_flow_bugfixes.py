"""Credential checks must preserve working connections and paused setup."""

import asyncio
import json
import os
import unittest
from unittest.mock import patch

from homeassistant.helpers import issue_registry as ir
from homeassistant.config_entries import ConfigEntry

from custom_components.homepod_sensor_link.credentials import DOMAIN, administrator_pin, inventory_pins
from custom_components.homepod_sensor_link.engine import SafetyFailure
from custom_components.homepod_sensor_link.backend import RecoveryIdentityRejected
from custom_components.homepod_sensor_link.provisioning import boot_id, make_owned, prepare
from custom_components.homepod_sensor_link.vault import Vault
import test_quality_lifecycle as fixtures
from test_recovery import keypair


def other_controller(index=0):
    seed, public = keypair()
    return {"iOSPairingId": f"disposable-admin-{index}", "iOSDeviceLTPK": public, "iOSDeviceLTSK": seed}


class CredentialChecks(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.QualityLifecycleTests.asyncSetUp
    asyncTearDown = fixtures.QualityLifecycleTests.asyncTearDown
    make_runtime = fixtures.QualityLifecycleTests.make_runtime
    flow = fixtures.QualityLifecycleTests.flow
    flow_environment = fixtures.QualityLifecycleTests.flow_environment
    finish_flow = fixtures.QualityLifecycleTests.finish_flow

    async def active(self):
        self.record.update(commissioned=True)
        self.record.pop("authorised_boot")
        config, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        return config, runtime

    async def add_peer(self, runtime, source, *, paused=False):
        target = make_owned("disposable-peer", self.target["accessory_key"], {})
        target.update(source=source, recovery=True)
        key = target["entry_id"]
        await self.vault.put(
            key,
            {
                "target": target,
                "name": "Disposable peer",
                "phase": "prepared" if paused else "active",
                "commissioned": not paused,
                "cancelled": paused,
                "source_pin": administrator_pin(source),
            },
        )
        records = self.vault.records()
        pins, admin = inventory_pins(records)
        await runtime.accept_inventory({"device_keys": list(records), "pins": pins, "admin_pins": admin})
        return key

    async def reauthenticate(self, config, controllers=None):
        flow = self.flow(config)
        await flow.async_step_reauth_confirm({})
        return await self.submit(flow, controllers)

    async def submit(self, flow, controllers=None):
        data = {**self.export, "controllers": controllers or [self.source]}
        result = await self.finish_flow(
            flow, await flow.async_step_credential_export({"credential_export": json.dumps(data)})
        )
        return result["reason"]

    async def test_reauth_skips_paused_peer_and_does_not_start_pairing(self):
        config, runtime = await self.active()
        peer = await self.add_peer(runtime, self.source, paused=True)
        paused = self.vault.record(peer)
        async with self.flow_environment() as backend:
            self.assertEqual(await self.reauthenticate(config), "reauth_successful")
            backend.inspect_recovery.assert_awaited_once()
            await self.hass.async_block_till_done(wait_background_tasks=True)
        self.assertEqual((await Vault(self.hass).load()).record(peer), paused)
        self.backend.restore_missing.assert_not_awaited()

    async def test_pause_while_reauth_open_wins(self):
        config, runtime = await self.active()
        peer = await self.add_peer(runtime, self.source)
        async with self.flow_environment() as backend:
            flow = self.flow(config)
            await flow.async_step_reauth_confirm({})
            await runtime.cancel_device(peer)
            paused = self.vault.record(peer)
            self.assertEqual(await self.submit(flow), "reauth_successful")
            backend.inspect_recovery.assert_awaited_once()
            self.assertEqual(self.vault.record(peer), paused)

    async def test_reauth_cannot_reauthorise_interrupted_pairing(self):
        self.record.pop("authorised_boot")
        self.record["error"] = "resume_required"
        config, runtime = await self.make_runtime(phase="verified")
        self.addAsyncCleanup(runtime.stop)
        async with self.flow_environment():
            self.assertEqual(await self.reauthenticate(config), "reauth_successful")
            await self.hass.async_block_till_done(wait_background_tasks=True)
        record = self.vault.record(self.key)
        self.assertEqual((record["phase"], record["error"]), ("verified", "resume_required"))
        self.assertNotIn("authorised_boot", record)
        await runtime.update()
        self.backend.restore_missing.assert_not_awaited()

    async def test_new_credentials_via_reauth_require_resume_for_initial_write(self):
        self.record["target"].pop("source")
        config, runtime = await self.make_runtime(phase="needs_credentials")
        self.addAsyncCleanup(runtime.stop)
        async with self.flow_environment():
            self.assertEqual(await self.reauthenticate(config), "reauth_successful")
            await self.hass.async_block_till_done(wait_background_tasks=True)
        self.assertEqual(self.vault.record(self.key)["error"], "resume_required")
        self.backend.restore_missing.assert_not_awaited()
        await runtime.resume_device(self.key)
        self.backend.restore_missing.assert_awaited_once()

    async def test_pause_during_probe_wins(self):
        config, runtime = await self.active()

        async def pause(_target):
            await runtime.cancel_device(self.key)
            return {"recovery_admin_verified": True}

        async with self.flow_environment() as backend:
            backend.inspect_recovery.side_effect = pause
            self.assertEqual(await self.reauthenticate(config), "verification_failed")
        self.assertTrue(self.vault.record(self.key)["cancelled"])
        self.assertFalse(runtime.engine.targets)

    async def test_missing_admin_in_export_keeps_peer_active(self):
        config, runtime = await self.active()
        peer = await self.add_peer(runtime, other_controller())
        before = self.vault.record(peer)
        async with self.flow_environment() as backend:
            self.assertEqual(await self.reauthenticate(config), "reauth_partial")
            backend.inspect_recovery.assert_awaited_once()
        self.assertEqual((await Vault(self.hass).load()).record(peer), before)
        self.assertEqual({target["entry_id"] for target in runtime.engine.targets}, {self.key, peer})

    async def test_rejected_admin_keeps_active_record_and_recovery_policy(self):
        config, runtime = await self.active()
        before = self.vault.record(self.key)
        async with self.flow_environment() as backend:
            backend.inspect_recovery.side_effect = SafetyFailure("recovery_identity_rejected")
            self.assertEqual(await self.reauthenticate(config), "verification_failed")
        self.assertEqual((await Vault(self.hass).load()).record(self.key), before)
        self.assertEqual(runtime.engine.targets, [before["target"]])

    async def test_pinned_admin_is_selected_locally_before_probe_limit(self):
        config, _ = await self.active()
        others = [other_controller(i) for i in range(3)]
        for controllers in ([*others, self.source], [self.source, *others]):
            async with self.flow_environment() as backend:
                self.assertEqual(await self.reauthenticate(config, controllers), "reauth_successful")
                backend.inspect_recovery.assert_awaited_once()
                self.assertEqual(backend.inspect_recovery.await_args.args[0]["source"], self.source)

    async def test_enable_requires_verified_admin_and_preserves_monitoring_on_failure(self):
        config, runtime = await self.active()
        await runtime.set_recovery(self.key, False)
        before = self.vault.record(self.key)
        for failure in (SafetyFailure("recovery_identity_rejected"), OSError(), None):
            async with self.flow_environment() as backend:
                backend.inspect_recovery.side_effect = failure
                flow = await self.open_enable_recovery(config)
                reason = await self.submit(flow)
            saved = (await Vault(self.hass).load()).record(self.key)
            self.assertEqual(runtime.engine.targets, [saved["target"]])
            if failure is not None:
                self.assertEqual(reason, "verification_failed")
                self.assertEqual(saved, before)
            else:
                self.assertEqual(reason, "reconfigure_successful")
                self.assertTrue(saved["target"]["recovery"])
                self.assertEqual(saved["target"]["source"], self.source)

    async def open_enable_recovery(self, config):
        flow = self.flow(config, "reconfigure")
        await flow.async_step_manage({"device": self.key})
        await flow.async_step_manage_recovery_on({})
        return flow

    async def stage_enable(self, config, backend):
        # Make the probe yield so HA displays progress before the finish step.
        async def inspect(_target):
            await asyncio.sleep(0)
            return {"recovery_admin_verified": True}

        backend.inspect_recovery.side_effect = inspect
        flow = await self.open_enable_recovery(config)
        await flow.async_step_credential_export({"credential_export": json.dumps(self.export)})
        await flow._task
        self.assertIsNotNone(flow._verified_recovery)
        return flow

    async def test_enable_checks_saved_policy_at_finish(self):
        config, runtime = await self.active()
        await runtime.set_recovery(self.key, False)
        async with self.flow_environment() as backend:
            flow = await self.stage_enable(config, backend)
            await runtime.accept_inventory(dict(config.data))
            await runtime.set_recovery(self.key, False)
            self.assertEqual((await flow.async_step_finish())["reason"], "verification_failed")

    async def test_name_refresh_before_and_after_probe_preserves_verified_enable(self):
        config, runtime = await self.active()
        await runtime.set_recovery(self.key, False)
        async with self.flow_environment() as backend:
            flow = await self.open_enable_recovery(config)
            await self.vault.rename_many({self.key: "First name"})
            await flow.async_step_credential_export({"credential_export": json.dumps(self.export)})
            await flow._task
            backend.inspect_recovery.assert_awaited_once()
            await self.vault.rename_many({self.key: "Latest name"})
            self.assertEqual((await flow.async_step_finish())["reason"], "reconfigure_successful")
        saved = (await Vault(self.hass).load()).record(self.key)
        self.assertTrue(saved["target"]["recovery"])
        self.assertEqual(saved["name"], "Latest name")
        self.assertEqual(runtime.records[self.key], saved)

    async def test_enabling_recovery_never_resumes_paused_setup(self):
        config, runtime = await self.active()
        await runtime.set_recovery(self.key, False)
        await runtime.cancel_device(self.key)
        before = self.vault.record(self.key)
        async with self.flow_environment() as backend:
            flow = await self.open_enable_recovery(config)
            self.assertEqual(await self.submit(flow), "verification_failed")
            backend.inspect_recovery.assert_not_awaited()
        self.assertEqual(self.vault.record(self.key), before)

    async def test_cleared_verification_error_preserves_endpoint_but_cannot_override_policy(self):
        await self.vault.put(self.key, self.record)
        verified = self.vault.record(self.key)
        verified["error"] = "verification_failed"
        verified["target"]["pairing"]["AccessoryIP"] = "192.0.2.2"
        self.assertIs(self.vault.reconcile_revision(self.key, verified), self.vault.record_revision(self.key))
        self.assertIsNone(verified["error"])
        self.assertEqual(verified["target"]["pairing"]["AccessoryIP"], "192.0.2.2")

        verified["error"] = "verification_failed"
        verified["target"]["recovery"] = False
        self.assertIsNone(self.vault.reconcile_revision(self.key, verified))
        self.assertEqual(verified["error"], "verification_failed")
        self.assertTrue(self.vault.record(self.key)["target"]["recovery"])

    async def test_resume_uses_credentials_paused_by_aborted_reauth_before_next_poll(self):
        self.target.pop("source")
        config, runtime = await self.make_runtime(phase="needs_credentials")
        self.addAsyncCleanup(runtime.stop)
        async with self.flow_environment() as backend:
            # The eager preparation task can otherwise commit before the test
            # gets control back to simulate dismissing the progress screen.
            async def probe(_target):
                await asyncio.sleep(0)
                return backend.inspect_recovery.return_value

            backend.inspect_recovery.side_effect = probe
            flow = self.flow(config)
            await flow.async_step_reauth_confirm({})
            result = await flow.async_step_credential_export({"credential_export": json.dumps(self.export)})
            self.assertEqual(result["type"], "progress")
            await flow._task
            flow.async_remove()
            await self.hass.async_block_till_done(wait_background_tasks=True)
            self.assertTrue(self.vault.record(self.key)["cancelled"])
            self.backend.restore_missing.assert_not_awaited()
            manage = self.flow(config, "reconfigure")
            await manage.async_step_manage({"device": self.key})
            self.assertEqual((await manage.async_step_manage_resume({}))["reason"], "device_updated")
        self.backend.restore_missing.assert_awaited_once()
        self.assertFalse(self.vault.record(self.key)["cancelled"])

    async def test_cancelled_reauth_does_not_pause_ready_or_authorised_setup(self):
        config, runtime = await self.active()
        peer = await self.add_peer(runtime, self.source)

        pending = self.vault.record(peer)
        pending.update(
            phase="prepared", commissioned=False, authorised_boot=boot_id(self.hass), error="verification_failed"
        )
        await self.vault.put(peer, pending)
        runtime.records[peer] = self.vault.record(peer)
        runtime.sync_targets()
        async with self.flow_environment():
            flow = self.flow(config)
            await flow.async_step_reauth_confirm({})
            await flow.async_step_credential_export({"credential_export": json.dumps(self.export)})
            await flow._task
            flow.async_remove()
            await self.hass.async_block_till_done(wait_background_tasks=True)
        saved = (await Vault(self.hass).load()).records()
        self.assertFalse(saved[self.key]["cancelled"])
        self.assertFalse(saved[peer]["cancelled"])
        self.assertIsNone(saved[peer]["error"])
        self.assertEqual(saved[peer]["authorised_boot"], boot_id(self.hass))

    async def test_enable_for_placeholder_keeps_policy_on_failure_and_requires_resume_on_success(self):
        self.target.pop("source")
        self.record.pop("authorised_boot")
        config, runtime = await self.make_runtime(recovery=False, phase="needs_credentials")
        self.addAsyncCleanup(runtime.stop)
        before = self.vault.record(self.key)
        for failure in (SafetyFailure(), OSError(), None):
            async with self.flow_environment() as backend:
                backend.inspect_recovery.side_effect = failure
                flow = await self.open_enable_recovery(config)
                reason = await self.submit(flow)
                await self.hass.async_block_till_done(wait_background_tasks=True)
            if failure:
                self.assertEqual(reason, "verification_failed")
                self.assertEqual(self.vault.record(self.key), before)
            else:
                self.assertEqual(reason, "reconfigure_successful")
                self.assertEqual(self.vault.record(self.key)["error"], "resume_required")
                self.backend.restore_missing.assert_not_awaited()

    async def test_unattached_cancelled_import_can_be_attached_without_starting_setup(self):
        identifier = self.target["accessory_id"]
        found = {identifier: {"name": "Disposable"}}
        imported = {"accessories": {identifier: self.target["accessory_key"]}, "controllers": [self.source]}
        self.record.pop("authorised_boot")
        self.record.update(phase="needs_credentials", cancelled=True)
        self.record.pop("source_pin")
        self.target.pop("source")
        self.backend.read_ha.side_effect = None
        for export in (True, False):
            await self.vault.put(self.key, self.record)
            keys = await prepare(
                self.hass, self.vault, self.backend, [identifier], [identifier], imported, found, verified_only=export
            )
            self.assertEqual(keys, [self.key])
            saved = self.vault.record(self.key)
            self.assertTrue(saved["cancelled"])
            self.assertNotIn("authorised_boot", saved)
            self.assertEqual(saved["phase"], "prepared")
            await self.provisioner.inspect(self.key)
            self.backend.restore_missing.assert_not_awaited()

    async def test_reauth_restores_polling_for_previously_commissioned_placeholder(self):
        self.record.update(commissioned=True, error="administrator_not_matched")
        self.record.pop("authorised_boot")
        self.target.pop("source")
        config, runtime = await self.make_runtime(phase="needs_credentials")
        self.addAsyncCleanup(runtime.stop)
        async with self.flow_environment():
            self.assertEqual(await self.reauthenticate(config), "reauth_successful")
            await self.hass.async_block_till_done(wait_background_tasks=True)
        saved = self.vault.record(self.key)
        self.assertEqual(saved["phase"], "verified")
        self.assertNotIn("authorised_boot", saved)
        self.assertEqual(runtime.engine.targets, [saved["target"]])
        runtime.engine.started = 0
        for self.now[0] in (0, 300, 600):
            runtime.engine.clock = lambda: self.now[0]
            await runtime.update()
        self.backend.restore_missing.assert_awaited_once()

    async def test_aborted_enable_discards_verified_recovery_credentials(self):
        config, runtime = await self.active()
        await runtime.set_recovery(self.key, False)
        before = self.vault.record(self.key)
        async with self.flow_environment() as backend:
            flow = await self.stage_enable(config, backend)
            flow.async_remove()
            await self.hass.async_block_till_done(wait_background_tasks=True)
        self.assertEqual((await Vault(self.hass).load()).record(self.key), before)
        self.assertEqual(runtime.records[self.key], before)

    async def test_staged_enable_requires_valid_credentials_and_a_loaded_runtime(self):
        config, runtime = await self.active()
        await runtime.set_recovery(self.key, False)
        before = self.vault.record(self.key)
        async with self.flow_environment() as backend:
            flow = await self.stage_enable(config, backend)
            flow._verified_recovery.record["target"]["source"]["iOSPairingId"] = "wrong-admin"
            self.assertEqual((await flow.async_step_finish())["reason"], "verification_failed")
            flow = await self.stage_enable(config, backend)
            await runtime.stop()
            self.assertEqual((await flow.async_step_finish())["reason"], "runtime_unavailable")
        self.assertEqual(self.vault.record(self.key), before)

    async def test_resume_does_not_report_success_when_paused_again_before_finish(self):
        self.target.pop("source")
        self.record.update(cancelled=True)
        config, runtime = await self.make_runtime(phase="needs_credentials")
        self.addAsyncCleanup(runtime.stop)
        async with self.flow_environment():
            flow = self.flow(config, "reconfigure")
            await flow.async_step_manage({"device": self.key})
            await flow.async_step_manage_resume({})
            await flow.async_step_credential_export({"credential_export": json.dumps(self.export)})
            await flow._task
            await runtime.cancel_device(self.key)
            self.assertEqual((await flow.async_step_finish())["reason"], "verification_failed")
        self.backend.restore_missing.assert_not_awaited()

    async def test_peer_pause_and_removal_do_not_invalidate_a_verified_enable(self):
        config, runtime = await self.active()
        peer = await self.add_peer(runtime, self.source)
        await runtime.set_recovery(self.key, False)
        async with self.flow_environment() as backend:
            flow = await self.stage_enable(config, backend)
            device = self.vault.record(peer)
            device.update(phase="prepared", flow_id="another-flow")
            await self.vault.put(peer, device)
            await self.vault.pause_flow("another-flow")
            self.assertTrue(self.vault.record(peer)["cancelled"])
            await runtime.remove_device(peer)
            self.assertEqual((await flow.async_step_finish())["reason"], "reconfigure_successful")
        self.assertEqual(config.data["device_keys"], [self.key])
        self.assertTrue(runtime.records[self.key]["target"]["recovery"])

    async def test_open_resume_cannot_overwrite_a_new_pause_or_block(self):
        self.target.pop("source")
        config, runtime = await self.make_runtime(phase="needs_credentials")
        self.addAsyncCleanup(runtime.stop)
        async with self.flow_environment() as backend:
            flow = self.flow(config, "reconfigure")
            await flow.async_step_manage({"device": self.key})
            await flow.async_step_manage_resume({})
            await runtime.cancel_device(self.key)
            self.assertEqual(await self.submit(flow), "verification_failed")
            self.assertTrue(self.vault.record(self.key)["cancelled"])
            # A newer inspection might already have blocked the stored copy
            # before the live menu has been refreshed.
            blocked = {**self.vault.record(self.key), "phase": "blocked", "cancelled": False}
            await self.vault.put(self.key, blocked)
            flow = self.flow(config, "reconfigure")
            await flow.async_step_manage({"device": self.key})
            await flow.async_step_manage_resume({})
            self.assertEqual(await self.submit(flow), "verification_failed")
            self.assertEqual(self.vault.record(self.key), blocked)
            backend.inspect_recovery.assert_not_awaited()
        self.backend.restore_missing.assert_not_awaited()

    async def test_reauth_can_resolve_admin_rejection_without_lifting_pairing_block(self):
        config, runtime = await self.make_runtime(phase="accepted")
        self.addAsyncCleanup(runtime.stop)
        self.backend.pairing_present.side_effect = RecoveryIdentityRejected()
        with patch.object(ConfigEntry, "async_start_reauth"):
            await runtime.resume_device(self.key)
        registry = ir.async_get(self.hass)
        self.assertIsNotNone(registry.async_get_issue(DOMAIN, "administrator_" + self.key))
        async with self.flow_environment():
            self.assertEqual(await self.reauthenticate(config), "reauth_successful")
        self.assertIsNone(registry.async_get_issue(DOMAIN, "administrator_" + self.key))
        self.assertIsNotNone(registry.async_get_issue(DOMAIN, "access_" + self.key))
        self.assertTrue(runtime.is_blocked(self.key))
        self.backend.restore_missing.assert_not_awaited()

    async def test_verified_reauthentication_clears_rejection_before_next_audit(self):
        config, runtime = await self.active()
        registry = ir.async_get(self.hass)
        issue = "administrator_" + self.key
        self.backend.inspect_recovery.side_effect = SafetyFailure()
        with patch.object(ConfigEntry, "async_start_reauth"):
            await runtime.audit.check(force=True)
        self.assertIsNotNone(registry.async_get_issue(DOMAIN, issue))
        async with self.flow_environment():
            self.assertEqual(await self.reauthenticate(config), "reauth_successful")
        self.assertEqual(runtime.coordinator.data[self.key]["recovery_status"], "verified")
        restored = await Vault(self.hass).load()
        self.assertEqual((await restored.load_states())[self.key]["recovery_status"], "verified")
        self.assertIsNone(registry.async_get_issue(DOMAIN, issue))

    async def test_activation_during_reauth_does_not_turn_a_failed_admin_probe_into_success(self):
        config, runtime = await self.make_runtime(phase="accepted")
        self.addAsyncCleanup(runtime.stop)
        peer = await self.add_peer(runtime, self.source)
        runtime.engine.states[self.key].recovery_status = "rejected"

        async def inspect(target):
            if target["entry_id"] == self.key:
                raise OSError()
            # The sensor became active while reauthentication was checking a peer.
            active = self.vault.record(self.key)
            active.update(phase="active", commissioned=True, error=None)
            await self.vault.put(self.key, active)
            return {"recovery_admin_verified": True}

        async with self.flow_environment() as backend:
            backend.inspect_recovery.side_effect = inspect
            flow = self.flow(config)
            await flow.async_step_reauth_confirm({})
            self.assertEqual(await self.submit(flow), "reauth_partial")
            self.assertEqual(flow._task.result(), [peer])
        self.assertEqual(runtime.engine.states[self.key].recovery_status, "rejected")
        self.assertEqual(runtime.engine.states[peer].recovery_status, "verified")
        self.assertEqual(runtime.records[self.key]["phase"], "active")

    async def test_failed_placeholder_verification_is_never_a_successful_reauth_result(self):
        config, runtime = await self.make_runtime(phase="needs_credentials")
        self.addAsyncCleanup(runtime.stop)
        async with self.flow_environment() as backend:
            backend.inspect_recovery.side_effect = OSError()
            flow = self.flow(config)
            await flow.async_step_reauth_confirm({})
            self.assertEqual(await self.submit(flow), "verification_failed")
            self.assertEqual(flow._task.result(), [])
        self.assertEqual(self.vault.record(self.key), runtime.records[self.key])
        self.assertTrue(await runtime.set_recovery(self.key, False))
        self.assertFalse(self.vault.record(self.key)["target"]["recovery"])

    async def test_reauth_no_longer_required_if_last_device_paused_before_confirmation(self):
        config, runtime = await self.active()
        async with self.flow_environment() as backend:
            flow = self.flow(config)
            await flow.async_step_reauth({})
            await runtime.cancel_device(self.key)
            result = await flow.async_step_reauth_confirm({})
        self.assertEqual(result["reason"], "reauth_not_required")
        self.assertTrue(self.vault.record(self.key)["target"]["recovery"])
        backend.inspect_recovery.assert_not_awaited()

    async def test_newer_manual_rejection_wins_over_earlier_success_in_a_multi_device_flow(self):
        config, runtime = await self.active()
        peer = await self.add_peer(runtime, self.source)
        self.backend.inspect_recovery.side_effect = SafetyFailure()

        async def inspect(target):
            if target["entry_id"] == peer:
                with patch.object(ConfigEntry, "async_start_reauth"):
                    await runtime.audit.check(force=True)
            return {"recovery_admin_verified": True}

        async with self.flow_environment() as backend:
            backend.inspect_recovery.side_effect = inspect
            self.assertEqual(await self.reauthenticate(config), "verification_failed")
        restored = await self.vault.load_states()
        for key in (self.key, peer):
            self.assertEqual(runtime.coordinator.data[key]["recovery_status"], "rejected")
            self.assertEqual(restored[key]["recovery_status"], "rejected")
            self.assertIsNotNone(ir.async_get(self.hass).async_get_issue(DOMAIN, "administrator_" + key))

    async def test_aborted_reauth_clearing_an_old_error_keeps_policy_editable(self):
        self.record["error"] = "verification_failed"
        config, runtime = await self.active()
        async with self.flow_environment():
            flow = self.flow(config)
            await flow.async_step_reauth_confirm({})
            await flow.async_step_credential_export({"credential_export": json.dumps(self.export)})
            await flow._task
            flow.async_remove()
            await self.hass.async_block_till_done(wait_background_tasks=True)
        self.assertIsNone(self.vault.record(self.key)["error"])
        await runtime.set_recovery(self.key, False)
        saved = (await Vault(self.hass).load()).record(self.key)
        self.assertIsNone(saved["error"])
        self.assertFalse(saved["target"]["recovery"])
        self.assertEqual(runtime.records[self.key], saved)

    async def test_reauth_sync_failure_reconciles_the_visible_credentials(self):
        self.record["error"] = "verification_failed"
        config, runtime = await self.active()
        async with self.flow_environment():
            flow = self.flow(config)
            await flow.async_step_reauth_confirm({})
            with patch.object(os, "fsync", side_effect=[None, OSError()]):
                self.assertEqual(await self.submit(flow), "storage_sync_failed")
        saved = (await Vault(self.hass).load()).record(self.key)
        self.assertIsNone(saved["error"])
        self.assertEqual(saved, runtime.records[self.key])
        self.assertEqual(len(runtime.engine.targets), 1)

    async def test_resume_sync_failure_pauses_unfinished_setup_before_publish(self):
        self.target.pop("source")
        config, runtime = await self.make_runtime(phase="needs_credentials")
        self.addAsyncCleanup(runtime.stop)
        async with self.flow_environment():
            flow = self.flow(config, "reconfigure")
            await flow.async_step_manage({"device": self.key})
            await flow.async_step_manage_resume({})
            with patch.object(os, "fsync", side_effect=[None, OSError(), None, OSError()]):
                self.assertEqual(await self.submit(flow), "storage_sync_failed")
        saved = (await Vault(self.hass).load()).record(self.key)
        self.assertTrue(saved["cancelled"])
        self.assertNotIn("authorised_boot", saved)
        self.assertEqual(saved, runtime.records[self.key])
        await runtime.update()
        self.backend.restore_missing.assert_not_awaited()

    async def test_unloaded_reauth_sync_failure_leaves_no_new_pairing_authority(self):
        self.target.pop("source")
        config, runtime = await self.make_runtime(phase="needs_credentials")
        await runtime.stop()
        del config.runtime_data
        async with self.flow_environment():
            flow = self.flow(config)
            await flow.async_step_reauth_confirm({})
            with patch.object(os, "fsync", side_effect=[None, OSError(), None, None]):
                self.assertEqual(await self.submit(flow), "storage_sync_failed")
        saved = (await Vault(self.hass).load()).record(self.key)
        self.assertTrue(saved["cancelled"])
        self.assertNotIn("authorised_boot", saved)

    async def test_staged_enable_reports_uncertain_storage_after_replacement(self):
        config, runtime = await self.active()
        await runtime.set_recovery(self.key, False)
        async with self.flow_environment() as backend:
            flow = await self.stage_enable(config, backend)
            with patch.object(os, "fsync", side_effect=[None, OSError(), None, None]):
                self.assertEqual((await flow.async_step_finish())["reason"], "storage_sync_failed")
        self.assertTrue(runtime.engine.targets[0]["recovery"])
        self.assertEqual(runtime.records[self.key], (await Vault(self.hass).load()).record(self.key))

    async def test_unsafe_private_storage_refuses_staged_enable_without_applying_it(self):
        config, runtime = await self.active()
        await runtime.set_recovery(self.key, False)
        before = self.vault.record(self.key)
        async with self.flow_environment() as backend:
            flow = await self.stage_enable(config, backend)
            with patch.object(self.vault, "_commit", side_effect=ValueError("private_file_required")):
                self.assertEqual((await flow.async_step_finish())["reason"], "verification_failed")
        self.assertEqual(runtime.records[self.key], before)
        self.assertEqual((await Vault(self.hass).load()).record(self.key), before)
