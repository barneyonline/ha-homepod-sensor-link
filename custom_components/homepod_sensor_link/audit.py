"""Read-only per-device administrator audits without blocking other peers."""

from __future__ import annotations
from .models import Data, Target, Clock, SaveState, ProvisioningBackend
from collections.abc import Awaitable, Callable, Sequence
from .engine import RecoveryEngine, DeviceState


import asyncio
from enum import Enum, auto

from .backend import ADMIN_REJECTIONS, ListPairingsPermissionDenied, SensorIdentityMismatch
from .engine import SafetyFailure, read_error_type

AUDIT_INTERVAL = 7 * 86400
AUDIT_RETRY = 3600
_ADMIN_REJECTED = "RecoveryIdentityRejected"
_PERMISSION_DENIED = "UnpairedError"


def administrator_rejected(state: DeviceState) -> bool:
    """Only replay a confirmed rejection, never an old block or network error."""
    return state.recovery_status == "rejected" and state.recovery_error in (_ADMIN_REJECTED, _PERMISSION_DENIED)


class AuditResult(Enum):
    VERIFIED = auto()
    UNREACHABLE = auto()
    REJECTED = auto()
    IDENTITY_MISMATCH = auto()
    UNSAFE_PAIRINGS = auto()


def _checked_since(state: DeviceState, started: float) -> bool:
    return state.recovery_last_checked is not None and state.recovery_last_checked > started


class RecoveryAudit:
    def __init__(
        self,
        engine: RecoveryEngine,
        backend: ProvisioningBackend,
        save: SaveState,
        notify: Callable[[Target, AuditResult], Awaitable[None]],
        clock: Clock,
        *,
        publish_audit: Callable[[], None] | None = None,
    ) -> None:
        self.engine, self.backend, self.save = engine, backend, save
        self.notify, self.clock = notify, clock
        self.publish_audit = publish_audit

    async def _device(self, target: Target, force: bool) -> Data | None:
        if not self.engine.is_active() or not target.get("recovery", True):
            return None
        state = self.engine.states[target["entry_id"]]
        now = self.clock()
        interval = AUDIT_INTERVAL if state.recovery_status == "verified" else AUDIT_RETRY
        if not force and state.recovery_last_checked is not None and now - state.recovery_last_checked < interval:
            return None
        state.recovery_last_checked = now
        try:
            result = await self.backend.inspect_recovery(target)
        except Exception as error:
            await self.report_failure(target, error, checked_at=now)
            result = {
                "entry_id": target["entry_id"],
                "recovery_admin_verified": False,
                "error_type": state.recovery_error,
            }
        else:
            await self._verified(target, state, self.clock())
        return result

    async def report_failure(self, target: Target, error: Exception, *, checked_at: float | None = None) -> None:
        result = self.record_failure(target["entry_id"], error, checked_at=checked_at)
        await self.notify(target, result)

    def record_failure(self, key: str, error: Exception, *, checked_at: float | None = None) -> AuditResult:
        """Record evidence before a session close can be cancelled."""
        state = self.engine.states[key]
        state.recovery_last_checked = self.clock() if checked_at is None else checked_at
        if isinstance(error, ADMIN_REJECTIONS):
            result = AuditResult.REJECTED
        elif isinstance(error, SensorIdentityMismatch):
            result = AuditResult.IDENTITY_MISMATCH
        elif isinstance(error, SafetyFailure):
            result = AuditResult.UNSAFE_PAIRINGS
        else:
            result = AuditResult.UNREACHABLE
        state.recovery_status = "unreachable" if result is AuditResult.UNREACHABLE else "rejected"
        if result is AuditResult.REJECTED:
            state.recovery_error = (
                _PERMISSION_DENIED if isinstance(error, ListPairingsPermissionDenied) else _ADMIN_REJECTED
            )
        else:
            state.recovery_error = read_error_type(error)
        return result

    async def confirm_recovery_access(self, target: Target) -> None:
        """Resolve prior failures after an independent successful administrator operation."""
        state = self.engine.states[target["entry_id"]]
        if state.recovery_status in ("rejected", "unreachable"):
            state.recovery_last_checked = self.clock()
            await self._verified(target, state, state.recovery_last_checked)

    async def _verified(self, target: Target, state: DeviceState, verified_at: float) -> None:
        """Record a successful administrator check from an audit or reauthentication."""
        state.recovery_status, state.recovery_error = "verified", None
        state.recovery_last_verified = verified_at
        await self.notify(target, AuditResult.VERIFIED)

    def newer_failure(self, key: str, started: float) -> bool:
        state = self.engine.states[key]
        return state.recovery_status != "verified" and _checked_since(state, started)

    async def accept_verified(self, checks: Sequence[tuple[Target, float]]) -> None:
        """Apply completed credential probes once under the caller's engine lock."""
        changed = False
        for target, started in checks:
            state = self.engine.states[target["entry_id"]]
            if _checked_since(state, started):
                continue
            state.recovery_last_checked = started
            await self._verified(target, state, started)
            changed = True
        if changed:
            await self.save(self.engine.snapshot())

    async def check(self, force: bool = False) -> list[Data]:
        async with self.engine.lock:
            if not self.engine.is_active():
                return []
            async with asyncio.TaskGroup() as group:
                tasks = [group.create_task(self._device(target, force)) for target in self.engine.targets]
            results = [result for task in tasks if (result := task.result()) is not None]
            if results:
                await self.save(self.engine.snapshot())
                if force and self.publish_audit is not None:
                    self.publish_audit()
            return results
