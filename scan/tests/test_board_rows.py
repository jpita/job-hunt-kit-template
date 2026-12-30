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



if __name__ == "__main__":
    unittest.main()
