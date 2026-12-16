"""Create bounded, temporary downloads without copying a live SQLite file."""
import os
import shutil
import sqlite3
import tempfile
import zipfile
from pathlib import Path

# Leave space for Nginx's buffered download as well as normal ERP writes.
MIN_FREE_BYTES = 2 * 1024 ** 3
CHECK_INTERVAL_BYTES = 8 * 1024 ** 2
TEMP_PREFIX = '.erp_download_'


class BackupError(Exception):
    """An expected backup failure that can be shown to the operator."""


class BackupLock:
    """A process-wide, nonblocking lock shared by all Gunicorn workers."""

    def __init__(self, directory):
        self.file = open(Path(directory) / '.erp_backup.lock', 'a+b')
        try:
            if os.name == 'nt':
                import msvcrt
                self.file.seek(0)
                if not self.file.read(1):
                    self.file.write(b'0')
                    self.file.flush()
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.file.close()
            raise BackupError('已有备份正在生成或下载，请稍后重试。') from exc

    def close(self):
        if self.file.closed:
            return
        if os.name == 'nt':
            import msvcrt
            self.file.seek(0)
            msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
        self.file.close()


class GuardedWriter:
    """Stop writing if other disk activity consumes the safety reserve."""

    def __init__(self, file, directory):
        self.file, self.directory, self.since_check = file, directory, CHECK_INTERVAL_BYTES

    def write(self, data):
        if self.since_check >= CHECK_INTERVAL_BYTES:
            if shutil.disk_usage(self.directory).free < MIN_FREE_BYTES:
                raise BackupError('磁盘可用空间不足，备份已停止。')
            self.since_check = 0
        written = self.file.write(data)
        self.since_check += written
        return written

    def __getattr__(self, name):
        return getattr(self.file, name)


def _source_files(roots):
    for prefix, directory in roots:
        def raise_walk_error(error):
            raise error

        for parent, dirs, files in os.walk(directory, followlinks=False, onerror=raise_walk_error):
            if any((Path(parent) / name).is_symlink() for name in dirs):
                raise BackupError('备份目录中存在符号链接，请联系管理员检查。')
            for name in files:
                path = Path(parent) / name
                if path.is_symlink():
                    raise BackupError('备份目录中存在符号链接，请联系管理员检查。')
                relative = path.relative_to(directory).as_posix()
                yield path, f'{prefix}/{relative}'


def _remove_stale_files(directory):
    # Called only while holding the exclusive lock; never touch retained ZIPs.
    for path in Path(directory).iterdir():
        if path.name.startswith(TEMP_PREFIX) and path.name.endswith('.tmp') and path.is_file() and not path.is_symlink():
            path.unlink()


def create_download(backup_dir, data_dir, uploads_dir, exports_dir):
    """Return (archive path, lock); the caller must delete it and close the lock."""
    lock = BackupLock(backup_dir)
    paths = []
    try:
        _remove_stale_files(backup_dir)
        roots = [('data', Path(data_dir)), ('static/uploads', Path(uploads_dir)), ('exports', Path(exports_dir))]
        files = list(_source_files(roots))
        database = Path(data_dir) / 'erp.db'
        if not database.is_file():
            raise BackupError('找不到 ERP 数据库，无法创建备份。')
        total = sum(path.stat().st_size for path, _ in files)
        required = total + database.stat().st_size + MIN_FREE_BYTES
        if shutil.disk_usage(backup_dir).free < required:
            raise BackupError('磁盘空间不足：请先释放空间，再创建备份。')

        snapshot_fd, snapshot = tempfile.mkstemp(prefix=TEMP_PREFIX, suffix='.tmp', dir=backup_dir)
        os.close(snapshot_fd)
        paths.append(snapshot)
        source = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=30)
        try:
            target = sqlite3.connect(snapshot)
            try:
                source.backup(target)
                if target.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                    raise BackupError('数据库检查失败，备份已停止。')
            finally:
                target.close()
        finally:
            source.close()

        fd, archive = tempfile.mkstemp(prefix=TEMP_PREFIX, suffix='.tmp', dir=backup_dir)
        paths.append(archive)
        with os.fdopen(fd, 'w+b') as raw:
            with zipfile.ZipFile(GuardedWriter(raw, backup_dir), 'w', zipfile.ZIP_DEFLATED,
                                 compresslevel=1, allowZip64=True) as z:
                for path, name in files:
                    if name in {'data/erp.db', 'data/erp.db-wal', 'data/erp.db-shm', 'data/erp.db-journal'}:
                        continue
                    z.write(path, name)
                z.write(snapshot, 'data/erp.db')
                z.writestr('README.txt', 'ERP 系统备份：包含数据库快照、上传文件和导出文件。恢复前请先备份当前数据。\n')
        os.unlink(snapshot)
        paths.remove(snapshot)
        return archive, lock
    except BaseException:
        for path in paths:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
        lock.close()
        raise
