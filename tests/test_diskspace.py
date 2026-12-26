"""Offline tests for backup.diskspace — refuse what cannot fit, warn when it gets tight."""
import collections

import pytest

from backup import diskspace

MB = 1024 * 1024


@pytest.fixture
def free(monkeypatch):
    """Pretend that the disk has this many MB free: free(300)."""
    usage = collections.namedtuple("usage", "total used free")

    def set_free(megabytes):
        monkeypatch.setattr("shutil.disk_usage", lambda path: usage(0, 0, megabytes * MB))
    return set_free


@pytest.mark.parametrize("megabytes,needed,warns", [
    (10_000, 1_000, False),      # plenty
    (1_500, 1_000, True),        # fits, but archive and upload need room too
    (400, 0, True),              # size unknown and below the floor
    (600, 0, False),
])
def test_warns_when_space_is_tight(tmp_path, free, capsys, megabytes, needed, warns):
    free(megabytes)
    diskspace.precheck(tmp_path, needed * MB)
    assert ("Low disk space" in capsys.readouterr().out) is warns


def test_refuses_what_cannot_fit(tmp_path, free):
    free(500)
    with pytest.raises(RuntimeError, match="need ~1000 MB, only 500 MB free"):
        diskspace.precheck(tmp_path, 1000 * MB)


@pytest.mark.parametrize("floor,warns", [("2000", True), ("100", False), ("lots", False)])
def test_floor_is_configurable(tmp_path, free, capsys, monkeypatch, floor, warns):
    monkeypatch.setenv("MIN_FREE_DISK_MB", floor)
    free(600)
    diskspace.precheck(tmp_path)
    assert ("Low disk space" in capsys.readouterr().out) is warns


def test_unreadable_disk_does_not_block_the_backup(tmp_path, monkeypatch):
    def fail(path):
        raise OSError("no such device")
    monkeypatch.setattr("shutil.disk_usage", fail)
    diskspace.precheck(tmp_path, 1000 * MB)
