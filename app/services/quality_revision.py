"""Retain prior results and serialize stock changes in the same transaction as the workflow."""
from functools import wraps
from math import isfinite, fsum

from app import db
from app.models import (
    AssemblyOrder, AssemblyProductStockHistory, QCWorkOrder, QCWorkpieceStockHistory,
    QualityRevision, ResearchBatch,
)


def workflow_write(method):
    """On SQLite, acquire the writer slot before reading status or available stock."""
    @wraps(method)
    def guarded(*args, **kwargs):
        """Refresh objects read during route authorization under the write lock."""
        session = db.session()
        conn = session.connection()
        if conn.dialect.name == 'sqlite' and not conn.connection.driver_connection.in_transaction:
            conn.exec_driver_sql('BEGIN IMMEDIATE')
            if not (session.new or session.dirty or session.deleted):
                session.expire_all()
        try:
            return method(*args, **kwargs)
        except Exception:
            session.rollback()
            raise

    return guarded


_OWNERS = {
    QCWorkOrder: 'work_order_id',
    AssemblyOrder: 'assembly_order_id',
    ResearchBatch: 'research_batch_id',
}


def history_filter(model, statuses):
    """Reopened orders remain discoverable from the historical queue within user scope."""
    owner = getattr(QualityRevision, _OWNERS[model])
    archived = db.select(QualityRevision.id).where(owner == model.id).exists()
    return model.status.in_(statuses) | ((model.status != 'draft') & archived)


def revisions_for(order):
    """Only call for an order already scoped by the relevant workflow service."""
    return QualityRevision.query.filter_by(**{_OWNERS[type(order)]: order.id}).order_by(
        QualityRevision.id.desc()
    )


def protects_file(model, owner_id, path):
    """Uploaded files have unique names. Never unlink one retained by an earlier version."""
    with db.session.no_autoflush:
        versions = QualityRevision.query.filter_by(**{_OWNERS[model]: owner_id})
        return any(path in (row['file'], row['source_file'])
                   for version in versions for row in version.evidence['records'])


def ensure_deletable(order):
    """Deleting the parent would orphan evidence or bypass inventory reversal."""
    if revisions_for(order).first():
        raise ValueError('该单据有历史凭证，不能直接删除。')
    if getattr(order, 'inventory_posted_at', None) or any(
        b.inventory_posted_at for b in getattr(order, 'acceptance_batches', [])
    ):
        raise ValueError('该单据已有入库记录，请先在验收页面核对库存并办理回退。')


def _name(person):
    """Freeze the displayed identity even if the account is renamed later."""
    return (person.real_name or person.username) if person else '未知人员'


def _stamp(value):
    """Return a local display timestamp for an archived event."""
    return value.strftime('%Y-%m-%d %H:%M:%S') if value else ''


def retain_revision(order, user, action, reason):
    """Freeze the active records, batch numbers and signatures before retiring them."""
    db.session.flush()
    research = isinstance(order, ResearchBatch)
    relation = 'review_records' if research else 'inspection_records'
    db.session.expire(order, [relation, 'signatures'] + ([] if research else ['acceptance_batches']))
    records = []
    for record in getattr(order, relation):
        attachment = record.attachment
        records.append({
            'id': record.id,
            'title': attachment.display_title if attachment else f'项目 #{record.attachment_id}',
            'source_file': attachment.file_path if attachment else None,
            'content': getattr(attachment, 'content', None),
            'result': record.result,
            'note': record.suggestion if research else record.remark,
            'person': _name(record.reviewer if research else record.inspector),
            'time': _stamp(record.updated_at),
            'file': record.feedback_file_path if research else record.report_file_path,
            'filename': record.feedback_filename if research else record.report_filename,
            'type': record.feedback_file_type if research else record.report_file_type,
        })
    batches = [{
        'number': index, 'id': batch.id, 'production': batch.production_quantity,
        'accepted': batch.accepted_quantity, 'completed': _stamp(batch.completed_at),
        'posted': _stamp(batch.inventory_posted_at),
    } for index, batch in enumerate(getattr(order, 'acceptance_batches', []), 1)]
    # The original batch keys may be reused after a rollback. Preserve movement IDs here.
    if batches:
        for model, label in ((QCWorkpieceStockHistory, 'workpiece'), (AssemblyProductStockHistory, 'product')):
            if isinstance(order, QCWorkOrder) and model is AssemblyProductStockHistory:
                continue
            field = model.acceptance_batch_id if isinstance(order, QCWorkOrder) else model.assembly_acceptance_batch_id
            owner = model.work_order_id if isinstance(order, QCWorkOrder) else model.assembly_order_id
            ledger = db.session.query(field, model.id).filter(owner == order.id, field.isnot(None)).all()
            for row in batches:
                row[label + '_movements'] = [key for batch_id, key in ledger if batch_id == row['id']]
    numbers = {row['id']: row['number'] for row in batches}
    signatures = [{
        'batch': numbers.get(getattr(sig, 'acceptance_batch_id', None)),
        'role': sig.signer_role_display, 'signer': _name(sig.signer),
        'signer_id': sig.signer_id, 'time': _stamp(sig.signed_at),
    } for sig in order.signatures]
    version = QualityRevision(
        **{_OWNERS[type(order)]: order.id}, action=action, reason=reason.strip(),
        operator_id=user.id, operator_name=_name(user),
        evidence={
            'batch_no': order.batch_no, 'status': order.status,
            'name': (order.project_name_snapshot if research else order.workpiece_name
                     if isinstance(order, QCWorkOrder) else order.product_name_snapshot),
            'quantity': order.sample_quantity if research else order.quantity,
            'records': records, 'batches': batches, 'signatures': signatures,
            'accepted': _stamp(order.accepted_at),
        },
    )
    db.session.add(version)
    db.session.flush()


def reversal_quantity(order):
    """Count only posted quantities, including partial and legacy workpiece receipts."""
    if order.acceptance_batches:
        posted = [b for b in order.acceptance_batches if b.inventory_posted_at]
        if any(not b.completed_at for b in posted):
            raise ValueError('存在未完成却已入库的批次，请先核对该批次。')
        amounts = [float(b.accepted_quantity or 0) for b in posted]
    elif order.inventory_posted_at:
        if isinstance(order, AssemblyOrder):
            raise ValueError('旧装配单缺少入库批次，无法确认配件用量，请先核对库存流水。')
        amounts = [float(order.quantity or 0)]
    else:
        amounts = []
    if any(not isfinite(q) or q < 0 for q in amounts):
        raise ValueError('原入库数量异常，请先核对库存流水。')
    return fsum(amounts)


def stock_after_reversal(item, required):
    """Refuse a partial reversal. Only ignore floating-point noise at zero."""
    if not item:
        raise ValueError('原入库物料已不存在，无法撤销入库，请先核对库存流水。')
    stock = float(item.stock_quantity or 0)
    after = stock - required
    if not isfinite(after) or after < -1e-9:
        raise ValueError(
            f'库存不足，无法撤销入库。需扣回 {required:g}，当前库存 {stock:g}。'
            '请先核对后续领用、装配或出库记录。'
        )
    return 0.0 if after < 0 else after


def detach_retired_batches(order):
    """SQLite may not enforce SET NULL. Avoid linking old movements to a reused batch ID."""
    db.session.flush()
    if isinstance(order, QCWorkOrder):
        QCWorkpieceStockHistory.query.filter_by(work_order_id=order.id).update(
            {'acceptance_batch_id': None}, synchronize_session='fetch'
        )
    else:
        for model in (QCWorkpieceStockHistory, AssemblyProductStockHistory):
            model.query.filter_by(assembly_order_id=order.id).update(
                {'assembly_acceptance_batch_id': None}, synchronize_session='fetch'
            )
