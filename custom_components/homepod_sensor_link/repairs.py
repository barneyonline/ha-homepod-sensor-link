"""Create entry-linked issues with Home Assistant's public Repairs API."""

from __future__ import annotations
import asyncio
from contextvars import Context

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util.hass_dict import HassKey

from .credentials import DOMAIN


def create_issue(
    hass: HomeAssistant,
    issue_id: str,
    translation_key: str,
    entry_id: str,
    severity: ir.IssueSeverity,
    placeholders: dict[str, str] | None = None,
) -> None:
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        config_entry_id=entry_id,
        is_fixable=False,
        severity=severity,
        translation_key=translation_key,
        translation_placeholders=placeholders,
    )


CONNECTION_GRACE = 15 * 60


class ConnectionRepairs:
    """Keep one warning across setup retries without retaining a runtime or its credentials."""

    @staticmethod
    def _key(entry_id: str) -> HassKey[ConnectionRepairs]:
        return HassKey(DOMAIN + ".connections." + entry_id)

    @classmethod
    def for_entry(cls, hass: HomeAssistant, entry_id: str) -> ConnectionRepairs:
        key = cls._key(entry_id)
        if key not in hass.data:
            hass.data[key] = cls(hass, entry_id)
        return hass.data[key]

    @classmethod
    def remove_entry(cls, hass: HomeAssistant, entry_id: str) -> None:
        cls.for_entry(hass, entry_id).reset()
        del hass.data[cls._key(entry_id)]

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self.hass, self.entry_id = hass, entry_id
        self.pending: dict[str, asyncio.TimerHandle] = {}
        self.reported: dict[str, str] = {}

    def lost(self, key: str, name: str) -> None:
        if key not in self.pending and key not in self.reported:
            # Setup retries outlive the probe and must not capture its identity guard.
            self.pending[key] = self.hass.loop.call_later(CONNECTION_GRACE, self._elapsed, key, name, context=Context())

    def _elapsed(self, key: str, name: str) -> None:
        del self.pending[key]
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is None or entry.state not in (
            ConfigEntryState.LOADED,
            ConfigEntryState.SETUP_RETRY,
            ConfigEntryState.SETUP_IN_PROGRESS,
        ):
            return
        self.reported[key] = name
        self._publish()

    def clear(self, key: str) -> None:
        if timer := self.pending.pop(key, None):
            timer.cancel()
        if self.reported.pop(key, None) is not None:
            self._publish()

    def cancel_pending(self) -> None:
        for timer in self.pending.values():
            timer.cancel()
        self.pending.clear()

    def reset(self) -> None:
        self.cancel_pending()
        self.reported.clear()
        self._publish()

    def _publish(self) -> None:
        if not self.reported:
            ir.async_delete_issue(self.hass, DOMAIN, "connection_lost")
            return
        names = sorted(self.reported.values())
        create_issue(
            self.hass,
            "connection_lost",
            "connection_lost" if len(names) == 1 else "connections_lost",
            self.entry_id,
            ir.IssueSeverity.WARNING,
            {"names": ", ".join(names), "count": str(len(names))},
        )
