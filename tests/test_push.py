"""Exercise local event delivery and the separate authentication boundary."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.core import CoreState
from custom_components.homepod_sensor_link import events
from custom_components.homepod_sensor_link.engine import (
    AuthenticationFailure,
    IncompleteSample,
    SafetyFailure,
    StreamCheck,
)
import test_recovery
from test_accessory import climate_services
import test_startup_performance as startup

TEMP = (1, 3)
HUM = (1, 5)


class Pairing:
    def __init__(self, activity=True):
        self.is_connected = True
        self.connection = SimpleNamespace(transport=Mock())
        self.services = climate_services()
        for service in self.services[1:]:
            service["characteristics"][0]["perms"].append("ev")
            if not activity:
                service["characteristics"].pop()
        self.list_accessories_and_characteristics = AsyncMock(return_value=[{"aid": 1, "services": self.services}])
        self.connection.put = AsyncMock(return_value=SimpleNamespace(code=204))
        self.get_characteristics = AsyncMock(return_value={TEMP: {"value": 21}, HUM: {"value": 45}})
        self.detach = Mock()
        self.shutdown = AsyncMock(side_effect=self.close)

    def close(self):
        self.connection.transport = None

    def dispatcher_connect(self, callback):
        self.emit = callback
        return self.detach


class StreamTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pairing = Pairing()
        self.factory = self.enterContext(patch.object(events, "IpPairing", return_value=self.pairing))
        self.report = Mock()
        self.current = Mock(return_value=True)
        self.stream = events.EventStream(Mock(), {}, asyncio.Semaphore(1), self.current, self.report)

    async def listen_with_clock(self, tick):
        with patch.object(events.asyncio, "sleep", tick):
            await asyncio.wait_for(self.stream.listen(), 1)

    async def test_racing_snapshot_duplicate_partial_and_stale_transport(self):
        pairing = self.pairing

        def snapshot(keys):
            pairing.emit({TEMP: {"value": 22}})
            return {TEMP: {"value": 20}, HUM: {"value": 45}}

        pairing.get_characteristics.side_effect = snapshot

        async def tick(seconds):
            self.assertEqual({k: r.value for k, r in self.stream.readings.items()}, {"temperature": 22, "humidity": 45})
            humidity_time = self.stream.readings["humidity"].received
            pairing.emit({})
            pairing.emit({TEMP: {"value": 22}, (2, 3): {"value": 11}})
            self.assertIsNone(self.stream.last_event)
            self.report.assert_called_once_with(events.StreamSignal.CONNECTION)
            pairing.emit({TEMP: {"value": 24}})
            self.assertEqual(self.stream.readings["humidity"].received, humidity_time)
            self.report.assert_any_call(events.StreamSignal.TEMPERATURE)
            pairing.emit({HUM: {"value": 47}})
            self.report.assert_any_call(events.StreamSignal.HUMIDITY)
            pairing.connection.transport = Mock()
            pairing.emit({TEMP: {"value": 19}})

        await self.listen_with_clock(tick)
        self.assertEqual({k: r.value for k, r in self.stream.readings.items()}, {"temperature": 24, "humidity": 47})
        pairing.get_characteristics.assert_awaited_once()
        pairing.detach.assert_called_once()
        pairing.shutdown.assert_awaited_once()

    async def test_combined_frame_has_one_timestamp_and_one_status_report(self):
        async def tick(seconds):
            self.report.reset_mock()
            self.pairing.emit({TEMP: {"value": 22}, HUM: {"value": 47}})
            self.assertEqual(
                [call.args[0] for call in self.report.call_args_list],
                [events.StreamSignal.TEMPERATURE, events.StreamSignal.HUMIDITY, events.StreamSignal.STATUS],
            )
            self.assertEqual({r.received for r in self.stream.readings.values()}, {self.stream.last_event})
            self.pairing.is_connected = False

        await self.listen_with_clock(tick)

    async def test_renewal_only_reads_diagnostic_flags(self):
        for activity in (True, False):
            pairing = self.factory.return_value = Pairing(activity)
            checks = 0

            async def tick(seconds):
                nonlocal checks
                checks += 1
                if checks == 3:
                    pairing.is_connected = False

            pairing.get_characteristics.side_effect = [
                {TEMP: {"value": 22}, HUM: {"value": 45}},
                {(1, 4): {"value": False}, (1, 6): {"status": 1}},
                {(1, 4): {"value": False}},
            ]
            with patch.object(events, "RENEW", events.CHECK), patch.object(events.asyncio, "sleep", tick):
                await self.stream.listen()
            self.assertEqual(pairing.connection.put.await_count, 3)
            calls = pairing.get_characteristics.await_args_list
            self.assertEqual(len(calls), 3 if activity else 1)
            for call in calls[1:]:
                self.assertEqual(set(call.args[0]), {(1, 4), (1, 6)})
            if activity:
                self.assertFalse(self.stream.info.temperature_active)
                self.assertIsNone(self.stream.info.humidity_active)
                self.report.assert_any_call(events.StreamSignal.STATUS)

    async def test_duplicate_measurement_address_cannot_subscribe(self):
        rows = self.pairing.services[1]["characteristics"]
        rows.append(dict(rows[0]))
        with self.assertRaises(SafetyFailure):
            await self.stream.listen()
        self.pairing.connection.put.assert_not_awaited()

    async def test_unsupported_rejected_and_connection_swap(self):
        pairing = self.pairing
        pairing.services[1]["characteristics"][0]["perms"].remove("ev")
        with self.assertRaises(ValueError):
            await self.stream.listen()
        pairing.connection.put.assert_not_awaited()
        for response in (SimpleNamespace(code=500), SimpleNamespace(code=207, body=b'{"characteristics":[]}')):
            pairing = self.factory.return_value = Pairing()
            pairing.connection.put.return_value = response
            with self.assertRaises(OSError):
                await self.stream.listen()
            pairing.get_characteristics.assert_not_awaited()
            pairing.detach.assert_called_once()
        pairing = self.factory.return_value = Pairing()

        def replace(keys):
            pairing.connection.transport = Mock()
            return {}

        pairing.get_characteristics.side_effect = replace
        with self.assertRaises(OSError):
            await self.stream.listen()

    async def test_connection_must_be_current_before_and_after_subscription(self):
        self.pairing.is_connected = False
        with self.assertRaises(OSError):
            await self.stream.listen()
        self.pairing.connection.put.assert_not_awaited()

        pairing = self.factory.return_value = Pairing()

        def switch_transport(path, body):
            pairing.connection.transport = Mock()
            return SimpleNamespace(code=204)

        pairing.connection.put.side_effect = switch_transport
        with self.assertRaises(OSError):
            await self.stream.listen()
        pairing.get_characteristics.assert_not_awaited()

    async def test_invalid_events_only_affect_one_field(self):
        for row in ({"value": True}, {"value": float("nan")}, {"status": 1}, {"value": 101}, {}, {"value": -1}):
            pairing = self.factory.return_value = Pairing()

            async def tick(seconds):
                pairing.emit({HUM: row, TEMP: {"value": 25}})
                self.assertEqual({k: r.value for k, r in self.stream.readings.items()}, {"temperature": 25})
                pairing.emit({HUM: row})
                pairing.emit({HUM: {"value": 45}})
                pairing.is_connected = False

            await self.listen_with_clock(tick)
            self.assertEqual(self.stream.value("humidity"), 45)
            pairing.shutdown.assert_awaited_once()
        self.assertIsNotNone(self.stream.last_event)

    async def test_partial_snapshot_repairs_missing_field_only_once(self):
        for mode in ("quiet", "newer", "invalid", "lost", "replaced", "repeated"):
            pairing = self.factory.return_value = Pairing()
            ticks = 0

            def snapshot(requested):
                if len(requested) == 2:
                    pairing.emit({TEMP: {"value": 24}})
                    return {TEMP: {"status": 1}}
                self.assertEqual(requested, [HUM])
                if mode == "repeated":
                    pairing.emit({HUM: {"status": 1}})
                if mode == "replaced":
                    if pairing.get_characteristics.await_count == 3:
                        self.assertNotIn("humidity", self.stream.readings)
                        return {HUM: {"value": 49}}
                    pairing.emit({HUM: {"value": 40}})
                    pairing.emit({HUM: {"status": 1}})
                if mode == "newer":
                    pairing.emit({HUM: {"value": 43}})
                if mode == "lost":
                    pairing.is_connected = False
                return {} if mode == "invalid" else {HUM: {"value": 52}}

            async def tick(seconds):
                nonlocal ticks
                ticks += 1
                if ticks == 3:
                    pairing.is_connected = False

            pairing.get_characteristics.side_effect = snapshot
            await self.listen_with_clock(tick)
            self.assertEqual(pairing.get_characteristics.await_count, 3 if mode == "replaced" else 2)
            self.assertEqual(self.stream.value("temperature"), 24)
            self.assertEqual(self.stream.value("humidity"), {"quiet": 52, "newer": 43, "replaced": 49}.get(mode))

    async def test_stalled_cleanup_cannot_keep_detached_stream_healthy(self):
        closing = asyncio.Event()
        release = asyncio.Event()

        async def shutdown():
            closing.set()
            await release.wait()

        self.pairing.shutdown.side_effect = shutdown
        with patch.object(events, "CHECK", 1), patch.object(events, "RENEW", 1):
            task = asyncio.create_task(self.stream.listen())
            try:
                await asyncio.sleep(0)
                self.assertTrue(self.stream.connected)
                self.pairing.is_connected = False
                await asyncio.wait_for(closing.wait(), 3)
                self.assertFalse(self.stream.connected)
                self.report.assert_called_with(events.StreamSignal.CONNECTION)
            finally:
                release.set()
                await task

    async def test_stalled_shutdown_is_bounded_and_retries(self):
        first = self.pairing
        second = Pairing()
        self.factory.side_effect = [first, second]
        first.shutdown.side_effect = asyncio.Event().wait
        first.connection.put.return_value = SimpleNamespace(code=503)

        async def tick(seconds):
            if self.stream.connected:
                raise asyncio.CancelledError

        with (
            patch.object(events, "SHUTDOWN_TIMEOUT", 0.01),
            patch.object(events.asyncio, "sleep", tick),
            self.assertRaises(asyncio.CancelledError),
        ):
            await asyncio.wait_for(self.stream.run(), 2)
        first.connection.transport.close.assert_called_once()
        second.connection.put.assert_awaited_once()
        second.shutdown.assert_awaited_once()

    async def test_bounded_backoff_then_new_session(self):
        pairing = self.pairing
        transport = pairing.connection.transport
        pairing.shutdown.side_effect = OSError()
        pairing.list_accessories_and_characteristics.side_effect = AuthenticationFailure()
        waits = []

        async def tick(seconds):
            waits.append(seconds)
            if len(waits) == 8:
                self.factory.return_value = Pairing()
            if self.stream.connected:
                self.current.return_value = False
            if len(waits) == 11:
                raise asyncio.CancelledError

        with patch.object(events.asyncio, "sleep", tick), self.assertRaises(asyncio.CancelledError):
            await self.stream.run()
        for delay, limit in zip(waits[:8], (5, 10, 20, 40, 80, 160, 300, 300), strict=True):
            self.assertTrue(limit / 2 <= delay <= limit)
        self.assertTrue(all(0 < wait <= 300 for wait in waits))
        transport.close.assert_called()
        self.factory.return_value.connection.put.assert_awaited_once()
        self.assertFalse(self.stream.connected)

    async def test_diagnostic_failure_does_not_interrupt_events(self):
        self.pairing.get_characteristics.side_effect = [{TEMP: {"value": 21}, HUM: {"value": 45}}, OSError()]

        async def tick(seconds):
            if self.pairing.connection.put.await_count == 2:
                self.assertEqual(self.stream.info.activity, {"temperature_active": None, "humidity_active": None})
                self.pairing.emit({HUM: {"value": 55}})
                self.pairing.is_connected = False

        with patch.object(events, "RENEW", events.CHECK), patch.object(events.asyncio, "sleep", tick):
            await self.stream.listen()
        self.assertEqual(self.stream.value("humidity"), 55)

    async def test_conflict_during_notification_requires_new_snapshot(self):
        async def tick(seconds):
            self.assertEqual(self.stream.value("temperature"), 21)
            self.current.return_value = False
            self.pairing.emit({TEMP: {"value": 29}})
            self.current.return_value = True
            self.pairing.emit({TEMP: {"value": 30}})

        await self.listen_with_clock(tick)
        self.assertFalse(self.stream.connected)
        self.assertEqual(self.stream.value("temperature"), 21)
        self.assertIsNone(self.stream.last_event)
        self.pairing.shutdown.assert_awaited_once()

    async def test_transient_conflict_resumes_and_old_callback_is_inert(self):
        first = self.pairing
        first.shutdown.side_effect = OSError()
        second = Pairing()
        del second.services[0]["characteristics"][0]["iid"]
        self.factory.side_effect = [first, second]

        async def tick(seconds):
            if self.stream.connected and self.factory.call_count == 1:
                self.current.return_value = False
            elif not self.current.return_value and seconds == events.CHECK:
                self.current.return_value = True
            elif self.stream.connected:
                first.emit({TEMP: {"value": 35}})
                self.assertEqual(self.stream.value("temperature"), 21)
                raise asyncio.CancelledError

        with patch.object(events.asyncio, "sleep", tick), self.assertRaises(asyncio.CancelledError):
            await self.stream.run()
        self.assertEqual(self.factory.call_count, 2)
        first.shutdown.assert_awaited_once()
        second.shutdown.assert_awaited_once()


class PushRecoveryTests(unittest.IsolatedAsyncioTestCase):
    setUp = test_recovery.PolicyTests.setUp
    save = test_recovery.PolicyTests.save
    engine = test_recovery.PolicyTests.engine
    advance = test_recovery.PolicyTests.advance

    async def test_alert_after_grace_and_clear_without_repair(self):
        engine = self.engine()
        engine.check_stream = AsyncMock(
            side_effect=[
                StreamCheck.VERIFIED,
                StreamCheck.DISCONNECTED,
                StreamCheck.DISCONNECTED,
                StreamCheck.UNPUBLISHED,
                StreamCheck.VERIFIED,
            ]
        )
        await self.advance(engine, (0, 300))
        state = engine.states[self.target["entry_id"]]
        self.assertEqual(state.reason, "event_stream_unavailable")
        self.notify.assert_not_awaited()
        await self.advance(engine, (600,))
        self.notify.assert_awaited_once_with(self.target, state, False)
        await self.advance(engine, (900,))
        self.assertEqual(state.status, "publication_unavailable")
        await self.advance(engine, (1200,))
        self.notify.assert_awaited_with(self.target, state, True)
        self.assertEqual(state.status, "healthy")
        self.assertEqual(state.auth_failures, 0)
        self.backend.read_ha.assert_not_awaited()
        self.backend.restore_missing.assert_not_awaited()
        self.reload.assert_not_awaited()

    async def test_disabled_recovery_keeps_checkpoint_without_reading_climate(self):
        self.target["recovery"] = False
        engine = self.engine()
        engine.check_stream = AsyncMock(return_value=StreamCheck.VERIFIED)
        state = engine.states[self.target["entry_id"]]
        state.publication_pending = True
        await self.advance(engine, (0, 300))
        self.assertTrue(state.publication_pending)
        self.assertEqual(state.reason, "automatic_recovery_disabled")
        self.assertEqual(engine.check_stream.await_count, 2)
        self.backend.read_ha.assert_not_awaited()
        self.backend.restore_missing.assert_not_awaited()

    async def test_verified_login_breaks_rejection_sequence_before_pending_snapshot(self):
        engine = self.engine()
        engine.check_stream = AsyncMock(
            side_effect=[AuthenticationFailure(), AuthenticationFailure(), StreamCheck.VERIFIED]
        )
        await self.advance(engine, (0, 300))
        state = engine.states[self.target["entry_id"]]
        self.assertEqual(state.auth_failures, 2)
        state.publication_pending = True
        self.backend.read_ha.side_effect = AuthenticationFailure()
        await self.advance(engine, (600,))
        self.assertEqual(state.auth_failures, 1)
        self.assertEqual(state.auth_since, 600)
        self.assertTrue(state.publication_pending)
        self.backend.restore_missing.assert_not_awaited()

    async def test_three_fresh_rejections_require_new_post_repair_snapshot(self):
        engine = self.engine()
        engine.check_stream = AsyncMock(side_effect=AuthenticationFailure())
        await self.advance(engine)
        self.backend.restore_missing.assert_awaited_once_with(self.target)
        self.backend.read_ha.assert_awaited_once_with(self.target)
        self.reload.assert_awaited_once_with(self.target)
        self.assertEqual(engine.states[self.target["entry_id"]].repairs, 1)


class PushRuntimeTests(startup.StartupFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.enable_native_sensor_platform()
        self.config = await self.prepare_entry()

    @asynccontextmanager
    async def loaded_runtime(self, factory):
        with self.native_network_boundary(), patch.object(events, "IpPairing", factory):
            self.assertTrue(await self.hass.config_entries.async_setup(self.config.entry_id))
            try:
                yield self.config.runtime_data
            finally:
                await self.hass.config_entries.async_unload(self.config.entry_id)

    async def start_streams(self, runtime):
        runtime.start_events()
        await runtime.startup_refresh()
        await asyncio.sleep(0)
        await self.hass.async_block_till_done()

    async def test_listener_can_publish_while_preflight_peer_is_stalled(self):
        peer = await self.add_active_peer(self.config, "synthetic-stalled")
        release = asyncio.Event()
        pairing = Pairing()

        async def read(target):
            if target["entry_id"] == peer["entry_id"]:
                await release.wait()
                raise OSError
            return {"temperature": 21, "humidity": 45}

        self.backend.read_ha.side_effect = read
        self.backend.session = Mock(return_value=AsyncMock())
        async with self.loaded_runtime(Mock(return_value=pairing)) as runtime:
            runtime.start_events()
            refresh = asyncio.create_task(runtime.startup_refresh())
            try:
                await asyncio.sleep(0)
                self.assertFalse(runtime.preflight_task.done())
                self.assertTrue(runtime.streams[self.key].connected)
                pairing.emit({TEMP: {"value": 24}})
                await asyncio.sleep(0)
                entity = runtime.entities[self.key]["temperature"]
                self.assertEqual(float(self.hass.states.get(entity).state), 24)
                self.assertNotIn(peer["entry_id"], runtime.streams)
            finally:
                release.set()
                await asyncio.wait_for(refresh, 2)
            pairing.connection.put.assert_awaited_once()
            self.assertEqual(runtime.engine.states[self.key].status, "healthy")

    async def test_partial_startup_sample_allows_working_sensor_to_subscribe(self):
        self.backend.read_ha.side_effect = IncompleteSample()
        pairing = Pairing()
        pairing.get_characteristics.return_value = {TEMP: {"value": 23}, HUM: {"status": -70402}}
        async with self.loaded_runtime(Mock(return_value=pairing)) as runtime:
            await self.start_streams(runtime)
            ids = runtime.entities[self.key]
            self.assertEqual(float(self.hass.states.get(ids["temperature"]).state), 23)
            self.assertEqual(self.hass.states.get(ids["humidity"]).state, "unavailable")
            self.backend.read_ha.reset_mock()
            self.backend.session = Mock(return_value=AsyncMock())
            await runtime.coordinator.async_refresh()
            self.assertEqual(runtime.engine.states[self.key].status, "publication_unavailable")
            pairing.emit({HUM: {"value": 44}})
            await self.hass.async_block_till_done()
            await runtime.coordinator.async_refresh()
            self.assertEqual(runtime.engine.states[self.key].status, "healthy")
            self.assertEqual(float(self.hass.states.get(ids["humidity"]).state), 44)
            self.backend.read_ha.assert_not_awaited()
            self.backend.restore_missing.assert_not_awaited()

    async def test_live_entities_and_authentication_are_independent(self):
        pairing = Pairing()
        factory = Mock(return_value=pairing)
        async with self.loaded_runtime(factory) as runtime:
            await self.start_streams(runtime)
            stream = runtime.streams[self.key]
            self.assertTrue(stream.connected)
            runtime.sync_events()
            self.assertEqual(factory.call_count, 1)
            entities = runtime.entities[self.key]

            def state(kind):
                return self.hass.states.get(entities[kind])

            before = runtime.engine.snapshot()
            old = state("humidity").last_reported
            with patch.object(runtime.store, "async_save", AsyncMock()) as save:
                pairing.emit({TEMP: {"value": 22}})
                await self.hass.async_block_till_done()
                self.assertEqual(float(state("temperature").state), 22)
                self.assertEqual(state("humidity").last_reported, old)
                self.assertEqual(before, runtime.engine.snapshot())
                save.assert_not_awaited()
            stream.report(events.StreamSignal.STATUS)
            stream.connected = False
            stream.report(events.StreamSignal.CONNECTION)
            self.assertEqual(state("humidity").state, "unavailable")
            timer = runtime.connections.pending[self.key]
            stream.connected = True
            stream.report(events.StreamSignal.CONNECTION)
            self.assertTrue(timer.cancelled())
            stream.connected = False
            stream.report(events.StreamSignal.CONNECTION)
            runtime.engine.states[self.key].reason = "discovery_or_read_failed"
            stream.connected = True
            stream.report(events.StreamSignal.CONNECTION)
            self.assertNotIn(self.key, runtime.connections.pending)
            self.assertEqual(runtime.engine.states[self.key].reason, "discovery_or_read_failed")
            runtime.engine.states[self.key].status = "unreachable"
            runtime._check_completed(self.key)
            self.assertNotIn(self.key, runtime.connections.pending)
            self.assertEqual(float(state("humidity").state), 45)
            runtime._expiry[self.key].cancel()
            runtime._expire_reading(self.key)
            self.assertIsNone(runtime.fresh_reading(self.key))
            self.backend.session = Mock(return_value=AsyncMock())
            self.backend.read_ha.reset_mock()
            last_report = state("temperature").last_reported
            await runtime.coordinator.async_refresh()
            self.assertEqual(state("temperature").last_reported, last_report)
            self.assertEqual(runtime.engine.states[self.key].status, "healthy")
            self.assertEqual(float(state("humidity").state), 45)
            removed = entities.pop("temperature")
            self.assertEqual(await runtime._check_stream(self.target), StreamCheck.UNPUBLISHED)
            runtime.engine.states[self.key].publication_pending = True
            for _ in range(2):
                await runtime.coordinator.async_refresh()
                self.assertEqual(runtime.engine.states[self.key].status, "publication_unavailable")
                self.assertIs(runtime.streams[self.key], stream)
            entities["temperature"] = removed

            async def delayed_read(target):
                await asyncio.gather(stream.task, return_exceptions=True)
                runtime.sync_events()
                await asyncio.sleep(0)
                self.assertNotIn(self.key, runtime.streams)
                return {"temperature": 18, "humidity": 39}

            self.backend.read_ha.side_effect = delayed_read
            self.backend.read_ha.assert_not_awaited()
            await runtime.coordinator.async_refresh()
            self.backend.read_ha.assert_awaited_once()
            await asyncio.gather(stream.task, return_exceptions=True)
            await asyncio.sleep(0)
            stream = runtime.streams[self.key]
            self.assertFalse(runtime.engine.states[self.key].publication_pending)
            self.backend.read_ha.assert_awaited_once()
            self.backend.session.return_value.__aenter__.side_effect = AuthenticationFailure()
            await runtime.coordinator.async_refresh()
            self.assertEqual(runtime.engine.states[self.key].auth_failures, 1)
            self.backend.restore_missing.assert_not_awaited()
            self.hass.state = CoreState.stopping
            runtime.sync_events()
            self.assertNotIn(self.key, runtime.streams)
            self.hass.state = CoreState.running
            runtime.records[self.key]["cancelled"] = True
            runtime.sync_events()
            stream.report(events.StreamSignal.CONNECTION)
            await asyncio.sleep(0)
            self.assertFalse(runtime.streams)
            self.assertEqual(pairing.detach.call_count, 2)
            self.assertEqual(pairing.shutdown.await_count, 2)

    async def test_four_streams_rebind_one_endpoint_and_publish_with_missing_humidity_id(self):
        for index in range(3):
            await self.add_active_peer(self.config, f"synthetic-peer-{index}")
        listeners = {}
        release = asyncio.Event()
        waiting = asyncio.Event()

        async def subscribe(path, body):
            waiting.set()
            await release.wait()
            return SimpleNamespace(code=204)

        def new_session(controller, data):
            pairing = Pairing()
            if data.get("AccessoryIP") == "192.0.2.3":
                pairing.connection.put.side_effect = subscribe
            listeners[data["iOSPairingId"]] = pairing
            return pairing

        async with self.loaded_runtime(new_session) as runtime:
            ids = runtime.entities[self.key]
            humidity_id = ids.pop("humidity")
            await self.start_streams(runtime)
            self.assertEqual(len(runtime.streams), 4)
            others = {k: v for k, v in runtime.streams.items() if k != self.key}
            original = listeners[self.target["ha_id"]]
            original.emit({TEMP: {"value": 27}})
            await self.hass.async_block_till_done()
            self.assertEqual(float(self.hass.states.get(ids["temperature"]).state), 27)
            self.assertTrue(all(s.value("temperature") == 21 for s in others.values()))
            ids["humidity"] = humidity_id
            self.backend.read_ha.reset_mock()
            self.backend.session = Mock(return_value=AsyncMock())
            await runtime.coordinator.async_refresh()

            await asyncio.sleep(0)
            initial = runtime.streams[self.key]
            original = listeners[self.target["ha_id"]]

            async def move():
                runtime.records[self.key]["target"]["pairing"]["AccessoryIP"] = "192.0.2.3"

            self.backend.read_ha.reset_mock()
            self.backend.session.return_value.__aenter__.side_effect = move
            await runtime.coordinator.async_refresh()
            await asyncio.wait_for(waiting.wait(), 2)
            for entity_id in ids.values():
                self.assertEqual(self.hass.states.get(entity_id).state, "unavailable")
            release.set()
            await asyncio.gather(initial.task, return_exceptions=True)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertIsNot(initial, runtime.streams[self.key])
            self.assertTrue(runtime.streams[self.key].connected)
            self.assertTrue(all(runtime.streams[k] is v for k, v in others.items()))
            original.shutdown.assert_awaited_once()
            self.backend.read_ha.assert_not_awaited()
