"""Read-only public candidate discovery for dedicated sensor connections."""

from __future__ import annotations
from typing import cast
from .models import Data
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from collections.abc import AsyncIterator, Callable, Awaitable
from zeroconf import BadTypeInNameException
from zeroconf.asyncio import AsyncZeroconf, AsyncServiceInfo


from contextlib import asynccontextmanager
import asyncio
import sys

from aiohomekit.characteristic_cache import CharacteristicCacheMemory
from aiohomekit.controller.ip import IpController
from aiohomekit.zeroconf import HomeKitService
from homeassistant.components import zeroconf

from .directed_discovery import HAP_TYPE, discover_hosts
from .credentials import DOMAIN
from .backend import HomeKitBackend
from .names import discover_airplay, confirmed_names, RelayMatch
from .vault import Vault
from . import resolution
from .resolution import gather_pair, resolve_all


@asynccontextmanager
async def controller_session(hass: HomeAssistant) -> AsyncIterator[tuple[IpController, AsyncZeroconf]]:
    zc = await zeroconf.async_get_async_instance(hass)
    controller = IpController(CharacteristicCacheMemory(), zc)
    try:
        await cast(Callable[[], Awaitable[None]], controller.async_start)()
        yield controller, zc
    finally:
        # No pairing is stored on this read-only discovery controller.
        primary = sys.exception()
        try:
            await cast(Callable[[], Awaitable[None]], controller.async_stop)()
        except Exception:
            if primary is not None:
                raise primary from None
            raise OSError("discovery_cleanup_failed") from None


async def _discover_candidates(
    hass: HomeAssistant, hosts: list[str] | None = None, relay_vetoes: set[str] | None = None
) -> tuple[dict[str, Data], dict[str, set[str]]]:
    """Actively browse before resolving, rather than snapshot a partial cache."""
    zc = await zeroconf.async_get_async_instance(hass)
    async with resolution.browse_services(zc.zeroconf, HAP_TYPE) as names:
        if hosts:
            _, directed = await gather_pair(
                asyncio.sleep(resolution.DISCOVERY_WINDOW_SECONDS),
                discover_hosts(hosts, strict=relay_vetoes is not None, relay_vetoes=relay_vetoes),
            )
        else:
            directed = []
            await asyncio.sleep(resolution.DISCOVERY_WINDOW_SECONDS)

    async def resolve(name: str, info: AsyncServiceInfo | None = None) -> tuple[str, Data] | None:
        try:
            if info is None:
                info = await resolution.resolve_service(zc.zeroconf, HAP_TYPE, name)
                if info is None:
                    return None
            description = HomeKitService.from_service_info(info)
            if not str(description.model).lower().startswith("homepod"):
                return None
            return description.id.lower(), {
                "name": description.name,
                "endpoint": HomeKitBackend._endpoint(description.addresses, description.port),
            }
        except (BadTypeInNameException, OSError, ValueError):
            # One stale/unresolvable service must not hide healthy candidates.
            return None

    # Prefer fresh directed replies if the shared browser still has an older endpoint.
    direct_results = [await resolve(info.name, info) for info in directed]
    results = [result for result in [*await resolve_all(names, resolve), *direct_results] if result is not None]
    found = dict(results)
    # Alternate advertisements are useful vetoes for naming only. Keep
    # the preferred endpoint separately for actual sensor access.
    evidence: dict[str, set[str]] = {}
    for identifier, candidate in results:
        evidence.setdefault(identifier, set()).update(candidate["endpoint"]["AccessoryIPs"])
    return found, evidence


async def discover_devices(
    hass: HomeAssistant,
    hosts: list[str] | None = None,
    *,
    name_accessories: set[str] | None = None,
) -> dict[str, Data]:
    """Only public candidate metadata; pins always come from trusted records."""
    # Browser results may come from HA's cache. Confirm proposed associations
    # from fresh wire replies before using addresses to change a device name.
    relay_vetoes: set[str] | None = set() if name_accessories is not None else None
    (found, candidates), services = await gather_pair(
        _discover_candidates(hass, hosts, relay_vetoes), discover_airplay(hass)
    )
    relay: dict[str, RelayMatch] | None = {} if name_accessories is not None else None
    names = await confirmed_names(
        candidates,
        services,
        accessories=name_accessories,
        hint_hosts=hosts or (),
        relay=relay,
        initial_vetoes=relay_vetoes or (),
    )
    for identifier, match in (relay or {}).items():
        found[identifier]["relay_match"] = match
    for identifier, name in names.items():
        found.setdefault(identifier, {}).update(name=name, friendly_name=name)
    return found


async def refresh_names(
    hass: HomeAssistant,
    records: dict[str, Data],
    vault: Vault,
    *,
    entry_id: str | None = None,
    discovered: dict[str, Data] | None = None,
) -> None:
    """Refresh existing devices on setup, retaining their last name on failure."""
    if discovered is None:
        try:
            discovered = await discover_devices(hass)
        except Exception:
            return
    changes = {}
    for key, record in records.items():
        name = discovered.get(record["target"]["accessory_id"].lower(), {}).get("friendly_name")
        if name and name != record.get("name"):
            changes[key] = name
    if not changes:
        return
    applied = await vault.rename_many(changes)
    for key, name in applied.items():
        records[key]["name"] = name
        if entry_id is not None:
            registry = dr.async_get(hass)
            device = registry.async_get_device_by_identifier((DOMAIN, key), entry_id)
            if device is not None:
                registry.async_update_device(device.id, name=name)


async def verify_relay_matches(
    records: dict[str, Data], discovered: dict[str, Data], backend: HomeKitBackend
) -> dict[str, tuple[Data, RelayMatch]]:
    """Pair Verify only at the existing saved endpoint, never at a new Bonjour hint."""

    async def verify(record: Data) -> tuple[Data, RelayMatch] | None:
        target = record["target"]
        candidate = discovered.get(target["accessory_id"].lower(), {})
        match: RelayMatch | None = candidate.get("relay_match")
        if match and await backend.verify_saved_endpoint(target, match):
            return target, match
        return None

    results = await resolve_all(records.values(), verify, limit=4)
    return {result[0]["entry_id"]: result for result in results if result is not None}
