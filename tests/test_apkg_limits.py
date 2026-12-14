"""Bounds on hostile .apkg input: zip methods, shared media decode work, cloze expansion, printed names."""
import zipfile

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


def test_media_check_stops_at_the_shared_decode_budget(tmp_path, monkeypatch):
    path = fx.build(tmp_path)
    monkeypatch.setattr(apkg, "MAX_MEDIA_CHECK_BYTES", len(fx.AUDIO) - 1)
    with pytest.raises(CliError, match="decodes to more than"):
        apkg.convert(path, "french", tmp_path / "out", write=False)
    monkeypatch.setattr(apkg, "MAX_MEDIA_CHECK_BYTES", len(fx.AUDIO) + len(fx.IMAGE))
    assert apkg.convert(path, "french", tmp_path / "out", write=False)["missing_media"] == []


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


def _note(text):
    block = {"type": "cloze", "text": text}
    return {"external_key": "n1", "kind": "cloze", "front": [block], "back": [dict(block)]}


def test_manifest_cloze_note_limits_apply_before_expansion():
    with pytest.raises(mf.ManifestError, match="cloze numbers must be 1–99"):
        mf.expand_cloze_notes([_note("{{c1::a}} {{c" + "9" * 5000 + "::b}}")])
    with pytest.raises(mf.ManifestError, match="longer than 10000"):
        mf.expand_cloze_notes([_note("{{c1::a}}" + "x" * 10_000)])
    assert len(mf.expand_cloze_notes([_note("{{c1::a}} {{c99::b}}")])) == 2


def test_archive_names_cannot_forge_output_lines(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fx, "BASIC_FRONT", "bonjour[sound:x.mp3\nnext: run-this \x1b[2J.mp3]")
    path = fx.build(tmp_path)
    assert cli.main(["apkg-to-manifest", str(path), "--deck", "french", "--out", str(tmp_path / "out"), "--preview"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert not any(line.startswith("next: run-this") for line in out.splitlines())
    assert "x.mp3\\u000anext: run-this \\u001b[2J.mp3" in out
