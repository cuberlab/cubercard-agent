"""Bound untrusted text for human-readable CLI output."""
import re

MAX_DISPLAY_CHARS = 2048  # Bounds the number of regex replacements per human-readable line.
# Control and bidi characters from an .apkg (media and deck names) would forge output lines or drive the terminal.
UNSAFE_DISPLAY_RE = re.compile("[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]")


def short_text(text: str) -> str:
    if len(text) > MAX_DISPLAY_CHARS:
        return text[:MAX_DISPLAY_CHARS] + "…"
    return text


def printable(text: str) -> str:
    return UNSAFE_DISPLAY_RE.sub(lambda m: f"\\u{ord(m[0]):04x}", short_text(text))
