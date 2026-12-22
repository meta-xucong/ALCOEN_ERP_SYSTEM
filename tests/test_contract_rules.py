"""Regression tests for independent obligations, reminders and shipment reconciliation."""
import re
from datetime import date

import pytest

from app import db
from app.models import Contract, PaymentRecord, Role, Transaction, User
from app.services.contract_service import ContractService
from test_contract_edit_flow import _base_edit_form, _create_contract, _post_current_edit


@pytest.fixture()
def contract(login, base_data):
    """One 100-unit plan for 1,000, editable by the signed-in administrator."""
    login(base_data["superadmin_id"])
    return _create_contract(base_data["owner_user_id"])[0]


def _ship(contract, quantity, **fields):
    return ContractService.add_transaction(contract.id, dict(
        contract_product_id=contract.contract_products[0].id, quantity=quantity,
        price_with_tax=10, unit="pcs", handler="Dispatch", delivery_date="2026-11-10", **fields,
    ))


def _save(client, contract, *, logistics=False, error=None, **fields):
    action = "logistics-edit" if logistics else "edit"
    data = {} if logistics else _base_edit_form(contract, contract.contract_products[0])
    data.update(fields)
    response = _post_current_edit(
        client, f"/contract/{contract.id}/{action}", data=data,
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert response.status_code == (400 if error else 200), response.text[:500]
    if error:
        assert not response.json["success"] and error in response.json["error"]
    else:
        assert response.json["success"]
    db.session.expire_all()


def _matching(**filters):
    return {c.id for c in ContractService.get_contract_list(**filters).items}


def test_waiver_reasons_validate_current_values_on_create_and_edit(client, contract):
    """A restored value may arrive without an input event to clear a custom error."""
    for path in ("/contract/new", f"/contract/{contract.id}/edit"):
        page = client.get(path)
        assert page.status_code == 200
        assert "reason.setCustomValidity" not in page.text
        for kind in ("payment", "invoice"):
            field = page.text.split(f'name="{kind}_waiver_reason"', 1)[1].split(">", 1)[0]
            pattern = re.search(r'pattern="([^"]+)"', field)[1]
            assert not re.fullmatch(pattern, " \u3000 ")
            assert re.fullmatch(pattern, "测试样品")

    fields = dict(payment_waived="1", invoice_waived="1", payment_waiver_reason="测试样品")
    _save(client, contract, **fields, invoice_waiver_reason="\u3000", error="开票")
    assert not contract.payment_waived and not contract.invoice_waived
    _save(client, contract, **fields, invoice_waiver_reason="免费样品")
    assert contract.payment_waiver_reason == "测试样品"
    assert contract.invoice_waiver_reason == "免费样品"


def test_waive_payment_only_restore_and_keep_audit(client, contract):
    """Waiving payment releases the payment requirement, never the invoice."""
    _ship(contract, 100)
    _save(client, contract, payment_waived="1", payment_waiver_reason="  ", error="原因")
    assert not contract.payment_waived and contract.status == "pending"
    _save(client, contract, payment_waived="1", payment_waiver_reason="  样品免收  ",
          invoice_waived="0")
    assert contract.payment_waived and not contract.invoice_waived
    assert contract.payment_waiver_reason == "样品免收"
    assert "样品免收" in contract.remark and "Super Admin" in contract.remark
    assert contract.payment_status == "not_required" and contract.status == "completed"
    assert contract.follow_ups == ["开票待办"]
    assert _matching(payment_statuses=["not_required"], invoice_statuses=["not_invoiced"],
                     todo="invoice", status="completed") == {contract.id}
    assert not _matching(status="pending", todo="invoice")
    assert not contract.payment_records
    stats = ContractService.get_statistics(contract.id)
    assert stats["target_receivable_value"] == 1000
    assert stats["total_unpaid_value"] == stats["total_paid_value"] == 0
    assert "样品免收" in client.get(f"/contract/{contract.id}").text

    _save(client, contract, payment_waived="0")
    assert not contract.payment_waived and not contract.payment_waiver_reason
    assert contract.payment_status == contract.status == "pending"
    assert not contract.follow_ups and not _matching(todo="invoice")
    assert "样品免收" in contract.remark and "恢复为需要回款" in contract.remark
    assert ContractService.get_statistics(contract.id)["total_unpaid_value"] == 1000


def test_invoice_only_waiver_on_creation_allows_real_receipts(client, contract):
    """An invoice exemption does not hide partial receipts or generate new records."""
    data = _base_edit_form(contract, contract.contract_products[0])
    data.pop("product_0_id")
    data.update(contract_no="NO-INV", invoice_waived="1", invoice_waiver_reason="内部结算",
                payment_waived="0", payment_count="1", payment_0_amount="400")
    response = client.post("/contract/new", data=data, headers={"X-Requested-With": "XMLHttpRequest"})
    assert response.status_code == 200, response.text[:500]
    c = Contract.query.filter_by(contract_no="NO-INV").one()
    assert c.invoice_waived and c.invoice_waiver_reason == "内部结算" and not c.payment_waived
    assert c.payment_status == "partial"
    assert _matching(payment_statuses=["partial"], invoice_statuses=["not_required"]) == {c.id}
    _ship(c, 100)
    assert c.status == "pending" and c.follow_ups == ["回款日期待补"]
    ContractService.add_payment_record(c.id, dict(payment_amount=600, payment_date="2026-11-02"))
    assert c.status == "completed" and c.follow_ups == ["回款日期待补"]
    assert not _matching(todo="invoice")
    with pytest.raises(ValueError, match="开票"):
        ContractService.add_payment_record(c.id, dict(invoice_amount=1))
    assert len(c.payment_records) == 2


def test_exemptions_never_mask_existing_or_submitted_amounts(client, contract):
    """Reject contradictory changes atomically, including changes made on the same form."""
    _save(client, contract, payment_count="1", payment_0_amount="100", payment_waived="1",
          payment_waiver_reason="冲突原因", company_name="Wrong", error="回款")
    assert not contract.payment_records and not contract.payment_waived
    assert contract.company_name == "Acme Corp" and "冲突原因" not in contract.remark
    ContractService.add_payment_record(contract.id, dict(payment_amount=50, invoice_amount=25))
    _save(client, contract, invoice_waived="1", invoice_waiver_reason="冲突原因", error="开票")
    _save(client, contract, payment_waived="1", payment_waiver_reason="冲突原因", error="回款")
    assert not contract.payment_waived and not contract.invoice_waived
    assert contract.payment_status == contract.get_invoice_summary()["status"] == "partial"
    assert PaymentRecord.query.one().payment_amount == 50
    assert PaymentRecord.query.one().invoice_amount == 25
    assert "冲突原因" not in contract.remark


def test_missing_dates_accepted_then_resolved_independently(client, contract):
    """Completion is independent of dates and invoices, each follow-up is filterable."""
    _ship(contract, 100)
    _save(client, contract, payment_count="1", payment_0_amount="1000", payment_0_invoice_amount="10")
    row = PaymentRecord.query.one()
    assert row.payment_date is row.invoice_date is None
    assert contract.status == "completed"
    assert set(contract.follow_ups) == {"回款日期待补", "开票日期待补", "开票待办"}
    assert set(row.status_flags) == {"回款日期待补", "开票日期待补"}
    assert not _matching(todo="invoice_amount")
    for todo in ("payment_date", "invoice_date", "invoice"):
        assert _matching(todo=todo) == {contract.id}
        assert contract.contract_no in client.get(f"/contract/list?status=completed&todo={todo}").text
        assert contract.contract_no not in client.get(f"/contract/list?status=pending&todo={todo}").text

    _save(client, contract, payment_count="1", payment_0_id=str(row.id), payment_0_date="2026-10-05")
    assert row.payment_date == date(2026, 10, 5) and row.invoice_date is None
    assert not _matching(todo="payment_date") and _matching(todo="invoice_date") == {contract.id}
    _save(client, contract, payment_count="1", payment_0_id=str(row.id),
          payment_0_invoice_amount="1000", payment_0_invoice_date="2026-11-15")
    assert row.payment_date == date(2026, 10, 5) and row.invoice_date == date(2026, 11, 15)
    assert row.payment_amount == row.invoice_amount == 1000
    assert contract.status == "completed" and not contract.follow_ups
    assert not _matching(todo="invoice") and not _matching(todo="invoice_date")


def test_legacy_invoice_date_without_amount_survives_and_requires_review(client, contract):
    _ship(contract, 100)
    payment = ContractService.add_payment_record(
        contract.id, dict(payment_amount=1000, payment_date="2026-10-05"))
    payment.invoice_date = date(2026, 10, 8)
    db.session.commit()
    assert set(contract.follow_ups) == {"开票金额待核实", "开票待办"}
    assert _matching(todo="invoice_amount") == _matching(todo="invoice") == {contract.id}
    assert not _matching(todo="invoice_date")
    _save(client, contract, invoice_waived="1", invoice_waiver_reason="冲突", error="开票")
    assert not contract.invoice_waived and payment.invoice_date == date(2026, 10, 8)
    _save(client, contract, payment_count="1", payment_0_id=str(payment.id), payment_0_invoice_amount="1000")
    assert payment.invoice_date == date(2026, 10, 8) and not contract.follow_ups


def test_get_details_and_completion_api_cannot_recalculate_or_append_remarks(client, contract):
    """Reading a historical row must leave the stored state intact."""
    contract.delivery_status = "partial"
    db.session.commit()
    before = (contract.updated_at, contract.remark, contract.delivery_status, contract.status)
    assert client.get(f"/contract/{contract.id}").status_code == 200
    # Shared app.js removes ordinary alerts five seconds after DOMContentLoaded.
    editor = client.get(f"/contract/{contract.id}/edit").text
    assert 'alert-permanent' in editor and 'id="save-problem"' in editor
    assert client.get(f"/contract/api/stats/{contract.id}").json["is_completed"] is False
    assert client.get(f"/contract/api/check-completion/{contract.id}").json["is_completed"] is False
    db.session.expire_all()
    assert before == (contract.updated_at, contract.remark, contract.delivery_status, contract.status)


@pytest.mark.parametrize("second_code", ["CP-001", "OTHER"])
def test_equal_aggregate_quantity_cannot_hide_line_mismatch(client, contract, second_code):
    """A pre-existing duplicate posting must remain visible until explicitly reassigned."""
    first = contract.contract_products[0]
    second = ContractService.add_contract_product(contract.id, dict(
        product_code=second_code, product_type="TypeA", product_name="Core Product",
        quantity=100, unit="pcs", price=10))
    _ship(contract, 100)
    legacy = Transaction(contract_id=contract.id, contract_product_id=first.id,
                         company_name=contract.company_name, product_code=first.product_code,
                         quantity=100, price_with_tax=10, total_price_with_tax=1000, unit="pcs",
                         handler="Dispatch", delivery_date=date(2026, 11, 11))
    db.session.add(legacy)
    db.session.commit()
    ContractService.add_payment_record(contract.id, dict(payment_amount=2000, payment_date="2026-11-12"))
    stats = ContractService.get_statistics(contract.id)
    assert stats["total_planned_qty"] == stats["total_delivered_qty"] == 200
    assert stats["total_remaining_qty"] == stats["products"][1]["remaining_qty"] == 100
    assert stats["products"][0]["excess_qty"] == 100 and not stats["is_completed"]
    assert contract.delivery_status == "partial" and contract.status == "pending"
    assert contract.follow_ups == ["发货待核对"] and _matching(todo="delivery_check") == {contract.id}
    page = client.get(f"/contract/{contract.id}").text
    assert "超发" in page and "欠发" in page
    assert "alert-permanent" in page

    _save(client, contract, company_name="New name")
    assert legacy.contract_product_id == first.id and contract.company_name == "New name"
    _save(client, contract, transaction_count="1", transaction_0_id=str(legacy.id),
          transaction_0_quantity="101", transaction_0_contract_product_id=first.product_code,
          transaction_0_contract_product_ref="row:0", error="超发")
    assert legacy.quantity == 100
    _save(client, contract, transaction_count="1", transaction_0_id=str(legacy.id),
          transaction_0_quantity="100", transaction_0_contract_product_id=second.product_code,
          transaction_0_contract_product_ref=f"cp:{second.id}")
    assert legacy.contract_product_id == second.id and legacy.product_code == second_code
    assert f"#{first.id} → #{second.id}" in contract.remark
    assert contract.delivery_status == contract.status == "completed"
    assert not _matching(todo="delivery_check") and contract.follow_ups == ["开票待办"]


def test_unmatched_transaction_is_not_counted_against_a_plan(contract):
    tx = _ship(contract, 100)
    tx.contract_product_id = None
    db.session.commit()
    ContractService.check_completion(contract.id)
    stats = ContractService.get_statistics(contract.id)
    assert stats["unmatched"] == [tx.id] and stats["total_remaining_qty"] == 100
    assert contract.delivery_status == "partial" and "发货待核对" in contract.follow_ups
    assert _matching(todo="delivery_check") == {contract.id}


def test_overdelivery_rejected_on_all_edit_paths(client, contract, login):
    """All edit paths validate the total delivered, even when editing existing rows."""
    tx = _ship(contract, 60)
    _ship(contract, 40)
    fields = dict(transaction_count="1", transaction_0_id=str(tx.id), transaction_0_quantity="61",
                  transaction_0_contract_product_id=tx.product_code)
    _save(client, contract, **fields, transaction_0_contract_product_ref="row:0",
          company_name="Wrong", error="超发")
    assert tx.quantity == 60 and contract.company_name == "Acme Corp"

    response = _post_current_edit(client, f"/transaction/{tx.id}/edit", data=dict(
        company_name=contract.company_name, product_select_mode="manual", product_id=str(tx.product_id),
        product_code=tx.product_code, product_name=tx.product_name, product_model="M1",
        product_type="TypeA", quantity="61", unit="pcs", price_with_tax="10",
        delivery_date="2026-11-10", contract_no=contract.contract_no))
    assert response.status_code == 200 and "超发" in response.text
    db.session.expire_all()
    assert tx.quantity == 60

    role = Role(name="Logistics", code="logistics_manager",
                permissions='["contract_view","contract_edit_delivery"]', level=40)
    db.session.add(role)
    db.session.flush()
    user = User(username="dispatch", password_hash="x", role_id=role.id, is_active=True,
                is_superadmin=False, require_password_change=False)
    db.session.add(user)
    db.session.commit()
    login(user.id)
    fields["transaction_0_contract_product_ref"] = f"cp:{tx.contract_product_id}"
    _save(client, contract, logistics=True, **fields, error="超发")
    assert tx.quantity == 60 and contract.delivery_status == "completed"
    fields["transaction_0_quantity"] = "59"
    _save(client, contract, logistics=True, **fields, invoice_waived="1", invoice_waiver_reason="不应写入")
    assert tx.quantity == 59 and contract.delivery_status == "partial"
    assert not contract.invoice_waived and not contract.invoice_waiver_reason


def test_validate_final_plan_and_replacements_as_one_save(client, contract):
    """Replacing a shipment in a single save is valid if the final per-line total fits."""
    old_id = _ship(contract, 100).id
    _save(client, contract, product_0_quantity="99", product_0_total="990", error="超发")
    assert contract.contract_products[0].quantity == 100 and contract.total_value == 1000
    data = dict(transaction_count="1", deleted_transaction_ids=str(old_id),
                transaction_0_contract_product_id=contract.contract_products[0].product_code,
                transaction_0_quantity="100", transaction_0_price="10", transaction_0_handler="Dispatch",
                transaction_0_delivery_date="2026-11-11")
    _save(client, contract, **data, transaction_0_contract_product_ref="row:99", error="计划")
    assert Transaction.query.one().id == old_id
    _save(client, contract, **data, transaction_0_contract_product_ref="row:0")
    replacement = Transaction.query.one()
    assert replacement.id != old_id and replacement.delivery_date == date(2026, 11, 11)
    assert replacement.quantity == 100 and contract.delivery_status == "completed"


def test_duplicate_code_requires_explicit_new_delivery_reference(client, contract):
    plan = contract.contract_products[0]
    second = ContractService.add_contract_product(contract.id, dict(
        product_code=plan.product_code, product_type="TypeA", quantity=50, unit="pcs", price=10))
    fields = dict(transaction_count="1", transaction_0_contract_product_id=plan.product_code,
                  transaction_0_quantity="50", transaction_0_price="10", transaction_0_handler="Dispatch",
                  transaction_0_delivery_date="2026-11-11")
    _save(client, contract, **fields, error="多行计划")
    assert not contract.transactions
    _save(client, contract, **fields, transaction_0_contract_product_ref=f"cp:{second.id}")
    assert contract.transactions[0].contract_product_id == second.id
    assert contract.delivery_status == "partial"


def test_save_refreshes_cross_field_checks_before_browser_validation(client, contract):
    """A stale custom error must not block the submit handler from rechecking it."""
    for path in ("/contract/new", f"/contract/{contract.id}/edit"):
        html = client.get(path).text
        handler = html.split("form.addEventListener('submit',", 1)[1]
        validate = handler.index("form.reportValidity()")
        assert handler.index("renderDeliveryProgress()") < validate
        assert handler.index("refreshRequirements()") < validate < handler.index("new FormData(form)")
        assert "form.noValidate = true" in handler


def test_role_specific_contract_edit(client, login, contract, base_data):
    """Sales and PM edit pages lack the admin department selector."""
    pm_role = Role(name="PM", code="department_pm", permissions='["contract_view","contract_edit"]', level=50)
    db.session.add(pm_role)
    db.session.flush()
    pm = User(username="pm", real_name="Department PM", role_id=pm_role.id,
              department_id=base_data["department_id"], password_hash="x", is_active=True,
              is_superadmin=False, require_password_change=False)
    db.session.add(pm)
    db.session.commit()
    for user_id in (base_data["owner_user_id"], pm.id):
        login(user_id)
        page = client.get(f"/contract/{contract.id}/edit")
        assert page.status_code == 200
        assert 'id="department-select"' not in page.text
        guard = "if (document.getElementById('department-select')) initDepartmentManager();"
        assert page.text.index("initializeRequirements();") < page.text.index(guard)
    assert 'id="manager-status"' in page.text
    assert re.search(r'id="manager-input" name="manager"\s+value="Sales Owner"', page.text)
    _save(client, contract, payment_waived="1", payment_waiver_reason="Sample")
    assert contract.manager == "Sales Owner" and contract.payment_waived
