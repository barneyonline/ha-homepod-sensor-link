"""Offline fixtures for simulated multicast service resolution."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.components import zeroconf

from custom_components.homepod_sensor_link import resolution


@contextmanager
def simulated_browse(start_browser, service_info):
    """Run a synthetic browser and resolve its advertisements without network or delay."""
    with (
        patch.object(zeroconf, "async_get_async_instance", AsyncMock(return_value=SimpleNamespace(zeroconf=object()))),
        patch.object(resolution, "AsyncServiceBrowser", start_browser),
        patch.object(resolution, "AsyncServiceInfo", service_info),
        patch.object(resolution, "DISCOVERY_WINDOW_SECONDS", 0),
    ):
        yield


def empty_browse(browser):
    """Return the supplied browser without advertising any multicast services."""
    return simulated_browse(Mock(return_value=browser), Mock(side_effect=AssertionError("unexpected service lookup")))
