"""Protect edits to a contract and all of its dependent rows."""
import hashlib
import json
from pathlib import Path
from uuid import uuid4

from flask import current_app
from sqlalchemy import inspect

from app import db
from app.models import Contract, ContractFile, ContractImage


class StaleEdit(ValueError):
    """An edit was based on a different database state."""


def edit_version(record) -> str:
    """Fingerprint the values rendered in the form, including child-only writes."""
    def values(obj):
        return [getattr(obj, col.key) for col in inspect(obj).mapper.column_attrs]

    snapshot = [values(record)]
    if isinstance(record, Contract):
        for rows in (record.contract_products, record.transactions, record.payment_records,
                     record.images, record.contract_files):
            snapshot.append([values(row) for row in sorted(rows, key=lambda row: row.id)])
    encoded = json.dumps(snapshot, default=str, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def require_current_version(record, submitted: str) -> None:
    """Serialize the read/compare/write sequence across all SQLite workers."""
    if not submitted:
        raise StaleEdit('此页面缺少版本信息，未保存。请打开最新版后核对再提交。')
    connection = db.session.connection()
    if connection.dialect.name == 'sqlite':
        # SQLAlchemy autobegin does not itself start a SQLite transaction on SELECT.
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql('BEGIN IMMEDIATE')
    key = inspect(record).identity[0]
    db.session.expire_all()
    current = db.session.get(type(record), key, populate_existing=True, with_for_update=True)
    if current is None or edit_version(current) != submitted:
        raise StaleEdit('其他人或其他页面已修改这条记录。本次未保存，请打开最新版核对后再录入。')


class ContractAttachments:
    """Track only this request's files until the database transaction succeeds."""

    IMAGES = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}
    DOCUMENTS = IMAGES | {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.bmp'}

    def __init__(self):
        self.created = []
        self.removed = set()
        self.root = Path(current_app.static_folder).resolve()

    @staticmethod
    def _cleanup(paths) -> None:
        """A cleanup failure must never turn a successful commit into a reported failure."""
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                current_app.logger.exception('合同附件清理失败 %s', path)

    def rollback(self) -> None:
        """Undo only the new files, never the original attachments."""
        db.session.rollback()
        self._cleanup(self.created)
        self.created.clear()

    def commit(self) -> None:
        """Keep existing files intact until all references are committed."""
        db.session.commit()
        self.created.clear()
        self._cleanup(self.removed)

    def add(self, contract: Contract, files: list, *, images: bool) -> None:
        """Write to an exclusive new path before publishing the reference on commit."""
        folder = 'contracts' if images else 'contract_documents'
        directory = self.root / 'uploads' / folder / str(contract.id)
        count = 0
        for upload in files:
            if not upload.filename:
                continue
            original = Path(upload.filename.replace('\\', '/')).name
            suffix = Path(original).suffix.lower()
            if suffix not in (self.IMAGES if images else self.DOCUMENTS):
                raise ValueError(f'不支持的附件格式「{original}」，请重新选择文件。')
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f'{uuid4().hex}{suffix}'
            with path.open('xb') as target:
                self.created.append(path)
                upload.save(target)
                size = target.tell()
                if not size:
                    raise ValueError(f'附件「{original}」为空，请重新选择文件。')
            if images:
                row = ContractImage(contract_id=contract.id, filename=original,
                                    filepath=path.relative_to(self.root).as_posix(),
                                    file_type=upload.content_type)
            else:
                row = ContractFile(contract_id=contract.id, filename=original,
                                   filepath=path.name, file_type=suffix[1:], file_size=size)
            db.session.add(row)
            count += 1
        if count:
            label = '张图片' if images else '个合同文件'
            contract.append_remark(f'上传了 {count} {label}')

    def remove(self, row) -> None:
        """Schedule physical deletion only for the last reference in the expected folder."""
        image = isinstance(row, ContractImage)
        folder = 'contracts' if image else 'contract_documents'
        directory = self.root / 'uploads' / folder / str(row.contract_id)
        path = (self.root if image else directory) / row.filepath
        if (directory.resolve() != directory or path.parent.resolve() != directory
                or path.is_symlink()):
            raise ValueError('附件路径异常，已取消删除。')
        shared = type(row).query.filter_by(filepath=row.filepath)
        if not image:
            shared = shared.filter_by(contract_id=row.contract_id)
        if not shared.filter(type(row).id != row.id).first():
            self.removed.add(path)
        db.session.delete(row)
