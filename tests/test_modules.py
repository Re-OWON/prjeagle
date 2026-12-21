"""Every prjeagle module imports (no side effects at import time, no real database needed)."""
import importlib
import pkgutil
import unittest

import prjeagle


class Imports(unittest.TestCase):
    def test_all_modules_import(self):
        names = [m.name for m in pkgutil.walk_packages(prjeagle.__path__, "prjeagle.")
                 if not m.name.endswith(".__main__")]
        self.assertGreaterEqual(len(names), 20)
        for n in names:
            with self.subTest(module=n):
                importlib.import_module(n)


if __name__ == "__main__":
    unittest.main()
