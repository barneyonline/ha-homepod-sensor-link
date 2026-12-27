"""Only isolated documentation updates may omit the runtime suite."""

import unittest

from scripts.ci_scope import scope


class ScopeTests(unittest.TestCase):
    def test_classification(self):
        self.assertEqual(scope([b"AGENTS.md", b"README.md"]), "docs")
        self.assertEqual(scope([]), "full")
        for path in (b"scripts/a.py", b"new.md", b".github/workflows/validate.yml", b"README.md\n", b"manifest.json"):
            self.assertEqual(scope([path]), "full")
            self.assertEqual(scope([b"README.md", path]), "full")
