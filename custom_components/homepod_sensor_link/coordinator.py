"""Typed coordinator runtime, per-device work and owned registry lifecycle."""

from __future__ import annotations

from typing import cast
from .repairs import ConnectionRepairs, create_issue
from .models import Data, Target, Record, Snapshot, Readings, Backend, ProvisioningBackend
from collections.abc import AsyncIterator, Callable, Awaitable, Sequence
from contextlib import asynccontextmanager
from functools import partial
from time import monotonic
from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from datetime import datetime
from zeroconf.asyncio import AsyncZeroconf


import asyncio
from asyncio import sleep
from dataclasses import dataclass
from datetime import timedelta
import logging
from copy import deepcopy
import os
from pathlib import Path
import stat

from aiohomekit.controller.ip import IpController
from aiohomekit.exceptions import AccessoryDisconnectedError, AccessoryNotFoundError
from homeassistant.components import persistent_notification
from homeassistant.core import CoreState
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.util import dt as dt_util

from .events import EventStream, StreamSignal
from .accessory import AccessoryInfo, ClimateSample
from .backend import (
    ListPairingsPermissionDenied,
    ADMIN_REJECTIONS,
    RecoveryIdentityRejected,
    HomeKitBackend,
    check_current,
    trace_read,
    read_stage,
    read_route,
    session_rejected,
)
from .audit import AuditResult, RecoveryAudit, administrator_rejected
from .credentials import DOMAIN, validate_target
from .engine import (
    INTERVAL,
    RecoveryEngine,
    StreamCheck,
    SensorConnectionLost,
    SafetyFailure,
    AuthenticationFailure,
    IncompleteSample,
    DeviceState,
    recent_attempts,
    read_error_type,
)
from .provisioning import Provisioner, VerifiedRecovery, boot_id, has_sensor_access
from .vault import JournalSyncError, Vault, VaultStates, async_drain_future, same_management_revision
from .watchdog import HeartbeatWatchdog

_LOGGER = logging.getLogger(__name__)
OWNER = DOMAIN + ".owner"
STARTUP_SAMPLE_MAX_AGE = 30
RETRY_OFFSETS = (10, 30, 60)
RETRY_WAKE_TOLERANCE = 1.0
READING_LIFETIME = 2 * INTERVAL


type HomePodConfigEntry = ConfigEntry[Runtime]


@dataclass(frozen=True)
class _StartupSample:
    target: Target
    reported_at: datetime
    captured_at: float


@dataclass(frozen=True)
class _StartupHandoff:
    forward_platforms: Callable[[], Awaitable[None]]
    ready: asyncio.Future[None]


class RecoveryVerificationPending(SafetyFailure):
    """An unresolved pairing checkpoint still needs the administrator."""


def conflicting_recovery(hass: HomeAssistant) -> bool:
    # Conflict detection only: no legacy import, compatibility engine or migration.
    return any(
        e.disabled_by is None or e.state.value == "loaded"
        for e in hass.config_entries.async_entries("homepod_recovery")
    )


def _validate_record(record: Record) -> None:
    """Apply the same identity checks whenever a stored record enters polling."""
    if (
        type(record["target"].get("recovery", True)) is not bool
        or type(record.get("cancelled", False)) is not bool
        or type(record.get("commissioned", False)) is not bool
    ):
        raise SafetyFailure("invalid_persisted_policy")
    target = record["target"]
    if record["phase"] in ("needs_credentials", "transition_required"):
        return
    try:
        validate_target(target, record.get("source_pin"))
        if target.get("recovery", True) and has_sensor_access(record) and "source" not in target:
            raise ValueError
    except Exception:
        # Invalid devices are isolated; no mutation can run for them.
        record.update(phase="blocked", error="identity_validation_failed")


def _commissioned(record: Record) -> bool:
    """Active devices from older inventories may lack the explicit flag."""
    return record["phase"] == "active" or record.get("commissioned") is True


def _ready_for_initial_check(record: Record) -> bool:
    return record.get("phase") == "prepared" and not record.get("cancelled")


def validate_state_location(config_dir: str) -> None:
    storage = Path(config_dir) / ".storage"
    if storage.is_symlink():
        raise SafetyFailure("unsafe_state_storage")
    location = storage / (DOMAIN + ".state")
    try:
        info = location.lstat()
    except FileNotFoundError:
        return
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise SafetyFailure("unsafe_state_storage")


def remove_owned_registry(hass: HomeAssistant, entry_id: str, key: str) -> None:
    devices, entities = dr.async_get(hass), er.async_get(hass)
    for device in list(dr.async_entries_for_config_entry(devices, entry_id)):
        if (DOMAIN, key) not in device.identifiers:
            continue
        associated = list(er.async_entries_for_device(entities, device.id))
        foreign = any(entity.platform != DOMAIN or entity.config_entry_id != entry_id for entity in associated)
        for entity in associated:
            if entity.platform == DOMAIN and entity.config_entry_id == entry_id:
                entities.async_remove(entity.entity_id)
        if not foreign:
            devices.async_remove_device(device.id)


def _clear_administrator_alert(hass: HomeAssistant, key: str) -> None:
    ir.async_delete_issue(hass, DOMAIN, "administrator_" + key)
    _dismiss_admin_notification(hass, key)


def _dismiss_admin_notification(hass: HomeAssistant, key: str) -> None:
    persistent_notification.async_dismiss(hass, DOMAIN + "_access_" + key)


def clear_device_issues(hass: HomeAssistant, key: str) -> None:
    _clear_administrator_alert(hass, key)
    ir.async_delete_issue(hass, DOMAIN, "access_" + key)
    _dismiss_sensor_notifications(hass, key)


def _dismiss_sensor_notifications(hass: HomeAssistant, key: str) -> None:
    for suffix in (key, key + "_recovered"):
        persistent_notification.async_dismiss(hass, DOMAIN + "_" + suffix)


def forget_devices(hass: HomeAssistant, entry: HomePodConfigEntry, removed: set[str]) -> None:
    """Finish a committed deletion, including after an interrupted HA save."""
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "device_keys": [key for key in entry.data["device_keys"] if key not in removed],
            "pins": {k: v for k, v in entry.data.get("pins", {}).items() if k not in removed},
            "admin_pins": {k: v for k, v in entry.data.get("admin_pins", {}).items() if k not in removed},
        },
    )
    for key in removed:
        ConnectionRepairs.for_entry(hass, entry.entry_id).clear(key)
        remove_owned_registry(hass, entry.entry_id, key)
        clear_device_issues(hass, key)


type DeferredError = asyncio.CancelledError | JournalSyncError


async def _complete_write(
    write: Awaitable[bool | None], visible: Callable[[], bool]
) -> tuple[bool, DeferredError | None]:
    """Let callers reconcile a visible change before propagating a late failure."""
    try:
        return await write is not False, None
    except (asyncio.CancelledError, JournalSyncError) as error:
        if not visible():
            raise
        return True, error


async def delete_credentials(vault: Vault, key: str, entry_id: str) -> DeferredError | None:
    """Finish cleanup before propagating failures after journal replacement."""
    _, deferred_error = await _complete_write(
        vault.remove(key, entry_id=entry_id), lambda: vault.removal_committed(key, entry_id)
    )
    return deferred_error


class Runtime:
    def __init__(
        self,
        hass: HomeAssistant,
        entry: HomePodConfigEntry,
        targets: list[Target],
        controller: IpController,
        zeroconf_instance: AsyncZeroconf,
        vault: Vault | None = None,
    ) -> None:
        self.hass, self.entry, self.targets = hass, entry, targets
        self.controller, self.vault = controller, vault
        self.store: VaultStates | Store[Snapshot] = (
            VaultStates(vault) if vault else Store(hass, 1, DOMAIN + ".state", private=True, atomic_writes=True)
        )
        self.sensor_issues: dict[str, tuple[str, str]] = {}
        self.admin_checks: dict[str, tuple[AuditResult, str]] = {}
        self.readings: dict[str, tuple[datetime, Readings]] = {}
        self.streams: dict[str, EventStream] = {}
        self._snapshot_reads: set[str] = set()
        self._closing_streams: dict[str, asyncio.Task[None]] = {}
        self._stream_slots = asyncio.Semaphore(4)
        self._events_enabled = False
        self._expiry: dict[str, asyncio.TimerHandle] = {}
        self.entities: dict[str, dict[str, str]] = {}
        self.measurement_listeners: dict[str, set[Callable[[], None]]] = {}
        self.pending_tasks: dict[str, asyncio.Task[None]] = {}
        self.preflight_task: asyncio.Task[None] | None = None
        self._state_dirty = False
        self._block_save_pending = False
        self._checkpoint_lock = asyncio.Lock()
        self.name_refresh_task: asyncio.Task[None] | None = None
        self.cancel_name_retry: Callable[[], None] | None = None
        self._startup_samples: dict[str, _StartupSample] = {}
        self.retry_task: asyncio.Task[None] | None = None
        self._retry_keys: set[str] = set()
        self._lost_snapshots: set[str] = set()
        self._denied_checks: set[str] = set()
        self._use_startup_samples = False
        self.setup_pending = False
        self.records: dict[str, Record] = {}
        self.stopped = self.closed = False
        self._stop_lock = asyncio.Lock()
        self._runtime_listener: Callable[[], None] | None = None
        self.connections = ConnectionRepairs.for_entry(hass, entry.entry_id)
        self._offline_retry = False
        self.watchdog = HeartbeatWatchdog(
            hass,
            entry.entry_id,
            self.monitored_devices,
            self._device_name,
            lambda: not self.stopped and hass.state == CoreState.running and not conflicting_recovery(hass),
        )
        self.backend = HomeKitBackend(controller, zeroconf_instance)
        self.coordinator = DataUpdateCoordinator(
            hass,
            _LOGGER,
            config_entry=entry,
            name="HomePod Sensor Link",
            update_interval=timedelta(seconds=INTERVAL),
            update_method=self.update,
        )

    async def initialize(self) -> None:
        if not self.vault:
            await self.hass.async_add_executor_job(validate_state_location, self.hass.config.config_dir)
        saved = await self.store.async_load()
        self.saved = {} if saved is None else saved
        if not isinstance(self.saved, dict):
            raise SafetyFailure("invalid_persisted_state")
        for saved_state in self.saved.values():
            DeviceState.restore(saved_state)
        self.records = (
            {key: r for key, r in self.vault.records().items() if key in self.entry.data["device_keys"]}
            if self.vault
            else {t["entry_id"]: {"target": t, "phase": "active", "name": "HomePod"} for t in self.targets}
        )
        for key, record in self.records.items():
            # Retire alerts from versions that also posted persistent notifications.
            _dismiss_sensor_notifications(self.hass, key)
            _dismiss_admin_notification(self.hass, key)
            DeviceState.restore(
                {
                    "attempts": record.get("onboarding_attempts", []),
                    "last_checked": record.get("last_onboarding_attempt"),
                }
            )
            _validate_record(record)
        self.engine = RecoveryEngine(
            self.targets,
            Backend(self.backend.read_ha, self.backend.restore_missing),
            self.save_state,
            self.refresh_publication,
            self.notify,
            lambda: dt_util.utcnow().timestamp(),
            self.saved,
            verify_publication=self.verify_publication,
            check_stream=self._check_stream,
            automatic_recovery=True,
            is_active=lambda: not self.stopped and not self.setup_pending and not conflicting_recovery(self.hass),
            check_completed=self._check_completed,
            # Verified sensors can publish while setup is unfinished. Only
            # commissioned controllers qualify for automatic pairing writes.
            can_repair=lambda key: _commissioned(self.records[key]),
        )
        self.backend.write_allowed = self.engine.is_active
        if self.vault:
            self.backend.before_write = partial(self.persist_pairing_checkpoint, before_write=True)
            self.backend.after_write = self.persist_pairing_checkpoint
        # Keep the real backend for audit/provisioning and wrap successful owned
        # samples to publish through actual HA entities before health succeeds.
        operations = ProvisioningBackend(
            partial(self._observe_recovery, self.backend.read_ha),
            partial(self._observe_recovery, self.backend.restore_missing, administrator=True),
            self.backend.inspect_recovery,
            partial(self._observe_recovery, self.backend.pairing_present, administrator=True),
        )
        self.engine.backend = Backend(self.read_target, operations.restore_missing)
        self.audit = RecoveryAudit(
            self.engine,
            operations,
            self.save_state,
            self.notify_access,
            lambda: dt_util.utcnow().timestamp(),
            publish_audit=self._publish_inventory,
        )
        self.provisioner = Provisioner(
            cast(Vault, self.vault),
            operations,
            lambda: dt_util.utcnow().timestamp(),
            boot_id(self.hass),
            config_entry_id=self.entry.entry_id,
        )
        self.sync_targets()
        # A blocked device can skip the next audit or no longer participate at all.
        for key, record in self.records.items():
            if (
                administrator_rejected(self.engine.states[key])
                and not record.get("cancelled")
                and "source" in record["target"]
            ):
                await self.notify_access(record["target"], AuditResult.REJECTED)
        self.coordinator.async_set_updated_data(self.engine.snapshot())
        # Disabling every diagnostic/measurement entity must not silently
        # disable the configured five-minute recovery watchdog.
        if self._runtime_listener is None:
            self._runtime_listener = self.coordinator.async_add_listener(self.sync_events)

    def start_events(self) -> None:
        self._events_enabled = True
        # After setup hands off to HA, preflight can still own the engine
        # lock. Only use samples published by this startup, never saved health.
        if self.preflight_task and not self.preflight_task.done():
            for key in self._startup_samples:
                self._start_preflight_stream(key)

    def _start_preflight_stream(self, key: str) -> None:
        target = self.records[key]["target"]
        if self._events_enabled and not self.engine.states[key].publication_pending and self._can_activate(target):
            self._start_if_ready(key, preflight=True)

    def _check_completed(self, key: str) -> None:
        self.watchdog.completed(key)
        state = self.engine.states[key]
        # The engine can defer or skip its alert while automatic repair is pending.
        self._report_access_failure(key, state, completed=True)
        self._denied_checks.discard(key)
        if self._events_enabled and self._use_startup_samples:
            self._start_if_ready(key)

    def _end_stream(self, key: str) -> None:
        if stream := self.streams.pop(key, None):
            task = cast(asyncio.Task[None], stream.task)
            task.cancel()
            self._closing_streams[key] = task
            task.add_done_callback(lambda _: self._closed_stream(key))
            self._cancel_expiry(key)
            self.readings.pop(key, None)
            if self._events_enabled and key in self.records:
                self._notify_reading_removed(key)

    def _closed_stream(self, key: str) -> None:
        self._closing_streams.pop(key)
        self.sync_events()

    def _eligible(self, key: str) -> bool:
        record = self.records[key]
        return record["phase"] == "active" and not record.get("cancelled") and not self.is_blocked(key)

    def sync_events(self) -> None:
        if not self._events_enabled:
            return
        running = self.engine.is_active() and self.hass.state == CoreState.running
        for key in tuple(self.streams):
            if not running or not self.streams[key].current():
                self._end_stream(key)
        if running:
            for key in self.records:
                self._start_if_ready(key)

    def _start_if_ready(self, key: str, *, preflight: bool = False) -> None:
        state = self.engine.states[key]
        target = self.records[key]["target"]
        if (
            key not in self.streams
            and key not in self._closing_streams
            and key not in self._snapshot_reads
            and self._eligible(key)
            and not target.get("expected_pairings")
            and self.engine.is_active()
            and self.hass.state == CoreState.running
            and (
                preflight
                or state.status in ("healthy", "publication_pending", "publication_unavailable")
                or state.reason == "event_stream_unavailable"
            )
        ):
            self._start_stream(key, target)

    def _start_stream(self, key: str, target: Target) -> None:
        data = deepcopy(check_current(target))

        def current() -> bool:
            record = self.records.get(key)
            return bool(
                self.streams.get(key) is stream
                and record
                and self._eligible(key)
                and record["target"].get("pairing") == data
                and self.engine.is_active()
            )

        def report(kind: StreamSignal) -> None:
            if self.streams.get(key) is not stream:
                return
            if kind is StreamSignal.CONNECTION:
                if stream.connected:
                    # A fresh subscription and snapshot resolve the outage only.
                    self.connections.clear(key)
                    self._report_revisions(key, stream.info)
                else:
                    self._connection_lost(key)
                self._report_measurements(key)
            elif kind is not StreamSignal.STATUS:
                async_dispatcher_send(self.hass, self.measurement_signal(key, kind.value))
                return
            async_dispatcher_send(self.hass, self.status_signal(key))

        stream = self.streams[key] = EventStream(self.controller, data, self._stream_slots, current, report)
        stream.task = self.hass.async_create_background_task(
            stream.run(), "HomePod climate subscription", eager_start=False
        )

    def _reported_since(self, entity_id: str, received: datetime) -> bool:
        state = self.hass.states.get(entity_id)
        return state is not None and state.state not in ("unknown", "unavailable") and state.last_reported >= received

    async def _check_stream(self, target: Target) -> StreamCheck:
        key = target["entry_id"]
        stream = self.streams.get(key)
        if stream is None:
            return StreamCheck.SNAPSHOT_REQUIRED
        # A separate pair-verify keeps repair evidence independent of the
        # persistent connection. No temperature or humidity GET on this path.
        async with self.backend.session(target):
            pass
        if not stream.current() or not stream.connected:
            return StreamCheck.DISCONNECTED
        ids = self.entities.get(key, {})
        published = all(
            kind in stream.readings and kind in ids and self._reported_since(ids[kind], stream.readings[kind].received)
            for kind in ("temperature", "humidity")
        )

        return StreamCheck.VERIFIED if published else StreamCheck.UNPUBLISHED

    def monitored_devices(self) -> set[str]:
        return {
            key
            for key, record in self.records.items()
            if record["phase"] not in ("needs_credentials", "blocked", "transition_required")
            and not record.get("cancelled")
            and not self.engine.states[key].blocked
        }

    def sync_targets(self) -> None:
        if any(record["phase"] == "transition_required" for record in self.records.values()):
            create_issue(
                self.hass,
                "controller_transition",
                "controller_transition",
                self.entry.entry_id,
                ir.IssueSeverity.WARNING,
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, "controller_transition")
        self.targets = [r["target"] for r in self.records.values()]
        self.engine.targets = [
            r["target"] for r in self.records.values() if has_sensor_access(r) and not r.get("cancelled")
        ]
        now = self.engine.clock()
        for key, record in self.records.items():
            state = self.engine.states.setdefault(key, DeviceState())
            state.attempts = recent_attempts(now, state.attempts, record.get("onboarding_attempts", []))
            if record.get("cancelled"):
                self.admin_checks.pop(key, None)
                _clear_administrator_alert(self.hass, key)
            if self.is_blocked(key):
                # A pending device can be blocked before it joins the polling engine.
                self._access_error(key, "blocked", state.reason if state.blocked else record.get("error"))
            elif record.get("cancelled") or record["phase"] in ("needs_credentials", "transition_required"):
                self.connections.clear(key)
        self.watchdog.check()
        self.sync_events()

    async def accept_inventory(
        self,
        data: Data | Callable[[dict[str, Record]], Data],
        *,
        recovery: VerifiedRecovery | None = None,
        verified_checks: Sequence[tuple[str, float]] = (),
    ) -> dict[str, Record]:
        """Accept guided per-device results without unloading healthy peers."""
        async with self.engine.lock:
            if self.stopped:
                raise SafetyFailure("runtime_stopped")
            vault = cast(Vault, self.vault)
            records = vault.records()
            if recovery is not None:
                device = recovery.record["target"]["entry_id"]
                if device not in records or not same_management_revision(
                    vault.record_revision(device), recovery.revision
                ):
                    raise SafetyFailure("configured_inventory_changed")
                recovery.record["name"] = records[device]["name"]
                records[device] = recovery.record
            if callable(data):
                data = data(records)
            selected = {key: records[key] for key in data["device_keys"]}
            for key, record in selected.items():
                _validate_record(record)
            deferred_error = None
            if recovery is not None:
                if recovery.record["phase"] == "blocked":
                    raise SafetyFailure("safety_blocked")
                deferred_error = await self._commit_policy(device, recovery.record, vault.record_revision(device))
            new_prepared_keys = {
                key
                for key, record in selected.items()
                if _ready_for_initial_check(record) and not _ready_for_initial_check(self.records.get(key, {}))
            }
            self.records = selected
            self.hass.config_entries.async_update_entry(self.entry, data=data)
            self.sync_targets()
            await self._publish_verified_checks(
                [
                    (selected[key]["target"], started)
                    for key, started in verified_checks
                    if selected[key]["target"].get("recovery", True) and not selected[key].get("cancelled")
                ]
            )
        if new_prepared_keys:
            self.entry.async_create_background_task(
                self.hass,
                self._check_new_devices(new_prepared_keys),
                "HomePod Sensor Link initial sensor check",
                eager_start=False,
            )
        if deferred_error is not None:
            raise deferred_error
        return selected

    async def _publish_verified_checks(self, checks: Sequence[tuple[Target, float]]) -> None:
        try:
            await self.audit.accept_verified(checks)
        except (SafetyFailure, OSError, ValueError):
            # The policy is already durable. A diagnostic save can be retried
            # by the next poll without misreporting the policy change as failed.
            self._report_check_failure()
        finally:
            self._publish_inventory()

    def _publish_inventory(self) -> None:
        # Inventory changes are not full polls and must not reset their interval or health.
        self.coordinator.data = self.engine.snapshot()
        self.coordinator.async_update_listeners()

    def status_signal(self, key: str) -> str:
        return f"{DOMAIN}_status_{self.entry.entry_id}_{key}"

    def measurement_signal(self, key: str, kind: str) -> str:
        return f"{self.status_signal(key)}_{kind}"

    async def _check_new_devices(self, keys: set[str]) -> None:
        if self.hass.state != CoreState.running:
            return
        try:
            await self.engine.check_all(partial(self._check_devices, keys))
        except Exception:
            self._report_check_failure()
        if not self.stopped:
            self._publish_inventory()

    def publish(self, target: Target, values: Readings) -> None:
        key = target["entry_id"]
        previous = self.readings.get(key)
        self.readings[key] = (dt_util.utcnow(), values)
        self._cancel_expiry(key)
        self._expiry[key] = self.hass.loop.call_later(READING_LIFETIME, self._expire_reading, key)
        # Report this device synchronously before verify_publication checks HA's
        # last_reported timestamps. The final coordinator update publishes
        # health/inventory once, without an inventory-wide broadcast per read.
        self._report_measurements(key)
        # Another device may stall the poll past the old sample's expiry.
        info = self._sample_info(self.readings[key])
        if self._sample_info(previous).activity != info.activity:
            async_dispatcher_send(self.hass, self.status_signal(key))
        self._report_revisions(key, info)

    def _report_revisions(self, key: str, info: AccessoryInfo) -> None:
        try:
            self._update_revisions(key, info)
        except Exception:
            _LOGGER.debug("Unable to update optional accessory revisions")

    def measurement_stream(self, key: str) -> EventStream | None:
        """The startup snapshot only applies until the first subscription outcome."""
        stream = self.streams.get(key)
        return stream if stream and stream.has_subscription_result else None

    def accessory_info(self, key: str) -> AccessoryInfo:
        if stream := self.measurement_stream(key):
            return stream.info if stream.connected else AccessoryInfo()
        return self._sample_info(self.fresh_reading(key))

    @staticmethod
    def _sample_info(sample: tuple[datetime, Readings] | None) -> AccessoryInfo:
        if sample and isinstance(sample[1], ClimateSample):
            return sample[1].info
        return AccessoryInfo()

    def _update_revisions(self, key: str, info: AccessoryInfo) -> None:
        if not (info.firmware or info.hardware):
            return
        registry = dr.async_get(self.hass)
        device = registry.async_get_device_by_identifier((DOMAIN, key), self.entry.entry_id)
        if device is None:
            return
        sw = info.firmware or device.sw_version
        hw = info.hardware or device.hw_version
        if (sw, hw) != (device.sw_version, device.hw_version):
            registry.async_update_device(device.id, sw_version=sw, hw_version=hw)

    def _cancel_expiry(self, key: str) -> None:
        if timer := self._expiry.pop(key, None):
            timer.cancel()

    def _expire_reading(self, key: str) -> None:
        # This must run even when a poll is stalled holding the engine lock.
        self._expiry.pop(key)
        self.readings.pop(key)
        if self.measurement_stream(key) is None:
            self._notify_reading_removed(key)

    def _notify_reading_removed(self, key: str) -> None:
        self._report_measurements(key)
        async_dispatcher_send(self.hass, self.status_signal(key))

    def discard_startup_readings(self) -> None:
        keys = tuple(self.readings)
        self.readings.clear()
        for key in keys:
            self._cancel_expiry(key)
            self._notify_reading_removed(key)

    def _report_measurements(self, key: str) -> None:
        for listener in tuple(self.measurement_listeners.get(key, ())):
            listener()

    def fresh_reading(self, key: str) -> tuple[datetime, Readings] | None:
        sample = self.readings.get(key)
        if sample is not None and 0 <= (dt_util.utcnow() - sample[0]).total_seconds() < READING_LIFETIME:
            return sample
        return None

    def listen_measurements(self, key: str, listener: Callable[[], None]) -> Callable[[], None]:
        listeners = self.measurement_listeners.setdefault(key, set())
        listeners.add(listener)

        def unsubscribe() -> None:
            listeners.discard(listener)
            if not listeners and self.measurement_listeners.get(key) is listeners:
                self.measurement_listeners.pop(key, None)

        return unsubscribe

    async def persist_pairing_checkpoint(self, target: Target, *, before_write: bool = False) -> None:
        record = await cast(Vault, self.vault).checkpoint_pairing_target(target, before_write=before_write)
        self.records[target["entry_id"]] = record

    def _elapsed_ms(self, start: float) -> int:
        return round((self.hass.loop.time() - start) * 1000)

    async def read_target(self, target: Target) -> Readings:
        key = target["entry_id"]
        # Stream cancellation can finish during the network await. Until
        # publish returns, entities must report only this independent sample.
        self._snapshot_reads.add(key)
        try:
            self._end_stream(key)
            return await self._read_snapshot(target)
        finally:
            self._snapshot_reads.remove(key)

    async def _read_snapshot(self, target: Target) -> Readings:
        key = target["entry_id"]
        previous = self._startup_samples.pop(key, None) if self._use_startup_samples else None
        if previous is not None:
            sample = self.readings.get(key)
            if (
                sample is not None
                and target == previous.target
                and sample[0] == previous.reported_at
                and not self.engine.states[key].publication_pending
                and 0 <= self.hass.loop.time() - previous.captured_at < STARTUP_SAMPLE_MAX_AGE
                and 0 <= (dt_util.utcnow() - sample[0]).total_seconds() < STARTUP_SAMPLE_MAX_AGE
            ):
                # Entities added after preflight report this original sample.
                # Do not change its timestamp or bypass publication verification.
                return sample[1]
        state = self.engine.states[key]
        start = self.hass.loop.time()
        with trace_read():
            try:
                values = await self._observe_recovery(self.backend.read_ha, target)
            except Exception as error:
                state.record_failure(
                    {
                        "time": self.engine.clock(),
                        "stage": read_stage.get(),
                        "route": read_route.get(),
                        "type": read_error_type(error),
                        "duration_ms": self._elapsed_ms(start),
                    }
                )
                if (
                    state.publication_pending
                    and isinstance(error, (OSError, AccessoryDisconnectedError, AccessoryNotFoundError))
                    and not isinstance(error, (IncompleteSample, JournalSyncError))
                ):
                    raise SensorConnectionLost() from error
                raise
            else:
                state.record_success(self.engine.clock(), self._elapsed_ms(start), read_route.get())
        self.publish(target, values)
        return values

    async def start_preflight(self, forward_platforms: Callable[[], Awaitable[None]]) -> None:
        """Wait for setup to be ready while owning the remaining probes."""
        self.setup_pending = True
        handoff = _StartupHandoff(forward_platforms, self.hass.loop.create_future())

        async def run() -> None:
            try:
                await self.preflight(handoff)
            except Exception:
                if not handoff.ready.done():
                    raise
                self._report_check_failure()

        task = self.preflight_task = self.entry.async_create_background_task(
            self.hass, run(), "HomePod Sensor Link startup probes", eager_start=False
        )
        await asyncio.wait((handoff.ready, task), return_when=asyncio.FIRST_COMPLETED)
        if not handoff.ready.done():
            await task

    async def stop_preflight(self) -> None:
        if (task := self.preflight_task) is not None:
            if not task.cancelling():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.preflight_task = None

    async def preflight(self, handoff: _StartupHandoff | None = None) -> None:
        """Fresh read-only startup probes; no repair counters or pairing writes."""
        self._startup_samples.clear()
        handoff_checkpoint: Snapshot | None = None
        forwarding_started = False

        def peers_pending() -> bool:
            current = asyncio.current_task()
            return any(task is not current and not task.done() for task in probes)

        async def probe(target: Target) -> str:
            nonlocal handoff_checkpoint, forwarding_started
            state = self.engine.states[target["entry_id"]]
            if state.blocked:
                return "blocked"
            state.begin_startup(self.engine.clock())
            async with self._guard_identity(target["entry_id"]) as checkpoint:
                try:
                    await self.read_target(target)
                except (IncompleteSample, ListPairingsPermissionDenied):
                    # The dedicated login succeeded but there is no publishable sample.
                    # Leave any unfinished pairing preservation check pending.
                    state.status, state.reason = "publication_unavailable", None
                    state.auth_failures, state.auth_since = 0, None
                    return state.status
                except AuthenticationFailure:
                    state.status = "authentication_failed"
                    if self.records[target["entry_id"]]["phase"] in ("active", "verified", "accepted"):
                        await self.notify(target, state, False)
                    return state.status
                except SafetyFailure as error:
                    state.block(error)
                    self._state_dirty = True
                    # Discovery can reject an identity before a session exists.
                    # The final probe already has a batch checkpoint below.
                    if peers_pending():
                        checkpoint()
                    await self.notify(target, state, False)
                    return state.status
                except Exception:
                    state.status, state.auth_failures, state.auth_since = "unreachable", 0, None
                    self._connection_lost(target["entry_id"])
                    return state.status
            # Clear any setup-retry warning before a slower peer can delay refresh.
            self._confirm_sensor_login(target["entry_id"])
            self._startup_samples[target["entry_id"]] = _StartupSample(
                deepcopy(target),
                self.readings[target["entry_id"]][0],
                self.hass.loop.time(),
            )
            if peers_pending():
                self._start_preflight_stream(target["entry_id"])
            if handoff is not None and not forwarding_started:
                forwarding_started = True
                await handoff.forward_platforms()
                if peers_pending():
                    # Keep forwarding and the initial journal write inside
                    # setup's rollback boundary before handing off the peers.
                    # An older handoff write must never overtake a peer's block
                    # when setup is cancelled during storage cleanup.
                    async with self._checkpoint_lock:
                        snapshot = self.engine.snapshot()
                        await self.save_state(snapshot)
                        handoff_checkpoint = snapshot
                    handoff.ready.set_result(None)
            return "verified"

        async with self.engine.lock:
            self.coordinator.data = dict(self.coordinator.data)
            try:
                try:
                    async with asyncio.TaskGroup() as group:
                        targets = list(self.engine.targets)
                        if targets:
                            # An offline active device must not keep reachable
                            # peers from completing their interrupted setup.
                            targets.extend(
                                record["target"]
                                for key, record in self.records.items()
                                if record["phase"] in ("prepared", "write_uncertain", "accepted")
                                and not record.get("cancelled")
                                and not self.is_blocked(key)
                            )
                        probes = [group.create_task(probe(target), eager_start=False) for target in targets]
                        # Observe cancelled probes immediately and let TaskGroup
                        # alone cancel and drain peers, even if shutdown overlaps unload.
                        results = [task.result() async for task in asyncio.as_completed(probes)]
                except BaseException:
                    # After handoff, completed safety checks must survive even
                    # when unload cancels the unfinished peers.
                    if handoff_checkpoint is not None:
                        await self._save_preflight_state(handoff_checkpoint)
                    raise
                try:
                    if handoff_checkpoint is not None:
                        self._publish_inventory()
                finally:
                    await self._save_preflight_state(handoff_checkpoint)
                if results and all(result == "unreachable" for result in results):
                    self._offline_retry = handoff is not None
                    raise ConfigEntryNotReady(translation_domain=DOMAIN, translation_key="unreachable")
            except BaseException:
                if handoff is not None and handoff_checkpoint is None:
                    # Keep waiting refreshes from running before setup rolls back.
                    self.stopped = True
                raise

    async def _save_preflight_state(self, checkpoint: Snapshot | None) -> None:
        snapshot = self.engine.snapshot()
        if checkpoint is None:
            await self.save_state(snapshot)
        elif snapshot != checkpoint:
            await self._persist_state_checkpoint(snapshot)

    async def _persist_state_checkpoint(self, snapshot: Snapshot) -> None:
        self._state_dirty = True
        # Finish the checkpoint even if cancellation arrives before the vault lock.
        await self._drain_checkpoint(asyncio.create_task(self.save_state(snapshot)))

    @staticmethod
    async def _drain_checkpoint(save: asyncio.Task[None]) -> None:
        cancellation = await async_drain_future(save)
        save.result()
        if cancellation is not None:
            raise cancellation

    async def startup_refresh(self) -> None:
        """Use a recent preflight read once, keeping subsequent checks fresh."""
        self._use_startup_samples = True
        try:
            await self.coordinator.async_refresh()
        finally:
            self._use_startup_samples = False
            self._startup_samples.clear()

    async def finish_publication(self, key: str) -> bool:
        record = self.records[key]
        vault = cast(Vault, self.vault)
        revision = vault.reconcile_revision(key, record)
        if revision is None:
            return False
        target = record["target"]
        if not self._can_activate(target):
            return False
        fields = {"phase": "active", "commissioned": True, "error": None}
        active = {**record, **fields, "target": dict(target)}
        discard_source = not target.get("recovery", True)
        if discard_source:
            active["target"].pop("source", None)
        committed, deferred_error = await _complete_write(
            vault.checkpoint(key, active, revision=revision, can_commit=partial(self._can_activate, target)),
            lambda: vault.record(key) == active,
        )
        if not committed:
            return False
        # The polling and inventory lists still reference this target.
        if discard_source:
            target.pop("source", None)
        record.update(fields)
        if deferred_error is not None:
            raise deferred_error
        return True

    async def update(self) -> Snapshot:
        try:
            result = await self._update()
        except Exception:
            self._report_check_failure()
            raise UpdateFailed("HomePod sensor checks could not complete") from None
        ir.async_delete_issue(self.hass, DOMAIN, "checks_unavailable")
        return result

    def _report_check_failure(self) -> None:
        create_issue(self.hass, "checks_unavailable", "checks_unavailable", self.entry.entry_id, ir.IssueSeverity.ERROR)

    async def _update(self) -> Snapshot:
        if conflicting_recovery(self.hass):
            self.connections.reset()
            self.watchdog.check()
            for state in self.engine.states.values():
                state.status, state.reason = "paused", "competing_recovery"
                state.auth_failures, state.auth_since = 0, None
            return self.engine.snapshot()
        if not self.stopped and self.hass.state == CoreState.running:
            await self.engine.check_all(self._check_devices if self.vault else None)
            self.watchdog.check()
            await self.audit.check()
            if self.vault:
                async with self.engine.lock:
                    if self.engine.is_active():
                        async with asyncio.TaskGroup() as group:
                            await asyncio.gather(
                                *(
                                    group.create_task(self.finish_publication(key))
                                    for key, record in self.records.items()
                                    if record["phase"] == "verified" and self.engine.states[key].status == "healthy"
                                )
                            )
            # Anchor offsets at poll completion, after the audit releases its lock.
            self._schedule_read_retries()
        return self.engine.snapshot()

    def _schedule_read_retries(self) -> None:
        if self.stopped:
            return
        # Full checks and read retries share the engine lock. After the audit
        # releases it, any pending retry is asleep and safe to supersede.
        pending, self._lost_snapshots = self._lost_snapshots, set()
        if self.retry_task is not None and not self.retry_task.done():
            pending.update(self._retry_keys)
            self.retry_task.cancel()
        # Carry unfinished startup retries through a manual check. Once the
        # retry window ends, leave persistently offline devices on normal polling.
        candidates = {
            key
            for key in self._retry_candidates(set(self.records))
            if self._use_startup_samples or key in pending or self.fresh_reading(key) is not None
        }
        self._retry_keys = candidates
        if candidates:
            self.retry_task = self.entry.async_create_background_task(
                self.hass,
                self._retry_reads(candidates, monotonic()),
                "HomePod Sensor Link read retries",
                eager_start=False,
            )

    def _retry_candidates(self, keys: set[str]) -> set[str]:
        return {
            key
            for key in keys
            if (record := self.records.get(key))
            and record["phase"] == "active"
            and not record.get("cancelled")
            and self.engine.states[key].can_retry_read()
            and not record["target"].get("expected_pairings")
        }

    async def _retry_reads(self, keys: set[str], start: float) -> None:
        """Retry a failed poll without resetting the five-minute coordinator timer."""
        attempted = False
        try:
            for offset in RETRY_OFFSETS:
                # Never replay overdue slots or queue behind another check.
                delay = start + offset - monotonic()
                if delay <= 0:
                    continue
                await sleep(delay)
                if monotonic() > start + offset + RETRY_WAKE_TOLERANCE or self.engine.lock.locked():
                    continue
                async with self.engine.lock:
                    keys = self._retry_candidates(keys)
                    if not keys or not self.engine.is_active():
                        break
                    await self._retry_batch(keys)
                    attempted = True
                    keys = self._retry_candidates(keys)
                    if not keys:
                        break
            # Even if the final read slot was missed, flush completed work.
            # Only the journal can wait for the lock, never a late network read.
            if attempted:
                async with self.engine.lock:
                    if self._state_dirty:
                        await self.save_state(self.engine.snapshot())
        except Exception:
            self._report_check_failure()

    def _publish_status(self, key: str) -> None:
        status = self.engine.states[key].public()
        if self.coordinator.data.get(key) != status:
            self.coordinator.data[key] = status
            async_dispatcher_send(self.hass, self.status_signal(key))

    async def _save_blocks(self) -> None:
        # A block discovered during a write needs its own later snapshot.
        async with self._checkpoint_lock:
            if self._block_save_pending:
                self._block_save_pending = False
                await self.save_state(self.engine.snapshot())

    @asynccontextmanager
    async def _guard_identity(self, key: str) -> AsyncIterator[Callable[[], None]]:
        """Start one checkpoint per rejected read, even if shutdown stalls."""
        save: asyncio.Task[None] | None = None
        state = self.engine.states[key]

        def checkpoint() -> None:
            nonlocal save
            if save is None:
                self._state_dirty = True
                self._block_save_pending = True
                self._end_stream(key)
                save = asyncio.create_task(self._save_blocks())
                self._report_measurements(key)
            # An early rejection can gain completion diagnostics after cleanup.
            self._publish_status(key)

        def reject(error: SafetyFailure) -> None:
            state.block(error)
            result = self.audit.record_failure(key, error) if isinstance(error, ADMIN_REJECTIONS) else None
            checkpoint()
            self._report_access_failure(key, state)
            if result is not None:
                self._show_admin_result(self.records[key]["target"], result)

        token = session_rejected.set(reject)
        try:
            yield checkpoint
        finally:
            session_rejected.reset(token)
            if save is not None:
                await self._drain_checkpoint(save)

    async def _retry_batch(self, keys: set[str]) -> None:
        """Publish each result as it arrives, without waiting on slower peers."""

        async def retry(key: str) -> None:
            state = self.engine.states[key]
            async with self._guard_identity(key) as checkpoint:
                try:
                    await self.engine.check_target(self.records[key]["target"], read_only=True)
                finally:
                    self._state_dirty = True
                    if state.blocked:
                        checkpoint()
                    else:
                        self._publish_status(key)

        # Keep previously published coordinator snapshots isolated.
        self.coordinator.data = dict(self.coordinator.data)
        async with asyncio.TaskGroup() as group:
            for key in keys:
                group.create_task(retry(key))
        self.sync_events()

    async def _check_devices(self, new_keys: set[str] | None = None) -> None:
        """Check active devices alongside provisioning under the engine lock."""
        errors: list[Exception] = []

        async def check(work: Callable[[], Awaitable[None]]) -> None:
            try:
                await work()
            except Exception as error:
                errors.append(error)

        records = self.records
        if new_keys is not None:
            records = {
                key: record for key, record in records.items() if key in new_keys and _ready_for_initial_check(record)
            }
        active = [
            target
            for target in self.engine.targets
            if (key := target["entry_id"]) in records and records[key]["phase"] == "active"
        ]
        interrupted: set[str] = set()
        inspections_complete = asyncio.Event()
        activations: dict[str, asyncio.Task[None]] = {}
        verified_reports: dict[str, float] = {}

        async def activate(key: str, started: float) -> None:
            await inspections_complete.wait()
            if await self.finish_publication(key):
                verified_reports[key] = started

        def queue_activation(key: str, started: float) -> None:
            # Hand off cancellation before the inspection task returns.
            task = group.create_task(check(partial(activate, key, started)))
            activations[key] = self.pending_tasks[key] = task

        async def inspect(key: str) -> None:
            started = monotonic()
            if not await self.inspect_pending(key, on_report=partial(queue_activation, key, started)):
                interrupted.add(key)

        try:
            async with asyncio.TaskGroup() as group:
                for target in active:
                    group.create_task(check(partial(self.engine.check_target, target)))
                async with asyncio.TaskGroup() as inspections:
                    for key, record in records.items():
                        if (
                            record["phase"] not in ("active", "transition_required")
                            and record["target"].get("owned")
                            and not self.is_blocked(key)
                        ):
                            inspections.create_task(check(partial(inspect, key)))
                # Release the queued activation batch after the pending reads
                # have reported, independently of active peers.
                inspections_complete.set()
        finally:
            for key in activations:
                self.pending_tasks.pop(key, None)
            self.sync_targets()
        if errors:
            await self.save_state(self.engine.snapshot())
            raise ExceptionGroup("HomePod checks failed", errors)
        # A device that was pending at the start of the poll can only enter
        # the engine after provisioning finishes and synchronises its target.
        checked = interrupted | {key for key, task in activations.items() if task.cancelled()}
        checked.update(target["entry_id"] for target in active)
        now = monotonic()
        # Count the whole inspection, including any wait for its vault commits.
        recent_reports = {key for key, started in verified_reports.items() if now - started < INTERVAL}
        await self.engine.check_targets(
            [
                target
                for target in self.engine.targets
                if target["entry_id"] in records and target["entry_id"] not in checked
            ],
            verified_reports=recent_reports,
        )

    async def _inspect_device(self, key: str, *, resume: bool = False) -> tuple[Record, Readings | None]:
        try:
            record, values = await self.provisioner.inspect(key, resume=resume)
        except (asyncio.CancelledError, JournalSyncError):
            self._reload_device(key)
            raise
        if record["phase"] == "blocked":
            self._access_error(key, "blocked", record.get("error"))
            if record.get("error") == RecoveryIdentityRejected.block_reason:
                await self.save_state(self.engine.snapshot())
        elif values:
            self._confirm_sensor_login(key)
        elif record.get("cancelled"):
            self.connections.clear(key)
        elif record.get("error") == "device_unreachable":
            self._connection_lost(key)
        elif record["phase"] == "accepted" and record.get("error") == "resume_required":
            self._access_error(key, "authentication_failed", None)
        else:
            self.connections.clear(key)
        return record, values

    async def inspect_pending(self, key: str, *, on_report: Callable[[], None] | None = None) -> bool:
        """Inspect and report a device, returning false if it was interrupted."""

        async def inspect_and_report() -> None:
            record, values = await self._inspect_device(key)
            self.records[key] = record
            if values:
                self.publish(record["target"], values)
            self.engine.states[key].last_completed = dt_util.utcnow().timestamp()
            self.watchdog.completed(key)
            if values and on_report is not None:
                on_report()

        task = asyncio.create_task(inspect_and_report())
        self.pending_tasks[key] = task
        try:
            await task
        except asyncio.CancelledError:
            if cast(asyncio.Task[None], asyncio.current_task()).cancelling():
                raise
            return False
        finally:
            if self.pending_tasks.get(key) is task:
                self.pending_tasks.pop(key, None)
        return True

    async def save_state(self, current: Snapshot) -> None:
        self.saved.update(current)
        await self.store.async_save(deepcopy(self.saved))
        # Peers can discover a new block while the initial checkpoint is saving.
        if self._state_dirty and current == self.engine.snapshot():
            self._state_dirty = False

    def public_snapshot(self) -> list[Data]:
        return [
            {
                "device": index,
                **state,
                **self.accessory_info(key).activity,
                "onboarding": self.records[key]["phase"],
                "onboarding_error": self.records[key].get("error"),
                "automatic_recovery": self.records[key]["target"].get("recovery", True),
            }
            for index, (key, state) in enumerate(self.engine.snapshot().items(), 1)
            if key in self.records
        ]

    def _can_activate(self, target: Target) -> bool:
        if not self.engine.is_active():
            return False
        try:
            self._verify_publication(target)
        except (SafetyFailure, OSError):
            return False
        return True

    async def verify_publication(self, target: Target) -> None:
        self._verify_publication(target)
        self.engine.states[target["entry_id"]].publication_verified(self.engine.clock())

    def _verify_publication(self, target: Target) -> None:
        key = target["entry_id"]
        ids = self.entities.get(key, {})
        if set(ids) != {"temperature", "humidity"}:
            raise OSError("sensor_entities_not_ready")
        sample = self.fresh_reading(key)
        if not sample or not all(self._reported_since(entity_id, sample[0]) for entity_id in ids.values()):
            raise OSError("sensor_reports_not_fresh")

    async def refresh_publication(self, target: Target) -> None:
        await self.read_target(target)
        await self.verify_publication(target)

    def is_blocked(self, key: str) -> bool:
        return self.records[key]["phase"] == "blocked" or self.engine.states[key].blocked

    async def resume_device(self, key: str) -> None:
        if conflicting_recovery(self.hass):
            raise SafetyFailure("competing_recovery")
        async with self.engine.lock:
            if self.is_blocked(key):
                raise SafetyFailure("safety_blocked")
            if self.records[key]["phase"] == "transition_required":
                raise SafetyFailure("explicit_transition_required")
            if _commissioned(self.records[key]):
                revision = self._policy_revision(key)
                await self._save_policy(key, {**self.records[key], "cancelled": False}, revision)
                return
            record, values = await self._inspect_device(key, resume=True)
            self.records[key] = record
            try:
                if values:
                    self.publish(record["target"], values)
                    await self.finish_publication(key)
            finally:
                # Activation can commit before cancellation reaches the caller.
                # Merge Resume reservations before another poll gets the lock.
                self.sync_targets()
                self._publish_inventory()

    async def cancel_device(self, key: str) -> None:
        task = self.pending_tasks.get(key)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        async with self.engine.lock:
            if key in self.records:
                try:
                    await cast(Vault, self.vault).pause(key)
                finally:
                    self._reload_device(key)

    def _reload_device(self, key: str) -> None:
        """An interrupted operation may already have committed a reservation or pause."""
        record = cast(Vault, self.vault).record(key)
        _validate_record(record)
        self.records[key] = record
        self.sync_targets()
        self._publish_inventory()

    def _policy_revision(self, key: str) -> object:
        revision = cast(Vault, self.vault).reconcile_revision(key, self.records[key])
        if revision is None:
            raise SafetyFailure("configured_inventory_changed")
        return revision

    async def set_recovery(self, key: str, enabled: bool) -> bool:
        async with self.engine.lock:
            current = self.records[key]
            if current["phase"] == "transition_required":
                raise SafetyFailure("explicit_transition_required")
            if enabled and "source" not in current["target"]:
                return False
            revision = self._policy_revision(key)
            record = deepcopy(current)
            if enabled:
                await self.backend.inspect_recovery(record["target"])
            record["target"]["recovery"] = enabled
            if not enabled and _commissioned(record):
                if record["target"].get("expected_pairings"):
                    raise RecoveryVerificationPending()
                record["target"].pop("source", None)
            await self._save_policy(key, record, revision, verified=enabled)
        return True

    async def _commit_policy(self, key: str, record: Record, revision: object) -> DeferredError | None:
        vault = cast(Vault, self.vault)
        committed, deferred_error = await _complete_write(
            vault.put(key, record, revision=revision), lambda: vault.record(key) == record
        )
        if not committed:
            raise SafetyFailure("configured_inventory_changed")
        return deferred_error

    async def _save_policy(self, key: str, record: Record, revision: object, *, verified: bool = False) -> None:
        deferred_error = await self._commit_policy(key, record, revision)
        # Keep references held by the engine and polling inventory in sync.
        current = self.records[key]
        target = current["target"]
        if target is not record["target"]:
            target.clear()
            target.update(record["target"])
        current.update(record, target=target)
        if not target.get("recovery", True):
            self.admin_checks.pop(key, None)
            _clear_administrator_alert(self.hass, key)
        self.sync_targets()
        await self._publish_verified_checks([(target, dt_util.utcnow().timestamp())] if verified else [])
        if deferred_error is not None:
            raise deferred_error

    async def remove_device(self, key: str) -> None:
        task = self.pending_tasks.get(key)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        async with self.engine.lock:
            if key not in self.records:
                return
            # Keep the configured device retryable if protected-file removal
            # fails. Only forget live state after its credentials are deleted.
            deferred_error = await delete_credentials(cast(Vault, self.vault), key, self.entry.entry_id)
            self._lost_snapshots.discard(key)
            self._denied_checks.discard(key)
            self.records.pop(key)
            self.engine.states.pop(key, None)
            self._cancel_expiry(key)
            self.readings.pop(key, None)
            self.entities.pop(key, None)
            self.measurement_listeners.pop(key, None)
            self.sensor_issues.pop(key, None)
            self.admin_checks.pop(key, None)
            self.sync_targets()
            self.saved.pop(key, None)
            forget_devices(self.hass, self.entry, {key})
        self.coordinator.async_set_updated_data(self.engine.snapshot())
        if deferred_error is not None:
            raise deferred_error

    async def notify(self, target: Target, state: DeviceState, recovered: bool) -> None:
        key = target["entry_id"]
        if recovered:
            self.connections.clear(key)
            self._clear_sensor_issue(key)
            _LOGGER.info("HomePod: connection verified; total repairs %s", state.repairs)
        else:
            self._report_access_failure(key, state)

    def _connection_lost(self, key: str) -> None:
        stream = self.streams.get(key)
        if stream and stream.connected:
            # A separate login failure does not invalidate the working subscription.
            return
        if not self.stopped and key not in self._denied_checks:
            self.connections.lost(key, self._device_name(key))
            if key not in self.streams and self.fresh_reading(key) is not None:
                # Retire the stale snapshot without losing its short retry window.
                self._lost_snapshots.add(key)
                self._expiry[key].cancel()
                self._expire_reading(key)

    def _report_access_failure(self, key: str, state: DeviceState, *, completed: bool = False) -> None:
        if (
            completed
            and state.status in ("publication_pending", "publication_unavailable")
            and state.reason
            in (
                "sensor_reports_not_fresh",
                "automatic_recovery_disabled",
            )
        ):
            self._clear_authentication_error(key)
        pending = state.status in ("repair_failed", "publication_pending")
        if state.status == "unreachable" or (pending and state.reason == "sensor_connection_lost"):
            if state.reason == "event_stream_unavailable":
                self._clear_authentication_error(key)
            self._connection_lost(key)
        elif pending and state.reason == "authentication_failed":
            self._access_error(key, "authentication_failed", state.reason)
        elif not completed or state.status in ("authentication_failed", "blocked"):
            self._access_error(key, state.status, state.reason)
        else:
            self.connections.clear(key)

    def _confirm_sensor_login(self, key: str) -> None:
        self.connections.clear(key)
        self._clear_authentication_error(key)

    def _clear_authentication_error(self, key: str) -> None:
        if self._same_issue("access_" + key, "authentication_failed"):
            self._clear_sensor_issue(key)

    def _clear_sensor_issue(self, key: str) -> None:
        self.sensor_issues.pop(key, None)
        ir.async_delete_issue(self.hass, DOMAIN, "access_" + key)

    def _access_error(self, key: str, status: str, reason: str | None) -> None:
        self.connections.clear(key)
        translation = {
            "blocked": {
                "sensor_inventory_changed": "inventory_changed",
                "pairing_safety_failed": "pairing_blocked",
                "repair_safety_check_failed": "pairing_blocked",
                RecoveryIdentityRejected.block_reason: "pairing_blocked",
            }.get(reason or "", "sensor_access"),
            "authentication_failed": "authentication_failed",
            "cooldown": "authentication_failed",
            "repair_failed": "repair_failed",
            "publication_pending": "publication_failed",
            "publication_unavailable": "publication_failed",
        }.get(status, "access_failed")
        name = self._device_name(key)
        if self.sensor_issues.get(key) == (translation, name):
            return
        self.sensor_issues[key] = (translation, name)
        # Both checks can observe the same pin failure, in either order.
        if self._same_issue("administrator_" + key, translation):
            _clear_administrator_alert(self.hass, key)
        create_issue(
            self.hass,
            "access_" + key,
            translation,
            self.entry.entry_id,
            ir.IssueSeverity.ERROR,
            {"name": name},
        )
        _LOGGER.warning("HomePod access issue: %s", translation)

    def _same_issue(self, issue_id: str, translation: str) -> bool:
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id)
        return issue is not None and issue.translation_key == translation

    def _device_name(self, key: str) -> str:
        device = dr.async_get(self.hass).async_get_device_by_identifier((DOMAIN, key), self.entry.entry_id)
        if device and device.name_by_user:
            return device.name_by_user
        return str(self.records[key].get("name") or "HomePod")

    async def _observe_recovery[T](
        self, operation: Callable[[Target], Awaitable[T]], target: Target, *, administrator: bool = False
    ) -> T:
        """Report administrator rejection outside audits and preserve the original safety failure."""
        key = target["entry_id"]
        self._denied_checks.discard(key)
        preservation = bool(target.get("expected_pairings"))
        try:
            value = await operation(target)
        except IncompleteSample:
            # The sensor authenticated even though a measurement is missing.
            self._confirm_sensor_login(key)
            raise
        except ADMIN_REJECTIONS as error:
            # The engine still retries an unfinished preservation check. A denied
            # List Pairings request proves reachability, even if no sample is published.
            if isinstance(error, ListPairingsPermissionDenied) and not administrator:
                self._denied_checks.add(key)
                self._confirm_sensor_login(key)
            await self.audit.report_failure(target, error)
            raise
        # Clearing a preservation checkpoint requires a verified administrator.
        # An ordinary sensor login cannot resolve an administrator issue.
        if administrator or (preservation and not target.get("expected_pairings")):
            await self.audit.confirm_recovery_access(target)
        return value

    async def notify_access(self, target: Target, result: AuditResult) -> None:
        self._show_admin_result(target, result)

    def _show_admin_result(self, target: Target, result: AuditResult) -> None:
        key = target["entry_id"]
        name = self._device_name(key)
        previous = self.admin_checks.get(key)
        if previous == (result, name):
            return
        self.admin_checks[key] = (result, name)
        if result is AuditResult.VERIFIED:
            _clear_administrator_alert(self.hass, target["entry_id"])
        elif result is not AuditResult.UNREACHABLE:
            recovery = target.get("recovery", True)
            translation = {
                AuditResult.IDENTITY_MISMATCH: "sensor_access",
                AuditResult.UNSAFE_PAIRINGS: "pairing_blocked",
                AuditResult.REJECTED: "administrator_access" if recovery else "setup_access",
            }[result]
            if self._same_issue("access_" + key, translation):
                _clear_administrator_alert(self.hass, target["entry_id"])
                return
            create_issue(
                self.hass,
                "administrator_" + target["entry_id"],
                translation,
                self.entry.entry_id,
                ir.IssueSeverity.ERROR,
                {"name": name},
            )
            if result is AuditResult.REJECTED and recovery and (previous is None or previous[0] is not result):
                self.entry.async_start_reauth(self.hass)

    async def stop(self) -> None:
        async with self._stop_lock:
            if self.closed:
                return
            self.stopped = True
            if not self._offline_retry:
                self.connections.cancel_pending()
            self._events_enabled = False
            for key in tuple(self.streams):
                self._end_stream(key)
            await asyncio.gather(*self._closing_streams.values(), return_exceptions=True)
            if self.retry_task is not None:
                self.retry_task.cancel()
                await asyncio.gather(self.retry_task, return_exceptions=True)
            await self.stop_preflight()
            self._startup_samples.clear()
            self.watchdog.stop()
            if self.cancel_name_retry is not None:
                self.cancel_name_retry()
                self.cancel_name_retry = None
            if self.name_refresh_task is not None:
                self.name_refresh_task.cancel()
                await asyncio.gather(self.name_refresh_task, return_exceptions=True)
            for task in self.pending_tasks.values():
                task.cancel()
            await asyncio.gather(*list(self.pending_tasks.values()), return_exceptions=True)
            if self._runtime_listener is not None:
                self._runtime_listener()
                self._runtime_listener = None
            await self.coordinator.async_shutdown()
            self.measurement_listeners.clear()
            if hasattr(self, "engine"):
                async with self.engine.lock:
                    for key in tuple(self._expiry):
                        self._cancel_expiry(key)
                    try:
                        if self._state_dirty:
                            await self._persist_state_checkpoint(self.engine.snapshot())
                    except Exception:
                        self._report_check_failure()
                    finally:
                        await cast(Callable[[], Awaitable[None]], self.controller.async_stop)()
            else:
                await cast(Callable[[], Awaitable[None]], self.controller.async_stop)()
            self.closed = True
