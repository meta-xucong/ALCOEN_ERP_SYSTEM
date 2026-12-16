"""Completed inspections retain a scoped, usable path to their reports."""
import io

from app import db
from app.models import AICatsUserIdentity, QCInspectionRecord, QCWorkOrder, QCWorkOrderAttachment
from app.services.qc_service import QCService


def test_completed_inspection_report_is_discoverable_and_viewable(
    app, client, login, base_data, tmp_path, monkeypatch,
):
    app.static_folder = str(tmp_path / 'static')
    monkeypatch.setattr(
        QCService, '_order_upload_root',
        lambda order_id: str(tmp_path / 'static' / 'uploads' / 'qc' / str(order_id)),
    )
    with app.app_context():
        order = QCWorkOrder(
            batch_no='REPORT-HISTORY', workpiece_name='Test workpiece', quantity=1,
            controller_id=base_data['superadmin_id'], inspector_id=base_data['superadmin_id'],
            status='qc_completed',
        )
        db.session.add(order)
        db.session.flush()
        item = QCWorkOrderAttachment(
            work_order_id=order.id, attach_type='drawing', title='Drawing',
            content='', file_path='drawings/d.png', file_type='png', sort_order=0,
        )
        db.session.add(item)
        db.session.commit()
        order_id, attachment_id = order.id, item.id

    login(base_data['superadmin_id'])
    response = client.post(
        f'/qc/quality-inspection/{order_id}',
        data={f'result_{attachment_id}': 'pass',
              f'report_file_{attachment_id}': (io.BytesIO(b'test-image'), '质量报告.jpg'),
              'submit_action': 'submit'},
        content_type='multipart/form-data',
    )
    assert response.status_code == 302
    with app.app_context():
        order = db.session.get(QCWorkOrder, order_id)
        assert order.status == 'inspection_completed'
        record = QCInspectionRecord.query.filter_by(work_order_id=order_id).one()
        assert record.report_file_path.endswith('.jpg')
        report_url = record.report_url

    assert b'REPORT-HISTORY' not in client.get('/qc/quality-inspection/').data
    history = client.get('/qc/quality-inspection/?view=history').get_data(as_text=True)
    assert 'REPORT-HISTORY' in history
    assert '查看检测文件' in history
    detail = client.get(f'/qc/quality-inspection/{order_id}').get_data(as_text=True)
    assert '已保存的检测文件' in detail
    assert '质量报告.jpg' in detail
    assert report_url in detail
    assert 'id="btn-submit-pass"' not in detail
    acceptance = client.get(f'/qc/acceptance/{order_id}').get_data(as_text=True)
    assert report_url in acceptance
    assert '查看文件' in acceptance
    image = client.get(report_url)
    assert image.status_code == 200
    assert image.mimetype == 'image/jpeg'
    assert image.data == b'test-image'

    login(base_data['other_sales_id'])
    assert client.get(report_url).status_code == 403
    assert client.get('/qc/quality-inspection/?view=history').status_code == 302


def test_old_report_without_extension_uses_stored_type(app, client, login, base_data, tmp_path):
    app.static_folder = str(tmp_path / 'static')
    with app.app_context():
        order = QCWorkOrder(
            batch_no='LEGACY-REPORT', workpiece_name='Legacy', quantity=1,
            controller_id=base_data['superadmin_id'], inspector_id=base_data['superadmin_id'],
            status='accepted',
        )
        db.session.add(order)
        db.session.flush()
        item = QCWorkOrderAttachment(
            work_order_id=order.id, attach_type='inspection_point', title='Guide',
            content='', file_path='', file_type='', sort_order=0,
        )
        db.session.add(item)
        db.session.flush()
        record = QCInspectionRecord(
            work_order_id=order.id, inspector_id=base_data['superadmin_id'], attachment_id=item.id,
            result='pass', report_file_path='reports/legacy_jpg', report_file_type='jpg',
            report_original_name='旧报告.jpg',
        )
        db.session.add(record)
        db.session.commit()
        report_url = record.report_url
        filename = tmp_path / 'static' / 'uploads' / 'qc' / str(order.id) / 'reports' / 'legacy_jpg'
        filename.parent.mkdir(parents=True)
        filename.write_bytes(b'legacy-image')

    login(base_data['superadmin_id'])
    response = client.get(report_url)
    assert response.status_code == 200
    assert response.mimetype == 'image/jpeg'
    assert response.data == b'legacy-image'
    login(base_data['other_sales_id'])
    assert client.get(report_url).status_code == 403


def test_inspection_history_respects_supplier_assignment(app, client, login, base_data):
    with app.app_context():
        supplier = base_data['owner_user_id']
        other = base_data['other_sales_id']
        db.session.add(AICatsUserIdentity(user_id=supplier, identity_code='supplier', status='active'))
        db.session.add_all([
            QCWorkOrder(batch_no='MY-COMPLETED', workpiece_name='Own', quantity=1,
                        controller_id=base_data['superadmin_id'], inspector_id=supplier, status='accepted'),
            QCWorkOrder(batch_no='OTHER-COMPLETED', workpiece_name='Other', quantity=1,
                        controller_id=base_data['superadmin_id'], inspector_id=other, status='accepted'),
        ])
        db.session.commit()
    login(supplier)
    response = client.get('/qc/quality-inspection/?view=history')
    assert response.status_code == 200
    assert b'MY-COMPLETED' in response.data
    assert b'OTHER-COMPLETED' not in response.data
