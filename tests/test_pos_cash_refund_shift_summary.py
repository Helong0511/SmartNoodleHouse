"""Unit coverage for POS cash-refund reconciliation summaries."""
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.dialects import mysql

from app.services.pos_shift_service import PosShiftService


@pytest.mark.asyncio
async def test_my_today_summary_reports_unattributed_cash_refunds_in_operator_store_scope():
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(store_id=7))
    db.scalar = AsyncMock(return_value=Decimal("2.00"))
    result = MagicMock()
    result.one.return_value = (3, Decimal("21.50"))
    db.execute = AsyncMock(return_value=result)
    stats = {
        "total_cash": Decimal("10.00"),
        "total_wechat": Decimal("0.00"),
        "total_alipay": Decimal("0.00"),
        "total_other": Decimal("0.00"),
        "total_amount": Decimal("10.00"),
    }

    with patch.object(
        PosShiftService, "get_open_shift", new_callable=AsyncMock, return_value=None
    ), patch(
        "app.services.pos_shift_service._aggregate_payments",
        new_callable=AsyncMock,
        return_value=stats,
    ):
        summary = await PosShiftService.my_today_summary(db, operator_id=9)

    query = db.execute.await_args.args[0]
    compiled = str(query.compile(dialect=mysql.dialect()))
    assert "payment_refunds.cashier_shift_id IS NULL" in compiled
    assert "payment_refunds.operator_id" in compiled
    assert "payments.operator_id" in compiled
    assert "orders.store_id" in compiled
    assert summary["total_cash_refunds"] == "2.00"
    assert summary["unattributed_cash_refund_count"] == 3
    assert summary["unattributed_cash_refunds"] == "21.50"
