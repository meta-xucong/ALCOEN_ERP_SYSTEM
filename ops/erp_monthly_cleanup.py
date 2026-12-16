"""ERP backup retention. No arguments = check only. Run once per month via cron."""
from contextlib import closing
from pathlib import Path
import argparse
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import zipfile

ROOT = Path('/opt/alcoen-erp/ALCOEN_ERP_SYSTEM/backups')
ZIP = re.compile(r'erp_(?:backup|verified)_\d{8}_\d{6}\.zip')
DEPLOY = re.compile(r'(?:codex_)?pre_deploy_\d{8}(?:_[A-Za-z0-9_-]+)?')
OLD_DB = re.compile(r'erp\.db\.pre_?deploy_\d{8}_\d{6}\.bak')
# The scheduled job runs as root. Tests use temporary files only.
OWNER = 0


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def identity(path):
    s = path.lstat()
    regular = stat.S_ISREG(s.st_mode) and s.st_nlink == 1
    require((regular or stat.S_ISDIR(s.st_mode)) and s.st_uid == OWNER and
            path.resolve(strict=True) == path and not os.path.ismount(path),
            'unexpected owner, link or type: ' + path.name)
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def inventory(root, tracked):
    groups = [[], []]
    state = {}
    for path in root.iterdir():
        name = path.name
        if name in tracked or os.path.lexists(root / (name + '.keep')):
            continue
        if ZIP.fullmatch(name) or OLD_DB.fullmatch(name):
            files = [path]
            group = 0 if ZIP.fullmatch(name) else 1
        elif DEPLOY.fullmatch(name):
            identity(path)
            require(path.is_dir(), 'unexpected file: ' + name)
            files = sorted(path.iterdir())
            if files != [path / 'erp.db']:
                print('skip nonstandard bundle', name)
                continue
            group = 1
        else:
            continue
        state[path] = (identity(path), {f: identity(f) for f in files})
        require(all(f.is_file() for f in files), 'unexpected nested directory')
        groups[group].append(path)
    for group in groups:
        group.sort(key=lambda p: (state[p][0][3], p.name), reverse=True)
    return groups, state


def check_db(db, members=None):
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro&immutable=1', uri=True)) as c:
        c.execute('PRAGMA trusted_schema=OFF')
        require(c.execute('PRAGMA integrity_check').fetchall() == [('ok',)], 'database integrity')
        require(c.execute('SELECT 1 FROM contracts LIMIT 1').fetchone(), 'empty contract database')
        if members is None:
            return
        required = {'static/' + row[0] for row in c.execute('SELECT filepath FROM contract_images')}
        required.update('static/uploads/contract_documents/%s/%s' % row for row in
                        c.execute('SELECT contract_id, filepath FROM contract_files'))
        require(required <= members, 'contract attachments missing')
        # QC, assembly and research file paths are stored relative to each order.
        tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        for table in tables:
            if not re.fullmatch(r'(?:qc|assembly|research)_[a-z_]+', table):
                continue
            for field in ('file_path', 'report_file_path'):
                if field in {r[1] for r in c.execute('PRAGMA table_info(' + table + ')')}:
                    for value, in c.execute('SELECT ' + field + ' FROM ' + table):
                        if value:
                            require(any(n.endswith('/' + value) for n in members),
                                    'attachment missing in ' + table)


def check_zip(path):
    with zipfile.ZipFile(path) as z, tempfile.TemporaryDirectory() as td:
        members = {i.filename for i in z.infolist() if i.file_size}
        require({'README.txt', 'data/erp.db'} <= members and
                len(z.namelist()) == len(set(z.namelist())), 'incomplete or duplicate entries')
        require(z.testzip() is None, 'archive checksum failed')
        db = Path(td) / 'erp.db'
        with z.open('data/erp.db') as src, db.open('xb') as out:
            shutil.copyfileobj(src, out)
        check_db(db, members)


def retain(root, tracked, apply):
    groups, state = inventory(root, tracked)
    full, deploy = groups
    remove = full[3:] + deploy[5:]
    print('full=%d deployment=%d planned=%d' % (len(full), len(deploy), len(remove)), flush=True)
    if not remove:
        return
    require(len(full) >= 3 and len(deploy) >= 5, 'insufficient restore points')
    for path in full[:3]:
        check_zip(path)
        print('verified', path.name, flush=True)
    for path in deploy[:5]:
        check_db(path / 'erp.db' if path.is_dir() else path)
        print('verified', path.name, flush=True)
    require(inventory(root, tracked) == (groups, state), 'backup inventory changed; aborting')
    size = sum(sum(s[2] for s in state[p][1].values()) for p in remove)
    print('bytes=%d mode=%s' % (size, 'apply' if apply else 'preview'), flush=True)
    for path in reversed(remove):
        if apply:
            require(identity(path) == state[path][0], 'backup changed; aborting')
            require(not os.path.lexists(root / (path.name + '.keep')), 'backup pinned; aborting')
            for f, original in state[path][1].items():
                require(identity(f) == original, 'file changed; aborting')
                f.unlink()
            if path not in state[path][1]:
                path.rmdir()
        print('removed' if apply else 'would remove', path.name, flush=True)


if __name__ == '__main__':
    import fcntl

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    identity(ROOT)
    tracked = subprocess.check_output(['/usr/bin/git', 'ls-files', '-z', '--', 'backups'],
                                      cwd=ROOT.parent).decode().strip('\0')
    protected = {p.split('/')[1] for p in tracked.split('\0') if p}
    lock_path = ROOT / '.erp_backup.lock'
    with os.fdopen(os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), 'r+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        retain(ROOT, protected, args.apply)
