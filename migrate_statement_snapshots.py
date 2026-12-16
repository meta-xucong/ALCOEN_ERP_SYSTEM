"""Archive legacy shipment statements without changing their original headers.

Run once before enabling the new views. Pass --source repeatedly, oldest
trusted database first. Without --apply the complete operation is rolled back.
Example: python migrate_statement_snapshots.py --database data/erp.db --source backup/erp.db
"""
import argparse
import sqlite3
from contextlib import ExitStack
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, joinedload, load_only

from app.models import Contract, Statement, StatementItem, StatementSnapshot, Transaction
from app.services.statement_snapshot import (
    SnapshotError, StatementLine, cents, make_snapshot, read_snapshot,
)


def _engine(path: Path, *, readonly: bool):
    """Do not create missing databases, and never write to a supplied backup."""
    uri = path.resolve(strict=True).as_uri() + ('?mode=ro' if readonly else '?mode=rw')
    return create_engine('sqlite://', creator=lambda: sqlite3.connect(uri, uri=True, timeout=15))


def _identity(session: Session, statement: Statement):
    """Guard against a statement number having been reused after deletion."""
    header = session.execute(select(
        Statement.statement_no, Statement.created_at, Statement.company_name,
        Statement.record_count, Statement.statement_total,
    ).where(Statement.id == statement.id)).first()
    if (not header or header.statement_no != statement.statement_no
            or header.created_at != statement.created_at
            or header.company_name != statement.company_name
            or header.record_count != statement.record_count
            or cents(header.statement_total) != cents(statement.statement_total)):
        return None
    return session.execute(select(
        StatementItem.display_seq, StatementItem.transaction_id,
    ).where(StatementItem.statement_id == statement.id)
        .order_by(StatementItem.display_seq)).all()


def _capture(session: Session, statement_id: int) -> list[StatementLine]:
    """Query only the columns present in both older and current ERP databases."""
    query = (select(Transaction).join(StatementItem, StatementItem.transaction_id == Transaction.id)
             .where(StatementItem.statement_id == statement_id)
             .order_by(StatementItem.display_seq)
             .options(load_only(
                 Transaction.id, Transaction.company_name, Transaction.contract_id,
                 Transaction.contract_no, Transaction.delivery_date, Transaction.product_code,
                 Transaction.product_name, Transaction.product_model, Transaction.quantity,
                 Transaction.unit, Transaction.price_with_tax, Transaction.total_price_with_tax,
             ), joinedload(Transaction.contract).load_only(
                 Contract.contract_no, Contract.company_name, Contract.created_at,
                 Contract.department, Contract.manager,
             )))
    return [StatementLine.capture(tx) for tx in session.scalars(query)]


def backfill(database: Path, sources: list[Path], *, apply: bool = False) -> dict:
    """Verify all statements and commit all missing snapshots together, or none."""
    with ExitStack() as stack:
        candidates = []
        for path in sources:
            engine = _engine(path, readonly=True)
            stack.callback(engine.dispose)
            reader = stack.enter_context(Session(engine))
            if reader.connection().exec_driver_sql('PRAGMA quick_check').scalar() != 'ok':
                raise SnapshotError(f'备份校验失败 {path.name}')
            candidates.append((f'backup/{path.parent.name}/{path.name}', reader))

        engine = _engine(database, readonly=False)
        stack.callback(engine.dispose)
        connection = stack.enter_context(engine.connect())
        connection.exec_driver_sql('BEGIN IMMEDIATE' if apply else 'BEGIN')
        StatementSnapshot.__table__.create(connection, checkfirst=True)
        session = stack.enter_context(Session(bind=connection))
        candidates.append(('migration/current', session))
        report = {}
        for statement in session.scalars(select(Statement).order_by(Statement.id)).all():
            number = statement.statement_no
            if statement.snapshot is not None:
                read_snapshot(statement)
                report[number] = 'already archived'
                continue
            original = _identity(session, statement)
            if not original or len(original) != statement.record_count:
                raise SnapshotError(f'{number} 原明细关联不完整，已停止归档。')
            for source, reader in candidates:
                if reader is not session and _identity(reader, statement) != original:
                    continue
                rows = _capture(reader, statement.id)
                try:
                    snapshot = make_snapshot(statement, rows, source)
                except SnapshotError:
                    continue
                statement.snapshot = snapshot
                report[number] = source
                break
            else:
                raise SnapshotError(f'{number} 未找到与原始笔数及总额一致的明细，已停止归档。')
        session.flush()
        session.expire_all()
        for statement in session.scalars(select(Statement)):
            read_snapshot(statement)
        if apply:
            connection.commit()
        else:
            connection.rollback()
        return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--source', type=Path, action='append', default=[])
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    results = backfill(args.database, args.source, apply=args.apply)
    for number, source in results.items():
        print(number, source)
    print('verified', len(results), 'applied' if args.apply else 'dry-run')
