"""Bounded recovery policy. No Home Assistant imports or credential logging."""

from __future__ import annotations

from typing import Any, NamedTuple, cast, get_args
from .models import ReadFailure, ReadStage, ReadRoute, Target, Snapshot, PairingRow, Clock, SaveState, Backend
from collections.abc import Awaitable, Callable, Collection


import asyncio
from collections import Counter
from dataclasses import dataclass, field
from pathlib import PurePath
from enum import Enum, auto

INTERVAL = 300
GRACE = 600
COOLDOWN = 3600
WINDOW = 86400
MAX_ATTEMPTS = 3
PUBLICATION_COOLDOWN = 300
PUBLICATION_WINDOW = 3600
PUBLICATION_MAX_ATTEMPTS = 3


def recent_attempts(now: float, *histories: list[float]) -> list[float]:
    """Retain future reservations on a backwards clock jump."""
    return sorted({t for attempts in histories for t in attempts if now - t < WINDOW})


def attempt_limit_reached(now: float, attempts: list[float]) -> bool:
    """Apply one rolling budget to provisioning and automatic recovery."""
    return len(attempts) >= MAX_ATTEMPTS or bool(attempts and now - attempts[-1] < COOLDOWN)


class StreamCheck(Enum):
    SNAPSHOT_REQUIRED = auto()
    DISCONNECTED = auto()
    UNPUBLISHED = auto()
    VERIFIED = auto()


class AuthenticationFailure(Exception):
    """A fresh session explicitly rejected the controller identity."""


class SensorConnectionLost(OSError):
    """A sensor read lost connectivity while a pairing or publication was pending."""


def _pending_failure(error: Exception, fallback: str) -> str:
    if isinstance(error, AuthenticationFailure):
        return "authentication_failed"
    if isinstance(error, SensorConnectionLost):
        return "sensor_connection_lost"
    return fallback


class IncompleteSample(OSError):
    """Authentication and inventory succeeded but a measurement was invalid."""


class SafetyFailure(Exception):
    """An identity, permission, or preservation check failed."""

    block_reason: str | None = None


class RecoveryPaused(OSError):
    """Another recovery owner appeared; no pairing write is permitted."""


_READ_ERRORS = frozenset(
    {
        "Exception",
        "OSError",
        "IncompleteSample",
        "TimeoutError",
        "ValueError",
        "KeyError",
        "TypeError",
        "RuntimeError",
        "ConnectionError",
        "ConnectionRefusedError",
        "ConnectionResetError",
        "ConnectionAbortedError",
        "AuthenticationFailure",
        "SafetyFailure",
        "AccessoryIdMismatch",
        "AccessoryDisconnectedError",
        "AccessoryNotFoundError",
        "UnpairedError",
        "InvalidSignatureError",
        "AuthenticationError",
    }
)


def read_error_type(error: Exception) -> str:
    """Do not copy arbitrary exception names into diagnostics or storage."""
    name = type(error).__name__
    # Keep new safety subtypes compatible with existing stored read histories.
    if isinstance(error, SafetyFailure) and name not in _READ_ERRORS:
        return "SafetyFailure"
    return name if name in _READ_ERRORS else "Exception"


@dataclass
class DeviceState:
    status: str = "starting"
    last_checked: float | None = None
    last_completed: float | None = None
    last_verified: float | None = None
    auth_since: float | None = None
    auth_failures: int = 0
    attempts: list[float] = field(default_factory=list)
    last_repair: float | None = None
    repairs: int = 0
    blocked: bool = False
    reason: str | None = None
    last_error_type: str | None = None
    last_error_location: str | None = None
    last_read_failure: ReadFailure | None = None
    reads: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    last_success_ms: int | None = None
    last_success_route: ReadRoute | None = None
    startup_since: float | None = None
    first_read_ms: int | None = None
    first_verified_ms: int | None = None
    publication_pending: bool = False
    pending_pairing_added: bool = False
    publication_attempts: list[float] = field(default_factory=list)
    recovery_last_checked: float | None = None
    recovery_last_verified: float | None = None
    recovery_status: str = "not_checked"
    recovery_error: str | None = None

    def block(self, error: SafetyFailure, fallback: str = "identity_validation_failed") -> None:
        self.blocked, self.status, self.reason = True, "blocked", error.block_reason or fallback

    def begin_startup(self, now: float) -> None:
        """Keep the original start across HA retries until publication succeeds."""
        if self.startup_since is None:
            self.startup_since = now
            self.first_read_ms = self.first_verified_ms = None

    def record_failure(self, failure: ReadFailure) -> None:
        self.reads += 1
        self.failures += 1
        self.consecutive_failures += 1
        self.last_read_failure = failure

    def record_success(self, now: float, duration_ms: int, route: ReadRoute) -> None:
        self.reads += 1
        self.consecutive_failures = 0
        self.last_success_ms, self.last_success_route = duration_ms, route
        if self.startup_since is not None and self.first_read_ms is None:
            self.first_read_ms = max(duration_ms, round((now - self.startup_since) * 1000))

    def publication_verified(self, now: float) -> None:
        if self.startup_since is not None:
            self.first_verified_ms = max(self.first_read_ms or 0, round((now - self.startup_since) * 1000))
            self.startup_since = None

    def can_retry_read(self) -> bool:
        """Never use a reachability retry for unfinished recovery work."""
        return self.status == "unreachable" and not (
            self.blocked or self.publication_pending or self.pending_pairing_added
        )

    def public(self) -> dict[str, Any]:
        return dict(
            vars(self),
            attempts=list(self.attempts),
            publication_attempts=list(self.publication_attempts),
            last_read_failure=self.last_read_failure and self.last_read_failure.copy(),
        )

    @classmethod
    def restore(cls, value: dict[str, Any]) -> DeviceState:
        if not isinstance(value, dict):
            raise SafetyFailure("invalid_persisted_state")
        value = dict(value)
        # Older owned-device journals used native-prefixed publication fields.
        for old, new in (("native_pending", "publication_pending"), ("native_attempts", "publication_attempts")):
            if old in value and new not in value:
                value[new] = value[old]
        if value.get("status") in ("native_reload_pending", "native_unavailable"):
            value["status"] = {
                "native_reload_pending": "publication_pending",
                "native_unavailable": "publication_unavailable",
            }[value["status"]]
        names = cls.__dataclass_fields__
        state = cls(**{k: v for k, v in value.items() if k in names})
        # Never let malformed storage erase cooldowns through NaN comparisons,
        # reinterpret a blocked flag, or enable recovery after a corrupt restart.
        import math

        timestamps = (
            "startup_since",
            "last_checked",
            "last_completed",
            "last_verified",
            "auth_since",
            "last_repair",
            "recovery_last_checked",
            "recovery_last_verified",
        )

        def finite(number: object) -> bool:
            return type(number) in (int, float) and math.isfinite(cast(float, number))

        if (
            any(getattr(state, key) is not None and not finite(getattr(state, key)) for key in timestamps)
            or any(
                type(getattr(state, key)) is not int or getattr(state, key) < 0
                for key in ("auth_failures", "repairs", "reads", "failures", "consecutive_failures")
            )
            or not state.consecutive_failures <= state.failures <= state.reads
            or (state.last_success_route is not None and state.last_success_route not in get_args(ReadRoute))
            or any(
                value is not None and (type(value) is not int or value < 0)
                for value in (state.last_success_ms, state.first_read_ms, state.first_verified_ms)
            )
            or any(
                type(getattr(state, key)) is not bool
                for key in ("blocked", "publication_pending", "pending_pairing_added")
            )
            or any(
                not isinstance(getattr(state, key), list) or not all(finite(t) for t in getattr(state, key))
                for key in ("attempts", "publication_attempts")
            )
        ):
            raise SafetyFailure("invalid_persisted_state")
        failure = state.last_read_failure
        if failure is not None and not (
            isinstance(failure, dict)
            and failure.keys() == {"time", "stage", "route", "type", "duration_ms"}
            and finite(failure["time"])
            and failure["stage"] in get_args(ReadStage)
            and failure["route"] in get_args(ReadRoute)
            and isinstance(failure["type"], str)
            and failure["type"] in _READ_ERRORS
            and type(failure["duration_ms"]) is int
            and failure["duration_ms"] >= 0
        ):
            raise SafetyFailure("invalid_persisted_state")
        # A failed repair may already have reached the accessory; retain pending
        # publication conservatively without ever re-adding an accepted pairing.
        if state.status == "repair_failed":
            state.publication_pending = True
        return state


class PairingFingerprint(NamedTuple):
    identifier: str
    public_key: str
    permissions: int

    @classmethod
    def from_pairing_fields(cls, identifier: str, public_key: str, permissions: int) -> PairingFingerprint:
        """Normalise public key case only. Callers validate the pairing fields."""
        return cls(identifier, public_key.lower(), permissions)


def canonical(rows: list[PairingRow]) -> Counter[PairingFingerprint]:
    """Include identifier, public key and permission, preserving multiplicity."""
    try:
        if not isinstance(rows, list) or not rows:
            raise ValueError
        ids = set()
        fingerprints: Counter[PairingFingerprint] = Counter()
        for row in rows:
            identifier, key, permission = row["pairingId"], row["publicKey"], row["permissions"]
            if (
                not isinstance(identifier, str)
                or not identifier
                or identifier in ids
                or len(bytes.fromhex(key)) != 32
                or type(permission) is not int
                or permission not in (0, 1)
            ):
                raise ValueError
            ids.add(identifier)
            fingerprints[PairingFingerprint.from_pairing_fields(identifier, key, permission)] += 1
        return fingerprints
    except (KeyError, TypeError, AttributeError, ValueError):
        raise SafetyFailure("invalid_pairing_list") from None


class RecoveryEngine:
    """Check dedicated controller sessions and restore only their absent pinned pairing."""

    def __init__(
        self,
        targets: list[Target],
        backend: Backend,
        save: SaveState,
        refresh_publication: Callable[[Target], Awaitable[None]],
        notify: Callable[[Target, DeviceState, bool], Awaitable[None]],
        clock: Clock,
        states: Snapshot | None = None,
        verify_publication: Callable[[Target], Awaitable[None]] | None = None,
        automatic_recovery: bool = True,
        is_active: Callable[[], bool] | None = None,
        check_completed: Callable[[str], None] | None = None,
        check_stream: Callable[[Target], Awaitable[StreamCheck]] | None = None,
        can_repair: Callable[[str], bool] | None = None,
    ) -> None:
        self.targets = targets
        self.backend = backend
        self.save = save
        self.refresh_publication = refresh_publication
        self.notify = notify
        self.clock = clock
        self.verify_publication = verify_publication
        self.automatic_recovery = automatic_recovery
        self.is_active = is_active or (lambda: True)
        self.check_completed = check_completed or (lambda _key: None)
        self.check_stream = check_stream
        self.can_repair = can_repair or (lambda _key: True)
        if states is not None and not isinstance(states, dict):
            raise SafetyFailure("invalid_persisted_state")
        self.started = clock()
        self.states = {t["entry_id"]: DeviceState.restore((states or {}).get(t["entry_id"], {})) for t in targets}
        self.lock = asyncio.Lock()

    def snapshot(self) -> Snapshot:
        now = self.clock()
        snapshot = {key: value.public() for key, value in self.states.items()}
        for state in snapshot.values():
            state["attempts"] = recent_attempts(now, state["attempts"])
        return snapshot

    async def check_all(self, check_devices: Callable[[], Awaitable[None]] | None = None) -> None:
        if check_devices is None and self.lock.locked():
            return
        async with self.lock:
            if not self.is_active():
                return
            if check_devices is None:
                await self.check_targets(self.targets)
            else:
                await check_devices()
            await self.save(self.snapshot())

    async def check_targets(self, targets: list[Target], *, verified_reports: Collection[str] = ()) -> None:
        async with asyncio.TaskGroup() as group:
            for target in targets:
                group.create_task(self.check_target(target, report_verified=target["entry_id"] in verified_reports))

    async def check_target(self, target: Target, *, report_verified: bool = False, read_only: bool = False) -> None:
        """Check a device under the lock, optionally using a report verified in this poll."""
        if self.is_active():
            await self._check(target, report_verified=report_verified, read_only=read_only)
            key = target["entry_id"]
            self.states[key].last_completed = self.clock()
            self.check_completed(key)

    async def _check(self, target: Target, *, report_verified: bool, read_only: bool) -> None:
        state = self.states[target["entry_id"]]
        now = self.clock()
        state.last_checked = now
        state.attempts = recent_attempts(now, state.attempts)
        state.publication_attempts = [t for t in state.publication_attempts if now - t < PUBLICATION_WINDOW]
        if state.blocked:
            return
        verify = self.verify_publication
        reuse_report = False
        if report_verified and not state.publication_pending and verify is not None:
            # A peer check may have outlasted the reports or an entity may
            # have been removed while the poll was waiting for that peer.
            try:
                await verify(target)
            except (OSError, SafetyFailure):
                pass
            else:
                reuse_report = True
        recovery_enabled = self.automatic_recovery and target.get("recovery", True)
        stream_check = StreamCheck.SNAPSHOT_REQUIRED
        try:
            if not reuse_report:
                if self.check_stream and not target.get("expected_pairings"):
                    stream_check = await self.check_stream(target)
                # A prior publication failure needs an independent snapshot
                # once both entities can report again. Never clear this
                # checkpoint from cached subscription data.
                if state.publication_pending and recovery_enabled and stream_check is StreamCheck.VERIFIED:
                    # The independent pair-verify succeeded. A rejection
                    # during the snapshot starts a new failure sequence.
                    state.auth_since, state.auth_failures = None, 0
                    stream_check = StreamCheck.SNAPSHOT_REQUIRED
                if stream_check is StreamCheck.SNAPSHOT_REQUIRED:
                    await self.backend.read_ha(target)
        except AuthenticationFailure:
            state.last_error_type, state.last_error_location = "AuthenticationFailure", None
            if read_only:
                # A reachability retry cannot advance the repair policy.
                state.status, state.reason = "authentication_failed", None
                return
            state.auth_failures += 1
            if state.auth_since is None:
                state.auth_since = now
            state.status = "authentication_failed"
        except SafetyFailure as error:
            state.block(error)
            await self.notify(target, state, False)
            return
        except Exception as error:
            # Retain only code location and exception class, never exception
            # messages, locals, key material, or remote response contents.
            trace = error.__traceback__
            while trace is not None and trace.tb_next is not None:
                trace = trace.tb_next
            state.last_error_type = read_error_type(error)
            if trace is None:
                state.last_error_location = None
            else:
                code = trace.tb_frame.f_code
                state.last_error_location = f"{PurePath(code.co_filename).name}:{trace.tb_lineno}:{code.co_name}"
            if isinstance(error, IncompleteSample):
                state.status, state.reason = "publication_unavailable", "sensor_reports_not_fresh"
            else:
                state.status, state.reason = "unreachable", "discovery_or_read_failed"
            state.auth_since, state.auth_failures = None, 0
            await self._notify_after_grace(target, state, now)
            return
        else:
            state.auth_since, state.auth_failures = None, 0
            if stream_check is not StreamCheck.SNAPSHOT_REQUIRED:
                # Only a fresh independent login can reset authentication failures.
                # A lost notification channel never reserves a publication or repair.
                if stream_check is StreamCheck.VERIFIED:
                    if state.publication_pending:
                        state.status, state.reason = "publication_pending", "automatic_recovery_disabled"
                        return
                    state.publication_verified(self.clock())
                    await self._healthy(target, state)
                    return
                if stream_check is StreamCheck.DISCONNECTED:
                    state.status, state.reason = "unreachable", "event_stream_unavailable"
                else:
                    state.status, state.reason = "publication_unavailable", "sensor_reports_not_fresh"
                await self._notify_after_grace(target, state, now)
                return
            # A normal poll already publishes both measurements. Check those reports
            # before spending a retry. Accepted pairing repairs keep their own checkpoint.
            pending_repair = state.publication_pending and state.pending_pairing_added and recovery_enabled
            if not reuse_report and not pending_repair and verify is not None:
                try:
                    await verify(target)
                except SafetyFailure as error:
                    state.block(error, "sensor_inventory_changed")
                    await self.notify(target, state, False)
                    return
                except Exception:
                    if read_only or not recovery_enabled:
                        state.status, state.reason = "publication_unavailable", "sensor_reports_not_fresh"
                        return
                    if not state.publication_pending:
                        state.publication_pending = True
                        await self.save(self.snapshot())
                else:
                    if recovery_enabled:
                        state.publication_pending = False
            if state.publication_pending and not recovery_enabled:
                state.status, state.reason = "publication_pending", "automatic_recovery_disabled"
            elif state.publication_pending:
                await self._finish_publication(target, state)
            else:
                await self._healthy(target, state)
            return

        if not self.is_active():
            return
        if state.pending_pairing_added:
            state.reason = "accepted_pairing_authentication_failed"
            return
        if not self.automatic_recovery or not target.get("recovery", True):
            state.reason = "automatic_recovery_disabled"
            return
        if not self.can_repair(target["entry_id"]):
            state.reason = "resume_required"
            return
        if state.auth_failures < 3 or now - state.auth_since < GRACE or now - self.started < GRACE:
            return
        if attempt_limit_reached(now, state.attempts):
            state.status, state.reason = "cooldown", "repair_rate_limit"
            await self.notify(target, state, False)
            return

        # Persist the attempt BEFORE any pairing write, surviving restart or failure.
        state.attempts.append(now)
        state.status, state.reason = "repairing", None
        state.publication_pending = True
        await self.save(self.snapshot())
        try:
            added = await self.backend.restore_missing(target)
            state.pending_pairing_added = state.pending_pairing_added or added
            await self.save(self.snapshot())
            # Independently verify our dedicated private key before publishing owned sensor reports.
            await self.backend.read_ha(target)
        except SafetyFailure as error:
            state.block(error, "repair_safety_check_failed")
            await self.notify(target, state, False)
            return
        except Exception as error:
            state.status = "repair_failed"
            state.reason = _pending_failure(error, "recovery_or_publication_failed")
            await self.notify(target, state, False)
            return
        await self._finish_publication(target, state)

    async def _notify_after_grace(self, target: Target, state: DeviceState, now: float) -> None:
        if state.last_verified is None or now - state.last_verified >= GRACE:
            await self.notify(target, state, False)

    async def _finish_publication(self, target: Target, state: DeviceState) -> None:
        """Retry pending owned sensor publication without re-adding an accepted pairing."""
        now = self.clock()
        if len(state.publication_attempts) >= PUBLICATION_MAX_ATTEMPTS or (
            state.publication_attempts and now - state.publication_attempts[-1] < PUBLICATION_COOLDOWN
        ):
            state.status, state.reason = "publication_pending", "publication_rate_limit"
            await self.notify(target, state, False)
            return
        state.publication_attempts.append(now)
        state.status, state.reason = "publication_pending", None
        await self.save(self.snapshot())
        try:
            await self.refresh_publication(target)
            if self.verify_publication is not None:
                await self.verify_publication(target)
        except SafetyFailure as error:
            state.block(error, "sensor_inventory_changed")
            await self.notify(target, state, False)
            return
        except Exception as error:
            state.status = "publication_pending"
            state.reason = _pending_failure(error, "sensor_publication_failed")
            await self.notify(target, state, False)
            return
        state.publication_pending = False
        added = state.pending_pairing_added
        state.pending_pairing_added = False
        state.auth_since, state.auth_failures = None, 0
        if added:
            state.repairs += 1
        await self._healthy(target, state, repaired=added)
        await self.save(self.snapshot())

    async def _healthy(self, target: Target, state: DeviceState, repaired: bool = False) -> None:
        recovered = state.status not in ("healthy", "starting")
        state.status, state.reason = "healthy", None
        state.last_error_type, state.last_error_location = None, None
        state.last_verified = self.clock()
        if repaired:
            state.last_repair = state.last_verified
        if recovered:
            await self.notify(target, state, True)
