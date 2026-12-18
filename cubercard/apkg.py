"""Convert an Anki ``.apkg`` into a Cuber Card manifest.

Reads ``collection.anki21b`` (zstd-compressed, schema 18), ``collection.anki21``
or ``collection.anki2`` (legacy JSON models), whichever is newest. Every Anki
card becomes one manifest card; cloze notes become one ``kind: cloze`` card per
``{{cN::…}}`` number. Fields become text blocks, ``[sound:x]`` becomes
audio/video, ``<img src>`` becomes image, other HTML is stripped. The revlog
becomes ``history[]`` and FSRS replay of it becomes the initial ``state``.
"""
from __future__ import annotations

import hashlib
import html
import json
import re
import sqlite3
import sys
import zipfile
import zlib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import chain
from operator import itemgetter
from pathlib import Path
from typing import AbstractSet, Any, cast

import zstandard

from . import fsrs
from .api import CliError
from .display import iter_preview_lines as iter_preview_lines, preview_lines as preview_lines, short_text
from .manifest import (DECKS_FILE, KINDS, MAX_BLOCKS, MAX_CLOZE_INDEX, MAX_DECK_DEPTH, MAX_MEDIA_BYTES, MAX_TEXT_CHARS,
                       TEXT_TYPES, ClozeExpansionBudget, ManifestError, cloze_answers, cloze_indexes, cloze_plain,
                       cloze_text_too_long, mime_for)

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
COLLECTIONS = ("collection.anki21b", "collection.anki21", "collection.anki2")
VIDEO_EXT = {".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi", ".mpg", ".mpeg"}
SPECIAL_REFS = {"FrontSide", "Tags", "Deck", "Subdeck", "Card", "CardFlag", "Type", "CardID"}
SOUND_RE = re.compile(r"\[sound:([^\]]+)\]")
IMG_RE = re.compile(r"<img\b[^>]*?\bsrc\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))[^>]*>", re.I)
MEDIA_RE = re.compile(SOUND_RE.pattern + "|" + IMG_RE.pattern, re.I)
# MEDIA_RE spells out what media_matches finds; on untrusted fields the regex backtracks in cubic time
# (an unterminated <img src=src=...), so the code walks the same matches in linear time instead.
MEDIA_START_RE = re.compile(r"(\[sound:)|<img\b", re.I)
SRC_RE = re.compile(r"\bsrc\s*=\s*", re.I)
STYLE_OPEN_RE = re.compile(r"<(style|script)\b", re.I)
STYLE_RE = re.compile(r"(?is)<(style|script)\b.*?</\1>")
BLOCK_TAG_RE = re.compile(r"(?i)<br\s*/?>|</(div|p|li|tr|h[1-6])>|<(div|p|li|tr|h[1-6])\b[^>]*>")
ANY_TAG_RE = re.compile(r"(?s)<[^>]*>")
REF_RE = re.compile(r"\{\{([^{}]+)\}\}")
BLOCK_ROLES = set(TEXT_TYPES) | {"skip"}
MAPPING_KEYS = {"kind", "lang", "term", "definition", "context", "source", "blocks", "front", "back", "templates", "skip"}
# Decompression bounds: a small .apkg must not expand into unbounded memory or disk.
MAX_COLLECTION_BYTES = 1 << 30  # 1 GiB uncompressed collection database
MAX_QUERY_ROWS = 1_000_000
MAX_QUERY_BYTES = 1 << 30  # Total size of SQLite result tuples and their values.
MAX_QUERY_STEPS = 100_000_000  # SQLite VM instructions across collection reads.
MAX_MEDIA_INDEX_BYTES = 64 << 20  # 64 MiB uncompressed ``media`` index
MAX_MEDIA_FILE_BYTES = 256 << 20  # 256 MiB per uncompressed media file
MAX_TOTAL_MEDIA_BYTES = 4 << 30  # 4 GiB of media written by one conversion
MAX_MEDIA_CHECK_BYTES = 8 << 30  # bytes the media check before writing may decode, rejected files included
ZIP_METHODS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)  # bzip2/lzma decode a whole read with no output cap
# Hard cap on Anki deck nesting (the server allows MAX_DECK_DEPTH; deeper trees only warn up to here).
MAX_APKG_DECK_DEPTH = 32
MAX_VARINT_BYTES = 10


class ApkgError(CliError):
    pass


@dataclass
class DecodeBudget:
    left: int  # Bytes this conversion can still decode.

    def charge(self, n: int) -> None:
        self.left -= n
        if self.left < 0:
            raise CliError(f"media in this .apkg decodes to more than {MAX_MEDIA_CHECK_BYTES} bytes; refusing to go on")


@dataclass
class Template:
    ord: int
    name: str
    qfmt: str
    afmt: str


@dataclass
class NoteType:
    id: int
    name: str
    is_cloze: bool
    fields: list[str]
    templates: list[Template]


@dataclass
class Collection:
    note_types: dict[int, NoteType]
    decks: dict[int, str]
    notes: dict[int, dict]
    cards: list[dict]
    revlog: dict[int, list[dict]]
    media: dict[str, str]  # filename -> zip member
    zip: zipfile.ZipFile
    source_sha256: str
    collection_name: str


# ---------------------------------------------------------------- protobuf (minimal reader)

def _varint(buf: bytes, i: int) -> tuple[int, int]:
    result = 0
    for shift in range(0, 7 * MAX_VARINT_BYTES, 7):
        if i >= len(buf):
            raise ApkgError("truncated protobuf varint")
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
    raise ApkgError(f"protobuf varint longer than {MAX_VARINT_BYTES} bytes")


def proto_fields(buf: bytes) -> dict[int, list[Any]]:
    out: dict[int, list[Any]] = {}
    i = 0
    while i < len(buf):
        tag, i = _varint(buf, i)
        number, wire = tag >> 3, tag & 7
        if wire == 0:
            value, i = _varint(buf, i)
        elif wire == 2:
            length, i = _varint(buf, i)
            value, i = buf[i:i + length], i + length
        elif wire == 1:
            value, i = buf[i:i + 8], i + 8
        elif wire == 5:
            value, i = buf[i:i + 4], i + 4
        else:
            raise ApkgError(f"unsupported protobuf wire type {wire}")
        out.setdefault(number, []).append(value)
    return out


def _too_large(what: str, limit: int) -> ApkgError:
    return ApkgError(f"{what} is larger than {limit} bytes uncompressed; refusing to expand it")


def _maybe_zstd(data: bytes, limit: int, what: str, budget: DecodeBudget | None = None) -> bytes:
    if data[:4] != ZSTD_MAGIC:
        if len(data) > limit:
            raise _too_large(what, limit)
        return data
    reader = zstandard.ZstdDecompressor().stream_reader(data)
    chunks, total = [], 0
    while True:
        request = min(1 << 20, limit + 1 - total)
        if budget:
            request = min(request, budget.left + 1)  # Allow an EOF probe at the exact limit.
        try:
            chunk = reader.read(request)
        except zstandard.ZstdError:
            if budget:
                # A failed call can discard both its output and a partial native decode block.
                budget.charge(request + zstandard.BLOCKSIZE_MAX)
            raise
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if budget:
            budget.charge(len(chunk))
        if total > limit:
            if budget:
                budget.charge(zstandard.BLOCKSIZE_MAX)  # The decoder may still hold unreturned output.
            raise _too_large(what, limit)
        chunks.append(chunk)


def _read_member(zf: zipfile.ZipFile, member: str, limit: int, what: str, budget: DecodeBudget | None = None) -> bytes:
    info = zf.getinfo(member)
    if info.compress_type not in ZIP_METHODS:
        raise ApkgError(f"{what} uses zip compression method {info.compress_type}; only stored and deflate are read")
    if info.file_size > limit + (limit >> 8) + 1024:  # Allow zstd frame overhead inside the zip.
        raise _too_large(what, limit)
    try:
        with zf.open(info) as fh:
            if budget:
                cost = info.file_size
                if cost and info.compress_type == zipfile.ZIP_DEFLATED:
                    # zipfile rounds the last read up and may flush pending zlib output
                    # before slicing it to the declared length. Reserve a window for the drain.
                    cost += zipfile.ZipExtFile.MIN_READ_SIZE - 1 + (1 << zlib.MAX_WBITS)
                budget.charge(max(cost, info.compress_size))  # Includes input work and failed CRC checks.
            return _maybe_zstd(fh.read(info.file_size), limit, what, budget)  # zipfile truncates after inflating.
    except (zlib.error, zipfile.BadZipFile, zstandard.ZstdError, EOFError) as error:
        raise ApkgError(f"cannot decode {what}: {error}") from error


# ---------------------------------------------------------------- reading

def _media_map(zf: zipfile.ZipFile) -> dict[str, str]:
    if "media" not in zf.namelist():
        return {}
    raw = _read_member(zf, "media", MAX_MEDIA_INDEX_BYTES, "media index")
    try:
        data = json.loads(raw.decode("utf-8"))
        return {name: member for member, name in data.items()}
    except (UnicodeDecodeError, ValueError):
        pass
    out = {}
    for index, entry in enumerate(proto_fields(raw).get(1, [])):
        f = proto_fields(entry)
        name = f.get(1, [b""])[0].decode("utf-8")
        member = str(f[255][0]) if 255 in f else str(index)
        if name:
            out[name] = member
    return out


def _legacy_models(conn) -> tuple[dict[int, NoteType], dict[int, str]]:
    row = conn.execute("SELECT models, decks FROM col").fetchone()
    models = json.loads(row[0] or "{}")
    decks = json.loads(row[1] or "{}")
    types = {}
    for mid, m in models.items():
        fields = [f["name"] for f in sorted(m.get("flds", []), key=lambda f: f.get("ord", 0))]
        tmpls = [Template(int(t.get("ord", i)), t.get("name", f"Card {i + 1}"), t.get("qfmt", ""), t.get("afmt", ""))
                 for i, t in enumerate(m.get("tmpls", []))]
        types[int(mid)] = NoteType(int(mid), m.get("name", str(mid)), m.get("type", 0) == 1, fields, tmpls)
    return types, {int(k): v.get("name", k) for k, v in decks.items()}


def _schema18_models(conn) -> tuple[dict[int, NoteType], dict[int, str]]:
    types = {}
    for ntid, name, config in conn.execute("SELECT id, name, config FROM notetypes"):
        kind = proto_fields(config or b"").get(1, [0])[0]
        fields_query = conn.execute("SELECT ord, name FROM fields WHERE ntid = ?", (ntid,))
        fields = [name for _, name in sorted(fields_query, key=itemgetter(0))]
        tmpls = []
        templates = conn.execute("SELECT ord, name, config FROM templates WHERE ntid = ?", (ntid,))
        for ord_, tname, tconfig in sorted(templates, key=itemgetter(0)):
            if not isinstance(ord_, int):
                raise ApkgError("template ordinal must be an integer")
            f = proto_fields(tconfig or b"")
            q = f.get(1, [b""])[0].decode("utf-8")
            a = f.get(2, [b""])[0].decode("utf-8")
            tmpls.append(Template(ord_, tname, q, a))
        types[ntid] = NoteType(ntid, name, kind == 1, fields, tmpls)
    decks = {did: name.replace("\x1f", "::") for did, name in conn.execute("SELECT id, name FROM decks")}
    return types, decks


def _anki_id(value: Any, what: str) -> int:
    """Anki deck ids are integers, but SQLite does not enforce column types: a crafted collection can put text
    such as ``x/../../evil`` there, which would end up in ``manifest-anki-<id>.json``. Reject anything else."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApkgError(f"{what} must be an integer, got {value!r}")
    return value


def _limit_collection_queries(conn: sqlite3.Connection) -> None:
    rows_left, bytes_left = MAX_QUERY_ROWS, MAX_QUERY_BYTES
    steps_left = MAX_QUERY_STEPS
    interval = max(1, min(1000, steps_left))

    def interrupt():
        nonlocal steps_left
        steps_left -= interval
        return steps_left <= 0

    def account_row(cursor, row):
        nonlocal rows_left, bytes_left
        rows_left -= 1
        bytes_left -= sys.getsizeof(row) + sum(map(sys.getsizeof, row))
        if rows_left < 0 or bytes_left < 0:
            raise ApkgError("collection query result exceeds the import limit")
        return row

    conn.set_progress_handler(interrupt, interval)
    conn.row_factory = account_row
    conn.execute("PRAGMA trusted_schema = OFF")


def _uses_schema18(conn: sqlite3.Connection) -> bool:
    # sqlite_master works on older SQLite builds too. A stored table has its own
    # b-tree and canonical CREATE TABLE text; views and virtual tables do not.
    tables = dict(conn.execute("""
        SELECT lower(name), type = 'table' AND rootpage > 0 AND sql LIKE 'CREATE TABLE %'
          FROM main.sqlite_master
         WHERE name COLLATE NOCASE IN ('notes','cards','revlog','notetypes','fields','templates','decks','col')
    """))
    modern = "notetypes" in tables
    required = ["notes", "cards", "revlog"]
    required.extend(["notetypes", "fields", "templates", "decks"] if modern else ["col"])
    for name in required:
        if not tables.get(name):
            raise ApkgError(f"collection requires an ordinary table named {name}")
        # An ordinary table can still contain schema-defined expressions.
        if any(column[6] for column in conn.execute(f"PRAGMA main.table_xinfo({name})")):
            raise ApkgError(f"collection table {name} contains generated or hidden columns")
    return modern


def read_apkg(path: str | Path) -> Collection:
    path = Path(path)
    try:
        zf = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as error:
        raise ApkgError(f"{path} is not a readable .apkg (zip): {error}") from error
    names = set(zf.namelist())
    member = next((n for n in COLLECTIONS if n in names), None)
    if member is None:
        raise ApkgError(f"{path}: no collection.anki21b / anki21 / anki2 inside")
    data = _read_member(zf, member, MAX_COLLECTION_BYTES, f"{path}: {member}")
    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(data)
        _limit_collection_queries(conn)
        note_types, decks = _schema18_models(conn) if _uses_schema18(conn) else _legacy_models(conn)
        notes = {nid: {"id": nid, "mid": mid, "fields": flds.split("\x1f"), "tags": tags.split()}
                 for nid, mid, flds, tags in conn.execute("SELECT id, mid, flds, tags FROM notes")}
        # Account for rows as they arrive, before sorting; a SQLite sorter can
        # otherwise materialize the whole result before returning its first row.
        cards: list[dict[str, Any]] = [dict(zip(("id", "nid", "did", "ord", "type", "queue", "due", "odid"), r))
                 for r in conn.execute("SELECT id, nid, did, ord, type, queue, due, odid FROM cards")]
        cards.sort(key=itemgetter("nid", "ord"))
        decks = {_anki_id(did, f"{path}: deck id"): name for did, name in decks.items()}
        for card in cards:
            card["did"] = _anki_id(card["did"], f"{path}: card {card['id']} did")
            card["odid"] = 0 if card["odid"] is None else _anki_id(card["odid"], f"{path}: card {card['id']} odid")
            # A card in a filtered deck lives in odid; that is its real deck.
            card["home"] = card["odid"] or card["did"]
        revlog: dict[int, list[dict]] = {}
        for rid, cid, ease, ivl, ms, rtype in conn.execute("SELECT id, cid, ease, ivl, time, type FROM revlog"):
            revlog.setdefault(cid, []).append({"id": rid, "ease": ease, "ivl": ivl, "time": ms, "type": rtype})
        for history in revlog.values():
            history.sort(key=itemgetter("id"))
    except (sqlite3.Error, TypeError) as error:
        zf.close()
        raise ApkgError(f"cannot read {member}: {error}") from error
    except ApkgError:
        zf.close()
        raise
    finally:
        conn.close()
    from .manifest import sha256_file
    digest = sha256_file(path)
    return Collection(note_types, decks, notes, cards, revlog, _media_map(zf), zf, digest, member)


# ---------------------------------------------------------------- field conversion

def media_matches(value: str):
    """MEDIA_RE.finditer as (start, end, group 1-4) in linear time. A failed start tells something about later
    starts: no "]" after it means no later [sound: can close; an <img with no working src= before its first ">"
    means no other <img before that ">" has one either, since a src= value does not depend on where the tag began."""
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


def _iter_media(value: str) -> Iterator[tuple[str, str]]:
    for _, _, group, raw in media_matches(value):
        if group == 1:
            name = html.unescape(raw.strip())
            yield "video" if Path(name).suffix.lower() in VIDEO_EXT else "audio", name
        else:
            name = html.unescape(raw.strip())
            if name and not re.match(r"^(https?:|data:)", name, re.I):
                yield "image", name


def extract_media(value: str) -> list[tuple[str, str]]:
    """[(block_type, filename)] in order of appearance."""
    return list(_iter_media(value))


def _block_key(b: dict):
    return tuple(sorted((k, json.dumps(v, ensure_ascii=False, sort_keys=True)) for k, v in b.items() if k != "autoplay"))


def drop_front_repeats(back: list[dict], front: list[dict], *, keep_if_empty: bool = True) -> list[dict]:
    """Anki's ``{{FrontSide}}`` repeats the front on the back. Cuber Card keeps the front on screen when
    the answer is shown, so a back block whose content is already on the front is left out (autoplay
    does not count). A back that would become empty is kept as is, so the card still imports."""
    seen = {_block_key(b) for b in front}
    kept = [b for b in back if _block_key(b) not in seen]
    return kept or (back if keep_if_empty else [])


def _cloze_extras(blocks: Iterable[dict], front: Iterable[dict] = ()) -> list[dict]:
    repeated = {_block_key(block) for block in front}
    kept = []
    for block in blocks:
        if repeated and _block_key(block) in repeated:
            continue
        if len(kept) >= MAX_BLOCKS - 1:  # Reserve one block for the cloze text.
            raise ApkgError(f"cloze face has more than {MAX_BLOCKS} blocks")
        kept.append(block)
    return kept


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


def template_refs(fmt: str, fields: list[str], *, answer: bool = False) -> list[str]:
    out = []
    for m in REF_RE.finditer(fmt):
        inner = m.group(1).strip()
        if not inner or inner[0] in "#^/!":
            continue
        parts = [p.strip() for p in inner.split(":")]
        name, filters = parts[-1], parts[:-1]
        if "type" in filters and not answer:
            continue  # typed-answer box: the field is not shown on this face
        if name == "FrontSide" and "FrontSide" not in out:
            out.append("FrontSide")
        elif name in fields and name not in out:
            out.append(name)
    return out


def template_faces(nt: NoteType, tmpl: Template) -> tuple[list[str], list[str]]:
    front = [r for r in template_refs(tmpl.qfmt, nt.fields) if r != "FrontSide"]
    back_refs = template_refs(tmpl.afmt, nt.fields, answer=True)
    back: list[str] = []
    for r in back_refs:
        for name in (front if r == "FrontSide" else [r]):
            if name not in back:
                back.append(name)
    if not front:
        front = nt.fields[:1]
    if not back:
        back = [f for f in nt.fields if f not in front] or list(front)
    return front, back


def _cloze_ref(fmt: str) -> str | None:
    """re.search(r"\\{\\{[^{}]*cloze:([^{}]+)\\}\\}", fmt).group(1) without rescanning from every "cloze:": the first
    {{...}} holding a "cloze:" that has something after it, and the text after the last such "cloze:"."""
    for m in REF_RE.finditer(fmt):
        inner = m.group(1)
        at = inner[:-1].rfind("cloze:")
        if at >= 0:
            return inner[at + 6:]
    return None


def cloze_field(nt: NoteType) -> str:
    for tmpl in nt.templates:
        ref = _cloze_ref(tmpl.qfmt)
        if ref is not None and ref.strip() in nt.fields:
            return ref.strip()
    return nt.fields[0]


# ---------------------------------------------------------------- mapping

@dataclass
class TypePlan:
    nt: NoteType
    kind: str
    lang: str | None
    source: str | None
    term: str
    definition: str
    context: str | None
    roles: dict[str, str]
    faces: dict[int, tuple[list[str], list[str]]]  # template ord -> (front fields, back fields)
    field_indexes: dict[str, int]
    skip: bool = False
    cloze_text: str | None = None
    notes: int = 0
    cards: int = 0


def load_mapping(path: str | Path | None) -> dict:
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError) as error:
        raise ApkgError(f"cannot read mapping {path}: {error}") from error
    if not isinstance(data, dict) or not isinstance(data.get("note_types", {}), dict):
        raise ApkgError("mapping must be {\"note_types\": {\"<note type name>\": {...}}}")
    return data


def plan_types(col: Collection, mapping: dict) -> dict[int, TypePlan]:
    configs = mapping.get("note_types", {})
    by_name = {nt.name: nt for nt in col.note_types.values()}
    unknown = sorted(set(configs) - set(by_name))
    if unknown:
        raise ApkgError(f"mapping names unknown note type(s): {', '.join(unknown)}; present: {', '.join(sorted(by_name))}")
    plans = {}
    for nt in col.note_types.values():
        field_indexes: dict[str, int] = {}
        for index, name in enumerate(nt.fields):
            field_indexes.setdefault(name, index)
        if nt.is_cloze and len(field_indexes) != len(nt.fields):
            raise ApkgError("cloze note type contains duplicate field names")
        cfg = configs.get(nt.name, {})
        bad_keys = sorted(set(cfg) - MAPPING_KEYS)
        if bad_keys:
            raise ApkgError(f"mapping {nt.name}: unknown key(s) {', '.join(bad_keys)}")

        def need_field(name, label):
            if name is not None and name not in field_indexes:
                raise ApkgError(f"mapping {nt.name}.{label}: no field named {name!r} (fields: {', '.join(nt.fields)})")
            return name

        if not nt.fields:
            continue
        term = need_field(cfg.get("term"), "term") or (cloze_field(nt) if nt.is_cloze else nt.fields[0])
        definition = need_field(cfg.get("definition"), "definition") or (nt.fields[1] if len(nt.fields) > 1 else nt.fields[0])
        context = need_field(cfg.get("context"), "context") or (nt.fields[2] if len(nt.fields) > 2 and not nt.is_cloze else None)
        roles = {}
        for i, name in enumerate(nt.fields):
            roles[name] = "title" if i == 0 else "translation" if i == 1 else "text"
        if nt.is_cloze:
            roles = {name: "text" for name in nt.fields}
            roles[cloze_field(nt)] = "cloze"
        for name, role in (cfg.get("blocks") or {}).items():
            need_field(name, "blocks")
            if role not in BLOCK_ROLES:
                raise ApkgError(f"mapping {nt.name}.blocks.{name}: must be one of {', '.join(sorted(BLOCK_ROLES))}")
            if nt.is_cloze and roles.get(name) == "cloze" and role != "skip":
                continue
            roles[name] = role
        kind = cfg.get("kind", "cloze" if nt.is_cloze else "basic")
        if kind not in KINDS or (kind == "cloze") != nt.is_cloze:
            raise ApkgError(f"mapping {nt.name}.kind: {kind!r} is not valid for this note type")
        faces = {}
        for tmpl in nt.templates:
            front, back = template_faces(nt, tmpl)
            override = (cfg.get("templates") or {}).get(tmpl.name) or (cfg.get("templates") or {}).get(str(tmpl.ord)) or {}
            front = override.get("front", cfg.get("front", front))
            back = override.get("back", cfg.get("back", back))
            for name in list(front) + list(back):
                need_field(name, f"{tmpl.name}.front/back")
            faces[tmpl.ord] = (list(front), list(back))
        plans[nt.id] = TypePlan(nt, kind, cfg.get("lang"), cfg.get("source"), term, definition, context, roles, faces, field_indexes,
                                skip=bool(cfg.get("skip")), cloze_text=cloze_field(nt) if nt.is_cloze else None)
    return plans


# ---------------------------------------------------------------- conversion

def _iso_ms(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def history_and_state(card: dict, revlog: list[dict]) -> tuple[list[dict], dict | None]:
    """Graded revlog rows → history; FSRS replay after the last Forget → state (None = new card)."""
    history, events = [], []
    for row in revlog:
        if row["type"] == 4 and row["ease"] == 0 and row["ivl"] == 0:
            events = []  # Forget: the card went back to new
            continue
        if row["ease"] not in (1, 2, 3, 4) or row["type"] in (4, 5):
            continue
        at = _iso_ms(row["id"])
        history.append({"rating": row["ease"], "reviewed_at": at, "duration_ms": max(0, int(row["time"] or 0))})
        events.append({"event_id": f"{row['id']:016d}", "rating": row["ease"], "reviewed_at": at})
    if card["type"] == 0 or not events:
        return history, None
    state = fsrs.replay(events)
    state.pop("state_version", None)
    return history, state


class Converter:
    def __init__(self, col: Collection, plans: dict[int, TypePlan]):
        self.col = col
        self.plans = plans
        self.used_media: dict[str, str] = {}
        self.missing_media: set[str] = set()
        self.warnings: list[str] = []
        self.omitted_warnings = 0
        self.omitted_media_warnings = 0
        self.home: dict[str, int | None] = {}  # external_key -> Anki deck id the card lives in
        self.checked: dict[str, str | None] = {}  # zip member -> why unusable (None = ok); names can share a member
        self.budget = DecodeBudget(MAX_MEDIA_CHECK_BYTES)
        self.cloze_budget = ClozeExpansionBudget()
        self.member_work: dict[str, int] = {}  # Verified cost of decoding each usable member once.

    def warn(self, template: str, *values, media: bool = False) -> None:
        if len(self.warnings) >= 50:
            self.omitted_warnings += 1
            if media:
                self.omitted_media_warnings += 1
            return
        args = (short_text(v) if isinstance(v, str) else v for v in values)
        self.warnings.append(short_text(template.format(*args)))

    def _check_member(self, member: str) -> str | None:
        before = self.budget.left
        try:
            empty = not _read_member(self.col.zip, member, MAX_MEDIA_BYTES, "media file", self.budget)
        except (ApkgError, KeyError) as error:
            return str(error)[:256]
        if empty:
            return "media file is empty"
        self.member_work[member] = before - self.budget.left
        return None

    def _media_block(self, kind: str, name: str, autoplay: bool | None = None) -> dict | None:
        if name in self.missing_media or "/" in name or "\\" in name or name.startswith(".") or name not in self.col.media:
            self.missing_media.add(name)
            return None
        if name not in self.used_media:
            member = self.col.media[name]
            try:
                mime_for(name)
                if member not in self.checked:
                    self.checked[member] = self._check_member(member)
                if self.checked[member]:
                    raise ApkgError(self.checked[member])
            except (ManifestError, ApkgError) as error:
                self.missing_media.add(name)
                self.warn("dropped media {}: {}", name, str(error), media=True)
                return None
        self.used_media[name] = self.col.media[name]
        block: dict[str, Any] = {"type": kind, "filename": "media/" + name}
        if autoplay is not None and kind in ("audio", "video"):
            block["autoplay"] = autoplay
        return block

    def _media_blocks(self, value: str, autoplay: bool | None = None) -> Iterator[dict]:
        for kind, filename in _iter_media(value):
            block = self._media_block(kind, filename, autoplay)
            if block:
                yield block

    def _field_blocks(self, plan: TypePlan, note: dict, names: list[str], *, repeat: AbstractSet[str] = frozenset(),
                      work: ClozeExpansionBudget | None = None) -> Iterator[dict]:
        for name in names:
            role = plan.roles.get(name, "text")
            if role in ("skip", "cloze"):
                continue
            index = plan.field_indexes[name]
            value = note["fields"][index] if index < len(note["fields"]) else ""
            if work is not None:
                work.charge({"value": value, "lang": plan.lang})
            text = strip_html(value)
            if text:
                yield {"type": role, "text": text, **({"lang": plan.lang} if plan.lang else {})}
            yield from self._media_blocks(value, False if name in repeat else None)

    def field_blocks(self, plan: TypePlan, note: dict, names: list[str], *, repeat: AbstractSet[str] = frozenset()) -> list[dict]:
        return list(self._field_blocks(plan, note, names, repeat=repeat))

    def field_text(self, plan: TypePlan, note: dict, name: str | None) -> str:
        if not name:
            return ""
        i = plan.field_indexes[name]
        value = note["fields"][i] if i < len(note["fields"]) else ""
        text = strip_html(value)
        if not text:
            media = extract_media(value)
            text = media[0][1] if media else ""
        return text

    def source(self, plan: TypePlan, card: dict | None) -> str:
        if plan.source:
            return plan.source
        deck = self.col.decks.get(card["home"]) if card else None
        return f"Anki: {deck}" if deck else "Anki import"

    def convert(self) -> list[tuple[dict, dict | None]]:
        """[(manifest card, anki card)]"""
        out = []
        cards_by_note: dict[int, list[dict]] = {}
        for card in self.col.cards:
            cards_by_note.setdefault(card["nid"], []).append(card)
        for nid, note in sorted(self.col.notes.items()):
            plan = self.plans.get(note["mid"])
            if plan is None or plan.skip:
                continue
            plan.notes += 1
            anki_cards = cards_by_note.get(nid, [])
            made = self._cloze(plan, note, anki_cards) if plan.nt.is_cloze else self._basic(plan, note, anki_cards)
            for card, anki in made:
                # A cloze number without its own Anki card stays with the note's other cards.
                owner = anki or (anki_cards[0] if anki_cards else None)
                self.home[card["external_key"]] = owner["home"] if owner else None
            plan.cards += len(made)
            out += made
        return out

    def _finish(self, base: dict, anki_card: dict | None) -> dict:
        if anki_card is not None:
            history, state = history_and_state(anki_card, self.col.revlog.get(anki_card["id"], []))
            if history:
                base["history"] = history
            if state:
                base["state"] = state
            elif anki_card["type"] != 0:
                self.warn("{}: Anki says reviewed but no graded revlog; imported as new", base["external_key"])
            if anki_card["queue"] == -1:
                base["suspended"] = True
        return base

    def _basic(self, plan: TypePlan, note: dict, anki_cards: list[dict]) -> list:
        out = []
        for card in anki_cards:
            media_count = len(self.used_media)
            front_names, back_names = plan.faces.get(card["ord"], (plan.nt.fields[:1], plan.nt.fields[1:]))
            front = self.field_blocks(plan, note, front_names)
            back = drop_front_repeats(self.field_blocks(plan, note, back_names, repeat=set(front_names)), front) if front else []
            key = f"anki:{note['id']}:{card['ord']}"
            if not front or not back:
                while len(self.used_media) > media_count:
                    self.used_media.popitem()
                self.warn("{}: {} is empty after conversion; skipped", key, "front" if not front else "back")
                continue
            term = self.field_text(plan, note, plan.term) or "(empty)"
            base = {"external_key": key, "term": term,
                    "definition": self.field_text(plan, note, plan.definition) or term,
                    "context": self.field_text(plan, note, plan.context) or term,
                    "source": self.source(plan, card), "front": front, "back": back}
            if plan.kind != "basic":
                base["kind"] = plan.kind
            if plan.lang:
                base["lang"] = plan.lang
            out.append((self._finish(base, card), card))
        return out

    def _cloze(self, plan: TypePlan, note: dict, anki_cards: list[dict]) -> list:
        name = plan.cloze_text
        value = note["fields"][plan.field_indexes[cast(str, name)]]
        # Bound intermediate work even for fields that normalize to empty or are removed from the back.
        face_work = ClozeExpansionBudget()
        face_work.charge({"value": value})
        text = strip_html(value)
        # The API requires single-line deletions. Leave line breaks outside them intact.
        text = re.sub(r"\{\{c\d+::[^{}]*\}\}", lambda match: " ".join(match[0].splitlines()), text)
        if cloze_text_too_long(text):
            self.warn("anki:{}: cloze text is longer than {} characters; skipped", note["id"], MAX_TEXT_CHARS)
            return []
        indexes = cloze_indexes(text)
        if any(not 1 <= n <= MAX_CLOZE_INDEX for n in indexes):
            self.warn("anki:{}: cloze numbers outside 1–{} skipped", note["id"], MAX_CLOZE_INDEX)
            indexes = [n for n in indexes if 1 <= n <= MAX_CLOZE_INDEX]
        elif not indexes:
            self.warn("anki:{}: cloze note has no {{{{cN::}}}} in {!r}; skipped", note["id"], name)
        if not indexes:
            return []
        by_ord = {c["ord"]: c for c in anki_cards}
        for c in anki_cards:
            if c["ord"] + 1 not in indexes:
                self.warn("anki:{}:c{}: Anki card has no matching cloze in the text; skipped", note["id"], c["ord"] + 1)
        front_names, back_names = plan.faces[plan.nt.templates[0].ord]
        front_fields = self._field_blocks(plan, note, front_names, work=face_work)
        front_extra = _cloze_extras(chain(self._media_blocks(value), front_fields))
        back_fields = self._field_blocks(plan, note, back_names, repeat=set(front_names), work=face_work)
        back_extra = _cloze_extras(back_fields, front_extra)
        definition = ""
        if plan.definition != name and plan.definition in plan.field_indexes:
            definition = strip_html(note["fields"][plan.field_indexes[plan.definition]])
        context = cloze_plain(text)
        out = []
        for n in indexes:
            card = by_ord.get(n - 1)
            cloze = {"type": "cloze", "text": text, "index": n, **({"lang": plan.lang} if plan.lang else {})}
            answers, hints = cloze_answers(text, n)
            base = {"external_key": f"anki:{note['id']}:c{n}", "kind": "cloze", "term": " / ".join(answers),
                    "definition": definition or " / ".join(hints) or " / ".join(answers),
                    "context": context, "source": self.source(plan, card or (anki_cards[0] if anki_cards else None)),
                    # The back repeats the cloze (the app shows it once, answered); the front's media is not repeated.
                    "front": [cloze, *front_extra], "back": [cloze, *back_extra]}
            if plan.lang:
                base["lang"] = plan.lang
            finished = self._finish(base, card)
            self.cloze_budget.charge(finished)
            out.append((finished, card))
        return out


def order_key(item: tuple[dict, dict | None]) -> tuple:
    card, anki = item
    is_new = "state" not in card
    due = anki["due"] if (anki and is_new and anki["type"] == 0) else 0
    return (is_new, due, anki["nid"] if anki else 0, anki["ord"] if anki else 0, card["external_key"])


def deck_path(name: str) -> list[str]:
    if name.count("::") >= MAX_APKG_DECK_DEPTH:
        raise ApkgError(f"Anki deck {name[:80]!r}... is nested deeper than {MAX_APKG_DECK_DEPTH} levels")
    return [part.strip() or "(unnamed)" for part in name.split("::")]


def anki_deck_id(path: list[str], by_path: dict[str, int]) -> str:
    """``anki-<Anki deck id>`` when Anki has a deck for this path, else ``anki-path-<SHA-256 of A::B, 12 hex>``."""
    full = "::".join(path)
    if full in by_path:
        return f"anki-{by_path[full]}"
    return "anki-path-" + hashlib.sha256(full.encode("utf-8")).hexdigest()[:12]


def deck_tree(col: Collection, used: set[int]) -> tuple[list[dict], dict[int, str]]:
    """Anki ``A::B::C`` → three Cuber Card decks. Returns (decks.json entries top-down, Anki deck id → leaf deck id).
    Only decks that hold cards and their ancestors are included."""
    by_path = {"::".join(deck_path(name)): did for did, name in col.decks.items()}
    nodes: dict[tuple[str, ...], dict] = {}
    leaf: dict[int, str] = {}
    for did in sorted(used):
        path = deck_path(col.decks.get(did) or f"Anki deck {did}")
        for depth in range(1, len(path) + 1):
            prefix = tuple(path[:depth])
            if prefix in nodes:
                continue
            if depth == len(path) and did not in col.decks:
                deck_id = f"anki-{did}"
            else:
                deck_id = anki_deck_id(list(prefix), by_path)
            parent = nodes[prefix[:-1]]["id"] if depth > 1 else None
            nodes[prefix] = {"id": deck_id, "name": prefix[-1], "parent": parent}
        leaf[did] = nodes[tuple(path)]["id"]
    ordered = sorted(nodes.items(), key=lambda item: tuple(p.casefold() for p in item[0]))
    return [node for _, node in ordered], leaf


def convert(path: str | Path, deck_id: str | None, out_dir: str | Path, mapping: dict | None = None,
            batch_id: str | None = None, write: bool = True) -> dict:
    """Write one manifest for ``deck_id`` or one per populated Anki deck with a shared ``decks.json``."""
    if write and deck_id and (Path(out_dir) / DECKS_FILE).exists():
        raise ApkgError(f"{out_dir}: contains {DECKS_FILE}; use a fresh --out directory with --deck")
    col = read_apkg(path)
    with col.zip:
        return _convert_collection(col, path, deck_id, out_dir, mapping, batch_id, write)


def _convert_collection(col: Collection, path: str | Path, deck_id: str | None, out_dir: str | Path,
                        mapping: dict | None, batch_id: str | None, write: bool) -> dict:
    plans = plan_types(col, mapping or {})
    conv = Converter(col, plans)
    items = sorted(conv.convert(), key=order_key)
    if not items:
        reason = next((f": {w}" for w in conv.warnings if w.endswith("skipped")), "")
        raise ApkgError(f"{path}: no cards to import{reason}")
    base_batch = batch_id or f"anki:{col.source_sha256[:16]}"
    if deck_id and batch_id is None:
        base_batch += ':' + deck_id
    decks = None
    if deck_id:
        groups = {deck_id: [card for card, _ in items]}
    else:
        homeless = [card["external_key"] for card, _ in items if conv.home.get(card["external_key"]) is None]
        if homeless:
            raise ApkgError(f"no Anki deck for {', '.join(homeless[:5])}; give --deck to put every card in one deck")
        decks, leaf = deck_tree(col, {cast(int, conv.home[card["external_key"]]) for card, _ in items})
        groups = {}
        for card, _ in items:
            groups.setdefault(leaf[cast(int, conv.home[card["external_key"]])], []).append(card)
        parents = {x["id"]: x["parent"] for x in decks}
        for d in decks:
            depth, parent = 1, d["parent"]
            while parent:
                depth += 1
                parent = parents[parent]
            if depth > MAX_DECK_DEPTH:
                conv.warn("deck {} ({}) is level {}; the server allows {}", d["id"], d["name"], depth, MAX_DECK_DEPTH)
    single = len(groups) == 1
    manifests = []
    for leaf_id, cards in groups.items():
        manifests.append({
            "deck_id": leaf_id,
            "file": "manifest.json" if single else f"manifest-{leaf_id}.json",
            "manifest": {"batch_id": base_batch if single else f"{base_batch}:{leaf_id}", "deck_id": leaf_id, "cards": cards},
        })
    report = {"manifests": manifests, "manifest": manifests[0]["manifest"] if single else None, "decks": decks,
              "plans": plans, "warnings": conv.warnings, "omitted_warnings": conv.omitted_warnings,
              "omitted_media_warnings": conv.omitted_media_warnings, "missing_media": sorted(conv.missing_media),
              "media": sorted(conv.used_media), "collection": col.collection_name}
    if write:
        out = Path(out_dir)
        root = out.resolve()
        for m in manifests:
            # Backstop: every manifest is a plain file name that lands directly inside --out.
            if Path(m["file"]).name != m["file"] or (out / m["file"]).resolve().parent != root:
                raise ApkgError(f"unsafe manifest file name {m['file']!r} for deck {m['deck_id']!r}")
        expected = {m["file"] for m in manifests}
        existing = {p.name for p in out.glob("manifest-*.json")}
        if (out / "manifest.json").exists():
            existing.add("manifest.json")
        stale = existing - expected
        if stale:
            raise ApkgError(f"{out_dir}: contains stale manifests {', '.join(sorted(stale))}; use a fresh --out directory")
        # Include intermediate ZIP and zstd work for every alias, before creating output.
        write_budget = DecodeBudget(MAX_MEDIA_CHECK_BYTES)
        if sum(conv.member_work[member] for member in conv.used_media.values()) > write_budget.left:
            raise ApkgError("writing media aliases exceeds the media decode budget")
        (out / "media").mkdir(parents=True, exist_ok=True)
        media_budget = MAX_TOTAL_MEDIA_BYTES
        for name, member in conv.used_media.items():
            limit = min(MAX_MEDIA_FILE_BYTES, media_budget)
            what = f"media file {name}" if limit == MAX_MEDIA_FILE_BYTES else f"media file {name} (total media budget left)"
            data = _read_member(col.zip, member, limit, what, write_budget)
            media_budget -= len(data)
            (out / "media" / name).write_bytes(data)
        for m in manifests:
            m["path"] = str(out / m["file"])
            Path(m["path"]).write_text(json.dumps(m["manifest"], ensure_ascii=False, indent=2) + "\n")
        if decks is not None:
            report["decks_path"] = str(out / DECKS_FILE)
            Path(report["decks_path"]).write_text(json.dumps(decks, ensure_ascii=False, indent=2) + "\n")
        report["path"] = manifests[0]["path"] if single else None
    return report
