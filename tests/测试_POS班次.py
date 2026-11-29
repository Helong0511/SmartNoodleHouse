"""收银班次与日结逻辑测试。"""
from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.pos_shift_service import PosShiftService, _day_bounds, _money


def test_money_none():
    assert _money(None) == Decimal("0.00")


def test_day_bounds_default():
    start, end = _day_bounds(None)
    assert start < end
    assert (end - start).days == 1


@pytest.mark.asyncio
async def test_require_open_shift_missing():
    db = AsyncMock()
    PosShiftService.get_open_shift = AsyncMock(return_value=None)
    with pytest.raises(Exception) as ei:
        await PosShiftService.require_open_shift(db, operator_id=9, store_id=1)
    assert "开班" in str(ei.value)


@pytest.mark.asyncio
async def test_require_open_shift_store_mismatch():
    db = AsyncMock()
    shift = MagicMock()
    shift.store_id = 2
    PosShiftService.get_open_shift = AsyncMock(return_value=shift)
    with pytest.raises(Exception) as ei:
        await PosShiftService.require_open_shift(db, operator_id=9, store_id=1)
    assert "门店" in str(ei.value)


@pytest.mark.asyncio
async def test_require_open_shift_ok():
    db = AsyncMock()
    shift = MagicMock()
    shift.store_id = 1
    PosShiftService.get_open_shift = AsyncMock(return_value=shift)
    got = await PosShiftService.require_open_shift(db, operator_id=9, store_id=1)
    assert got is shift


@pytest.mark.asyncio
async def test_list_shift_orders_empty():
    from datetime import timezone

    db = AsyncMock()
    shift = MagicMock()
    shift.id = 1
    shift.operator_id = 2
    shift.opened_at = datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc)
    shift.closed_at = None

    count_result = MagicMock()
    count_result.scalar.return_value = 0
    list_result = MagicMock()
    list_result.scalars.return_value.all.return_value = []

    db.execute = AsyncMock(side_effect=[count_result, list_result])
    data = await PosShiftService.list_shift_orders(db, shift)
    assert data["total"] == 0
    assert data["items"] == []

 
@pytest.mark.asyncio
async def test_require_open_shift_for_update_locks_and_checks_store(monkeypatch):
    shift = MagicMock()
    shift.store_id = 4
    monkeypatch.setattr(PosShiftService, "get_open_shift_for_update", AsyncMock(return_value=shift))
    got = await PosShiftService.require_open_shift_for_update(
        AsyncMock(), operator_id=9, store_id=4
    )
    assert got is shift


@pytest.mark.asyncio
async def test_close_shift_refuses_pending_barcode_payment():
    from app.core.exceptions import AppException
    from datetime import timezone

    shift = MagicMock()
    shift.id = 12
    shift.operator_id = 9
    shift.status = "OPEN"
    shift.opened_at = datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc)

    locked_result = MagicMock()
    locked_result.scalar_one_or_none.return_value = shift
    pending_result = MagicMock()
    pending_result.scalars.return_value.all.return_value = [88]
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[locked_result, pending_result])

    with pytest.raises(AppException) as exc:
        await PosShiftService.close_shift(
            db, shift, closing_cash=Decimal("0"), remark=None, closed_by=9
        )

    assert exc.value.status_code == 409
    assert "待确认" in str(exc.value)

 
@pytest.mark.asyncio
async def test_shift_totals_use_current_read_and_include_late_callback_payment():
    from datetime import timezone
    from types import SimpleNamespace

    from sqlalchemy.dialects import mysql

    from app.services.pos_shift_service import _aggregate_payments

    since = datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc)
    closed_at = datetime(2026, 1, 1, 18, 0, tzinfo=timezone.utc)
    late_payment = SimpleNamespace(
        provider="WECHAT",
        amount=Decimal("15.00"),
        paid_at=datetime(2026, 1, 1, 18, 5, tzinfo=timezone.utc),
        cashier_shift_id=12,
    )
    result = MagicMock()
    result.scalars.return_value.all.return_value = [late_payment]
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)

    stats = await _aggregate_payments(
        db,
        operator_id=9,
        since=since,
        until=closed_at,
        store_id=4,
        cashier_shift_id=12,
    )

    statement = db.execute.await_args.args[0]
    compiled = str(statement.compile(dialect=mysql.dialect()))
    assert "FOR UPDATE" in compiled
    assert "cashier_shift_id" in compiled
    assert stats["total_wechat"] == Decimal("15.00")
    assert stats["total_amount"] == Decimal("15.00")


@pytest.mark.asyncio
async def test_my_today_summary_scopes_cash_refunds_to_effective_store():
    from types import SimpleNamespace
    from unittest.mock import patch

    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(store_id=7))
    db.scalar = AsyncMock(return_value=Decimal("2.00"))
    unattributed_result = MagicMock()
    unattributed_result.one.return_value = (0, Decimal("0.00"))
    db.execute = AsyncMock(return_value=unattributed_result)
    stats = {
        "total_cash": Decimal("10.00"),
        "total_wechat": Decimal("0.00"),
        "total_alipay": Decimal("0.00"),
        "total_amount": Decimal("10.00"),
    }
    with patch.object(
        PosShiftService, "get_open_shift", new_callable=AsyncMock, return_value=None
    ), patch(
        "app.services.pos_shift_service._aggregate_payments",
        new_callable=AsyncMock,
        return_value=stats,
    ):
        result = await PosShiftService.my_today_summary(db, operator_id=9)

    query = db.scalar.await_args.args[0]
    assert "cashier_shifts.store_id" in str(query)
    assert result["total_cash_refunds"] == "2.00"


@pytest.mark.asyncio
async def test_my_today_summary_does_not_filter_store_for_unbound_operator():
    from types import SimpleNamespace
    from unittest.mock import patch

    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(store_id=None))
    db.scalar = AsyncMock(return_value=Decimal("2.00"))
    unattributed_result = MagicMock()
    unattributed_result.one.return_value = (0, Decimal("0.00"))
    db.execute = AsyncMock(return_value=unattributed_result)
    stats = {
        "total_cash": Decimal("10.00"),
        "total_wechat": Decimal("0.00"),
        "total_alipay": Decimal("0.00"),
        "total_amount": Decimal("10.00"),
    }
    with patch.object(
        PosShiftService, "get_open_shift", new_callable=AsyncMock, return_value=None
    ), patch(
        "app.services.pos_shift_service._aggregate_payments",
        new_callable=AsyncMock,
        return_value=stats,
    ):
        await PosShiftService.my_today_summary(db, operator_id=9)

    query = db.scalar.await_args.args[0]
    assert "cashier_shifts.store_id" not in str(query)


@pytest.mark.asyncio
async def test_closed_shift_payload_includes_persisted_cash_refunds(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import patch
    import app.services.pos_shift_service as shift_service

    shift = SimpleNamespace(
        id=12, store_id=4, operator_id=9, opening_float=Decimal("100.00"),
        status="CLOSED", opened_at=None, closed_at=None,
        total_cash=Decimal("30.00"), total_wechat=Decimal("0.00"),
        total_alipay=Decimal("0.00"), total_amount=Decimal("30.00"),
        closing_cash=Decimal("125.00"), cash_difference=Decimal("0.00"),
        remark=None, closed_by=9,
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)
    with patch.object(
        shift_service, "_aggregate_cash_refunds",
        new_callable=AsyncMock, return_value=Decimal("5.00")
    ) as aggregate:
        payload = await PosShiftService.shift_payload(db, shift, live=False)

    aggregate.assert_awaited_once_with(db, cashier_shift_id=12, lock=False)
    assert payload["total_cash_refunds"] == "5.00"
    assert payload["expected_cash"] == "125.00"



@pytest.mark.asyncio
async def test_close_shift_refuses_unattributed_legacy_successful_cash_refund():
    from app.core.exceptions import AppException
    from datetime import timezone

    shift = MagicMock()
    shift.id = 12
    shift.operator_id = 9
    shift.store_id = 4
    shift.status = "OPEN"
    shift.opened_at = datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc)

    locked_result = MagicMock()
    locked_result.scalar_one_or_none.return_value = shift
    no_pending_refunds = MagicMock()
    no_pending_refunds.scalars.return_value.all.return_value = []
    legacy_success = MagicMock()
    legacy_success.scalars.return_value.all.return_value = [89]
    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[locked_result, no_pending_refunds, legacy_success]
    )

    with pytest.raises(AppException) as exc:
        await PosShiftService.close_shift(
            db, shift, closing_cash=Decimal("100.00"), remark=None, closed_by=9
        )

    assert exc.value.code == 40911
    assert "未绑定收银班次" in exc.value.message


@pytest.mark.asyncio
async def test_daily_settlement_surfaces_unattributed_successful_cash_refunds():
    from sqlalchemy.dialects import mysql

    shifts_result = MagicMock()
    shifts_result.scalars.return_value.all.return_value = []
    refunds_result = MagicMock()
    refunds_result.one.return_value = (2, Decimal("18.50"))
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[shifts_result, refunds_result])

    report = await PosShiftService.daily_settlement(
        db, store_id=7, date_str="2026-11-28"
    )

    query = db.execute.await_args_list[1].args[0]
    compiled = str(query.compile(dialect=mysql.dialect()))
    assert "cashier_shift_id IS NULL" in compiled
    assert "succeeded_at" in compiled
    assert "orders.store_id" in compiled
    assert report["unattributed_cash_refund_count"] == 2
    assert report["unattributed_cash_refunds"] == "18.50"
    assert report["total_cash_refunds"] == "0.00"
    assert report["expected_cash"] == "0.00"


@pytest.mark.asyncio
async def test_my_today_summary_surfaces_unattributed_cash_refunds_with_operator_and_store_scope():
    from types import SimpleNamespace
    from unittest.mock import patch
    from sqlalchemy.dialects import mysql

    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(store_id=7))
    db.scalar = AsyncMock(return_value=Decimal("2.00"))
    refund_result = MagicMock()
    refund_result.one.return_value = (3, Decimal("21.50"))
    db.execute = AsyncMock(return_value=refund_result)
    stats = {
        "total_cash": Decimal("10.00"),
        "total_wechat": Decimal("0.00"),
        "total_alipay": Decimal("0.00"),
        "total_amount": Decimal("10.00"),
    }
    with patch.object(
        PosShiftService, "get_open_shift", new_callable=AsyncMock, return_value=None
    ), patch(
        "app.services.pos_shift_service._aggregate_payments",
        new_callable=AsyncMock,
        return_value=stats,
    ):
        result = await PosShiftService.my_today_summary(db, operator_id=9)

    query = db.execute.await_args.args[0]
    compiled = str(query.compile(dialect=mysql.dialect()))
    assert "cashier_shift_id IS NULL" in compiled
    assert "payment_refunds.operator_id" in compiled
    assert "payments.operator_id" in compiled
    assert "orders.store_id" in compiled
    assert result["unattributed_cash_refund_count"] == 3
    assert result["unattributed_cash_refunds"] == "21.50"
