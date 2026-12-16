"""Issued statements must survive later contract changes and missing sources."""
from datetime import date, datetime
from io import BytesIO
import json
from pathlib import Path
import sqlite3

from openpyxl import load_workbook
import pytest
from sqlalchemy import event

from app import db
from app.models import Contract, Statement, StatementItem, StatementSnapshot, Transaction
from app.services.contract_service import ContractService
from app.services.statement_service import StatementService
from app.services.statement_snapshot import SnapshotError, statement_groups
from app.services.transaction_service import TransactionService
from migrate_statement_snapshots import backfill
from test_statement_flow import _create_contract_with_transaction


def _excel(client, number):
    """Read the downloaded workbook, including numeric subtotal/total cells."""
    result = client.get(f"/statement/{number}/export")
    assert result.status_code == 200
    with result:
        workbook = load_workbook(BytesIO(result.data), data_only=True)
        values = list(workbook.active.values)
        workbook.close()
    assert values[-1][0] == "合计："
    return values


def _issue(owner, **kwargs):
    """Generate a 50-unit shipment on a contract with an original total of 100."""
    contract = _create_contract_with_transaction(owner)
    result = StatementService.create_statement(company_name=contract.company_name, **kwargs)
    return contract, result["statement"].statement_no


def test_partial_statement_retains_original_rows_after_edit_and_delete(
        app, client, login, base_data):
    """A quantity correction and deletion must not change a past statement."""
    login(base_data["superadmin_id"])
    with app.app_context():
        c, no = _issue(base_data["owner_user_id"])
        tx = c.transactions[0]
        cid, tid = c.id, tx.id
        original_no = c.contract_no
        assert Statement.query.one().statement_total == 50
    assert '50.00' in client.get('/statement/list').text
    before = _excel(client, no)
    assert before[-1][8] == 50
    assert [row[8] for row in before if '小计' in str(row[0])] == [50]
    with app.app_context():
        tx = db.session.get(Transaction, tid)
        c = db.session.get(Contract, cid)
        tx.quantity = 6
        tx.delivery_date = date(2026, 8, 19)
        tx.product_name = "Revised Product"
        c.actual_received_value = 75
        c.company_name = "Revised Company"
        c.contract_no = "NEW-NUMBER"
        c.manager = "New Manager"
        db.session.commit()
        revised = StatementService.create_statement(company_name=tx.company_name)["statement"]
        assert revised.statement_total == 60
        new_no = revised.statement_no
    assert _excel(client, no) == before
    assert _excel(client, new_no)[-1][8] == 60
    with app.app_context():
        TransactionService.delete_transaction(tid)
        ContractService.delete_contract(cid)
    html = client.get(f"/statement/{no}")
    assert html.status_code == 200
    assert original_no in html.text and "Revised" not in html.text
    assert "2026-04-01" in html.text and "Statement Product" in html.text
    assert "本期发货金额（含税）" in html.text and "100.00" not in html.text
    assert html.text.count("50.00") >= 4
    assert _excel(client, no) == before
    with app.app_context():
        assert StatementService.delete_statement(no)
        assert StatementSnapshot.query.count() == 1
    assert _excel(client, new_no)[-1][8] == 60


def test_filtered_period_uses_only_selected_rows_and_frozen_contract_date(
        app, client, login, base_data):
    """Removing a source contract or changing its date must not change reprints."""
    login(base_data["superadmin_id"])
    with app.app_context():
        c = _create_contract_with_transaction(base_data["owner_user_id"])
        c.created_at = datetime(2026, 1, 6)
        c.actual_received_value = 85
        db.session.commit()
        ContractService.add_transaction(c.id, dict(
            contract_product_id=c.contract_products[0].id, quantity=5, price_with_tax=10,
            unit="pcs", handler="Test", delivery_date="2026-05-01"))
        partial = StatementService.create_statement(end_date=date(2026, 4, 30))["statement"]
        assert partial.statement_total == 50 and partial.record_count == 1
        dated = StatementService.create_statement(
            date_filter_mode="contract_created_at", end_date=date(2026, 1, 31))["statement"]
        no = dated.statement_no
        assert dated.statement_total == 100 and dated.record_count == 2
        c.created_at = datetime(2026, 2, 20)
        db.session.commit()
        ContractService.delete_contract(c.id)
    html = client.get(f"/statement/{no}").text
    assert "2026-01-06" in html and "2026-02-20" not in html
    assert "截至 2026-01-31" in html and "截至 2026-01-31" in client.get("/statement/list").text
    exported = _excel(client, no)
    assert [r[1] for r in exported if type(r[0]) is int] == ["2026-01-06"] * 2
    assert any("截至 2026-01-31" in str(r[0]) for r in exported)
    assert exported[-1][8] == 100


def test_unlinked_shipments_are_grouped_by_customer_and_included_once(
        app, client, login, base_data):
    """Keep standalone shipments, including cent amounts, separate by customer."""
    login(base_data["superadmin_id"])
    with app.app_context():
        _create_contract_with_transaction(base_data["owner_user_id"])
        for name, price in (("Standalone A", 0.1), ("Standalone B", 0.2),
                            ("Standalone A", 0.2)):
            TransactionService.create_transaction(dict(
                company_name=name, product_code="L", quantity=1, unit="pcs",
                price_with_tax=price, delivery_date=date(2026, 4, 1)))
        st = StatementService.create_statement()["statement"]
        no = st.statement_no
        assert st.record_count == 4 and st.statement_total == 50.5
    html = client.get(f"/statement/{no}")
    assert html.status_code == 200 and html.text.count("无合同关联") == 2
    assert "Standalone A" in html.text and "Standalone B" in html.text
    assert "50.50" in html.text
    exported = _excel(client, no)
    assert [row[8] for row in exported if "小计" in str(row[0])] == [50, 0.3, 0.2]
    assert exported[-1][8] == 50.5


def test_no_silent_recalculation_after_snapshot_loss(app, client, login, base_data):
    """Reject invalid archives even if a live shipment is available."""
    login(base_data["superadmin_id"])
    with app.app_context():
        _, no = _issue(base_data["owner_user_id"])
        snap = StatementSnapshot.query.one()
        data = json.loads(snap.rows_json)
        data[0]["amount_cents"] += 1
        snap.rows_json = json.dumps(data)
        db.session.commit()
    for endpoint in (f"/statement/{no}", f"/statement/{no}/export"):
        response = client.get(endpoint)
        assert response.status_code == 302
        assert "/statement/list" in response.location


def test_archive_failure_rolls_back_creation(app, base_data):
    """The header, source links and snapshot are a single commit."""
    with app.app_context():
        c = _create_contract_with_transaction(base_data["owner_user_id"])

        def fail(*args):
            raise RuntimeError("simulated snapshot failure")

        event.listen(StatementSnapshot, 'before_insert', fail)
        try:
            with pytest.raises(RuntimeError):
                StatementService.create_statement(company_name=c.company_name)
        finally:
            event.remove(StatementSnapshot, 'before_insert', fail)
        assert Statement.query.count() == StatementItem.query.count() == 0
        assert StatementSnapshot.query.count() == 0


def test_migration_recovers_original_rows_and_never_overwrites(app, base_data, tmp_path):
    """Check dry run, conflicting history, trusted backup, and repeat execution."""
    with app.app_context():
        c, no = _issue(base_data["owner_user_id"])
        tx_id = c.transactions[0].id
        db.session.delete(StatementSnapshot.query.one())
        db.session.commit()
        database = Path(db.engine.url.database)
        backup = tmp_path / "prior.db"
        with sqlite3.connect(database) as src, sqlite3.connect(backup) as dest:
            src.backup(dest)
        tx = db.session.get(Transaction, tx_id)
        tx.quantity = 6
        db.session.commit()
        db.session.remove()
        with pytest.raises(SnapshotError):
            backfill(database, [], apply=True)
        backfill(database, [backup])
        assert StatementSnapshot.query.count() == 0
        db.session.remove()
        assert backfill(database, [backup], apply=True)[no].startswith("backup/")
        assert backfill(database, [], apply=True)[no] == "already archived"
        result = StatementService.get_statement_by_no(no)
        assert result["transactions"][0].quantity == 5
        assert statement_groups(result["transactions"])[0]["subtotal"] == result["statement"].statement_total == 50
        assert db.session.get(Transaction, tx_id).quantity == 6


def test_migration_rejects_reused_number_and_is_atomic(app, base_data, tmp_path):
    """A later mismatch must leave earlier statements untouched too."""
    with app.app_context():
        c, _ = _issue(base_data["owner_user_id"])
        st = StatementService.create_statement(company_name=c.company_name)["statement"]
        database = Path(db.engine.url.database)
        restored = tmp_path / "other.db"
        StatementSnapshot.query.delete()
        db.session.commit()
        with sqlite3.connect(database) as src, sqlite3.connect(restored) as dest:
            src.backup(dest)
            dest.execute("UPDATE statements SET created_at='2020-01-01' WHERE id=?", (st.id,))
        st.statement_total = 60
        db.session.commit()
        with sqlite3.connect(restored) as changed:
            changed.execute("UPDATE statements SET statement_total=60 WHERE id=?", (st.id,))
            changed.execute("UPDATE transactions SET total_price_with_tax=60")
        db.session.remove()
        with pytest.raises(SnapshotError):
            backfill(database, [restored], apply=True)
        assert StatementSnapshot.query.count() == 0
