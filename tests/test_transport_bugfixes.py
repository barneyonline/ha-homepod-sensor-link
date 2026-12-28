"""Transport regressions using real aiohomekit parsing and no network I/O."""

import asyncio
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from aiohomekit.characteristic_cache import CharacteristicCacheMemory
from aiohomekit.controller.ip import IpController
from aiohomekit.controller.ip.connection import SecureHomeKitConnection
from aiohomekit.controller.ip.pairing import IpPairing, TLV
from aiohomekit.uuid import normalize_uuid

from custom_components.homepod_sensor_link.audit import AuditResult, RecoveryAudit
from custom_components.homepod_sensor_link.backend import HomeKitBackend
from custom_components.homepod_sensor_link.engine import RecoveryEngine, SafetyFailure
from test_recovery import fixture


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.target, entry = fixture()
        entry.data.update(AccessoryIP="192.0.2.1", AccessoryPort=12345)
        self.controller = IpController(CharacteristicCacheMemory(), None)
        self.backend = HomeKitBackend(self.controller, None)

    async def test_list_pairings_denial_requires_clean_shutdown_for_reauth(self):
        notify = AsyncMock()
        engine = RecoveryEngine([self.target], self.backend, AsyncMock(), AsyncMock(), AsyncMock(), lambda: 0)
        audit = RecoveryAudit(engine, self.backend, AsyncMock(), notify, lambda: 0)
        reply = [(TLV.kTLVType_State, TLV.M2), (TLV.kTLVType_Error, TLV.kTLVError_Authentication)]
        state = engine.states[self.target["entry_id"]]
        with (
            patch.object(IpPairing, "_ensure_connected", AsyncMock()),
            patch.object(SecureHomeKitConnection, "post_tlv", AsyncMock(return_value=reply)),
            patch.object(IpPairing, "add_pairing", AsyncMock()) as add,
        ):
            await audit.check()
            self.assertEqual((state.recovery_status, state.recovery_error), ("rejected", "UnpairedError"))
            notify.assert_awaited_once_with(self.target, AuditResult.REJECTED)
            with patch.object(IpPairing, "shutdown", AsyncMock(side_effect=OSError())):
                await audit.check(force=True)
            self.assertEqual((state.recovery_status, state.recovery_error), ("unreachable", "OSError"))
            add.assert_not_awaited()

    async def test_repeated_misses_release_completed_waiters_and_keep_fallback(self):
        find = self.controller.async_find
        with patch.object(self.controller, "async_find", new=lambda device_id, timeout: find(device_id, 0)):
            for _ in range(288):
                endpoint = await self.backend.endpoint(self.target)
                self.assertEqual(endpoint["AccessoryIP"], "192.0.2.1")
        self.assertEqual(len(self.controller._waiters), 0)

    async def test_cancellation_releases_only_finished_lookups(self):
        identifier = self.target["accessory_id"]
        first = asyncio.create_task(self.backend.endpoint(self.target))
        second = asyncio.create_task(self.backend.endpoint(self.target))
        try:
            await asyncio.sleep(0)
            self.assertEqual(len(self.controller._waiters[identifier]), 2)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            (remaining,) = self.controller._waiters[identifier]
            remaining.set_exception(TimeoutError())
            self.assertEqual((await second)["AccessoryPort"], 12345)
            self.assertEqual(len(self.controller._waiters), 0)
        finally:
            first.cancel()
            second.cancel()
            await asyncio.gather(first, second, return_exceptions=True)

    async def test_one_timeout_preserves_live_lookup_and_uses_saved_endpoint(self):
        identifier = self.target["accessory_id"]
        lookup = asyncio.create_task(self.backend.endpoint(self.target))
        try:
            await asyncio.sleep(0)
            (pending,) = self.controller._waiters[identifier]
            find = self.controller.async_find
            with patch.object(self.controller, "async_find", new=lambda device_id, timeout: find(device_id, 0)):
                self.assertEqual((await self.backend.endpoint(self.target))["AccessoryPort"], 12345)
            self.assertEqual(self.controller._waiters[identifier], [pending])
            self.assertFalse(pending.done())
        finally:
            lookup.cancel()
            await asyncio.gather(lookup, return_exceptions=True)

    async def test_only_standard_sensor_uuids_count(self):
        for kind in ("10", "11"):
            with self.subTest(kind=kind):
                vendor = "000000" + kind + str(uuid4())[8:]
                characteristics = [
                    {"iid": 2, "type": vendor, "perms": ["pr"]},
                    {"iid": 3, "type": "10" if kind == "11" else "11", "perms": ["pr"]},
                ]
                layout = [{"aid": 1, "services": [{"characteristics": characteristics}]}]
                readings = {(1, 3): {"value": 40}, (1, 4): {"value": 20}}
                with (
                    patch.object(IpPairing, "_ensure_connected", AsyncMock()),
                    patch.object(IpPairing, "list_accessories_and_characteristics", AsyncMock(return_value=layout)),
                    patch.object(IpPairing, "get_characteristics", AsyncMock(return_value=readings)) as fetch,
                ):
                    with self.assertRaises(SafetyFailure):
                        await self.backend.read_ha(self.target)
                    fetch.assert_not_awaited()
                    characteristics.append({"iid": 4, "type": normalize_uuid(kind).lower(), "perms": ["pr"]})
                    values = await self.backend.read_ha(self.target)
                    self.assertEqual(values["temperature" if kind == "11" else "humidity"], 20)
                    self.assertEqual(set(fetch.call_args.args[0]), {(1, 3), (1, 4)})
