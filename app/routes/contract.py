"""
合同路由 - v1.3 核心（发货/回款分离）
"""
from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, send_file, g, current_app
import os
from datetime import datetime
from urllib.parse import urlsplit
from app.forms import ContractForm, ContractProductForm, ContractTransactionForm
from app.services.contract_service import ContractService, ContractProductService
from app.services.product_service import ProductService
from app.services.statement_service import StatementService
from app.utils.excel_export import export_delivery_note_to_excel
from app.models import Contract, ContractProduct, Transaction, PaymentRecord
from app import db
from app.utils.decorators import login_required, permission_required
from app.services.contract_save import ContractAttachments, StaleEdit, edit_version, require_current_version

contract_bp = Blueprint('contract', __name__, url_prefix='/contract')


def _uses_save_json() -> bool:
    """Identify saves made without navigating away from the edit form."""
    return request.headers.get('X-Requested-With') == 'XMLHttpRequest'


def _invalid_form(form):
    """Return validation errors without replacing the editor's draft."""
    errors = [message for messages in form.errors.values() for message in messages]
    return jsonify(success=False, error='；'.join(errors) or '请检查表单必填项。'), 400


def _save_failed(files, error):
    """Roll back all parts of this save, including files written before the error."""
    files.rollback()
    status = 409 if isinstance(error, StaleEdit) else 400
    if isinstance(error, ValueError):
        message = str(error)
    else:
        current_app.logger.exception('合同保存失败')
        message = '附件写入或数据库操作失败，本次修改未保存。请核对附件后重试。'
        status = 500
    if _uses_save_json():
        return jsonify(success=False, error=message), status
    if status == 409:
        return message, status, {'Content-Type': 'text/plain; charset=utf-8'}
    flash(f'保存失败：{message}', 'error')


def _finish_save(contract, files, message, *, return_to=None, logistics=False):
    """Commit the whole form once. Delete existing files only after commit."""
    if request.form.getlist('deleted_document_ids') and (
        logistics or not g.current_user.can_edit_contract_basic(contract)
    ):
        raise ValueError('您无权删除合同文件。')
    for field, rows in [('deleted_image_ids', contract.images),
                        ('deleted_document_ids', contract.contract_files)]:
        pending = set(request.form.getlist(field))
        for row in rows:
            if str(row.id) in pending:
                files.remove(row)
                pending.remove(str(row.id))
        if pending:
            raise StaleEdit('附件列表已变更，未保存，请打开最新版核对。')
    files.add(contract, request.files.getlist('images'), images=True)
    if not logistics:
        files.add(contract, request.files.getlist('contract_documents'), images=False)
    destination = url_for('contract.view_contract', id=contract.id, return_to=return_to)
    ContractService.check_completion(contract.id, auto_commit=False)
    files.commit()
    flash(message, 'success')
    if _uses_save_json():
        return jsonify(success=True, redirect=destination)
    return redirect(destination)


def _current_contract_list_url() -> str:
    """Return the current contract-list URL, preserving every active filter."""
    query_string = request.query_string.decode('utf-8')
    return f"{request.path}?{query_string}" if query_string else request.path


def _safe_contract_list_return_url() -> str:
    """Return a validated list URL and reject external or unrelated redirects."""
    default_url = url_for('contract.list_contracts')
    requested_url = (request.args.get('return_to') or '').strip()
    if not requested_url:
        return default_url

    parsed_url = urlsplit(requested_url)
    allowed_paths = {
        default_url,
        f"{default_url.rstrip('/')}/",
    }
    if (
        parsed_url.scheme
        or parsed_url.netloc
        or parsed_url.fragment
        or parsed_url.path not in allowed_paths
    ):
        return default_url

    return (
        f"{parsed_url.path}?{parsed_url.query}"
        if parsed_url.query
        else parsed_url.path
    )


def _get_multi_query_values(param_name: str) -> list:
    """读取 GET 多选参数，兼容重复参数与逗号拼接两种格式。"""
    values = []
    for raw_value in request.args.getlist(param_name):
        if not raw_value:
            continue
        for item in str(raw_value).split(','):
            normalized = item.strip()
            if normalized and normalized not in values:
                values.append(normalized)
    if values:
        return values
    csv_value = (request.args.get(param_name, '') or '').strip()
    if not csv_value:
        return []
    return [v.strip() for v in csv_value.split(',') if v.strip()]


def _to_float2(value, default: float = 0.0) -> float:
    """将输入转换为两位小数浮点数。"""
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return default


def _to_float4(value, default=0.0):
    """Convert input to a float rounded to four decimal places."""
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return default


def _to_float2_or_none(value):
    """将输入转换为两位小数；空值返回 None。"""
    if value in (None, ''):
        return None
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def _to_int(value, default=None):
    """将输入安全转换为整数，兼容 undefined/null/空字符串。"""
    if value is None:
        return default
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ('', 'undefined', 'null', 'none', 'nan'):
            return default
        value = normalized
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_non_negative_int(value, default: int = 0) -> int:
    """将输入转换为非负整数；异常或负数回退到默认值。"""
    parsed = _to_int(value, default)
    if parsed is None:
        return default
    return parsed if parsed >= 0 else default


def _resolve_contract_product(
    contract_products,
    *,
    product_ref=None,
    product_code=None,
    product_row_map=None,
    used_ids=None,
    current_product=None,
):
    """Resolve a contract product without collapsing duplicate product codes.

    Newer forms submit a stable row reference such as ``row:2``. Older forms
    submit only the product code, so keep a deterministic first-unused fallback
    for backwards compatibility.
    """
    product_row_map = product_row_map or {}
    used_ids = used_ids or set()
    normalized_ref = (str(product_ref).strip() if product_ref is not None else '')
    normalized_code = (str(product_code).strip() if product_code is not None else '')

    if normalized_ref.startswith('row:'):
        try:
            row_index = int(normalized_ref[4:])
        except (TypeError, ValueError):
            row_index = None
        if row_index is not None:
            mapped_id = product_row_map.get(row_index)
            if mapped_id is not None:
                for product in contract_products:
                    if product.id == mapped_id:
                        return product

    if normalized_ref.startswith('cp:'):
        try:
            product_id = int(normalized_ref[3:])
        except (TypeError, ValueError):
            product_id = None
        if product_id is not None:
            for product in contract_products:
                if product.id == product_id:
                    return product

    # Accept a raw numeric ID from integrations and older experimental forms.
    if normalized_ref.isdigit():
        product_id = int(normalized_ref)
        for product in contract_products:
            if product.id == product_id:
                return product

    if current_product is not None and (
        not normalized_code or current_product.product_code == normalized_code
    ):
        return current_product

    if normalized_code:
        candidates = [
            product
            for product in contract_products
            if product.product_code == normalized_code and product.id not in used_ids
        ]
        if candidates:
            return candidates[0]
        return next(
            (
                product
                for product in contract_products
                if product.product_code == normalized_code
            ),
            None,
        )

    return None


def _parse_optional_date(value):
    """解析可选日期字符串。"""
    if not value:
        return None
    return datetime.strptime(value, '%Y-%m-%d').date()


def _extract_product_row_payload(prefix: str, form_data) -> dict:
    """Read a product row and support either unit price or row total input."""
    product_code = form_data.get(f'{prefix}code') or form_data.get(f'{prefix}code_select')
    quantity = _to_float2(form_data.get(f'{prefix}quantity', 0))
    total_raw = form_data.get(f'{prefix}total')
    total = _to_float2(total_raw, None)
    price = _to_float4(form_data.get(f'{prefix}price'), None)

    if price is None and total is not None and quantity > 0:
        price = _to_float4(total / quantity, 0.0)
    if price is None:
        price = 0.0
    if total is None:
        total = _to_float2(quantity * price, 0.0)

    return {
        'product_code': product_code,
        'product_name': form_data.get(f'{prefix}name'),
        'product_model': form_data.get(f'{prefix}model'),
        'product_type': form_data.get(f'{prefix}type'),
        'quantity': quantity,
        'unit': form_data.get(f'{prefix}unit', '个'),
        'price': price,
        'total': total,
        'remark': form_data.get(f'{prefix}remark')
    }


def _build_delivery_note_no(contract: Contract) -> str:
    """生成发货单编号。"""
    return f"FH{contract.contract_no}-{datetime.now().strftime('%Y%m%d%H%M%S')}"


def _build_delivery_batch_no(contract: Contract) -> str:
    """生成一次保存内共用的发货批次号。"""
    return f"DB{contract.id}-{datetime.now().strftime('%Y%m%d%H%M%S%f')}"


def _get_delivery_note_transactions(contract: Contract):
    """获取发货单记录，默认只返回最新一次发货批次。

    历史记录没有批次号时保留兼容行为，仍显示合同全部历史记录。
    """
    query = Transaction.query.filter_by(contract_id=contract.id)
    requested_batch = (request.args.get('delivery_batch_no') or '').strip()
    show_all = request.args.get('all', '0') == '1'

    if requested_batch:
        query = query.filter(Transaction.delivery_batch_no == requested_batch)
    elif not show_all:
        latest_batch = query.filter(
            Transaction.delivery_batch_no.isnot(None),
            Transaction.delivery_batch_no != ''
        ).order_by(
            Transaction.created_at.desc(),
            Transaction.id.desc()
        ).first()
        if latest_batch:
            query = query.filter(
                Transaction.delivery_batch_no == latest_batch.delivery_batch_no
            )

    return query.order_by(
        Transaction.delivery_date.desc(),
        Transaction.id.desc()
    ).all()


def _extract_payment_row_payload(prefix: str, form_data, *, existing=None):
    """提取并校验单条回款记录表单数据。"""
    invoice_amount_field = f'{prefix}invoice_amount'
    payment_amount = _to_float2_or_none(form_data.get(f'{prefix}amount'))
    invoice_amount = _to_float2_or_none(form_data.get(invoice_amount_field))
    invoice_amount_submitted = invoice_amount_field in form_data
    if existing is not None:
        if f'{prefix}amount' not in form_data:
            payment_amount = existing.payment_amount
        if not invoice_amount_submitted:
            invoice_amount = existing.invoice_amount
    if payment_amount is not None and payment_amount < 0:
        raise ValueError("回款金额不能为负数")
    if invoice_amount is not None and invoice_amount < 0:
        raise ValueError("开票金额不能为负数")

    payment_date_raw = form_data.get(f'{prefix}date')
    invoice_date_raw = form_data.get(f'{prefix}invoice_date')
    remark = form_data.get(f'{prefix}remark')
    contract_product_code = (form_data.get(f'{prefix}contract_product_id') or '').strip() or None
    contract_product_ref = (
        (form_data.get(f'{prefix}contract_product_ref') or '').strip() or None
    )
    handler = (form_data.get(f'{prefix}handler') or '').strip() or None

    has_meaningful_input = any([
        payment_amount is not None,
        invoice_amount is not None,
        bool(payment_date_raw),
        bool(invoice_date_raw),
        bool((remark or '').strip()),
        bool(contract_product_code),
        bool(contract_product_ref),
    ])

    historical_date = (existing is not None and existing.invoice_date
                       and not (existing.invoice_amount or 0))
    if payment_amount is None and invoice_amount is None and not historical_date:
        if existing is not None or has_meaningful_input:
            raise ValueError("回款金额和开票金额至少填写一个")
        return None

    if historical_date and form_data.get(f'{prefix}clear_invoice_date') == '1':
        invoice_date = None
    elif historical_date:
        # A legacy invoice date may be the only evidence of an invoice.
        invoice_date = _parse_optional_date(invoice_date_raw) or existing.invoice_date
    elif invoice_amount_submitted and not invoice_amount:
        invoice_date = None
    elif existing is not None and f'{prefix}invoice_date' not in form_data:
        invoice_date = existing.invoice_date
    else:
        invoice_date = _parse_optional_date(invoice_date_raw)

    return {
        'payment_amount': payment_amount,
        'invoice_amount': invoice_amount,
        'payment_date': _parse_optional_date(payment_date_raw),
        'invoice_date': invoice_date,
        'handler': handler,
        'remark': remark,
        'contract_product_code': contract_product_code,
        'contract_product_ref': contract_product_ref,
    }


@contract_bp.route('/')
@contract_bp.route('/list')
@login_required
@permission_required('contract_view')
def list_contracts():
    """[v1.3] 合同列表 - 支持部门或负责人搜索，[v1.4] 添加权限过滤"""
    from flask import g
    
    page = request.args.get('page', 1, type=int)
    contract_no = request.args.get('contract_no', '')
    company_name = request.args.get('company_name', '')
    status = request.args.get('status', '')
    dept_or_manager = request.args.get('dept_or_manager', '')
    delivery_statuses = _get_multi_query_values('delivery_status')
    payment_statuses = _get_multi_query_values('payment_status')
    invoice_statuses = _get_multi_query_values('invoice_status')
    
    # [v1.4] 根据用户角色过滤合同
    user = g.current_user
    department_filter = None
    created_by_filter = None
    
    if user.is_department_pm():
        # 部门PM只能看到本部门的合同
        department_filter = user.department_names
    elif user.is_sales_manager():
        # 部门销售经理只能看到自己创建的合同
        created_by_filter = user.id
    # 超级管理员、总经理、物流经理可以看到所有合同
    
    pagination = ContractService.get_contract_list(
        page=page,
        per_page=20,
        contract_no=contract_no or None,
        company_name=company_name or None,
        status=status or None,
        delivery_statuses=delivery_statuses or None,
        payment_statuses=payment_statuses or None,
        invoice_statuses=invoice_statuses or None,
        dept_or_manager=dept_or_manager or None,
        department=department_filter,
        created_by=created_by_filter
    )
    
    companies = StatementService.get_company_list()
    
    return render_template('contract/list.html',
                          contracts=pagination.items,
                          pagination=pagination,
                          return_to=_current_contract_list_url(),
                          contract_no=contract_no,
                         company_name=company_name,
                         status=status,
                         delivery_statuses=delivery_statuses,
                         payment_statuses=payment_statuses,
                         invoice_statuses=invoice_statuses,
                         delivery_status_csv=','.join(delivery_statuses),
                         payment_status_csv=','.join(payment_statuses),
                         invoice_status_csv=','.join(invoice_statuses),
                         dept_or_manager=dept_or_manager,
                         companies=companies)


@contract_bp.route('/new', methods=['GET', 'POST'])
@login_required
@permission_required('contract_create')
def new_contract():
    """
    新增合同页面
    包含：合同信息、发货产品计划、交易记录
    """
    form = ContractForm()
    product_form = ContractProductForm()
    transaction_form = ContractTransactionForm()
    
    # 设置产品选择下拉
    product_form.product_id.choices = ProductService.get_product_choices()
    
    if form.validate_on_submit():
        files = ContractAttachments()
        try:
            # 获取合同基础信息 [问题4] 添加归属人
            contract_data = {
                'contract_no': form.contract_no.data,
                'company_name': form.company_name.data,
                'owner': form.owner.data.strip() if form.owner.data else None
            }
            actual_received_raw = request.form.get('actual_received_value')
            if actual_received_raw not in (None, ''):
                contract_data['actual_received_value'] = _to_float2(actual_received_raw)
            
            # Read product rows from the dynamic form.
            products_data = []
            product_row_indices = []
            product_count = _to_non_negative_int(request.form.get('product_count'), 0)

            for i in range(product_count):
                prefix = f'product_{i}_'
                product_data = _extract_product_row_payload(prefix, request.form)
                if product_data['product_code'] and product_data['quantity'] > 0:
                    existing_product = ProductService.find_product_by_code(
                        product_data['product_code']
                    )
                    if (
                        not existing_product
                        and not ContractService._normalize_product_type(
                            product_data.get('product_type')
                        )
                    ):
                        raise ValueError(
                            f"产品 {product_data['product_code']} 需要填写产品类型"
                        )
                    products_data.append(product_data)
                    product_row_indices.append(i)
            
            if not products_data:
                raise ValueError('请至少添加一种发货产品')
            
            # 处理部门/负责人 [v1.3] [v1.5] 简化逻辑，直接使用表单值
            department = request.form.get('department', '').strip()
            if g.current_user.is_department_pm() and department not in g.current_user.department_names:
                raise ValueError('所选部门不在当前账号的任职范围内')
            manager = request.form.get('manager', '').strip()
            if department:
                contract_data['department'] = department
            if manager:
                contract_data['manager'] = manager
            if department and manager:
                contract_data['owner'] = f"{department} - {manager}"
            
            # [v1.4] 记录合同创建人
            contract_data['created_by_id'] = g.current_user.id
            
            # 创建合同
            contract = ContractService.create_contract(contract_data, products_data, auto_commit=False)
            db.session.flush()
            created_contract_products = ContractProduct.query.filter_by(
                contract_id=contract.id
            ).order_by(ContractProduct.id.asc()).all()
            product_row_map = {
                row_index: product.id
                for row_index, product in zip(product_row_indices, created_contract_products)
            }
            used_contract_product_ids = set()

            # 添加发货记录（如果有）
            transaction_count = _to_non_negative_int(request.form.get('transaction_count'), 0)
            delivery_batch_no = (
                _build_delivery_batch_no(contract)
                if transaction_count > 0
                else None
            )
            for i in range(transaction_count):
                prefix = f'transaction_{i}_'
                product_code = request.form.get(f'{prefix}contract_product_id')
                if product_code:
                    contract_product = _resolve_contract_product(
                        created_contract_products,
                        product_ref=request.form.get(f'{prefix}contract_product_ref'),
                        product_code=product_code,
                        product_row_map=product_row_map,
                        used_ids=used_contract_product_ids,
                    )

                    if contract_product:
                        used_contract_product_ids.add(contract_product.id)
                        transaction_data = {
                            'contract_product_id': contract_product.id,
                            'quantity': _to_float2(request.form.get(f'{prefix}quantity', 0)),
                            'unit': request.form.get(f'{prefix}unit'),
                            'price_with_tax': _to_float2(request.form.get(f'{prefix}price', 0)),
                            'delivery_batch_no': delivery_batch_no,
                            'handler': request.form.get(f'{prefix}handler', '').strip(),
                            'delivery_date': request.form.get(f'{prefix}delivery_date'),
                            'invoice_date': request.form.get(f'{prefix}invoice_date') or None,
                            'remark': request.form.get(f'{prefix}remark')
                        }
                        if transaction_data['quantity'] > 0:
                            ContractService.add_transaction(contract.id, transaction_data, auto_commit=False)
            
            # 添加回款记录（如果有）[v1.3]
            payment_count = _to_non_negative_int(request.form.get('payment_count'), 0)
            for i in range(payment_count):
                prefix = f'payment_{i}_'
                payment_data = _extract_payment_row_payload(prefix, request.form)
                if payment_data:
                    contract_product = _resolve_contract_product(
                        created_contract_products,
                        product_ref=payment_data.pop('contract_product_ref', None),
                        product_code=payment_data.pop('contract_product_code', None),
                        product_row_map=product_row_map,
                        used_ids=used_contract_product_ids,
                    )
                    payment_data['contract_product_id'] = contract_product.id if contract_product else None
                    if contract_product:
                        used_contract_product_ids.add(contract_product.id)
                    ContractService.add_payment_record(contract.id, payment_data, auto_commit=False)

            return _finish_save(contract, files, f'合同 {contract.contract_no} 创建成功！')
        except Exception as error:
            failure = _save_failed(files, error)
            if failure:
                return failure
    elif request.method == 'POST' and _uses_save_json():
        return _invalid_form(form)
    
    companies = StatementService.get_company_list()
    products = ProductService.get_all_products()
    # [v1.4] 从部门管理模块获取部门列表
    from app.models import Department
    departments = Department.query.order_by(Department.name).all()
    owners = ContractService.get_owner_list()
    
    # [v1.4] 获取当前用户部门（用于自动填充）
    current_user_dept = None
    if g.current_user.department_names:
        current_user_dept = g.current_user.department_names[0]
    
    # [v1.5] 获取部门用户列表（用于PM选择负责人）
    current_user_departments = g.current_user.department_names
    department_users = [
        item.split(' - ', 1)[1]
        for item in ContractService.get_department_users()
        if ' - ' in item and item.split(' - ', 1)[0] in current_user_departments
    ]
    pm_managers = list(dict.fromkeys(department_users))
    
    # 兼容模板中的 managers 变量
    managers = ContractService.get_department_users()
    
    return render_template('contract/form.html',
                         form=form,
                         product_form=product_form,
                         transaction_form=transaction_form,
                         companies=companies,
                         products=products,
                         product_types=ProductService.get_product_types(),
                         departments=departments,
                         department_users=department_users,
                         managers=managers,
                         pm_managers=pm_managers,
                         owners=owners,
                         is_new=True,
                         current_user_dept=current_user_dept,
                         current_user_departments=current_user_departments,
                         current_user_manager=g.current_user.real_name or g.current_user.username)


@contract_bp.route('/<int:id>')
@login_required
@permission_required('contract_view')
def view_contract(id):
    """查看合同详情"""
    from flask import g
    contract = Contract.query.get_or_404(id)
    
    # [v1.4] 权限检查
    if not g.current_user.can_view_contract(contract):
        flash('您没有权限查看此合同', 'error')
        return redirect(url_for('contract.list_contracts'))
    
    stats = ContractService.get_statistics(id)
    return_to = _safe_contract_list_return_url()

    return render_template('contract/detail.html',
                          contract=contract,
                          stats=stats,
                          return_to=return_to)


@contract_bp.route('/<int:id>/edit', methods=['GET', 'POST'])
@login_required
@permission_required('contract_edit')
def edit_contract(id):
    """编辑合同 - 可继续添加交易记录"""
    from flask import g
    contract = Contract.query.get_or_404(id)
    return_to = _safe_contract_list_return_url()
    
    # [v1.4] 权限检查
    if not g.current_user.can_edit_contract(contract):
        flash('您没有权限编辑此合同', 'error')
        return redirect(url_for('contract.view_contract', id=id, return_to=return_to))
    form = ContractForm(obj=contract)
    transaction_form = ContractTransactionForm()
    
    # 设置交易表单的产品选择（从合同产品中）
    transaction_form.contract_product_id.choices = [
        (cp.id, f"{cp.product_code} - {cp.product_name or '未命名'} (计划:{cp.quantity})")
        for cp in contract.contract_products
    ]
    
    if form.validate_on_submit():
        files = ContractAttachments()
        try:
            require_current_version(contract, request.form.get('edit_version'))
            # [v1.5.2] 导入依赖
            from app.models import PaymentRecord
            from datetime import datetime, timezone, timedelta
            
            # 更新合同基础信息 [问题4] 添加归属人
            contract_data = {
                'contract_no': form.contract_no.data,
                'company_name': form.company_name.data,
                'owner': form.owner.data.strip() if form.owner.data else None
            }
            actual_received_raw = request.form.get('actual_received_value')
            if actual_received_raw not in (None, ''):
                contract_data['actual_received_value'] = _to_float2(actual_received_raw)
            ContractService.update_contract(id, contract_data, auto_commit=False)
            
            # Handle product plan edits and additions.
            product_count = _to_non_negative_int(request.form.get('product_count'), 0)
            existing_product_ids = {cp.id for cp in contract.contract_products}
            deleted_product_ids = {_to_int(v) for v in request.form.getlist('deleted_product_ids')}
            existing_products_by_code = {}
            for existing_cp in contract.contract_products:
                existing_products_by_code.setdefault(existing_cp.product_code, []).append(existing_cp)
            submitted_product_ids = set()
            product_row_map = {}

            for i in range(product_count):
                prefix = f'product_{i}_'
                product_data = _extract_product_row_payload(prefix, request.form)
                product_code = product_data['product_code']
                if not product_code:
                    continue

                product_id_raw = (request.form.get(f'{prefix}id') or '').strip()
                product_id = int(product_id_raw) if product_id_raw.isdigit() else None
                is_existing_contract_row = product_id in existing_product_ids

                if not is_existing_contract_row:
                    existing_product = ProductService.find_product_by_code(product_code)
                    if (
                        not existing_product
                        and not ContractService._normalize_product_type(
                            product_data.get('product_type')
                        )
                    ):
                        raise ValueError(
                            f"产品 {product_code} 需要填写产品类型"
                        )

                # 优先按前端提交的产品计划ID更新，避免修改产品编码时“保存后看似不生效”
                if is_existing_contract_row:
                    ContractService.update_contract_product(product_id, product_data, auto_commit=False)
                    submitted_product_ids.add(product_id)
                    product_row_map[i] = product_id
                    continue

                # 兼容旧前端：没有 product_id 时，按产品编码匹配“尚未被本次提交占用”的记录。
                # 同一产品编码允许存在多条计划，不能每次都取 first()，否则后续行会覆盖
                # 第一条并把其余记录误判为已删除。
                existing_cp = next(
                    (
                        candidate
                        for candidate in existing_products_by_code.get(product_code, [])
                        if candidate.id not in submitted_product_ids and candidate.id not in deleted_product_ids
                    ),
                    None,
                )
                if existing_cp:
                    ContractService.update_contract_product(existing_cp.id, product_data, auto_commit=False)
                    submitted_product_ids.add(existing_cp.id)
                    product_row_map[i] = existing_cp.id
                else:
                    existing_product = ProductService.find_product_by_code(product_code)
                    if (
                        not existing_product
                        and not ContractService._normalize_product_type(
                            product_data.get('product_type')
                        )
                    ):
                        raise ValueError(
                            f"产品 {product_code} 需要填写产品类型"
                        )
                    new_cp = ContractService.add_contract_product(id, product_data, auto_commit=False)
                    submitted_product_ids.add(new_cp.id)
                    product_row_map[i] = new_cp.id
            
            # Missing fields never imply deletion, even if a browser submits only part of a form.
            for cp_id in (deleted_product_ids & existing_product_ids) - submitted_product_ids:
                if not ContractService.delete_contract_product(cp_id, auto_commit=False):
                    raise ValueError('该产品仍有发货记录，不能直接删除。')
            
            # 处理发货记录 - 包括更新、新增和删除
            transaction_count = _to_non_negative_int(request.form.get('transaction_count'), 0)
            existing_transaction_ids = {
                t.id for t in Transaction.query.filter_by(contract_id=id).all()
            }
            submitted_transaction_ids = set()
            used_contract_product_ids = set()
            delivery_batch_no = None
            deleted_transaction_ids = set()
            for raw_id in request.form.getlist('deleted_transaction_ids'):
                trans_id = _to_int(raw_id)
                if trans_id in existing_transaction_ids:
                    deleted_transaction_ids.add(trans_id)
            
            for i in range(transaction_count):
                prefix = f'transaction_{i}_'
                trans_id = _to_int(request.form.get(f'{prefix}id'))  # 如果有id则是已有记录
                product_code = request.form.get(f'{prefix}contract_product_id')
                
                if trans_id is not None and trans_id in existing_transaction_ids:
                    submitted_transaction_ids.add(trans_id)
                    # [v1.4] 更新已有发货记录
                    if trans_id in existing_transaction_ids:
                        transaction = Transaction.query.filter_by(
                            id=trans_id,
                            contract_id=id
                        ).first()
                        if transaction:
                            selected_product_code = (request.form.get(f'{prefix}contract_product_id') or '').strip()
                            contract_products = ContractProduct.query.filter_by(
                                contract_id=id
                            ).order_by(ContractProduct.id.asc()).all()
                            selected_contract_product = _resolve_contract_product(
                                contract_products,
                                product_ref=request.form.get(f'{prefix}contract_product_ref'),
                                product_code=selected_product_code,
                                product_row_map=product_row_map,
                                used_ids=used_contract_product_ids,
                                current_product=transaction.contract_product,
                            )
                            if selected_contract_product:
                                used_contract_product_ids.add(selected_contract_product.id)
                                # 同步产品计划关联及冗余字段，避免“前端显示已变更但保存后回滚”
                                transaction.contract_product_id = selected_contract_product.id
                                transaction.product_id = selected_contract_product.product_id
                                transaction.product_code = selected_contract_product.product_code
                                transaction.product_name = selected_contract_product.product_name
                                transaction.product_model = selected_contract_product.product_model
                                transaction.product_type = selected_contract_product.product_type
                            elif selected_product_code:
                                current_app.logger.warning(
                                    f"[v1.5.3] Transaction update product not found: "
                                    f"contract_id={id}, product_code={selected_product_code}"
                                )

                            # 更新可编辑字段
                            quantity = request.form.get(f'{prefix}quantity')
                            if quantity is not None:
                                transaction.quantity = _to_float2(quantity, transaction.quantity)
                            
                            handler = request.form.get(f'{prefix}handler')
                            if handler is not None:
                                transaction.handler = handler.strip()
                            
                            delivery_date = request.form.get(f'{prefix}delivery_date')
                            if delivery_date:
                                transaction.delivery_date = datetime.strptime(delivery_date, '%Y-%m-%d').date()
                            
                            # 更新其他可选字段
                            price = request.form.get(f'{prefix}price')
                            if price not in (None, ''):
                                transaction.price_with_tax = _to_float2(price, transaction.price_with_tax)
                            elif selected_contract_product and selected_contract_product.price is not None:
                                transaction.price_with_tax = _to_float2(
                                    selected_contract_product.price,
                                    transaction.price_with_tax
                                )
                            
                            unit = request.form.get(f'{prefix}unit')
                            if unit:
                                transaction.unit = unit
                            elif selected_contract_product and selected_contract_product.unit:
                                transaction.unit = selected_contract_product.unit
                            
                            remark = request.form.get(f'{prefix}remark')
                            if remark is not None:
                                transaction.remark = remark
                            
                            # [v1.5.2] 恢复 invoice_date 处理
                            invoice_date = request.form.get(f'{prefix}invoice_date')
                            if invoice_date is not None:
                                transaction.invoice_date = (
                                    datetime.strptime(invoice_date, '%Y-%m-%d').date()
                                    if invoice_date
                                    else None
                                )
                        continue

                if product_code:
                    contract_products = ContractProduct.query.filter_by(
                        contract_id=id
                    ).order_by(ContractProduct.id.asc()).all()
                    contract_product = _resolve_contract_product(
                        contract_products,
                        product_ref=request.form.get(f'{prefix}contract_product_ref'),
                        product_code=product_code,
                        product_row_map=product_row_map,
                        used_ids=used_contract_product_ids,
                    )

                    # [v1.5.2] 调试日志
                    current_app.logger.info(f"[v1.5.2] Looking for ContractProduct: contract_id={id}, product_code={product_code}, found={contract_product is not None}")

                    if contract_product:
                        used_contract_product_ids.add(contract_product.id)
                        transaction_data = {
                            'contract_product_id': contract_product.id,
                            'quantity': _to_float2(request.form.get(f'{prefix}quantity', 0)),
                            'unit': request.form.get(f'{prefix}unit'),
                            'price_with_tax': _to_float2(request.form.get(f'{prefix}price', 0)),
                            'delivery_batch_no': delivery_batch_no,
                            'handler': request.form.get(f'{prefix}handler', '').strip(),
                            'delivery_date': request.form.get(f'{prefix}delivery_date'),
                            'invoice_date': request.form.get(f'{prefix}invoice_date') or None,
                            'remark': request.form.get(f'{prefix}remark')
                        }
                        # [v1.5.2] 添加调试和错误处理
                        current_app.logger.info(f"[v1.5.2] Creating transaction: {transaction_data}")
                        if transaction_data['quantity'] > 0:
                            try:
                                if delivery_batch_no is None:
                                    delivery_batch_no = _build_delivery_batch_no(contract)
                                    transaction_data['delivery_batch_no'] = delivery_batch_no
                                trans = ContractService.add_transaction(id, transaction_data, is_new=True, auto_commit=False)
                                current_app.logger.info(f"[v1.5.2] Transaction created: id={trans.id}")
                            except Exception as e:
                                current_app.logger.error(f"[v1.5.2] Error adding trans: {e}")
                                raise
                    else:
                        current_app.logger.error(f"[v1.5.2] ContractProduct not found: contract_id={id}, product_code={product_code}")
            
            # 删除未被提交的发货记录（已在页面上删除的）
            # 仅删除“提交前已存在”的记录，避免误删本次新增记录
            for trans in Transaction.query.filter_by(contract_id=id).all():
                if (
                    trans.id in deleted_transaction_ids
                    and trans.id in existing_transaction_ids
                    and trans.id not in submitted_transaction_ids
                ):
                    # [v1.3] 先删除关联的对账单明细，避免外键约束错误
                    for item in trans.statement_items:
                        db.session.delete(item)
                    db.session.delete(trans)
            
            # 处理回款记录 - 包括更新、新增和删除 [v1.3]
            payment_count = _to_non_negative_int(request.form.get('payment_count'), 0)
            existing_payment_ids = {p.id for p in contract.payment_records}
            submitted_payment_ids = set()
            
            for i in range(payment_count):
                prefix = f'payment_{i}_'
                payment_id = _to_int(request.form.get(f'{prefix}id'))
                
                if payment_id is not None:
                    submitted_payment_ids.add(payment_id)
                    # [v1.4] 更新已有回款记录
                    if payment_id in existing_payment_ids:
                        payment = PaymentRecord.query.get(payment_id)
                        if payment:
                            payment_data = _extract_payment_row_payload(prefix, request.form, existing=payment)
                            payment.payment_amount = payment_data['payment_amount']
                            payment.invoice_amount = payment_data['invoice_amount']
                            payment.payment_date = payment_data['payment_date']
                            payment.invoice_date = payment_data['invoice_date']
                            payment.handler = payment_data['handler']
                            payment.remark = payment_data['remark']

                            contract_products = ContractProduct.query.filter_by(
                                contract_id=id
                            ).order_by(ContractProduct.id.asc()).all()
                            cp = _resolve_contract_product(
                                contract_products,
                                product_ref=payment_data.get('contract_product_ref'),
                                product_code=payment_data.get('contract_product_code'),
                                product_row_map=product_row_map,
                                used_ids=used_contract_product_ids,
                                current_product=payment.contract_product,
                            )
                            payment.contract_product_id = cp.id if cp else None
                            if cp:
                                used_contract_product_ids.add(cp.id)
                        continue
                
                payment_data = _extract_payment_row_payload(prefix, request.form)
                if payment_data:
                    contract_products = ContractProduct.query.filter_by(
                        contract_id=id
                    ).order_by(ContractProduct.id.asc()).all()
                    cp = _resolve_contract_product(
                        contract_products,
                        product_ref=payment_data.get('contract_product_ref'),
                        product_code=payment_data.get('contract_product_code'),
                        product_row_map=product_row_map,
                        used_ids=used_contract_product_ids,
                    )
                    if cp:
                        used_contract_product_ids.add(cp.id)

                    new_payment = PaymentRecord(
                        contract_id=id,
                        contract_product_id=cp.id if cp else None,
                        company_name=contract.company_name,
                        payment_amount=payment_data['payment_amount'],
                        invoice_amount=payment_data['invoice_amount'],
                        payment_date=payment_data['payment_date'],
                        invoice_date=payment_data['invoice_date'],
                        handler=payment_data['handler'],
                        remark=payment_data['remark']
                    )
                    db.session.add(new_payment)
            
            deleted_payment_ids = {_to_int(v) for v in request.form.getlist('deleted_payment_ids')}
            for payment in contract.payment_records:
                if payment.id in deleted_payment_ids and payment.id not in submitted_payment_ids:
                    db.session.delete(payment)
            
            # 处理部门/负责人 [v1.3] [v1.5] 简化逻辑，直接使用表单值
            department = request.form.get('department', '').strip()
            if g.current_user.is_department_pm() and department not in g.current_user.department_names:
                raise ValueError('所选部门不在当前账号的任职范围内')
            manager = request.form.get('manager', '').strip()
            if department:
                contract.department = department
            if manager:
                contract.manager = manager
            if department and manager:
                contract.owner = f"{department} - {manager}"
            return _finish_save(contract, files, '合同更新成功！', return_to=return_to)
        except Exception as error:
            failure = _save_failed(files, error)
            if failure:
                return failure
    elif request.method == 'POST' and _uses_save_json():
        return _invalid_form(form)
    
    stats = ContractService.get_statistics(id)
    companies = StatementService.get_company_list()
    products = ProductService.get_all_products()
    # [v1.4] 从部门管理模块获取部门列表
    from app.models import Department
    departments = Department.query.order_by(Department.name).all()
    owners = ContractService.get_owner_list()
    
    # [v1.5] 获取部门用户列表（用于PM选择负责人）
    current_user_departments = g.current_user.department_names
    department_users = [
        item.split(' - ', 1)[1]
        for item in ContractService.get_department_users()
        if ' - ' in item and item.split(' - ', 1)[0] in current_user_departments
    ]
    pm_managers = list(dict.fromkeys(department_users))
    
    # 兼容模板中的 managers 变量
    managers = ContractService.get_department_users()
    
    return render_template('contract/form.html',
                         form=form,
                         transaction_form=transaction_form,
                         contract=contract,
                         edit_version=request.form.get('edit_version') if request.method == 'POST' else edit_version(contract),
                         stats=stats,
                         companies=companies,
                         products=products,
                         product_types=ProductService.get_product_types(),
                         departments=departments,
                         department_users=department_users,
                          managers=managers,
                          pm_managers=pm_managers,
                          owners=owners,
                          return_to=return_to,
                          is_new=False,
                         current_user_dept=(
                             contract.department
                             if contract.department in current_user_departments
                             else (current_user_departments[0] if current_user_departments else None)
                         ),
                         current_user_departments=current_user_departments,
                         current_user_manager=g.current_user.real_name or g.current_user.username)


@contract_bp.route('/<int:id>/logistics-edit', methods=['GET', 'POST'])
@login_required
def logistics_edit_contract(id):
    """[v1.4] 物流经理专用编辑页面 - 仅可编辑发货记录和附件"""
    from flask import g
    contract = Contract.query.get_or_404(id)
    return_to = _safe_contract_list_return_url()
    
    # 仅限物流经理访问
    if not g.current_user.is_logistics_manager():
        flash('此页面仅限物流经理访问', 'error')
        return redirect(url_for('contract.view_contract', id=id, return_to=return_to))
    
    if request.method == 'POST':
        files = ContractAttachments()
        try:
            require_current_version(contract, request.form.get('edit_version'))
            # 处理发货记录
            transaction_count = _to_non_negative_int(request.form.get('transaction_count'), 0)
            existing_transaction_ids = {
                t.id for t in Transaction.query.filter_by(contract_id=contract.id).all()
            }
            submitted_transaction_ids = set()
            used_contract_product_ids = set()
            delivery_batch_no = None
            deleted_transaction_ids = set()
            for raw_id in request.form.getlist('deleted_transaction_ids'):
                trans_id = _to_int(raw_id)
                if trans_id in existing_transaction_ids:
                    deleted_transaction_ids.add(trans_id)
            
            for i in range(transaction_count):
                prefix = f'transaction_{i}_'
                trans_id = _to_int(request.form.get(f'{prefix}id'))
                product_code = request.form.get(f'{prefix}contract_product_id')
                
                if trans_id is not None and trans_id in existing_transaction_ids:
                    # [v1.4] 更新已有发货记录
                    submitted_transaction_ids.add(trans_id)
                    transaction = Transaction.query.filter_by(
                        id=trans_id,
                        contract_id=contract.id
                    ).first()
                    if transaction:
                        selected_product_code = (product_code or '').strip()
                        contract_products = ContractProduct.query.filter_by(
                            contract_id=contract.id
                        ).order_by(ContractProduct.id.asc()).all()
                        selected_contract_product = _resolve_contract_product(
                            contract_products,
                            product_ref=request.form.get(f'{prefix}contract_product_ref'),
                            product_code=selected_product_code,
                            used_ids=used_contract_product_ids,
                            current_product=transaction.contract_product,
                        )
                        if selected_contract_product:
                            used_contract_product_ids.add(selected_contract_product.id)
                            # 同步产品计划关联及冗余字段，避免保存后产品信息未更新
                            transaction.contract_product_id = selected_contract_product.id
                            transaction.product_id = selected_contract_product.product_id
                            transaction.product_code = selected_contract_product.product_code
                            transaction.product_name = selected_contract_product.product_name
                            transaction.product_model = selected_contract_product.product_model
                            transaction.product_type = selected_contract_product.product_type
                        elif selected_product_code:
                            current_app.logger.warning(
                                f"[v1.5.3] Logistics update product not found: "
                                f"contract_id={contract.id}, product_code={selected_product_code}"
                            )

                        # 更新可编辑字段
                        quantity = _to_float2(request.form.get(f'{prefix}quantity', 0))
                        handler = request.form.get(f'{prefix}handler', '').strip()
                        delivery_date_str = request.form.get(f'{prefix}delivery_date')
                        
                        if quantity > 0:
                            transaction.quantity = quantity
                        if handler:
                            transaction.handler = handler
                        if delivery_date_str:
                            from datetime import datetime
                            transaction.delivery_date = datetime.strptime(delivery_date_str, '%Y-%m-%d').date()
                        
                        # 更新其他可选字段
                        price = request.form.get(f'{prefix}price')
                        if price not in (None, ''):
                            transaction.price_with_tax = _to_float2(price, transaction.price_with_tax)
                        elif selected_contract_product and selected_contract_product.price is not None:
                            transaction.price_with_tax = _to_float2(
                                selected_contract_product.price,
                                transaction.price_with_tax
                            )
                        
                        unit = request.form.get(f'{prefix}unit')
                        if unit:
                            transaction.unit = unit
                        elif selected_contract_product and selected_contract_product.unit:
                            transaction.unit = selected_contract_product.unit
                        
                        remark = request.form.get(f'{prefix}remark')
                        if remark is not None:
                            transaction.remark = remark

                        invoice_date = request.form.get(f'{prefix}invoice_date')
                        if invoice_date is not None:
                            from datetime import datetime
                            transaction.invoice_date = (
                                datetime.strptime(invoice_date, '%Y-%m-%d').date()
                                if invoice_date
                                else None
                            )
                    continue

                # 新增发货记录
                if product_code:
                    contract_products = ContractProduct.query.filter_by(
                        contract_id=contract.id
                    ).order_by(ContractProduct.id.asc()).all()
                    contract_product = _resolve_contract_product(
                        contract_products,
                        product_ref=request.form.get(f'{prefix}contract_product_ref'),
                        product_code=product_code,
                        used_ids=used_contract_product_ids,
                    )

                    if contract_product:
                        used_contract_product_ids.add(contract_product.id)
                        quantity = _to_float2(request.form.get(f'{prefix}quantity', 0))
                        handler = request.form.get(f'{prefix}handler', '').strip()
                        delivery_date_str = request.form.get(f'{prefix}delivery_date')
                        
                        if quantity > 0 and handler and delivery_date_str:
                            from datetime import datetime

                            if delivery_batch_no is None:
                                delivery_batch_no = _build_delivery_batch_no(contract)

                            delivery_date = datetime.strptime(delivery_date_str, '%Y-%m-%d').date()
                            
                            transaction = Transaction(
                                contract_id=contract.id,
                                contract_product_id=contract_product.id,
                                company_name=contract.company_name,
                                product_id=contract_product.product_id,
                                product_code=contract_product.product_code,
                                product_name=contract_product.product_name,
                                product_model=contract_product.product_model,
                                product_type=contract_product.product_type,
                                quantity=quantity,
                                unit=request.form.get(f'{prefix}unit') or contract_product.unit or '个',
                                price_with_tax=_to_float2(request.form.get(f'{prefix}price', 0)),
                                handler=handler,
                                delivery_date=delivery_date,
                                delivery_batch_no=delivery_batch_no,
                                invoice_date=(
                                    datetime.strptime(
                                        request.form.get(f'{prefix}invoice_date'),
                                        '%Y-%m-%d',
                                    ).date()
                                    if request.form.get(f'{prefix}invoice_date')
                                    else None
                                ),
                                remark=request.form.get(f'{prefix}remark')
                            )
                            db.session.add(transaction)
            
            # 删除未提交的发货记录
            # 仅删除“提交前已存在”的记录，避免误删本次新增记录
            for trans in Transaction.query.filter_by(contract_id=contract.id).all():
                if (
                    trans.id in deleted_transaction_ids
                    and trans.id in existing_transaction_ids
                    and trans.id not in submitted_transaction_ids
                ):
                    for item in trans.statement_items:
                        db.session.delete(item)
                    db.session.delete(trans)
            
            contract.append_remark(f"物流经理 [{g.current_user.real_name or g.current_user.username}] 更新了发货记录")
            return _finish_save(contract, files, '发货记录和附件保存成功！',
                                return_to=return_to, logistics=True)
        except Exception as error:
            failure = _save_failed(files, error)
            if failure:
                return failure
    
    return render_template(
        'contract/logistics_edit.html',
        contract=contract,
        edit_version=request.form.get('edit_version') if request.method == 'POST' else edit_version(contract),
        return_to=return_to,
    )


@contract_bp.route('/<int:id>/delete', methods=['POST'])
@login_required
def delete_contract(id):
    """删除合同"""
    contract = Contract.query.get_or_404(id)
    if not g.current_user.can_delete_contract(contract):
        flash('您没有权限删除此合同', 'error')
        return redirect(url_for('contract.list_contracts'))

    try:
        ContractService.delete_contract(id)
        flash('合同删除成功！', 'success')
    except Exception as e:
        flash(f'删除失败：{str(e)}', 'error')
    
    return redirect(url_for('contract.list_contracts'))


@contract_bp.route('/<int:contract_id>/file/<int:file_id>/delete', methods=['POST'])
@login_required
def delete_contract_file(contract_id, file_id):
    """[v1.4] 删除合同文件"""
    from app.models import ContractFile
    
    contract_file = ContractFile.query.get_or_404(file_id)
    contract = contract_file.contract
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    if contract_file.contract_id != contract_id:
        message = '文件与合同不匹配！'
        if is_ajax:
            return jsonify({'success': False, 'error': message}), 400
        flash(message, 'error')
        return redirect(url_for('contract.edit_contract', id=contract_id))
    
    # 权限与“编辑合同基础信息”保持一致，避免前端可见但后端拒绝。
    if not contract or not g.current_user.can_edit_contract_basic(contract):
        message = '您无权删除此文件！'
        if is_ajax:
            return jsonify({'success': False, 'error': message}), 403
        flash(message, 'error')
        return redirect(url_for('contract.edit_contract', id=contract_id))
    
    files = ContractAttachments()
    try:
        require_current_version(contract, request.form.get('edit_version'))
        deleted_filename = contract_file.filename
        files.remove(contract_file)
        files.commit()
        
        if is_ajax:
            return jsonify({'success': True, 'file_id': file_id, 'filename': deleted_filename})
        flash(f'文件 "{deleted_filename}" 删除成功！', 'success')
    except StaleEdit as error:
        files.rollback()
        return jsonify(success=False, error=str(error)), 409
    except Exception as e:
        files.rollback()
        if is_ajax:
            return jsonify({'success': False, 'error': str(e)}), 500
        flash(f'删除失败：{str(e)}', 'error')
    
    return redirect(url_for('contract.edit_contract', id=contract_id))


@contract_bp.route('/<int:contract_id>/file/<int:file_id>/download')
@login_required
def download_contract_file(contract_id, file_id):
    """[v1.4] 下载合同文件 - 物流经理无权限"""
    from app.models import ContractFile
    
    # 物流经理无权限
    if g.current_user.is_logistics_manager():
        flash('您无权下载合同文件！', 'error')
        return redirect(url_for('main.index'))
    
    contract_file = ContractFile.query.get_or_404(file_id)
    if contract_file.contract_id != contract_id:
        return '文件与合同不匹配', 404
    # 检查查看权限
    if not g.current_user.can_view_contract(contract_file.contract):
        flash('您无权查看此合同文件！', 'error')
        return redirect(url_for('main.index'))
    
    try:
        import os
        from flask import current_app, send_file
        
        file_path = os.path.join(current_app.static_folder, 'uploads', 'contract_documents',
                                 str(contract_id), contract_file.filepath)
        
        if not os.path.exists(file_path):
            flash('文件不存在！', 'error')
            return redirect(url_for('contract.edit_contract', id=contract_id))
        
        return send_file(file_path, as_attachment=True, download_name=contract_file.filename)
    except Exception as e:
        flash(f'下载失败：{str(e)}', 'error')
        return redirect(url_for('contract.edit_contract', id=contract_id))


# ============ API 接口 ============

@contract_bp.route('/api/stats/<int:id>')
@login_required
def api_get_stats(id):
    """API: 获取合同统计信息"""
    contract = Contract.query.get_or_404(id)
    if not g.current_user.can_view_contract(contract):
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    
    stats = ContractService.get_statistics(id)
    return jsonify(stats)


@contract_bp.route('/api/check-completion/<int:id>')
@login_required
def api_check_completion(id):
    """API: 检查合同完成状态"""
    contract = Contract.query.get_or_404(id)
    if not g.current_user.can_view_contract(contract):
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    
    is_completed = ContractService.check_completion(id)
    return jsonify({
        'is_completed': is_completed,
        'status': contract.status if contract else 'unknown'
    })


@contract_bp.route('/api/contract-products/<int:contract_id>')
@login_required
def api_get_contract_products(contract_id):
    """API: 获取合同产品列表（用于交易记录选择）"""
    contract = Contract.query.get_or_404(contract_id)
    if not g.current_user.can_view_contract(contract):
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    
    products = [
        {
            'id': cp.id,
            'product_code': cp.product_code,
            'product_name': cp.product_name,
            'planned_qty': cp.quantity,
            'delivered_qty': cp.get_delivered_quantity(),
            'remaining_qty': cp.get_remaining_quantity(),
            'unit': cp.unit,
            'price': cp.price
        }
        for cp in contract.contract_products
    ]
    return jsonify({'products': products})


@contract_bp.route('/api/append-remark/<int:id>', methods=['POST'])
@login_required
def api_append_remark(id):
    """API: 追加备注"""
    contract = Contract.query.get_or_404(id)
    if not g.current_user.can_edit_contract(contract):
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    
    payload = request.get_json(silent=True) or {}
    message = payload.get('message', '')
    if message:
        contract.append_remark(message)
        db.session.commit()
        return jsonify({'success': True})
    return jsonify({'success': False, 'error': 'No message provided'})


@contract_bp.route('/api/delete-image/<int:image_id>', methods=['POST'])
@login_required
def api_delete_image(image_id):
    """API: 删除合同图片"""
    from app.models import ContractImage
    try:
        image = ContractImage.query.get_or_404(image_id)
        contract = Contract.query.get(image.contract_id)
        if not contract or not g.current_user.can_edit_contract(contract):
            return jsonify({'success': False, 'error': 'forbidden'}), 403
        
        files = ContractAttachments()
        require_current_version(contract, request.form.get('edit_version'))
        files.remove(image)
        files.commit()
        return jsonify({'success': True})
    except StaleEdit as error:
        db.session.rollback()
        return jsonify(success=False, error=str(error)), 409
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)})


# ============ 发货单导出功能 ============


@contract_bp.route('/<int:id>/print-delivery-note')
@login_required
def print_delivery_note(id):
    """渲染可直接打印的发货单页面。"""
    contract = Contract.query.get_or_404(id)
    if not g.current_user.can_view_contract(contract):
        flash('您没有权限查看此合同的发货单', 'error')
        return redirect(url_for('contract.list_contracts'))

    transactions = _get_delivery_note_transactions(contract)
    if not transactions:
        flash('没有发货记录，无法打印发货单', 'warning')
        return redirect(url_for('contract.view_contract', id=id))

    note_no = _build_delivery_note_no(contract)
    auto_print = request.args.get('autoprint', '1') != '0'
    embedded = request.args.get('embedded', '0') == '1'
    return render_template(
        'contract/delivery_note_print.html',
        contract=contract,
        transactions=transactions,
        note_no=note_no,
        auto_print=auto_print,
        embedded=embedded,
        generated_at=datetime.now(),
    )


@contract_bp.route('/<int:id>/export-delivery-note')
@login_required
def export_delivery_note(id):
    """导出发货单为Excel文件 [v1.3]"""
    from flask import current_app
    
    contract = Contract.query.get_or_404(id)
    if not g.current_user.can_view_contract(contract):
        flash('您没有权限导出此合同的发货单', 'error')
        return redirect(url_for('contract.list_contracts'))
    
    transactions = _get_delivery_note_transactions(contract)
    if not transactions:
        flash('没有发货记录，无法导出发货单', 'warning')
        return redirect(url_for('contract.view_contract', id=id))
    
    # 生成发货单编号
    note_no = _build_delivery_note_no(contract)
    
    # 输出文件路径
    filename = f"发货单_{contract.contract_no}_{datetime.now().strftime('%Y%m%d%H%M%S')}.xlsx"
    output_path = os.path.join(current_app.root_path, '..', 'exports', filename)
    output_path = os.path.abspath(output_path)
    
    # 确保exports目录存在
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    
    # 导出发货单
    export_delivery_note_to_excel(contract, transactions, output_path, note_no)
    
    # 返回文件
    return send_file(
        output_path,
        as_attachment=True,
        download_name=filename,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
