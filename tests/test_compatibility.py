"""Compatibility runs must use isolated images and exact release selectors."""

import unittest
from unittest.mock import patch

from scripts.compatibility import check, image_for


class CompatibilityTests(unittest.TestCase):
    def test_selectors(self):
        for tag in ("stable", "2026.12.0", "2026.12.0b2"):
            self.assertTrue(image_for(tag).endswith(":" + tag))
        for tag in ("", "latest", "stable --privileged", "../other", "2026.12"):
            with self.assertRaises(ValueError):
                image_for(tag)

    @patch("scripts.compatibility.subprocess.run")
    def test_offline(self, run):
        check("stable")
        pull, probe, suite = run.call_args_list
        self.assertEqual(pull.args[0][:2], ["docker", "pull"])
        for call in (probe, suite):
            args = call.args[0]
            self.assertEqual(args[args.index("--network") + 1], "none")
            self.assertTrue(args[args.index("-v") + 1].endswith(":ro"))
            self.assertTrue(call.kwargs["check"])
