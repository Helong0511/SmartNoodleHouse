"""营收统计辅助函数单元测试。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.revenue_stats import (
    build_period_stats,
    delivery_kpi,
    member_discount_since,
    new_store_customers_since,
    order_amount_stats_since,
    resolve_period,
)

_TZ = timezone(timedelta(hours=8))


def test_resolve_period_today():
    since, until, label = resolve_period("today")
    assert label == "今日"
    assert until >= since


def test_resolve_period_month():
    since, until, label = resolve_period("month")
    assert label == "本月"
    assert since.day == 1


def test_resolve_period_yesterday():
    since, until, label = resolve_period("yesterday")
    assert label == "昨日"
    assert until > since


@pytest.mark.asyncio
async def test_member_discount_since_returns_money():
    db = MagicMock()
    db.scalar = AsyncMock(return_value=Decimal("12.50"))
    result = await member_discount_since(db, since=MagicMock())
    assert result == Decimal("12.50")


@pytest.mark.asyncio
async def test_member_discount_since_empty():
    db = MagicMock()
    db.scalar = AsyncMock(return_value=None)
    result = await member_discount_since(db, since=MagicMock(), store_id=1)
    assert result == Decimal("0.00")


@pytest.mark.asyncio
async def test_order_amount_stats_since():
    db = MagicMock()
    row = MagicMock()
    row.one.return_value = (
        Decimal("1000.00"),
        Decimal("20.00"),
        Decimal("15.00"),
        Decimal("10.00"),
        Decimal("955.00"),
        Decimal("5.00"),
    )
    db.execute = AsyncMock(return_value=row)
    result = await order_amount_stats_since(db, since=MagicMock())
    assert result["member_discount"] == Decimal("20.00")
    assert result["coupon_discount"] == Decimal("15.00")
    assert result["voucher_discount"] == Decimal("10.00")
    assert result["total_discount"] == Decimal("45.00")


@pytest.mark.asyncio
async def test_new_store_customers_since_with_until():
    db = MagicMock()
    db.scalar = AsyncMock(return_value=1)
    since = datetime(2026, 8, 28, 0, 0, tzinfo=_TZ)
    until = datetime(2026, 8, 29, 0, 0, tzinfo=_TZ)
    result = await new_store_customers_since(db, since=since, until=until, store_id=1)
    assert result == 1
    db.scalar.assert_awaited_once()


@pytest.mark.asyncio
async def test_build_period_stats_passes_until_to_new_store_customers():
    db = MagicMock()
    since = datetime(2026, 8, 28, 0, 0, tzinfo=_TZ)
    until = datetime(2026, 8, 29, 0, 0, tzinfo=_TZ)
    with patch(
        "app.services.revenue_stats.placed_order_count_since", new_callable=AsyncMock, return_value=0
    ), patch(
        "app.services.revenue_stats.paid_order_count_since", new_callable=AsyncMock, return_value=0
    ), patch(
        "app.services.revenue_stats._ledger_has_entries_since",
        new_callable=AsyncMock,
        return_value=False,
    ), patch(
        "app.services.revenue_stats.gross_revenue_since",
        new_callable=AsyncMock,
        return_value=Decimal("0"),
    ), patch(
        "app.services.revenue_stats.refunded_since", new_callable=AsyncMock, return_value=Decimal("0")
    ), patch(
        "app.services.revenue_stats.order_amount_stats_since",
        new_callable=AsyncMock,
        return_value={
            "subtotal": Decimal("0"),
            "member_discount": Decimal("0"),
            "coupon_discount": Decimal("0"),
            "voucher_discount": Decimal("0"),
            "total_discount": Decimal("0"),
            "payable_amount": Decimal("0"),
            "packing_fee": Decimal("0"),
        },
    ), patch(
        "app.services.revenue_stats.new_registered_members_since", new_callable=AsyncMock, return_value=0
    ), patch(
        "app.services.revenue_stats.new_store_customers_since", new_callable=AsyncMock, return_value=3
    ) as mock_new:
        stats = await build_period_stats(
            db, since=since, until=until, period_label="昨日", store_id=1
        )
        mock_new.assert_awaited_once_with(db, since=since, until=until, store_id=1)
        assert stats["new_store_customers"] == 3


@pytest.mark.asyncio
async def test_delivery_kpi_status_counts_use_period_when_until_set():
    db = MagicMock()
    since = datetime(2026, 8, 28, 0, 0, tzinfo=_TZ)
    until = datetime(2026, 8, 29, 0, 0, tzinfo=_TZ)
    scalar_results = iter([0, 0, 0, 0, 0, 0, 0])
    db.scalar = AsyncMock(side_effect=lambda *_: next(scalar_results, 0))
    with patch(
        "app.services.revenue_stats.gross_revenue_since",
        new_callable=AsyncMock,
        return_value=Decimal("100.00"),
    ) as mock_gross, patch(
        "app.services.revenue_stats.refunded_since",
        new_callable=AsyncMock,
        return_value=Decimal("150.00"),
    ) as mock_refunded, patch(
        "app.services.revenue_stats.member_discount_since",
        new_callable=AsyncMock,
        return_value=Decimal("0"),
    ):
        result = await delivery_kpi(db, since=since, until=until, store_id=1)
        assert result["pending"] == 0
        assert result["revenue"] == "-50.00"
        mock_gross.assert_awaited_once_with(
            db, since=since, until=until, store_id=1, channels=["MEITUAN", "ELEME"]
        )
        mock_refunded.assert_awaited_once_with(
            db, since=since, until=until, store_id=1, channels=["MEITUAN", "ELEME"]
        )
        stmts = [call.args[0] for call in db.scalar.call_args_list if call.args]
        period_sql = " ".join(str(s) for s in stmts)
        assert "created_at" in period_sql


@pytest.mark.asyncio
async def test_delivery_kpi_status_counts_live_snapshot_without_until():
    db = MagicMock()
    since = datetime(2026, 8, 29, 0, 0, tzinfo=_TZ)
    scalar_results = iter([0, 5, 1, 2, 0, 0, 0, 0, 0])
    db.scalar = AsyncMock(side_effect=lambda *_: next(scalar_results, 0))
    with patch(
        "app.services.revenue_stats._ledger_has_entries_since",
        new_callable=AsyncMock,
        return_value=False,
    ), patch(
        "app.services.revenue_stats.gross_revenue_since",
        new_callable=AsyncMock,
        return_value=Decimal("0"),
    ), patch(
        "app.services.revenue_stats.refunded_since", new_callable=AsyncMock, return_value=Decimal("0")
    ), patch(
        "app.services.revenue_stats.member_discount_since",
        new_callable=AsyncMock,
        return_value=Decimal("0"),
    ):
        result = await delivery_kpi(db, since=since, until=None, store_id=1)
        assert result["pending"] == 5
        stmts = [call.args[0] for call in db.scalar.call_args_list if call.args]
        status_stmt = str(stmts[1])
        assert "created_at" not in status_stmt


@pytest.mark.asyncio
async def test_gross_revenue_merges_ledger_and_uncovered_payments():
    from app.services.revenue_stats import gross_revenue_since

    db = MagicMock()
    db.scalar = AsyncMock(side_effect=[Decimal("100.00"), Decimal("40.00")])
    result = await gross_revenue_since(
        db, since=datetime(2026, 8, 1, tzinfo=_TZ), store_id=7
    )
    assert result == Decimal("140.00")
    ledger_sql, legacy_sql = [str(call.args[0]) for call in db.scalar.await_args_list]
    assert "financial_ledger.store_id" in ledger_sql
    assert "coalesce(payments.paid_at, financial_ledger.created_at)" in ledger_sql
    assert "NOT (EXISTS" in legacy_sql
    assert "financial_ledger.payment_id = payments.id" in legacy_sql


@pytest.mark.asyncio
async def test_refunded_merges_ledger_and_uncovered_refunds_by_refund_id():
    from app.services.revenue_stats import refunded_since

    db = MagicMock()
    db.scalar = AsyncMock(side_effect=[Decimal("15.00"), Decimal("5.00")])
    result = await refunded_since(
        db, since=datetime(2026, 8, 1, tzinfo=_TZ), store_id=7
    )
    assert result == Decimal("20.00")
    ledger_sql, legacy_sql = [str(call.args[0]) for call in db.scalar.await_args_list]
    assert "financial_ledger.store_id" in ledger_sql
    assert "coalesce(payment_refunds.succeeded_at, payment_refunds.created_at, financial_ledger.created_at)" in ledger_sql
    assert "NOT (EXISTS" in legacy_sql
    assert "financial_ledger.refund_id = payment_refunds.id" in legacy_sql

@pytest.mark.asyncio
async def test_payment_channel_ledger_windows_use_business_event_timestamps():
    from app.services.revenue_stats import payment_channel_stats

    db = MagicMock()
    result = MagicMock()
    result.all.return_value = []
    db.execute = AsyncMock(return_value=result)
    since = datetime(2026, 8, 1, tzinfo=_TZ)
    until = datetime(2026, 8, 2, tzinfo=_TZ)

    await payment_channel_stats(db, since=since, until=until, store_id=7)

    sale_ledger_sql, sale_legacy_sql, refund_ledger_sql, refund_legacy_sql = [
        str(call.args[0]) for call in db.execute.await_args_list
    ]
    assert "coalesce(payments.paid_at, financial_ledger.created_at)" in sale_ledger_sql
    assert "coalesce(payments.paid_at, financial_ledger.created_at) <" in sale_ledger_sql
    assert "coalesce(payment_refunds.succeeded_at, payment_refunds.created_at, financial_ledger.created_at)" in refund_ledger_sql
    assert "payment_refunds.succeeded_at" in refund_ledger_sql
    assert "NOT (EXISTS" in sale_legacy_sql
    assert "NOT (EXISTS" in refund_legacy_sql

@pytest.mark.mysql
@pytest.mark.asyncio
async def test_revenue_aggregation_queries_execute_on_mysql(db_session):
    """Run the mixed ledger/legacy aggregation SQL against the CI MySQL 8 service."""
    from app.services.revenue_stats import (
        gross_revenue_since,
        payment_channel_stats,
        refunded_since,
    )

    since = datetime(2026, 8, 1, tzinfo=_TZ)
    until = datetime(2026, 8, 2, tzinfo=_TZ)
    assert await gross_revenue_since(db_session, since=since, until=until) == Decimal("0.00")
    assert await refunded_since(db_session, since=since, until=until) == Decimal("0.00")
    channels = await payment_channel_stats(db_session, since=since, until=until)
    assert {item["provider"] for item in channels} >= {"WECHAT", "ALIPAY", "CASH", "MIXED"}
    assert all(item["count"] == 0 for item in channels)



@pytest.mark.mysql
@pytest.mark.asyncio
async def test_revenue_aggregation_mysql_mixed_ledger_legacy_and_business_dates(db_session):
    """验证 MySQL 上部分回填、跨日延迟入账、部分退款及门店/渠道隔离。"""
    from app.models import FinancialLedger, Order, Payment, PaymentRefund, Store
    from app.services.revenue_stats import gross_revenue_since, payment_channel_stats, refunded_since

    day = datetime(2026, 8, 1, tzinfo=_TZ)
    next_day = datetime(2026, 8, 2, tzinfo=_TZ)
    delayed_ledger_at = datetime(2026, 8, 3, tzinfo=_TZ)

    store_a = Store(store_no="REV-A", name="营收测试A")
    store_b = Store(store_no="REV-B", name="营收测试B")
    db_session.add_all([store_a, store_b])
    await db_session.flush()

    order_ledger = Order(order_no="REV-ORDER-LEDGER", store_id=store_a.id)
    order_legacy = Order(order_no="REV-ORDER-LEGACY", store_id=store_a.id)
    order_other_store = Order(order_no="REV-ORDER-OTHER", store_id=store_b.id)
    db_session.add_all([order_ledger, order_legacy, order_other_store])
    await db_session.flush()

    payment_ledger = Payment(
        payment_no="REV-PAY-LEDGER", order_id=order_ledger.id,
        provider="WECHAT", channel="WECHAT", amount=Decimal("100.00"),
        status="PAID", paid_at=day,
    )
    payment_legacy = Payment(
        payment_no="REV-PAY-LEGACY", order_id=order_legacy.id,
        provider="ALIPAY", channel="ALIPAY", amount=Decimal("40.00"),
        status="PAID", paid_at=day,
    )
    payment_other = Payment(
        payment_no="REV-PAY-OTHER", order_id=order_other_store.id,
        provider="WECHAT", channel="WECHAT", amount=Decimal("500.00"),
        status="PAID", paid_at=day,
    )
    db_session.add_all([payment_ledger, payment_legacy, payment_other])
    await db_session.flush()

    refund_ledger = PaymentRefund(
        refund_no="REV-REFUND-LEDGER", payment_id=payment_ledger.id,
        order_id=order_ledger.id, amount=Decimal("10.00"),
        status="SUCCESS", succeeded_at=day,
    )
    refund_legacy = PaymentRefund(
        refund_no="REV-REFUND-LEGACY", payment_id=payment_legacy.id,
        order_id=order_legacy.id, amount=Decimal("5.00"),
        status="SUCCESS", succeeded_at=day,
    )
    db_session.add_all([refund_ledger, refund_legacy])
    await db_session.flush()

    db_session.add_all([
        FinancialLedger(
            store_id=store_a.id, entry_type="SALE", channel="WECHAT",
            provider="WECHAT", amount=Decimal("100.00"),
            order_id=order_ledger.id, payment_id=payment_ledger.id,
            created_at=delayed_ledger_at,
        ),
        FinancialLedger(
            store_id=store_a.id, entry_type="REFUND", channel="WECHAT",
            provider="WECHAT", amount=Decimal("10.00"),
            order_id=order_ledger.id, payment_id=payment_ledger.id,
            refund_id=refund_ledger.id, created_at=delayed_ledger_at,
        ),
    ])
    await db_session.flush()

    assert await gross_revenue_since(
        db_session, since=day, until=next_day, store_id=store_a.id
    ) == Decimal("140.00")
    assert await refunded_since(
        db_session, since=day, until=next_day, store_id=store_a.id
    ) == Decimal("15.00")

    channel_rows = await payment_channel_stats(
        db_session, since=day, until=next_day, store_id=store_a.id
    )
    by_provider = {item["provider"]: item for item in channel_rows}
    assert by_provider["WECHAT"]["count"] == 1
    assert by_provider["WECHAT"]["gross_amount"] == "100.00"
    assert by_provider["WECHAT"]["refunded_amount"] == "10.00"
    assert by_provider["ALIPAY"]["count"] == 1
    assert by_provider["ALIPAY"]["gross_amount"] == "40.00"
    assert by_provider["ALIPAY"]["refunded_amount"] == "5.00"
