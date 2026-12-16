"""Workflow evidence, role scoping and balanced stock reversal tests."""
from datetime import datetime
from io import BytesIO

import pytest
from sqlalchemy import event
from werkzeug.datastructures import FileStorage

from app import db
from app.models import (
    AssemblyAcceptanceBatch, AssemblyAcceptanceSignature, AssemblyInspectionRecord,
    AssemblyOrder, AssemblyOrderAttachment, AssemblyOrderComponent, AssemblyProduct,
    AssemblyProductStockHistory, QCAcceptanceBatch, QCAcceptanceSignature, QCInspectionRecord,
    QCWorkOrder, QCWorkOrderAttachment, QCWorkpiece, QCWorkpieceStockHistory, QualityRevision,
    ResearchAcceptanceSignature, ResearchBatch, ResearchBatchAttachment, ResearchReviewRecord, User,
)
from app.services.assembly_service import AssemblyService
from app.services.qc_service import QCService
from app.services.research_service import ResearchService


def _seed(owner, tmp_path, monkeypatch, *, assembly=False):
    """Two batches totalling twelve with a signed report and one shared component."""
    now = datetime.now()
    workpiece = QCWorkpiece(workpiece_code='WP', workpiece_name='Test', stock_quantity=12, creator_id=owner)
    db.session.add(workpiece)
    db.session.flush()
    common = dict(batch_no='HISTORY', status='accepted', quantity=12, controller_id=owner,
                  inspector_id=owner, accepted_at=now, inventory_posted_at=now)
    if assembly:
        product = AssemblyProduct(product_code='P', product_name='Assembly', stock_quantity=12, creator_id=owner)
        db.session.add(product)
        db.session.flush()
        parent = AssemblyOrder(product_id=product.id, product_name_snapshot='Assembly', **common)
        parent.components.append(AssemblyOrderComponent(
            workpiece_id=workpiece.id, workpiece_code_snapshot='WP',
            workpiece_name_snapshot='Test', quantity_per_unit=2, total_required_quantity=24))
        item = AssemblyOrderAttachment(attach_type='assembly_sheet', file_path='source.pdf', file_type='pdf')
        batch_class, sign_class = AssemblyAcceptanceBatch, AssemblyAcceptanceSignature
        record_class = AssemblyInspectionRecord
        monkeypatch.setattr(AssemblyService, 'order_upload_root', lambda oid: str(tmp_path))
    else:
        parent = QCWorkOrder(workpiece_id=workpiece.id, workpiece_name='Test', **common)
        item = QCWorkOrderAttachment(attach_type='drawing', file_path='source.pdf', file_type='pdf')
        batch_class, sign_class = QCAcceptanceBatch, QCAcceptanceSignature
        record_class = QCInspectionRecord
        monkeypatch.setattr(QCService, '_order_upload_root', lambda oid: str(tmp_path))
    parent.attachments.append(item)
    db.session.add(parent)
    db.session.flush()
    (tmp_path / 'source.pdf').write_bytes(b'original drawing')
    (tmp_path / 'legacy').write_bytes(b'original report')
    parent.inspection_records.append(record_class(
        inspector_id=owner, attachment_id=item.id, result='pass', remark='Version one',
        report_file_path='legacy', report_file_type='jpg', report_original_name='原检测.jpg'))
    for q in (5, 7):
        batch = batch_class(production_quantity=q, accepted_quantity=q, completed_at=now, inventory_posted_at=now)
        parent.acceptance_batches.append(batch)
        for role in ('qc_controller', 'qc_inspector'):
            parent.signatures.append(sign_class(signer_role=role, signer_id=owner, acceptance_batch=batch))
    db.session.commit()
    return parent


@pytest.mark.parametrize('assembly', [False, True])
def test_reversal_checks_every_batch_before_changing_stock(
        app, client, login, base_data, tmp_path, monkeypatch, assembly):
    """Four or eight remaining cannot cover twelve, even when one batch would fit."""
    owner = base_data['superadmin_id']
    login(owner)
    with app.app_context():
        parent = _seed(owner, tmp_path, monkeypatch, assembly=assembly)
        target = parent.product if assembly else parent.workpiece
        target.stock_quantity = 8 if assembly else 4
        db.session.commit()
        oid = parent.id
    endpoint = '/qc/' + ('assembly/' if assembly else '') + f'acceptance/{oid}'
    assert '需扣回已入库数量 12' in client.get(endpoint).text
    result = client.post(endpoint+'/rollback', data={
        'target': 'assembly' if assembly else 'qc', 'reason': 'Recheck',
    }, follow_redirects=True)
    assert '库存不足' in result.text and '需扣回 12' in result.text
    with app.app_context():
        parent = (AssemblyOrder if assembly else QCWorkOrder).query.one()
        assert parent.status == 'accepted' and len(parent.signatures) == 4
        assert len(parent.acceptance_batches) == 2
        assert parent.inspection_records[0].remark == 'Version one'
        assert QualityRevision.query.count() == 0
        assert QCWorkpieceStockHistory.query.count() == AssemblyProductStockHistory.query.count() == 0
        assert QCWorkpiece.query.one().stock_quantity == (12 if assembly else 4)
        if assembly:
            assert parent.product.stock_quantity == 8
    assert (tmp_path / 'legacy').read_bytes() == b'original report'


@pytest.mark.parametrize('assembly', [False, True])
def test_reversal_retains_original_record_signed_batches_and_files(
        app, client, login, base_data, tmp_path, monkeypatch, assembly):
    """Active rows retire, while the evidence remains scoped to the visible order."""
    owner = base_data['superadmin_id']
    login(owner)
    with app.app_context():
        oid = _seed(owner, tmp_path, monkeypatch, assembly=assembly).id
    endpoint = '/qc/' + ('assembly/' if assembly else '') + f'acceptance/{oid}'
    data = {'target': 'assembly' if assembly else 'qc', 'reason': 'Recheck'}
    result = client.post(endpoint+'/rollback', data=data, follow_redirects=True)
    assert '历史凭证' in result.text and '原检测.jpg' in result.text and 'Version one' in result.text
    with app.app_context():
        parent = (AssemblyOrder if assembly else QCWorkOrder).query.one()
        assert not parent.signatures and not parent.acceptance_batches and not parent.inspection_records
        assert parent.status == ('assembly_pending' if assembly else 'qc_pending')
        rev = QualityRevision.query.one()
        assert len(rev.evidence['signatures']) == 4
        assert [b['accepted'] for b in rev.evidence['batches']] == [5, 7]
        assert rev.reason == 'Recheck'
        assert QCWorkpiece.query.one().stock_quantity == (36 if assembly else 0)
        if assembly:
            assert parent.product.stock_quantity == 0
        for model in (AssemblyProductStockHistory, QCWorkpieceStockHistory):
            for row in model.query.all():
                assert row.stock_before + row.quantity_delta == pytest.approx(row.stock_after)
        url = f'/qc/history/{rev.id}/file/0/'
    assert url+'report' in result.text
    queue = '/qc/assembly/inspection/' if assembly else '/qc/quality-inspection/'
    link = f'{queue}{oid}?view=history'
    assert link in client.get(queue+'?view=history').text
    archived = client.get(link).text
    assert '原检测.jpg' in archived and 'name="submit_action"' not in archived
    with client.get(url+'report') as file:
        assert file.mimetype == 'image/jpeg' and file.data == b'original report'
    with client.get(url+'source') as file:
        assert file.data == b'original drawing'
    client.post(endpoint+'/rollback', data=data)
    with app.app_context():
        assert QualityRevision.query.count() == 1
        assert QCWorkpieceStockHistory.query.count() == 2
    login(base_data['other_sales_id'])
    assert client.get(url+'report').status_code == 403


def test_reinspection_replacement_and_return_to_edit(app, client, login, base_data, tmp_path, monkeypatch):
    """Replacing a file and withdrawing the new draft must leave both versions usable."""
    owner = base_data['superadmin_id']
    login(owner)
    with app.app_context():
        order = _seed(owner, tmp_path, monkeypatch)
        actor = db.session.get(User, owner)
        QCService.rollback_acceptance(order.id, 'inspection', 'Repeat', actor)
        assert order.inspection_records[0].report_file_path == 'legacy'
        QCService.submit_inspection(order.id, [{
            'attachment_id': order.attachments[0].id, 'result': 'pass',
            'report_file': FileStorage(stream=BytesIO(b'revision two'), filename='新文件.png'),
        }], actor, final_submit=False)
        QCService.return_work_order_to_edit(order.id, actor)
        versions = QualityRevision.query.order_by(QualityRevision.id).all()
        assert len(versions) == 2
        assert order.status == 'qc_pending' and not order.inspection_records
        urls = [f'/qc/history/{v.id}/file/0/report' for v in versions]
        with pytest.raises(ValueError, match='历史凭证'):
            QCService.delete_work_order(order.id, actor)
    for url, expected in zip(urls, [b'original report', b'revision two']):
        with client.get(url) as file:
            assert file.data == expected


def test_failed_rollback_leaves_original_evidence(app, base_data, tmp_path, monkeypatch):
    """Even an error after deleting active rows restores the original state and files."""
    with app.app_context():
        owner = base_data['superadmin_id']
        order = _seed(owner, tmp_path, monkeypatch)

        def fail(session):
            raise RuntimeError('write failed')

        event.listen(db.session(), 'before_commit', fail)
        try:
            with pytest.raises(RuntimeError):
                QCService.rollback_acceptance(order.id, 'qc', 'test', db.session.get(User, owner))
        finally:
            event.remove(db.session(), 'before_commit', fail)
        assert order.status == 'accepted' and order.workpiece.stock_quantity == 12
        assert len(order.signatures) == 4 and order.inspection_records[0].report_file_path == 'legacy'
        assert QualityRevision.query.count() == 0 and (tmp_path / 'legacy').is_file()


def test_assembly_history_is_read_only(app, client, login, base_data, tmp_path, monkeypatch):
    """Accepted assembly orders remain available to the authorized inspector."""
    owner = base_data['superadmin_id']
    login(owner)
    with app.app_context():
        oid = _seed(owner, tmp_path, monkeypatch, assembly=True).id
    url = '/qc/assembly/inspection/'
    assert 'HISTORY' not in client.get(url).text
    assert 'HISTORY' in client.get(url+'?view=history&keyword=HIST').text
    html = client.get(url+str(oid)).text
    assert '原检测.jpg' in html and 'id="btn-submit-pass"' not in html
    login(base_data['other_sales_id'])
    assert client.get(url+'?view=history').status_code == 302


def test_research_review_history_and_rollback(app, client, login, base_data, tmp_path, monkeypatch):
    """Past approvals and feedback are preserved when a research batch goes back."""
    owner = base_data['superadmin_id']
    login(owner)
    monkeypatch.setattr(ResearchService, 'batch_upload_root', lambda oid: str(tmp_path))
    with app.app_context():
        batch = ResearchBatch(batch_no='REVIEW-01', project_name_snapshot='Test', status='accepted',
                              researcher_id=owner, reviewer_id=owner, accepted_at=datetime.now())
        item = ResearchBatchAttachment(attach_type='phase_result', file_path='test.pdf')
        batch.attachments.append(item)
        db.session.add(batch)
        db.session.flush()
        batch.review_records.append(ResearchReviewRecord(
            reviewer_id=owner, attachment_id=item.id, result='approved', suggestion='Review note',
            feedback_file_path='feedback.pdf', feedback_file_type='pdf'))
        batch.signatures.append(ResearchAcceptanceSignature(signer_id=owner, signer_role='reviewer'))
        db.session.commit()
        bid = batch.id
    (tmp_path/'feedback.pdf').write_bytes(b'review file')
    url = '/qc/research/reviews/'
    assert 'REVIEW-01' not in client.get(url).text
    assert 'REVIEW-01' in client.get(url+'?view=history').text
    assert 'name="submit_action"' not in client.get(url+str(bid)).text
    client.post(url+str(bid), data={'submit_action':'submit'})
    with app.app_context():
        assert ResearchBatch.query.one().status == 'accepted'
    result = client.post(f'/qc/research/acceptance/{bid}/rollback',
                         data={'target':'review', 'reason':'Verify'}, follow_redirects=True)
    assert '历史凭证' in result.text
    link = f'{url}{bid}?view=history'
    assert link in client.get(url+'?view=history').text
    assert 'Review note' in client.get(link).text
    with app.app_context():
        revision = QualityRevision.query.one()
        assert revision.evidence['signatures'][0]['role'] == '指导/验收人员'
        assert ResearchBatch.query.one().status == 'research_submitted'
        file_url = f'/qc/history/{revision.id}/file/0/report'
    with client.get(file_url) as file:
        assert file.data == b'review file'
    login(base_data['other_sales_id'])
    assert client.get(url+'?view=history').status_code == 302


@pytest.mark.parametrize('assembly', [False, True])
def test_signature_withdrawal_only_touches_open_batch(
        app, base_data, tmp_path, monkeypatch, assembly):
    """A partial signature can be withdrawn without undoing a completed receipt."""
    with app.app_context():
        owner = base_data['superadmin_id']
        order = _seed(owner, tmp_path, monkeypatch, assembly=assembly)
        service = AssemblyService if assembly else QCService
        user = db.session.get(User, owner)
        with pytest.raises(ValueError):
            service.cancel_acceptance_signature(order.id, 'qc_controller', user)
        assert len(order.signatures) == 4
        order.status = 'inspection_completed'
        order.inventory_posted_at = None
        order.accepted_at = None
        order.quantity = 15
        db.session.commit()
        with pytest.raises(ValueError):
            service.cancel_acceptance_signature(order.id, 'qc_controller', user)
        service.start_acceptance_batch(order.id, user)
        service.sign_acceptance(order.id, user, signer_role='qc_controller',
                                production_quantity=3, accepted_quantity=3)
        assert len(order.signatures) == 5
        service.cancel_acceptance_signature(order.id, 'qc_controller', user)
        assert len(order.signatures) == 4 and len(order.acceptance_batches) == 2
        assert all(batch.inventory_posted_at for batch in order.acceptance_batches)
        assert len(QualityRevision.query.one().evidence['signatures']) == 5
        assert QCWorkpiece.query.one().stock_quantity == 12


def test_legacy_assembly_protects_ledger_and_displays_signatures(app, client, login, base_data):
    """An accepted legacy order has signatures but no recorded product receipt."""
    owner = base_data['superadmin_id']
    login(owner)
    with app.app_context():
        order = AssemblyOrder(batch_no='OLD-ASSEMBLY', product_name_snapshot='Product',
                              status='accepted', quantity=100, controller_id=owner,
                              accepted_at=datetime.now(), inventory_posted_at=datetime.now())
        for role in ('qc_inspector', 'qc_controller'):
            order.signatures.append(AssemblyAcceptanceSignature(signer_role=role, signer_id=owner))
        db.session.add(order)
        db.session.commit()
        oid = order.id
        user = db.session.get(User, owner)
        with pytest.raises(ValueError, match='旧装配单缺少入库批次'):
            AssemblyService.rollback_acceptance(oid, 'assembly', 'Test', user)
        assert QualityRevision.query.count() == 0
        assert len(order.signatures) == 2 and order.status == 'accepted'
    detail = client.get(f'/qc/assembly/acceptance/{oid}').text
    assert '历史验收签字' in detail and '已停用自动回退' in detail
    assert '尚未发起验收批次' not in detail and 'id="rollbackModal"' not in detail


def test_reversal_uses_stock_after_another_session_consumes_it(app, base_data, tmp_path, monkeypatch):
    """A stock balance read before a concurrent issue must not be reused."""
    with app.app_context():
        owner = base_data['superadmin_id']
        order = _seed(owner, tmp_path, monkeypatch)
        actor = db.session.get(User, owner)
        assert order.workpiece.stock_quantity == 12
        with db.engine.begin() as conn:
            conn.execute(db.update(QCWorkpiece).values(stock_quantity=4))
        with pytest.raises(ValueError, match='库存不足'):
            QCService.rollback_acceptance(order.id, 'inspection', 'Test', actor)
        assert order.workpiece.stock_quantity == 4 and order.status == 'accepted'
        assert QualityRevision.query.count() == 0
