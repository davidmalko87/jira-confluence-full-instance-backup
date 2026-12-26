"""Offline tests for backup.upload — target parsing, backend registry, layout.

Includes an offline live-verify of the 'local' storage backend (no cloud SDK,
no network): it must create the directory and leave no probe residue. The cloud
backends run against fake SDK modules that record what they are called with; the
names and keyword arguments follow the SDKs' published signatures.
"""
import shutil
import sys
import types
from datetime import datetime, timezone

import pytest

from backup import archive, upload


def test_backends_registry():
    assert set(upload.BACKENDS) == {"gcs", "s3", "azure", "local"}


def test_parse_targets_single():
    assert upload.parse_targets("local", "./backups") == [("local", "./backups")]


def test_parse_targets_multi_aligned():
    assert upload.parse_targets("gcs,s3", "bucketA,bucketB") == [
        ("gcs", "bucketA"), ("s3", "bucketB")]


def test_parse_targets_no_provider_raises():
    with pytest.raises(RuntimeError, match="no storage provider"):
        upload.parse_targets("", "bucket")


def test_parse_targets_count_mismatch_raises():
    with pytest.raises(RuntimeError, match="mismatch"):
        upload.parse_targets("gcs,s3", "only-one")


def test_parse_targets_unknown_provider_raises():
    with pytest.raises(RuntimeError, match="unknown provider"):
        upload.parse_targets("dropbox", "bucket")


@pytest.mark.parametrize("layout,fmt", [
    ("year", "%Y"),
    ("year-month", "%Y/%m"),
    ("year-month-day", "%Y/%m/%d"),
])
def test_layout_prefix_known(layout, fmt):
    assert upload._layout_prefix(layout) == datetime.now(timezone.utc).strftime(fmt)


def test_layout_prefix_flat_is_empty():
    assert upload._layout_prefix("flat") == ""


def test_layout_prefix_unknown_falls_back_to_year_month():
    assert upload._layout_prefix("bogus") == datetime.now(timezone.utc).strftime("%Y/%m")


def test_local_backend_writable_no_residue(tmp_path):
    dest = tmp_path / "store"
    ok, msg = upload.test_storage("local", str(dest))
    assert ok is True
    assert "writable" in msg
    assert dest.is_dir()
    assert list(dest.iterdir()) == []        # probe file written then removed


def test_test_storage_unknown_provider():
    ok, msg = upload.test_storage("dropbox", "bucket")
    assert ok is False
    assert "unknown provider" in msg


def test_combine_prefix_with_base():
    assert upload._combine_prefix("my-org-backups", "2026/06") == "my-org-backups/2026/06"


def test_combine_prefix_without_base():
    assert upload._combine_prefix("", "2026/06") == "2026/06"


def test_combine_prefix_strips_surrounding_slashes():
    assert upload._combine_prefix("/team/backups/", "2026/06") == "team/backups/2026/06"


def test_combine_prefix_base_only_flat_layout():
    assert upload._combine_prefix("my-org-backups", "") == "my-org-backups"


# ---- the backends, with fake SDKs ----

def _module(name, **attributes):
    module = types.ModuleType(name)
    vars(module).update(attributes)
    return module


@pytest.fixture
def calls(monkeypatch):
    """Install fake cloud SDKs; returns the dict of what the backends passed to them."""
    seen = {}

    class Blob:
        chunk_size = None

        def upload_from_filename(self, filename, **kwargs):
            seen["gcs"] = kwargs

    class Bucket:
        def blob(self, key):
            seen["key"] = key
            return Blob()

    class Client:
        def bucket(self, name):
            return Bucket()

    class S3:
        def upload_file(self, filename, bucket, key):
            seen["s3"] = (bucket, key)

    class AzureBlob:
        def upload_blob(self, data, **kwargs):
            seen["upload_blob"] = kwargs

    class BlobServiceClient:
        @classmethod
        def from_connection_string(cls, conn_str, credential=None, **kwargs):
            seen["azure"] = {"conn_str": conn_str, **kwargs}
            return cls()

        def get_blob_client(self, container, blob):
            return AzureBlob()

    retry = _module("google.cloud.storage.retry", DEFAULT_RETRY="DEFAULT_RETRY")
    storage = _module("google.cloud.storage", Client=Client, retry=retry)
    blob = _module("azure.storage.blob", BlobServiceClient=BlobServiceClient)
    for module in (_module("google"), _module("google.cloud", storage=storage), storage, retry,
                   _module("google_crc32c", implementation="c"),
                   _module("boto3", client=lambda *a, **k: S3()),
                   _module("azure"), _module("azure.storage", blob=blob), blob):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    return seen


@pytest.fixture
def archives(tmp_path, make_export):
    """An ./archive with one archive and its manifest."""
    out, path = tmp_path / "out", tmp_path / "archive"
    out.mkdir()
    (out / "jira-2026-12-25.zip").write_bytes(make_export())
    archive.run_archive(out, path, level=0)
    return path


@pytest.mark.parametrize("implementation,checksum", [("c", "crc32c"), ("python", "md5")])
def test_gcs_checks_and_retries_with_every_sdk_version(calls, archives, implementation, checksum):
    sys.modules["google_crc32c"].implementation = implementation
    upload.run_upload("gcs", "bucket", archives, prefix="2026/12")
    assert calls["gcs"] == {"timeout": 600, "checksum": checksum, "retry": "DEFAULT_RETRY"}
    assert calls["key"] == "2026/12/jira-2026-12-25.manifest.json"


def test_azure_grows_its_blocks_for_large_archives(calls, archives, monkeypatch):
    monkeypatch.setenv("AZURE_STORAGE_CONNECTION_STRING", "FAKE")
    upload.run_upload("azure", "container", archives)
    assert calls["azure"] == {"conn_str": "FAKE", "max_block_size": 4 * 1024 ** 2}
    assert calls["upload_blob"] == {"overwrite": True, "max_concurrency": 4}


@pytest.mark.parametrize("gib", [0, 1, 195, 196, 400, 1000])
def test_azure_block_count_stays_within_the_limit(gib):
    size = gib * 1024 ** 3 + 1
    block = upload._azure_block_size(size)
    assert block % 1024 ** 2 == 0 and block >= 4 * 1024 ** 2
    assert -(-size // block) <= 50_000


@pytest.mark.parametrize("provider,module", [("gcs", "google.cloud"), ("s3", "boto3"),
                                             ("azure", "azure.storage.blob")])
def test_missing_sdk_is_an_ordinary_error(calls, archives, tmp_path, monkeypatch, provider, module):
    # sys.exit() here skipped the other targets and the failure notification.
    monkeypatch.setitem(sys.modules, module, None)
    monkeypatch.setenv("AZURE_STORAGE_CONNECTION_STRING", "FAKE")
    ok, msg = upload.test_storage(provider, "bucket")
    assert ok is False and f"the {provider} SDK isn't installed" in msg
    store = tmp_path / "nas"
    with pytest.raises(RuntimeError, match="1 of 2 upload target"):
        upload.run_upload_multi(f"{provider},local", f"bucket,{store}", archives, prefix="2026/12")
    assert sorted(p.name for p in store.rglob("*.*")) == [
        "jira-2026-12-25.7z", "jira-2026-12-25.manifest.json"]


def test_azure_without_connection_string_says_so(calls):
    ok, msg = upload.test_storage("azure", "container")
    assert ok is False
    assert "AZURE_STORAGE_CONNECTION_STRING" in msg and "SDK" not in msg


def test_failing_target_does_not_stop_the_next(calls, archives, tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        raise PermissionError("403 Forbidden")
    monkeypatch.setitem(upload.BACKENDS, "s3", refuse)
    with pytest.raises(RuntimeError, match="403 Forbidden"):
        upload.run_upload_multi("s3,local", f"bucket,{tmp_path / 'nas'}", archives)
    stored = tmp_path / "nas" / "jira-2026-12-25.7z"
    assert stored.read_bytes() == (archives / "jira-2026-12-25.7z").read_bytes()


def test_interrupted_local_copy_leaves_no_archive(archives, tmp_path, monkeypatch):
    def cut(src, dst, **kwargs):
        with open(dst, "wb") as f:
            f.write(b"7z")
        raise OSError("the network path was not found")
    monkeypatch.setattr(shutil, "copy2", cut)
    with pytest.raises(OSError):
        upload.run_upload("local", str(tmp_path / "nas"), archives)
    assert [p for p in (tmp_path / "nas").rglob("*") if p.is_file()] == []


def test_unfinished_archive_is_not_uploaded(archives, tmp_path, capsys):
    # What a killed run of 1.3.3 left in ./archive was shipped like a backup.
    (archives / "jira-2026-12-18.7z").write_bytes(b"7z\xbc\xaf\x27\x1c" + bytes(200))
    upload.run_upload("local", str(tmp_path / "nas"), archives)
    assert sorted(p.name for p in (tmp_path / "nas").iterdir()) == [
        "jira-2026-12-25.7z", "jira-2026-12-25.manifest.json"]
    assert "jira-2026-12-18.7z" in capsys.readouterr().out
    (archives / "jira-2026-12-25.7z").unlink()
    with pytest.raises(RuntimeError, match="No finished .7z"):
        upload.run_upload("local", str(tmp_path / "nas"), archives)


def test_two_connection_tests_at_once(monkeypatch):
    # The probe file was named by the second: one test deleted the file of the other.
    used = []

    def backend(dest, src, key, **kwargs):
        used.append(src)
        if len(used) == 1:
            assert upload.test_storage("gcs", "bucket")[0]
        assert src.read_text(encoding="utf-8")
        return 1
    monkeypatch.setitem(upload.BACKENDS, "gcs", backend)
    assert upload.test_storage("gcs", "bucket")[0]
    assert len(set(used)) == 2 and not any(p.exists() for p in used)


def test_upload_without_archives_is_an_error(tmp_path):
    with pytest.raises(RuntimeError, match="No finished .7z"):
        upload.run_upload("local", str(tmp_path / "nas"), tmp_path)
