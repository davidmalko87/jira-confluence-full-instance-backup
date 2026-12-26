"""
Upload archived backups to a cloud object store — provider-agnostic.

One backend is selected at runtime via --provider; only that provider's SDK is
imported (lazily), so the others need not be installed. A clear hint is printed
if the chosen SDK is missing.

Supported providers:
  gcs    Google Cloud Storage      (pip install google-cloud-storage)
  s3     AWS S3 / S3-compatible    (pip install boto3) — R2, B2, MinIO, Spaces
         via --endpoint-url
  azure  Azure Blob Storage        (pip install azure-storage-blob)
  local  Copy to a local/mounted directory — no SDK, useful for testing/NAS

Object key layout is identical across providers (date folder via STORAGE_LAYOUT
/ --layout: year-month [default], year, year-month-day, or flat):
    <dest>/YYYY/MM/<archive>.7z

Credentials come from env vars bound by Jenkins withCredentials — never args:
  gcs    GOOGLE_APPLICATION_CREDENTIALS  (path to SA JSON key)
  s3     AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_DEFAULT_REGION,
         optional AWS_ENDPOINT_URL (or --endpoint-url) for S3-compatible stores
  azure  AZURE_STORAGE_CONNECTION_STRING
  local  none

Author: David Malko. Version: see backup.__version__ (history: CHANGELOG.md).
"""
import argparse
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NoReturn

from . import manifest, ui


CHUNK = 8 * 1024 * 1024  # 8 MiB
AZURE_BLOCK = 4 * 1024 * 1024     # the SDK's default block size
AZURE_MAX_BLOCKS = 50_000         # a block blob holds no more


def _missing_sdk(provider: str) -> NoReturn:
    """An ordinary error, not sys.exit(): other targets and the notification still run."""
    raise RuntimeError(
        f"the {provider} SDK isn't installed - pip install "
        f"\"jira-confluence-full-instance-backup[{provider}]\" "
        f"(from a clone: pip install -r requirements-{provider}.txt)")


def _gcs_checksum() -> str:
    """crc32c, or md5 where only its pure-Python version is there (hours for a large file)."""
    try:
        import google_crc32c                               # comes with the SDK
    except ImportError:
        return "crc32c"
    return "md5" if google_crc32c.implementation == "python" else "crc32c"


def upload_gcs(dest: str, src: Path, key: str, **_: Any) -> int:
    """dest = bucket name. Uses GOOGLE_APPLICATION_CREDENTIALS."""
    try:
        from google.cloud import storage
        from google.cloud.storage.retry import DEFAULT_RETRY
    except ImportError:
        _missing_sdk("gcs")

    client = storage.Client()
    blob = client.bucket(dest).blob(key)
    blob.chunk_size = CHUNK
    # Spelled out because SDK 2.x by default neither retries nor checks an upload,
    # and 3.x does both.
    blob.upload_from_filename(str(src), timeout=600, checksum=_gcs_checksum(),
                              retry=DEFAULT_RETRY)
    return src.stat().st_size


def upload_s3(dest: str, src: Path, key: str, *,
              endpoint_url: str | None = None, region: str | None = None,
              **_: Any) -> int:
    """
    dest = bucket name. Uses standard AWS_* env credentials.
    endpoint_url enables S3-compatible stores (Cloudflare R2, Backblaze B2,
    MinIO, DigitalOcean Spaces).
    """
    try:
        import boto3
    except ImportError:
        _missing_sdk("s3")

    client = boto3.client("s3", endpoint_url=endpoint_url, region_name=region)
    client.upload_file(str(src), dest, key)
    return src.stat().st_size


def _azure_block_size(size: int) -> int:
    """Block size (whole MiB) that keeps a blob of `size` bytes within the block limit."""
    mib = 1024 * 1024
    needed = -(-size // AZURE_MAX_BLOCKS)                  # rounded up
    return max(AZURE_BLOCK, -(-needed // mib) * mib)


def upload_azure(dest: str, src: Path, key: str, **_: Any) -> int:
    """dest = container name. Uses AZURE_STORAGE_CONNECTION_STRING."""
    try:
        from azure.storage.blob import BlobServiceClient
    except ImportError:
        _missing_sdk("azure")

    conn = os.environ.get("AZURE_STORAGE_CONNECTION_STRING")
    if not conn:
        raise RuntimeError("AZURE_STORAGE_CONNECTION_STRING is not set")

    # The SDK does not enlarge its blocks for a large file: above ~195 GiB the
    # upload would fail at the end, after hours.
    service = BlobServiceClient.from_connection_string(
        conn, max_block_size=_azure_block_size(src.stat().st_size))
    blob = service.get_blob_client(container=dest, blob=key)
    with open(src, "rb") as f:
        blob.upload_blob(f, overwrite=True, max_concurrency=4)
    return src.stat().st_size


def upload_local(dest: str, src: Path, key: str, **_: Any) -> int:
    """dest = a local/mounted directory. No SDK; copies preserving the key path."""
    target = Path(dest) / key
    target.parent.mkdir(parents=True, exist_ok=True)
    # A share that drops halfway must not leave a cut archive under the real name.
    unfinished = target.with_name(f"{target.name}.part")
    try:
        shutil.copy2(src, unfinished)
        os.replace(unfinished, target)
    finally:
        unfinished.unlink(missing_ok=True)
    return target.stat().st_size


BACKENDS = {
    "gcs": upload_gcs,
    "s3": upload_s3,
    "azure": upload_azure,
    "local": upload_local,
}


def test_storage(provider: str, dest: str, *, endpoint_url: str | None = None,
                 region: str | None = None) -> tuple[bool, str]:
    """
    Verify storage is reachable and WRITABLE without needing an archive.
      local : create the folder + write & delete a probe file (no residue).
      cloud : upload a tiny marker to <dest>/_connection-test/<ts>.txt — proves
              credentials + bucket/container + write permission. The marker is
              left in place (a write-only key like GCS objectCreator can't delete
              it); a bucket lifecycle rule cleans it up.
    Returns (ok, message). Never raises.
    """
    if provider not in BACKENDS:
        return False, f"unknown provider '{provider}' (choose {', '.join(sorted(BACKENDS))})"
    if not dest:
        return False, "destination not set (STORAGE_DEST)"

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    if provider == "local":
        target = Path(dest)
        try:
            target.mkdir(parents=True, exist_ok=True)
            probe = target / f".conn-test-{stamp}"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except OSError as exc:
            return False, f"cannot write to '{dest}': {exc}"
        return True, f"local path writable: {target.resolve()}"

    key = f"_connection-test/{stamp}.txt"
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            probe = Path(folder) / "probe.txt"
            probe.write_text("connection test", encoding="utf-8")
            BACKENDS[provider](dest, probe, key, endpoint_url=endpoint_url, region=region)
        return True, (f"write OK -> {provider}:{dest}/{key} "
                      f"(left a tiny marker; lifecycle rule will remove it)")
    except RuntimeError as exc:              # SDK or credentials missing
        return False, str(exc)
    except Exception as exc:                 # auth / bucket / permission error
        return False, f"write failed: {exc}"


_LAYOUTS = {
    "year": "%Y",
    "year-month": "%Y/%m",
    "year-month-day": "%Y/%m/%d",
    "flat": "",
}


def _layout_prefix(layout: str) -> str:
    """Date-folder prefix for the object key (no trailing slash; '' = bucket root)."""
    fmt = _LAYOUTS.get(layout, _LAYOUTS["year-month"])
    return datetime.now(timezone.utc).strftime(fmt) if fmt else ""


def _combine_prefix(base: str, date_prefix: str) -> str:
    """Join an optional base key prefix with the date-layout prefix; either part
    may be empty. e.g. ('my-org-backups', '2026/06') -> 'my-org-backups/2026/06'."""
    return "/".join(p for p in ((base or "").strip("/"), date_prefix) if p)


def run_upload(provider: str, dest: str, in_dir: Path, *, prefix: str = "",
               endpoint_url: str | None = None, region: str | None = None) -> list[str]:
    """Upload every *.7z (and every manifest *.json) in in_dir to <provider>:<dest>/<prefix>/.

    Except what a killed run left behind: up to 1.3.3 a cut-off archive had its real name.
    """
    archives = []
    for path in sorted(in_dir.glob("*.7z")):
        if manifest.is_finished_archive(path):
            archives.append(path)
        else:
            # Not --cleanup first: it also empties ./out, where the export may be the only copy.
            ui.warn(f"Not uploaded: {path.name} is unfinished (failed run) - pack again with "
                    "--archive, then --cleanup removes this file")
    if not archives:
        raise RuntimeError(f"No finished .7z files found in {in_dir}")

    backend = BACKENDS[provider]
    # Upload the manifest(s) alongside the archives so each stored archive is
    # self-describing (combined manifest.json and/or per-product <stem>.manifest.json).
    to_upload = list(archives) + sorted(in_dir.glob("*.json"))

    keys, total = [], 0
    for item in to_upload:
        key = f"{prefix}/{item.name}" if prefix else item.name
        ui.info(f"Uploading {item.name} -> {provider}:{dest}/{key}")
        size = backend(dest, item, key, endpoint_url=endpoint_url, region=region)
        total += size
        keys.append(key)
        ui.ok(f"{item.name} ({size / (1024 * 1024):.1f} MB)")

    ui.ok(f"Uploaded {len(to_upload)} file(s), {total / (1024 * 1024):.1f} MB "
          f"to {provider}:{dest}")
    return keys


def parse_targets(provider_csv: str, dest_csv: str) -> list[tuple[str, str]]:
    """Pair a comma list of providers with a comma list of destinations.

    'gcs,s3' + 'bucketA,bucketB' -> [('gcs','bucketA'), ('s3','bucketB')].
    A single provider with a single dest is the common case.
    """
    providers = [p.strip() for p in (provider_csv or "").split(",") if p.strip()]
    dests = [d.strip() for d in (dest_csv or "").split(",") if d.strip()]
    if not providers:
        raise RuntimeError("no storage provider set (STORAGE_PROVIDER)")
    if len(providers) != len(dests):
        raise RuntimeError(
            f"provider/destination count mismatch: {len(providers)} provider(s) "
            f"{providers} vs {len(dests)} dest(s) {dests} - they must align 1:1")
    unknown = [p for p in providers if p not in BACKENDS]
    if unknown:
        raise RuntimeError(f"unknown provider(s) {unknown}; choose from "
                           f"{', '.join(sorted(BACKENDS))}")
    return list(zip(providers, dests))


def run_upload_multi(provider_csv: str, dest_csv: str, in_dir: Path, *, prefix: str = "",
                     endpoint_url: str | None = None, region: str | None = None) -> list[str]:
    """
    Upload the archives to every provider:dest target — best effort.

    A failure on one target does NOT stop the others (so a backup still lands in
    every reachable store). If any target failed, raises at the end listing them
    so the caller can exit non-zero; the pipeline's upload policy decides whether
    that fails the build or only marks it unstable.
    """
    targets = parse_targets(provider_csv, dest_csv)
    keys: list[str] = []
    failures: list[tuple[str, str, str]] = []
    for provider, dest in targets:
        if len(targets) > 1:
            ui.section(f"-> {provider}:{dest}")
        try:
            keys += run_upload(provider, dest, in_dir, prefix=prefix,
                               endpoint_url=endpoint_url, region=region)
        except Exception as exc:  # noqa: BLE001 — keep trying the remaining targets
            ui.error(f"Upload to {provider}:{dest} failed: {exc}")
            failures.append((provider, dest, str(exc)))

    if failures:
        ok = len(targets) - len(failures)
        detail = "; ".join(f"{p}:{d} ({e})" for p, d, e in failures)
        raise RuntimeError(
            f"{len(failures)} of {len(targets)} upload target(s) failed "
            f"({ok} succeeded): {detail}")
    return keys


def main() -> None:
    parser = argparse.ArgumentParser(description="Upload backups to a cloud object store")
    parser.add_argument("--provider", default="gcs",
                        help="Backend(s), comma list: gcs,s3,azure,local")
    parser.add_argument("--dest", required=True,
                        help="Destination(s), comma list aligned 1:1 with --provider")
    parser.add_argument("--in", dest="in_dir", required=True, type=Path,
                        help="Directory containing .7z archives to upload")
    parser.add_argument("--endpoint-url", default=None,
                        help="S3-compatible endpoint (R2/B2/MinIO/Spaces). s3 only.")
    parser.add_argument("--region", default=None, help="Region. s3 only.")
    parser.add_argument("--layout", default=os.environ.get("STORAGE_LAYOUT", "year-month"),
                        choices=list(_LAYOUTS),
                        help="Date-folder depth for object keys (default year-month). "
                             "Env: STORAGE_LAYOUT")
    parser.add_argument("--prefix", default=os.environ.get("STORAGE_PREFIX", ""),
                        help="Base key prefix placed before the date layout "
                             "(<prefix>/<date>/<file>); blank = date only. Env: STORAGE_PREFIX")
    args = parser.parse_args()

    if not args.in_dir.exists():
        sys.exit(f"Input directory does not exist: {args.in_dir}")

    # Object key = <base prefix>/<date layout>/<file>; either part may be empty.
    full_prefix = _combine_prefix(args.prefix, _layout_prefix(args.layout))
    try:
        run_upload_multi(args.provider, args.dest, args.in_dir,
                         prefix=full_prefix,
                         endpoint_url=args.endpoint_url, region=args.region)
    except RuntimeError as exc:
        sys.exit(ui.redact(exc))


if __name__ == "__main__":
    main()
