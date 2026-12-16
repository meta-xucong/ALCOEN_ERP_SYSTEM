"""Data loss regressions for contract, logistics and attachment edits."""
from datetime import date
from io import BytesIO
from pathlib import Path
import re

import pytest
from werkzeug.datastructures import FileStorage

from app import db
from app.models import Contract, ContractFile, ContractImage, ContractProduct, PaymentRecord, Transaction
from app.services.contract_service import ContractService
from test_contract_edit_flow import _base_edit_form, _create_contract


@pytest.fixture()
def opened(app, client, login, base_data, tmp_path, monkeypatch):
    """Render an edit page and keep a copy of the exact submitted version."""
    monkeypatch.setattr(app, "static_folder", str(tmp_path / "static"))
    login(base_data["superadmin_id"])
    with app.app_context():
        contract, product = _create_contract(base_data["owner_user_id"])
        url = f"/contract/{contract.id}/edit"
        data = dict(_base_edit_form(contract, product), transaction_count="0", payment_count="0")
    data["edit_version"] = version(client, url)
    return url, data, Path(app.static_folder)


def version(client, url):
    """Read the version as returned to an actual editor."""
    page = client.get(url)
    assert page.status_code == 200
    return re.search(r'name="edit_version" value="([^"]+)"', page.text)[1]


def test_stale_form_and_unversioned_posts_cannot_replace_payment(client, opened):
    """Changes in a child row alone must invalidate a previously loaded page."""
    url, data, _ = opened
    c = Contract.query.one()
    db.session.add(PaymentRecord(contract_id=c.id, company_name=c.company_name,
                                 payment_amount=80, invoice_amount=80))
    db.session.commit()
    for token in (data["edit_version"], ""):
        response = client.post(url, data=dict(data, edit_version=token, company_name="Wrong"))
        assert response.status_code == 409
    db.session.expire_all()
    assert Contract.query.one().company_name == data["company_name"]
    assert PaymentRecord.query.one().invoice_amount == 80


def test_only_explicit_removals_count(client, opened):
    """Omitting a product or a payment is not permission to delete it."""
    url, data, _ = opened
    c = Contract.query.one()
    product = ContractService.add_contract_product(c.id, dict(
        product_code="P2", product_type="T", product_name="P", price=7, quantity=1))
    payment = ContractService.add_payment_record(c.id, dict(payment_amount=80))
    pid, rid = product.id, payment.id
    data["edit_version"] = version(client, url)
    assert client.post(url, data=data).status_code == 302
    db.session.expire_all()
    assert ContractProduct.query.count() == 2
    assert PaymentRecord.query.count() == 1
    assert Contract.query.one().total_value == 1007
    data.update(edit_version=version(client, url), deleted_product_ids=str(pid),
                deleted_payment_ids=str(rid))
    assert client.post(url, data=data).status_code == 302
    db.session.expire_all()
    assert ContractProduct.query.count() == 1
    assert PaymentRecord.query.count() == 0
    assert Contract.query.one().total_value == 1000


@pytest.mark.parametrize("amount", [None, 0])
def test_existing_invoice_date_survives_unrelated_save(client, opened, amount):
    """A historical invoice date without a positive amount must survive a round trip."""
    url, data, _ = opened
    c = Contract.query.one()
    p = PaymentRecord(contract_id=c.id, company_name=c.company_name, payment_amount=100,
                      invoice_amount=amount, invoice_date=date(2026, 4, 23))
    db.session.add(p)
    db.session.commit()
    data.update(edit_version=version(client, url), payment_count="1", payment_0_id=str(p.id),
                payment_0_amount="100", payment_0_invoice_amount="" if amount is None else "0",
                payment_0_invoice_date="", payment_0_remark="updated")
    assert client.post(url, data=data).status_code == 302
    db.session.expire_all()
    assert PaymentRecord.query.one().invoice_date == date(2026, 4, 23)
    assert Contract.query.one().get_invoice_summary()["status"] == "partial"
    data.update(edit_version=version(client, url), payment_0_clear_invoice_date="1")
    assert client.post(url, data=data).status_code == 302
    db.session.expire_all()
    assert PaymentRecord.query.one().invoice_date is None


def test_write_failure_rolls_back_all_rows_and_files(client, opened, monkeypatch):
    """Fail after a partial file write and a previous successful attachment."""
    url, data, root = opened
    original = FileStorage.save

    def write_then_fail(self, dst, *args, **kwargs):
        """Simulate failure during the second file write."""
        original(self, dst, *args, **kwargs)
        if self.filename == "fail.pdf":
            raise OSError("simulated write failure")

    monkeypatch.setattr(FileStorage, "save", write_then_fail)
    data.update(company_name="Wrong", product_0_quantity="70", payment_count="1",
                payment_0_amount="12", transaction_count="1",
                transaction_0_contract_product_id=data["product_0_code"],
                transaction_0_quantity="1", transaction_0_handler="A",
                transaction_0_delivery_date="2026-12-11",
                images=(BytesIO(b"first"), "one.jpg"),
                contract_documents=(BytesIO(b"second"), "fail.pdf"))
    result = client.post(url, data=data, headers={"X-Requested-With": "XMLHttpRequest"})
    assert result.status_code >= 400 and not result.json["success"]
    db.session.expire_all()
    assert Contract.query.one().company_name == "Acme Corp"
    assert ContractProduct.query.one().quantity == 100
    assert PaymentRecord.query.count() == Transaction.query.count() == 0
    assert ContractFile.query.count() == ContractImage.query.count() == 0
    assert not [p for p in root.rglob("*") if p.is_file()]


def test_new_contract_bad_document_rolls_back(client, opened):
    """A retry after an unsupported extension should not hit a duplicate contract."""
    _, data, _ = opened
    data.update(contract_no="NEW-A", contract_documents=(BytesIO(b"unsupported"), "bad.xyz"))
    result = client.post("/contract/new", data=data, headers={"X-Requested-With": "XMLHttpRequest"})
    assert result.status_code == 400 and "bad.xyz" in result.json["error"]
    assert Contract.query.filter_by(contract_no="NEW-A").first() is None
    data.pop("contract_documents")
    assert client.post("/contract/new", data=data).status_code == 302
    assert Contract.query.filter_by(contract_no="NEW-A").count() == 1


def test_unique_paths_and_no_replayed_save(client, opened):
    """Two Chinese names, two attachments and a repeated submission."""
    url, data, root = opened
    result = client.post(url, data=dict(data, images=(BytesIO(b"img"), "照片.webp"),
                         contract_documents=[(BytesIO(b"1"), "甲.pdf"), (BytesIO(b"2"), "乙.pdf")]),
                         headers={"X-Requested-With": "XMLHttpRequest"})
    assert result.status_code == 200 and result.json["success"]
    assert client.post(url, data=data).status_code == 409
    image = ContractImage.query.one()
    assert image.filepath.endswith(".webp") and (root / image.filepath).read_bytes() == b"img"
    docs = ContractFile.query.order_by(ContractFile.id).all()
    assert [doc.filename for doc in docs] == ["甲.pdf", "乙.pdf"]
    assert all(doc.filepath.endswith(".pdf") for doc in docs)
    assert [client.get(f"/contract/{d.contract_id}/file/{d.id}/download").data
            for d in docs] == [b"1", b"2"]


def test_shared_and_failed_attachment_removals(client, opened):
    """Do not remove files on failure or while another row still references them."""
    url, data, root = opened
    cid = Contract.query.one().id
    path = root / "uploads" / "contract_documents" / str(cid) / "shared.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"original")
    for _ in range(2):
        db.session.add(ContractFile(contract_id=cid, filename="legacy.pdf", filepath=path.name,
                                    file_type="pdf", file_size=8))
    db.session.commit()
    for remaining in (1, 0):
        data.update(edit_version=version(client, url),
                    deleted_document_ids=str(ContractFile.query.first().id))
        fail = client.post(url, data=dict(data, images=(BytesIO(b""), "empty.jpg")),
                           headers={"X-Requested-With": "XMLHttpRequest"})
        assert fail.status_code == 400
        assert ContractFile.query.count() == remaining + 1
        assert path.read_bytes() == b"original"
        assert client.post(url, data=data).status_code == 302
        assert ContractFile.query.count() == remaining
        assert path.exists() == bool(remaining)


def test_real_concurrent_writers(app, base_data, opened):
    """Separate sessions post the same version together, exactly one can commit."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    url, form, _ = opened
    start = Barrier(2)

    def submit(label):
        """Use a distinct SQLAlchemy session and SQLite connection per request."""
        with app.test_client() as worker:
            with worker.session_transaction() as session:
                session["user_id"] = base_data["superadmin_id"]
            start.wait(timeout=10)
            response = worker.post(url, data=dict(form, company_name=label,
                                                  payment_count="1", payment_0_amount="30"),
                                   headers={"X-Requested-With": "XMLHttpRequest"})
            return response.status_code, label

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = sorted(pool.map(submit, ("First", "Second")))
    assert [code for code, _ in results] == [200, 409]
    db.session.expire_all()
    assert Contract.query.one().company_name == results[0][1]
    assert PaymentRecord.query.one().payment_amount == 30


def test_commit_failure_preserves_old_image(client, opened, monkeypatch):
    """An unsuccessful SQL commit must not replace a referenced file."""
    url, data, root = opened
    assert client.post(url, data=dict(data, images=(BytesIO(b"old"), "old.png"))).status_code == 302
    img = ContractImage.query.one()
    old_path = root / img.filepath
    data.update(edit_version=version(client, url), deleted_image_ids=str(img.id),
                images=(BytesIO(b"new"), "new.png"))

    def fail_commit():
        """Simulate failure after the file write."""
        raise RuntimeError("commit failed")

    monkeypatch.setattr(db.session, "commit", fail_commit)
    result = client.post(url, data=data, headers={"X-Requested-With": "XMLHttpRequest"})
    assert result.status_code == 500
    assert ContractImage.query.one().filepath == old_path.relative_to(root).as_posix()
    assert old_path.read_bytes() == b"old"
    assert [p for p in root.rglob("*") if p.is_file()] == [old_path]


def test_logistics_edit_sees_contract_changes(client, login, opened):
    """A normal edit invalidates previously opened logistics forms too."""
    from app.models import Role, User

    url, data, _ = opened
    role = Role(name="Logistics", code="logistics_manager",
                permissions='["contract_view","contract_edit_delivery"]', level=40)
    db.session.add(role)
    db.session.flush()
    user = User(username="dispatch", password_hash="x", role_id=role.id, is_active=True,
                is_superadmin=False, require_password_change=False)
    db.session.add(user)
    db.session.commit()
    login(user.id)
    url = url.replace("/edit", "/logistics-edit")
    old = version(client, url)
    c = Contract.query.one()
    c.company_name = "Another office"
    db.session.commit()
    assert client.post(url, data={"edit_version": old}).status_code == 409
    assert client.post(url, data={"edit_version": version(client, url),
                                  "images": (BytesIO(b"photo"), "物流.jpg")}).status_code == 302
    assert ContractImage.query.count() == 1
