"""
Backup manifest — an <archive-stem>.manifest.json written next to the archive
when a backup completes.

Its presence with "complete": true marks the backup as finished (mirrors the
sibling jira-project-backup-restore convention), and it records sha256
checksums so integrity can be verified later and stale/incomplete backups can
be cleaned up safely.

Author: David Malko. Version: see backup.__version__ (history: CHANGELOG.md).
"""
import hashlib
import json
import lzma
import struct
import time
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path

from . import naming, ui

MANIFEST_NAME = "manifest.json"          # combined mode up to 1.3.3; still read
MANIFEST_SUFFIX = ".manifest.json"       # <archive-stem>.manifest.json
PACKING_SUFFIX = ".part"                 # <archive>.7z.<random>.part while it is being written
SCHEMA_VERSION = 1
_PRODUCTS = ("jira", "confluence")


# Entries that mark a genuine export, so we never archive/upload (and later try
# to restore) an HTML error page or a truncated download. The PRIMARY guarantee
# is "a real, non-corrupt, multi-file ZIP" (an error/login page isn't one).
# Markers below are a secondary product sniff:
#   Jira Cloud export        : entities.xml + activeobjects.xml
#   Confluence Cloud backup  : Site_Backup.zip is a MULTI-FILE ZIP and does NOT
#       use a top-level entities.xml (that's the Server/DC XML-backup format),
#       so we don't require a specific entry for it.
_EXPORT_MARKERS = {
    "jira": ("entities.xml", "activeobjects.xml"),
    "confluence": (),
}


def verify_export(zip_path: Path, product: str) -> tuple[bool, str]:
    """
    Sanity-check a freshly downloaded export before it's archived/uploaded.

    Returns (ok, message). ok=False means the file is clearly NOT a backup (not a
    ZIP / empty / corrupt) and the caller should fail. ok=True with a message that
    starts "WARNING:" means it IS a ZIP but is missing the entries that product's
    import expects — surfaced so you find out now, not at restore time.
    """
    if not zipfile.is_zipfile(zip_path):
        head = b""
        try:
            with open(zip_path, "rb") as f:
                head = f.read(80)
        except OSError:
            pass
        return False, (f"not a ZIP archive (starts with {head!r}) - likely an error/"
                       f"login page or a truncated download, not a {product} export")
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            bad = zf.testzip()
    except (zipfile.BadZipFile, zlib.error, lzma.LZMAError, EOFError, RuntimeError,
            ValueError, OSError) as exc:
        # testzip() reports only BadZipFile itself; damaged data can also break the
        # decompressor.
        return False, f"corrupt ZIP: {exc}"
    if bad is not None:
        return False, f"corrupt entry in ZIP: {bad}"
    if not names:
        return False, "ZIP is empty"

    markers = _EXPORT_MARKERS.get(product, ())
    basenames = {n.rsplit("/", 1)[-1] for n in names}
    found = [m for m in markers if m in basenames]
    if markers and not found:
        return True, (f"WARNING: valid ZIP but none of the expected {product} entries "
                      f"{markers} among {len(names)} entries - verify it imports")
    detail = f"found {found}" if found else f"{len(names)} entries"
    return True, f"valid {product} export ({detail})"


def check_export(path: Path, product: str) -> None:
    """Print the result of verify_export; raise RuntimeError if it is not a backup."""
    ok, msg = verify_export(path, product)
    if not ok:
        raise RuntimeError(f"Downloaded {product.capitalize()} backup is invalid: {msg}")
    (ui.warn if msg.startswith("WARNING") else ui.ok)(
        f"{product.capitalize()} export check: {msg}")


def is_finished_archive(path: Path) -> bool:
    """True when `path` is a .7z that was written to its end (no password needed).

    The 32-byte start header holds the place and checksum of the header at the end
    of the file, and is filled in last. A killed run leaves it without a valid
    checksum. A file that cannot be read counts as finished: --cleanup deletes the
    others, and missing permissions say nothing about the backup.
    """
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            magic, start_crc, start = struct.unpack("<8sI20s", f.read(32))
            offset, length, crc = struct.unpack("<QQI", start)
            if (not magic.startswith(b"7z\xbc\xaf\x27\x1c") or zlib.crc32(start) != start_crc
                    or 32 + offset + length > size):
                return False
            f.seek(offset, 1)
            return zlib.crc32(f.read(length)) == crc
    except struct.error:                       # shorter than a start header
        return False
    except OSError:
        return True


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def _entry(path: Path) -> dict:
    return {"name": path.name, "size": path.stat().st_size, "sha256": sha256_file(path)}


def _is_manifest(path: Path) -> bool:
    return path.name == MANIFEST_NAME or path.name.endswith(MANIFEST_SUFFIX)


def product_of(name: str, site: str = "") -> list[str]:
    """The product(s) a backup file name mentions, not misled by a {site} like "myjira"."""
    name = name.lower()
    without_site = name.replace(naming.site_slug(site).lower(), " ") if site else name
    return ([p for p in _PRODUCTS if p in without_site]
            or [p for p in _PRODUCTS if p in name])


def build_files(sources: list[Path], archive_path: Path, *, site: str = "") -> dict:
    """Build a manifest describing an explicit list of source files + the archive."""
    entries = [_entry(f) for f in sources]
    named = {p for e in entries for p in product_of(e["name"], site)}
    products = [p for p in _PRODUCTS if p in named]
    return {
        "schema": SCHEMA_VERSION,
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "site": site,
        "products": products,
        "sources": entries,
        "archive": _entry(archive_path),
        "complete": True,
    }


def build(source_dir: Path, archive_path: Path, *, site: str = "") -> dict:
    """Build a manifest for the combined archive (all source files in a dir)."""
    sources = [f for f in sorted(source_dir.glob("*"))
               if f.is_file() and not _is_manifest(f)]
    return build_files(sources, archive_path, site=site)


def write(manifest: dict, archive_dir: Path, name: str = MANIFEST_NAME) -> Path:
    path = archive_dir / name
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return path


def read(archive_dir: Path, name: str = MANIFEST_NAME) -> dict | None:
    path = archive_dir / name
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None


def manifest_paths(archive_dir: Path) -> list[Path]:
    """All manifest files in archive_dir: combined manifest.json + per-product ones."""
    if not archive_dir.exists():
        return []
    paths = [p for p in sorted(archive_dir.glob("*.json")) if _is_manifest(p)]
    return paths


def _load(path: Path) -> dict | None:
    """The manifest at `path`, None when it is not one (cut off, damaged)."""
    try:
        man = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
    return man if isinstance(man, dict) and isinstance(man.get("archive"), dict) else None


def read_all(archive_dir: Path) -> list[dict]:
    """Parse every manifest in archive_dir (combined and/or per-product)."""
    return [man for man in map(_load, manifest_paths(archive_dir)) if man]


def drop_superseded(archive_dir: Path, archive_name: str) -> None:
    """Remove the manifest.json of 1.3.3 if it describes an archive that was just replaced
    (a fixed name template, or a rerun on the day of the update): it no longer matches."""
    old = archive_dir / MANIFEST_NAME
    man = _load(old)
    if man and man["archive"].get("name") == archive_name:
        old.unlink()


def unlisted_archives(archive_dir: Path) -> list[Path]:
    """The .7z files in archive_dir that no manifest describes."""
    listed = {man["archive"].get("name") for man in read_all(archive_dir)}
    return [p for p in sorted(archive_dir.glob("*.7z")) if p.name not in listed]


def unfinished_archives(archive_dir: Path) -> list[Path]:
    """The archives in archive_dir whose run was stopped, or is still packing them.

    That is a file with PACKING_SUFFIX, or a cut-off .7z of version 1.3.3 or older.
    validate() reports what cleanup() removes, so both ask here.
    """
    return [*(p for p in unlisted_archives(archive_dir) if not is_finished_archive(p)),
            *sorted(archive_dir.glob(f"*.7z.*{PACKING_SUFFIX}"))]


def _validate_one(archive_dir: Path, man: dict) -> list[str]:
    issues = []
    arch = man.get("archive") or {}
    name = arch.get("name", "")
    target = archive_dir / name
    if not man.get("complete"):
        issues.append(f"{name or '(unnamed)'}: manifest marked incomplete")
    if not name or not target.exists():
        issues.append(f"archive file missing: {name or '(unnamed)'}")
    elif target.stat().st_size != arch.get("size"):
        issues.append(f"size mismatch for {name}")
    elif sha256_file(target) != arch.get("sha256"):
        issues.append(f"sha256 mismatch for {name} - archive corrupt")
    return issues


def validate(archive_dir: Path) -> tuple[bool, list[str]]:
    """Verify every archive in archive_dir against its manifest(s) (sha256).

    An unreadable manifest and an unfinished archive are issues too. A finished
    archive without a manifest is not (combined mode used to overwrite them); see
    unlisted_archives() for those.
    """
    paths = manifest_paths(archive_dir)
    # --archive first: --cleanup also empties ./out, where the export may be the only copy.
    issues = [f"unfinished archive: {p.name} - still being packed, or left by a stopped run "
              "(pack again with --archive, then --cleanup removes this file)"
              for p in unfinished_archives(archive_dir)]
    if not paths:
        return False, ["No manifest found - backup incomplete or missing", *issues]
    for path in paths:
        man = _load(path)
        issues += _validate_one(archive_dir, man) if man else [f"unreadable manifest: {path.name}"]
    return (not issues), issues


def has_complete_today(archive_dir: Path, product: str) -> bool:
    """True if a complete backup for `product` was already made today."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for man in read_all(archive_dir):
        if (man.get("complete")
                and (man.get("created_utc") or "")[:10] == today
                and product in man.get("products", [])):
            return True
    return False


def cleanup(out_dir: Path, archive_dir: Path, keep_days: int | None = None, *,
            dry_run: bool = False) -> list[str]:
    """
    Remove:
      - unfinished archives in archive_dir that no manifest describes (failed runs)
      - transient source files in out_dir once a complete archive exists (not the
        archives themselves, if out_dir and archive_dir are one folder)
      - anything in archive_dir older than keep_days (if given); a manifest goes
        together with its archive
    A finished .7z without a manifest stays until keep_days catches it: up to 1.3.3
    every combined run overwrote the manifest of the one before.
    Returns the list of removed paths; with dry_run nothing is removed.
    """
    doomed = unfinished_archives(archive_dir)

    if any(m.get("complete") for m in read_all(archive_dir)) and out_dir.exists():
        shared = out_dir.resolve() == archive_dir.resolve()
        doomed += [f for f in sorted(out_dir.glob("*")) if f.is_file()
                   and not (shared and (f.suffix == ".7z" or _is_manifest(f)))]

    if keep_days and archive_dir.exists():
        cutoff = time.time() - keep_days * 86400
        archive_of = {p: archive_dir / str(man["archive"].get("name"))
                      for p in manifest_paths(archive_dir) if (man := _load(p))}
        for f in sorted(archive_dir.glob("*")):
            # The manifest is a little younger than its archive; judge the pair by the latter.
            judged = archive_of.get(f, f)
            if not judged.is_file():
                judged = f
            if f.is_file() and judged.stat().st_mtime < cutoff:
                doomed.append(f)

    doomed = list(dict.fromkeys(doomed))
    if not dry_run:
        for f in doomed:
            f.unlink()
    return [str(f) for f in doomed]
