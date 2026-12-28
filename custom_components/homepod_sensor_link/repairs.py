"""Create entry-linked issues with Home Assistant's public Repairs API."""

from __future__ import annotations
import asyncio
from collections.abc import Callable

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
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


class ConnectionRepairs:
    """Give each outage its own grace period and share one entry-level warning."""

    def __init__(self, hass: HomeAssistant, entry_id: str, name: Callable[[str], str]) -> None:
        self.hass, self.entry_id, self.name = hass, entry_id, name
        self.pending: dict[str, asyncio.TimerHandle] = {}
        self.reported: set[str] = set()

    def lost(self, key: str) -> None:
        if key not in self.pending and key not in self.reported:
            self.pending[key] = self.hass.loop.call_later(15 * 60, self._elapsed, key)

    def _elapsed(self, key: str) -> None:
        del self.pending[key]
        self.reported.add(key)
        self._publish()

    def clear(self, key: str) -> None:
        if timer := self.pending.pop(key, None):
            timer.cancel()
        if key in self.reported:
            self.reported.remove(key)
            self._publish()

    def reset(self) -> None:
        for timer in self.pending.values():
            timer.cancel()
        self.pending.clear()
        self.reported.clear()
        self._publish()

    def _publish(self) -> None:
        if not self.reported:
            ir.async_delete_issue(self.hass, DOMAIN, "connection_lost")
            return
        names = sorted(self.name(key) for key in self.reported)
        create_issue(
            self.hass,
            "connection_lost",
            "connection_lost" if len(names) == 1 else "connections_lost",
            self.entry_id,
            ir.IssueSeverity.WARNING,
            {"names": ", ".join(names), "count": str(len(names))},
        )
