"""Upgrade pre-existing SQLite contracts once, without rewriting evidence or historical dates."""
import argparse
from contextlib import closing
from pathlib import Path
import sqlite3


COLUMNS = {
    'payment_waived': 'BOOLEAN NOT NULL DEFAULT 0',
    'invoice_waived': 'BOOLEAN NOT NULL DEFAULT 0',
    'payment_waiver_reason': 'TEXT',
    'invoice_waiver_reason': 'TEXT',
}


def upgrade(conn):
    """Use a dedicated connection. Re-check after locking for concurrent worker starts."""
    def columns():
        return {row[1] for row in conn.execute('PRAGMA table_info(contracts)')}

    if COLUMNS.keys() <= columns():
        return 0
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        existing = columns()
        if not existing:
            raise ValueError('未找到合同表，请确认数据库路径。')
        if COLUMNS.keys() <= existing:
            return 0
        for name, definition in COLUMNS.items():
            if name not in existing:
                conn.execute(f'ALTER TABLE contracts ADD COLUMN {name} {definition}')

        # Only convert unambiguous legacy exemptions on the first introduction of both flags.
        if not existing.intersection({'payment_waived', 'invoice_waived'}):
            reason = '历史合同迁移：约定应收为零，原回款和开票记录均标记为零'
            conn.execute("""
                UPDATE contracts AS c
                SET payment_waived=1, invoice_waived=1,
                    payment_waiver_reason=?, invoice_waiver_reason=?
                WHERE COALESCE(c.actual_received_value, c.total_value)=0
                AND EXISTS (SELECT 1 FROM payment_records p WHERE p.contract_id=c.id
                            AND p.payment_amount=0 AND p.invoice_amount=0)
                AND NOT EXISTS (SELECT 1 FROM payment_records p WHERE p.contract_id=c.id
                                AND (p.payment_amount>0 OR p.invoice_amount>0
                                     OR (p.invoice_date IS NOT NULL AND
                                         (p.invoice_amount IS NOT 0 OR p.payment_amount IS NOT 0))))
                AND NOT EXISTS (SELECT 1 FROM transactions t WHERE t.contract_id=c.id
                                AND t.invoice_date IS NOT NULL)
            """, (reason, reason))

        # Derive only the three cached statuses. Never move shipments between identical products.
        rows = conn.execute("""
            WITH sent AS (
                SELECT contract_id, contract_product_id, product_code, SUM(quantity) qty
                FROM transactions WHERE quantity>0 GROUP BY contract_id, contract_product_id, product_code
            ), matched AS (
                SELECT cp.contract_id, MIN(CASE WHEN cp.quantity>0 AND ROUND(cp.quantity, 2)=ROUND(s.qty, 2)
                                                THEN 1 ELSE 0 END) exact
                FROM contract_products cp LEFT JOIN sent s ON s.contract_id=cp.contract_id
                  AND s.contract_product_id=cp.id AND cp.product_code=s.product_code GROUP BY cp.contract_id
            ), shipments AS (
                SELECT t.contract_id, MIN(CASE WHEN t.quantity>0 AND cp.id IS NOT NULL THEN 1 ELSE 0 END) valid
                FROM transactions t LEFT JOIN contract_products cp ON t.contract_product_id=cp.id
                  AND t.contract_id=cp.contract_id AND t.product_code=cp.product_code GROUP BY t.contract_id
            ), paid AS (
                SELECT contract_id, SUM(payment_amount) amount FROM payment_records GROUP BY contract_id
            )
            SELECT c.id,c.delivery_status,c.payment_status,c.status,
                CASE WHEN m.exact AND s.valid THEN 'completed'
                     WHEN s.contract_id IS NOT NULL THEN 'partial' ELSE 'pending' END,
                CASE WHEN c.payment_waived THEN 'not_required'
                     WHEN ROUND(COALESCE(p.amount,0),2)>=ROUND(COALESCE(c.actual_received_value,c.total_value,0),2)
                         THEN 'completed'
                     WHEN p.amount>0 THEN 'partial' ELSE 'pending' END
            FROM contracts c LEFT JOIN matched m ON m.contract_id=c.id
            LEFT JOIN shipments s ON s.contract_id=c.id LEFT JOIN paid p ON p.contract_id=c.id
        """).fetchall()
        changes = []
        for cid, old_d, old_p, old_s, delivery, payment in rows:
            done = delivery == 'completed' and payment in ('completed', 'not_required')
            status = 'completed' if done else 'pending'
            if (delivery, payment, status) != (old_d, old_p, old_s):
                changes.append((delivery, payment, status, cid))
        conn.executemany(
            'UPDATE contracts SET delivery_status=?, payment_status=?, status=? WHERE id=?', changes
        )
        if not COLUMNS.keys() <= columns():
            raise RuntimeError('合同字段升级未完成')
        return len(changes)


def migrate(path):
    uri = Path(path).resolve().as_uri() + '?mode=rw'
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as conn:
        changed = upgrade(conn)
        print(f'合同字段核验通过，更新状态 {changed} 份')
        return changed


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', required=True)
    migrate(parser.parse_args().database)
