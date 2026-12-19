"""Bounds on hostile .apkg input: zip methods, shared media decode work, cloze expansion, printed names."""
import sqlite3
import zipfile
import zlib

import pytest
import zstandard

from cubercard import apkg, cli, display, manifest as mf
from cubercard.api import CliError
from tests import apkg_fixture as fx


def _rewrite(path, entries, method=zipfile.ZIP_DEFLATED, methods=None):
    with zipfile.ZipFile(path, "w") as archive:
        for member, body in entries.items():
            archive.writestr(member, body, compress_type=(methods or {}).get(member, method))


def _entries(path):
    with zipfile.ZipFile(path) as source:
        return {item.filename: source.read(item) for item in source.infolist()}


def _fail_member_read(monkeypatch, member):
    read = zipfile.ZipExtFile.read

    def read_member(fh, size=-1):
        if fh.name == member:
            raise zlib.error("invalid deflate data")
        return read(fh, size)

    monkeypatch.setattr(zipfile.ZipExtFile, "read", read_member)


def _aliased(tmp_path, monkeypatch, count):
    """A schema-18 .apkg whose media index gives ``count`` names to the one zip member ``0``."""
    names = [f"a{i}.mp3" for i in range(count)]
    monkeypatch.setattr(fx, "BASIC_FRONT", "bonjour" + "".join(f"[sound:{n}]" for n in names))
    path = fx.build(tmp_path, "new")
    entries = _entries(path)
    index = b"".join(fx.pb_bytes(1, fx.pb_bytes(1, n) + fx.pb_varint(255, 0)) for n in names)
    entries["media"] = zstandard.ZstdCompressor().compress(index)
    _rewrite(path, entries)
    return path, names


def test_bzip2_member_is_refused_before_decoding(tmp_path):
    path = fx.build(tmp_path)
    entries = _entries(path)
    _rewrite(path, entries, methods={"0": zipfile.ZIP_BZIP2})
    report = apkg.convert(path, "french", tmp_path / "out", write=False)
    assert report["missing_media"] == ["bonjour.mp3"]
    assert any("compression method 12" in w for w in report["warnings"])
    _rewrite(path, entries, methods={"collection.anki2": zipfile.ZIP_LZMA})
    with pytest.raises(apkg.ApkgError, match="compression method 14"):
        apkg.convert(path, "french", tmp_path / "out", write=False)


def test_names_sharing_a_member_decode_it_once(tmp_path, monkeypatch):
    path, names = _aliased(tmp_path, monkeypatch, 30)
    reads = []
    real = apkg._read_member
    monkeypatch.setattr(apkg, "_read_member", lambda zf, member, *a, **k: reads.append(member) or real(zf, member, *a, **k))
    report = apkg.convert(path, "french", tmp_path / "out", write=False)
    assert report["media"] == sorted(names)
    assert reads.count("0") == 1


@pytest.mark.parametrize("bad_crc", [False, True])
def test_media_check_stops_at_the_shared_decode_budget(tmp_path, monkeypatch, bad_crc):
    path = fx.build(tmp_path)
    if bad_crc:
        # The legacy fixture stores the audio verbatim. A changed byte makes its final CRC check fail.
        path.write_bytes(path.read_bytes().replace(fx.AUDIO, b"?" + fx.AUDIO[1:], 1))
    total = len(fx.AUDIO) + len(fx.IMAGE)
    monkeypatch.setattr(apkg, "MAX_MEDIA_CHECK_BYTES", total)
    report = apkg.convert(path, "french", tmp_path / "out", write=False)
    assert report["missing_media"] == (["bonjour.mp3"] if bad_crc else [])
    assert "map.png" in report["media"]
    monkeypatch.setattr(apkg, "MAX_MEDIA_CHECK_BYTES", total - 1)
    for write in (False, True):
        with pytest.raises(CliError, match="decodes to more than"):
            apkg.convert(path, "french", tmp_path / "out", write=write)
    assert not (tmp_path / "out").exists()


def test_deflate_error_drops_only_the_bad_media(tmp_path, monkeypatch):
    path = fx.build(tmp_path)
    _fail_member_read(monkeypatch, "0")
    out = tmp_path / "out"
    report = apkg.convert(path, "french", out)
    assert report["missing_media"] == ["bonjour.mp3"]
    assert any("dropped media bonjour.mp3: cannot decode media file: invalid deflate data" in w for w in report["warnings"])
    assert (out / "manifest.json").is_file()
    assert (out / "media" / "map.png").read_bytes() == fx.IMAGE
    assert not (out / "media" / "bonjour.mp3").exists()
    assert len(mf.prepare(report["manifest"], out).cards) == 3


@pytest.mark.parametrize(("member", "label"), [("collection.anki2", "collection.anki2"), ("media", "media index")])
def test_deflate_error_in_required_member_fails_before_writing(tmp_path, monkeypatch, capsys, member, label):
    path = fx.build(tmp_path)
    _fail_member_read(monkeypatch, member)
    out = tmp_path / "out"
    assert cli.main(["apkg-to-manifest", str(path), "--deck", "french", "--out", str(out)]) == 2
    assert f"{label}: invalid deflate data" in capsys.readouterr().err
    assert not out.exists()


def test_empty_basic_front_does_not_spend_back_media_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(fx, "BASIC_FRONT", "[sound:missing.mp3]")
    monkeypatch.setattr(fx, "BASIC_BACK", "[sound:bonjour.mp3]")
    monkeypatch.setattr(apkg, "MAX_MEDIA_CHECK_BYTES", len(fx.IMAGE))
    out = tmp_path / "out"
    report = apkg.convert(fx.build(tmp_path), "french", out)
    assert any("front is empty after conversion; skipped" in w for w in report["warnings"])
    assert report["missing_media"] == ["missing.mp3"]
    assert report["media"] == ["map.png"]
    assert (out / "media" / "map.png").read_bytes() == fx.IMAGE


def test_empty_basic_back_does_not_write_unused_front_media(tmp_path, monkeypatch):
    monkeypatch.setattr(fx, "BASIC_TMPL", ("Card 1", "{{Front}}", "{{Back}}"))
    monkeypatch.setattr(fx, "BASIC_FRONT", fx.BASIC_FRONT + '<img src="map.png">')
    monkeypatch.setattr(fx, "BASIC_BACK", "")
    monkeypatch.setattr(apkg, "MAX_MEDIA_CHECK_BYTES", len(fx.AUDIO) + len(fx.IMAGE))
    out = tmp_path / "out"
    report = apkg.convert(fx.build(tmp_path), "french", out)
    assert any("back is empty after conversion; skipped" in w for w in report["warnings"])
    assert report["media"] == ["map.png"]
    assert (out / "media" / "map.png").read_bytes() == fx.IMAGE
    assert not (out / "media" / "bonjour.mp3").exists()


def test_member_is_not_inflated_past_its_declared_size(tmp_path, monkeypatch):
    path = fx.build(tmp_path)
    entries = _entries(path)
    entries["0"] = bytes(8 << 20)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for member, body in entries.items():
            archive.writestr(member, body)
        # The central directory is written on close from these fields: the 8 MiB member now declares 1 byte.
        declared = archive.getinfo("0")
        declared.file_size, declared.CRC = 1, zlib.crc32(b"\0")
    inflated = []
    real = zlib.decompressobj

    class Counting:
        def __init__(self, *args):
            self.inner = real(*args)

        def decompress(self, *args):
            data = self.inner.decompress(*args)
            inflated.append(len(data))
            return data

        def __getattr__(self, name):
            return getattr(self.inner, name)

    monkeypatch.setattr(zlib, "decompressobj", Counting)
    out = tmp_path / "out"
    report = apkg.convert(path, "french", out)
    assert report["media"] == ["bonjour.mp3", "map.png"]
    assert (out / "media" / "bonjour.mp3").read_bytes() == b"\0"
    # The check and the write each read the member once; neither may inflate the 8 MiB behind the 1 byte it declares.
    assert sum(inflated) < (1 << 20)


def test_skipped_cloze_does_not_spend_media_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(fx, "CLOZE_TEXT", "{{c100::France}}")
    monkeypatch.setattr(apkg, "MAX_MEDIA_CHECK_BYTES", len(fx.AUDIO))
    out = tmp_path / "out"
    report = apkg.convert(fx.build(tmp_path), "french", out)
    assert any("outside 1–99" in w for w in report["warnings"])
    assert report["media"] == ["bonjour.mp3"]
    assert not (out / "media" / "map.png").exists()
    assert [c["external_key"] for c in mf.prepare(report["manifest"], out).cards] == [f"anki:{fx.BASIC_NID}:0"]


@pytest.mark.parametrize("deck", [None, "french"])
def test_no_importable_cards_preserves_existing_manifest(tmp_path, monkeypatch, deck):
    monkeypatch.setattr(fx, "CLOZE_TEXT", "{{c1::France}}" + "x" * 10_000)
    path = fx.build(tmp_path)
    out = tmp_path / "out"
    apkg.convert(path, "french", out)
    original = (out / "manifest.json").read_bytes()
    mapping = {"note_types": {"Basic": {"skip": True}}}
    with pytest.raises(apkg.ApkgError, match="no cards to import.*longer than 10000"):
        apkg.convert(path, deck, out, mapping)
    assert (out / "manifest.json").read_bytes() == original


def test_apkg_cloze_limits_apply_before_expansion(tmp_path, monkeypatch):
    monkeypatch.setattr(fx, "CLOZE_TEXT", "{{c1::a}} {{c100::b}} {{c" + "9" * 5000 + "::c}}")
    (tmp_path / "x").mkdir()
    report = apkg.convert(fx.build(tmp_path / "x"), "french", tmp_path / "out")
    keys = [c["external_key"] for c in report["manifest"]["cards"] if c.get("kind") == "cloze"]
    assert keys == [f"anki:{fx.CLOZE_NID}:c1"]
    assert any("outside 1–99" in w for w in report["warnings"])
    mf.prepare(report["manifest"], tmp_path / "out")

    monkeypatch.setattr(fx, "CLOZE_TEXT", " ".join(f"{{{{c{i % 99 + 1}::word}}}}" for i in range(2000)))
    (tmp_path / "y").mkdir()
    report = apkg.convert(fx.build(tmp_path / "y"), "french", tmp_path / "out2", write=False)
    assert not any(c.get("kind") == "cloze" for m in report["manifests"] for c in m["manifest"]["cards"])
    assert any("longer than 10000" in w for w in report["warnings"])


def test_archive_names_cannot_forge_output_lines(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fx, "BASIC_FRONT", "bonjour[sound:x.mp3\nnext: run-this \x1b[2J.mp3]")
    path = fx.build(tmp_path)
    assert cli.main(["apkg-to-manifest", str(path), "--deck", "french", "--out", str(tmp_path / "out"), "--preview"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert not any(line.startswith("next: run-this") for line in out.splitlines())
    assert "x.mp3\\u000anext: run-this \\u001b[2J.mp3" in out


def test_sqlite_errors_use_cli_diagnostic(tmp_path, monkeypatch, capsys):
    path = fx.build(tmp_path)

    def fail_query(conn):
        raise sqlite3.OperationalError("field\nname")

    monkeypatch.setattr(apkg, "_legacy_models", fail_query)
    assert cli.main(["apkg-to-manifest", str(path), "--out", str(tmp_path / "out"), "--preview"]) == 2
    assert r"field\u000aname" in capsys.readouterr().err


@pytest.mark.parametrize("fmt", ["legacy", "new"])
@pytest.mark.parametrize("limit", ["MAX_QUERY_ROWS", "MAX_QUERY_BYTES", "MAX_QUERY_STEPS"])
def test_collection_query_budget_stops_normal_fixture_at_low_limit(tmp_path, monkeypatch, fmt, limit):
    path = fx.build(tmp_path, fmt)
    monkeypatch.setattr(apkg, limit, 1)
    out = tmp_path / "out"
    with pytest.raises(apkg.ApkgError, match="limit|interrupted"):
        apkg.convert(path, "french", out)
    assert not out.exists()


@pytest.mark.parametrize("limit,maximum", [("MAX_QUERY_ROWS", 1), ("MAX_QUERY_BYTES", 700)])
def test_query_results_share_budget_across_statements(monkeypatch, limit, maximum):
    monkeypatch.setattr(apkg, limit, maximum)
    conn = sqlite3.connect(":memory:")
    try:
        apkg._limit_collection_queries(conn)
        assert conn.execute("SELECT ?", (b"a" * 400,)).fetchone()[0] == b"a" * 400
        with pytest.raises(apkg.ApkgError, match="result exceeds"):
            conn.execute("SELECT ?", (b"b" * 400,)).fetchone()
    finally:
        conn.close()


@pytest.mark.parametrize("change, error", [
    ("ALTER TABLE notes RENAME TO stored_notes; CREATE VIEW notes AS SELECT * FROM stored_notes", "ordinary table"),
    ("ALTER TABLE notes ADD COLUMN derived INT GENERATED ALWAYS AS (id + 1)", "generated or hidden columns"),
])
def test_collection_reads_only_ordinary_tables(tmp_path, change, error):
    path = fx.build(tmp_path)
    entries = _entries(path)
    with sqlite3.connect(":memory:") as conn:
        conn.deserialize(entries["collection.anki2"])
        conn.executescript(change)
        entries["collection.anki2"] = conn.serialize()
    _rewrite(path, entries)
    with pytest.raises(apkg.ApkgError, match=error):
        apkg.convert(path, "french", tmp_path / "out", write=False)


def test_preview_bounds_text_before_escaping(monkeypatch):
    monkeypatch.setattr(display, "MAX_DISPLAY_CHARS", 4)
    assert cli.printable("\n" * 5) == r"\u000a" * 4 + "…"
    assert cli.printable("abcd") == "abcd"


def test_preview_clips_archive_labels_before_formatting(tmp_path, monkeypatch):
    report = apkg.convert(fx.build(tmp_path), "french", tmp_path / "out", write=False)
    plan = report["plans"][fx.BASIC_MID]
    plan.nt.name = "A" * 24
    monkeypatch.setattr(display, "MAX_DISPLAY_CHARS", 12)
    assert any("note type: " + "A" * 12 + "…" in line for line in apkg.iter_preview_lines(report))
    assert plan.nt.name == "A" * 24


def test_schema18_rejects_noninteger_template_ordinal(tmp_path):
    path = tmp_path / "collection.db"
    fx.schema18_db(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute("UPDATE templates SET ord = ?", (b"invalid",))
        with pytest.raises(apkg.ApkgError, match="^template ordinal must be an integer$"):
            apkg._schema18_models(conn)
    finally:
        conn.close()


def test_failed_aliases_keep_only_their_own_labels(tmp_path, monkeypatch):
    path, names = _aliased(tmp_path, monkeypatch, 3)
    _fail_member_read(monkeypatch, "0")
    report = apkg.convert(path, "french", tmp_path / "out", write=False)
    for name in names:
        warning, = (w for w in report["warnings"] if w.startswith(f"dropped media {name}:"))
        assert all(other not in warning for other in names if other != name)


def test_preview_counts_warnings_beyond_retention_limit(tmp_path, monkeypatch):
    path, _ = _aliased(tmp_path, monkeypatch, 52)
    _fail_member_read(monkeypatch, "0")
    report = apkg.convert(path, "french", tmp_path / "out", write=False)
    assert len(report["warnings"]) == 50
    assert report["omitted_warnings"] == 2
    assert apkg.preview_lines(report)[-1] == "… 2 more warnings"


def test_non_media_warnings_share_limit_and_clip_archive_labels(tmp_path, monkeypatch):
    monkeypatch.setattr(fx, "CLOZE_TEXT", "no deletions")
    col = apkg.read_apkg(fx.build(tmp_path))
    with col.zip:
        label = "archive field"
        col.note_types[fx.CLOZE_MID].fields[0] = label
        for nid in range(51):
            col.notes[nid] = dict(col.notes[fx.CLOZE_NID], id=nid)
        monkeypatch.setattr(display, "MAX_DISPLAY_CHARS", 8)
        conv = apkg.Converter(col, apkg.plan_types(col, {}))
        conv.convert()
        assert len(conv.warnings) == 50
        assert conv.omitted_warnings == 2
        assert all(label not in warning for warning in conv.warnings)


def test_cloze_stops_building_face_at_first_excess_block(tmp_path, monkeypatch):
    col = apkg.read_apkg(fx.build(tmp_path))
    with col.zip:
        plan = apkg.plan_types(col, {})[fx.CLOZE_MID]
        conv = apkg.Converter(col, {fx.CLOZE_MID: plan})
        monkeypatch.setattr(apkg, "MAX_BLOCKS", 2)
        seen = []

        def media(kind, filename, autoplay=None):
            seen.append(filename)
            return {"type": kind, "filename": filename}

        monkeypatch.setattr(conv, "_media_block", media)
        note = dict(col.notes[fx.CLOZE_NID], fields=["{{c1::term}}", "[sound:a.mp3][sound:b.mp3][sound:c.mp3]"])
        with pytest.raises(apkg.ApkgError, match="more than 2 blocks"):
            conv._cloze(plan, note, [])
        assert seen == ["a.mp3", "b.mp3"]


def test_cloze_rejects_ambiguous_field_names(tmp_path):
    col = apkg.read_apkg(fx.build(tmp_path))
    with col.zip:
        col.note_types[fx.CLOZE_MID].fields.append("Back Extra")
        with pytest.raises(apkg.ApkgError, match="duplicate field names"):
            apkg.plan_types(col, {})


def test_cloze_exact_face_limit_accounts_for_front_repeats(tmp_path, monkeypatch):
    monkeypatch.setattr(apkg, "MAX_BLOCKS", 2)
    monkeypatch.setattr(fx, "CLOZE_EXTRA", "plain text")
    monkeypatch.setattr(fx, "CLOZE_TEXT", "{{c1::term}}")
    mapping = {"note_types": {"Cloze": {"front": ["Text", "Back Extra"], "back": ["Back Extra"]}}}
    report = apkg.convert(fx.build(tmp_path), "french", tmp_path, mapping, write=False)
    cloze, = [card for card in report["manifest"]["cards"] if card.get("kind") == "cloze"]
    assert len(cloze["front"]) == 2
    assert len(cloze["back"]) == 1


def test_write_preflights_work_for_every_alias(tmp_path, monkeypatch):
    path, names = _aliased(tmp_path, monkeypatch, 3)
    col = apkg.read_apkg(path)
    try:
        conv = apkg.Converter(col, apkg.plan_types(col, {}))
        conv.convert()
        preflight_cost = apkg.MAX_MEDIA_CHECK_BYTES - conv.budget.left
        write_cost = sum(conv.member_work[member] for member in conv.used_media.values())
    finally:
        col.zip.close()
    assert write_cost > preflight_cost
    out = tmp_path / "out"
    monkeypatch.setattr(apkg, "MAX_MEDIA_CHECK_BYTES", write_cost - 1)
    with pytest.raises(apkg.ApkgError, match="writing media aliases"):
        apkg.convert(path, "french", out)
    assert not out.exists()
    monkeypatch.setattr(apkg, "MAX_MEDIA_CHECK_BYTES", write_cost)
    apkg.convert(path, "french", out)
    assert all((out / "media" / name).read_bytes() == fx.AUDIO for name in names)


def test_small_deflated_member_debits_decoder_granularity(tmp_path):
    path = tmp_path / "media.zip"
    _rewrite(path, {"0": b"x"})
    budget = apkg.DecodeBudget(zipfile.ZipExtFile.MIN_READ_SIZE + (1 << zlib.MAX_WBITS))
    with zipfile.ZipFile(path) as zf:
        assert apkg._read_member(zf, "0", 10, "media", budget) == b"x"
    assert budget.left == 0


def test_failed_zstd_read_debits_requested_work(monkeypatch):
    requests = []

    class Reader:
        def stream_reader(self, data):
            return self

        def read(self, size):
            requests.append(size)
            raise zstandard.ZstdError("simulated decoder failure")

    monkeypatch.setattr(zstandard, "ZstdDecompressor", Reader)
    budget = apkg.DecodeBudget(zstandard.BLOCKSIZE_MAX + 11)
    with pytest.raises(zstandard.ZstdError):
        apkg._maybe_zstd(apkg.ZSTD_MAGIC, 5, "media", budget)
    assert requests == [6]
    assert budget.left == 5
    with pytest.raises(CliError, match="decodes to more than"):
        apkg._maybe_zstd(apkg.ZSTD_MAGIC, 5, "media", budget)


def test_oversized_zstd_read_debits_buffered_output():
    compressed = zstandard.ZstdCompressor().compress(b"sample")
    budget = apkg.DecodeBudget(zstandard.BLOCKSIZE_MAX + 4)
    with pytest.raises(apkg.ApkgError, match="larger than 3 bytes"):
        apkg._maybe_zstd(compressed, 3, "media", budget)
    assert budget.left == 0


def test_apkg_cloze_budget_includes_auxiliary_fields(tmp_path, monkeypatch):
    monkeypatch.setattr(mf, "MAX_CLOZE_EXPANSION_BYTES", 12_000)
    monkeypatch.setattr(fx, "CLOZE_EXTRA", "definition " * 100)
    path = fx.build(tmp_path)
    out = tmp_path / "out"
    for write in (False, True):
        with pytest.raises(CliError, match="cloze cards exceed"):
            apkg.convert(path, "french", out, write=write)
    assert not out.exists()


@pytest.mark.parametrize("write", [False, True])
def test_cloze_charges_off_face_definition_before_normalizing(tmp_path, monkeypatch, write):
    definition = "definition " * 200
    monkeypatch.setattr(mf, "MAX_CLOZE_EXPANSION_BYTES", 12_000)
    monkeypatch.setattr(fx, "CLOZE_EXTRA", definition)
    mapping = {"note_types": {"Cloze": {"front": ["Text"], "back": ["Text"]}}}
    strip_html = apkg.strip_html

    def checked_strip_html(value):
        assert value != definition, "over-budget definition reached normalization"
        return strip_html(value)

    monkeypatch.setattr(apkg, "strip_html", checked_strip_html)
    out = tmp_path / "out"
    with pytest.raises(CliError, match="cloze cards exceed"):
        apkg.convert(fx.build(tmp_path), "french", out, mapping, write=write)
    assert not out.exists()
