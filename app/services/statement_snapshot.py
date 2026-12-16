"""An issued statement always uses its own shipment rows and exact cent totals."""
import json
from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_HALF_UP

from app.models import Statement, StatementSnapshot, Transaction


class SnapshotError(ValueError):
    """The stored lines cannot substantiate the total on the statement."""


def cents(value) -> int:
    """Convert a recorded tax-inclusive line amount to integer cents once."""
    return int((Decimal(str(value)) * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class StatementLine:
    """Only the information required to reproduce a shipment on this statement."""
    id: int
    contract_id: int | None
    contract_no: str | None
    company_name: str
    department: str | None
    manager: str | None
    contract_created_at: str | None
    delivery_date: str
    product_code: str
    product_name: str | None
    product_model: str | None
    quantity: float
    unit: str
    price_with_tax: float
    amount_cents: int

    @classmethod
    def capture(cls, tx: Transaction) -> 'StatementLine':
        """Copy identifiers for tracing, never for looking up values on reprint."""
        contract = tx.contract
        return cls(
            id=tx.id, contract_id=tx.contract_id,
            contract_no=contract.contract_no if contract else tx.contract_no,
            company_name=tx.company_name or (contract.company_name if contract else ''),
            department=contract.department if contract else None,
            manager=contract.manager if contract else None,
            contract_created_at=contract.created_at.date().isoformat()
            if contract and contract.created_at else None,
            delivery_date=tx.delivery_date.isoformat(),
            product_code=tx.product_code, product_name=tx.product_name,
            product_model=tx.product_model, quantity=tx.quantity, unit=tx.unit,
            price_with_tax=tx.price_with_tax, amount_cents=cents(tx.total_price_with_tax),
        )

    @property
    def total_price_with_tax(self) -> float:
        """Convert to currency units for display and numeric Excel cells."""
        return self.amount_cents / 100

    def display_date(self, use_contract_created_at: bool) -> str:
        """Use the statement's original date basis."""
        if use_contract_created_at:
            return self.contract_created_at or '-'
        return self.delivery_date


def check_lines(statement: Statement, rows: list[StatementLine]) -> None:
    """Reject missing or duplicate shipments and discrepancies down to one cent."""
    if (len(rows) != statement.record_count or len({r.id for r in rows}) != len(rows)
            or any(type(r.amount_cents) is not int for r in rows)
            or sum(r.amount_cents for r in rows) != cents(statement.statement_total)):
        raise SnapshotError(f'对账单 {statement.statement_no} 的明细笔数或合计与原记录不符，请核对历史备份。')


def make_snapshot(statement: Statement, rows: list[StatementLine], source: str) -> StatementSnapshot:
    """Save the checked rows in their original display order."""
    check_lines(statement, rows)
    return StatementSnapshot(
        source=source,
        rows_json=json.dumps([asdict(row) for row in rows], ensure_ascii=False, allow_nan=False),
    )


def read_snapshot(statement: Statement) -> list[StatementLine]:
    """Never fall back to current contract data for an issued statement."""
    if statement.snapshot is None:
        raise SnapshotError(f'对账单 {statement.statement_no} 尚未归档，请先核对历史明细。')
    try:
        rows = [StatementLine(**data) for data in json.loads(statement.snapshot.rows_json)]
    except (TypeError, ValueError) as error:
        raise SnapshotError(f'对账单 {statement.statement_no} 的归档明细无法读取，请核对备份。') from error
    check_lines(statement, rows)
    return rows


def statement_groups(rows: list[StatementLine]) -> list[dict]:
    """Use identical group order, labels and subtotals on screen and in Excel."""
    groups = {}
    for row in rows:
        key = (row.contract_id, row.contract_no, row.company_name)
        groups.setdefault(key, []).append(row)
    result = []
    for group in groups.values():
        first = group[0]
        result.append({
            'contract_no': first.contract_no or '无合同关联',
            'company_name': first.company_name or '未知客户',
            'department': first.department,
            'manager': first.manager,
            'linked': first.contract_id is not None,
            'rows': group,
            'subtotal': sum(line.amount_cents for line in group) / 100,
        })
    return result
