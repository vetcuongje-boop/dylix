#!/usr/bin/env python3
"""Check stable catalog keys and provenance after Chinese-to-Vietnamese localization."""
import json
from pathlib import Path

root = Path(__file__).resolve().parents[1]
articles = json.loads((root / "Resources/HelpArticles/articles.json").read_text(encoding="utf-8"))
expected_pages = {
    "\u7f16\u8bd1\u4e0e\u4f7f\u7528\u8bf4\u660e",
    "\u8f6f\u4ef6\u529f\u80fd\u8bf4\u660e",
    "\u9690\u79c1\u4e0e\u672c\u5730\u5b58\u50a8",
}
assert set(articles) == expected_pages
studio = (root / "App/Studio.m").read_text(encoding="utf-8")
for key, page in articles.items():
    # These keys are lookup identifiers, not display prose to translate.
    assert key in studio
    assert page["subtitle"] and page["symbol"] and page["sections"]
    for section in page["sections"]:
        assert section["title"] and section["text"]

source = json.loads((root / "Resources/Personas/SOURCE.json").read_text(encoding="utf-8"))
entries = {
    entry["builtinKey"]: entry
    for group in source["sources"]
    for entry in group["entries"]
}
assert entries["builtin.current.codexx.seagull3"]["file"] == "examples/\u6d77\u9e25" + "3.0\u7834\u7532.md"
print("PASS stable help lookup keys, help fields, and persona source filename")
