"""Exercise Home Assistant's diagnostics download with synthetic HomePod Repairs."""

from functools import partial
import json
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from aiohttp.web import Request
from homeassistant.components import diagnostics as ha_diagnostics, http
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import MAJOR_VERSION
from homeassistant.helpers import issue_registry as ir

from custom_components.homepod_sensor_link import diagnostics
from custom_components.homepod_sensor_link.credentials import DOMAIN
import test_onboarding_v2 as fixtures


class DiagnosticsDownloadTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.OnboardingTests.asyncSetUp
    asyncTearDown = fixtures.OnboardingTests.asyncTearDown
    make_runtime = fixtures.OnboardingTests.make_runtime

    async def download(self, entry):
        self.hass.data[ha_diagnostics._DIAGNOSTICS_DATA] = ha_diagnostics.DiagnosticsData()
        ha_diagnostics._register_diagnostics_platform(self.hass, DOMAIN, diagnostics)
        request = MagicMock(spec=Request)
        request.app = {http.KEY_HASS: self.hass}
        request.__getitem__.side_effect = {http.KEY_HASS_USER: SimpleNamespace(is_admin=True)}.__getitem__
        # Keep system and installed component metadata out of the synthetic download.
        with (
            patch.object(ha_diagnostics, "async_get_system_info", return_value={"user": "example"}),
            patch.object(
                ha_diagnostics, "async_get_integration", return_value=SimpleNamespace(manifest={"domain": DOMAIN})
            ),
            patch.object(ha_diagnostics, "async_get_custom_components", return_value={}),
            patch.object(ha_diagnostics, "async_get_domain_setup_times", return_value={}),
        ):
            response = await ha_diagnostics.DownloadDiagnosticsView().get(request, "config_entry", entry.entry_id)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.content_type, "application/json")
        self.assertTrue(response.headers["Content-Disposition"].startswith("attachment;"))
        for name in ("Disposable HomePod", "Example A", "Example B"):
            self.assertNotIn(name, response.text)
        payload = json.loads(response.text)
        self.assertIn("devices", payload["data"])
        return {issue["issue_id"]: issue for issue in payload["issues"]}

    async def test_download_protects_access_and_grouped_connection_repairs(self):
        entry, runtime = await self.make_runtime()
        try:
            await self.check_downloads(entry, runtime)
        finally:
            await runtime.stop()

    async def check_downloads(self, entry, runtime):
        entry._async_set_state(self.hass, ConfigEntryState.LOADED, None)
        outages = runtime.connections
        outages.reported.update({"first": "Example A", "second": "Example B"})

        def publish():
            runtime._access_error(self.key, "authentication_failed", None)
            outages._publish()

        publish()
        access = "access_" + self.key
        issues = await self.download(entry)
        for key in (access, "connection_lost"):
            self.assertFalse(issues[key]["is_persistent"])
            self.assertNotIn("translation_placeholders", issues[key])

        # Only persistent issues export placeholders. Exercise Core's 2027.1
        # redaction hook without changing persistence in the integration.
        if MAJOR_VERSION >= 2027:
            runtime._clear_sensor_issue(self.key)
            ir.async_delete_issue(self.hass, DOMAIN, "connection_lost")
            with patch.object(ir, "async_create_issue", partial(ir.async_create_issue, is_persistent=True)):
                publish()
            issues = await self.download(entry)
            self.assertEqual(issues[access]["translation_placeholders"], {"name": ha_diagnostics.REDACTED})
            self.assertEqual(
                issues["connection_lost"]["translation_placeholders"],
                {"names": ha_diagnostics.REDACTED, "count": "2"},
            )
            registry = ir.async_get(self.hass)
            self.assertEqual(
                registry.async_get_issue(DOMAIN, access).translation_placeholders["name"], "Disposable HomePod"
            )
            self.assertEqual(
                registry.async_get_issue(DOMAIN, "connection_lost").translation_placeholders["names"],
                "Example A, Example B",
            )
