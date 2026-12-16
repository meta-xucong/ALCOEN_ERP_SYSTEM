"""Backup rotation with disposable local data. No production paths or cron changes."""
from contextlib import closing, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from ops import erp_monthly_cleanup as cleanup


class RetentionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        owner = patch.object(cleanup, 'OWNER', self.root.stat().st_uid)
        owner.start()
        self.addCleanup(owner.stop)
        self.db = self.root / 'fixture.db'
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                CREATE TABLE contracts(id INTEGER);
                INSERT INTO contracts VALUES (1);
                CREATE TABLE contract_images(filepath TEXT);
                INSERT INTO contract_images VALUES ('uploads/fixture.png');
                CREATE TABLE contract_files(contract_id INTEGER, filepath TEXT);
                INSERT INTO contract_files VALUES (1, 'doc.pdf');
                CREATE TABLE qc_inspection_records(report_file_path TEXT);
                INSERT INTO qc_inspection_records VALUES ('reports/check.pdf');
            """)
        self.archives = [self.new_zip(i) for i in range(1, 6)]
        self.snapshots = []
        for i in range(1, 8):
            path = self.root / f'pre_deploy_2025010{i}_010000_test'
            path.mkdir()
            (path / 'erp.db').write_bytes(self.db.read_bytes())
            os.utime(path, (i * 10000, i * 10000))
            self.snapshots.append(path)

    def new_zip(self, i, missing=None):
        path = self.root / f'erp_backup_2025010{i}_010000.zip'
        with zipfile.ZipFile(path, 'w') as z:
            z.write(self.db, 'data/erp.db')
            for member in ['README.txt', 'static/uploads/fixture.png',
                           'static/uploads/contract_documents/1/doc.pdf',
                           'static/uploads/qc/1/reports/check.pdf']:
                if member != missing:
                    z.writestr(member, 'fixture')
        os.utime(path, (i * 10000, i * 10000))
        return path

    def rotate(self, apply=True):
        with redirect_stdout(StringIO()):
            cleanup.retain(self.root, {self.archives[0].name}, apply)

    def assert_unchanged(self):
        self.assertTrue(all(p.is_file() for p in self.archives))
        self.assertTrue(all((p / 'erp.db').is_file() for p in self.snapshots))

    def test_preview_apply_repeat_and_exclusions(self):
        pinned = self.new_zip(6)
        pinned.with_name(pinned.name + '.keep').touch()
        mixed = self.root / 'pre_deploy_20240101_mixed'
        mixed.mkdir()
        (mixed / 'config.py').write_text('keep')
        self.rotate(apply=False)
        self.assert_unchanged()
        self.rotate()
        self.rotate()
        self.assertEqual([p.exists() for p in self.archives], [True, False, True, True, True])
        self.assertEqual([p.exists() for p in self.snapshots], [False, False] + [True] * 5)
        self.assertTrue(pinned.exists())
        self.assertEqual((mixed / 'config.py').read_text(), 'keep')
        self.assertTrue(self.db.exists())

    def test_missing_attachment_cancels_both_groups(self):
        for member in ['static/uploads/fixture.png', 'static/uploads/contract_documents/1/doc.pdf',
                       'static/uploads/qc/1/reports/check.pdf']:
            with self.subTest(member=member):
                self.new_zip(5, missing=member)
                with self.assertRaises(RuntimeError):
                    self.rotate()
                self.assert_unchanged()

    def test_bad_snapshot_cancels_both_groups(self):
        (self.snapshots[-1] / 'erp.db').write_bytes(b'invalid')
        with self.assertRaises(sqlite3.DatabaseError):
            self.rotate()
        self.assert_unchanged()

    def test_newest_corrupt_zip_cancels_both_groups(self):
        self.archives[-1].write_bytes(b'invalid')
        with self.assertRaises(zipfile.BadZipFile):
            self.rotate()
        self.assert_unchanged()

    def test_insufficient_valid_snapshots_stops_deletion(self):
        for path in self.snapshots[:3]:
            path.with_name(path.name + '.keep').touch()
        with self.assertRaises(RuntimeError):
            self.rotate()
        self.assert_unchanged()

    def test_linked_target_stops_deletion(self):
        os.link(self.archives[1], self.root / 'linked.zip')
        with self.assertRaises(RuntimeError):
            self.rotate()
        self.assert_unchanged()
