"""
合同服务类 - v1.2 核心
"""
from math import isfinite
from typing import Optional, List, Dict
from datetime import datetime, date, timezone, timedelta
from app import db
from app.models import Contract, ContractProduct, Transaction, Product, PaymentRecord
from app.services.contract_rules import (
    delivery_breakdown, filter_reminders, set_requirements, validate_delivery, validate_requirements,
)
from sqlalchemy.orm import selectinload


class ContractService:
    """合同服务类"""

    @staticmethod
    def _to_float2(value, default: float = 0.0) -> float:
        """将输入转换为两位小数浮点数。"""
        try:
            return round(float(value), 2)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _to_float4(value, default: float = 0.0) -> float:
        """Convert input to a float rounded to four decimal places."""
        try:
            return round(float(value), 4)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _normalize_product_type(value) -> Optional[str]:
        """规范化合同表单提交的产品类型。"""
        if isinstance(value, str):
            value = value.strip()
        return value or None

    @staticmethod
    def _resolve_contract_product_type(
        product: Optional[Product],
        provided_type
    ) -> Optional[str]:
        """确定合同产品快照中的产品类型。

        已存在产品优先使用产品库中的类型；历史产品库记录没有类型时，
        允许使用合同表单补录的类型修复旧数据。
        """
        catalog_type = ContractService._normalize_product_type(
            getattr(product, 'product_type', None)
        )
        provided = ContractService._normalize_product_type(provided_type)
        return catalog_type or provided

    @staticmethod
    def _normalize_contract_amounts(total_value: float, actual_received_value: float = None) -> tuple:
        """规范化合同总价、约定应收金额、折扣金额。"""
        total = ContractService._to_float2(total_value, 0.0)
        actual = total if actual_received_value is None else ContractService._to_float2(actual_received_value, total)
        actual = max(0.0, actual)
        discount = max(0.0, round(total - actual, 2))
        return total, actual, discount
    
    @staticmethod
    def create_contract(
        contract_data: dict,
        products_data: list,
        auto_commit: bool = True,
    ) -> Contract:
        """
        创建合同及发货产品计划
        
        Args:
            contract_data: 合同基础信息
                - contract_no: 合同编号
                - company_name: 公司名称
                - total_value: 合同总价（可选，自动计算）
                - remark: 初始备注
            products_data: 产品计划列表
                - product_code, product_name, product_model, product_type
                - quantity, unit, price
        
        Returns:
            创建的合同对象
            
        Raises:
            ValueError: 合同编号已存在
        """
        # 检查合同编号是否已存在
        existing = Contract.query.filter_by(contract_no=contract_data['contract_no']).first()
        if existing:
            raise ValueError(f"合同编号 '{contract_data['contract_no']}' 已存在")
        
        # 检查产品列表不能为空
        if not products_data:
            raise ValueError("请至少添加一种发货产品")
        
        try:
            # 计算合同总价，并规范实收/折扣金额
            calculated_total = sum(
                ContractService._to_float2(p.get('total', p.get('quantity', 0) * p.get('price', 0)))
                for p in products_data
            )
            requested_total = contract_data.get('total_value', calculated_total)
            requested_actual = contract_data.get('actual_received_value')
            total_value, actual_received_value, discount_value = ContractService._normalize_contract_amounts(
                requested_total,
                requested_actual if requested_actual is not None else requested_total
            )
            
            # 创建合同 [问题4] 添加归属人, [v1.4] 添加创建人
            contract = Contract(
                contract_no=contract_data['contract_no'],
                company_name=contract_data['company_name'],
                owner=contract_data.get('owner'),
                department=contract_data.get('department'),
                manager=contract_data.get('manager'),
                created_by_id=contract_data.get('created_by_id'),
                status='pending',
                total_value=total_value,
                actual_received_value=actual_received_value,
                discount_value=discount_value,
                remark=None
            )
            db.session.add(contract)
            db.session.flush()  # 获取 contract.id
            
            # 添加初始备注
            tz = timezone(timedelta(hours=8))
            now = datetime.now(tz).strftime('%Y-%m-%d %H:%M:%S')
            contract.remark = f"[{now}] 创建合同，计划发货 {len(products_data)} 种产品"
            set_requirements(contract, contract_data, contract_data.get('operator') or '创建人')
            
            # 创建产品计划 [v1.3] 自动保存新产品到产品库
            from app.services.product_service import ProductService
            for product_data in products_data:
                provided_product_type = ContractService._normalize_product_type(
                    product_data.get('product_type')
                )
                existing_product = ProductService.find_product_by_code(
                    product_data['product_code']
                )
                if existing_product:
                    product = existing_product
                    resolved_product_type = ContractService._resolve_contract_product_type(
                        product,
                        provided_product_type
                    )
                    if (
                        not ContractService._normalize_product_type(product.product_type)
                        and provided_product_type
                    ):
                        product.product_type = provided_product_type
                else:
                    product = ProductService.create_product(
                        product_code=product_data['product_code'],
                        product_name=product_data.get('product_name'),
                        product_model=product_data.get('product_model'),
                        product_type=provided_product_type,
                        default_price=(
                            float(product_data.get('price', 0))
                            if product_data.get('price')
                            else None
                        ),
                        auto_commit=False,
                    )
                    resolved_product_type = provided_product_type

                if product is not None and product.id is None:
                    db.session.flush()
                
                quantity = ContractService._to_float2(product_data.get('quantity', 0))
                price = ContractService._to_float4(product_data.get('price', 0))
                total = round(quantity * price, 2)
                
                cp = ContractProduct(
                    contract_id=contract.id,
                    product_id=product.id if product else None,
                    product_code=product_data['product_code'],
                    product_name=product_data.get('product_name'),
                    product_model=product_data.get('product_model'),
                    product_type=resolved_product_type,
                    quantity=quantity,
                    unit=product_data.get('unit', '个'),
                    price=price,
                    total=total,
                    remark=product_data.get('remark')
                )
                db.session.add(cp)
            
            if auto_commit:
                ContractService.check_completion(contract.id)
            return contract
            
        except Exception as e:
            db.session.rollback()
            raise e
    
    @staticmethod
    def update_contract(contract_id: int, data: dict, *, auto_commit: bool = True) -> Contract:
        """更新合同基础信息 [问题4] 支持归属人"""
        contract = Contract.query.get_or_404(contract_id)
        
        contract.contract_no = data.get('contract_no', contract.contract_no)
        contract.company_name = data.get('company_name', contract.company_name)
        
        # [问题4] 更新归属人
        if 'owner' in data:
            old_owner = contract.owner
            contract.owner = data['owner']
            if old_owner != data['owner']:
                if data['owner']:
                    contract.append_remark(f"归属人更新: {old_owner or '无'} -> {data['owner']}")
                else:
                    contract.append_remark(f"归属人更新: {old_owner or '无'} -> 无")
        
        if 'total_value' in data:
            contract.total_value = ContractService._to_float2(data['total_value'], contract.total_value or 0.0)

        if 'actual_received_value' in data or 'total_value' in data:
            total_value = contract.total_value or 0.0
            existing_actual = contract.actual_received_value
            actual_value = data.get('actual_received_value', existing_actual if existing_actual is not None else total_value)
            total_value, actual_value, discount_value = ContractService._normalize_contract_amounts(
                total_value,
                actual_value
            )
            contract.total_value = total_value
            contract.actual_received_value = actual_value
            contract.discount_value = discount_value
        
        # 追加备注
        if data.get('remark_append'):
            contract.append_remark(data['remark_append'])
        try:
            set_requirements(contract, data, data.get('operator') or '经办人')
            if auto_commit:
                validate_requirements(contract)
                ContractService.check_completion(contract.id)
        except ValueError:
            if auto_commit:
                db.session.rollback()
            raise
        return contract
    
    @staticmethod
    def add_transaction(
        contract_id: int,
        transaction_data: dict,
        is_new: bool = True,
        *, auto_commit: bool = True,
    ) -> Transaction:
        """
        向合同添加发货记录 [v1.3] 移除回款相关逻辑
        
        Args:
            contract_id: 合同ID
            transaction_data:
                - contract_product_id: 关联的产品计划ID
                - quantity, unit, price_with_tax
                - delivery_date, invoice_date
                - handler: 经手人（必填）
                - remark
            - is_new: 是否是新增记录（编辑时使用）
        
        Returns:
            创建的发货记录
            
        Raises:
            ValueError: 发货数量超过合同数量或缺少经手人
        """
        contract = Contract.query.get_or_404(contract_id)
        
        # 获取关联的产品计划
        cp_id = transaction_data.get('contract_product_id')
        cp = ContractProduct.query.get(cp_id) if cp_id else None
        if cp and cp.contract_id != contract_id:
            raise ValueError("发货记录关联的产品计划不属于当前合同")
        
        # 检查发货数量是否超过合同数量
        quantity = ContractService._to_float2(transaction_data.get('quantity', 0))
        if not cp:
            raise ValueError('请明确选择对应的产品计划行。')
        # Whole-form edits are validated once, after all replacements and deletions.
        if auto_commit and quantity > round(cp.quantity - cp.get_delivered_quantity(), 2):
            raise ValueError(f'产品 {cp.product_code} 的发货数量超过剩余未发数量。')

        if not isfinite(quantity) or quantity <= 0:
            raise ValueError("发货数量必须大于0")
        
        # 检查经手人
        handler = transaction_data.get('handler', '').strip()
        if not handler:
            raise ValueError("经手人不能为空")
        
        # 处理日期转换（字符串 -> date对象）
        def parse_date(date_val):
            if isinstance(date_val, str) and date_val:
                try:
                    return datetime.strptime(date_val, '%Y-%m-%d').date()
                except ValueError:
                    raise ValueError(f"日期格式错误: '{date_val}'，请使用 YYYY-MM-DD 格式")
            return date_val if isinstance(date_val, date) else None
        
        delivery_date = parse_date(transaction_data.get('delivery_date'))
        invoice_date = parse_date(transaction_data.get('invoice_date'))
        if auto_commit and invoice_date and contract.invoice_waived:
            raise ValueError('该合同不需要开票，请先修改开票设置。')
        
        if not delivery_date:
            raise ValueError("发货日期不能为空")
        
        # 获取产品编码（确保不为空）
        product_code = cp.product_code if cp else transaction_data.get('product_code', '').strip()
        if not product_code:
            raise ValueError("产品编码不能为空")

        delivery_batch_no = transaction_data.get('delivery_batch_no')
        if not delivery_batch_no:
            delivery_batch_no = (
                f"DB{contract_id}-{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
            )

        # 创建发货记录
        transaction = Transaction(
            contract_id=contract_id,
            contract_product_id=cp_id,
            company_name=contract.company_name,
            product_id=cp.product_id if cp else None,
            product_code=product_code,
            product_name=cp.product_name if cp else transaction_data.get('product_name'),
            product_model=cp.product_model if cp else transaction_data.get('product_model'),
            product_type=cp.product_type if cp else transaction_data.get('product_type'),
            quantity=quantity,
            unit=transaction_data.get('unit', cp.unit if cp else '个') or '个',
            price_with_tax=ContractService._to_float2(transaction_data.get('price_with_tax', 0)),
            handler=handler,
            delivery_date=delivery_date,
            delivery_batch_no=delivery_batch_no,
            invoice_date=invoice_date,
            remark=transaction_data.get('remark')
        )
        
        db.session.add(transaction)
        
        # 追加备注
        tz = timezone(timedelta(hours=8))
        now = datetime.now(tz).strftime('%Y-%m-%d %H:%M:%S')
        product_code = cp.product_code if cp else transaction_data.get('product_code', '未知')
        contract.append_remark(f"添加发货记录: {product_code} x{quantity}")
        
        db.session.flush()
        if cp:
            db.session.expire(cp, ["transactions"])
        if auto_commit:
            ContractService.check_completion(contract_id)
        
        return transaction
    
    @staticmethod
    def add_payment_record(contract_id: int, payment_data: dict, *, auto_commit: bool = True) -> 'PaymentRecord':
        """
        向合同添加回款记录 [v1.3]
        
        Args:
            contract_id: 合同ID
            payment_data:
                - payment_amount: 回款金额（必填）
                - payment_date: 回款日期（必填）
                - handler: 经手人
                - remark: 备注
        
        Returns:
            创建的回款记录
        """
        from app.models import PaymentRecord
        
        contract = Contract.query.get_or_404(contract_id)
        
        payment_amount = ContractService._to_float2(payment_data.get('payment_amount', 0))
        invoice_amount = ContractService._to_float2(payment_data.get('invoice_amount', 0))
        if not isfinite(payment_amount) or not isfinite(invoice_amount):
            raise ValueError('金额格式无效，请核对。')
        if payment_amount < 0:
            raise ValueError("回款金额不能为负数")
        if invoice_amount < 0:
            raise ValueError("开票金额不能为负数")
        if payment_amount == 0 and payment_data.get('payment_amount') in (None, ''):
            payment_amount = None
        if invoice_amount == 0 and payment_data.get('invoice_amount') in (None, ''):
            invoice_amount = None
        if auto_commit and payment_amount and contract.payment_waived:
            raise ValueError('该合同不需要回款，请先修改回款设置。')
        if auto_commit and invoice_amount and contract.invoice_waived:
            raise ValueError('该合同不需要开票，请先修改开票设置。')
        if payment_amount is None and invoice_amount is None:
            raise ValueError("回款金额和开票金额至少填写一个")
        
        # 处理日期
        def parse_date(date_val):
            if isinstance(date_val, str) and date_val:
                try:
                    return datetime.strptime(date_val, '%Y-%m-%d').date()
                except ValueError:
                    raise ValueError(f"日期格式错误: '{date_val}'，请使用 YYYY-MM-DD 格式")
            return date_val if isinstance(date_val, date) else None
        
        payment_date = parse_date(payment_data.get('payment_date'))
        invoice_date = (
            None
            if invoice_amount is None or invoice_amount <= 0
            else parse_date(payment_data.get('invoice_date'))
        )
        
        # 处理关联的产品计划 [v1.3] 支持contract_product_id 或 product_code
        contract_product_id = None
        cp_id_or_code = payment_data.get('contract_product_id')
        if cp_id_or_code:
            from app.models import ContractProduct
            # 先尝试作为整数ID查找
            try:
                cp_id = int(cp_id_or_code)
                cp = ContractProduct.query.get(cp_id)
                if cp and cp.contract_id == contract_id:
                    contract_product_id = cp.id
            except:
                # 如果转换失败，则作为 product_code 查找
                cp = ContractProduct.query.filter_by(
                    contract_id=contract_id,
                    product_code=cp_id_or_code
                ).first()
                if cp:
                    contract_product_id = cp.id
        
        # 创建回款记录
        payment = PaymentRecord(
            contract_id=contract_id,
            contract_product_id=contract_product_id,
            company_name=contract.company_name,
            payment_amount=payment_amount,
            invoice_amount=invoice_amount,
            payment_date=payment_date,
            invoice_date=invoice_date,
            handler=(payment_data.get('handler') or '').strip() or None,
            remark=payment_data.get('remark')
        )
        
        db.session.add(payment)
        
        # 追加备注
        tz = timezone(timedelta(hours=8))
        now = datetime.now(tz).strftime('%Y-%m-%d %H:%M:%S')
        summary_parts = []
        if payment_amount is not None:
            summary_parts.append(f"回款 {payment_amount:.2f}元")
        if invoice_amount is not None:
            summary_parts.append(f"开票 {invoice_amount:.2f}元")
        contract.append_remark(f"添加回款记录: {'，'.join(summary_parts)}")
        
        db.session.flush()
        if auto_commit:
            ContractService.check_completion(contract_id)
        
        return payment
    
    @staticmethod
    def get_statistics(contract_id: int) -> Dict:
        """
        获取合同统计信息
        
        Returns:
            {
                'products': [
                    {
                        'product_id': 1,
                        'product_code': 'P0001',
                        'product_name': '产品A',
                        'planned_qty': 100,
                        'delivered_qty': 60,
                        'remaining_qty': 40,
                        'planned_value': 10000,
                        'delivered_value': 6000,
                        'remaining_value': 4000
                    }
                ],
                'total_planned_qty': 100,
                'total_delivered_qty': 60,
                'total_remaining_qty': 40,
                'total_planned_value': 10000,
                'total_delivered_value': 6000,
                'total_remaining_value': 4000,
                'is_completed': False
            }
        """
        contract = Contract.query.get_or_404(contract_id)
        delivery = delivery_breakdown(contract)
        products_stats = delivery['products']
        total_planned_qty = sum(r['planned_qty'] for r in products_stats)
        total_delivered_qty = sum(t.quantity for t in contract.transactions)
        total_remaining_qty = sum(r['remaining_qty'] for r in products_stats)
        products_planned_value = sum(r['planned_value'] for r in products_stats)
        total_delivered_value = sum(t.total_price_with_tax or 0 for t in contract.transactions)
        total_remaining_value = sum(r['remaining_value'] for r in products_stats)
        # [v1.3] 从 PaymentRecord 表计算总回款金额
        total_planned_value = ContractService._to_float2(contract.total_value, products_planned_value)
        target_receivable_value = ContractService._to_float2(
            contract.actual_received_value if contract.actual_received_value is not None else total_planned_value,
            total_planned_value
        )
        discount_value = ContractService._to_float2(
            contract.discount_value,
            max(0.0, total_planned_value - target_receivable_value)
        )
        total_paid_value = ContractService._to_float2(
            sum((p.payment_amount or 0) for p in contract.payment_records)
        )
        total_unpaid_value = 0 if contract.payment_waived else ContractService._to_float2(target_receivable_value - total_paid_value)
        
        return {
            'products': products_stats,
            'total_planned_qty': ContractService._to_float2(total_planned_qty),
            'total_delivered_qty': ContractService._to_float2(total_delivered_qty),
            'total_remaining_qty': ContractService._to_float2(total_remaining_qty),
            'total_planned_value': total_planned_value,
            'target_receivable_value': target_receivable_value,
            'discount_value': discount_value,
            'total_delivered_value': ContractService._to_float2(total_delivered_value),
            'total_remaining_value': ContractService._to_float2(total_remaining_value),
            'total_paid_value': total_paid_value,  # [LOGIC-7] 已回款金额
            'total_unpaid_value': max(0, total_unpaid_value),  # [LOGIC-7] 未回款金额
            'is_completed': contract.status == 'completed',
            'unmatched': delivery['unmatched'],
            'invalid': delivery['invalid'],
            'excess': delivery['excess'],
            'invoice_status': contract.get_invoice_summary()['status'],
            'payment_waived': contract.payment_waived,
            'invoice_waived': contract.invoice_waived,
            'follow_ups': contract.follow_ups,
            'contract_status': contract.status,
            'delivery_status': contract.delivery_status,  # [LOGIC-7]
            'payment_status': contract.payment_status  # [LOGIC-7]
        }
    
    @staticmethod
    def check_completion(contract_id: int, *, auto_commit: bool = True,
                         validate_changes=False, previous_delivery=None) -> dict:
        """Recalculate on a write only. Invoicing and missing dates are separate reminders."""
        db.session.flush()
        db.session.expire_all()
        contract = db.session.get(Contract, contract_id)
        if not contract:
            return {'delivery_completed': False, 'payment_completed': False}
        delivery = delivery_breakdown(contract)
        if validate_changes:
            validate_delivery(delivery, previous_delivery)
        validate_requirements(contract)
        delivery_status = delivery['delivery_status']
        target = ContractService._to_float2(
            contract.actual_received_value if contract.actual_received_value is not None else contract.total_value)
        paid = round(sum(p.payment_amount or 0 for p in contract.payment_records), 2)
        if contract.payment_waived:
            payment_status = 'not_required'
        elif paid >= target:
            payment_status = 'completed'
        else:
            payment_status = 'partial' if paid > 0 else 'pending'
        payment_completed = payment_status in ('not_required', 'completed')
        old_delivery_status = contract.delivery_status
        old_payment_status = contract.payment_status
        
        contract.delivery_status = delivery_status
        contract.payment_status = payment_status
        
        # 如果发货和回款都完成，则合同总状态为完成
        if delivery_status == 'completed' and payment_completed:
            if contract.status != 'completed':
                contract.status = 'completed'
                contract.append_remark('合同完成：已逐行发货，回款已完成或无需回款')
        else:
            if contract.status == 'completed':
                contract.status = 'pending'
                contract.append_remark("合同状态更新：发货或回款未完成")
        
        # 记录状态变化
        if old_delivery_status != delivery_status:
            status_text = {'completed': '完成', 'partial': '部分', 'pending': '未'}[delivery_status]
            contract.append_remark(f"发货状态更新：{status_text}")
        
        if old_payment_status != payment_status:
            status_text = {'not_required': '不需要', 'completed': '完成', 'partial': '部分', 'pending': '未'}[payment_status]
            contract.append_remark(f"回款状态更新：{status_text}")
        
        if auto_commit:
            db.session.commit()
        
        return {
            'delivery_status': delivery_status,
            'payment_status': payment_status,
            'delivery_completed': delivery_status == 'completed',
            'payment_completed': payment_completed
        }
    
    @staticmethod
    def get_owner_list() -> list:
        """[问题4] 获取所有归属人列表"""
        owners = db.session.query(Contract.owner).filter(
            Contract.owner.isnot(None),
            Contract.owner != ''
        ).distinct().order_by(Contract.owner).all()
        return [o[0] for o in owners]
    
    @staticmethod
    def get_department_list() -> list:
        """[v1.3] 获取所有部门列表"""
        from app.models import Department
        departments = Department.query.order_by(Department.name).all()
        return [d.name for d in departments]
    
    @staticmethod
    def get_department_users(department_name: str = None) -> list:
        """[v1.5] 获取部门用户列表，用于PM选择负责人"""
        from app.models import User

        users = User.query.filter(User.is_active == True).order_by(User.real_name, User.username).all()
        result = []
        seen = set()
        for user in users:
            display_name = user.real_name or user.username
            for dept_name in user.department_names:
                if department_name and dept_name != department_name:
                    continue
                item = f"{dept_name} - {display_name}"
                if item not in seen:
                    seen.add(item)
                    result.append(item)
        return result
    
    @staticmethod
    def get_or_create_department(department_name: str) -> 'Department':
        """[v1.3] 获取或创建部门"""
        from app.models import Department
        dept = Department.query.filter_by(name=department_name).first()
        if not dept:
            dept = Department(name=department_name)
            db.session.add(dept)
            db.session.flush()
        return dept
    
    @staticmethod
    def validate_manager_for_department(department_name: str, manager_name: str) -> bool:
        """[v1.5] 验证负责人是否属于该部门（检查是否是部门成员）
        
        Args:
            department_name: 部门名称
            manager_name: 负责人姓名（real_name 或 username）
        
        Returns:
            如果负责人是该部门成员则返回True，否则返回False
        """
        from sqlalchemy import or_
        from app.models import User, Department, UserDepartment
        
        dept = Department.query.filter_by(name=department_name).first()
        if not dept:
            return False
        
        # 检查是否是部门成员（通过real_name或username匹配）
        user = User.query.outerjoin(
            UserDepartment, UserDepartment.user_id == User.id
        ).filter(
            or_(User.department_id == dept.id, UserDepartment.department_id == dept.id),
            User.is_active == True
        ).filter(
            (User.real_name == manager_name) | (User.username == manager_name)
        ).distinct().first()
        
        return user is not None
    
    @staticmethod
    def get_contract_list(
        page: int = 1,
        per_page: int = 20,
        contract_no: str = None,
        company_name: str = None,
        status: str = None,
        delivery_statuses: list = None,
        payment_statuses: list = None,
        invoice_statuses: list = None,
        owner: str = None,
        dept_or_manager: str = None,
        department: str | list[str] = None,
        created_by: int = None,
        todo: str = None,
    ):
        """[v1.3] 获取合同列表 - 支持按部门或负责人筛选, [v1.4] 添加权限过滤"""
        query = Contract.query.options(
            selectinload(Contract.contract_products), selectinload(Contract.transactions),
            selectinload(Contract.payment_records),
        )
        query = filter_reminders(query, todo)
        
        if contract_no:
            query = query.filter(Contract.contract_no.contains(contract_no))
        
        if company_name:
            query = query.filter(Contract.company_name.contains(company_name))
        
        if status:
            query = query.filter(Contract.status == status)

        if delivery_statuses:
            query = query.filter(Contract.delivery_status.in_(delivery_statuses))

        if payment_statuses:
            from sqlalchemy import or_
            ordinary = [s for s in payment_statuses if s in ('pending', 'partial', 'completed')]
            query = query.filter(or_(
                Contract.payment_waived if 'not_required' in payment_statuses else False,
                ~Contract.payment_waived & Contract.payment_status.in_(ordinary),
            ))
        # [问题4] 按归属人筛选（兼容旧版）
        if owner:
            query = query.filter(Contract.owner.contains(owner))
        
        # [v1.3] 按部门或负责人筛选
        if dept_or_manager:
            from sqlalchemy import or_
            query = query.filter(
                or_(
                    Contract.department.contains(dept_or_manager),
                    Contract.manager.contains(dept_or_manager)
                )
            )
        
        # [v1.4] 按部门筛选（权限过滤）
        if isinstance(department, (list, tuple, set)):
            department_names = [name for name in department if name]
            query = query.filter(
                Contract.department.in_(department_names)
                if department_names
                else False
            )
        elif department:
            query = query.filter(Contract.department == department)
        
        # [v1.4] 按创建人筛选（权限过滤）
        if created_by:
            query = query.filter(Contract.created_by_id == created_by)

        if invoice_statuses or todo == 'invoice':
            from sqlalchemy import case, func, or_

            payment_invoice_amount = db.session.query(
                func.coalesce(func.sum(PaymentRecord.invoice_amount), 0)
            ).filter(
                PaymentRecord.contract_id == Contract.id
            ).scalar_subquery()
            payment_invoice_exists = db.session.query(PaymentRecord.id).filter(
                PaymentRecord.contract_id == Contract.id,
                or_(
                    PaymentRecord.invoice_date.isnot(None),
                    PaymentRecord.invoice_amount > 0
                )
            ).exists()
            legacy_invoice_amount = db.session.query(
                func.coalesce(
                    func.sum(
                        case(
                            (Transaction.invoice_date.isnot(None), Transaction.total_price_with_tax),
                            else_=0,
                        )
                    ),
                    0,
                )
            ).filter(
                Transaction.contract_id == Contract.id
            ).scalar_subquery()
            legacy_invoice_exists = db.session.query(Transaction.id).filter(
                Transaction.contract_id == Contract.id,
                Transaction.invoice_date.isnot(None)
            ).exists()
            has_numeric_payment_invoice = payment_invoice_amount > 0
            has_invoice_expr = or_(payment_invoice_exists, legacy_invoice_exists)
            invoiced_amount_expr = case(
                (has_numeric_payment_invoice, payment_invoice_amount),
                (payment_invoice_exists, 0),
                else_=legacy_invoice_amount,
            )
            invoice_target_expr = func.coalesce(Contract.actual_received_value, Contract.total_value, 0)
            fully_invoiced_expr = (
                has_invoice_expr
                & or_(
                    invoice_target_expr <= 0,
                    invoiced_amount_expr >= invoice_target_expr - 0.005,
                )
            )
            partially_invoiced_expr = has_invoice_expr & ~fully_invoiced_expr
            if todo == 'invoice':
                query = query.filter(Contract.status == 'completed', ~Contract.invoice_waived, ~fully_invoiced_expr)
            invoice_filters = []
            requested = invoice_statuses or []
            if 'not_required' in requested:
                invoice_filters.append(Contract.invoice_waived)
            if 'invoiced' in requested:
                invoice_filters.append(~Contract.invoice_waived & fully_invoiced_expr)
            if 'partial' in requested:
                invoice_filters.append(~Contract.invoice_waived & partially_invoiced_expr)
            if 'not_invoiced' in requested:
                invoice_filters.append(~Contract.invoice_waived & ~has_invoice_expr)
            if invoice_filters:
                query = query.filter(or_(*invoice_filters))
        
        return query.order_by(Contract.created_at.desc()).paginate(
            page=page, per_page=per_page, error_out=False
        )
    
    @staticmethod
    def delete_contract(contract_id: int) -> bool:
        """删除合同（级联删除产品和交易记录）"""
        contract = Contract.query.get_or_404(contract_id)
        db.session.delete(contract)
        db.session.commit()
        return True
    
    @staticmethod
    def add_contract_product(contract_id: int, data: dict, *, auto_commit: bool = True) -> ContractProduct:
        """向合同添加产品计划 - [v1.3] 自动创建新产品到产品库"""
        from app.models import Product
        from app.services.product_service import ProductService
        
        contract = Contract.query.get_or_404(contract_id)
        
        provided_product_type = ContractService._normalize_product_type(
            data.get('product_type')
        )
        existing_product = ProductService.find_product_by_code(data['product_code'])
        if existing_product:
            product = existing_product
            is_new = False
            resolved_product_type = ContractService._resolve_contract_product_type(
                product,
                provided_product_type
            )
            if (
                not ContractService._normalize_product_type(product.product_type)
                and provided_product_type
            ):
                product.product_type = provided_product_type
        else:
            product = ProductService.create_product(
                product_code=data['product_code'],
                product_name=data.get('product_name'),
                product_model=data.get('product_model'),
                product_type=provided_product_type,
                default_price=(
                    float(data.get('price', 0))
                    if data.get('price')
                    else None
                ),
                auto_commit=False,
            )
            is_new = True
            resolved_product_type = provided_product_type

        if product is not None and product.id is None:
            db.session.flush()
        
        quantity = ContractService._to_float2(data.get('quantity', 0))
        price = ContractService._to_float4(data.get('price', 0))
        total = round(quantity * price, 2)
        
        cp = ContractProduct(
            contract_id=contract_id,
            product_id=product.id if product else None,
            product_code=data['product_code'],
            product_name=data.get('product_name'),
            product_model=data.get('product_model'),
            product_type=resolved_product_type,
            quantity=quantity,
            unit=data.get('unit', '个'),
            price=price,
            total=total,
            remark=data.get('remark')
        )
        
        db.session.add(cp)
        db.session.flush()
        db.session.expire(contract, ["contract_products"])
        
        # 更新合同总价与实收/折扣
        old_total = ContractService._to_float2(contract.total_value)
        old_actual = ContractService._to_float2(
            contract.actual_received_value if contract.actual_received_value is not None else old_total,
            old_total
        )
        auto_follow = abs(old_actual - old_total) < 0.01 and abs(ContractService._to_float2(contract.discount_value)) < 0.01
        new_total = ContractService._to_float2(sum(p.total for p in contract.contract_products))
        new_actual = new_total if auto_follow else old_actual
        new_total, new_actual, new_discount = ContractService._normalize_contract_amounts(new_total, new_actual)
        contract.total_value = new_total
        contract.actual_received_value = new_actual
        contract.discount_value = new_discount
        action = "新建产品并添加" if is_new else "添加"
        contract.append_remark(f"{action}产品计划: {data['product_code']} x{quantity}")
        
        if auto_commit:
            ContractService.check_completion(contract_id)
        return cp
    
    @staticmethod
    def update_contract_product(cp_id: int, data: dict, *, auto_commit: bool = True) -> ContractProduct:
        """[修复] 更新产品计划 - 移动到ContractService类中"""
        cp = ContractProduct.query.get_or_404(cp_id)
        prior = delivery_breakdown(cp.contract) if auto_commit else None

        from app.services.product_service import ProductService

        product_code = data.get('product_code', cp.product_code) or cp.product_code
        provided_product_type = ContractService._normalize_product_type(
            data.get('product_type')
        )
        catalog_product = ProductService.find_product_by_code(product_code)
        product = catalog_product

        if catalog_product:
            resolved_product_type = (
                ContractService._resolve_contract_product_type(
                    catalog_product,
                    provided_product_type
                )
                or cp.product_type
            )
            if (
                not ContractService._normalize_product_type(catalog_product.product_type)
                and provided_product_type
            ):
                catalog_product.product_type = provided_product_type
        elif product_code == cp.product_code:
            # 产品库中已删除的历史产品仍允许编辑合同快照。
            resolved_product_type = provided_product_type or cp.product_type
        else:
            if not provided_product_type:
                raise ValueError(f"产品 {product_code} 需要填写产品类型")
            product = ProductService.create_product(
                product_code=product_code,
                product_name=data.get('product_name'),
                product_model=data.get('product_model'),
                product_type=provided_product_type,
                default_price=(
                    float(data.get('price', 0))
                    if data.get('price')
                    else None
                ),
                auto_commit=False,
            )
            db.session.flush()
            resolved_product_type = provided_product_type

        cp.product_id = product.id if product else cp.product_id
        cp.product_code = product_code
        cp.product_name = data.get('product_name', cp.product_name)
        cp.product_model = data.get('product_model', cp.product_model)
        cp.product_type = resolved_product_type
        cp.quantity = ContractService._to_float2(data.get('quantity', cp.quantity), cp.quantity)
        cp.unit = data.get('unit', cp.unit)
        cp.price = ContractService._to_float4(data.get('price', cp.price), cp.price)
        cp.total = round(cp.quantity * cp.price, 2)
        if 'remark' in data:
            cp.remark = data.get('remark')
        
        db.session.flush()
        
        # 更新合同总价
        contract = Contract.query.get(cp.contract_id)
        if contract:
            old_total = ContractService._to_float2(contract.total_value)
            old_actual = ContractService._to_float2(
                contract.actual_received_value if contract.actual_received_value is not None else old_total,
                old_total
            )
            auto_follow = abs(old_actual - old_total) < 0.01 and abs(ContractService._to_float2(contract.discount_value)) < 0.01
            total = ContractService._to_float2(sum(p.total for p in contract.contract_products))
            new_actual = total if auto_follow else old_actual
            total, new_actual, new_discount = ContractService._normalize_contract_amounts(total, new_actual)
            contract.total_value = total
            contract.actual_received_value = new_actual
            contract.discount_value = new_discount
            contract.append_remark(f"修改产品计划: {cp.product_code}")
            if auto_commit:
                try:
                    ContractService.check_completion(cp.contract_id, validate_changes=True, previous_delivery=prior)
                except Exception:
                    db.session.rollback()
                    raise
        
        return cp
    
    @staticmethod
    def delete_contract_product(cp_id: int, *, auto_commit: bool = True) -> bool:
        """[修复] 删除产品计划（检查是否有交易记录）- 移动到ContractService类中"""
        cp = ContractProduct.query.get_or_404(cp_id)
        
        # 检查是否有交易记录
        if cp.transactions:
            return False  # 有关联交易，不能删除
        
        contract_id = cp.contract_id
        db.session.delete(cp)
        db.session.flush()
        
        # 更新合同备注
        contract = Contract.query.get(contract_id)
        if contract:
            db.session.expire(contract, ["contract_products"])
            old_total = ContractService._to_float2(contract.total_value)
            old_actual = ContractService._to_float2(
                contract.actual_received_value if contract.actual_received_value is not None else old_total,
                old_total
            )
            auto_follow = abs(old_actual - old_total) < 0.01 and abs(ContractService._to_float2(contract.discount_value)) < 0.01
            new_total = ContractService._to_float2(sum(p.total for p in contract.contract_products if p.id != cp.id))
            new_actual = new_total if auto_follow else old_actual
            new_total, new_actual, new_discount = ContractService._normalize_contract_amounts(new_total, new_actual)
            contract.total_value = new_total
            contract.actual_received_value = new_actual
            contract.discount_value = new_discount
            contract.append_remark(f"删除产品计划: {cp.product_code}")
        
        if auto_commit:
            ContractService.check_completion(contract_id)
        return True
    
    @staticmethod
    def get_contract_by_no(contract_no: str) -> Optional[Contract]:
        """根据编号获取合同"""
        return Contract.query.filter_by(contract_no=contract_no).first()
    

# [修复] ContractProductService 类保留但方法已移动到 ContractService
class ContractProductService:
    """合同产品计划服务类"""
    
    @staticmethod
    def update_contract_product(cp_id: int, data: dict) -> ContractProduct:
        """更新产品计划。"""
        return ContractService.update_contract_product(cp_id, data)
    
    @staticmethod
    def delete_contract_product(cp_id: int) -> bool:
        """删除产品计划（检查是否有交易记录）。"""
        return ContractService.delete_contract_product(cp_id)
