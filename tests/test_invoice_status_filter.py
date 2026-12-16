"""Invoice filters must match the invoice label shown on each contract."""
from datetime import date, datetime, timedelta

from app import db
from app.models import Contract, PaymentRecord, Transaction
from app.services.contract_service import ContractService


def _contract(name, owner_id, created_at=None):
    contract = Contract(
        contract_no=name, company_name='Invoice Test', created_by_id=owner_id,
        total_value=100, actual_received_value=100, created_at=created_at or datetime(2026, 1, 1),
    )
    db.session.add(contract)
    db.session.flush()
    return contract


def _payment(contract, payment, invoice, invoice_date=None):
    db.session.add(PaymentRecord(
        contract_id=contract.id, company_name=contract.company_name,
        payment_amount=payment, invoice_amount=invoice, invoice_date=invoice_date,
    ))


def test_invoice_filters_use_explicit_waivers_and_keep_real_invoices(app, client, login, base_data):
    with app.app_context():
        owner = base_data['owner_user_id']
        exempt = _contract('GIFT-ONLY', owner)
        exempt.invoice_waived = True
        exempt.invoice_waiver_reason = 'Gift'
        exempt_mixed = _contract('GIFT-WITH-INVOICE', owner)
        _payment(exempt_mixed, 0, 0)
        _payment(exempt_mixed, 100, 100, date(2026, 1, 2))
        exempt_partial = _contract('GIFT-WITH-PARTIAL', owner)
        _payment(exempt_partial, 0, 0)
        _payment(exempt_partial, 20, 20, date(2026, 1, 2))
        missing_payment = _contract('NULL-PAYMENT', owner)
        _payment(missing_payment, None, 0)
        missing_invoice = _contract('NULL-INVOICE', owner)
        _payment(missing_invoice, 0, None)
        unpaid = _contract('NO-INVOICE', owner)
        partial = _contract('PARTIAL-INVOICE', owner)
        _payment(partial, 40, 40, date(2026, 1, 2))
        full = _contract('FULL-INVOICE', owner)
        _payment(full, 100, 100, date(2026, 1, 2))
        legacy = _contract('LEGACY-INVOICE', owner)
        db.session.add(Transaction(
            contract_id=legacy.id, company_name=legacy.company_name, product_code='LEGACY',
            quantity=4, unit='pcs', price_with_tax=10, total_price_with_tax=40,
            handler='Tester', delivery_date=date(2026, 1, 1), invoice_date=date(2026, 1, 2),
        ))
        db.session.commit()

        all_contracts = [exempt, exempt_mixed, exempt_partial, missing_payment, missing_invoice,
                         unpaid, partial, full, legacy]
        expected = {c.id: c.get_invoice_summary()['status'] for c in all_contracts}
        assert expected[exempt.id] == 'not_required'
        assert expected[exempt_mixed.id] == 'invoiced'
        assert expected[exempt_partial.id] == 'partial'
        assert expected[missing_payment.id] == expected[missing_invoice.id] == 'not_invoiced'
        for status in ('not_required', 'not_invoiced', 'partial', 'invoiced'):
            filtered = ContractService.get_contract_list(per_page=100, invoice_statuses=[status]).items
            assert {c.id for c in filtered} == {cid for cid, label in expected.items() if label == status}

    login(base_data['superadmin_id'])
    response = client.get('/contract/list?invoice_status=not_required')
    page = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'GIFT-ONLY' in page and 'GIFT-WITH-INVOICE' not in page
    assert 'GIFT-WITH-PARTIAL' not in page
    assert 'NO-INVOICE' not in page and 'FULL-INVOICE' not in page
    assert 'value="not_required" id="invoice-not-required" checked' in page
    response = client.get('/contract/list?invoice_status=not_invoiced')
    page = response.get_data(as_text=True)
    assert 'NO-INVOICE' in page and 'GIFT-ONLY' not in page
    for query in ('invoice_status=not_required&invoice_status=not_invoiced',
                  'invoice_status=not_required,not_invoiced'):
        page = client.get('/contract/list?' + query).get_data(as_text=True)
        assert 'GIFT-ONLY' in page and 'NO-INVOICE' in page and 'FULL-INVOICE' not in page


def test_exemption_filter_is_preserved_across_pages(app, client, login, base_data):
    with app.app_context():
        for i in range(21):
            contract = _contract(f'EXEMPT-PAGE-{i:02}', base_data['owner_user_id'],
                                 datetime(2026, 1, 1) + timedelta(minutes=i))
            contract.invoice_waived = True
            contract.invoice_waiver_reason = 'Gift'
        db.session.commit()

    login(base_data['superadmin_id'])
    page1 = client.get('/contract/list?invoice_status=not_required').get_data(as_text=True)
    assert 'page=2' in page1 and 'invoice_status=not_required' in page1
    page2 = client.get('/contract/list?page=2&invoice_status=not_required').get_data(as_text=True)
    assert 'EXEMPT-PAGE-00' in page2
    assert 'value="not_required" id="invoice-not-required" checked' in page2
