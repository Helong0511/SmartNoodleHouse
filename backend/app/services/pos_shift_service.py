"""收银班次与日结统计。"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppException
from app.core.response import ensure_local_aware, now_local, serialize_dt
from app.models import CashierShift, DiningTable, Order, Payment, PaymentRefund, RechargeOrder, User

_PAID = "PAID"


async def _aggregate_cash_refunds(
    db: AsyncSession, *, cashier_shift_id: int, lock: bool = False
) -> Decimal:
    query = (
        select(PaymentRefund)
        .join(Payment, Payment.id == PaymentRefund.payment_id)
        .where(
            PaymentRefund.cashier_shift_id == int(cashier_shift_id),
            Payment.provider == "CASH",
            PaymentRefund.status == "SUCCESS",
        )
    )
    if lock:
        query = query.with_for_update()
    rows = (await db.execute(query)).scalars().all()
    return _money(sum((money(row.amount) for row in rows), Decimal("0.00")))


def _money(v: Decimal | None) -> Decimal:
    if v is None:
        return Decimal("0.00")
    return Decimal(str(v)).quantize(Decimal("0.01"))


def _day_bounds(date_str: str | None) -> tuple[datetime, datetime]:
    now = now_local()
    if date_str:
        try:
            day = datetime.fromisoformat(date_str[:10])
        except ValueError:
            day = now
    else:
        day = now
    start = day.replace(hour=0, minute=0, second=0, microsecond=0)
    if start.tzinfo is None:
        start = ensure_local_aware(start)
    end = start + timedelta(days=1)
    return start, end


async def _aggregate_payments(
    db: AsyncSession,
    *,
    operator_id: int | None,
    since: datetime,
    until: datetime | None = None,
    store_id: int | None = None,
    cashier_shift_id: int | None = None,
) -> dict[str, Decimal]:
    if cashier_shift_id is not None:
        # 交班必须使用 current read：先前的普通 SELECT 可能已建立 RR 快照，
        # 普通聚合可能看不到 pending 查询之后刚提交的支付回调。
        q = select(Payment).where(
            Payment.status == _PAID,
            or_(
                Payment.cashier_shift_id == int(cashier_shift_id),
                and_(
                    Payment.cashier_shift_id.is_(None),
                    Payment.paid_at >= since,
                    Payment.paid_at < until if until is not None else True,
                ),
            ),
        )
        if operator_id is not None:
            q = q.where(Payment.operator_id == int(operator_id))
        if store_id is not None:
            q = q.where(
                or_(
                    Payment.order_id.in_(
                        select(Order.id).where(Order.store_id == int(store_id))
                    ),
                    Payment.recharge_order_id.in_(
                        select(RechargeOrder.id).where(RechargeOrder.store_id == int(store_id))
                    ),
                )
            )
        payments = (await db.execute(q.with_for_update())).scalars().all()
        totals = {"CASH": Decimal("0"), "WECHAT": Decimal("0"), "ALIPAY": Decimal("0")}
        other = Decimal("0")
        for payment in payments:
            provider = (payment.provider or "").upper()
            amount = _money(payment.amount)
            if provider in totals:
                totals[provider] += amount
            else:
                other += amount
        cash = totals["CASH"]
        wechat = totals["WECHAT"]
        alipay = totals["ALIPAY"]
        total_amount = cash + wechat + alipay + other
        return {
            "total_cash": cash,
            "total_wechat": wechat,
            "total_alipay": alipay,
            "total_other": other,
            "total_amount": total_amount,
        }

    q = select(Payment.provider, func.coalesce(func.sum(Payment.amount), 0)).where(
        Payment.status == _PAID,
        Payment.paid_at >= since,
    )
    if store_id is not None:
        # 订单收款与充值收款都按发生门店归集，避免收银员跨店后把别的门店流水算进本班
        q = q.outerjoin(Order, Order.id == Payment.order_id).outerjoin(
            RechargeOrder, RechargeOrder.id == Payment.recharge_order_id
        ).where(
            or_(Order.store_id == int(store_id), RechargeOrder.store_id == int(store_id))
        )
    if until is not None:
        q = q.where(Payment.paid_at < until)
    if operator_id is not None:
        q = q.where(Payment.operator_id == int(operator_id))
    rows = (await db.execute(q.group_by(Payment.provider))).all()
    cash = wechat = alipay = other = Decimal("0")
    for provider, total in rows:
        amt = _money(total)
        p = (provider or "").upper()
        if p == "CASH":
            cash += amt
        elif p == "WECHAT":
            wechat += amt
        elif p == "ALIPAY":
            alipay += amt
        else:
            other += amt
    total_amount = cash + wechat + alipay + other
    return {
        "total_cash": cash,
        "total_wechat": wechat,
        "total_alipay": alipay,
        "total_other": other,
        "total_amount": total_amount,
    }


class PosShiftService:
    @classmethod
    async def get_open_shift(cls, db: AsyncSession, operator_id: int) -> CashierShift | None:
        return (
            await db.execute(
                select(CashierShift)
                .where(CashierShift.operator_id == int(operator_id), CashierShift.status == "OPEN")
                .order_by(CashierShift.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    @classmethod
    async def require_open_shift(
        cls,
        db: AsyncSession,
        operator_id: int,
        *,
        store_id: int | None = None,
    ) -> CashierShift:
        """收银下单/收款前强制开班；可选校验班次门店与订单门店一致。"""
        shift = await cls.get_open_shift(db, operator_id)
        if not shift:
            raise AppException(40070, "请先开班后再收银")
        if store_id is not None and int(shift.store_id) != int(store_id):
            raise AppException(40071, "当前班次门店与订单门店不一致，请先交班后重新开班")
        return shift

    @classmethod
    async def require_open_shift_for_update(
        cls,
        db: AsyncSession,
        operator_id: int,
        *,
        store_id: int | None = None,
    ) -> CashierShift:
        """收银交易入口锁定班次行，和交班互斥；锁保持到本事务提交。"""
        shift = await cls.get_open_shift_for_update(db, operator_id)
        if not shift:
            raise AppException(40070, "请先开班后再收银")
        if store_id is not None and int(shift.store_id) != int(store_id):
            raise AppException(40071, "当前班次门店与订单门店不一致，请先交班后重新开班")
        return shift

    @classmethod
    async def get_open_shift_for_update(
        cls, db: AsyncSession, operator_id: int
    ) -> CashierShift | None:
        """开班/交班竞态：行锁当前 OPEN 班次。"""
        return (
            await db.execute(
                select(CashierShift)
                .where(CashierShift.operator_id == int(operator_id), CashierShift.status == "OPEN")
                .order_by(CashierShift.id.desc())
                .limit(1)
                .with_for_update()
            )
        ).scalar_one_or_none()

    @classmethod
    async def open_shift(
        cls,
        db: AsyncSession,
        *,
        store_id: int,
        operator_id: int,
        opening_float: Decimal,
    ) -> CashierShift:
        existing = await cls.get_open_shift_for_update(db, operator_id)
        if existing:
            raise AppException(40013, "您已有进行中的班次，请先交班")
        shift = CashierShift(
            store_id=int(store_id),
            operator_id=int(operator_id),
            opening_float=_money(opening_float),
            status="OPEN",
            opened_at=now_local(),
        )
        db.add(shift)
        try:
            await db.flush()
        except IntegrityError as exc:
            # uk_cashier_shift_one_open：同一收银员仅允许一个 OPEN
            raise AppException(40013, "您已有进行中的班次，请先交班") from exc
        return shift

    @classmethod
    async def _fill_shift_totals(cls, db: AsyncSession, shift: CashierShift) -> dict[str, Decimal]:
        until = shift.closed_at or now_local()
        stats = await _aggregate_payments(
            db,
            operator_id=int(shift.operator_id),
            since=ensure_local_aware(shift.opened_at),
            until=until,
            store_id=int(shift.store_id),
            cashier_shift_id=int(shift.id),
        )
        stats["total_cash_refunds"] = await _aggregate_cash_refunds(
            db, cashier_shift_id=int(shift.id), lock=True
        )
        shift.total_cash = stats["total_cash"]
        shift.total_wechat = stats["total_wechat"]
        shift.total_alipay = stats["total_alipay"]
        shift.total_amount = stats["total_amount"]
        return stats

    @classmethod
    async def close_shift(
        cls,
        db: AsyncSession,
        shift: CashierShift,
        *,
        closing_cash: Decimal | None,
        remark: str | None,
        closed_by: int | None = None,
    ) -> CashierShift:
        locked = (
            await db.execute(
                select(CashierShift).where(CashierShift.id == int(shift.id)).with_for_update()
            )
        ).scalar_one_or_none()
        if not locked:
            raise AppException(40414, "班次不存在")
        if locked.status != "OPEN":
            raise AppException(40014, "班次已交班")
        # 未完成现金退款与交班互斥；查询使用锁定读，避免 RR 快照漏掉已提交记录。
        pending_cash_refunds = (
            await db.execute(
                select(PaymentRefund.id)
                .join(Payment, Payment.id == PaymentRefund.payment_id)
                .join(Order, Order.id == PaymentRefund.order_id)
                .where(
                    or_(
                        PaymentRefund.cashier_shift_id == int(locked.id),
                        and_(
                            PaymentRefund.cashier_shift_id.is_(None),
                            Payment.provider == "CASH",
                            Payment.channel == "POS",
                            # Legacy refunds have no shift link. Attribute them to the
                            # executing cashier (refund.operator_id), while retaining the
                            # original payment cashier as a conservative fallback.
                            or_(
                                PaymentRefund.operator_id == int(locked.operator_id),
                                Payment.operator_id == int(locked.operator_id),
                            ),
                            PaymentRefund.created_at >= ensure_local_aware(locked.opened_at),
                            Order.store_id == int(locked.store_id),
                        ),
                    ),
                    PaymentRefund.status.in_(("PENDING", "PROCESSING", "UNKNOWN", "ABNORMAL")),
                )
                .with_for_update()
            )
        ).scalars().all()
        if pending_cash_refunds:
            raise AppException(40910, "仍有现金退款待确认，请完成处理后再交班", status_code=409)

        # Legacy successful cash refunds have no cashier_shift_id, so the normal
        # shift aggregate cannot include them. If one could belong to this cashier's
        # current shift, do not silently close with an overstated expected cash total.
        # Require explicit reconciliation rather than guessing its financial owner.
        unattributed_successful_cash_refunds = (
            await db.execute(
                select(PaymentRefund.id)
                .join(Payment, Payment.id == PaymentRefund.payment_id)
                .join(Order, Order.id == PaymentRefund.order_id)
                .where(
                    PaymentRefund.cashier_shift_id.is_(None),
                    Payment.provider == "CASH",
                    Payment.channel == "POS",
                    or_(
                        PaymentRefund.operator_id == int(locked.operator_id),
                        Payment.operator_id == int(locked.operator_id),
                    ),
                    PaymentRefund.created_at >= ensure_local_aware(locked.opened_at),
                    Order.store_id == int(locked.store_id),
                    PaymentRefund.status == "SUCCESS",
                )
                .with_for_update()
            )
        ).scalars().all()
        if unattributed_successful_cash_refunds:
            raise AppException(
                40911,
                "存在未绑定收银班次的历史现金退款，需先核对归属后再交班",
                status_code=409,
            )

        # 兼容迁移前尚未绑定班次的待支付单，避免升级窗口内迟到回调漏账。
        pending = (
            await db.execute(
                select(Payment.id)
                .where(
                    Payment.status == "PENDING",
                    Payment.provider.in_(("WECHAT", "ALIPAY")),
                    or_(
                        Payment.cashier_shift_id == int(locked.id),
                        and_(
                            Payment.cashier_shift_id.is_(None),
                            Payment.operator_id == int(locked.operator_id),
                            Payment.created_at >= ensure_local_aware(locked.opened_at),
                        ),
                    ),
                )
                .with_for_update()
            )
        ).scalars().all()
        if pending:
            raise AppException(
                40909,
                "仍有微信/支付宝支付待确认，请先查单或等待回调完成后再交班",
                status_code=409,
            )
        stats = await cls._fill_shift_totals(db, locked)
        locked.status = "CLOSED"
        locked.closed_at = now_local()
        locked.remark = (remark or "").strip() or None
        locked.closed_by = closed_by
        if closing_cash is not None:
            locked.closing_cash = _money(closing_cash)
            expected_cash = (
                _money(locked.opening_float)
                + stats["total_cash"]
                - stats["total_cash_refunds"]
            )
            locked.cash_difference = _money(closing_cash) - expected_cash
        await db.flush()
        return locked

    @classmethod
    async def shift_payload(cls, db: AsyncSession, shift: CashierShift, *, live: bool = False) -> dict:
        if live and shift.status == "OPEN":
            stats = await cls._fill_shift_totals(db, shift)
        else:
            stats = {
                "total_cash": _money(shift.total_cash),
                "total_wechat": _money(shift.total_wechat),
                "total_alipay": _money(shift.total_alipay),
                "total_amount": _money(shift.total_amount),
            }
        if "total_cash_refunds" not in stats:
            stats["total_cash_refunds"] = await _aggregate_cash_refunds(
                db, cashier_shift_id=int(shift.id), lock=False
            )
        op = await db.get(User, shift.operator_id)
        return {
            "id": shift.id,
            "store_id": shift.store_id,
            "operator_id": shift.operator_id,
            "operator_name": (op.display_name or op.username) if op else None,
            "opening_float": str(shift.opening_float),
            "status": shift.status,
            "opened_at": serialize_dt(shift.opened_at) if shift.opened_at else None,
            "closed_at": serialize_dt(shift.closed_at) if shift.closed_at else None,
            "total_cash": str(stats["total_cash"]),
            "total_cash_refunds": str(stats["total_cash_refunds"]),
            "expected_cash": str(
                _money(shift.opening_float) + stats["total_cash"] - stats["total_cash_refunds"]
            ),
            "total_wechat": str(stats["total_wechat"]),
            "total_alipay": str(stats["total_alipay"]),
            "total_amount": str(stats["total_amount"]),
            "closing_cash": str(shift.closing_cash) if shift.closing_cash is not None else None,
            "cash_difference": str(shift.cash_difference) if shift.cash_difference is not None else None,
            "remark": shift.remark,
            "closed_by": shift.closed_by,
        }

    @classmethod
    async def daily_settlement(
        cls,
        db: AsyncSession,
        *,
        store_id: int | None,
        date_str: str | None,
    ) -> dict:
        start, end = _day_bounds(date_str)
        q = select(CashierShift).where(CashierShift.opened_at >= start, CashierShift.opened_at < end)
        if store_id is not None:
            q = q.where(CashierShift.store_id == int(store_id))
        shifts = list((await db.execute(q.order_by(CashierShift.opened_at))).scalars().all())
        items = [await cls.shift_payload(db, s) for s in shifts]
        sum_cash = sum(Decimal(i["total_cash"]) for i in items)
        sum_cash_refunds = sum(Decimal(i["total_cash_refunds"]) for i in items)
        sum_wechat = sum(Decimal(i["total_wechat"]) for i in items)
        sum_alipay = sum(Decimal(i["total_alipay"]) for i in items)
        sum_total = sum(Decimal(i["total_amount"]) for i in items)
        sum_float = sum(Decimal(i["opening_float"]) for i in items)

        # Historical cash refunds created before shift attribution was deployed
        # cannot be safely assigned to a cashier shift from timestamps alone.
        # Surface them separately for reconciliation; never silently fold them
        # into a shift's expected cash or the attributed refund total.
        unattributed_query = (
            select(
                func.count(PaymentRefund.id),
                func.coalesce(func.sum(PaymentRefund.amount), 0),
            )
            .join(Payment, Payment.id == PaymentRefund.payment_id)
            .join(Order, Order.id == PaymentRefund.order_id)
            .where(
                PaymentRefund.cashier_shift_id.is_(None),
                Payment.provider == "CASH",
                Payment.channel == "POS",
                PaymentRefund.status == "SUCCESS",
                PaymentRefund.succeeded_at >= start,
                PaymentRefund.succeeded_at < end,
            )
        )
        if store_id is not None:
            unattributed_query = unattributed_query.where(Order.store_id == int(store_id))
        unattributed_count, unattributed_amount = (
            await db.execute(unattributed_query)
        ).one()
        return {
            "date": start.date().isoformat(),
            "store_id": store_id,
            "shift_count": len(items),
            "total_opening_float": str(_money(sum_float)),
            "total_cash": str(_money(sum_cash)),
            "total_cash_refunds": str(_money(sum_cash_refunds)),
            "unattributed_cash_refund_count": int(unattributed_count or 0),
            "unattributed_cash_refunds": str(_money(Decimal(str(unattributed_amount or 0)))),
            "expected_cash": str(_money(sum_float + sum_cash - sum_cash_refunds)),
            "total_wechat": str(_money(sum_wechat)),
            "total_alipay": str(_money(sum_alipay)),
            "total_amount": str(_money(sum_total)),
            "shifts": items,
        }

    @classmethod
    async def my_today_summary(cls, db: AsyncSession, operator_id: int) -> dict:
        start, end = _day_bounds(None)
        shift = await cls.get_open_shift(db, operator_id)
        store_id = int(shift.store_id) if shift else None
        if store_id is None:
            user = await db.get(User, int(operator_id))
            if user and user.store_id:
                store_id = int(user.store_id)
        stats = await _aggregate_payments(
            db,
            operator_id=int(operator_id),
            since=start,
            until=end,
            store_id=store_id,
        )
        cash_refund_query = (
            select(func.coalesce(func.sum(PaymentRefund.amount), 0))
            .join(Payment, Payment.id == PaymentRefund.payment_id)
            .join(CashierShift, CashierShift.id == PaymentRefund.cashier_shift_id)
            .where(
                CashierShift.operator_id == int(operator_id),
                PaymentRefund.succeeded_at >= start,
                PaymentRefund.succeeded_at < end,
                Payment.provider == "CASH",
                PaymentRefund.status == "SUCCESS",
            )
        )
        if store_id is not None:
            cash_refund_query = cash_refund_query.where(
                CashierShift.store_id == int(store_id)
            )
        cash_refunds = await db.scalar(cash_refund_query) or Decimal("0.00")
        unattributed_refunds_query = (
            select(
                func.count(PaymentRefund.id),
                func.coalesce(func.sum(PaymentRefund.amount), 0),
            )
            .join(Payment, Payment.id == PaymentRefund.payment_id)
            .join(Order, Order.id == PaymentRefund.order_id)
            .where(
                PaymentRefund.cashier_shift_id.is_(None),
                Payment.provider == "CASH",
                Payment.channel == "POS",
                PaymentRefund.status == "SUCCESS",
                PaymentRefund.succeeded_at >= start,
                PaymentRefund.succeeded_at < end,
                or_(
                    PaymentRefund.operator_id == int(operator_id),
                    Payment.operator_id == int(operator_id),
                ),
            )
        )
        if store_id is not None:
            unattributed_refunds_query = unattributed_refunds_query.where(
                Order.store_id == int(store_id)
            )
        unattributed_count, unattributed_amount = (
            await db.execute(unattributed_refunds_query)
        ).one()
        return {
            "date": start.date().isoformat(),
            "operator_id": operator_id,
            "opening_float": str(shift.opening_float) if shift else "0.00",
            "shift_status": shift.status if shift else None,
            "shift_id": shift.id if shift else None,
            "total_cash": str(stats["total_cash"]),
            "total_cash_refunds": str(_money(Decimal(str(cash_refunds)))),
            "unattributed_cash_refund_count": int(unattributed_count or 0),
            "unattributed_cash_refunds": str(
                _money(Decimal(str(unattributed_amount or 0)))
            ),
            "total_wechat": str(stats["total_wechat"]),
            "total_alipay": str(stats["total_alipay"]),
            "total_amount": str(stats["total_amount"]),
        }

    @classmethod
    async def list_shift_orders(
        cls,
        db: AsyncSession,
        shift: CashierShift,
        *,
        page: int = 1,
        page_size: int = 50,
    ) -> dict:
        """本班收银员收款订单（按支付记录 operator_id + 班次时段）。"""
        since = ensure_local_aware(shift.opened_at)
        until = ensure_local_aware(shift.closed_at) if shift.closed_at else now_local()
        page = max(1, int(page))
        page_size = min(max(1, int(page_size)), 100)

        paid_order_ids = (
            select(Payment.order_id)
            .where(
                Payment.operator_id == int(shift.operator_id),
                Payment.status == _PAID,
                or_(
                    Payment.cashier_shift_id == int(shift.id),
                    and_(
                        Payment.cashier_shift_id.is_(None),
                        Payment.paid_at >= since,
                        Payment.paid_at < until,
                    ),
                ),
            )
            .distinct()
        )
        base_q = select(Order).where(
            Order.id.in_(paid_order_ids),
            Order.channel == "POS",
            Order.store_id == int(shift.store_id),
        )
        total = (await db.execute(select(func.count()).select_from(base_q.subquery()))).scalar() or 0
        orders = (
            await db.execute(
                base_q.order_by(Order.paid_at.desc(), Order.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).scalars().all()

        table_ids = [o.table_id for o in orders if o.table_id]
        tables: dict[int, DiningTable] = {}
        if table_ids:
            t_rows = (await db.execute(select(DiningTable).where(DiningTable.id.in_(table_ids)))).scalars().all()
            tables = {t.id: t for t in t_rows}

        from app.services.pos_refund_service import PosRefundService

        refund_map = await PosRefundService.latest_by_orders(db, [o.id for o in orders])

        items = []
        for o in orders:
            table = tables.get(o.table_id) if o.table_id else None
            rr = refund_map.get(o.id)
            summary = await PosRefundService.order_refund_summary(db, o.id)
            items.append(
                {
                    "id": o.id,
                    "order_no": o.order_no,
                    "total_amount": str(o.total_amount),
                    "payment_method": o.payment_method,
                    "payment_status": o.payment_status,
                    "status": o.status,
                    "dining_type": o.dining_type,
                    "paid_at": serialize_dt(o.paid_at) if o.paid_at else None,
                    "ordered_at": serialize_dt(o.ordered_at) if o.ordered_at else None,
                    "table_no": table.table_no if table else None,
                    "table_name": table.table_name if table else None,
                    "remark": o.remark,
                    "refundable_amount": summary["refundable_amount"],
                    "payment_tenders": summary["tenders"],
                    "refund_request": (
                        {
                            "id": rr.id,
                            "status": rr.status,
                            "amount": str(rr.amount),
                            "reason": rr.reason,
                            "fail_reason": rr.fail_reason,
                        }
                        if rr
                        else None
                    ),
                }
            )
        return {
            "shift_id": shift.id,
            "opened_at": serialize_dt(shift.opened_at) if shift.opened_at else None,
            "total": int(total),
            "page": page,
            "page_size": page_size,
            "items": items,
        }
