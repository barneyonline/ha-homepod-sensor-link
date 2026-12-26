"""Bounded DNS-SD requests with temporary unicast reply sockets."""

from __future__ import annotations

import asyncio
from math import ceil
import socket

from zeroconf import BadTypeInNameException
from zeroconf._dns import DNSAddress, DNSPointer, DNSQuestion, DNSRecord, DNSService, DNSText
from zeroconf._protocol.incoming import DNSIncoming
from zeroconf._protocol.outgoing import DNSOutgoing
from zeroconf.asyncio import AsyncServiceInfo

from .resolution import canonical_service_name, dns_name_key, resolve_all

HAP_TYPE = "_hap._tcp.local."
REPLY_TIMEOUT = 3
HOST_CONCURRENCY_LIMIT = 64
DISCOVERY_TIMEOUT = 15
MAX_REPLY_PACKETS = 64
MAX_REPLY_RECORDS = 256


class _UnverifiableReply(Exception):
    """The reply stream is contradictory or exceeded its evidence budget."""


def _records_from_packet(packet: bytes, *, require_complete: bool = False) -> list[DNSRecord]:
    incoming = DNSIncoming(packet)
    if not incoming.valid:
        if require_complete:
            raise _UnverifiableReply
        return []
    if not incoming.is_response():
        return []
    if incoming.truncated:
        raise _UnverifiableReply
    records = incoming.answers()
    if require_complete and len(records) != incoming.num_answers + incoming.num_authorities + incoming.num_additionals:
        raise _UnverifiableReply
    return [record for record in records if record.ttl > 0]


def _service_infos(
    records: list[DNSRecord], service_type: str, *, require_complete: bool = False
) -> list[AsyncServiceInfo]:
    addresses: dict[str, set[bytes]] = {}
    properties: dict[str, set[bytes]] = {}
    services: dict[tuple[str, str, int], DNSService] = {}
    advertised_instances: set[str] = set()
    suffix = "." + service_type
    for record in records:
        name = dns_name_key(record.name)
        if isinstance(record, DNSAddress):
            addresses.setdefault(name, set()).add(record.address)
        elif isinstance(record, DNSPointer) and name == service_type:
            alias = dns_name_key(record.alias)
            if alias.endswith(suffix):
                advertised_instances.add(alias)
        elif isinstance(record, DNSText) and name.endswith(suffix):
            properties.setdefault(name, set()).add(record.text)
        elif isinstance(record, DNSService) and name.endswith(suffix):
            services[name, dns_name_key(record.server), record.port] = record

    infos: list[AsyncServiceInfo] = []
    seen_names: set[str] = set()
    assembled_records = 0
    sorted_addresses = {server: sorted(values) for server, values in addresses.items()}
    for (name, server, port), service in services.items():
        texts = properties.get(name, set())
        if name in seen_names or len(texts) > 1:
            raise _UnverifiableReply
        seen_names.add(name)
        endpoints = sorted_addresses.get(server, [])
        if require_complete and (not texts or not endpoints):
            raise _UnverifiableReply
        if not texts:
            continue
        assembled_records += 1 + len(endpoints)
        if assembled_records > MAX_REPLY_RECORDS:
            raise _UnverifiableReply
        try:
            infos.append(
                AsyncServiceInfo(
                    service_type,
                    canonical_service_name(service.name, service_type),
                    server=service.server,
                    port=port,
                    properties=next(iter(texts)),
                    addresses=endpoints,
                )
            )
        except (BadTypeInNameException, ValueError):
            if require_complete:
                raise _UnverifiableReply from None
    if require_complete and (advertised_instances | properties.keys()) - seen_names:
        raise _UnverifiableReply
    return infos


async def discover_hosts(
    hosts: list[str],
    service_type: str = HAP_TYPE,
    *,
    collect_all: bool = False,
    strict: bool = False,
    relay_vetoes: set[str] | None = None,
) -> list[AsyncServiceInfo]:
    """Query literal address hints and close each ephemeral UDP socket.

    Relay vetoes include responding hosts and failed queries. Strict mode requires
    complete replies and raises OSError instead of treating incomplete discovery as silence.
    """
    collect_all = collect_all or strict
    loop = asyncio.get_running_loop()

    async def receive(host: str) -> list[AsyncServiceInfo]:
        records: list[DNSRecord] = []
        sent = False
        try:
            with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.setblocking(False)
                async with asyncio.timeout(REPLY_TIMEOUT):
                    await loop.sock_connect(sock, (host, 5353))
                    query = DNSOutgoing(0, multicast=False)
                    query.add_question(DNSQuestion(service_type, 12, 1))
                    await loop.sock_sendall(sock, query.packets()[0])
                    sent = True
                    for index in range(MAX_REPLY_PACKETS):
                        packet = await loop.sock_recv(sock, 9000)
                        if relay_vetoes is not None:
                            relay_vetoes.add(host)
                        records.extend(_records_from_packet(packet, require_complete=collect_all))
                        if len(records) > MAX_REPLY_RECORDS:
                            raise _UnverifiableReply
                        if not collect_all:
                            infos = [info for info in _service_infos(records, service_type) if info.addresses]
                            if infos:
                                return infos
                        # An already readable socket need not yield to the event loop.
                        if index + 1 < MAX_REPLY_PACKETS:
                            await asyncio.sleep(0)
                    raise _UnverifiableReply
        except TimeoutError:
            if not sent and relay_vetoes is not None:
                relay_vetoes.add(host)
            return _service_infos(records, service_type, require_complete=collect_all)
        except (OSError, ValueError):
            if relay_vetoes is not None:
                relay_vetoes.add(host)
            if collect_all and records:
                raise _UnverifiableReply from None
            return []

    async def request(host: str) -> list[AsyncServiceInfo]:
        try:
            return await receive(host)
        except _UnverifiableReply:
            if collect_all:
                raise
            return []

    deadline = DISCOVERY_TIMEOUT
    if collect_all:
        waves = ceil(len(hosts) / HOST_CONCURRENCY_LIMIT)
        deadline = max(deadline, waves * (REPLY_TIMEOUT + 1))
    try:
        async with asyncio.timeout(deadline):
            replies = await resolve_all(hosts, request, limit=HOST_CONCURRENCY_LIMIT)
    except (TimeoutError, _UnverifiableReply):
        if strict:
            raise OSError("incomplete_discovery") from None
        # Partial results cannot rule out competing identities during name confirmation.
        return []
    return [info for result in replies for info in result]
