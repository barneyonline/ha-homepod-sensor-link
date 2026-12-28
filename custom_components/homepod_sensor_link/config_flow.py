"""Discover, import and commission dedicated controllers through one administrator-owned flow."""

from __future__ import annotations
from collections.abc import Collection
from contextlib import suppress
from dataclasses import dataclass
from typing import cast
from .models import Data, ProvisioningBackend, Record
from homeassistant.auth.models import User
from homeassistant.config_entries import ConfigEntry, ConfigEntryState, ConfigFlowResult, UnknownEntry
from homeassistant.core import CoreState
from homeassistant.util import dt as dt_util
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo


import asyncio
import json

import probatio as vol
from homeassistant import config_entries
from homeassistant.helpers import selector

from . import async_finish_removed_entry_cleanup
from .backend import HomeKitBackend
from .coordinator import RecoveryVerificationPending, Runtime
from .credentials import DOMAIN, inventory_pins
from .onboarding import discover_devices, controller_session
from .provisioning import (
    AccessoryPinRequired,
    CredentialAction,
    VerifiedRecovery,
    preserve_on_probe_failure,
    prepare,
    requires_reauth,
)
import uuid
from .engine import SafetyFailure
from .importer import CredentialExportError, parse_export
from .ui import local_admin
from .vault import JournalSyncError, async_drain_future, get_vault, same_management_revision


def choices(options: dict[str, str], multiple: bool = False, *, dropdown: bool = False) -> selector.SelectSelector:
    config = selector.SelectSelectorConfig(
        options=[selector.SelectOptionDict(value=k, label=v) for k, v in options.items()], multiple=multiple
    )
    if dropdown:
        config["mode"] = selector.SelectSelectorMode.DROPDOWN
    return selector.SelectSelector(config)


@dataclass(frozen=True, repr=False)
class _ExportInventory:
    entry: ConfigEntry | None
    records: dict[str, Record]
    imported_pins: dict[str, str]
    managed_pins: dict[str, str]


class HomePodSensorLinkFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 3

    def __init__(self) -> None:
        self._task: asyncio.Task[list[str]]
        self._progress = False
        self._committed = False
        self._storage_sync_failed = False
        self._action = CredentialAction.SETUP
        self._verified_recovery: VerifiedRecovery | None = None
        self._verified_checks: list[tuple[str, float]] = []
        self._owner: str | None = None
        self._imported: Data | None = None
        self._export_import = False
        self._matched_existing_pins: dict[str, str] = {}
        self._credentials_lock = asyncio.Lock()
        self._removed = False
        self._discovery_hosts: list[str] = []
        self._selected: list[str] = []
        self._selected_keys: dict[str, str] = {}
        self._managed_device: str | None = None
        self._managed_revision: object | None = None

    async def _access(self) -> User | None:
        user = local_admin(self.hass)
        if not user:
            return None
        if self._owner is not None and self._owner != user.id:
            return None
        self._owner = user.id
        self._vault = await get_vault(self.hass)
        return user

    def _current(self) -> ConfigEntry | None:
        if self.context.get("source") == "reauth":
            return self._get_reauth_entry()
        return self._get_reconfigure_entry() if self.context.get("source") == "reconfigure" else None

    @staticmethod
    def _managed_pins(records: dict[str, Record], keys: frozenset[str]) -> dict[str, str]:
        return {
            record["target"]["accessory_id"].lower(): record["target"]["accessory_key"].lower()
            for key, record in records.items()
            if key in keys and (record.get("source_pin") or record.get("commissioned"))
        }

    @staticmethod
    def _only_managed_devices(
        identifiers: Collection[str], imported_pins: dict[str, str], managed_pins: dict[str, str]
    ) -> bool:
        matches = {identifier for identifier, _ in imported_pins.items() & managed_pins.items()}
        return bool(identifiers) and all(identifier.lower() in matches for identifier in identifiers)

    def _export_inventory(self, records: dict[str, Record] | None = None) -> _ExportInventory | None:
        if self._imported is None or not self._export_import or self._selected_keys:
            return None
        entry = self._current()
        if records is None:
            if entry is None:
                return None
            records = self._vault.records()
        keys = frozenset(entry.data["device_keys"]) if entry is not None else frozenset()
        return _ExportInventory(entry, records, self._imported["accessories"], self._managed_pins(records, keys))

    def _repeat_export_result(self) -> ConfigFlowResult | None:
        try:
            inventory = self._export_inventory()
        except UnknownEntry:
            return self._abort_export("verification_failed")
        return self._finish_repeated_export(inventory) if inventory is not None else None

    def _finish_repeated_export(self, inventory: _ExportInventory) -> ConfigFlowResult | None:
        pins = inventory.imported_pins
        if not self._only_managed_devices([*self._selected, *pins], pins, inventory.managed_pins):
            return None
        valid = self._valid_import_inventory(inventory.entry, inventory.records)
        return self._abort_export("import_already_managed" if valid else "verification_failed")

    def _abort_export(self, reason: str) -> ConfigFlowResult:
        self._imported = None
        self._discovery_hosts = []
        return self.async_abort(reason=reason)

    async def async_step_reauth(self, entry_data: Data) -> ConfigFlowResult:
        return self.async_show_form(step_id="reauth_confirm", data_schema=vol.Schema({}))

    async def async_step_reauth_confirm(self, user_input: Data | None = None) -> ConfigFlowResult:
        step = self.cur_step
        if not await self._access():
            return self.async_abort(reason="local_admin_required")
        async with self._credentials_lock:
            if updated := self._updated_step(step):
                return updated
            current = self._get_reauth_entry()
            records = self._vault.records()
            selected = {
                records[key]["target"]["accessory_id"].lower(): key
                for key in current.data["device_keys"]
                if requires_reauth(records[key])
            }
            if not selected:
                return self.async_abort(reason="reauth_not_required")
            self._selected_keys = selected
            self._selected = list(selected)
            self._recovery_ids = [
                identifier for identifier, key in selected.items() if records[key]["target"].get("recovery", True)
            ]
            self._discovered = {identifier: {"name": records[key]["name"]} for identifier, key in selected.items()}
            self._action = CredentialAction.REAUTH
            return await self.async_step_credentials()

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo) -> ConfigFlowResult:
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        self.context["title_placeholders"] = {"name": "HomePod sensors"}
        return self.async_show_form(step_id="user", data_schema=vol.Schema({}))

    async def async_step_user(self, user_input: Data | None = None) -> ConfigFlowResult:
        if not await self._access():
            return self.async_abort(reason="local_admin_required")
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        return await self.async_step_devices()

    async def async_step_reconfigure(self, user_input: Data | None = None) -> ConfigFlowResult:
        step = self.cur_step
        if not await self._access():
            return self.async_abort(reason="local_admin_required")
        if updated := self._updated_step(step):
            return updated
        options = ["devices", "credentials", "manage"]
        if any(record["phase"] == "transition_required" for record in self._vault.records().values()):
            options.insert(0, "transition")
        return self.async_show_menu(step_id="reconfigure", menu_options=options)

    async def async_step_transition(self, user_input: Data | None = None) -> ConfigFlowResult:
        step = self.cur_step
        if not await self._access():
            return self.async_abort(reason="local_admin_required")
        async with self._credentials_lock:
            if updated := self._updated_step(step, refresh=user_input is None):
                return updated
            current = self._current()
            if current is None:
                return self.async_abort(reason="invalid_selection")
            records = self._vault.records()
            configured = {records[key]["target"]["accessory_id"].lower(): key for key in current.data["device_keys"]}
            pending = {
                key: record
                for key, record in records.items()
                if record["phase"] == "transition_required"
                and configured.get(record["target"]["accessory_id"].lower(), key) == key
            }
            errors = {}
            if user_input is not None:
                keys = user_input.get("devices", [])
                if not keys or len(set(keys)) != len(keys) or not set(keys) <= pending.keys():
                    errors["base"] = "select_devices"
                elif user_input.get("confirm") is not True:
                    errors["base"] = "confirm_transition"
                else:
                    selected = {pending[key]["target"]["accessory_id"].lower(): key for key in keys}
                    if len(selected) == len(keys):
                        self._action = CredentialAction.TRANSITION
                        self._selected_keys = selected
                        self._selected = list(selected)
                        self._recovery_ids = []
                        self._discovered = {
                            identifier: {"name": pending[key]["name"]} for identifier, key in selected.items()
                        }
                        return await self.async_step_credentials()
                    errors["base"] = "select_devices"
            return self.async_show_form(
                step_id="transition",
                errors=errors,
                data_schema=vol.Schema(
                    {
                        vol.Required("devices", default=[]): choices(
                            {key: record["name"] for key, record in pending.items()}, True
                        ),
                        vol.Required("confirm", default=False): selector.BooleanSelector(),
                    }
                ),
            )

    async def async_step_devices(self, user_input: Data | None = None) -> ConfigFlowResult:
        step = self.cur_step
        if not await self._access():
            return self.async_abort(reason="local_admin_required")
        if current := self._updated_step(step, refresh=user_input is None):
            return current
        if not await async_finish_removed_entry_cleanup(self.hass):
            return self.async_abort(reason="previous_cleanup_failed")
        if current := self._updated_step(step, refresh=user_input is None):
            return current
        if repeated := self._repeat_export_result():
            return repeated
        errors = {}
        try:
            discovered = (
                await discover_devices(self.hass, hosts=self._discovery_hosts)
                if self._discovery_hosts
                else await discover_devices(self.hass)
            )
        except Exception:
            discovered = {}
            errors["base"] = "discovery_failed"
        if current := self._updated_step(step, refresh=user_input is None):
            return current
        self._discovered = discovered
        # Hide active and transition-only devices even if an interrupted flow
        # left another journal record for the same accessory.
        excluded = set()
        records = self._vault.records()
        for record in records.values():
            identifier = record["target"]["accessory_id"].lower()
            if record["phase"] in ("active", "transition_required"):
                excluded.add(identifier)
                continue
            self._discovered.setdefault(identifier, {"name": record.get("name", "HomePod")})
        for identifier in excluded:
            self._discovered.pop(identifier, None)
        try:
            inventory = self._export_inventory(records)
        except UnknownEntry:
            return self._abort_export("verification_failed")
        if inventory is not None:
            eligible = inventory.imported_pins.keys() - inventory.managed_pins.keys()
            self._discovered = {
                identifier: details
                for identifier, details in self._discovered.items()
                if identifier.lower() in eligible
            }
        if not self._discovered:
            matched_existing = False
            if inventory is not None and inventory.imported_pins.items() & inventory.managed_pins.items():
                if repeated := self._finish_repeated_export(inventory):
                    return repeated
                if not self._valid_import_inventory(inventory.entry, inventory.records):
                    return self._abort_export("verification_failed")
                matched_existing = True
            if errors:
                return await self.async_step_discovery_failed(matched_existing=matched_existing)
            if matched_existing:
                return await self.async_step_import_matches()
            return await self.async_step_no_devices()
        if user_input is not None:
            selected = user_input.get("devices", [])
            if selected and len(set(selected)) == len(selected) and set(selected) <= self._discovered.keys():
                self._selected_keys.clear()
                self._selected = selected
                return await self.async_step_policy()
            errors["base"] = "select_devices"
        default = (
            list(self._discovered)
            if user_input is None
            else list(dict.fromkeys(key for key in user_input.get("devices", []) if key in self._discovered))
        )
        return self.async_show_form(
            step_id="devices",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required("devices", default=default): choices(
                        {k: v["name"] for k, v in self._discovered.items()}, True
                    )
                }
            ),
        )

    async def async_step_no_devices(self, user_input: Data | None = None) -> ConfigFlowResult:
        step = self.cur_step
        if not await self._access():
            return self.async_abort(reason="local_admin_required")
        return self._updated_step(step) or self.async_show_menu(
            step_id="no_devices", menu_options=["devices", "import_missing"]
        )

    async def async_step_discovery_failed(
        self, user_input: Data | None = None, *, matched_existing: bool | None = None
    ) -> ConfigFlowResult:
        step = self.cur_step
        if not await self._access():
            return self.async_abort(reason="local_admin_required")
        if current := self._updated_step(step):
            return current
        if matched_existing is None and step is not None and step.get("step_id") == "discovery_failed":
            return step
        options = ["devices", "import_missing"]
        if matched_existing:
            options.append("finish_import")
        return self.async_show_menu(step_id="discovery_failed", menu_options=options)

    async def async_step_import_matches(self, user_input: Data | None = None) -> ConfigFlowResult:
        step = self.cur_step
        if not await self._access():
            return self.async_abort(reason="local_admin_required")
        return self._updated_step(step) or self.async_show_menu(
            step_id="import_matches", menu_options=["devices", "import_missing", "finish_import"]
        )

    async def async_step_finish_import(self, user_input: Data | None = None) -> ConfigFlowResult:
        step = self.cur_step
        if not await self._access():
            return self.async_abort(reason="local_admin_required")
        async with self._credentials_lock:
            if current := self._updated_step(step):
                return current
            imported = self._imported
            self._imported = None
            self._discovery_hosts = []
            try:
                entry = self._current()
            except UnknownEntry:
                entry = None
            if entry is not None and imported is not None:
                records = self._vault.records()
                managed = self._managed_pins(records, frozenset(entry.data["device_keys"]))
                if imported["accessories"].items() & managed.items() and self._valid_import_inventory(entry, records):
                    return self.async_abort(reason="import_already_managed")
            return self.async_abort(reason="verification_failed")

    async def async_step_policy(self, user_input: Data | None = None) -> ConfigFlowResult:
        step = self.cur_step
        if not await self._access():
            return self.async_abort(reason="local_admin_required")
        async with self._credentials_lock:
            if current := self._updated_step(step):
                return current
            if hasattr(self, "_task"):
                return await self.async_step_verify()
            if user_input is not None:
                self._recovery_ids = user_input.get("recovery_devices", [])
                if not set(self._recovery_ids) <= set(self._selected):
                    return self.async_abort(reason="invalid_selection")
                if self._imported is None:
                    return await self.async_step_credentials()
                return await self._begin()
            return self.async_show_form(
                step_id="policy",
                data_schema=vol.Schema(
                    {
                        vol.Required("recovery_devices", default=self._selected): choices(
                            {k: self._discovered[k]["name"] for k in self._selected}, True
                        )
                    }
                ),
            )

    async def async_step_credentials(self, user_input: Data | None = None) -> ConfigFlowResult:
        step = self.cur_step
        if not await self._access():
            return self.async_abort(reason="local_admin_required")
        return self._updated_step(step) or self.async_show_menu(
            step_id="credentials", menu_options=["credential_export", "credential_manual"]
        )

    async def async_step_import_missing(self, user_input: Data | None = None) -> ConfigFlowResult:
        step = self.cur_step
        if not await self._access():
            return self.async_abort(reason="local_admin_required")
        async with self._credentials_lock:
            if current := self._updated_step(step):
                return current
            if hasattr(self, "_task"):
                return await self.async_step_verify()
            # The empty-state action explicitly requests a fresh export.
            # Searching again keeps the import staged for verification.
            self._imported = None
            self._discovery_hosts = []
            self._selected = []
            self._selected_keys.clear()
            return self._credential_export_form({})

    def _ensure_open(self) -> None:
        if self._removed or self.hass.is_stopping or self.hass.state is CoreState.stopped:
            raise UnknownFlow

    def _updated_step(self, original: ConfigFlowResult | None, *, refresh: bool = False) -> ConfigFlowResult | None:
        self._ensure_open()
        # HA may dispatch multiple requests using the same current step. A
        # queued request should follow transitions without treating a rerender
        # of the same form as a transition for submitted input. A refresh
        # queued behind a submission should also keep its validation errors.
        current = self.cur_step
        if current is None or current is original:
            return None
        if original is not None and (current["type"], current.get("step_id")) == (
            original["type"],
            original.get("step_id"),
        ):
            return current if refresh and original["type"] is FlowResultType.FORM else None
        return current

    async def async_step_credential_export(self, user_input: Data | None = None) -> ConfigFlowResult:
        step = self.cur_step
        if not await self._access():
            return self.async_abort(reason="local_admin_required")
        errors: dict[str, str] = {}
        async with self._credentials_lock:
            if current := self._updated_step(step, refresh=user_input is None):
                return current
            if hasattr(self, "_task"):
                return await self.async_step_verify()
            if self._imported is not None:
                return await self._credentials_ready()
            if user_input is not None:
                worker = self.hass.async_add_executor_job(parse_export, user_input.pop("credential_export", ""))
                imported = None
                try:
                    imported = await asyncio.shield(worker)
                except asyncio.CancelledError:
                    # A requester can retry while the executor is still
                    # reading the previous submission. Keep it serialized.
                    with suppress(CredentialExportError):
                        await async_drain_future(worker)
                        worker.result()
                    raise
                except CredentialExportError as error:
                    errors["base"] = error.code
                if current := self._updated_step(step):
                    return current
                if imported is not None:
                    return await self._stage_credentials(imported, from_export=True)
        return self._credential_export_form(errors)

    def _credential_export_form(self, errors: dict[str, str]) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="credential_export",
            description_placeholders={
                "irestore_reduction_url": "https://github.com/barneyonline/ha-homepod-sensor-link/wiki/"
                "Credential-Extraction#import-selected-records-from-irestore"
            },
            data_schema=vol.Schema(
                {
                    vol.Required("credential_export"): selector.TextSelector(
                        selector.TextSelectorConfig(multiline=True, autocomplete="off")
                    )
                }
            ),
            errors=errors,
        )

    async def async_step_credential_manual(self, user_input: Data | None = None) -> ConfigFlowResult:
        step = self.cur_step
        if not await self._access():
            return self.async_abort(reason="local_admin_required")
        errors = {}
        async with self._credentials_lock:
            if current := self._updated_step(step, refresh=user_input is None):
                return current
            if hasattr(self, "_task"):
                return await self.async_step_verify()
            if self._imported is not None:
                return await self._credentials_ready()
            if user_input is not None:
                source = {
                    "iOSPairingId": user_input.get("controller_id", ""),
                    "iOSDeviceLTSK": user_input.get("controller_private_key", ""),
                }
                accessory = user_input.get("accessory_id", "")
                pin = user_input.get("accessory_public_key", "")
                try:
                    if bool(accessory) != bool(pin):
                        raise SafetyFailure("invalid_credential_export")
                    imported = parse_export(
                        json.dumps(
                            {
                                "controllers": [source],
                                "accessories": [{"AccessoryPairingID": accessory, "AccessoryLTPK": pin}]
                                if accessory
                                else [],
                            }
                        ).encode("utf-8")
                    )
                except SafetyFailure:
                    errors["base"] = "invalid_manual_credentials"
                else:
                    return await self._stage_credentials(imported)
        return self.async_show_form(
            step_id="credential_manual",
            data_schema=vol.Schema(
                {
                    vol.Required("controller_id"): selector.TextSelector(),
                    vol.Required("controller_private_key"): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD, autocomplete="off")
                    ),
                    vol.Optional("accessory_id"): selector.TextSelector(),
                    vol.Optional("accessory_public_key"): selector.TextSelector(),
                }
            ),
            errors=errors,
        )

    async def _stage_credentials(self, imported: Data, *, from_export: bool = False) -> ConfigFlowResult:
        self._imported = imported
        self._export_import = from_export
        try:
            return await self._credentials_ready()
        except (asyncio.CancelledError, UnknownFlow):
            if not hasattr(self, "_task"):
                self._imported = None
                self._discovery_hosts = []
            raise

    async def _credentials_ready(self) -> ConfigFlowResult:
        step = self.cur_step
        self._discovery_hosts = cast(Data, self._imported).get("discovery_hosts", [])
        if self._action is CredentialAction.TRANSITION or (
            self._selected_keys and self._discovery_hosts and self._action is not CredentialAction.REAUTH
        ):
            try:
                found = await discover_devices(self.hass, hosts=self._discovery_hosts)
            except Exception:
                found = {}
            if current := self._updated_step(step):
                return current
            for identifier in self._selected:
                self._discovered[identifier].update(found.get(identifier, {}))
            return await self._begin()
        if self._action is not CredentialAction.REAUTH and (self._discovery_hosts or not self._selected):
            return await self.async_step_devices()
        return await self._begin()

    async def _begin(self) -> ConfigFlowResult:
        self._ensure_open()
        if not hasattr(self, "_task"):
            self._progress = False
            self._task = self.hass.async_create_background_task(self._prepare(), "HomePod onboarding", eager_start=True)
        return await self.async_step_verify()

    async def _prepare(self) -> list[str]:
        try:
            if not await async_finish_removed_entry_cleanup(self.hass):
                return []
            async with self._vault.preparing_devices():
                return await self._prepare_devices()
        except Exception:
            return []
        finally:
            self._imported = None

    def _stage_recovery(self, verified: VerifiedRecovery) -> None:
        self._ensure_open()
        self._verified_recovery = verified

    async def _prepare_devices(self) -> list[str]:
        results: list[str] = []
        try:
            current = self._current()
            preferred_keys = frozenset(current.data["device_keys"]) if current else frozenset()
            imported = cast(Data, self._imported)
            partial = self._export_import and not self._selected_keys
            selected = self._selected
            if partial:
                pins = imported["accessories"]
                known_pins = self._managed_pins(self._vault.records(), preferred_keys)
                eligible = pins.keys() - known_pins.keys()
                selected = [device for device in selected if device.lower() in eligible]
                if not selected:
                    if self._only_managed_devices(self._selected, pins, known_pins):
                        self._matched_existing_pins = {
                            device.lower(): pins[device.lower()] for device in self._selected
                        }
                    return results
            async with controller_session(self.hass) as (controller, zc):
                backend = HomeKitBackend(controller, zc)
                operations = ProvisioningBackend(
                    backend.read_ha, backend.restore_missing, backend.inspect_recovery, backend.pairing_present
                )
                for identifier in selected:
                    required_key = self._selected_keys.get(identifier)
                    revision = self._vault.revision_for_accessory(
                        identifier, preferred_keys=preferred_keys, required_key=required_key
                    )
                    if self._managed_device is not None and not same_management_revision(
                        revision, self._managed_revision
                    ):
                        continue
                    try:
                        started = dt_util.utcnow().timestamp()
                        keys = await prepare(
                            self.hass,
                            self._vault,
                            operations,
                            [identifier],
                            self._recovery_ids,
                            imported,
                            self._discovered,
                            flow_id=self.flow_id,
                            action=self._action,
                            stage_recovery=self._stage_recovery
                            if self._action is CredentialAction.ENABLE_RECOVERY
                            else None,
                            preferred_keys=preferred_keys,
                            required_key=required_key,
                            verified_only=partial,
                        )
                        if self._action.credentials_only:
                            self._verified_checks.extend((key, started) for key in keys)
                        results.extend(keys)
                    except JournalSyncError:
                        raise
                    except Exception as error:
                        if partial:
                            continue
                        # Keep a visible, resumable per-device failure while
                        # preserving every successful device and existing pin.
                        previous = self._vault.record_for_accessory(
                            identifier, preferred_keys=preferred_keys, required_key=required_key
                        )
                        if previous != revision or (required_key is not None and previous is None):
                            continue
                        if self._managed_device is not None or preserve_on_probe_failure(previous, self._action):
                            # A failed credential check is a flow result, not a change to a working device.
                            continue
                        target = {"entry_id": uuid.uuid4().hex, "accessory_id": identifier, "owned": True}
                        target["recovery"] = identifier in self._recovery_ids
                        phase = "needs_credentials"
                        record = previous or {
                            "target": target,
                            "name": self._discovered[identifier]["name"],
                            "phase": phase,
                            "flow_id": self.flow_id,
                        }
                        record["error"] = (
                            "accessory_pin_required"
                            if isinstance(error, AccessoryPinRequired)
                            else "verification_failed"
                        )
                        key = record["target"]["entry_id"]
                        if await self._vault.put(key, record, revision=revision, new_accessory=previous is None):
                            results.append(key)
            return results
        except JournalSyncError:
            # The replacement is visible even though durability is uncertain.
            # Leave new imports unattached and stop this flow's initial writes
            # before refreshing any already configured devices.
            self._storage_sync_failed = True
            try:
                await self._vault.pause_flow(self.flow_id)
            except JournalSyncError:
                # The pause itself is visible too. Report the original warning.
                pass
            runtime = getattr(self._current(), "runtime_data", None)
            if runtime is not None and not runtime.stopped:
                await runtime.accept_inventory(lambda saved: self._inventory_data(current, [], saved))
            return []
        except Exception:
            return results

    async def async_step_verify(self, user_input: Data | None = None) -> ConfigFlowResult:
        if not self._task.done():
            self._progress = True
            return self.async_show_progress(step_id="verify", progress_action="verify", progress_task=self._task)
        if self._progress:
            return self.async_show_progress_done(next_step_id="finish")
        return await self.async_step_finish()

    def _inventory_data(self, current: ConfigEntry | None, keys: list[str], records: dict[str, Record]) -> Data:
        self._ensure_open()
        if current is not None and (
            current.state is ConfigEntryState.UNLOAD_IN_PROGRESS
            or self.hass.config_entries.async_get_entry(current.entry_id) is not current
        ):
            raise SafetyFailure("verification_failed")
        all_keys = list(dict.fromkeys((current.data.get("device_keys", []) if current else []) + keys))
        if any(key not in records for key in all_keys):
            raise SafetyFailure("verification_failed")
        if len({records[key]["target"]["accessory_id"].lower() for key in all_keys}) != len(all_keys):
            raise SafetyFailure("verification_failed")
        pins, admin_pins = inventory_pins({key: records[key] for key in all_keys})
        if current and any(pins.get(key) != value for key, value in current.data.get("pins", {}).items()):
            raise SafetyFailure("verification_failed")
        if current and any(admin_pins.get(key) != value for key, value in current.data.get("admin_pins", {}).items()):
            raise SafetyFailure("verification_failed")
        return {"device_keys": all_keys, "pins": pins, "admin_pins": admin_pins}

    def _valid_import_inventory(self, entry: ConfigEntry | None, records: dict[str, Record]) -> bool:
        try:
            self._inventory_data(entry, [], records)
        except SafetyFailure:
            return False
        return True

    def _verification_failures(self, keys: list[str], records: dict[str, Record], *, reauth: bool) -> set[str]:
        missed = set(self._selected_keys.values()).difference(keys)
        if reauth:
            missed = {key for key in missed if key in records and requires_reauth(records[key])}
        if self._managed_device is not None:
            record = records[self._managed_device]
            if record.get("cancelled") or record["target"].get("recovery", True) != bool(self._recovery_ids):
                return {self._managed_device}
        elif not (self._action is CredentialAction.TRANSITION or reauth):
            return set()
        return missed | {
            key
            for key in keys
            if records[key]["phase"] == "needs_credentials"
            # Reauth verifies the administrator only. A pairing safety block remains.
            or (not reauth and records[key]["phase"] == "blocked")
            or (self._action is CredentialAction.TRANSITION and records[key]["phase"] == "transition_required")
            or records[key].get("error") == "verification_failed"
        }

    async def async_step_finish(self, user_input: Data | None = None) -> ConfigFlowResult:
        if not await self._access():
            return self.async_abort(reason="local_admin_required")
        self._ensure_open()
        keys = self._task.result()
        if self._storage_sync_failed:
            return self.async_abort(reason="storage_sync_failed")
        if not keys and not self._matched_existing_pins:
            return self.async_abort(reason="verification_failed")
        try:
            current = self._current()
        except UnknownEntry:
            return self.async_abort(reason="verification_failed")
        if not keys:
            records = self._vault.records()
            configured = frozenset(current.data["device_keys"]) if current is not None else frozenset()
            managed = self._managed_pins(records, configured)
            if self._matched_existing_pins.items() <= managed.items() and self._valid_import_inventory(
                current, records
            ):
                return self.async_abort(reason="import_already_managed")
            return self.async_abort(reason="verification_failed")
        runtime = getattr(current, "runtime_data", None)
        if runtime is not None and runtime.stopped:
            runtime = None
        try:
            verified, self._verified_recovery = self._verified_recovery, None
            if runtime is not None:
                records = await runtime.accept_inventory(
                    lambda saved: self._inventory_data(current, keys, saved),
                    recovery=verified,
                    verified_checks=self._verified_checks,
                )
            elif verified is not None:
                return self.async_abort(reason="runtime_unavailable")
            else:
                records = self._vault.records()
                data = self._inventory_data(current, keys, records)
        except JournalSyncError:
            self._committed = True
            return self.async_abort(reason="storage_sync_failed")
        except (SafetyFailure, OSError, ValueError):
            return self.async_abort(reason="verification_failed")
        self._committed = True
        if current:
            reauth = self._action is CredentialAction.REAUTH
            if reauth:
                stale = {
                    key
                    for key, started in self._verified_checks
                    if runtime is not None and runtime.audit.newer_failure(key, started)
                }
                keys = [key for key in keys if key not in stale]
            failed = self._verification_failures(keys, records, reauth=reauth)
            if failed:
                if reauth and set(keys) - failed:
                    names = sorted(records[key]["name"] for key in failed)
                    return self.async_abort(
                        reason="reauth_partial", description_placeholders={"devices": ", ".join(names)}
                    )
                return self.async_abort(reason="verification_failed")
            if runtime is not None:
                return self.async_abort(reason="reauth_successful" if reauth else "reconfigure_successful")
            return self.async_update_reload_and_abort(current, data=data)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title="HomePod Sensor Link", data=data)

    async def async_step_manage(self, user_input: Data | None = None) -> ConfigFlowResult:
        """Choose a device before offering any actions."""
        if not await self._access():
            return self.async_abort(reason="local_admin_required")
        current = self._current()
        runtime = getattr(current, "runtime_data", None)
        if not runtime or runtime.stopped:
            return self.async_abort(reason="runtime_unavailable")
        self._managed_device = None
        keys = cast(ConfigEntry, current).data["device_keys"]
        if user_input is not None:
            key = user_input.get("device")
            if key not in keys or key not in runtime.records:
                return self.async_abort(reason="invalid_selection")
            self._managed_device = key
            return await self.async_step_manage_actions()
        return self.async_show_form(
            step_id="manage",
            last_step=False,
            data_schema=vol.Schema(
                {
                    vol.Required("device"): choices(
                        {k: r["name"] for k, r in runtime.records.items() if k in keys}, dropdown=True
                    ),
                }
            ),
        )

    async def _managed_selection(self) -> tuple[ConfigEntry, Runtime, str] | ConfigFlowResult:
        """Recheck the owner, runtime and selected device at every management step."""
        if not await self._access():
            return self.async_abort(reason="local_admin_required")
        current = self._current()
        runtime = getattr(current, "runtime_data", None)
        if not runtime or runtime.stopped:
            return self.async_abort(reason="runtime_unavailable")
        entry = cast(ConfigEntry, current)
        key = self._managed_device
        if key is None or key not in entry.data["device_keys"] or key not in runtime.records:
            return self.async_abort(reason="invalid_selection")
        return entry, runtime, key

    async def async_step_manage_actions(self, user_input: Data | None = None) -> ConfigFlowResult:
        """Offer actions for the selected device's current recovery policy."""
        selected = await self._managed_selection()
        if not isinstance(selected, tuple):
            return selected
        _, runtime, key = selected
        record = runtime.records[key]
        return self.async_show_menu(
            step_id="manage_actions",
            description_placeholders={"name": record["name"]},
            menu_options=["manage_remove", "manage"]
            if record["phase"] == "transition_required"
            else [
                "manage_resume",
                "manage_cancel",
                "manage_recovery_off" if record["target"].get("recovery", True) else "manage_recovery_on",
                "manage_remove",
                "manage",
            ],
        )

    async def async_step_manage_resume(self, user_input: Data | None = None) -> ConfigFlowResult:
        return await self._confirm_manage_action("resume", user_input)

    async def async_step_manage_cancel(self, user_input: Data | None = None) -> ConfigFlowResult:
        return await self._confirm_manage_action("cancel", user_input)

    async def async_step_manage_recovery_on(self, user_input: Data | None = None) -> ConfigFlowResult:
        return await self._confirm_manage_action("recovery_on", user_input)

    async def async_step_manage_recovery_off(self, user_input: Data | None = None) -> ConfigFlowResult:
        return await self._confirm_manage_action("recovery_off", user_input)

    async def async_step_manage_remove(self, user_input: Data | None = None) -> ConfigFlowResult:
        return await self._confirm_manage_action("remove", user_input)

    async def _confirm_manage_action(self, action: str, user_input: Data | None) -> ConfigFlowResult:
        """Review an action before dispatching through the existing runtime safeguards."""
        selected = await self._managed_selection()
        if not isinstance(selected, tuple):
            return selected
        current, runtime, key = selected
        record = runtime.records[key]
        if record["phase"] == "transition_required" and action != "remove":
            return self.async_abort(reason="explicit_transition_required")
        errors = {}
        if user_input is None and action == "resume" and record.get("error") == "accessory_pin_required":
            errors["base"] = "accessory_pin_required"
        elif user_input is not None and action == "remove" and not user_input.get("confirm"):
            errors["base"] = "confirm_removal"
        elif user_input is not None:
            try:
                # A cancelled credential flow may have saved and paused a
                # connection while the live menu still shows a placeholder.
                if action == "resume" and record["phase"] == "needs_credentials":
                    saved = self._vault.record(key)
                    if saved.get("cancelled") and saved["phase"] != "needs_credentials":
                        await runtime.accept_inventory(lambda records: self._inventory_data(current, [], records))
                        record = runtime.records[key]
                needs_import = action == "resume" and record["phase"] == "needs_credentials"
                if action == "resume" and runtime.is_blocked(key):
                    needs_import = False
                    errors["base"] = "safety_blocked"
                elif action == "remove":
                    await runtime.remove_device(key)
                elif needs_import:
                    pass
                elif action == "resume":
                    await runtime.resume_device(key)
                elif action == "cancel":
                    await runtime.cancel_device(key)
                elif action == "recovery_off":
                    await runtime.set_recovery(key, False)
                else:
                    needs_import = not await runtime.set_recovery(key, True)
                if needs_import:
                    self._managed_revision = self._vault.record_revision(key)
                    self._action = CredentialAction.RESUME if action == "resume" else CredentialAction.ENABLE_RECOVERY
                    identifier = record["target"]["accessory_id"].lower()
                    self._selected = [identifier]
                    self._selected_keys = {identifier: key}
                    self._recovery_ids = (
                        [identifier] if action == "recovery_on" or record["target"].get("recovery", True) else []
                    )
                    self._discovered = await discover_devices(self.hass)
                    self._discovered.setdefault(identifier, {"name": record["name"]})
                    return await self.async_step_credentials()
                if not errors:
                    return self.async_abort(reason="device_updated")
            except JournalSyncError:
                return self.async_abort(reason="storage_sync_failed")
            except RecoveryVerificationPending:
                errors["base"] = "recovery_verification_pending"
            except Exception:
                errors["base"] = "device_action_failed"
        return self.async_show_form(
            step_id=f"manage_{action}",
            errors=errors,
            description_placeholders={"name": record["name"]},
            data_schema=vol.Schema(
                {vol.Required("confirm", default=False): selector.BooleanSelector()} if action == "remove" else {}
            ),
        )

    def async_remove(self) -> None:
        self._removed = True
        self._managed_revision = None
        self._verified_recovery = None
        self._imported = None
        self._discovery_hosts = []
        if not self._committed and hasattr(self, "_vault"):
            self.hass.async_create_background_task(
                self._vault.pause_flow(self.flow_id), "Pause cancelled HomePod setup"
            )
