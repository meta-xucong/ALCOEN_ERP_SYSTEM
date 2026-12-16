"""Add the workflow evidence table only. Existing orders and stock remain unchanged."""
import argparse
from pathlib import Path
import sqlite3

from sqlalchemy import create_engine
from app.models import QualityRevision


def migrate(database: Path) -> None:
    """Create and verify the table inside one transaction on an existing ERP database."""
    uri = database.resolve(strict=True).as_uri() + '?mode=rw'
    engine = create_engine('sqlite://', creator=lambda: sqlite3.connect(uri, uri=True, timeout=15))
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql('BEGIN IMMEDIATE')
            for name in ('qc_work_orders', 'assembly_orders', 'research_batches'):
                conn.exec_driver_sql(f'SELECT id FROM {name} LIMIT 0')
            QualityRevision.__table__.create(conn, checkfirst=True)
            cols = [r[1] for r in conn.exec_driver_sql('PRAGMA table_info(quality_revisions)')]
            if cols != list(QualityRevision.__table__.columns.keys()):
                raise RuntimeError('归档表结构不一致，已停止迁移')
    finally:
        engine.dispose()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, required=True)
    migrate(parser.parse_args().database)
    print('quality_revisions verified')
