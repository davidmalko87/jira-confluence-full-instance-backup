"""Offline tests for backup.manifest — export validity + sha256 integrity.

Phase 3 hardening: verify_export must REJECT downloads that are not a real
export — HTML error/login pages (Atlassian serves HTML to non-browser UAs),
truncated/garbage files, corrupt ZIPs, and empty ZIPs — while ACCEPTING genuine
exports (and only WARNING on a valid ZIP that lacks a product's expected
entries). Also round-trips the manifest sha256 + validate().
"""
import hashlib
import io
import os
import time
import zipfile
from pathlib import Path

import pytest

from backup import archive, manifest


def _zip_bytes(entries, compression=zipfile.ZIP_DEFLATED):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


# ---- verify_export REJECTS things that are NOT a real export ----

def test_verify_rejects_html_login_page(tmp_path):
    p = tmp_path / "jira-backup.zip"
    p.write_bytes(b"<!DOCTYPE html><html><body>Log in to continue</body></html>")
    ok, msg = manifest.verify_export(p, "jira")
    assert ok is False
    assert "not a ZIP" in msg


def test_verify_rejects_empty_file(tmp_path):
    p = tmp_path / "jira-backup.zip"
    p.write_bytes(b"")
    ok, msg = manifest.verify_export(p, "jira")
    assert ok is False
    assert "not a ZIP" in msg


def test_verify_rejects_truncated_zip(tmp_path):
    # A real zip with its tail (central directory / EOCD) cut off -> not a zip.
    good = _zip_bytes({"entities.xml": b"<x/>", "activeobjects.xml": b"<y/>"})
    p = tmp_path / "jira-backup.zip"
    p.write_bytes(good[: len(good) // 2])
    ok, msg = manifest.verify_export(p, "jira")
    assert ok is False
    assert "not a ZIP" in msg


def test_verify_rejects_corrupt_entry(tmp_path):
    # Structurally valid zip (is_zipfile True) but an entry's data is corrupted,
    # so testzip() flags it -> the "corrupt entry" branch (a partial download
    # that still has an intact central directory).
    raw = bytearray(_zip_bytes({"data.bin": b"A" * 400}, compression=zipfile.ZIP_STORED))
    raw[80] ^= 0xFF                       # flip a byte well inside the stored data
    p = tmp_path / "jira-backup.zip"
    p.write_bytes(bytes(raw))
    ok, msg = manifest.verify_export(p, "jira")
    assert ok is False
    assert "corrupt" in msg.lower()


def test_verify_rejects_empty_zip(tmp_path):
    p = tmp_path / "jira-backup.zip"
    p.write_bytes(_zip_bytes({}))
    ok, msg = manifest.verify_export(p, "jira")
    assert ok is False
    assert "empty" in msg.lower()


# ---- verify_export ACCEPTS genuine exports ----

def test_verify_accepts_jira_with_markers(tmp_path):
    p = tmp_path / "jira-backup.zip"
    p.write_bytes(_zip_bytes({"entities.xml": b"<x/>", "activeobjects.xml": b"<y/>"}))
    ok, msg = manifest.verify_export(p, "jira")
    assert ok is True
    assert "valid jira export" in msg
    assert not msg.startswith("WARNING")


def test_verify_warns_jira_without_markers(tmp_path):
    p = tmp_path / "jira-backup.zip"
    p.write_bytes(_zip_bytes({"readme.txt": b"hi", "data.csv": b"1,2,3"}))
    ok, msg = manifest.verify_export(p, "jira")
    assert ok is True                     # a valid ZIP is not rejected...
    assert msg.startswith("WARNING")      # ...but the missing markers are surfaced


def test_verify_accepts_confluence_multifile_zip(tmp_path):
    # Confluence Cloud Site_Backup.zip is a multi-file ZIP with no required entry.
    p = tmp_path / "confluence-backup.zip"
    p.write_bytes(_zip_bytes({f"f{i}.xml": b"<x/>" for i in range(5)}))
    ok, msg = manifest.verify_export(p, "confluence")
    assert ok is True
    assert "valid confluence export" in msg


# ---- sha256 + validate round-trip ----

def test_sha256_file_matches_hashlib(tmp_path):
    p = tmp_path / "blob"
    data = b"some bytes" * 1000
    p.write_bytes(data)
    assert manifest.sha256_file(p) == hashlib.sha256(data).hexdigest()


def test_validate_passes_for_intact_archive(tmp_path):
    src = tmp_path / "jira-2026-05-26.zip"
    src.write_bytes(_zip_bytes({"entities.xml": b"<x/>"}))
    archive = tmp_path / "jira-2026-05-26.7z"
    archive.write_bytes(b"fake-7z-payload")
    man = manifest.build_files([src], archive, site="https://acme.atlassian.net")
    manifest.write(man, tmp_path, name="jira-2026-05-26" + manifest.MANIFEST_SUFFIX)
    ok, issues = manifest.validate(tmp_path)
    assert ok is True, issues
    assert issues == []
    assert "jira" in man["products"]


def test_validate_detects_corrupted_archive(tmp_path):
    src = tmp_path / "jira-2026-05-26.zip"
    src.write_bytes(_zip_bytes({"entities.xml": b"<x/>"}))
    archive = tmp_path / "jira-2026-05-26.7z"
    archive.write_bytes(b"original-content")
    man = manifest.build_files([src], archive)
    manifest.write(man, tmp_path, name="jira-2026-05-26" + manifest.MANIFEST_SUFFIX)
    # Same length, different bytes -> size matches but sha256 does not.
    archive.write_bytes(b"0riginal-content")
    ok, issues = manifest.validate(tmp_path)
    assert ok is False
    assert any("sha256 mismatch" in i for i in issues)


def test_validate_no_manifest(tmp_path):
    ok, issues = manifest.validate(tmp_path)
    assert ok is False
    assert issues and "No manifest" in issues[0]


def test_verify_reports_damaged_compressed_data(tmp_path):
    # A flipped byte in deflated data can surface as zlib.error instead of BadZipFile;
    # that used to escape verify_export as a traceback.
    good = _zip_bytes({"entities.xml": b" ".join(str(i * i).encode() for i in range(3000))})
    p = tmp_path / "jira-backup.zip"
    for offset in range(60, 1200, 11):
        raw = bytearray(good)
        raw[offset] ^= 0xFF
        p.write_bytes(bytes(raw))
        ok, msg = manifest.verify_export(p, "jira")
        assert ok is False and "corrupt" in msg.lower()


def test_verify_does_not_load_the_file_to_show_its_start(tmp_path, monkeypatch):
    p = tmp_path / "jira-backup.zip"
    p.write_bytes(b"<html>" + b"x" * 5000)

    def refuse(self):
        raise AssertionError("read_bytes() loads a multi-GB file into memory")
    monkeypatch.setattr(Path, "read_bytes", refuse)
    ok, msg = manifest.verify_export(p, "jira")
    assert ok is False and "<html>" in msg and len(msg) < 400


# ---- cleanup ----

@pytest.fixture
def store(tmp_path, make_export):
    """./out and ./archive the way two weekly per-product runs leave them, plus a crashed one."""
    out, arc = tmp_path / "out", tmp_path / "archive"
    out.mkdir()
    for day in ("2026-12-18", "2026-12-25"):
        (out / f"jira-{day}.zip").write_bytes(make_export("jira", day.encode()))
        archive.run_archive(out, arc, level=0)
    (arc / "confluence-2026-12-24.7z").write_bytes(b"7z\xbc\xaf\x27\x1c" + b"\0" * 200)
    return out, arc


def _tree(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def test_cleanup_dry_run_removes_nothing_and_lists_the_same(tmp_path, store):
    out, arc = store
    old = arc / "jira-2026-12-18.7z"
    os.utime(old, (time.time() - 40 * 86400,) * 2)
    before = _tree(tmp_path)
    preview = manifest.cleanup(out, arc, 28, dry_run=True)
    assert _tree(tmp_path) == before
    assert str(old) in preview and str(arc / "confluence-2026-12-24.7z") in preview
    assert len(preview) == len(set(preview))
    assert manifest.cleanup(out, arc, 28) == preview
    assert not any(Path(p).exists() for p in preview)


def test_cleanup_keeps_a_finished_archive_without_manifest(tmp_path, store):
    # Up to 1.3.3 every combined run replaced manifest.json, so older archives have none.
    out, arc = store
    (arc / "jira-2026-12-18.manifest.json").unlink()
    removed = manifest.cleanup(out, arc)
    assert (arc / "jira-2026-12-18.7z").exists()
    assert str(arc / "confluence-2026-12-24.7z") in removed        # unfinished: a failed run


def test_cleanup_reads_the_old_combined_manifest(tmp_path, store):
    out, arc = store
    (arc / "jira-2026-12-25.manifest.json").rename(arc / "manifest.json")
    manifest.cleanup(out, arc)
    assert (arc / "jira-2026-12-25.7z").exists() and (arc / "manifest.json").exists()
    assert manifest.validate(arc) == (True, [])
    with open(arc / "jira-2026-12-25.7z", "ab") as f:
        f.write(b"x")
    assert manifest.validate(arc)[0] is False              # it is read, not just left alone


def test_cleanup_keeps_an_archive_it_cannot_read(store, monkeypatch):
    # No permission, or a network drive that hangs: no reason to delete a good backup.
    out, arc = store
    (arc / "jira-2026-12-18.manifest.json").unlink()

    def locked(file, *args, **kwargs):
        if Path(file).name == "jira-2026-12-18.7z":
            raise PermissionError(13, "Permission denied")
        return open(file, *args, **kwargs)
    monkeypatch.setattr(manifest, "open", locked, raising=False)
    manifest.cleanup(out, arc)
    assert (arc / "jira-2026-12-18.7z").exists()


def test_cleanup_keeps_the_archives_when_out_is_the_same_folder(tmp_path, make_export):
    # --out X --archive-dir X: "every file in out" included the finished backups.
    both = tmp_path / "backup"
    both.mkdir()
    (both / "jira-2026-12-25.zip").write_bytes(make_export())
    archive.run_archive(both, both, level=0)
    assert manifest.cleanup(both, Path("backup")) == [str(both / "jira-2026-12-25.zip")]
    assert _tree(both) == ["jira-2026-12-25.7z", "jira-2026-12-25.manifest.json"]


def test_cleanup_keeps_the_exports_while_there_is_no_archive(tmp_path, make_export):
    # ./out then holds the only copy.
    out, arc = tmp_path / "out", tmp_path / "archive"
    out.mkdir()
    arc.mkdir()
    (out / "jira-2026-12-25.zip").write_bytes(make_export())
    for unfinished in ("jira-2026-12-25.7z", "jira-2026-12-25.7z.1a2b3c4d.part"):
        (arc / unfinished).write_bytes(b"7z\xbc\xaf\x27\x1c" + bytes(200))
    manifest.cleanup(out, arc, 28)
    assert _tree(tmp_path) == [os.path.join("out", "jira-2026-12-25.zip")]


def test_finished_archive_is_told_by_its_end(store):
    path = store[1] / "jira-2026-12-25.7z"
    data = path.read_bytes()
    assert manifest.is_finished_archive(path)
    for broken in (data[:-1], data[:-8] + bytes(b ^ 0xFF for b in data[-8:]), data[:20], b""):
        path.write_bytes(broken)
        assert not manifest.is_finished_archive(path)


def test_cleanup_removes_an_old_archive_together_with_its_manifest(store):
    # The manifest is written after the archive: at the age limit only the archive was removed
    # and --validate then reported it as missing.
    out, arc = store
    os.utime(arc / "jira-2026-12-18.7z", (time.time() - 28 * 86400 - 5,) * 2)
    os.utime(arc / "jira-2026-12-18.manifest.json", (time.time() - 28 * 86400 + 600,) * 2)
    manifest.cleanup(out, arc, 28)
    assert _tree(arc) == ["jira-2026-12-25.7z", "jira-2026-12-25.manifest.json"]
    assert manifest.validate(arc) == (True, [])


# ---- validate ----

def test_validate_reports_an_unfinished_archive(store):
    ok, issues = manifest.validate(store[1])
    assert ok is False
    assert any("confluence-2026-12-24.7z" in i for i in issues)


def test_validate_names_what_cleanup_removes(store):
    # Each had its own idea of "unfinished". --validate did not know the .part files of 1.4.0.
    out, arc = store                                     # with the cut-off .7z of an old run
    (arc / "jira-2026-12-26.7z.1a2b3c4d.part").write_bytes(b"7z\xbc\xaf\x27\x1c" + bytes(200))
    ok, issues = manifest.validate(arc)
    removed = [Path(p).name for p in manifest.cleanup(out, arc) if Path(p).parent == arc]
    assert removed == ["confluence-2026-12-24.7z", "jira-2026-12-26.7z.1a2b3c4d.part"]
    assert ok is False and len(issues) == 2
    for name, issue in zip(removed, issues):
        # In this order: --cleanup also empties ./out, where the export may be the only copy.
        assert name in issue and issue.index("--archive") < issue.index("--cleanup")
    assert manifest.validate(arc) == (True, [])


def test_validate_reports_an_unreadable_manifest(store):
    out, arc = store
    manifest.cleanup(out, arc)
    assert manifest.validate(arc) == (True, [])
    (arc / "jira-2026-12-18.manifest.json").write_text('{"archive": {"na', encoding="utf-8")
    ok, issues = manifest.validate(arc)
    assert ok is False and any("jira-2026-12-18.manifest.json" in i for i in issues)
    (arc / "jira-2026-12-18.manifest.json").write_text("[]", encoding="utf-8")
    assert manifest.validate(arc)[0] is False


# ---- which product a file belongs to ----

@pytest.mark.parametrize("site,name,products", [
    ("https://acme.atlassian.net", "jira-2026-12-25.zip", ["jira"]),
    ("https://myjira.atlassian.net", "confluence-myjira-2026-12-25.zip", ["confluence"]),
    ("https://jira.atlassian.net", "jira-jira-2026-12-25.zip", ["jira"]),
    ("", "confluence-2026-12-25.zip", ["confluence"]),
])
def test_products_ignore_the_site_name(tmp_path, site, name, products):
    # {site} in the file name made a Confluence backup of "myjira" count as a Jira backup too,
    # and --skip-existing then skipped Jira.
    src, arc = tmp_path / name, tmp_path / "a.7z"
    src.write_bytes(b"x")
    arc.write_bytes(b"y")
    assert manifest.build_files([src], arc, site=site)["products"] == products


@pytest.mark.parametrize("site", ["https://jira.example.com", "https://ira.atlassian.net",
                                  "https://a.atlassian.net", ""])
def test_products_of_a_combined_archive(tmp_path, site):
    sources = [tmp_path / "jira-2026-12-25.zip", tmp_path / "confluence-2026-12-25.zip"]
    for src in sources:
        src.write_bytes(b"x")
    assert manifest.build_files(sources, sources[0], site=site)["products"] == [
        "jira", "confluence"]
