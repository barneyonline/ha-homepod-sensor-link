"""Quality behavior through HA services, entity publication, Repairs and reauth."""

import asyncio
from copy import deepcopy
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.helpers import issue_registry as ir
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CoreState

from custom_components.homepod_sensor_link import sensor
from custom_components.homepod_sensor_link.config_flow import HomePodSensorLinkFlow
from custom_components.homepod_sensor_link.audit import AuditResult
from custom_components.homepod_sensor_link.credentials import DOMAIN, public_targets
from custom_components.homepod_sensor_link.engine import AuthenticationFailure, DeviceState
from custom_components.homepod_sensor_link.provisioning import make_owned
import test_onboarding_v2 as fixtures
from test_recovery import fixture


class QualityLifecycleTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.OnboardingTests.asyncSetUp
    asyncTearDown = fixtures.OnboardingTests.asyncTearDown
    make_runtime = fixtures.OnboardingTests.make_runtime
    flow_environment = fixtures.OnboardingTests.flow_environment
    finish_flow = fixtures.OnboardingTests.finish_flow

    def flow(self, config, source="reauth"):
        flow = HomePodSensorLinkFlow()
        flow.hass, flow.flow_id, flow.handler = self.hass, "flow", DOMAIN
        flow.context = {"source": source, "entry_id": config.entry_id}
        return flow

    async def test_add_to_loaded_entry_publishes_first_readings_without_waiting_for_poll(self):
        config, runtime = await self.make_runtime(phase="active")
        platform = fixtures.sensor_platform(self.hass, config)
        other = fixture(1)[0]
        target = make_owned(
            other["accessory_id"], other["accessory_key"], {"AccessoryIP": "192.0.2.2", "AccessoryPort": 12345}
        )
        target.update(source=self.source, recovery=False)
        key = target["entry_id"]
        await self.vault.put(key, {**self.record, "target": target, "phase": "prepared"})
        data = {
            "device_keys": [self.key, key],
            "pins": {t["entry_id"]: public_targets([t])[0] for t in (self.target, target)},
        }

        async def read(candidate):
            if candidate["entry_id"] == key and not self.backend.restore_missing.await_count:
                raise AuthenticationFailure()
            return {"temperature": 22.5, "humidity": 48}

        async def restore(candidate):
            self.assertEqual(candidate["entry_id"], key)
            self.assertIn(key, config.data["device_keys"])
            journal = self.vault.record(key)
            self.assertEqual(journal["phase"], "write_uncertain")
            self.assertEqual(journal["configured_entry_id"], config.entry_id)
            return True

        def add_entities(entities):
            self.hass.async_create_task(platform.async_add_entities(entities))

        self.backend.read_ha.side_effect = read
        self.backend.restore_missing.side_effect = restore
        try:
            await sensor.async_setup_entry(self.hass, config, add_entities)
            await runtime.accept_inventory(data)
            async with asyncio.timeout(5):
                await self.hass.async_block_till_done(wait_background_tasks=True)

            self.backend.restore_missing.assert_awaited_once()
            self.assertEqual([call.args[0]["entry_id"] for call in self.backend.read_ha.await_args_list], [key, key])
            self.assertEqual(self.vault.record(key)["phase"], "active")
            for kind, value in (("temperature", "22.5"), ("humidity", "48")):
                self.assertEqual(self.hass.states.get(runtime.entities[key][kind]).state, value)
            self.backend.read_ha.reset_mock()
            await runtime.accept_inventory(data)
            await self.hass.async_block_till_done(wait_background_tasks=True)
            self.backend.read_ha.assert_not_awaited()
        finally:
            await platform.async_reset()
            await runtime.stop()

    async def test_adding_selected_devices_creates_entities_without_reloading_ready_peers(self):
        config, runtime = await self.make_runtime()
        add = Mock()
        unload = []
        try:
            with patch.object(ConfigEntry, "async_on_unload", side_effect=unload.append):
                await sensor.async_setup_entry(self.hass, config, add)
            self.assertEqual(len(add.call_args.args[0]), 3)
            other = fixture(1)[0]
            target = make_owned(
                other["accessory_id"], other["accessory_key"], {"AccessoryIP": "192.0.2.2", "AccessoryPort": 12345}
            )
            target.update(source=self.source, recovery=True)
            key = target["entry_id"]
            await self.vault.put(key, {"target": target, "name": "New pending device", "phase": "prepared"})
            runtime.engine.clock = lambda: 30
            runtime.engine.states[self.key].attempts = [10]
            data = {
                "device_keys": [self.key, key],
                "pins": {t["entry_id"]: public_targets([t])[0] for t in (self.target, target)},
                "admin_pins": {},
            }
            with patch.object(self.hass.config_entries, "async_schedule_reload") as reload:
                await runtime.accept_inventory(data)
                reload.assert_not_called()
            self.assertEqual(add.call_count, 2)
            self.assertEqual(len(add.call_args.args[0]), 3)
            self.assertEqual(runtime.engine.states[self.key].attempts, [10])
            runtime.coordinator.async_set_updated_data(runtime.engine.snapshot())
            self.assertEqual(add.call_count, 2)
            pending = {
                "target": {"entry_id": "incomplete", "accessory_id": "incomplete", "owned": True},
                "name": "Pending",
                "phase": "needs_credentials",
            }
            await self.vault.put("incomplete", pending)
            data["device_keys"].append("incomplete")
            await runtime.accept_inventory(data)
            self.assertNotIn("incomplete", [target["entry_id"] for target in runtime.engine.targets])
            changed = deepcopy(self.record)
            changed["target"]["ha_key"] = "invalid"
            await self.vault.put(self.key, changed)
            await runtime.accept_inventory(data)
            self.assertEqual(runtime.records[self.key]["phase"], "blocked")
        finally:
            for cancel in unload:
                cancel()
            await runtime.stop()

    async def test_prepared_credentials_start_first_check_for_an_existing_placeholder(self):
        await self.assert_accept_inventory_schedules_first_check("needs_credentials", cancelled=False)

    async def test_reauthorizing_a_cancelled_prepared_device_starts_its_first_check(self):
        await self.assert_accept_inventory_schedules_first_check("prepared", cancelled=True)

    async def assert_accept_inventory_schedules_first_check(self, phase, *, cancelled):
        self.record["cancelled"] = cancelled
        config, runtime = await self.make_runtime(phase=phase)
        try:
            await self.vault.put(self.key, {**self.record, "phase": "prepared", "cancelled": False})
            with patch.object(runtime, "_check_new_devices", AsyncMock()) as check:
                await runtime.accept_inventory(dict(config.data))
                await self.hass.async_block_till_done(wait_background_tasks=True)
                check.assert_awaited_once_with({self.key})
        finally:
            await runtime.stop()

    async def test_initial_check_reports_failures_only_while_runtime_is_available(self):
        config, runtime = await self.make_runtime()

        async def stop(_check):
            await runtime.stop()

        try:
            self.hass.state = CoreState.not_running
            with patch.object(runtime.engine, "check_all", AsyncMock(side_effect=OSError())) as check:
                await runtime._check_new_devices({self.key})
                check.assert_not_awaited()
                self.hass.state = CoreState.running
                await runtime._check_new_devices({self.key})
                check.assert_awaited_once()
            issue = ir.async_get(self.hass).async_get_issue(DOMAIN, "checks_unavailable")
            self.assertEqual(issue.config_entry_id, config.entry_id)
            with (
                patch.object(runtime.engine, "check_all", AsyncMock(side_effect=stop)),
                patch.object(runtime, "_publish_inventory") as publish,
            ):
                await runtime._check_new_devices({self.key})
                publish.assert_not_called()
        finally:
            await runtime.stop()

    async def test_repairs_survive_unload_and_clear_on_recovery_or_device_removal(self):
        config, runtime = await self.make_runtime()
        state = DeviceState(status="blocked", reason="identity_validation_failed")
        try:
            await runtime.notify(self.target, state, False)
            registry = ir.async_get(self.hass)
            issue = registry.async_get_issue(DOMAIN, "access_" + self.key)
            self.assertIsNotNone(issue)
            self.assertEqual(issue.config_entry_id, config.entry_id)
            self.assertEqual(issue.translation_key, "sensor_access")
            self.assertEqual(issue.severity, ir.IssueSeverity.ERROR)
            self.assertFalse(issue.is_fixable)
            await runtime.stop()
            self.assertIsNotNone(registry.async_get_issue(DOMAIN, "access_" + self.key))
            state.status = "healthy"
            await runtime.notify(self.target, state, True)
            self.assertIsNone(registry.async_get_issue(DOMAIN, "access_" + self.key))
            state.recovery_status = "rejected"
            with patch.object(ConfigEntry, "async_start_reauth") as start:
                await runtime.notify_access(self.target, AuditResult.REJECTED)
                start.assert_called_once_with(self.hass)
            self.assertIsNotNone(registry.async_get_issue(DOMAIN, "administrator_" + self.key))
            state.recovery_status = "verified"
            await runtime.notify_access(self.target, AuditResult.VERIFIED)
            self.assertIsNone(registry.async_get_issue(DOMAIN, "administrator_" + self.key))
            state.status = "unreachable"
            await runtime.notify(self.target, state, False)
            await runtime.remove_device(self.key)
            self.assertIsNone(registry.async_get_issue(DOMAIN, "access_" + self.key))
        finally:
            await runtime.stop()

    async def test_reauthentication_reuses_both_pins_and_does_not_reset_recovery_history(self):
        config, runtime = await self.make_runtime()
        runtime.records[self.key].update(phase="active", commissioned=True)
        await self.vault.put(self.key, runtime.records[self.key])
        runtime.engine.clock = lambda: 30
        runtime.engine.states[self.key].attempts = [10, 20]
        try:
            flow = self.flow(config)
            self.assertEqual((await flow.async_step_reauth({}))["step_id"], "reauth_confirm")
            self.assertEqual((await flow.async_step_reauth_confirm())["reason"], "local_admin_required")
            async with self.flow_environment() as backend:
                self.assertEqual((await flow.async_step_reauth_confirm({}))["step_id"], "credentials")
                result = await self.finish_flow(
                    flow, await flow.async_step_credential_export({"credential_export": json.dumps(self.export)})
                )
                self.assertEqual(result["reason"], "reauth_successful")
                backend.restore_missing.assert_not_called()
            record = self.vault.records()[self.key]
            self.assertEqual(record["target"]["ha_id"], self.target["ha_id"])
            self.assertEqual(record["source_pin"], self.record["source_pin"])
            self.assertEqual(runtime.engine.states[self.key].attempts, [10, 20])
            runtime.records[self.key]["target"]["recovery"] = False
            runtime.records[self.key]["phase"] = "active"
            await self.vault.put(self.key, runtime.records[self.key])
            async with self.flow_environment():
                self.assertEqual(
                    (await self.flow(config).async_step_reauth_confirm({}))["reason"], "reauth_not_required"
                )
        finally:
            await runtime.stop()

    async def test_reauthentication_failure_is_not_success_when_entry_is_unloaded(self):
        config, runtime = await self.make_runtime()
        try:
            record = self.vault.records()[self.key]
            record["phase"] = "needs_credentials"
            await self.vault.put(self.key, record)
            for stopped in (False, True):
                runtime.stopped = stopped
                flow = self.flow(config)
                async with self.flow_environment():
                    await flow.async_step_reauth_confirm({})
                    flow._task = self.hass.loop.create_future()
                    flow._task.set_result([self.key])
                    self.assertEqual((await flow.async_step_finish())["reason"], "verification_failed")
        finally:
            await runtime.stop()

    async def test_reauthentication_uses_configured_record_even_with_a_later_pending_duplicate(self):
        config, runtime = await self.make_runtime()
        duplicate_key = "unconfigured-device"
        duplicate = deepcopy(self.vault.record(self.key))
        duplicate["target"]["entry_id"] = duplicate_key
        duplicate["target"]["accessory_id"] = duplicate["target"]["accessory_id"].upper()
        duplicate["phase"] = "prepared"
        await self.vault.put(duplicate_key, duplicate)
        try:
            for error, reason in ((OSError(), "verification_failed"), (None, "reauth_successful")):
                with self.subTest(reason=reason):
                    flow = self.flow(config)
                    async with self.flow_environment() as backend:
                        backend.read_ha.side_effect = error
                        await flow.async_step_reauth_confirm({})
                        result = await self.finish_flow(
                            flow,
                            await flow.async_step_credential_export({"credential_export": json.dumps(self.export)}),
                        )
                        backend.read_ha.assert_awaited_once()
                        self.assertEqual(backend.read_ha.await_args.args[0]["entry_id"], self.key)
                    self.assertEqual(result["reason"], reason)
                    self.assertEqual(config.data["device_keys"], [self.key])
                    self.assertEqual(self.vault.record(duplicate_key), duplicate)
        finally:
            await runtime.stop()

    async def test_removal_during_reauthentication_does_not_restore_the_removed_record(self):
        for error in (None, OSError()):
            with self.subTest(probe_fails=error is not None):
                config, runtime = await self.make_runtime()
                started, resume = asyncio.Event(), asyncio.Event()

                async def read(target, *, source):
                    started.set()
                    await resume.wait()
                    if error:
                        raise error
                    return {"temperature": 22, "humidity": 45}

                try:
                    async with self.flow_environment() as backend:
                        backend.read_ha.side_effect = read
                        flow = self.flow(config)
                        await flow.async_step_reauth_confirm({})
                        progress = await flow.async_step_credential_export(
                            {"credential_export": json.dumps(self.export)}
                        )
                        try:
                            await asyncio.wait_for(started.wait(), 1)
                            await runtime.remove_device(self.key)
                        finally:
                            resume.set()
                        result = await self.finish_flow(flow, progress)
                    self.assertEqual(result["reason"], "verification_failed")
                    self.assertEqual(config.data["device_keys"], [])
                    self.assertNotIn(self.key, self.vault.records())
                finally:
                    await runtime.stop()

    async def test_reauthentication_does_not_rebind_to_an_orphan_removed_before_import(self):
        config, runtime = await self.make_runtime()
        orphan = self.vault.record(self.key)
        orphan["target"]["entry_id"] = "unconfigured"
        await self.vault.put("unconfigured", orphan)
        try:
            async with self.flow_environment() as backend:
                flow = self.flow(config)
                await flow.async_step_reauth_confirm({})
                await runtime.remove_device(self.key)
                result = await self.finish_flow(
                    flow, await flow.async_step_credential_export({"credential_export": json.dumps(self.export)})
                )
                backend.read_ha.assert_not_awaited()
            self.assertEqual(result["reason"], "verification_failed")
            self.assertEqual(config.data["device_keys"], [])
            self.assertEqual(self.vault.records(), {"unconfigured": orphan})
        finally:
            await runtime.stop()

    async def test_airplay_name_write_waits_for_credential_preparation_to_finish(self):
        config, runtime = await self.make_runtime(phase="active")
        verifying, resume = asyncio.Event(), asyncio.Event()

        async def inspect(_target):
            verifying.set()
            await resume.wait()
            return {"recovery_admin_verified": True}

        try:
            async with self.flow_environment() as backend:
                backend.inspect_recovery.side_effect = inspect
                flow = self.flow(config)
                await flow.async_step_reauth_confirm({})
                progress = await flow.async_step_credential_export({"credential_export": json.dumps(self.export)})
                try:
                    await asyncio.wait_for(verifying.wait(), 1)
                    self.assertFalse(await self.vault.rename_many({self.key: "Verified Test Room"}))
                finally:
                    resume.set()
                    result = await self.finish_flow(flow, progress)
                self.assertEqual(result["reason"], "reauth_successful")
                self.assertTrue(await self.vault.rename_many({self.key: "Verified Test Room"}))
        finally:
            await runtime.stop()

    async def test_removal_while_recording_verification_failure_wins(self):
        config, runtime = await self.make_runtime(phase="needs_credentials")
        put = self.vault.put

        async def remove_before_put(key, record, **kwargs):
            await runtime.remove_device(key)
            return await put(key, record, **kwargs)

        try:
            async with self.flow_environment() as backend:
                backend.read_ha.side_effect = OSError()
                # Only manual setup records a resumable verification failure.
                flow = self.flow(config, "reconfigure")
                identifier = self.target["accessory_id"]
                flow._selected = flow._recovery_ids = [identifier]
                flow._discovered = {identifier: {"name": "Disposable HomePod"}}
                with patch.object(self.vault, "put", side_effect=remove_before_put) as save_failure:
                    result = await self.finish_flow(
                        flow,
                        await flow.async_step_credential_manual(
                            {
                                "controller_id": self.source["iOSPairingId"],
                                "controller_private_key": self.source["iOSDeviceLTSK"],
                            }
                        ),
                    )
                    save_failure.assert_awaited_once()
            self.assertEqual(result["reason"], "verification_failed")
            self.assertEqual(config.data["device_keys"], [])
            self.assertNotIn(self.key, self.vault.records())
        finally:
            await runtime.stop()

    async def test_reauth_failure_cannot_replace_a_newer_vault_checkpoint(self):
        config, runtime = await self.make_runtime(phase="needs_credentials")
        latest = {**self.vault.record(self.key), "phase": "write_uncertain", "onboarding_attempts": [900]}

        async def checkpoint_before_failure(*args, **kwargs):
            await self.vault.put(self.key, latest)
            raise OSError()

        try:
            async with self.flow_environment() as backend:
                backend.read_ha.side_effect = checkpoint_before_failure
                flow = self.flow(config)
                await flow.async_step_reauth_confirm({})
                result = await self.finish_flow(
                    flow, await flow.async_step_credential_export({"credential_export": json.dumps(self.export)})
                )
                backend.read_ha.assert_awaited_once()
            self.assertEqual(result["reason"], "verification_failed")
            self.assertEqual(self.vault.record(self.key), latest)
        finally:
            await runtime.stop()

    async def test_reauth_probe_failure_cannot_mark_a_device_disabled_during_probe(self):
        config, runtime = await self.make_runtime(phase="active")
        try:
            async with self.flow_environment() as backend:
                flow = self.flow(config)
                await flow.async_step_reauth_confirm({})

                async def read(*args, **kwargs):
                    self.assertTrue(await runtime.set_recovery(self.key, False))
                    raise OSError()

                backend.read_ha.side_effect = read
                result = await self.finish_flow(
                    flow, await flow.async_step_credential_export({"credential_export": json.dumps(self.export)})
                )
                self.assertEqual(result["reason"], "verification_failed")
            record = self.vault.record(self.key)
            self.assertFalse(record["target"]["recovery"])
            self.assertIsNone(record.get("error"))
        finally:
            await runtime.stop()

    async def test_reauthentication_decides_eligibility_from_accepted_records(self):
        config, runtime = await self.make_runtime()
        try:
            peer = make_owned("disposable-peer", self.target["accessory_key"], {})
            peer["source"] = self.source
            peer_key = peer["entry_id"]
            await self.vault.put(peer_key, {**self.record, "target": peer, "phase": "verified"})
            self.hass.config_entries.async_update_entry(
                config, data={**config.data, "device_keys": [self.key, peer_key]}
            )
            async with self.flow_environment():
                flow = self.flow(config)
                await flow.async_step_reauth_confirm({})
                self.assertTrue(await runtime.set_recovery(self.key, False))
                flow._task = self.hass.loop.create_future()
                flow._task.set_result([peer_key])
                async with runtime.engine.lock:
                    enabled = asyncio.create_task(runtime.set_recovery(self.key, True))
                    await asyncio.sleep(0)
                    finish = asyncio.create_task(flow.async_step_finish())
                    await asyncio.sleep(0)
                self.assertTrue(await enabled)
                self.assertEqual((await finish)["reason"], "reauth_partial")
                self.assertTrue(runtime.records[self.key]["target"]["recovery"])
        finally:
            await runtime.stop()

    async def test_reauthentication_checks_every_still_applicable_selection(self):
        config, runtime = await self.make_runtime(phase="active")
        try:
            peer = make_owned("disposable-peer", self.target["accessory_key"], {})
            peer["source"] = self.source
            peer_key = peer["entry_id"]
            await self.vault.put(peer_key, {**self.record, "target": peer, "phase": "verified"})
            self.hass.config_entries.async_update_entry(
                config, data={**config.data, "device_keys": [self.key, peer_key]}
            )
            async with self.flow_environment():
                for disabled, reason in ((False, "reauth_partial"), (True, "reauth_successful")):
                    flow = self.flow(config)
                    await flow.async_step_reauth_confirm({})
                    first = self.vault.record(self.key)
                    if disabled:
                        first["phase"] = "active"
                        first["target"]["recovery"] = False
                        first["target"].pop("source")
                    else:
                        first["phase"] = "needs_credentials"
                    await self.vault.put(self.key, first)
                    flow._task = self.hass.loop.create_future()
                    flow._task.set_result([peer_key])
                    result = await flow.async_step_finish()
                    self.assertEqual(result["reason"], reason)
                    self.assertEqual(self.vault.record(self.key), first)
        finally:
            await runtime.stop()

    async def test_open_reauthentication_does_not_reenable_recovery_after_disable(self):
        config, runtime = await self.make_runtime(phase="active")
        try:
            async with self.flow_environment() as backend:
                flow = self.flow(config)
                await flow.async_step_reauth_confirm({})
                self.assertTrue(await runtime.set_recovery(self.key, False))
                result = await self.finish_flow(
                    flow, await flow.async_step_credential_export({"credential_export": json.dumps(self.export)})
                )
                self.assertEqual(result["reason"], "verification_failed")
                backend.inspect_recovery.assert_not_awaited()
            record = self.vault.record(self.key)
            self.assertFalse(record["target"]["recovery"])
            self.assertNotIn("source", record["target"])
        finally:
            await runtime.stop()

    async def test_finish_rejects_missing_or_duplicate_device_records(self):
        config, runtime = await self.make_runtime()
        duplicate = self.vault.record(self.key)
        duplicate["target"]["entry_id"] = "duplicate"
        await self.vault.put("duplicate", duplicate)
        before = config.data
        try:
            for key in ("missing", "duplicate"):
                with self.subTest(key=key):
                    flow = self.flow(config)
                    flow._task = self.hass.loop.create_future()
                    flow._task.set_result([key])
                    async with self.flow_environment():
                        self.assertEqual((await flow.async_step_finish())["reason"], "verification_failed")
                    self.assertIs(config.data, before)
        finally:
            await runtime.stop()

    async def test_reconfigure_cannot_erase_public_or_administrator_pins_from_incomplete_storage(self):
        config, runtime = await self.make_runtime()
        try:
            for field in ("ha_key", "source_pin"):
                record = self.vault.records()[self.key]
                if field == "ha_key":
                    original = record["target"].pop(field)
                else:
                    original = record.pop(field)
                    self.hass.config_entries.async_update_entry(
                        config, data={**config.data, "admin_pins": {self.key: original}}
                    )
                await self.vault.put(self.key, record)
                flow = self.flow(config, "reconfigure")
                flow._task = self.hass.loop.create_future()
                flow._task.set_result([self.key])
                async with self.flow_environment():
                    self.assertEqual((await flow.async_step_finish())["reason"], "verification_failed")
                if field == "ha_key":
                    record["target"][field] = original
                else:
                    record[field] = original
                await self.vault.put(self.key, record)
        finally:
            await runtime.stop()
