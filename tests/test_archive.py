"""Offline tests for backup.archive — pure-Python py7zr packing + encryption.

Verifies the .7z archives round-trip byte-identically (store + LZMA2), that an
encrypted archive is genuinely unreadable without the password (header
encryption hides the filenames too), that per-product mode emits one .7z +
manifest per product and the manifests validate, and that only verified exports
are ever packed.
"""
import json
import re

import py7zr
import pytest
from py7zr.exceptions import PasswordRequired

from backup import archive, manifest


def _zip(path, data):
    path.write_bytes(data)
    return data


def _extract(arc, dest, password=None):
    dest.mkdir(parents=True, exist_ok=True)
    with py7zr.SevenZipFile(arc, "r", password=password) as z:
        names = z.getnames()
        z.extractall(path=dest)
    return names


def test_archive_file_store_roundtrip(tmp_path):
    src = tmp_path / "jira-2026-06-06.zip"
    data = _zip(src, b"PK\x03\x04store-me-verbatim")
    arc = tmp_path / "jira-2026-06-06.7z"
    size = archive.archive_file(src, arc, password="", level=0)
    assert arc.exists() and size > 0
    names = _extract(arc, tmp_path / "x")
    assert names == ["jira-2026-06-06.zip"]                     # stored at basename
    assert (tmp_path / "x" / "jira-2026-06-06.zip").read_bytes() == data


def test_archive_file_compressed_roundtrip(tmp_path):
    src = tmp_path / "c.zip"
    data = _zip(src, b"PK\x03\x04" + b"A" * 5000)              # compressible
    arc = tmp_path / "c.7z"
    archive.archive_file(src, arc, password="", level=5)
    _extract(arc, tmp_path / "x")
    assert (tmp_path / "x" / "c.zip").read_bytes() == data


def test_archive_encrypted_unreadable_without_password(tmp_path):
    src = tmp_path / "e.zip"
    data = _zip(src, b"PK\x03\x04top-secret")
    arc = tmp_path / "e.7z"
    archive.archive_file(src, arc, password="s3cret", level=0)
    with pytest.raises(PasswordRequired):
        _extract(arc, tmp_path / "no")                         # header-encrypted
    _extract(arc, tmp_path / "yes", password="s3cret")
    assert (tmp_path / "yes" / "e.zip").read_bytes() == data


def test_run_archive_per_product_with_manifests(tmp_path, make_export):
    in_dir = tmp_path / "out"
    in_dir.mkdir()
    _zip(in_dir / "jira-2026-06-06.zip", make_export("jira"))
    _zip(in_dir / "confluence-2026-06-06.zip", make_export("confluence"))
    arc_dir = tmp_path / "archive"
    archives = archive.run_archive(in_dir, arc_dir, password="pw", level=1, mode="per-product")
    assert len(archives) == 2
    for a in archives:
        assert a.suffix == ".7z" and a.exists()
        assert (arc_dir / f"{a.stem}{manifest.MANIFEST_SUFFIX}").exists()
    ok, issues = manifest.validate(arc_dir)
    assert ok, issues


# ---- only verified exports are packed ----

@pytest.fixture
def in_dir(tmp_path):
    path = tmp_path / "out"
    path.mkdir()
    return path


def _names(path):
    return sorted(p.name for p in path.iterdir())


@pytest.mark.parametrize("mode", ["per-product", "combined"])
def test_invalid_export_is_refused_and_the_others_are_kept(tmp_path, in_dir, make_export, mode):
    good, truncated = make_export("confluence"), make_export("jira", b"j" * 4000)[:3000]
    _zip(in_dir / "confluence-2026-12-25.zip", good)
    _zip(in_dir / "jira-2026-12-25.zip", truncated)
    arc_dir = tmp_path / "archive"
    with pytest.raises(RuntimeError, match="jira-2026-12-25.zip"):
        archive.run_archive(in_dir, arc_dir, level=0, mode=mode)
    archives = list(arc_dir.glob("*.7z"))
    assert len(archives) == 1                                   # the valid export is packed
    assert _extract(archives[0], tmp_path / "x") == ["confluence-2026-12-25.zip"]
    man = manifest.read_all(arc_dir)[0]
    assert [s["name"] for s in man["sources"]] == ["confluence-2026-12-25.zip"]
    assert (in_dir / "jira-2026-12-25.zip").read_bytes() == truncated     # nothing is deleted


@pytest.mark.parametrize("mode", ["per-product", "combined"])
def test_only_an_invalid_export_makes_no_archive(tmp_path, in_dir, mode):
    _zip(in_dir / "jira-2026-12-25.zip", b"<html>log in</html>")
    with pytest.raises(RuntimeError, match="jira-2026-12-25.zip"):
        archive.run_archive(in_dir, tmp_path / "archive", level=0, mode=mode)
    assert _names(tmp_path / "archive") == []


@pytest.mark.parametrize("mode", ["per-product", "combined"])
def test_leftovers_of_a_failed_download_are_not_packed(tmp_path, in_dir, make_export, mode):
    _zip(in_dir / "confluence-2026-12-25.zip", make_export("confluence"))
    _zip(in_dir / "jira-2026-12-25.zip.part", b"PK half")
    _zip(in_dir / "jira-2026-12-25.zip.part.json", b"{}")
    _zip(in_dir / "jira-2026-12-24.zip.invalid", b"<html>")
    archives = archive.run_archive(in_dir, tmp_path / "archive", level=0, mode=mode)
    assert _extract(archives[0], tmp_path / "x") == ["confluence-2026-12-25.zip"]
    man = manifest.read_all(tmp_path / "archive")[0]
    assert [s["name"] for s in man["sources"]] == ["confluence-2026-12-25.zip"]


def test_combined_mode_needs_an_export(tmp_path, in_dir):
    # A cooldown marker alone used to become a "complete" archive without any backup in it.
    (in_dir / "jira_cooldown.txt").write_text("Cooldown active", encoding="utf-8")
    with pytest.raises(RuntimeError, match="nothing to archive"):
        archive.run_archive(in_dir, tmp_path / "archive", level=0, mode="combined")
    assert _names(tmp_path / "archive") == []


def test_interrupted_packing_leaves_no_archive(tmp_path, in_dir, make_export, monkeypatch):
    _zip(in_dir / "jira-2026-12-25.zip", make_export("jira"))

    def disk_full(self, *args, **kwargs):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(py7zr.SevenZipFile, "write", disk_full)
    with pytest.raises(OSError, match="No space left"):
        archive.run_archive(in_dir, tmp_path / "archive", level=0)
    assert _names(tmp_path / "archive") == []        # --upload ships every *.7z it finds


def test_two_runs_at_once_do_not_mix_their_archives(tmp_path, in_dir, make_export, monkeypatch):
    # Both packed into the same file. If the second one was faster, the result was a mix of the
    # two: "complete", with a matching checksum, and impossible to extract.
    export = _zip(in_dir / "jira-2026-12-25.zip", make_export("jira", b"x" * 5000))
    arc_dir = tmp_path / "archive"
    write = py7zr.SevenZipFile.write
    runs = []

    def second_run_meanwhile(self, *args, **kwargs):
        runs.append(self)
        if len(runs) == 1:
            archive.run_archive(in_dir, arc_dir, password="pw", level=0)
        return write(self, *args, **kwargs)
    monkeypatch.setattr(py7zr.SevenZipFile, "write", second_run_meanwhile)
    [made] = archive.run_archive(in_dir, arc_dir, password="pw", level=0)
    assert len(runs) == 2
    _extract(made, tmp_path / "x", password="pw")
    assert (tmp_path / "x" / "jira-2026-12-25.zip").read_bytes() == export
    assert manifest.validate(arc_dir) == (True, [])
    assert _names(arc_dir) == ["jira-2026-12-25.7z", "jira-2026-12-25.manifest.json"]


def test_validate_sees_an_archive_that_is_being_packed(tmp_path, in_dir, make_export, monkeypatch):
    # What a run leaves that is killed here: Confluence is complete, Jira is not.
    for product in ("confluence", "jira"):
        _zip(in_dir / f"{product}-2026-12-25.zip", make_export(product))
    arc_dir = tmp_path / "archive"
    write = py7zr.SevenZipFile.write
    seen = []

    def look_meanwhile(self, *args, **kwargs):
        seen.append(manifest.validate(arc_dir))
        return write(self, *args, **kwargs)
    monkeypatch.setattr(py7zr.SevenZipFile, "write", look_meanwhile)
    archive.run_archive(in_dir, arc_dir, level=0)
    ok, issues = seen[1]
    assert ok is False and len(issues) == 1
    assert re.search(r"jira-2026-12-25\.7z\.\w+\.part", issues[0])
    assert manifest.validate(arc_dir) == (True, [])             # a finished run leaves no .part


# ---- combined mode: one manifest per archive ----

def test_combined_runs_keep_their_own_manifests(tmp_path, in_dir, make_export):
    arc_dir = tmp_path / "archive"
    for week in ("2026-12-18", "2026-12-25"):
        for old in in_dir.iterdir():
            old.unlink()
        _zip(in_dir / f"jira-{week}.zip", make_export("jira", week.encode()))
        archive.run_archive(in_dir, arc_dir, level=0, mode="combined",
                            name_template=f"atlassian-backup-{week}")
    assert _names(arc_dir) == [
        "atlassian-backup-2026-12-18.7z", "atlassian-backup-2026-12-18.manifest.json",
        "atlassian-backup-2026-12-25.7z", "atlassian-backup-2026-12-25.manifest.json"]
    for week in ("2026-12-18", "2026-12-25"):
        man = json.loads((arc_dir / f"atlassian-backup-{week}.manifest.json")
                         .read_text(encoding="utf-8"))
        assert man["archive"]["name"] == f"atlassian-backup-{week}.7z"
    assert manifest.validate(arc_dir) == (True, [])
    assert manifest.cleanup(in_dir, arc_dir, keep_days=28) == [str(in_dir / "jira-2026-12-25.zip")]
    assert len(_names(arc_dir)) == 4


def test_old_manifest_goes_with_the_archive_it_describes(tmp_path, in_dir, make_export):
    # With a fixed archive name each run replaces the archive. The manifest.json that 1.3.3 had
    # written for it stayed, and --validate reported a corrupt archive from then on.
    arc_dir = tmp_path / "archive"

    def run(name, payload):
        _zip(in_dir / "jira.zip", make_export("jira", payload))
        archive.run_archive(in_dir, arc_dir, level=0, mode="combined", name_template=name)
    run("latest", b"last week")
    (arc_dir / "latest.manifest.json").rename(arc_dir / "manifest.json")     # as 1.3.3 left it
    run("other", b"this week")
    assert "manifest.json" in _names(arc_dir)                # describes an archive that is there
    run("latest", b"next week")
    assert _names(arc_dir) == ["latest.7z", "latest.manifest.json",
                               "other.7z", "other.manifest.json"]
    assert manifest.validate(arc_dir) == (True, [])
