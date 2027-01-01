"""Regression cases for production Python exception handling ceilings."""

import unittest
from pathlib import Path

from ops.scratch import Scratch
from tests.exception_budget import broad_counts, check_exception_budget


class ExceptionBudgetTests(unittest.TestCase):
    def test_ast_covers_bare_tuple_qualified_and_exception_group_handlers(self):
        sample = """
# except Exception:
s = "except BaseException:"
try: f()
except (OSError, builtins.Exception): pass
except BaseException: raise
except: raise
try: g()
except* Exception: pass
try: h()
except (FileNotFoundError, UnicodeError): pass
"""
        self.assertEqual(broad_counts(sample), (4, 2))

    def test_new_package_handler_cannot_spend_another_packages_budget(self):
        with Scratch() as tmp:
            root = Path(tmp)
            module = root / "ops/example.py"
            module.parent.mkdir()
            handler = "try: f()\nexcept Exception: raise\n"
            module.write_text(handler * 4)
            with self.assertRaisesRegex(SystemExit, "ops"):
                check_exception_budget(root)
            module.write_text("try: f()\nexcept OSError: raise\n")
            check_exception_budget(root)
