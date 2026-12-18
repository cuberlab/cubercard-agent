"""Extract media and plain text from Anki note fields."""
import html
import re
from collections.abc import Iterator
from pathlib import Path

VIDEO_EXT = {".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi", ".mpg", ".mpeg"}
MEDIA_START_RE = re.compile(r"(\[sound:)|<img\b", re.I)
SRC_RE = re.compile(r"\bsrc\s*=\s*", re.I)
STYLE_OPEN_RE = re.compile(r"<(style|script)\b", re.I)
STYLE_RE = re.compile(r"(?is)<(style|script)\b.*?</\1>")
BLOCK_TAG_RE = re.compile(r"(?i)<br\s*/?>|</(div|p|li|tr|h[1-6])>|<(div|p|li|tr|h[1-6])\b[^>]*>")
ANY_TAG_RE = re.compile(r"(?s)<[^>]*>")


def media_matches(value: str):
    """Yield (start, end, group, filename) in linear time for sound (1) and image (2–4) references.
    No closing "]" means no later [sound: can close. If an <img has no usable src= before its first ">",
    neither does any other <img starting before that ">"."""
    pos, n = 0, len(value)
    last_gt, last_bracket = value.rfind(">"), value.rfind("]")
    last_quote = {'"': value.rfind('"'), "'": value.rfind("'")}
    img_from = 0  # <img starts before this cannot match
    while (m := MEDIA_START_RE.search(value, pos)) is not None:
        start = m.start()
        if m.group(1):
            close = value.find("]", m.end()) if m.end() <= last_bracket else -1
            if close > m.end():
                yield start, close + 1, 1, value[m.end():close]
                pos = close + 1
                continue
            pos = start + 1
            continue
        if start < img_from:
            pos = start + 1
            continue
        first_gt = value.find(">", m.end()) if m.end() <= last_gt else -1
        if first_gt < 0:
            img_from = n + 1
            pos = start + 1
            continue
        found = None
        for src in SRC_RE.finditer(value, m.end(), first_gt):
            v = src.end()
            quote = value[v] if v < n else ""
            if quote in last_quote and last_quote[quote] > v:
                close = value.find(quote, v + 1)
                if close < last_gt:
                    found = (value.find(">", close + 1) + 1, 2 if quote == '"' else 3, value[v + 1:close])
                    break
            if v < n and value[v] != ">" and not value[v].isspace():
                run = v
                while run < n and value[run] != ">" and not value[run].isspace():
                    run += 1
                found = (value.find(">", run) + 1, 4, value[v:run])
                break
        if found is None:
            img_from = first_gt + 1
            pos = start + 1
            continue
        yield start, found[0], found[1], found[2]
        pos = found[0]


def iter_media(value: str) -> Iterator[tuple[str, str]]:
    for _, _, group, raw in media_matches(value):
        name = html.unescape(raw.strip())
        if group == 1:
            yield "video" if Path(name).suffix.lower() in VIDEO_EXT else "audio", name
        elif name and not re.match(r"^(https?:|data:)", name, re.I):
            yield "image", name


def extract_media(value: str) -> list[tuple[str, str]]:
    """[(block_type, filename)] in order of appearance."""
    return list(iter_media(value))


def _sub_tags(pattern: re.Pattern, repl: str, text: str) -> str:
    """pattern.sub for a pattern whose matches end in ">": past the last ">" nothing can match, and before it every
    start has a ">" ahead, so it never rescans to the end of the text from each start."""
    end = text.rfind(">") + 1
    return pattern.sub(repl, text[:end]) + text[end:]


def _drop_style_script(text: str) -> str:
    """STYLE_RE.sub(" ", text) without rescanning to the end from each opener that has no closer. The closer is a
    backreference, so openers whose text lowercases the same close the same way: once one finds no closer after it,
    no later one will."""
    out, pos, dead = [], 0, set()
    for m in STYLE_OPEN_RE.finditer(text):
        key = m.group(1).lower()
        if m.start() < pos or key in dead:
            continue
        found = STYLE_RE.match(text, m.start())
        if found is None:
            dead.add(key)
            continue
        out += [text[pos:m.start()], " "]
        pos = found.end()
    return "".join(out) + text[pos:]


def strip_html(value: str) -> str:
    parts, last = [], 0
    for start, end, _, _ in media_matches(value):
        parts += [value[last:start], " "]
        last = end
    text = "".join(parts) + value[last:]
    text = _drop_style_script(text)
    text = _sub_tags(BLOCK_TAG_RE, "\n", text)
    text = _sub_tags(ANY_TAG_RE, "", text)
    text = html.unescape(text).replace("\xa0", " ")
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in text.split("\n")]
    return "\n".join(line for line in lines if line)
