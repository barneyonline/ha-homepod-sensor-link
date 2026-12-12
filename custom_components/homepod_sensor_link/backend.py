"""Fresh authenticated HAP sessions; no remove-pairing or reset operations."""

from __future__ import annotations

from typing import cast
from .models import ReadStage, ReadRoute, Data, Target, Readings, PairingRow
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from aiohomekit.controller.ip import IpController
from zeroconf.asyncio import AsyncZeroconf


import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
import ipaddress
import math
import sys

from aiohomekit.controller.ip.pairing import IpPairing
from aiohomekit.controller.abstract import AbstractPairingData
from aiohomekit.exceptions import (
    AccessoryDisconnectedError,
    AccessoryNotFoundError,
    AuthenticationError,
    IncorrectPairingIdError,
    InvalidSignatureError,
    UnpairedError,
)
from aiohomekit.zeroconf import HAP_TYPE_TCP, HomeKitService
from aiohomekit.uuid import normalize_uuid
from zeroconf.asyncio import AsyncServiceInfo
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .engine import AuthenticationFailure, SafetyFailure, RecoveryPaused, PairingFingerprint, canonical


# Each concurrent read owns its trace. Never include an endpoint or payload.
INITIAL_STAGE: ReadStage = "connection"
INITIAL_ROUTE: ReadRoute = "saved"
read_stage: ContextVar[ReadStage] = ContextVar("read_stage", default=INITIAL_STAGE)
read_route: ContextVar[ReadRoute] = ContextVar("read_route", default=INITIAL_ROUTE)


@contextmanager
def trace_read() -> Iterator[None]:
    """Isolate route and stage from sibling and earlier reads."""
    stage = read_stage.set(INITIAL_STAGE)
    route = read_route.set(INITIAL_ROUTE)
    try:
        yield
    finally:
        read_stage.reset(stage)
        read_route.reset(route)


# aiohomekit reports a List Pairings permission denial as UnpairedError.
ListPairingsPermissionDenied = UnpairedError
_SENSOR_TYPES = {normalize_uuid("10"): "humidity", normalize_uuid("11"): "temperature"}


class AccessoryIdMismatch(SafetyFailure):
    """The contacted endpoint belongs to a different accessory ID."""


def check_current(target: Target) -> Data:
    """Accept only this integration's dedicated, pinned regular User identity."""
    if target.get("owned") is not True or target.get("ha_permissions") != 0:
        raise SafetyFailure("owned_controller_required")
    data = dict(target.get("pairing", {}))
    if (
        data.get("Connection") != "IP"
        or str(data.get("AccessoryPairingID", "")).lower() != target["accessory_id"].lower()
        or str(data.get("AccessoryLTPK", "")).lower() != target["accessory_key"].lower()
        or data.get("iOSPairingId") != target["ha_id"]
        or str(data.get("iOSDeviceLTPK", "")).lower() != target["ha_key"].lower()
    ):
        raise SafetyFailure("owned_identity_changed")
    try:
        public = (
            Ed25519PrivateKey.from_private_bytes(bytes.fromhex(data["iOSDeviceLTSK"]))
            .public_key()
            .public_bytes_raw()
            .hex()
        )
        if public != target["ha_key"].lower():
            raise ValueError
    except Exception:
        raise SafetyFailure("owned_private_key_changed") from None
    return data


async def _list_pairings(pairing: IpPairing) -> list[PairingRow]:
    """Read the current table through aiohomekit's untyped pairing API."""
    return await cast(Callable[[], Awaitable[list[PairingRow]]], pairing.list_pairings)()


def _controller_fingerprint(target: Target) -> PairingFingerprint:
    return PairingFingerprint.from_pairing_fields(target["ha_id"], target["ha_key"], target["ha_permissions"])


class HomeKitBackend:
    def __init__(self, controller: IpController, zeroconf: AsyncZeroconf) -> None:
        self.controller, self.zeroconf = controller, zeroconf
        self.write_allowed: Callable[[], bool] = lambda: True
        self.before_write: Callable[[Target], Awaitable[None]] | None = None
        self.after_write: Callable[[Target], Awaitable[None]] | None = None

    @staticmethod
    def _validate_pairings(target: Target, rows: list[PairingRow]) -> tuple[Counter[PairingFingerprint], bool]:
        """Validate a fresh table and return its snapshot and pinned controller presence."""
        current = canonical(rows)  # Reject malformed rows and duplicate identifiers first.
        present = any(row.identifier == target["ha_id"] for row in current)
        if expected := target.get("expected_pairings"):
            for fingerprint, count in canonical(expected).items():
                if fingerprint.identifier == target["ha_id"] and not present:
                    continue  # a lost reply may mean the add was never accepted
                if current[fingerprint] < count:
                    raise SafetyFailure("existing_pairings_changed")

        source = target["source"]
        if PairingFingerprint.from_pairing_fields(source["iOSPairingId"], source["iOSDeviceLTPK"], 1) not in current:
            raise SafetyFailure("recovery_admin_changed")
        if present and _controller_fingerprint(target) not in current:
            raise SafetyFailure("ha_public_key_changed")
        return current, present

    async def clear_expected(self, target: Target) -> None:
        expected = target.pop("expected_pairings", None)
        if self.after_write:
            try:
                await self.after_write(target)
            except BaseException:
                if expected is not None:
                    target["expected_pairings"] = expected
                raise

    async def endpoint(self, target: Target, *, require_discovery: bool = False) -> Data:
        identifier = target["accessory_id"].lower()
        try:
            discovery = await self.controller.async_find(identifier, timeout=2)
        except AccessoryNotFoundError:
            discovery = None
        finally:
            # aiohomekit 4.0.1 retains timed-out and cancelled futures until
            # rediscovery. Preserve any concurrent lookup for the same ID.
            waiters = getattr(self.controller, "_waiters", None)
            if isinstance(waiters, dict) and isinstance(pending := waiters.get(identifier), list):
                pending[:] = [waiter for waiter in pending if not waiter.done()]
                if not pending:
                    del waiters[identifier]
        if discovery is not None:
            info = AsyncServiceInfo(HAP_TYPE_TCP, f"{discovery.description.name}.{HAP_TYPE_TCP}")
            if await info.async_request(self.zeroconf.zeroconf, 3000):
                description = HomeKitService.from_service_info(info)
                if description.id.lower() != identifier:
                    raise SafetyFailure("advertised_identity_changed")
                return self._endpoint(description.addresses, description.port)
        if require_discovery:
            raise OSError("endpoint_unavailable")
        read_route.set("saved_fallback")
        # Only the integration's own saved endpoint is a fallback. Authentication
        # still verifies the accessory's pinned identity before any pairing write.
        data = check_current(target)
        addresses = data.get("AccessoryIPs") or [data.get("AccessoryIP")]
        return self._endpoint(addresses, data.get("AccessoryPort"))

    @staticmethod
    def _endpoint(addresses: Sequence[str | None] | None, port: int | None) -> Data:
        if not addresses or not isinstance(port, int) or not 0 < port < 65536:
            raise OSError("endpoint_unavailable")
        try:
            parsed = [ipaddress.ip_address(a) for a in addresses if a]
        except ValueError:
            raise OSError("endpoint_unavailable") from None
        parsed = [a for a in parsed if not a.is_unspecified and not a.is_multicast]
        if not parsed:
            raise OSError("endpoint_unavailable")
        parsed.sort(key=lambda a: a.version)
        hosts = [str(a) for a in parsed]
        return {"AccessoryIP": hosts[0], "AccessoryIPs": hosts, "AccessoryPort": port}

    @asynccontextmanager
    async def session(self, target: Target, source: bool = False) -> AsyncIterator[IpPairing]:
        data = check_current(target)
        require_discovery = False
        try:
            saved = self._endpoint(data.get("AccessoryIPs") or [data.get("AccessoryIP")], data.get("AccessoryPort"))
        except OSError:
            pass
        else:
            async with AsyncExitStack() as stack:
                try:
                    pairing = await stack.enter_async_context(self._session(target, source, saved, 2))
                except AccessoryIdMismatch:
                    # DHCP may have reassigned this hint to another accessory.
                    # Require a matched discovery before trying the pinned ID.
                    require_discovery = True
                except (OSError, AccessoryDisconnectedError, AccessoryNotFoundError):
                    pass
                else:
                    # Retry only connection establishment, never the yielded
                    # operation (which may already have added a pairing).
                    yield pairing
                    return
        read_stage.set("discovery")
        read_route.set("discovery")
        endpoint = await self.endpoint(target, require_discovery=require_discovery)
        read_stage.set("connection")
        async with self._session(target, source, endpoint, 10) as pairing:
            # Remember an authenticated move for subsequent fresh sessions.
            target["pairing"].update(endpoint)
            yield pairing

    @asynccontextmanager
    async def _session(
        self, target: Target, source: bool, endpoint: Data, connect_timeout: float
    ) -> AsyncIterator[IpPairing]:
        data = check_current(target)
        data.update(endpoint)
        if source:
            data.update(target["source"])
        pairing = IpPairing(self.controller, cast(AbstractPairingData, data))
        try:
            async with asyncio.timeout(35):
                async with asyncio.timeout(connect_timeout):
                    await cast(Callable[[], Awaitable[None]], pairing._ensure_connected)()
                yield pairing
        except Exception as error:
            last = pairing.connection.last_connector_error
            if isinstance(error, (IncorrectPairingIdError, InvalidSignatureError)) or isinstance(
                last, (IncorrectPairingIdError, InvalidSignatureError)
            ):
                if isinstance(error, (AuthenticationError, InvalidSignatureError)) or isinstance(
                    last, (AuthenticationError, InvalidSignatureError)
                ):
                    raise SafetyFailure("accessory_identity_changed") from None
                raise AccessoryIdMismatch("accessory_identity_changed") from None
            if isinstance(error, AuthenticationError) or isinstance(last, AuthenticationError):
                if source:
                    raise SafetyFailure("recovery_identity_rejected") from None
                raise AuthenticationFailure() from None
            raise
        finally:
            # aiohomekit awaits its connector task again during close. If that
            # task already failed, shutdown re-raises its original exception and
            # would overwrite AuthenticationFailure/SafetyFailure above. Keep
            # the primary result (including cancellation), and finish closing
            # the transport even when connector cleanup raises.
            primary_error = sys.exception()
            try:
                await pairing.shutdown()
                # aiohomekit suppresses CancelledError while draining its
                # connector, including cancellation of this enclosing task.
                # Finish closing first, then preserve the caller's cancellation.
                if cast(asyncio.Task[None], asyncio.current_task()).cancelling():
                    raise asyncio.CancelledError
            except Exception:
                transport = pairing.connection.transport
                if transport is not None:
                    with suppress(Exception):
                        transport.close()
                # A List Pairings denial permits trying another controller only after clean shutdown.
                if primary_error is not None and not isinstance(primary_error, ListPairingsPermissionDenied):
                    raise primary_error from None
                # Cleanup alone is not evidence permitting a pairing write.
                raise OSError("session_cleanup_failed") from None

    async def read_ha(self, target: Target, source: bool = False) -> Readings:
        async with self.session(target, source=source) as pairing:
            read_stage.set("sensor_inventory")
            accessories = await pairing.list_accessories_and_characteristics()
            characteristics = {}
            for accessory in accessories:
                for service in accessory["services"]:
                    for item in service["characteristics"]:
                        kind = _SENSOR_TYPES.get(normalize_uuid(item["type"]))
                        if kind is not None and "pr" in item.get("perms", []):
                            characteristics[(accessory["aid"], item["iid"])] = kind
            if set(characteristics.values()) != {"humidity", "temperature"}:
                raise SafetyFailure("sensor_layout_changed")
            read_stage.set("sensor_read")
            values = await pairing.get_characteristics(characteristics)
            if any(
                k not in values
                or values[k].get("status", 0) != 0
                or type(values[k].get("value")) not in (int, float)
                or not math.isfinite(values[k]["value"])
                for k in characteristics
            ):
                raise OSError("sensor_read_failed")
            if len(characteristics) != 2:
                raise SafetyFailure("ambiguous_sensor_layout")
            readings = {kind: values[key]["value"] for key, kind in characteristics.items()}
            read_stage.set("cleanup")
        if not source and target.get("expected_pairings"):
            # Preserve the failing session's route. Restore the sensor route
            # only if the separate administrator check and checkpoint succeed.
            route = read_route.get()
            read_route.set(INITIAL_ROUTE)
            read_stage.set("preservation")
            result = await self.inspect_recovery(target)
            read_stage.set("preservation")
            if not result["ha_identity_present"]:
                raise OSError("pairing_preservation_pending")
            await self.clear_expected(target)
            read_route.set(route)
        return readings

    async def restore_missing(self, target: Target) -> bool:
        async with self.session(target, source=True) as pairing:
            before = await _list_pairings(pairing)
            expected, present = self._validate_pairings(target, before)
            if present:
                if target.get("expected_pairings"):
                    await self.clear_expected(target)
                return False
            expected[_controller_fingerprint(target)] += 1
            target["expected_pairings"] = [
                {"pairingId": row.identifier, "publicKey": row.public_key, "permissions": row.permissions}
                for row in expected.elements()
            ]
            if self.before_write:
                await self.before_write(target)
            # The ONLY pairing mutation implemented by this component.
            if not self.write_allowed():
                raise RecoveryPaused()
            await cast(Callable[[str, str, str], Awaitable[None]], pairing.add_pairing)(
                target["ha_id"], target["ha_key"], "User"
            )
            after = await _list_pairings(pairing)
            if canonical(after) != expected:
                raise SafetyFailure("existing_pairings_changed")
            await self.clear_expected(target)
            return True

    async def inspect_recovery(self, target: Target) -> Data:
        """Read-only commissioning check; return counts/booleans, never keys."""
        async with self.session(target, source=True) as pairing:
            read_stage.set("preservation")
            rows = await _list_pairings(pairing)
            _, present = self._validate_pairings(target, rows)
            return {
                "entry_id": target["entry_id"],
                "recovery_admin_verified": True,
                "ha_identity_present": present,
                "pairing_count": len(rows),
            }

    async def pairing_present(self, target: Target) -> bool:
        result = await self.inspect_recovery(target)
        return cast(bool, result["ha_identity_present"])
