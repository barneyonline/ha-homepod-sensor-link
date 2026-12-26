"""Directed DNS-SD uses ephemeral reply ports and validates complete advertisements."""

import asyncio
import socket
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from zeroconf import BadTypeInNameException, ServiceInfo
from zeroconf._dns import DNSAddress, DNSPointer, DNSQuestion, DNSService, DNSText
from zeroconf._protocol.incoming import DNSIncoming
from zeroconf._protocol.outgoing import DNSOutgoing

from custom_components.homepod_sensor_link import directed_discovery as discovery


def packet(
    *,
    name="Device._hap._tcp.local.",
    text=True,
    ttl=120,
    address=True,
    service=True,
    conflicting=False,
    flags=0x8400,
    question=False,
):
    outgoing = DNSOutgoing(flags, multicast=False)
    if question:
        outgoing.add_question(DNSQuestion(discovery.HAP_TYPE, 12, 1))
    if service:
        outgoing.add_answer_at_time(DNSService(name, 33, 1, ttl, 0, 0, 23456, "DEVICE.local."), 0)
    if text:
        info = ServiceInfo(discovery.HAP_TYPE, name, properties={"id": "disposable", "md": "HomePod"})
        outgoing.add_answer_at_time(DNSText(name.upper(), 16, 1, ttl, info.text), 0)
        if conflicting:
            info = ServiceInfo(discovery.HAP_TYPE, name, properties={"id": "conflicting", "md": "HomePod"})
            outgoing.add_answer_at_time(DNSText(name.upper(), 16, 1, ttl, info.text), 0)
    if address:
        outgoing.add_answer_at_time(DNSAddress("device.local.", 1, 1, ttl, socket.inet_aton("192.0.2.1")), 0)
    return outgoing.packets()[0]


def pointer(alias):
    outgoing = DNSOutgoing(0x8400, multicast=False)
    outgoing.add_answer_at_time(DNSPointer(discovery.HAP_TYPE, 12, 1, 120, alias), 0)
    return outgoing.packets()[0]


def service_infos(payload, kind=discovery.HAP_TYPE):
    return discovery._service_infos(discovery._records_from_packet(payload), kind)


class PacketTests(unittest.TestCase):
    def test_airplay_replies_are_parsed_only_for_the_requested_service_type(self):
        kind = "_airplay._tcp.local."
        name = "Test Room." + kind
        info = ServiceInfo(kind, name, properties={"model": "AudioAccessory5,1"})
        outgoing = DNSOutgoing(0x8400, multicast=False)
        outgoing.add_answer_at_time(DNSService(name, 33, 1, 120, 0, 0, 7000, "device.local."), 0)
        outgoing.add_answer_at_time(DNSText(name, 16, 1, 120, info.text), 0)
        outgoing.add_answer_at_time(DNSAddress("device.local.", 1, 1, 120, socket.inet_aton("192.0.2.1")), 0)
        reply = outgoing.packets()[0]
        self.assertEqual(service_infos(reply), [])
        self.assertEqual(service_infos(reply, kind)[0].name, name)
        self.assertEqual(service_infos(reply, kind)[0].decoded_properties["model"], "AudioAccessory5,1")

    def test_complete_reply_preserves_current_port_and_advertised_address(self):
        infos = service_infos(packet())
        self.assertEqual(len(infos), 1)
        self.assertEqual(infos[0].port, 23456)
        self.assertEqual(infos[0].parsed_addresses(), ["192.0.2.1"])
        self.assertEqual(infos[0].decoded_properties["id"], "disposable")

    def test_service_type_case_is_normalized_without_changing_the_display_label(self):
        kind, name = "_airplay._tcp.local.", "Test Room._AIRPLAY._tcp.local."
        outgoing = DNSOutgoing(0x8400, multicast=False)
        outgoing.add_answer_at_time(DNSService(name, 33, 1, 120, 0, 0, 7000, "device.local."), 0)
        text = b"model=AudioAccessory5,1"
        outgoing.add_answer_at_time(DNSText(name, 16, 1, 120, bytes([len(text)]) + text), 0)
        outgoing.add_answer_at_time(DNSAddress("device.local.", 1, 1, 120, socket.inet_aton("192.0.2.1")), 0)
        self.assertEqual(service_infos(outgoing.packets()[0], kind)[0].name, "Test Room." + kind)
        self.assertEqual(discovery.canonical_service_name("Other._hap._tcp.local.", kind), "Other._hap._tcp.local.")

    def test_unverifiable_packets_do_not_return_service_evidence(self):
        for rejected in (packet(conflicting=True), packet(flags=0x8600)):
            with self.assertRaises(discovery._UnverifiableReply):
                service_infos(rejected)
        with patch.object(discovery, "MAX_REPLY_RECORDS", 1):
            with self.assertRaises(discovery._UnverifiableReply):
                service_infos(packet())
        with patch.object(discovery, "AsyncServiceInfo", side_effect=BadTypeInNameException()):
            self.assertEqual(service_infos(packet()), [])
            with self.assertRaises(discovery._UnverifiableReply):
                discovery._service_infos(
                    discovery._records_from_packet(packet()), discovery.HAP_TYPE, require_complete=True
                )

    def test_malformed_queries_expired_unrelated_and_incomplete_records(self):
        for value in (
            b"",
            DNSOutgoing(0).packets()[0],
            packet(ttl=0),
            packet(name="Other._airplay._tcp.local.", text=False),
            packet(text=False),
        ):
            with self.subTest(length=len(value)):
                self.assertEqual(service_infos(value), [])
        infos = service_infos(packet(address=False))
        self.assertEqual(infos[0].parsed_addresses(), [])


class SocketTests(unittest.IsolatedAsyncioTestCase):
    async def test_ephemeral_connected_queries_use_no_known_answers_and_close_every_socket(self):
        sockets = []

        def make(family, kind):
            sock = Mock()
            sock.__enter__ = Mock(return_value=sock)
            sock.__exit__ = Mock(return_value=False)
            sockets.append(sock)
            self.assertIn(family, (socket.AF_INET, socket.AF_INET6))
            self.assertEqual(kind, socket.SOCK_DGRAM)
            return sock

        def send(sock, data):
            incoming = DNSIncoming(data)
            self.assertEqual(incoming.questions[0].type, 12)
            self.assertEqual(incoming.questions[0].name, discovery.HAP_TYPE)
            self.assertEqual(incoming.answers(), [])

        loop = SimpleNamespace(
            sock_connect=AsyncMock(),
            sock_sendall=AsyncMock(side_effect=send),
            sock_recv=AsyncMock(side_effect=[b"", packet(), packet()]),
        )
        with (
            patch.object(discovery.asyncio, "get_running_loop", return_value=loop),
            patch.object(discovery.socket, "socket", side_effect=make),
            patch.object(discovery, "HOST_CONCURRENCY_LIMIT", 1),
        ):
            infos = await discovery.discover_hosts(["192.0.2.1", "2001:db8::1"])
        self.assertEqual(len(infos), 2)
        self.assertEqual(loop.sock_connect.await_count, 2)
        for sock in sockets:
            sock.setblocking.assert_called_once_with(False)
            sock.bind.assert_not_called()
            sock.__exit__.assert_called_once()

    async def test_overall_deadline_discards_partial_discovery(self):
        sock = Mock()
        sock.__enter__ = Mock(return_value=sock)
        sock.__exit__ = Mock(return_value=False)
        now = asyncio.get_running_loop().time
        timeout = asyncio.timeout
        deadline = timeout(None)

        async def connect(_sock, endpoint):
            if endpoint[0] == "192.0.2.2":
                deadline.reschedule(now())
                await asyncio.Event().wait()

        loop = SimpleNamespace(
            sock_connect=connect, sock_sendall=AsyncMock(), sock_recv=AsyncMock(return_value=packet())
        )
        with (
            patch.object(discovery.asyncio, "get_running_loop", return_value=loop),
            patch.object(discovery.socket, "socket", return_value=sock),
            patch.object(discovery, "HOST_CONCURRENCY_LIMIT", 1),
            patch.object(
                discovery.asyncio,
                "timeout",
                side_effect=lambda delay: deadline if delay == discovery.DISCOVERY_TIMEOUT else timeout(delay),
            ),
        ):
            self.assertEqual(await discovery.discover_hosts(["192.0.2.1", "192.0.2.2"]), [])
        loop.sock_recv.assert_awaited_once()
        self.assertEqual(sock.__exit__.call_count, 2)

    async def test_failure_isolated_and_cancellation_closes_socket(self):
        for error in (OSError(), TimeoutError(), ValueError(), asyncio.CancelledError()):
            with self.subTest(error=type(error).__name__):
                sock = Mock()
                sock.__enter__ = Mock(return_value=sock)
                sock.__exit__ = Mock(return_value=False)
                loop = SimpleNamespace(sock_connect=AsyncMock(side_effect=error))
                with (
                    patch.object(discovery.asyncio, "get_running_loop", return_value=loop),
                    patch.object(discovery.socket, "socket", return_value=sock),
                ):
                    if isinstance(error, asyncio.CancelledError):
                        with self.assertRaises(asyncio.CancelledError):
                            await discovery.discover_hosts(["192.0.2.1"])
                    else:
                        self.assertEqual(await discovery.discover_hosts(["192.0.2.1"]), [])
                sock.__exit__.assert_called_once()

    async def test_only_silent_sent_queries_allow_relay_fallback(self):
        host = "192.0.2.1"
        for send, receive, expected in (
            (PermissionError(), None, {host}),
            (TimeoutError(), None, {host}),
            (None, ConnectionRefusedError(), {host}),
            (None, TimeoutError(), set()),
        ):
            loop = SimpleNamespace(
                sock_connect=AsyncMock(),
                sock_sendall=AsyncMock(side_effect=send),
                sock_recv=AsyncMock(side_effect=receive),
            )
            with (
                patch.object(discovery.asyncio, "get_running_loop", return_value=loop),
                patch.object(discovery.socket, "socket"),
            ):
                vetoes = set()
                self.assertEqual(await discovery.discover_hosts([host], strict=True, relay_vetoes=vetoes), [])
                self.assertEqual(vetoes, expected)

    async def test_confirmation_collects_separate_datagrams_until_the_reply_window_ends(self):
        sock = Mock()
        sock.__enter__ = Mock(return_value=sock)
        sock.__exit__ = Mock(return_value=False)
        loop = SimpleNamespace(
            sock_connect=AsyncMock(),
            sock_sendall=AsyncMock(),
            sock_recv=AsyncMock(
                side_effect=[packet(address=False), packet(name="Peer._hap._tcp.local."), TimeoutError()]
            ),
        )
        with (
            patch.object(discovery.asyncio, "get_running_loop", return_value=loop),
            patch.object(discovery.socket, "socket", return_value=sock),
        ):
            relay_vetoes = set()
            infos = await discovery.discover_hosts(["192.0.2.9"], collect_all=True, relay_vetoes=relay_vetoes)
        self.assertEqual(relay_vetoes, {"192.0.2.9"})
        self.assertEqual({info.name for info in infos}, {"Device._hap._tcp.local.", "Peer._hap._tcp.local."})
        self.assertTrue(all(info.parsed_addresses() == ["192.0.2.1"] for info in infos))
        sock.__exit__.assert_called_once()

    async def test_directed_lookup_waits_for_address_in_a_later_datagram(self):
        sock = Mock()
        sock.__enter__ = Mock(return_value=sock)
        sock.__exit__ = Mock(return_value=False)
        loop = SimpleNamespace(
            sock_connect=AsyncMock(),
            sock_sendall=AsyncMock(),
            sock_recv=AsyncMock(side_effect=[packet(address=False), packet(text=False, service=False)]),
        )
        with (
            patch.object(discovery.asyncio, "get_running_loop", return_value=loop),
            patch.object(discovery.socket, "socket", return_value=sock),
        ):
            infos = await discovery.discover_hosts(["192.0.2.1"])
        self.assertEqual(infos[0].parsed_addresses(), ["192.0.2.1"])
        self.assertEqual(loop.sock_recv.await_count, 2)
        sock.__exit__.assert_called_once()

    async def test_incomplete_competing_advertisement_prevents_name_confirmation(self):
        sock = Mock()
        sock.__enter__ = Mock(return_value=sock)
        sock.__exit__ = Mock(return_value=False)
        peer = "Peer._hap._tcp.local."
        for partial in (
            packet(name=peer, text=False),
            packet(name=peer, service=False, address=False),
            pointer(peer),
            packet(name=peer, flags=0x8600)[:13],
            packet(question=True)[:-1],
        ):
            loop = SimpleNamespace(
                sock_connect=AsyncMock(),
                sock_sendall=AsyncMock(),
                sock_recv=AsyncMock(side_effect=[packet(), partial, TimeoutError()]),
            )
            with (
                patch.object(discovery.asyncio, "get_running_loop", return_value=loop),
                patch.object(discovery.socket, "socket", return_value=sock),
            ):
                self.assertEqual(await discovery.discover_hosts(["192.0.2.1"], collect_all=True), [])
                loop.sock_recv.side_effect = [packet(), partial, TimeoutError()]
                with self.assertRaises(OSError):
                    await discovery.discover_hosts(["192.0.2.1"], strict=True)
        self.assertEqual(sock.__exit__.call_count, 10)

    def test_unrelated_pointer_does_not_affect_the_requested_service_type(self):
        self.assertEqual(service_infos(pointer("Peer._airplay._tcp.local.")), [])

    async def test_read_failure_after_a_reply_discards_evidence_from_other_hosts(self):
        counts: dict[str, int] = {}

        def socket_context(*_args):
            sock = Mock()
            sock.__enter__ = Mock(return_value=sock)
            sock.__exit__ = Mock(return_value=False)
            return sock

        async def connect(sock, endpoint):
            sock.host = endpoint[0]
            counts[sock.host] = 0

        async def receive(sock, _size):
            counts[sock.host] += 1
            if counts[sock.host] == 1:
                return packet()
            if sock.host == "192.0.2.1":
                raise TimeoutError
            raise OSError

        loop = SimpleNamespace(sock_connect=connect, sock_sendall=AsyncMock(), sock_recv=receive)
        with (
            patch.object(discovery.asyncio, "get_running_loop", return_value=loop),
            patch.object(discovery.socket, "socket", side_effect=socket_context),
        ):
            self.assertEqual(await discovery.discover_hosts(["192.0.2.1", "192.0.2.2"], collect_all=True), [])
        self.assertEqual(counts, {"192.0.2.1": 2, "192.0.2.2": 2})

    async def test_onboarding_endpoint_lookup_keeps_healthy_reply_when_another_hint_fails(self):
        sockets = []

        def socket_context(*_args):
            sock = Mock()
            sock.__enter__ = Mock(return_value=sock)
            sock.__exit__ = Mock(return_value=False)
            sockets.append(sock)
            return sock

        async def connect(sock, endpoint):
            sock.host = endpoint[0]

        async def receive(sock, _size):
            return packet(flags=0x8600) if sock.host == "192.0.2.2" else packet()

        loop = SimpleNamespace(sock_connect=connect, sock_sendall=AsyncMock(), sock_recv=receive)
        with (
            patch.object(discovery.asyncio, "get_running_loop", return_value=loop),
            patch.object(discovery.socket, "socket", side_effect=socket_context),
        ):
            infos = await discovery.discover_hosts(["192.0.2.1", "192.0.2.2"])
        self.assertEqual([info.parsed_addresses() for info in infos], [["192.0.2.1"]])
        self.assertEqual(len(sockets), 2)
        for sock in sockets:
            sock.__exit__.assert_called_once()

    async def test_packet_budget_discards_unfinished_confirmation(self):
        sock = Mock()
        sock.__enter__ = Mock(return_value=sock)
        sock.__exit__ = Mock(return_value=False)
        now = asyncio.get_running_loop().time
        timeout = asyncio.timeout
        deadline = timeout(None)

        async def receive(*_args):
            if loop.sock_recv.await_count == 2:
                deadline.reschedule(now())
            return packet()

        loop = SimpleNamespace(
            sock_connect=AsyncMock(), sock_sendall=AsyncMock(), sock_recv=AsyncMock(side_effect=receive)
        )
        with (
            patch.object(discovery.asyncio, "get_running_loop", return_value=loop),
            patch.object(discovery.socket, "socket", return_value=sock),
            patch.object(discovery, "MAX_REPLY_PACKETS", 2),
            patch.object(
                discovery.asyncio,
                "timeout",
                side_effect=lambda delay: deadline if delay == discovery.REPLY_TIMEOUT else timeout(delay),
            ),
        ):
            self.assertEqual(await discovery.discover_hosts(["192.0.2.1"], collect_all=True), [])
        self.assertEqual(loop.sock_recv.await_count, 2)
        sock.__exit__.assert_called_once()

    async def test_record_budget_discards_unfinished_confirmation(self):
        sock = Mock()
        sock.__enter__ = Mock(return_value=sock)
        sock.__exit__ = Mock(return_value=False)
        loop = SimpleNamespace(
            sock_connect=AsyncMock(), sock_sendall=AsyncMock(), sock_recv=AsyncMock(return_value=packet())
        )
        with (
            patch.object(discovery.asyncio, "get_running_loop", return_value=loop),
            patch.object(discovery.socket, "socket", return_value=sock),
            patch.object(discovery, "MAX_REPLY_RECORDS", 2),
        ):
            self.assertEqual(await discovery.discover_hosts(["192.0.2.1"], collect_all=True), [])
        loop.sock_recv.assert_awaited_once()
        sock.__exit__.assert_called_once()

    async def test_confirmation_deadline_covers_the_number_of_hosts_with_bounded_workers(self):
        sock = Mock()
        sock.__enter__ = Mock(return_value=sock)
        sock.__exit__ = Mock(return_value=False)
        loop = SimpleNamespace(sock_connect=AsyncMock(side_effect=TimeoutError()))
        hosts = [f"192.0.2.{i}" for i in range(1, 6)]
        with (
            patch.object(discovery.asyncio, "get_running_loop", return_value=loop),
            patch.object(discovery.socket, "socket", return_value=sock),
            patch.object(discovery, "HOST_CONCURRENCY_LIMIT", 1),
            patch.object(discovery.asyncio, "timeout", wraps=asyncio.timeout) as timeout,
        ):
            self.assertEqual(await discovery.discover_hosts(hosts, collect_all=True), [])
        self.assertEqual(timeout.call_args_list[0].args, (len(hosts) * (discovery.REPLY_TIMEOUT + 1),))
        self.assertEqual(loop.sock_connect.await_count, len(hosts))
