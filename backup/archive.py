"""
Archive backup files into encrypted .7z — pure-Python via py7zr (no 7-Zip binary).

Two layouts (ARCHIVE_MODE / --mode):
  per-product (default) — one .7z per product backup (jira-<date>.7z,
      confluence-<date>.7z), each with its own <stem>.manifest.json. Restore the
      product you need directly; clear what's in storage.
  combined — a single .7z bundling everything in the input dir + its
      <stem>.manifest.json.

By default uses AES-256 with encrypted headers, which hides the filenames inside
the archive — the right posture for cloud-stored backups. Encryption can be
turned off (no password) and the compression level is configurable.

Archiving is pure-Python (py7zr), so no external 7-Zip binary is required — handy
in bare containers. The produced .7z files are standard and open with any
7-Zip-compatible tool (or py7zr) at restore time.

Every export is verified again before it is packed: what cannot be read as a
backup ZIP is refused, never archived as "complete".

Author: David Malko. Version: see backup.__version__ (history: CHANGELOG.md).
"""
import argparse
import contextlib
import os
import sys
import uuid
from pathlib import Path

import py7zr
from py7zr import FILTER_COPY, FILTER_CRYPTO_AES256_SHA256, FILTER_LZMA2

from . import config, manifest, naming, transfer, ui


DEFAULT_COMPRESSION = 5   # 0=store … 9=ultra


def _filters(level: int, encrypt: bool) -> list[dict]:
    """py7zr filter chain: store (level 0) or LZMA2 (1-9), + AES-256 if encrypting."""
    chain = [{"id": FILTER_COPY}] if level <= 0 else [{"id": FILTER_LZMA2, "preset": level}]
    if encrypt:
        chain.append({"id": FILTER_CRYPTO_AES256_SHA256})
    return chain


def _pack(archive_path: Path, files: list[Path], password: str, level: int) -> int:
    """Create archive_path containing `files` (each stored at its basename).

    AES-256 with encrypted headers when `password` is set (hides the filenames —
    the right posture for cloud-stored backups). Returns the archive size in bytes.
    """
    encrypt = bool(password)
    enc = "AES-256" if encrypt else "no encryption"
    ui.info(f"Creating {archive_path.name} (py7zr, level={level}, {enc})")
    if not encrypt:
        ui.warn("Archive is NOT encrypted - avoid for cloud storage of sensitive data")

    kwargs: dict = {"filters": _filters(level, encrypt)}
    if encrypt:
        kwargs["password"] = password
        kwargs["header_encryption"] = True
    # Upload ships every *.7z, so the name is given only to a finished archive. Until then
    # each run has a file of its own: two at once would mix their data in a shared one.
    unfinished = archive_path.with_name(
        f"{archive_path.name}.{uuid.uuid4().hex[:8]}{manifest.PACKING_SUFFIX}")
    try:
        with py7zr.SevenZipFile(unfinished, "w", **kwargs) as z:
            for f in files:
                z.write(f, arcname=Path(f).name)
        os.replace(unfinished, archive_path)
    finally:
        with contextlib.suppress(OSError):      # after an error py7zr can still hold it open
            unfinished.unlink(missing_ok=True)
    return archive_path.stat().st_size


def archive_directory(src_dir: Path, archive_path: Path, password: str = "",
                      level: int = DEFAULT_COMPRESSION) -> int:
    """Archive every file in src_dir into archive_path."""
    files = [f for f in sorted(src_dir.glob("*")) if f.is_file()]
    if not files:
        raise RuntimeError(f"Source directory {src_dir} is empty - nothing to archive")
    return _pack(archive_path, files, password, level)


def archive_file(src_file: Path, archive_path: Path, password: str = "",
                 level: int = DEFAULT_COMPRESSION) -> int:
    """Archive a single file into archive_path."""
    return _pack(archive_path, [src_file], password, level)


def _verified_exports(in_dir: Path, site: str) -> tuple[list[Path], list[str]]:
    """The .zip files in in_dir that are readable exports, and what is wrong with the rest."""
    good: list[Path] = []
    refused: list[str] = []
    for src in sorted(in_dir.glob("*.zip")):
        product = " + ".join(manifest.product_of(src.name, site)) or "backup"
        ok, msg = manifest.verify_export(src, product)
        if ok:
            good.append(src)
        else:
            ui.error(f"Not archived: {src} - {msg}")
            refused.append(src.name)
    return good, refused


def run_archive(in_dir: Path, out_dir: Path, password: str = "",
                name_template: str = naming.DEFAULT_ARCHIVE_TEMPLATE,
                site: str | None = None,
                level: int = DEFAULT_COMPRESSION,
                mode: str = "per-product") -> list[Path]:
    """
    Archive in_dir into out_dir (encrypted iff password). Returns the .7z path(s).

    mode="per-product" (default): one .7z per source .zip, each named after the
      source (jira-<date>.7z) with its own <stem>.manifest.json.
    mode="combined": one .7z bundling everything + its <stem>.manifest.json.

    A .zip that is not a readable export is refused: the others are archived, then
    RuntimeError names it, so the run does not pass for complete.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    zips, refused = _verified_exports(in_dir, site or "")
    if not zips and not refused:
        raise RuntimeError(
            f"No product .zip backups found in {in_dir} - nothing to archive")

    # (archive, its source files): one pair per product, or a single one for everything.
    jobs = [(out_dir / f"{src.stem}.7z", [src]) for src in zips]
    if mode == "combined" and zips:
        exports = set(in_dir.glob("*.zip"))
        others = [f for f in in_dir.glob("*")
                  if f.is_file() and f not in exports and not transfer.is_leftover(f)]
        jobs = [(out_dir / naming.render_name(name_template, "atlassian", ext=".7z", site=site),
                 sorted(zips + others))]

    archives: list[Path] = []
    for archive_path, sources in jobs:
        size = _pack(archive_path, sources, password, level)
        ui.ok(f"Archive: {archive_path} ({size / (1024 * 1024):.1f} MB)")
        man = manifest.build_files(sources, archive_path, site=site or "")
        man["encrypted"] = bool(password)
        man_name = f"{archive_path.stem}{manifest.MANIFEST_SUFFIX}"
        manifest.write(man, out_dir, name=man_name)
        manifest.drop_superseded(out_dir, archive_path.name)
        ui.info(f"Manifest: {man_name} ({len(sources)} source file(s), complete)")
        archives.append(archive_path)
    if refused:
        raise RuntimeError(
            f"{len(refused)} file(s) in {in_dir} are not valid exports and were not archived: "
            f"{', '.join(refused)} - delete them or download them again")
    return archives


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--in", dest="in_dir", required=True, type=Path)
    parser.add_argument("--out", dest="out_dir", required=True, type=Path)
    parser.add_argument("--name-template",
                        default=os.environ.get("ARCHIVE_NAME_TEMPLATE",
                                               naming.DEFAULT_ARCHIVE_TEMPLATE),
                        help="Archive filename template (tokens: {product}{site}"
                             "{date}{time}{datetime}{timestamp})")
    parser.add_argument("--compression", type=int, choices=range(0, 10),
                        metavar="0-9",
                        default=config.env_int("ARCHIVE_COMPRESSION",
                                               DEFAULT_COMPRESSION, 0, 9),
                        help="Compression level: 0=store ... 9=ultra (default 5)")
    parser.add_argument("--no-encrypt", action="store_true",
                        help="Create an unencrypted archive (ignore ARCHIVE_PASSWORD)")
    parser.add_argument("--mode", choices=["per-product", "combined"],
                        default=os.environ.get("ARCHIVE_MODE", "per-product"),
                        help="per-product (default): one .7z per product backup; "
                             "combined: a single .7z. Env: ARCHIVE_MODE")
    args = parser.parse_args()

    password = "" if args.no_encrypt else os.environ.get("ARCHIVE_PASSWORD", "")

    try:
        run_archive(args.in_dir, args.out_dir, password,
                    name_template=args.name_template,
                    site=os.environ.get("SITE_JIRA"),
                    level=args.compression, mode=args.mode)
    except (RuntimeError, ValueError, OSError) as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
