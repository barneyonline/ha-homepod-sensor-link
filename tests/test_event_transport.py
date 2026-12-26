"""Offline HAP event contracts. Synthetic frames cannot establish HomePod delivery."""

import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohomekit.characteristic_cache import CharacteristicCacheMemory
from aiohomekit.controller.ip.connection import InsecureHomeKitProtocol
from aiohomekit.controller.ip.pairing import IpPairing
from aiohomekit.exceptions import AccessoryDisconnectedError

from custom_components.homepod_sensor_link.events import _subscribe
from custom_components.homepod_sensor_link.accessory import parse_inventory
from custom_components.homepod_sensor_link.backend import HomeKitBackend, check_current
from test_accessory import climate_services
from test_recovery import fixture


def frame(protocol, *rows):
    """Build a synthetic message at the HTTP parser boundary after decryption."""
    body = json.dumps({"characteristics": rows}).encode()
    return f"{protocol} 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body


class EventTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.controller = SimpleNamespace(_char_cache=CharacteristicCacheMemory())
        self.target, _ = fixture()
        self.target["pairing"].update(AccessoryIP="192.0.2.1", AccessoryPort=12345)
        self.inventory = [{"aid": 1, "services": climate_services()}]
        self.keys, _ = parse_inventory(self.inventory)
        self.listener = self.connected_pairing()
        self.events = []
        self.detach = self.listener.dispatcher_connect(self.events.append)
        self.addCleanup(self.detach)

    def pairing_for(self, target):
        pairing = IpPairing(self.controller, check_current(target))
        self.addAsyncCleanup(pairing.shutdown)
        return pairing

    def connected_pairing(self):
        pairing = self.pairing_for(self.target)
        connection = pairing.connection
        connection.transport = Mock()
        connection.protocol = InsecureHomeKitProtocol(connection)
        connection.is_secure = True
        connection.closed = False
        connection.put_json = AsyncMock(return_value=None)
        return pairing

    async def test_global_and_per_characteristic_subscription_errors_fail_closed(self):
        connection = self.listener.connection
        connection.host_header = "Host: 192.0.2.1:12345"
        send = connection.protocol.send_bytes = AsyncMock()
        rows = [{"aid": 1, "iid": iid, "status": 0} for iid in (3, 5)]
        for code, body in (
            (500, {"status": -70406}),
            (207, {"status": -70406, "characteristics": rows}),
            (207, {"characteristics": [rows[0], dict(rows[1], status=-70406)]}),
            (207, {"characteristics": [rows[0], rows[0]]}),
            (207, {"characteristics": [rows[0], dict(rows[1], aid=2)]}),
        ):
            send.return_value = SimpleNamespace(code=code, body=json.dumps(body).encode())
            with self.assertRaises(OSError):
                await _subscribe(self.listener, 1, [3, 5])
        send.return_value = SimpleNamespace(code=207, body=json.dumps({"characteristics": rows}).encode())
        await _subscribe(self.listener, 1, [3, 5])
        headers, body = send.call_args.args[0].split(b"\r\n\r\n")
        self.assertTrue(headers.startswith(b"PUT /characteristics HTTP/1.1"))
        self.assertEqual(json.loads(body), {"characteristics": [{"aid": 1, "iid": iid, "ev": True} for iid in (3, 5)]})
        self.assertFalse(self.listener.subscriptions)

    async def test_partial_events_interleaved_with_a_read_are_dispatched_separately(self):
        self.assertEqual(await self.listener.subscribe(list(self.keys)), {})
        protocol = self.listener.connection.protocol
        response = asyncio.get_running_loop().create_future()
        protocol.result_cbs.append(response)
        temperature = {"aid": 1, "iid": 3, "value": 21}
        humidity = {"aid": 1, "iid": 5, "value": 48}
        event = frame("EVENT/1.0", temperature)
        protocol.data_received(event[:10])
        self.assertFalse(response.done())
        self.assertFalse(self.events)
        protocol.data_received(event[10:] + frame("HTTP/1.1", temperature, humidity) + frame("EVENT/1.0", humidity))
        self.assertEqual(json.loads(response.result().body)["characteristics"], [temperature, humidity])
        self.assertEqual(self.events, [{(1, 3): {"value": 21}}, {(1, 5): {"value": 48}}])

    async def test_secure_reconnect_replays_subscription_until_cancelled(self):
        pairing = self.listener
        await pairing.subscribe(list(self.keys))
        put = pairing.connection.put_json
        await pairing.connection_made(False)
        self.assertEqual(put.await_count, 1)
        await pairing.connection_made(True)
        self.assertEqual(self.events, [{}])
        self.assertEqual(put.await_count, 2)
        await pairing.unsubscribe(set(self.keys))
        self.assertFalse(pairing.subscriptions)
        self.detach()
        await pairing.connection_made(True)
        self.assertEqual(self.events, [{}])
        self.assertEqual(put.await_count, 3)
        for call, enabled in zip(put.await_args_list, (True, True, False), strict=True):
            path, payload = call.args
            self.assertEqual(path, "/characteristics")
            self.assertCountEqual(
                payload["characteristics"], [{"aid": aid, "iid": iid, "ev": enabled} for aid, iid in self.keys]
            )

    async def test_failed_subscribe_can_look_like_empty_success_and_does_not_disable_fresh_reads(self):
        pairing = self.listener
        pairing.connection.put_json.side_effect = AccessoryDisconnectedError("disconnected")
        self.assertEqual(await pairing.subscribe(list(self.keys)), {})
        self.assertFalse(pairing.supports_subscribe)
        self.assertIsNone(await pairing.subscribe(list(self.keys)))
        reader = self.connected_pairing()
        reader.list_accessories_and_characteristics = AsyncMock(return_value=self.inventory)
        reader.connection.get_json = AsyncMock(
            return_value={"characteristics": [{"aid": 1, "iid": 3, "value": 20}, {"aid": 1, "iid": 5, "value": 45}]}
        )
        with patch("custom_components.homepod_sensor_link.backend.IpPairing", return_value=reader):
            sample = await HomeKitBackend(self.controller, None).read_ha(self.target)
        self.assertEqual(sample, {"temperature": 20, "humidity": 45})
        self.assertIs(sample.info.temperature_active, True)
        self.assertIs(sample.info.humidity_active, False)
        self.assertFalse(reader.is_connected)
        self.assertFalse(self.events)
        reader.connection.put_json.assert_not_awaited()

    async def test_rejected_characteristic_is_still_in_local_subscription_set(self):
        self.listener.connection.put_json.return_value = {"characteristics": [{"aid": 1, "iid": 5, "status": -70406}]}
        result = await self.listener.subscribe(list(self.keys))
        self.assertEqual(result[(1, 5)]["status"], -70406)
        self.assertEqual(self.listener.subscriptions, set(self.keys))

    async def test_callbacks_can_repeat_or_omit_values_and_are_local_to_one_session(self):
        other, _ = fixture(1)
        other["pairing"].update(AccessoryIP="192.0.2.2", AccessoryPort=12345)
        peer = self.pairing_for(other)
        peer_events = []
        self.addCleanup(peer.dispatcher_connect(peer_events.append))
        row = {"aid": 1, "iid": 3, "value": 21}
        protocol = self.listener.connection.protocol
        protocol.data_received(frame("EVENT/1.0", row) * 2)
        protocol.data_received(frame("EVENT/1.0", {"aid": 1, "iid": 5}, {"value": 50}))
        self.assertEqual(self.events, [{(1, 3): {"value": 21}}, {(1, 3): {"value": 21}}, {(1, 5): {}}])
        self.assertFalse(peer_events)
        self.detach()
        protocol.data_received(frame("EVENT/1.0", row))
        self.assertEqual(len(self.events), 3)
