"""The banned tool check that cv/build.sh runs on every CV."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cv"))
import checks


class BannedToolTests(unittest.TestCase):
    def test_a_tool_on_the_page_is_found(self):
        for tool, text in (
            ("Selenium", "Python, Selenium."),
            ("C++", "Tools: C++, Python"),
            ("C++", "Built with C++17"),
            ("C#", "Tools: C#"),
            (".NET", "Python, .NET, SQL"),
            ("Azure DevOps", "Jenkins, Azure\n   DevOps, Git"),
            ("C", "C/C++"),
        ):
            with self.subTest(tool=tool, text=text):
                self.assertTrue(checks.names_tool(tool, text))

    def test_a_longer_name_is_another_tool(self):
        for tool, text in (
            ("Java", "JavaScript"),
            ("C", "C++ and C#"),
            (".NET", "me@example.net"),
            ("Go", "Google Cloud"),
            ("", "Python"),
        ):
            with self.subTest(tool=tool, text=text):
                self.assertFalse(checks.names_tool(tool, text))


if __name__ == "__main__":
    unittest.main()
