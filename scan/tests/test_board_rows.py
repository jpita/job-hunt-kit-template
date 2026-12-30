"""Rows that a board read closes for a reason, rule words, pay ranges and the rules queue."""
import contextlib
import datetime
import io
import json
import pathlib
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import scan_fixture

compensation, rule_reports, rules, rules_queue, scan = scan_fixture.load(
    "compensation", "rule_reports", "rules", "rules_queue", "scan")

class RuleWordTests(unittest.TestCase):
    def test_itar_is_a_word_and_not_a_part_of_another_word(self):
        clearance = dict(rules.HARD)["security clearance"]
        for text in ("Tests of military systems.", "Militaria and limitar"):
            self.assertIsNone(clearance.search(text), text)
        for text in ("This role is subject to ITAR.", "EAR/ITAR controls apply", "a security clearance is required"):
            self.assertIsNotNone(clearance.search(text), text)

    def test_a_range_with_one_k_is_read_in_thousands(self):
        for text, shown, low, high in (("$150-180k", "$150k - $180k", 150000, 180000),
                                       ("€55-70K", "€55K - €70K", 55000, 70000),
                                       ("$150k-180k", "$150k - $180k", 150000, 180000)):
            self.assertEqual(rules.salary("", f"The salary range is {text} per year."), shown)
            for found in (compensation.extract(pay=text), compensation.extract(body=f"Salary range: {text}")):
                self.assertEqual([(item["min"], item["max"]) for item in found], [(low, high)])
        # Small figures with no k stay as they are.
        self.assertEqual(rules.salary("", "The salary is $15-18 per hour."), "")
        self.assertEqual([(i["min"], i["max"]) for i in compensation.extract(pay="$400-2k")], [(400.0, 2000.0)])


if __name__ == "__main__":
    unittest.main()
