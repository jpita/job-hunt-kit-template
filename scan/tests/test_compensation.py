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

    def test_bare_dollar_cannot_be_euros_or_pounds(self):
        for text in ("$80,000 to €120,000 annually", "£80k-$120k", "$80k-120k EUR"):
            with self.subTest(text=text):
                self.assertEqual(compensation.extract(pay=text), [])

    def test_bare_dollar_can_share_a_dollar_currency(self):
        for text, code in (("$80k to CA$120k", "CAD"), ("AUD 80k-$120k", "AUD")):
            with self.subTest(text=text):
                band, = compensation.extract(pay=text)
                self.assertEqual(band["currency"], code)

    def test_equivalent_or_shared_currency_is_preserved(self):
        for text in ("USD 80k to US$125k", "$80k-$125k USD", "80k to 125k USD"):
            with self.subTest(text=text):
                salary = compensation.best(compensation.extract(pay=text))
                self.assertEqual((salary["annual_min"], salary["annual_max"]), (80000, 125000))
