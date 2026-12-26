"""One supervised, session-bound HAP event subscription per HomePod."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum, auto
import json
import random
from typing import cast

from aiohomekit.controller.abstract import AbstractPairingData
from aiohomekit.controller.ip import IpController
from aiohomekit.controller.ip.pairing import IpPairing
from homeassistant.util import dt as dt_util

from .accessory import AccessoryInfo, Address, EventAddresses, measurement_value, parse_inventory
from .models import Data

type Changes = dict[Address, Data]
RENEW = 120
CHECK = 5
SHUTDOWN_TIMEOUT = 5


async def _subscribe(pairing: IpPairing, aid: int, iids: list[int]) -> None:
    """Validate the full HAP acknowledgement on this secure connection.

    IpPairing.subscribe() can reduce a global error response to the same
    empty mapping as a successful 204. Keep replay under the supervisor's
    control so each transport must acknowledge its own subscriptions.
    """
    rows = [{"aid": aid, "iid": iid, "ev": True} for iid in iids]
    response = await pairing.connection.put("/characteristics", json.dumps({"characteristics": rows}).encode())
    if response.code == 204:
        return
    if response.code != 207:
        raise OSError
    result = json.loads(response.body)
    statuses = result.get("characteristics", [])
    if result.get("status", 0) != 0 or len(statuses) != len(iids):
        raise OSError
    accepted = {row.get("iid") for row in statuses if row.get("aid") == aid and row.get("status") == 0}
    if accepted != set(iids):
        raise OSError


class StreamSignal(StrEnum):
    TEMPERATURE = auto()
    HUMIDITY = auto()
    CONNECTION = auto()
    STATUS = auto()


@dataclass(frozen=True, slots=True)
class Reading:
    value: float
    received: datetime


class EventStream:
    """Only the current secure transport can publish. Never call the recovery engine."""

    def __init__(
        self,
        controller: IpController,
        data: Data,
        slots: asyncio.Semaphore,
        current: Callable[[], bool],
        report: Callable[[StreamSignal], None],
    ) -> None:
        self.controller, self._data, self.slots = controller, data, slots
        self.current, self.report = current, report
        self.readings: dict[str, Reading] = {}
        self.info = AccessoryInfo()
        self.last_event: datetime | None = None
        self.connected: bool | None = None
        self.task: asyncio.Task[None] | None = None
        self.retry = 5

    @property
    def has_subscription_result(self) -> bool:
        """Once a session succeeds or fails, never fall back to the startup snapshot."""
        return self.connected is not None

    def value(self, kind: str) -> float | None:
        reading = self.readings.get(kind)
        return reading.value if reading else None

    def _publish(self, kind: str, value: float, received: datetime) -> None:
        self.readings[kind] = Reading(value, received)
        self.report(StreamSignal(kind))

    async def run(self) -> None:
        while True:
            # Inventory removal cancels the task. A transient conflict can
            # clear between coordinator ticks, so keep the supervisor alive.
            if not self.current():
                await asyncio.sleep(CHECK)
                continue
            try:
                await self.listen()
            except Exception:
                # Optional transport errors are never authentication evidence.
                pass
            await asyncio.sleep(random.uniform(self.retry / 2, self.retry))
            self.retry = min(300, self.retry * 2)

    async def listen(self) -> None:
        pairing = IpPairing(self.controller, cast(AbstractPairingData, dict(self._data)))
        try:
            await self._session(pairing)
        finally:
            # Closing a HAP session discards all ev flags. Avoid another request
            # on a broken transport or reconnecting just to unsubscribe.
            try:
                async with asyncio.timeout(SHUTDOWN_TIMEOUT):
                    await pairing.shutdown()
            finally:
                if (transport := pairing.connection.transport) is not None:
                    with suppress(Exception):
                        transport.close()
                if cast(asyncio.Task[None], asyncio.current_task()).cancelling():
                    raise asyncio.CancelledError

    async def _session(self, pairing: IpPairing) -> None:
        detach: Callable[[], None] | None = None
        try:
            async with self.slots, asyncio.timeout(35):
                inventory = await pairing.list_accessories_and_characteristics()
                addresses = EventAddresses()
                keys, info = parse_inventory(inventory, addresses)
                enabled, activity = addresses.enabled, addresses.activity
                if len(enabled) != len(keys):
                    raise ValueError
                transport = pairing.connection.transport
                pending: dict[str, float | None] = {}
                invalid = asyncio.Event()
                missing: set[Address] = set()
                in_flight: set[Address] = set()
                ready = False

                def valid() -> bool:
                    return bool(
                        self.current()
                        and pairing.is_connected
                        and pairing.connection.transport is transport
                        and not invalid.is_set()
                    )

                def receive(rows: Changes) -> None:
                    if not valid():
                        # Even a short conflict can hide a change between
                        # transport checks. Require a fresh session snapshot.
                        invalid.set()
                        return
                    received = dt_util.utcnow()
                    changed = False
                    for address, kind in keys.items():
                        if address not in rows:
                            continue
                        in_flight.discard(address)
                        value = measurement_value(rows[address], kind)
                        if not ready:
                            pending[kind] = value
                        elif value is None:
                            if self.readings.pop(kind, None) is not None:
                                missing.add(address)
                                self.report(StreamSignal(kind))
                        elif value != self.value(kind):
                            missing.discard(address)
                            self._publish(kind, value, received)
                            changed = True
                    if changed:
                        self.last_event = received
                        self.report(StreamSignal.STATUS)

                async def renew() -> None:
                    for aid in dict.fromkeys(aid for aid, _ in enabled):
                        if not valid():
                            raise OSError
                        await _subscribe(pairing, aid, [iid for owner, iid in enabled if owner == aid])
                        if not valid():
                            raise OSError

                detach = pairing.dispatcher_connect(receive)
                await renew()
                # Close the initial read/subscribe race. A notification received
                # while this snapshot is in flight wins for its own field only.
                pending.clear()
                rows = await pairing.get_characteristics(enabled)
                if not valid():
                    raise OSError
                snapshot = {kind: measurement_value(rows.get(address), kind) for address, kind in keys.items()}
                now = dt_util.utcnow()
                self.readings = {k: Reading(v, now) for k, v in (snapshot | pending).items() if v is not None}
                missing.update(address for address, kind in keys.items() if kind not in self.readings)
                self.info = info
                self.connected = ready = True
                self.report(StreamSignal.CONNECTION)

            while True:
                for _ in range(RENEW // CHECK):
                    await asyncio.sleep(CHECK)
                    if not valid():
                        return
                    if missing:
                        # One targeted resync per invalidation. A newer event
                        # cancels the repair for its field, even during the GET.
                        in_flight, missing = missing, set()
                        async with asyncio.timeout(10):
                            rows = await pairing.get_characteristics(list(in_flight))
                        if not valid():
                            return
                        for address in tuple(in_flight):
                            kind = keys[address]
                            value = measurement_value(rows.get(address), kind)
                            if value is not None:
                                self._publish(kind, value, dt_util.utcnow())
                        in_flight.clear()
                async with asyncio.timeout(15):
                    await renew()
                    self.retry = 5
                if activity:
                    try:
                        async with asyncio.timeout(10):
                            flags = await pairing.get_characteristics(list(activity))
                            updated = info.with_activity(activity, flags)
                    except Exception:
                        updated = info.with_activity(activity, {})
                    if valid() and self.info != updated:
                        self.info = updated
                        self.report(StreamSignal.STATUS)
        finally:
            if detach is not None:
                invalid.set()
                detach()
            if self.connected is not False:
                self.connected = False
                self.report(StreamSignal.CONNECTION)
