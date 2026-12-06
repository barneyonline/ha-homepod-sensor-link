"""Optional AirPlay display names, matched only to fresh HAP addresses."""

from __future__ import annotations

import asyncio
from collections.abc import Collection
import sys
from typing import TypedDict

from aiohomekit.zeroconf import HomeKitService
from homeassistant.components import zeroconf
from homeassistant.core import HomeAssistant
from zeroconf import BadTypeInNameException, IPVersion, ServiceStateChange, Zeroconf
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo

from .directed_discovery import canonical_service_name, discover_hosts, dns_name_key
from .resolution import resolve_all

AIRPLAY_TYPE = "_airplay._tcp.local."
DISCOVERY_WINDOW = 5
RESOLVE_TIMEOUT = 3000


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
        names: set[str] = set()

        def changed(zeroconf: Zeroconf, service_type: str, name: str, state_change: ServiceStateChange) -> None:
            if state_change is ServiceStateChange.Removed:
                names.discard(name)
            else:
                names.add(name)

        browser = AsyncServiceBrowser(zc.zeroconf, AIRPLAY_TYPE, handlers=[changed])
        try:
            await asyncio.sleep(DISCOVERY_WINDOW)

            async def resolve(name: str) -> AirPlayService | None:
                try:
                    info = AsyncServiceInfo(AIRPLAY_TYPE, canonical_service_name(name, AIRPLAY_TYPE))
                    if not await info.async_request(zc.zeroconf, RESOLVE_TIMEOUT):
                        return None
                    return airplay_service(info)
                except (BadTypeInNameException, OSError, ValueError):
                    return None

            return [result for result in await resolve_all(names, resolve) if result is not None]
        finally:
            primary = sys.exception()
            try:
                await browser.async_cancel()
            except Exception:
                if primary is not None:
                    raise primary from None
                raise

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


async def confirmed_names(
    candidates: dict[str, set[str]],
    services: list[AirPlayService],
    *,
    accessories: Collection[str] | None = None,
    hint_hosts: Collection[str] = (),
) -> dict[str, str]:
    """Confirm cached matches using fresh replies on temporary unicast sockets."""
    proposed = friendly_names(candidates, services)
    requested = proposed.keys() if accessories is None else accessories
    if not requested:
        return {}
    # Named peers can also make a fresh address association ambiguous.
    hosts = sorted(set(hint_hosts).union(*candidates.values()))
    hap_infos, airplay_infos = await asyncio.gather(
        discover_hosts(hosts, collect_all=True), discover_hosts(hosts, AIRPLAY_TYPE, collect_all=True)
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
    return {key: name for key, name in current.items() if key in requested and unambiguous.get(key) == name}
