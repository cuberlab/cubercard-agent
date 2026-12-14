"""Bounds on hostile .apkg input: zip methods, shared media decode work, cloze expansion, printed names."""
import zipfile
import zlib

import pytest
import zstandard

from cubercard import apkg, cli, manifest as mf
from cubercard.api import CliError
from tests import apkg_fixture as fx


def _rewrite(path, entries, method=zipfile.ZIP_DEFLATED, methods=None):
    with zipfile.ZipFile(path, "w") as archive:
        for member, body in entries.items():
            archive.writestr(member, body, compress_type=(methods or {}).get(member, method))


def _entries(path):
    with zipfile.ZipFile(path) as source:
        return {item.filename: source.read(item) for item in source.infolist()}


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
