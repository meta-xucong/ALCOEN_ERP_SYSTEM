"""Backup safety checks, using small temporary databases and files."""
import os
import io
import sqlite3
from collections import namedtuple

import pytest

from app.services import backup_service as service


@pytest.fixture
def directories(tmp_path):
    backup, data, uploads, exports = [tmp_path / name for name in ('backup', 'data', 'uploads', 'exports')]
    for path in (backup, data, uploads, exports):
        path.mkdir()
    with sqlite3.connect(data / 'erp.db') as connection:
        connection.execute('CREATE TABLE example (value TEXT)')
        connection.execute("INSERT INTO example VALUES ('ok')")
    (uploads / 'file.txt').write_text('file')
    return backup, data, uploads, exports


def test_disk_reserve_refuses_backup_without_leaving_files(directories, monkeypatch):
    disk = namedtuple('usage', 'total used free')
    monkeypatch.setattr(service.shutil, 'disk_usage', lambda _: disk(100, 99, 1))
    with pytest.raises(service.BackupError, match='磁盘空间不足'):
        service.create_download(*directories)
    assert not list(directories[0].glob('*.tmp'))


def test_only_one_download_and_stale_files_are_removed(directories):
    backup = directories[0]
    stale = backup / '.erp_download_orphan.tmp'
    stale.write_text('orphan')
    retained = backup / 'erp_backup_old.zip'
    retained.write_text('retained')
    archive, lock = service.create_download(*directories)
    try:
        assert not stale.exists()
        assert retained.read_text() == 'retained'
        with pytest.raises(service.BackupError, match='已有备份'):
            service.create_download(*directories)
    finally:
        os.unlink(archive)
        lock.close()
    archive, lock = service.create_download(*directories)
    os.unlink(archive)
    lock.close()


def test_failure_removes_partial_files_and_releases_lock(directories, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError('simulated failure')
    original = service.zipfile.ZipFile.write
    monkeypatch.setattr(service.zipfile.ZipFile, 'write', fail)
    with pytest.raises(OSError, match='simulated failure'):
        service.create_download(*directories)
    assert not list(directories[0].glob('*.tmp'))
    monkeypatch.setattr(service.zipfile.ZipFile, 'write', original)
    archive, lock = service.create_download(*directories)
    os.unlink(archive)
    lock.close()


def test_writer_stops_when_reserve_is_exhausted(directories, monkeypatch):
    disk = namedtuple('usage', 'total used free')
    monkeypatch.setattr(service.shutil, 'disk_usage', lambda _: disk(100, 99, 1))
    with pytest.raises(service.BackupError, match='磁盘可用空间不足'):
        service.GuardedWriter(io.BytesIO(), directories[0]).write(b'data')
