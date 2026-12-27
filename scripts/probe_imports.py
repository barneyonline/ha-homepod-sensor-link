"""Load all integration modules in a fresh interpreter."""

import asyncio
import importlib
from importlib.metadata import version
import pkgutil
import sys
import warnings
import unittest


def monitor_background_errors() -> list[bool]:
    """Count unhandled asyncio errors without retaining exception details."""
    errors: list[bool] = []

    def test_loop() -> asyncio.AbstractEventLoop:
        loop = asyncio.new_event_loop()
        loop.set_exception_handler(lambda _loop, _context: errors.append(True))
        return loop

    unittest.IsolatedAsyncioTestCase.loop_factory = staticmethod(test_loop)
    return errors


def probe(tag: str) -> None:
    actual = version("homeassistant")
    print("HA", actual, "aiohomekit", version("aiohomekit"))
    if tag != "stable" and actual != tag:
        raise RuntimeError("Unexpected HA image version")
    integration = importlib.import_module("custom_components.homepod_sensor_link")
    for module in pkgutil.iter_modules(integration.__path__, integration.__name__ + "."):
        importlib.import_module(module.name)


if __name__ == "__main__":
    warnings.filterwarnings("error", category=DeprecationWarning, module=r"^custom_components\.homepod_sensor_link\b")
    if sys.argv[1] == "--suite":
        errors = monitor_background_errors()
        suite = unittest.defaultTestLoader.discover("tests")
        result = unittest.TextTestRunner().run(suite)
        if errors:
            print(f"Unhandled background task failures: {len(errors)}", file=sys.stderr)
        raise SystemExit(bool(errors) or not result.wasSuccessful())
    else:
        probe(sys.argv[1])
