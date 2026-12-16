"""Payment filters must agree with the displayed exemption status."""
from datetime import datetime, timedelta

from app import db
from app.models import Contract, PaymentRecord
from app.services.contract_service import ContractService


def _contract(name, owner_id, status, created_at=None):
    contract = Contract(
        contract_no=name, company_name='Payment Test', created_by_id=owner_id,
        total_value=100, actual_received_value=100, payment_status=status,
        created_at=created_at or datetime(2026, 1, 1),
    )
    db.session.add(contract)
    db.session.flush()
    return contract


def _payment(contract, payment, invoice):
    db.session.add(PaymentRecord(
        contract_id=contract.id, company_name=contract.company_name,
        payment_amount=payment, invoice_amount=invoice,
    ))


def test_payment_filters_match_display_and_preserve_combinations(app, client, login, base_data):
    with app.app_context():
        owner = base_data['owner_user_id']
        gift = _contract('PAY-GIFT-COMPLETED', owner, 'completed')
        gift.payment_waived = gift.invoice_waived = True
        gift.payment_waiver_reason = gift.invoice_waiver_reason = 'Gift'
        gift_partial = _contract('PAY-GIFT-PARTIAL', owner, 'partial')
        _payment(gift_partial, 0, 0)
        _payment(gift_partial, 20, 20)
        gift_pending = _contract('PAY-GIFT-PENDING', owner, 'pending')
        gift_pending.payment_waived = gift_pending.invoice_waived = True
        gift_pending.payment_waiver_reason = gift_pending.invoice_waiver_reason = 'Gift'
        null_payment = _contract('PAY-NULL-PAYMENT', owner, 'completed')
        _payment(null_payment, None, 0)
        null_invoice = _contract('PAY-NULL-INVOICE', owner, 'pending')
        _payment(null_invoice, 0, None)
        full = _contract('PAY-ORDINARY-COMPLETE', owner, 'completed')
        partial = _contract('PAY-ORDINARY-PARTIAL', owner, 'partial')
        pending = _contract('PAY-ORDINARY-PENDING', owner, 'pending')
        db.session.commit()

        expected = {
            gift.id: 'not_required', gift_partial.id: 'partial', gift_pending.id: 'not_required',
            null_payment.id: 'completed', null_invoice.id: 'pending', full.id: 'completed',
            partial.id: 'partial', pending.id: 'pending',
        }
        for status in ('not_required', 'completed', 'partial', 'pending'):
            matches = ContractService.get_contract_list(per_page=100, payment_statuses=[status]).items
            assert {item.id for item in matches} == {id for id, label in expected.items() if label == status}
        assert gift.get_payment_status_display()['text'] == '不需要回款'
        assert {c.id for c in ContractService.get_contract_list(
            per_page=100, payment_statuses=['not_required'], invoice_statuses=['not_required'],
        ).items} == {gift.id, gift_pending.id}
        assert not ContractService.get_contract_list(
            per_page=100, payment_statuses=['not_required'], invoice_statuses=['not_invoiced'],
        ).items

    login(base_data['superadmin_id'])
    response = client.get('/contract/list?payment_status=not_required')
    page = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'PAY-GIFT-COMPLETED' in page and 'PAY-ORDINARY-COMPLETE' not in page
    assert 'value="not_required" id="payment-not-required" checked' in page
    page = client.get('/contract/list?payment_status=completed').get_data(as_text=True)
    assert 'PAY-ORDINARY-COMPLETE' in page and 'PAY-GIFT-COMPLETED' not in page
    for query in ('payment_status=not_required&payment_status=completed',
                  'payment_status=not_required,completed'):
        page = client.get('/contract/list?' + query).get_data(as_text=True)
        assert 'PAY-GIFT-COMPLETED' in page and 'PAY-ORDINARY-COMPLETE' in page
        assert 'PAY-ORDINARY-PENDING' not in page


def test_payment_exemption_filter_survives_pagination(app, client, login, base_data):
    with app.app_context():
        for i in range(21):
            contract = _contract(f'PAY-EXEMPT-PAGE-{i:02}', base_data['owner_user_id'], 'completed',
                                 datetime(2026, 1, 1) + timedelta(minutes=i))
            contract.payment_waived = True
            contract.payment_waiver_reason = 'Gift'
        db.session.commit()

    login(base_data['superadmin_id'])
    page1 = client.get('/contract/list?payment_status=not_required').get_data(as_text=True)
    assert 'page=2' in page1 and 'payment_status=not_required' in page1
    page2 = client.get('/contract/list?page=2&payment_status=not_required').get_data(as_text=True)
    assert 'PAY-EXEMPT-PAGE-00' in page2
    assert 'value="not_required" id="payment-not-required" checked' in page2
