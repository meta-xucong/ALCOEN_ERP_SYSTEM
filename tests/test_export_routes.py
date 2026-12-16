"""Export and backup route tests."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
import sqlite3
import zipfile

from openpyxl import load_workbook

from app.services.contract_service import ContractService


def test_contract_export_delivery_note_redirects_when_no_transactions(app, client, login, base_data):
    """Export delivery note should redirect when contract has no transactions."""
    with app.app_context():
        contract = ContractService.create_contract(
            {
                "contract_no": "EXPORT-NO-TX",
                "company_name": "Export Corp",
                "owner": "Sales - Owner",
                "department": "Sales",
                "manager": "Sales Owner",
                "created_by_id": base_data["owner_user_id"],
            },
            [
                {
                    "product_code": "EX-001",
                    "product_name": "Export Product",
                    "product_model": "E1",
                    "product_type": "TypeE",
                    "quantity": 5,
                    "unit": "pcs",
                    "price": 10,
                    "remark": "",
                }
            ],
        )
        contract_id = contract.id

    login(base_data["superadmin_id"])
    resp = client.get(f"/contract/{contract_id}/export-delivery-note", follow_redirects=False)
    assert resp.status_code == 302
    assert f"/contract/{contract_id}" in resp.headers.get("Location", "")


def test_contract_print_delivery_note_renders_when_transactions_exist(app, client, login, base_data):
    """Printable delivery note page should render with print/export actions."""
    with app.app_context():
        contract = ContractService.create_contract(
            {
                "contract_no": "EXPORT-PRINT-TX",
                "company_name": "Export Corp",
                "owner": "Sales - Owner",
                "department": "Sales",
                "manager": "Sales Owner",
                "created_by_id": base_data["owner_user_id"],
            },
            [
                {
                    "product_code": "EX-PRINT-001",
                    "product_name": "Export Product",
                    "product_model": "E1",
                    "product_type": "TypeE",
                    "quantity": 5,
                    "unit": "pcs",
                    "price": 10,
                    "remark": "",
                }
            ],
        )
        cp = contract.contract_products[0]
        ContractService.add_transaction(
            contract.id,
            {
                "contract_product_id": cp.id,
                "quantity": 5,
                "unit": "pcs",
                "price_with_tax": 10,
                "handler": "Logistics A",
                "delivery_date": "2026-04-09",
                "invoice_date": "",
                "remark": "ready to print",
            },
            is_new=True,
        )
        contract_id = contract.id

    login(base_data["superadmin_id"])
    resp = client.get(f"/contract/{contract_id}/print-delivery-note?autoprint=0", follow_redirects=False)

    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "window.print()" in html
    assert f"/contract/{contract_id}/export-delivery-note" in html


def test_delivery_note_defaults_to_latest_batch_without_losing_history(
    app, client, login, base_data
):
    """Print/export should use the latest batch while preserving old transactions."""
    from app.models import Contract, Transaction

    with app.app_context():
        contract = ContractService.create_contract(
            {
                "contract_no": "EXPORT-BATCH-TX",
                "company_name": "Export Corp",
                "owner": "Sales - Owner",
                "department": "Sales",
                "manager": "Sales Owner",
                "created_by_id": base_data["owner_user_id"],
            },
            [
                {
                    "product_code": "EX-BATCH-001",
                    "product_name": "Export Product",
                    "product_model": "E1",
                    "product_type": "TypeE",
                    "quantity": 20,
                    "unit": "pcs",
                    "price": 10,
                    "remark": "",
                }
            ],
        )
        cp = contract.contract_products[0]
        ContractService.add_transaction(
            contract.id,
            {
                "contract_product_id": cp.id,
                "quantity": 5,
                "unit": "pcs",
                "price_with_tax": 10,
                "handler": "Logistics A",
                "delivery_date": "2026-04-08",
                "invoice_date": "",
                "remark": "old batch",
                "delivery_batch_no": "BATCH-OLD",
            },
            is_new=True,
        )
        ContractService.add_transaction(
            contract.id,
            {
                "contract_product_id": cp.id,
                "quantity": 3,
                "unit": "pcs",
                "price_with_tax": 10,
                "handler": "Logistics B",
                "delivery_date": "2026-04-09",
                "invoice_date": "",
                "remark": "new batch",
                "delivery_batch_no": "BATCH-NEW",
            },
            is_new=True,
        )
        contract_id = contract.id

        all_transactions = Transaction.query.filter_by(contract_id=contract_id).all()
        assert len(all_transactions) == 2

    login(base_data["superadmin_id"])
    print_response = client.get(
        f"/contract/{contract_id}/print-delivery-note?autoprint=0",
        follow_redirects=False,
    )
    assert print_response.status_code == 200
    html = print_response.get_data(as_text=True)
    assert "new batch" in html
    assert "old batch" not in html

    export_response = client.get(
        f"/contract/{contract_id}/export-delivery-note",
        follow_redirects=False,
    )
    assert export_response.status_code == 200
    workbook = load_workbook(BytesIO(export_response.data), read_only=True, data_only=True)
    values = [
        value
        for row in workbook.active.iter_rows(values_only=True)
        for value in row
        if value is not None
    ]
    workbook.close()
    assert "new batch" in values
    assert "old batch" not in values


def test_contract_detail_has_direct_print_and_export_actions(app, client, login, base_data):
    """Contract detail should expose direct print and export actions for delivery notes."""
    with app.app_context():
        contract = ContractService.create_contract(
            {
                "contract_no": "EXPORT-DETAIL-TX",
                "company_name": "Export Corp",
                "owner": "Sales - Owner",
                "department": "Sales",
                "manager": "Sales Owner",
                "created_by_id": base_data["owner_user_id"],
            },
            [
                {
                    "product_code": "EX-DETAIL-001",
                    "product_name": "Export Product",
                    "product_model": "E1",
                    "product_type": "TypeE",
                    "quantity": 5,
                    "unit": "pcs",
                    "price": 10,
                    "remark": "",
                }
            ],
        )
        cp = contract.contract_products[0]
        ContractService.add_transaction(
            contract.id,
            {
                "contract_product_id": cp.id,
                "quantity": 5,
                "unit": "pcs",
                "price_with_tax": 10,
                "handler": "Logistics A",
                "delivery_date": "2026-04-09",
                "invoice_date": "",
                "remark": "ready to print",
            },
            is_new=True,
        )
        contract_id = contract.id

    login(base_data["superadmin_id"])
    resp = client.get(f"/contract/{contract_id}", follow_redirects=False)

    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "openDeliveryNotePrint(" in html
    assert f"/contract/{contract_id}/print-delivery-note" in html
    assert f"/contract/{contract_id}/export-delivery-note" in html


def test_backup_download_returns_zip(app, client, login, base_data, tmp_path, monkeypatch):
    """Backup download should produce a zip payload for authorized users."""
    import app.routes.backup as backup_routes

    data_dir = tmp_path / "data"
    uploads_dir = tmp_path / "uploads"
    exports_dir = tmp_path / "exports"
    backup_dir = tmp_path / "backups"
    for d in (data_dir, uploads_dir, exports_dir, backup_dir):
        d.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(data_dir / "erp.db") as connection:
        connection.execute("CREATE TABLE test_data (value TEXT)")
        connection.execute("INSERT INTO test_data VALUES ('snapshot')")
    (uploads_dir / "sample.txt").write_text("upload", encoding="utf-8")
    (exports_dir / "report.xlsx").write_text("export", encoding="utf-8")

    monkeypatch.setattr(backup_routes, "get_data_directory", lambda: str(data_dir))
    monkeypatch.setattr(backup_routes, "get_uploads_directory", lambda: str(uploads_dir))
    monkeypatch.setattr(backup_routes, "get_exports_directory", lambda: str(exports_dir))
    monkeypatch.setattr(backup_routes, "get_backup_directory", lambda: str(backup_dir))

    login(base_data["superadmin_id"])
    resp = client.get("/backup/download", follow_redirects=False)

    assert resp.status_code == 200
    assert "application/zip" in resp.headers.get("Content-Type", "")
    with zipfile.ZipFile(BytesIO(resp.data)) as archive:
        assert archive.testzip() is None
        assert archive.read("static/uploads/sample.txt") == b"upload"
        assert archive.read("exports/report.xlsx") == b"export"
        restored = tmp_path / "restored.db"
        restored.write_bytes(archive.read("data/erp.db"))
    with sqlite3.connect(restored) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert connection.execute("SELECT value FROM test_data").fetchone() == ("snapshot",)
    assert not list(backup_dir.glob("*.tmp"))
    assert not list(backup_dir.glob("erp_backup_*.zip"))


def test_interrupted_backup_download_removes_temporary_file(app, client, login, base_data, tmp_path, monkeypatch):
    import app.routes.backup as backup_routes

    data, uploads, exports, backups = [tmp_path / name for name in ('data', 'uploads', 'exports', 'backups')]
    for directory in (data, uploads, exports, backups):
        directory.mkdir()
    with sqlite3.connect(data / 'erp.db') as connection:
        connection.execute('CREATE TABLE example (id INTEGER)')
    (uploads / 'large.bin').write_bytes(bytes(range(256)) * 10000)
    for name, path in [('get_data_directory', data), ('get_uploads_directory', uploads),
                       ('get_exports_directory', exports), ('get_backup_directory', backups)]:
        monkeypatch.setattr(backup_routes, name, lambda path=path: str(path))
    login(base_data['superadmin_id'])
    response = client.get('/backup/download', buffered=False)
    assert response.status_code == 200
    response.close()
    assert not list(backups.glob('*.tmp'))
