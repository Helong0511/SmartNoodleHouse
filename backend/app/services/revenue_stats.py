"""营收统计：实收 − 已退（含当日退昨日单）。"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.response import money, now_local
from app.models import Customer, Order, Payment, PaymentRefund, Product, Store

PeriodKey = Literal["today", "yesterday", "month"]

_PAID_ORDER = ("PAID", "PARTIAL_REFUND")
_PAID_PAYMENT = ("PAID", "PARTIAL_REFUND", "REFUNDED")


def resolve_period(period: PeriodKey) -> tuple[datetime, datetime, str]:
    """返回 (since, until, label)。"""
    now = now_local()
    until = now
    if period == "yesterday":
        end = now.replace(hour=0, minute=0, second=0, microsecond=0)
        since = end - timedelta(days=1)
        return since, end, "昨日"
    if period == "month":
        since = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return since, until, "本月"
    since = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return since, until, "今日"


def _paid_order_filter(q, since: datetime, until: datetime | None = None):
    q = q.where(Order.payment_status.in_(_PAID_ORDER), Order.paid_at >= since)
    if until is not None:
        q = q.where(Order.paid_at < until)
    return q


def _order_created_filter(q, since: datetime, until: datetime | None = None):
    q = q.where(Order.created_at >= since)
    if until is not None:
        q = q.where(Order.created_at < until)
    return q


async def net_revenue_since(
    db: AsyncSession, *, since: datetime, store_id: int | None = None,
    channels: list[str] | None = None, prefer_ledger: bool = True,
) -> Decimal:
    """净营收按业务主键逐笔合并账本与旧支付记录。"""
    gross = await gross_revenue_since(db, since=since, store_id=store_id, channels=channels)
    refunded = await refunded_since(db, since=since, store_id=store_id, channels=channels)
    return money(gross - refunded)


async def _ledger_has_entries_since(
    db: AsyncSession,
    *,
    since: datetime,
    until: datetime | None = None,
    store_id: int | None = None,
) -> bool:
    from app.models import FinancialLedger

    q = select(func.count()).select_from(FinancialLedger).where(
        FinancialLedger.entry_type.in_(("SALE", "REFUND")),
        FinancialLedger.created_at >= since,
    )
    if until is not None:
        q = q.where(FinancialLedger.created_at < until)
    if store_id is not None:
        q = q.where(FinancialLedger.store_id == store_id)
    return int(await db.scalar(q) or 0) > 0


async def ledger_gross_since(
    db: AsyncSession,
    *,
    since: datetime,
    until: datetime | None = None,
    store_id: int | None = None,
    channels: list[str] | None = None,
) -> Decimal:
    """从 financial_ledger 汇总 SALE 金额。"""
    from app.models import FinancialLedger

    q = select(func.coalesce(func.sum(FinancialLedger.amount), 0)).where(
        FinancialLedger.entry_type == "SALE",
        FinancialLedger.created_at >= since,
    )
    if until is not None:
        q = q.where(FinancialLedger.created_at < until)
    if store_id is not None:
        q = q.where(FinancialLedger.store_id == store_id)
    if channels:
        q = q.where(FinancialLedger.channel.in_(channels))
    return money(Decimal(str(await db.scalar(q) or 0)))


async def ledger_refunded_since(
    db: AsyncSession,
    *,
    since: datetime,
    until: datetime | None = None,
    store_id: int | None = None,
    channels: list[str] | None = None,
) -> Decimal:
    """从 financial_ledger 汇总 REFUND 金额。"""
    from app.models import FinancialLedger

    q = select(func.coalesce(func.sum(FinancialLedger.amount), 0)).where(
        FinancialLedger.entry_type == "REFUND",
        FinancialLedger.created_at >= since,
    )
    if until is not None:
        q = q.where(FinancialLedger.created_at < until)
    if store_id is not None:
        q = q.where(FinancialLedger.store_id == store_id)
    if channels:
        q = q.where(FinancialLedger.channel.in_(channels))
    return money(Decimal(str(await db.scalar(q) or 0)))


async def net_revenue_from_ledger_since(
    db: AsyncSession,
    *,
    since: datetime,
    until: datetime | None = None,
    store_id: int | None = None,
    channels: list[str] | None = None,
) -> Decimal:
    """账本净收入 = SALE − REFUND（允许为负）。"""
    gross = await ledger_gross_since(
        db, since=since, until=until, store_id=store_id, channels=channels
    )
    refunded = await ledger_refunded_since(
        db, since=since, until=until, store_id=store_id, channels=channels
    )
    return money(gross - refunded)


async def paid_order_count_since(
    db: AsyncSession,
    *,
    since: datetime,
    until: datetime | None = None,
    store_id: int | None = None,
) -> int:
    """有效已付订单数：未全额退款（PAID / PARTIAL_REFUND）。"""
    q = select(func.count()).select_from(Order).where(
        Order.payment_status.in_(_PAID_ORDER),
        Order.paid_at >= since,
    )
    if until is not None:
        q = q.where(Order.paid_at < until)
    if store_id is not None:
        q = q.where(Order.store_id == store_id)
    return int(await db.scalar(q) or 0)


async def member_discount_since(
    db: AsyncSession,
    *,
    since: datetime,
    until: datetime | None = None,
    store_id: int | None = None,
    channels: list[str] | None = None,
) -> Decimal:
    """期间内有效已付订单的会员优惠合计（discount_amount 之和）。"""
    q = select(func.coalesce(func.sum(Order.discount_amount), 0)).where(
        Order.payment_status.in_(_PAID_ORDER),
        Order.paid_at >= since,
        Order.discount_amount > 0,
    )
    if until is not None:
        q = q.where(Order.paid_at < until)
    if store_id is not None:
        q = q.where(Order.store_id == store_id)
    if channels:
        q = q.where(Order.channel.in_(channels))
    return money(Decimal(str(await db.scalar(q) or 0)))


async def new_store_customers_since(
    db: AsyncSession,
    *,
    since: datetime,
    until: datetime | None = None,
    store_id: int,
) -> int:
    """门店维度：期间内首次在本店下单的顾客数（去重）。"""
    first_order_sq = (
        select(
            Order.customer_id.label("customer_id"),
            func.min(Order.created_at).label("first_at"),
        )
        .where(Order.store_id == store_id, Order.customer_id.isnot(None))
        .group_by(Order.customer_id)
        .subquery()
    )
    q = select(func.count()).select_from(first_order_sq).where(first_order_sq.c.first_at >= since)
    if until is not None:
        q = q.where(first_order_sq.c.first_at < until)
    return int(await db.scalar(q) or 0)


async def gross_revenue_since(
    db: AsyncSession, *, since: datetime, until: datetime | None = None,
    store_id: int | None = None, channels: list[str] | None = None,
) -> Decimal:
    """SALE：汇总账本，并仅补入尚无对应 payment_id 分录的旧支付。"""
    from app.models import FinancialLedger
    # 对应支付存在时，按真实支付成功时间归属统计期间；无 payment_id 的平台账本沿用入账时间。
    sale_at = func.coalesce(Payment.paid_at, FinancialLedger.created_at)
    ledger_q = (
        select(func.coalesce(func.sum(FinancialLedger.amount), 0))
        .select_from(FinancialLedger)
        .outerjoin(Payment, Payment.id == FinancialLedger.payment_id)
        .where(FinancialLedger.entry_type == "SALE", sale_at >= since)
    )
    legacy_q = select(func.coalesce(func.sum(Payment.amount), 0)).where(
        Payment.status.in_(_PAID_PAYMENT), Payment.paid_at >= since,
        ~select(FinancialLedger.id).where(
            FinancialLedger.entry_type == "SALE", FinancialLedger.payment_id == Payment.id
        ).exists(),
    )
    if until is not None:
        ledger_q = ledger_q.where(sale_at < until)
        legacy_q = legacy_q.where(Payment.paid_at < until)
    if store_id is not None:
        ledger_q = ledger_q.where(FinancialLedger.store_id == store_id)
        legacy_q = legacy_q.join(Order, Order.id == Payment.order_id).where(Order.store_id == store_id)
    if channels:
        ledger_q = ledger_q.where(FinancialLedger.channel.in_(channels))
        if store_id is None:
            legacy_q = legacy_q.join(Order, Order.id == Payment.order_id)
        legacy_q = legacy_q.where(Order.channel.in_(channels))
    total = Decimal(str(await db.scalar(ledger_q) or 0)) + Decimal(str(await db.scalar(legacy_q) or 0))
    return money(total)


async def refunded_since(
    db: AsyncSession, *, since: datetime, until: datetime | None = None,
    store_id: int | None = None, channels: list[str] | None = None,
) -> Decimal:
    """REFUND：按 refund_id 去重合并账本和旧退款，支持同一支付多笔部分退款。"""
    from app.models import FinancialLedger
    refund_at = func.coalesce(PaymentRefund.succeeded_at, PaymentRefund.created_at)
    # 对应退款存在时，按退款成功时间归属统计期间；无 refund_id 的平台退款沿用入账时间。
    refund_ledger_at = func.coalesce(PaymentRefund.succeeded_at, PaymentRefund.created_at, FinancialLedger.created_at)
    ledger_q = (
        select(func.coalesce(func.sum(FinancialLedger.amount), 0))
        .select_from(FinancialLedger)
        .outerjoin(PaymentRefund, PaymentRefund.id == FinancialLedger.refund_id)
        .where(FinancialLedger.entry_type == "REFUND", refund_ledger_at >= since)
    )
    legacy_q = select(func.coalesce(func.sum(PaymentRefund.amount), 0)).where(
        PaymentRefund.status == "SUCCESS", refund_at >= since,
        ~select(FinancialLedger.id).where(
            FinancialLedger.entry_type == "REFUND", FinancialLedger.refund_id == PaymentRefund.id
        ).exists(),
    )
    if until is not None:
        ledger_q = ledger_q.where(refund_ledger_at < until)
        legacy_q = legacy_q.where(refund_at < until)
    if store_id is not None:
        ledger_q = ledger_q.where(FinancialLedger.store_id == store_id)
        legacy_q = legacy_q.join(Order, Order.id == PaymentRefund.order_id).where(Order.store_id == store_id)
    if channels:
        ledger_q = ledger_q.where(FinancialLedger.channel.in_(channels))
        if store_id is None:
            legacy_q = legacy_q.join(Order, Order.id == PaymentRefund.order_id)
        legacy_q = legacy_q.where(Order.channel.in_(channels))
    total = Decimal(str(await db.scalar(ledger_q) or 0)) + Decimal(str(await db.scalar(legacy_q) or 0))
    return money(total)


async def order_amount_stats_since(
    db: AsyncSession,
    *,
    since: datetime,
    until: datetime | None = None,
    store_id: int | None = None,
    channels: list[str] | None = None,
) -> dict[str, Decimal]:
    """有效已付订单：餐品小计、实付、会员/券/代金券优惠。"""
    q = select(
        func.coalesce(func.sum(Order.subtotal), 0),
        func.coalesce(func.sum(Order.discount_amount), 0),
        func.coalesce(func.sum(Order.coupon_discount), 0),
        func.coalesce(func.sum(Order.voucher_discount), 0),
        func.coalesce(func.sum(Order.total_amount), 0),
        func.coalesce(func.sum(Order.packing_fee), 0),
    ).where(Order.payment_status.in_(_PAID_ORDER), Order.paid_at >= since)
    if until is not None:
        q = q.where(Order.paid_at < until)
    if store_id is not None:
        q = q.where(Order.store_id == store_id)
    if channels:
        q = q.where(Order.channel.in_(channels))
    row = (await db.execute(q)).one()
    subtotal, member, coupon, voucher, payable, packing = (
        money(Decimal(str(v))) for v in row
    )
    total_discount = money(member + coupon + voucher)
    return {
        "subtotal": subtotal,
        "member_discount": member,
        "coupon_discount": coupon,
        "voucher_discount": voucher,
        "total_discount": total_discount,
        "payable_amount": payable,
        "packing_fee": packing,
    }


async def placed_order_count_since(
    db: AsyncSession,
    *,
    since: datetime,
    until: datetime | None = None,
    store_id: int | None = None,
) -> int:
    q = select(func.count()).select_from(Order)
    q = _order_created_filter(q, since, until)
    if store_id is not None:
        q = q.where(Order.store_id == store_id)
    return int(await db.scalar(q) or 0)


async def registered_member_count(
    db: AsyncSession,
    *,
    store_id: int | None = None,
) -> int:
    """注册会员总数（已挂等级或完善资料）。"""
    q = select(func.count()).select_from(Customer).where(
        Customer.status == 1,
        or_(
            Customer.member_level_id.isnot(None),
            Customer.phone.isnot(None),
            Customer.nickname.isnot(None),
            Customer.display_name.isnot(None),
        ),
    )
    if store_id is not None:
        q = q.where(
            Customer.id.in_(
                select(Order.customer_id)
                .where(Order.store_id == store_id, Order.customer_id.isnot(None))
                .distinct()
            )
        )
    return int(await db.scalar(q) or 0)


async def new_registered_members_since(
    db: AsyncSession,
    *,
    since: datetime,
    until: datetime | None = None,
    store_id: int | None = None,
) -> int:
    q = select(func.count()).select_from(Customer).where(Customer.created_at >= since)
    if until is not None:
        q = q.where(Customer.created_at < until)
    if store_id is not None:
        q = q.where(
            Customer.id.in_(
                select(Order.customer_id)
                .where(Order.store_id == store_id, Order.customer_id.isnot(None))
                .distinct()
            )
        )
    return int(await db.scalar(q) or 0)


async def product_sales_since(
    db: AsyncSession,
    *,
    since: datetime,
    until: datetime | None = None,
    store_id: int | None = None,
    limit: int = 20,
    by_store: bool = False,
) -> list[dict]:
    from app.models import OrderItem

    cols = [Product.name, func.coalesce(func.sum(OrderItem.quantity), 0).label("sales")]
    group = [Product.id, Product.name]
    if by_store:
        cols = [Store.name.label("store_name"), Product.name, func.coalesce(func.sum(OrderItem.quantity), 0).label("sales")]
        group = [Store.id, Store.name, Product.id, Product.name]

    hot_q = (
        select(*cols)
        .join(OrderItem, OrderItem.product_id == Product.id)
        .join(Order, Order.id == OrderItem.order_id)
        .where(Order.payment_status.in_(_PAID_ORDER), Order.paid_at >= since)
    )
    if until is not None:
        hot_q = hot_q.where(Order.paid_at < until)
    if by_store:
        hot_q = hot_q.join(Store, Store.id == Order.store_id)
    if store_id is not None:
        hot_q = hot_q.where(Order.store_id == store_id)
    hot_q = hot_q.group_by(*group).order_by(func.sum(OrderItem.quantity).desc()).limit(limit)

    rows = (await db.execute(hot_q)).all()
    if by_store:
        return [{"store_name": sn, "name": n, "sales": int(s)} for sn, n, s in rows]
    return [{"name": n, "sales": int(s)} for n, s in rows]


def _money_dict(d: dict[str, Decimal]) -> dict[str, str]:
    return {k: str(money(v)) for k, v in d.items()}


async def build_period_stats(
    db: AsyncSession,
    *,
    since: datetime,
    until: datetime | None,
    period_label: str,
    store_id: int | None,
) -> dict:
    """单周期汇总（今日/本月/昨日）。

    净收入优先 financial_ledger（有分录时）；否则回退 Payment/PaymentRefund。
    负净收入允许，不做 max(0, …) 钳制。
    """
    placed = await placed_order_count_since(db, since=since, until=until, store_id=store_id)
    paid_count = await paid_order_count_since(db, since=since, until=until, store_id=store_id)

    gross = await gross_revenue_since(db, since=since, until=until, store_id=store_id)
    refunded = await refunded_since(db, since=since, until=until, store_id=store_id)
    net = money(gross - refunded)
    amounts = await order_amount_stats_since(db, since=since, until=until, store_id=store_id)
    avg_order = str(money(net / paid_count)) if paid_count else "0.00"

    new_members = await new_registered_members_since(
        db, since=since, until=until, store_id=store_id
    )
    new_store_customers = 0
    if store_id is not None:
        new_store_customers = await new_store_customers_since(
            db, since=since, until=until, store_id=store_id
        )

    from app.core.response import serialize_dt

    return {
        "period_label": period_label,
        "since": serialize_dt(since),
        "until": serialize_dt(until or now_local()),
        "order_count": placed,
        "paid_order_count": paid_count,
        "gross_revenue": str(gross),
        "net_revenue": str(net),
        "refunded_amount": str(refunded),
        "revenue_source": "financial_ledger+payments",
        "avg_order_amount": avg_order,
        "amounts": _money_dict(amounts),
        "new_registered_members": new_members,
        "new_store_customers": new_store_customers,
    }


async def store_period_breakdown(
    db: AsyncSession,
    *,
    since: datetime,
    until: datetime | None = None,
) -> list[dict]:
    """多门店：按店汇总指定周期指标。"""
    from app.models import DeliveryOrder

    stores = list(
        (await db.execute(select(Store).where(Store.status == 1).order_by(Store.store_no, Store.id))).scalars().all()
    )
    if not stores:
        return []

    order_q = select(Order.store_id, func.count()).group_by(Order.store_id)
    order_rows = dict((await db.execute(_order_created_filter(order_q, since, until))).all())

    gross_rows: dict[int, Decimal] = {}
    refund_rows: dict[int, Decimal] = {}
    for store in stores:
        sid = int(store.id)
        gross_rows[sid] = await gross_revenue_since(db, since=since, until=until, store_id=sid)
        refund_rows[sid] = await refunded_since(db, since=since, until=until, store_id=sid)


    paid_q = (
        select(Order.store_id, func.count())
        .where(Order.payment_status.in_(_PAID_ORDER), Order.paid_at >= since)
        .group_by(Order.store_id)
    )
    if until is not None:
        paid_q = paid_q.where(Order.paid_at < until)
    paid_rows = dict((await db.execute(paid_q)).all())

    amount_q = (
        select(
            Order.store_id,
            func.coalesce(func.sum(Order.subtotal), 0),
            func.coalesce(func.sum(Order.discount_amount), 0),
            func.coalesce(func.sum(Order.coupon_discount), 0),
            func.coalesce(func.sum(Order.voucher_discount), 0),
            func.coalesce(func.sum(Order.total_amount), 0),
        )
        .where(Order.payment_status.in_(_PAID_ORDER), Order.paid_at >= since)
        .group_by(Order.store_id)
    )
    if until is not None:
        amount_q = amount_q.where(Order.paid_at < until)
    amount_rows = {
        int(sid): (sub, mem, coup, vou, pay)
        for sid, sub, mem, coup, vou, pay in (await db.execute(amount_q)).all()
    }

    delivery_pending_rows = dict(
        (
            await db.execute(
                select(Order.store_id, func.count())
                .select_from(DeliveryOrder)
                .join(Order, Order.id == DeliveryOrder.order_id)
                .where(DeliveryOrder.delivery_status == "PENDING")
                .group_by(Order.store_id)
            )
        ).all()
    )

    first_order_sq = (
        select(
            Order.store_id.label("store_id"),
            Order.customer_id.label("customer_id"),
            func.min(Order.created_at).label("first_at"),
        )
        .where(Order.customer_id.isnot(None))
        .group_by(Order.store_id, Order.customer_id)
        .subquery()
    )
    new_cust_q = (
        select(first_order_sq.c.store_id, func.count())
        .where(first_order_sq.c.first_at >= since)
        .group_by(first_order_sq.c.store_id)
    )
    if until is not None:
        new_cust_q = new_cust_q.where(first_order_sq.c.first_at < until)
    new_customer_rows = dict((await db.execute(new_cust_q)).all())

    items: list[dict] = []
    for store in stores:
        sid = int(store.id)
        gross = money(Decimal(str(gross_rows.get(sid, 0))))
        refunded = money(Decimal(str(refund_rows.get(sid, 0))))
        net = money(gross - refunded)
        paid = int(paid_rows.get(sid, 0))
        sub, mem, coup, vou, pay = amount_rows.get(sid, (0, 0, 0, 0, 0))
        mem, coup, vou = money(Decimal(str(mem))), money(Decimal(str(coup))), money(Decimal(str(vou)))
        total_disc = money(mem + coup + vou)
        items.append(
            {
                "store_id": sid,
                "store_no": store.store_no,
                "store_name": store.name,
                "order_count": int(order_rows.get(sid, 0)),
                "paid_order_count": paid,
                "gross_revenue": str(gross),
                "net_revenue": str(net),
                "refunded_amount": str(refunded),
                "subtotal": str(money(Decimal(str(sub)))),
                "member_discount": str(mem),
                "coupon_discount": str(coup),
                "voucher_discount": str(vou),
                "total_discount": str(total_disc),
                "payable_amount": str(money(Decimal(str(pay)))),
                "avg_order_amount": str(money(net / paid)) if paid else "0.00",
                "new_store_customers": int(new_customer_rows.get(sid, 0)),
                "delivery_pending": int(delivery_pending_rows.get(sid, 0)),
            }
        )
    return items


async def daily_series(
    db: AsyncSession,
    *,
    days: int = 7,
    store_id: int | None = None,
) -> list[dict]:
    """近 N 日每日净营收与订单数。"""
    days = max(1, min(days, 31))
    now = now_local()
    series: list[dict] = []
    for offset in range(days - 1, -1, -1):
        day_start = (now - timedelta(days=offset)).replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        placed = await placed_order_count_since(db, since=day_start, until=day_end, store_id=store_id)
        paid = await paid_order_count_since(db, since=day_start, until=day_end, store_id=store_id)
        gross = await gross_revenue_since(db, since=day_start, until=day_end, store_id=store_id)
        refunded = await refunded_since(db, since=day_start, until=day_end, store_id=store_id)
        net = money(gross - refunded)
        amounts = await order_amount_stats_since(db, since=day_start, until=day_end, store_id=store_id)
        series.append(
            {
                "date": day_start.strftime("%Y-%m-%d"),
                "weekday": day_start.strftime("%a"),
                "order_count": placed,
                "paid_order_count": paid,
                "gross_revenue": str(gross),
                "net_revenue": str(net),
                "refunded_amount": str(refunded),
                "total_discount": str(amounts["total_discount"]),
            }
        )
    return series


_PAYMENT_CHANNELS = (
    ("WECHAT", "微信"),
    ("ALIPAY", "支付宝"),
    ("CASH", "现金"),
    ("MIXED", "组合支付"),
)


async def payment_channel_stats(
    db: AsyncSession, *, since: datetime, until: datetime | None = None,
    store_id: int | None = None,
) -> list[dict]:
    """按 payment_id/refund_id 合并渠道统计，时间窗口遵循支付/退款业务时间。"""
    from app.models import FinancialLedger

    sale_at = func.coalesce(Payment.paid_at, FinancialLedger.created_at)
    sale_l = (
        select(
            FinancialLedger.provider,
            func.count(FinancialLedger.id),
            func.coalesce(func.sum(FinancialLedger.amount), 0),
        )
        .select_from(FinancialLedger)
        .outerjoin(Payment, Payment.id == FinancialLedger.payment_id)
        .where(FinancialLedger.entry_type == "SALE", sale_at >= since)
        .group_by(FinancialLedger.provider)
    )
    sale_p = select(Payment.provider, func.count(), func.coalesce(func.sum(Payment.amount), 0)).where(
        Payment.status.in_(_PAID_PAYMENT), Payment.paid_at >= since,
        ~select(FinancialLedger.id).where(
            FinancialLedger.entry_type == "SALE", FinancialLedger.payment_id == Payment.id
        ).exists(),
    ).group_by(Payment.provider)

    refund_at = func.coalesce(PaymentRefund.succeeded_at, PaymentRefund.created_at)
    refund_ledger_at = func.coalesce(
        PaymentRefund.succeeded_at, PaymentRefund.created_at, FinancialLedger.created_at
    )
    refund_l = (
        select(FinancialLedger.provider, func.coalesce(func.sum(FinancialLedger.amount), 0))
        .select_from(FinancialLedger)
        .outerjoin(PaymentRefund, PaymentRefund.id == FinancialLedger.refund_id)
        .where(FinancialLedger.entry_type == "REFUND", refund_ledger_at >= since)
        .group_by(FinancialLedger.provider)
    )
    refund_p = select(Payment.provider, func.coalesce(func.sum(PaymentRefund.amount), 0)).join(
        Payment, Payment.id == PaymentRefund.payment_id
    ).where(
        PaymentRefund.status == "SUCCESS", refund_at >= since,
        ~select(FinancialLedger.id).where(
            FinancialLedger.entry_type == "REFUND", FinancialLedger.refund_id == PaymentRefund.id
        ).exists(),
    ).group_by(Payment.provider)

    if until is not None:
        sale_l = sale_l.where(sale_at < until)
        sale_p = sale_p.where(Payment.paid_at < until)
        refund_l = refund_l.where(refund_ledger_at < until)
        refund_p = refund_p.where(refund_at < until)
    if store_id is not None:
        sale_l = sale_l.where(FinancialLedger.store_id == store_id)
        refund_l = refund_l.where(FinancialLedger.store_id == store_id)
        sale_p = sale_p.join(Order, Order.id == Payment.order_id).where(Order.store_id == store_id)
        refund_p = refund_p.join(Order, Order.id == PaymentRefund.order_id).where(Order.store_id == store_id)

    payments: dict[str, tuple[int, Decimal]] = {}
    refunds: dict[str, Decimal] = {}
    for q in (sale_l, sale_p):
        for provider, count, amount in (await db.execute(q)).all():
            key = str(provider or "UNKNOWN")
            n, v = payments.get(key, (0, Decimal("0")))
            payments[key] = (n + int(count), v + Decimal(str(amount)))
    for q in (refund_l, refund_p):
        for provider, amount in (await db.execute(q)).all():
            key = str(provider or "UNKNOWN")
            refunds[key] = refunds.get(key, Decimal("0")) + Decimal(str(amount))
    labels = dict(_PAYMENT_CHANNELS)
    codes = list(dict.fromkeys([c for c, _ in _PAYMENT_CHANNELS] + sorted(set(payments) | set(refunds))))
    return [{
        "provider": code, "label": labels.get(code, code.replace("_", " ").title()),
        "count": payments.get(code, (0, Decimal("0")))[0],
        "gross_amount": str(money(payments.get(code, (0, Decimal("0")))[1])),
        "refunded_amount": str(money(refunds.get(code, Decimal("0")))),
        "net_amount": str(money(payments.get(code, (0, Decimal("0")))[1] - refunds.get(code, Decimal("0")))),
        "revenue_source": "financial_ledger+payments",
    } for code in codes]


async def delivery_kpi(
    db: AsyncSession,
    *,
    since: datetime,
    until: datetime | None = None,
    store_id: int | None = None,
) -> dict:
    from app.models import DeliveryOrder, DeliveryRefund

    async def _count(extra=None) -> int:
        q = select(func.count()).select_from(DeliveryOrder).join(Order, Order.id == DeliveryOrder.order_id)
        if store_id:
            q = q.where(Order.store_id == store_id)
        if extra is not None:
            q = q.where(extra)
        return int(await db.scalar(q) or 0)

    async def _period_count(extra=None) -> int:
        q = (
            select(func.count())
            .select_from(DeliveryOrder)
            .join(Order, Order.id == DeliveryOrder.order_id)
            .where(DeliveryOrder.created_at >= since)
        )
        if until is not None:
            q = q.where(DeliveryOrder.created_at < until)
        if store_id:
            q = q.where(Order.store_id == store_id)
        if extra is not None:
            q = q.where(extra)
        return int(await db.scalar(q) or 0)

    async def _status_count(extra=None) -> int:
        """周期视图（有 until）按下单时间过滤；实时视图返回当前全量状态数。"""
        if until is not None:
            return await _period_count(extra)
        return await _count(extra)

    orders = await _period_count()

    # 外卖订单没有 Payment 行，账本事实与未回填的旧支付事实逐笔合并。
    _channels = ["MEITUAN", "ELEME"]
    gross = await gross_revenue_since(
        db, since=since, until=until, store_id=store_id, channels=_channels
    )
    refunded = await refunded_since(
        db, since=since, until=until, store_id=store_id, channels=_channels
    )
    # 允许负净收入（退款大于收款），与 net_revenue_from_ledger_since 一致
    revenue = money(gross - refunded)

    member_discount = await member_discount_since(
        db, since=since, until=until, store_id=store_id, channels=["MEITUAN", "ELEME"]
    )

    del_refund_q = (
        select(func.count())
        .select_from(DeliveryRefund)
        .join(Order, Order.id == DeliveryRefund.order_id)
        .where(DeliveryRefund.status == "PENDING")
    )
    if store_id:
        del_refund_q = del_refund_q.where(Order.store_id == store_id)

    return {
        "orders": orders,
        "revenue": str(revenue),
        "member_discount": str(member_discount),
        "pending": await _status_count(DeliveryOrder.delivery_status == "PENDING"),
        "accepted": await _status_count(DeliveryOrder.delivery_status.in_(["ACCEPTED", "READY"])),
        "delivering": await _status_count(
            DeliveryOrder.delivery_status.notin_(["PENDING", "ACCEPTED", "READY", "DONE", "CANCELLED"])
        ),
        "urging": await _status_count(
            (DeliveryOrder.urge_count > 0)
            & (DeliveryOrder.delivery_status.notin_(["DONE", "CANCELLED"]))
        ),
        "refund_pending": int(await db.scalar(del_refund_q) or 0),
        "meituan_orders": await _period_count(DeliveryOrder.platform == "MEITUAN"),
        "eleme_orders": await _period_count(DeliveryOrder.platform == "ELEME"),
    }


async def visitor_count_since(
    db: AsyncSession,
    *,
    since: datetime,
    store_id: int | None = None,
) -> int:
    from app.models import Camera, VisitorEvent

    q = select(func.count()).select_from(VisitorEvent).where(VisitorEvent.event_time >= since)
    if store_id:
        cam_ids = list(
            (await db.execute(select(Camera.id).where(Camera.store_id == store_id))).scalars().all()
        )
        q = q.where(VisitorEvent.camera_id.in_(cam_ids or [-1]))
    return int(await db.scalar(q) or 0)
