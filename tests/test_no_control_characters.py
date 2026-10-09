"""No source file may contain a stray control character.

Writing a regex through a patch script turns "\b" into a literal backspace
(0x08) if the escaping slips, and the result is invisible in an editor, in
grep output and in a terminal — the regex simply stops matching. This has
happened three times: a SHORTS pattern, a wardrobe-grid pattern, and a
waist-size pattern that silently made every ungendered item department-less.
"""
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SOURCES = sorted(p for p in list((ROOT / "app").rglob("*.py"))
                 + list((ROOT / "tests").rglob("*.py")))

# Tab, newline and carriage return are the only control characters that belong
# in source. Everything else below 0x20 is a mistake.
ALLOWED = {"\t", "\n", "\r"}


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.name)
def test_no_control_characters_in_source(path):
    text = path.read_text(encoding="utf-8")
    for number, line in enumerate(text.splitlines(), start=1):
        for column, char in enumerate(line, start=1):
            if ord(char) < 32 and char not in ALLOWED:
                pytest.fail(
                    f"{path.name}:{number}:{column} holds control character "
                    f"0x{ord(char):02x} — almost certainly an escape that "
                    f"should have stayed a backslash sequence: {line.strip()!r}")
