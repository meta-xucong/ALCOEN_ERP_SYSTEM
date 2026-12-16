"""Migrate only unambiguous legacy exemptions and re-evaluate plans without moving records."""
import sqlite3

import pytest

from migrate_contract_rules import COLUMNS, upgrade


def test_upgrade_keeps_history_and_is_idempotent():
    db = sqlite3.connect(':memory:')
    db.executescript("""
        CREATE TABLE contracts(id, total_value, actual_received_value, delivery_status, payment_status, status);
        CREATE TABLE payment_records(contract_id, payment_amount, invoice_amount, invoice_date);
        CREATE TABLE contract_products(id, contract_id, product_code, quantity);
        CREATE TABLE transactions(contract_id, contract_product_id, product_code, quantity, invoice_date);
        INSERT INTO contracts VALUES
          (1,100,0,'completed','completed','completed'),(2,100,100,'completed','completed','completed'),
          (3,100,0,'completed','completed','completed'),(4,100,0,'completed','completed','completed'),
          (5,100,0,'completed','completed','completed'),(6,100,100,'completed','completed','completed');
        INSERT INTO payment_records VALUES (1,0,0,'2024-04-01'), (2,0,0,NULL), (2,100,0,NULL),
          (3,0,0,NULL), (3,10,NULL,NULL), (4,0,0,NULL), (6,10,100,NULL);
        INSERT INTO contract_products VALUES (1,1,'AX',10),(2,2,'AX',10),(3,2,'AX',10),
          (4,3,'AX',10),(5,4,'AX',10),(6,5,'AX',10),(7,6,'BX',10);
        INSERT INTO transactions VALUES (1,1,'AX',10,NULL),(2,2,'AX',10,NULL),(2,2,'AX',10,NULL),
          (3,4,'AX',10,NULL),(4,5,'AX',10,'2024-05-01'),(5,NULL,'AX',10,NULL),(6,7,'BX',10,NULL);
    """)
    evidence = ['payment_records', 'transactions', 'contract_products']

    def original():
        return [db.execute(f'SELECT * FROM {table}').fetchall() for table in evidence]

    before = original()
    assert upgrade(db) == 4
    assert COLUMNS.keys() <= {row[1] for row in db.execute('PRAGMA table_info(contracts)')}
    assert db.execute('SELECT payment_waived, invoice_waived FROM contracts ORDER BY id').fetchall() == [
        (1, 1), (0, 0), (0, 0), (0, 0), (0, 0), (0, 0)
    ]
    assert db.execute('SELECT delivery_status,payment_status,status FROM contracts ORDER BY id').fetchall() == [
        ('completed', 'not_required', 'completed'), ('partial', 'completed', 'pending'),
        ('completed', 'completed', 'completed'), ('completed', 'completed', 'completed'),
        ('partial', 'completed', 'pending'), ('completed', 'partial', 'pending')
    ]
    db.execute("UPDATE contracts SET payment_waived=0,payment_waiver_reason=NULL WHERE id=1")
    db.commit()
    assert upgrade(db) == 0
    assert db.execute('SELECT payment_waived, invoice_waived FROM contracts WHERE id=1').fetchone() == (0, 1)
    assert original() == before
    db.close()


def test_upgrade_rolls_back_partial_schema_on_failure():
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE contracts(id)')
    with pytest.raises(sqlite3.OperationalError):
        upgrade(db)
    assert [row[1] for row in db.execute('PRAGMA table_info(contracts)')] == ['id']
    db.close()
