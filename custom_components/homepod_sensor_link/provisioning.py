"""Persist-before-write commissioning using dedicated regular User controllers."""

from __future__ import annotations
from typing import cast
from .models import Data, Target, Record, Readings, Clock, ProvisioningBackend
from homeassistant.core import HomeAssistant
from .vault import Vault


import asyncio
from copy import deepcopy
import uuid

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .backend import ListPairingsPermissionDenied
from .engine import AuthenticationFailure, SafetyFailure, RecoveryPaused

BOOT = "homepod_sensor_link.boot"
PREPARATION_PROBE_TIMEOUT = 120


class AccessoryPinRequired(SafetyFailure):
    """The export lacks a pairing pin for a selected accessory."""


def boot_id(hass: HomeAssistant) -> str:
    return cast(str, hass.data.setdefault(BOOT, uuid.uuid4().hex))


def make_owned(identifier: str, public: str, endpoint: Data) -> Target:
    private = Ed25519PrivateKey.generate()
    seed, key = private.private_bytes_raw().hex(), private.public_key().public_bytes_raw().hex()
    controller = str(uuid.uuid4())
    target = {
        "entry_id": uuid.uuid4().hex,
        "accessory_id": identifier.lower(),
        "accessory_key": public,
        "ha_id": controller,
        "ha_key": key,
        "ha_permissions": 0,
        "owned": True,
        "pairing": {
            "Connection": "IP",
            "AccessoryPairingID": identifier,
            "AccessoryLTPK": public,
            "iOSPairingId": controller,
            "iOSDeviceLTPK": key,
            "iOSDeviceLTSK": seed,
            **endpoint,
        },
    }
    return target


async def prepare(
    hass: HomeAssistant,
    vault: Vault,
    backend: ProvisioningBackend,
    selected: list[str],
    recovery_ids: list[str],
    imported: Data,
    discovered: dict[str, Data],
    *,
    flow_id: str | None = None,
    force_validate: bool = False,
    preserve_recovery: bool = False,
    transition_confirmed: bool = False,
    preferred_keys: frozenset[str] = frozenset(),
    required_key: str | None = None,
    verified_only: bool = False,
) -> list[str]:
    """Only read-only probes here. Commit each device independently before writes."""
    results = []
    for identifier in selected:
        previous = vault.record_for_accessory(identifier, preferred_keys=preferred_keys, required_key=required_key)
        if required_key is not None and previous is None:
            continue
        recovery = identifier in recovery_ids
        if preserve_recovery and previous is not None:
            recovery = previous["target"].get("recovery", True)
            if not recovery and previous["phase"] != "needs_credentials":
                continue
        transitioning = previous is not None and previous["phase"] == "transition_required"
        if transitioning and not transition_confirmed:
            raise SafetyFailure("explicit_transition_required")
        pinned_source = previous.get("source_pin") if previous else None
        preserve_previous = False
        if previous and verified_only:
            target = previous["target"]
            if (
                "ha_key" in target
                and imported["accessories"].get(identifier.lower()) != target["accessory_key"].lower()
            ):
                continue
            preserve_previous = previous["phase"] != "needs_credentials" or previous.get("cancelled", False)
            if preserve_previous and (not pinned_source or previous.get("authorised_boot") == boot_id(hass)):
                continue
        if (
            previous
            and not transitioning
            and not force_validate
            and not verified_only
            and previous["phase"] != "needs_credentials"
            and not (recovery and "source" not in previous["target"])
        ):
            results.append(previous["target"]["entry_id"])
            continue
        revision = vault.record_revision(previous["target"]["entry_id"]) if previous is not None else None
        if previous and "ha_key" in previous["target"]:
            target = previous["target"]
        else:
            public = imported.get("accessories", {}).get(identifier.lower())
            if not public:
                raise AccessoryPinRequired("accessory_pin_required")
            raw_id = imported.get("accessory_identifiers", {}).get(identifier.lower(), identifier)
            target = make_owned(raw_id, public, discovered[identifier].get("endpoint", {}))
        if previous and "ha_key" not in previous["target"]:
            target["entry_id"] = previous["target"]["entry_id"]
        if not preserve_previous:
            target["recovery"] = recovery
        target.pop("source", None)
        source = None
        # Keep the network deadline outside the durable commit so an expired
        # read-only probe cannot hide a successful journal write from the flow.
        async with asyncio.timeout(PREPARATION_PROBE_TIMEOUT):
            for candidate in imported.get("controllers", [])[:3]:
                if candidate["iOSPairingId"] == target["ha_id"]:
                    continue
                candidate_pin = {k: v for k, v in candidate.items() if k != "iOSDeviceLTSK"}
                if preserve_previous and candidate_pin != pinned_source:
                    continue
                trial = {**target, "source": candidate}
                try:
                    try:
                        await backend.inspect_recovery(trial)
                    except ListPairingsPermissionDenied:
                        continue
                    await backend.read_ha(trial, source=True)
                except SafetyFailure:
                    continue
                # Network/read failures deliberately stop matching; they do not
                # justify trying every identity or permitting a pairing write.
                if pinned_source and pinned_source != candidate_pin:
                    raise SafetyFailure("recovery_identity_changed")
                source = candidate
                break
        if source is None and verified_only:
            continue
        if preserve_previous:
            # The matching administrator has authenticated. Keep the interrupted journal and its write authority.
            key = target["entry_id"]
            if vault.revision_for_accessory(identifier, required_key=key) == revision:
                results.append(key)
            continue
        record = {
            **(previous or {}),
            "target": target,
            "name": discovered.get(identifier, {}).get("name", "HomePod"),
            "phase": "prepared",
            "cancelled": False,
            "error": None,
            "flow_id": flow_id,
        }
        if source is None:
            record["error"] = "administrator_not_matched"
            record["phase"] = "needs_credentials"
        else:
            target["source"] = deepcopy(source)
            record["source_pin"] = {k: v for k, v in source.items() if k != "iOSDeviceLTSK"}
        if previous and (previous.get("commissioned") or previous["phase"] == "active") and "source" in target:
            record["commissioned"] = True
            record["phase"] = "verified"
            record.pop("authorised_boot", None)
        if record["phase"] == "prepared":
            record["authorised_boot"] = boot_id(hass)
        if await vault.put(target["entry_id"], record, revision=revision, new_accessory=previous is None):
            results.append(target["entry_id"])
    return results


class Provisioner:
    def __init__(
        self, vault: Vault, backend: ProvisioningBackend, clock: Clock, boot: str, *, config_entry_id: str
    ) -> None:
        self.vault, self.backend, self.clock, self.boot = vault, backend, clock, boot
        self.config_entry_id = config_entry_id

    async def _save_inspection(self, key: str, record: Record, revision: object) -> Record:
        if await self.vault.put(key, record, revision=revision):
            return record
        return self.vault.record(key)

    async def inspect(self, key: str, *, resume: bool = False) -> tuple[Record, Readings | None]:
        revision = self.vault.record_revision(key)
        record = self.vault.record(key)
        if record.get("cancelled") and not resume:
            return record, None
        if resume:
            record["cancelled"] = False
        target = record["target"]
        if record["phase"] in ("needs_credentials", "blocked", "transition_required"):
            return record, None
        previous = (
            deepcopy(record)
            if not resume and record.get("error") in ("device_unreachable", "resume_required", "recovery_pending")
            else None
        )
        # HA saves config-entry changes asynchronously. Record entry membership
        # when a device is verified or before attempting a pairing write.
        # Following restart, only a fresh read with the existing dedicated key
        # is automatic. Any further pairing write needs explicit Resume.
        try:
            values = await self.backend.read_ha(target)
        except AuthenticationFailure:
            pass
        except SafetyFailure:
            record.update(phase="blocked", error="identity_validation_failed")
            return await self._save_inspection(key, record, revision), None
        except Exception:
            record["error"] = "device_unreachable"
            if record != previous:
                return await self._save_inspection(key, record, revision), None
            return record, None
        else:
            record.update(phase="verified", error=None, configured_entry_id=self.config_entry_id)
            record.pop("authorised_boot", None)
            revision = self.vault.inspection_revision(key, revision, target)
            if not await self.vault.checkpoint(key, record, revision=revision):
                return self.vault.record(key), None
            return record, values
        initial_authorisation = record.pop("authorised_boot", None) == self.boot
        allowed = (resume or initial_authorisation) and not record.get("commissioned")
        if record["phase"] == "blocked" or "source" not in target:
            allowed = False
        if not allowed:
            record["error"] = "recovery_pending" if record.get("commissioned") else "resume_required"
            # A status-only retry need not rewrite identical data. An endpoint
            # change or consumed boot authorisation still changes the record.
            if record != previous:
                return await self._save_inspection(key, record, revision), None
            return record, None
        # Persist before the first pairing operation, even if cancellation or an
        # ambiguous network result follows. Reuse this target on every retry.
        now = self.clock()
        attempts = [t for t in record.get("onboarding_attempts", []) if now - t < 86400]
        if len(attempts) >= 3 or (attempts and now - attempts[-1] < 3600):
            record["error"] = "pairing_rate_limit"
            return await self._save_inspection(key, record, revision), None
        record["onboarding_attempts"] = attempts + [now]
        record.update(phase="write_uncertain", error=None, configured_entry_id=self.config_entry_id)
        record["last_onboarding_attempt"] = now
        if not await self.vault.put(key, record, revision=revision):
            return self.vault.record(key), None
        revision = self.vault.record_revision(key)
        try:
            present = await self.backend.pairing_present(target)
            if self.vault.record_revision(key) != revision:
                return self.vault.record(key), None
            if present:
                # A present pairing which rejected its own pinned private key
                # requires investigation. Never overwrite or re-add it.
                raise SafetyFailure("accepted_pairing_rejected")
            await self.backend.restore_missing(target)
            revision = self.vault.inspection_revision(key, revision, target)
            record["phase"] = "accepted"
            if not await self.vault.put(key, record, revision=revision):
                return self.vault.record(key), None
            revision = self.vault.record_revision(key)
            values = await self.backend.read_ha(target)
            record.update(phase="verified", error=None)
        except RecoveryPaused:
            record["error"] = "competing_recovery"
        except SafetyFailure:
            record.update(phase="blocked", error="pairing_safety_failed")
        except Exception:
            record["error"] = "onboarding_incomplete"
        else:
            revision = self.vault.inspection_revision(key, revision, target)
            if not await self.vault.checkpoint(key, record, revision=revision):
                return self.vault.record(key), None
            return record, values
        revision = self.vault.inspection_revision(key, revision, target)
        return await self._save_inspection(key, record, revision), None

    async def cancel(self, key: str) -> None:
        record = self.vault.record(key)
        record["cancelled"] = True
        record.pop("authorised_boot", None)
        await self.vault.put(key, record)
