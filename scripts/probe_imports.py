"""Load all integration modules in a fresh interpreter."""

import importlib
from importlib.metadata import version
import pkgutil
import sys
import warnings
import unittest


def probe(tag):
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
        suite = unittest.defaultTestLoader.discover("tests")
        raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
    else:
        probe(sys.argv[1])
