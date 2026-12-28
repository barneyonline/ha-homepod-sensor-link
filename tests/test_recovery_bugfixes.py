"""Regression coverage for interrupted commissioning and shared pairing limits."""

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import issue_registry as ir
from custom_components.homepod_sensor_link.credentials import DOMAIN

from custom_components.homepod_sensor_link.engine import AuthenticationFailure, SafetyFailure, WINDOW
from custom_components.homepod_sensor_link.sensor import RecoveryStatus
from custom_components.homepod_sensor_link.vault import Vault
import test_onboarding_v2 as fixtures
import test_startup_performance as startup


class InterruptedSetupTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.OnboardingTests.asyncSetUp
    asyncTearDown = fixtures.OnboardingTests.asyncTearDown
    make_runtime = fixtures.OnboardingTests.make_runtime
    enable_native_sensor_platform = startup.StartupPerformanceTests.enable_native_sensor_platform
    prepare_entry = startup.StartupPerformanceTests.prepare_entry
    prepare_mixed_entry = startup.StartupPerformanceTests.prepare_mixed_entry
    add_active_peer = startup.StartupPerformanceTests.add_active_peer
    native_network_boundary = startup.StartupPerformanceTests.native_network_boundary

    async def test_interrupted_verified_device_requires_resume_before_another_write(self):
        self.record.pop("authorised_boot")
        self.record.update(onboarding_attempts=[100], last_onboarding_attempt=100)
        _, runtime = await self.make_runtime()
        self.addAsyncCleanup(runtime.stop)
        runtime.engine.started = 4000
        runtime.engine.clock = runtime.provisioner.clock = lambda: self.now[0]
        self.backend.restore_missing.side_effect = OSError()
        for self.now[0] in (4000, 4300, 4600):
            await runtime.update()
        self.assertEqual(runtime.records[self.key]["error"], "resume_required")
        self.assertEqual(runtime.engine.states[self.key].reason, "resume_required")
        self.backend.restore_missing.assert_not_awaited()
        self.now[0] += 1
        await runtime.resume_device(self.key)
        self.backend.restore_missing.assert_awaited_once()
        restored = await Vault(self.hass).load()
        self.assertEqual(restored.record(self.key)["onboarding_attempts"], [100, 4601])
        self.assertEqual(runtime.engine.states[self.key].attempts, [100, 4601])

    async def test_cancelled_activation_merges_resume_attempt_before_next_automatic_repair(self):
        self.record.pop("authorised_boot")
        _, runtime = await self.make_runtime()
        self.addAsyncCleanup(runtime.stop)
        runtime.engine.started = 4000
        runtime.engine.clock = runtime.provisioner.clock = lambda: self.now[0]
        for self.now[0] in (4000, 4300, 4600):
            await runtime.update()
        checkpoint = self.vault.checkpoint

        async def cancel_activation(key, record, **kwargs):
            committed = await checkpoint(key, record, **kwargs)
            if record["phase"] == "active":
                raise asyncio.CancelledError
            return committed

        self.backend.read_ha.side_effect = [AuthenticationFailure(), {"temperature": 20, "humidity": 40}]
        with (
            patch.object(runtime, "_verify_publication"),
            patch.object(self.vault, "checkpoint", cancel_activation),
            self.assertRaises(asyncio.CancelledError),
        ):
            await runtime.resume_device(self.key)
        self.assertEqual(self.vault.record(self.key)["phase"], "active")
        self.assertEqual(runtime.coordinator.data[self.key]["attempts"], [4600])
        self.now[0] += 1
        self.backend.read_ha.side_effect = AuthenticationFailure()
        await runtime.update()
        self.assertEqual(runtime.engine.states[self.key].reason, "repair_rate_limit")
        self.backend.restore_missing.assert_awaited_once()

    async def test_resume_respects_durable_repair_and_onboarding_reservations(self):
        self.record.pop("authorised_boot")
        self.record.update(onboarding_attempts=[100], last_onboarding_attempt=100)
        # The state may include a copy of the original onboarding reservation.
        await self.vault.save_states({self.key: {"attempts": [100, 4000]}})
        _, runtime = await self.make_runtime()
        self.addAsyncCleanup(runtime.stop)
        runtime.engine.clock = runtime.provisioner.clock = lambda: self.now[0]
        self.backend.restore_missing.side_effect = OSError()
        self.now[0] = 4001
        await runtime.resume_device(self.key)
        self.assertEqual(runtime.records[self.key]["error"], "pairing_rate_limit")
        self.backend.restore_missing.assert_not_awaited()
        self.now[0] = 7600
        await runtime.resume_device(self.key)
        self.backend.restore_missing.assert_awaited_once()
        self.assertEqual((await Vault(self.hass).load()).record(self.key)["onboarding_attempts"], [100, 4000, 7600])
        self.now[0] = 11200
        await runtime.resume_device(self.key)
        self.assertEqual(runtime.records[self.key]["error"], "pairing_rate_limit")
        self.backend.restore_missing.assert_awaited_once()
        self.now[0] = WINDOW + 100
        await runtime.resume_device(self.key)
        self.assertEqual(self.backend.restore_missing.await_count, 2)
        self.assertEqual(runtime.engine.states[self.key].attempts, [4000, 7600, self.now[0]])

    async def test_expired_onboarding_attempts_stay_out_of_rolling_diagnostics(self):
        self.record["onboarding_attempts"] = [100, 4000]
        _, runtime = await self.make_runtime(phase="active")
        self.addAsyncCleanup(runtime.stop)
        runtime.engine.clock = lambda: WINDOW + 100
        self.backend.read_ha.side_effect = None
        self.backend.read_ha.return_value = {"temperature": 20, "humidity": 50}
        runtime.engine.verify_publication = AsyncMock()
        await runtime.coordinator.async_refresh()
        status = RecoveryStatus(runtime, self.target)
        self.assertEqual(status.extra_state_attributes["repair_attempts_24h"], 1)
        self.assertEqual((await Vault(self.hass).load()).data["states"][self.key]["attempts"], [4000])

    async def mixed_entry(self):
        self.enable_native_sensor_platform()
        config, _ = await self.prepare_mixed_entry()
        self.record.update(phase="accepted", configured_entry_id=config.entry_id)
        self.record.pop("authorised_boot")
        await self.vault.put(self.key, self.record)
        return config

    async def test_pending_device_survives_offline_peer(self):
        config = await self.mixed_entry()

        async def read(target):
            if target["entry_id"] == self.key:
                return {"temperature": 20, "humidity": 50}
            raise OSError()

        self.backend.read_ha.side_effect = read
        with self.native_network_boundary():
            self.assertTrue(await self.hass.config_entries.async_setup(config.entry_id))
            try:
                self.assertIs(config.state, ConfigEntryState.LOADED)
                runtime = config.runtime_data
                await runtime.startup_refresh()
                self.assertEqual(self.vault.record(self.key)["phase"], "active")
                self.assertEqual(runtime.engine.states[self.key].status, "healthy")
                self.backend.restore_missing.assert_not_awaited()
            finally:
                await self.hass.config_entries.async_unload(config.entry_id)

    async def test_rejected_dedicated_login_after_acceptance_requires_attention_until_verified(self):
        _, runtime = await self.make_runtime(phase="prepared")
        self.addAsyncCleanup(runtime.stop)
        registry = ir.async_get(self.hass)
        for _ in range(2):
            await runtime.inspect_pending(self.key)
            self.assertEqual(runtime.records[self.key]["phase"], "accepted")
            self.assertEqual(
                registry.async_get_issue(DOMAIN, "access_" + self.key).translation_key, "authentication_failed"
            )
        self.backend.restore_missing.assert_awaited_once()
        self.backend.read_ha.side_effect = None
        self.backend.read_ha.return_value = {"temperature": 21, "humidity": 45}
        await runtime.inspect_pending(self.key)
        self.assertIsNone(registry.async_get_issue(DOMAIN, "access_" + self.key))
        self.backend.restore_missing.assert_awaited_once()

    async def test_pending_probe_does_not_report_missing_pairing_as_rejected_access(self):
        config = await self.mixed_entry()
        self.record["phase"] = "prepared"
        await self.vault.put(self.key, self.record)
        self.backend.read_ha.side_effect = AuthenticationFailure()
        with self.native_network_boundary():
            self.assertTrue(await self.hass.config_entries.async_setup(config.entry_id))
            try:
                registry = ir.async_get(self.hass)
                self.assertIsNone(registry.async_get_issue(DOMAIN, "access_" + self.key))
                peer = config.data["device_keys"][1]
                self.assertEqual(
                    registry.async_get_issue(DOMAIN, "access_" + peer).translation_key, "authentication_failed"
                )
            finally:
                await self.hass.config_entries.async_unload(config.entry_id)

    async def test_pending_device_and_active_peer_both_offline_retry_setup(self):
        config = await self.mixed_entry()
        self.backend.read_ha.side_effect = OSError()
        with self.native_network_boundary():
            self.assertFalse(await self.hass.config_entries.async_setup(config.entry_id))
        self.assertIs(config.state, ConfigEntryState.SETUP_RETRY)
        self.assertEqual(self.backend.read_ha.await_count, 2)
        self.backend.restore_missing.assert_not_awaited()

    async def test_pending_safety_failure_cannot_be_retried_by_inspection(self):
        config = await self.mixed_entry()

        async def read(target):
            if target["entry_id"] == self.key:
                raise SafetyFailure()
            raise AuthenticationFailure()

        self.backend.read_ha.side_effect = read
        with self.native_network_boundary():
            self.assertTrue(await self.hass.config_entries.async_setup(config.entry_id))
            try:
                runtime = config.runtime_data
                self.backend.read_ha.reset_mock()
                await runtime.startup_refresh()
                self.assertTrue(runtime.engine.states[self.key].blocked)
                self.assertEqual(self.backend.read_ha.await_count, 1)
                self.backend.restore_missing.assert_not_awaited()
            finally:
                await self.hass.config_entries.async_unload(config.entry_id)

    async def test_already_blocked_pending_device_does_not_count_as_reachable(self):
        config = await self.mixed_entry()
        await self.vault.save_states({self.key: {"status": "blocked", "blocked": True}})
        self.backend.read_ha.side_effect = OSError()
        with self.native_network_boundary():
            self.assertFalse(await self.hass.config_entries.async_setup(config.entry_id))
        self.assertIs(config.state, ConfigEntryState.SETUP_RETRY)
        self.backend.read_ha.assert_awaited_once()
        self.assertNotEqual(self.backend.read_ha.await_args.args[0]["entry_id"], self.key)
        self.backend.restore_missing.assert_not_awaited()

    async def test_malformed_commissioning_flag_cannot_select_a_recovery_path(self):
        self.record["commissioned"] = "false"
        with self.assertRaisesRegex(SafetyFailure, "invalid_persisted_policy"):
            await self.make_runtime()
        self.backend.read_ha.assert_not_awaited()
        self.backend.restore_missing.assert_not_awaited()
