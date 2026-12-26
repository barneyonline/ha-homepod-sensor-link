"""Optional AirPlay display names, matched only to fresh HAP addresses."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Collection
from typing import TypedDict

from aiohomekit.zeroconf import HomeKitService
from homeassistant.components import zeroconf
from homeassistant.core import HomeAssistant
from zeroconf import BadTypeInNameException, IPVersion
from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf

from .directed_discovery import HAP_TYPE, discover_hosts
from .models import RelayEndpoint
from . import resolution
from .resolution import canonical_service_name, dns_name_key, gather_pair, resolve_all

AIRPLAY_TYPE = "_airplay._tcp.local."


class AirPlayService(TypedDict):
    instance: str
    name: str
    addresses: set[str]


def airplay_service(info: AsyncServiceInfo) -> AirPlayService | None:
    model = info.decoded_properties.get("model", "") or ""
    label = canonical_service_name(info.name, AIRPLAY_TYPE).removesuffix("." + AIRPLAY_TYPE).strip()
    if not model.lower().startswith(("audioaccessory", "homepod")) or not label:
        return None
    return {
        "instance": dns_name_key(info.name),
        "name": label,
        "addresses": {str(address) for address in info.ip_addresses_by_version(IPVersion.All)},
    }


async def discover_airplay(hass: HomeAssistant) -> list[AirPlayService]:
    """Browse public metadata without pairing or connecting to an AirPlay port."""

    async def browse() -> list[AirPlayService]:
        zc = await zeroconf.async_get_async_instance(hass)
        async with resolution.browse_services(zc.zeroconf, AIRPLAY_TYPE) as names:
            await asyncio.sleep(resolution.DISCOVERY_WINDOW_SECONDS)

            async def resolve(name: str) -> AirPlayService | None:
                try:
                    info = await resolution.resolve_service(zc.zeroconf, AIRPLAY_TYPE, name)
                    if info is None:
                        return None
                    return airplay_service(info)
                except (BadTypeInNameException, OSError, ValueError):
                    return None

            return [result for result in await resolve_all(names, resolve) if result is not None]

    try:
        return await browse()
    except Exception:
        # Optional metadata must never prevent sensor setup or authorise recovery.
        return []


def friendly_names(candidates: dict[str, set[str]], services: list[AirPlayService]) -> dict[str, str]:
    """Require a one-to-one address match; identities remain pinned separately."""
    matches = {
        key: [index for index, service in enumerate(services) if addresses & service["addresses"]]
        for key, addresses in candidates.items()
    }
    return {
        key: services[indices[0]]["name"]
        for key, indices in matches.items()
        if len(indices) == 1 and sum(indices[0] in other for other in matches.values()) == 1
    }


class RelayMatch(RelayEndpoint):
    name: str


async def _fresh_services() -> tuple[list[AsyncServiceInfo], list[AsyncServiceInfo]]:
    """Use an empty, short-lived cache so stale shared records alone cannot qualify."""
    zc = AsyncZeroconf(ip_version=IPVersion.V4Only)

    async def browse(kind: str) -> list[AsyncServiceInfo]:
        async with resolution.browse_services(zc.zeroconf, kind) as instances:
            await asyncio.sleep(resolution.DISCOVERY_WINDOW_SECONDS)

            async def resolve(instance: str) -> AsyncServiceInfo:
                info = await resolution.resolve_service(zc.zeroconf, kind, instance)
                if info is None:
                    raise OSError("incomplete_discovery")
                return info

            return await resolve_all(instances, resolve)

    try:
        async with asyncio.timeout(12):
            return await gather_pair(browse(HAP_TYPE), browse(AIRPLAY_TYPE))
    finally:
        await resolution.finish_cleanup(zc.async_close())


async def _relay_matches(
    eligible: set[str], addresses: dict[str, set[str]], expected: dict[str, str]
) -> dict[str, RelayMatch]:
    """Require an independent, unique HAP and AirPlay pair on the same host."""
    hap, airplay = await _fresh_services()
    sensors = [(HomeKitService.from_service_info(info), info.server) for info in hap]
    speakers = [(airplay_service(info), info.server) for info in airplay]
    hosts = Counter(dns_name_key(info.server) for info in (*hap, *airplay) if info.server)
    matches: dict[str, RelayMatch] = {}
    for key in eligible:
        ips = addresses[key]
        peers = [(d, host) for d, host in sensors if d.id.lower() == key or ips.intersection(d.addresses)]
        labels = [(s, host) for s, host in speakers if s and (s["name"] == expected[key] or ips & s["addresses"])]
        if len(peers) != 1 or len(labels) != 1 or len(ips) != 1:
            continue
        device, server = peers[0]
        label, other = labels[0]
        if (
            server
            and other
            and dns_name_key(server) == dns_name_key(other)
            and hosts[dns_name_key(server)] == 2
            and str(device.model).lower().startswith("homepod")
            and device.id.lower() == key
            and set(device.addresses) == ips == label["addresses"]
            and label["name"] == expected[key]
        ):
            matches[key] = RelayMatch(name=label["name"], address=next(iter(ips)), port=device.port)
    return matches


async def confirmed_names(
    candidates: dict[str, set[str]],
    services: list[AirPlayService],
    *,
    accessories: Collection[str] | None = None,
    hint_hosts: Collection[str] = (),
    relay: dict[str, RelayMatch] | None = None,
    initial_vetoes: Collection[str] = (),
) -> dict[str, str]:
    """Confirm cached matches using fresh replies on temporary unicast sockets."""
    requested = friendly_names(candidates, services).keys() if accessories is None else accessories
    if not requested:
        return {}
    # Named peers can also make a fresh address association ambiguous.
    hosts = sorted(set(hint_hosts).union(*candidates.values()))
    relay_vetoes: set[str] | None = set(initial_vetoes) if relay is not None else None
    hap_infos, airplay_infos = await gather_pair(
        discover_hosts(hosts, collect_all=True, strict=relay is not None, relay_vetoes=relay_vetoes),
        discover_hosts(hosts, AIRPLAY_TYPE, collect_all=True, strict=relay is not None, relay_vetoes=relay_vetoes),
    )
    fresh: dict[str, set[str]] = {}
    for info in hap_infos:
        try:
            description = HomeKitService.from_service_info(info)
            if str(description.model).lower().startswith("homepod"):
                fresh.setdefault(description.id.lower(), set()).update(description.addresses)
        except ValueError:
            continue
    fresh_services: dict[str, AirPlayService] = {}
    for info in airplay_infos:
        service = airplay_service(info)
        if service is not None:
            fresh_services.setdefault(service["instance"], service)["addresses"].update(service["addresses"])
    current = friendly_names(fresh, list(fresh_services.values()))
    # Fresh replies supply the name. Both sources can reveal competing identities,
    # including a browsed device that did not answer the directed query.
    combined_hap = {key: candidates.get(key, set()) | fresh.get(key, set()) for key in candidates.keys() | fresh.keys()}
    combined_airplay: dict[str, AirPlayService] = {}
    for service in (*services, *fresh_services.values()):
        instance = service["instance"]
        combined = combined_airplay.setdefault(instance, {**service, "addresses": set()})
        combined["addresses"].update(service["addresses"])
    unambiguous = friendly_names(combined_hap, list(combined_airplay.values()))
    if relay is not None:
        # A partial or contradictory direct response is never a relay fallback.
        excluded_addresses = (relay_vetoes or set()) | {
            str(ip) for info in (*hap_infos, *airplay_infos) for ip in info.ip_addresses_by_version(IPVersion.All)
        }
        eligible = {
            k for k in requested if k in unambiguous and k not in fresh and not combined_hap[k] & excluded_addresses
        }
        if eligible:
            try:
                relay.update(await _relay_matches(eligible, combined_hap, unambiguous))
            except Exception:
                # Optional multicast must not suppress successful directed results.
                pass
    return {key: name for key, name in current.items() if key in requested and unambiguous.get(key) == name}
