"""Salary bounds must describe one currency before they can qualify a role."""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import scan_fixture

compensation = scan_fixture.load("compensation")


class SalaryRanges(unittest.TestCase):
    def test_incompatible_bounds_cannot_form_a_usd_range(self):
        for text in ("USD 80k to CAD 125k annually", "US$80,000 - A$120,000 per year", "CAD 80k - 125k USD"):
            with self.subTest(text=text):
                self.assertIsNone(compensation.best(compensation.extract(pay=text)))

    def test_equivalent_or_shared_currency_is_preserved(self):
        for text in ("USD 80k to US$125k", "$80k-$125k USD", "80k to 125k USD"):
            with self.subTest(text=text):
                salary = compensation.best(compensation.extract(pay=text))
                self.assertEqual((salary["annual_min"], salary["annual_max"]), (80000, 125000))
