"""Shared contract rules for saves, read-only reports and the follow-up filters."""
from collections import defaultdict
from math import isfinite

from sqlalchemy import and_, func, or_, select

from app.models import Contract, ContractProduct, PaymentRecord, Transaction


def delivery_breakdown(contract):
    """Count only transactions belonging to the exact planned line, never net across plans."""
    plans = {p.id: p for p in contract.contract_products}
    delivered, amounts = defaultdict(float), defaultdict(float)
    unmatched, invalid = [], []
    for tx in contract.transactions:
        plan = plans.get(tx.contract_product_id)
        if not tx.quantity or not isfinite(tx.quantity) or tx.quantity < 0:
            invalid.append(tx.id)
        elif not plan or tx.product_code != plan.product_code:
            unmatched.append(tx.id)
        else:
            delivered[plan.id] += tx.quantity
            amounts[plan.id] += tx.total_price_with_tax or 0

    rows = []
    for pos, plan in enumerate(plans.values(), 1):
        qty = round(plan.quantity, 2)
        sent = round(delivered[plan.id], 2)
        left = round(qty - sent, 2)
        value = round(amounts[plan.id], 2)
        rows.append(dict(
            line=pos, product_id=plan.id, product_code=plan.product_code,
            product_name=plan.product_name, planned_qty=qty, delivered_qty=sent,
            remaining_qty=max(0, left), excess_qty=max(0, -left),
            planned_value=plan.total, delivered_value=value,
            remaining_value=round(max(0, plan.total - value), 2),
        ))
    exact = bool(rows) and not unmatched and not invalid and all(
        row['planned_qty'] > 0 and row['delivered_qty'] == row['planned_qty'] for row in rows
    )
    status = 'completed' if exact else ('partial' if contract.transactions else 'pending')
    return dict(products=rows, delivery_status=status, unmatched=unmatched, invalid=invalid,
                excess={r['product_id']: r['excess_qty'] for r in rows if r['excess_qty']})


def validate_delivery(current, previous=None):
    """Allow unrelated edits to old exceptions. Reject new or larger discrepancies."""
    previous = previous or {}
    if set(current['invalid']) - set(previous.get('invalid', [])):
        raise ValueError('发货数量必须大于 0，请核对发货明细。')
    if set(current['unmatched']) - set(previous.get('unmatched', [])):
        raise ValueError('发货明细与产品计划不匹配，请重新选择对应的产品计划行。')
    for row in current['products']:
        if row['excess_qty'] > previous.get('excess', {}).get(row['product_id'], 0):
            raise ValueError(
                f"产品计划第 {row['line']} 行（{row['product_code']}）超发 {row['excess_qty']:g}。"
                f"计划 {row['planned_qty']:g}，本次保存后累计发货 {row['delivered_qty']:g}。请核对数量和对应计划行。"
            )


def set_requirements(contract, data, operator):
    """Change only explicitly submitted obligations and record who changed each reason."""
    for kind, label in (('payment', '回款'), ('invoice', '开票')):
        field = kind + '_waived'
        reason_field = kind + '_waiver_reason'
        if field not in data:
            continue
        if str(data[field]) not in ('1', '0', 'True', 'False'):
            raise ValueError(f'请选择是否需要{label}。')
        waived = str(data[field]) in ('1', 'True')
        reason = (data.get(reason_field) or '').strip() if waived else None
        if waived and (not reason or len(reason) > 300):
            raise ValueError(f'请填写不需要{label}的原因（最多 300 字）。')
        if getattr(contract, field) == waived and getattr(contract, reason_field) == reason:
            continue
        setattr(contract, field, waived)
        setattr(contract, reason_field, reason)
        change = f'不需要{label}，原因为{reason}' if waived else f'恢复为需要{label}'
        contract.append_remark(f'{operator} 将合同设置为{change}')


def validate_requirements(contract):
    """Never allow an exemption to hide a real receipt or an issued invoice."""
    if contract.payment_waived and any(p.has_payment for p in contract.payment_records):
        raise ValueError('已有回款金额，不能同时选择“不需要回款”。请核对记录或恢复为需要回款。')
    if contract.invoice_waived and (
        any(p.has_invoice or (p.invoice_date and not p.is_zero_value_exemption)
            for p in contract.payment_records) or any(t.invoice_date for t in contract.transactions)
    ):
        raise ValueError('已有开票金额或历史开票日期，不能同时选择“不需要开票”。请先核对开票记录。')


def follow_ups(contract):
    """List independent reminders without changing completion or audit history."""
    labels = []
    if contract.status == 'completed' and contract.get_invoice_summary()['status'] in ('partial', 'not_invoiced'):
        labels.append('开票待办')
    if any(p.has_payment and not p.payment_date for p in contract.payment_records):
        labels.append('回款日期待补')
    if any(p.has_invoice and not p.invoice_date for p in contract.payment_records):
        labels.append('开票日期待补')
    if not contract.invoice_waived and any(p.invoice_date and not p.has_invoice for p in contract.payment_records):
        labels.append('开票金额待核实')
    if contract.delivery_status != 'completed':
        breakdown = delivery_breakdown(contract)
        if any(breakdown[k] for k in ('excess', 'unmatched', 'invalid')):
            labels.append('发货待核对')
    return labels


def filter_reminders(query, todo):
    """Apply reminder filters in SQL before pagination and retain the user's contract scope."""
    if todo == 'payment_date':
        return query.filter(Contract.payment_records.any(and_(
            PaymentRecord.payment_amount > 0, PaymentRecord.payment_date.is_(None))))
    if todo == 'invoice_date':
        return query.filter(Contract.payment_records.any(and_(
            PaymentRecord.invoice_amount > 0, PaymentRecord.invoice_date.is_(None))))
    if todo == 'invoice_amount':
        return query.filter(~Contract.invoice_waived, Contract.payment_records.any(and_(
            PaymentRecord.invoice_date.isnot(None), func.coalesce(PaymentRecord.invoice_amount, 0) <= 0)))
    if todo == 'delivery_check':
        belongs = and_(Transaction.contract_id == ContractProduct.contract_id,
                       Transaction.contract_product_id == ContractProduct.id,
                       Transaction.product_code == ContractProduct.product_code)
        sent = select(func.sum(Transaction.quantity)).where(belongs).correlate(ContractProduct).scalar_subquery()
        unmatched = ~select(ContractProduct.id).where(belongs).correlate(Transaction).exists()
        return query.filter(or_(
            Contract.transactions.any(or_(unmatched, Transaction.quantity <= 0)),
            Contract.contract_products.any(func.round(sent, 2) > func.round(ContractProduct.quantity, 2)),
        ))
    return query
