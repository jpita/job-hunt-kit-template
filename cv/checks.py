"""Text checks for a rendered CV. Standard library only."""
import re


def names_tool(tool, text):
    """True when the text names this tool, also for C++, C#, .NET and tools split over two lines.

    A symbol is not a word character, so \\b fails next to one. Banning "C" does not flag
    "C++" or "C#".
    """
    words = r"\s+".join(re.escape(word) for word in tool.split())
    after = r"(?![\w+#])" if re.search(r"\w$", tool.strip()) else ""
    return bool(words and re.search(r"(?<!\w)" + words + after, text, re.I))
