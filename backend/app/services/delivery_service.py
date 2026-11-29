"""外卖订单接入服务：推单落库 → 统一 Order → 厨房；取消/退款/催单/配送"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.biz_no import BIZ_OD, TABLE_DELIVERY, generate_no
from app.core.exceptions import AppException
from app.core.response import dumps_json, money, now_local
from app.models import (
    DeliveryCallbackLog,
    DeliveryOrder,
    DeliveryProductMap,
    DeliveryRefund,
    OutboxEvent,
    DeliverySyncAlert,
    Option,
    OptionGroup,
    Order,
    OrderItem,
    OrderItemOption,
    Product,
    Store,
)
from app.services.delivery_context import PlatformCredentials, get_credentials_for_store, resolve_store_and_credentials
from app.services.delivery_events import (
    DeliveryEvent,
    classify_eleme_event,
    classify_meituan_event,
    parse_meituan_foods,
)
from app.services.delivery_providers import get_delivery_provider
from app.services.product_sync_service import ProductSyncService
from app.services.outbox_worker import enqueue_outbox

logger = logging.getLogger(__name__)


def _refund_event_fingerprint(platform: str, delivery_order_id: int, amount: Decimal, refund_type: str, raw: dict) -> str:
    """平台未提供退款单号时，对完整规范化回调生成稳定去重指纹。"""
    canonical_payload = json.dumps(
        raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(
        f"{platform.upper()}|{delivery_order_id}|{amount}|{refund_type}|{canonical_payload}".encode("utf-8")
    ).hexdigest()


STATUS_SYNC_MAP = {
    "CONFIRMED": "ACCEPTED",
    "PREPARING": "ACCEPTED",
    "COOKING": "ACCEPTED",
    "READY": "READY",
    "COMPLETED": "DONE",
    "CANCELLED": "CANCELLED",
    "REFUNDED": "CANCELLED",
}


@dataclass
class DeliveryNotifyResult:
    event: str
    order: Order | None = None
    deferred_tasks: list[dict[str, Any]] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)


class DeliveryService:
    @classmethod
    async def handle_notify(
        cls,
        db: AsyncSession,
        platform: str,
        headers: dict,
        body: bytes,
    ) -> DeliveryNotifyResult:
        settings = get_settings()
        notify_url = settings.meituan_notify_url if platform.upper() == "MEITUAN" else settings.eleme_notify_url
        provider = get_delivery_provider(platform)
        raw = provider.verify_notify(headers, body, notify_url=notify_url)

        event = classify_meituan_event(raw) if platform.upper() == "MEITUAN" else classify_eleme_event(raw)
        parsed = provider.parse_order(raw)
        parsed["event"] = event
        platform_order_id = parsed.get("platform_order_id") or ""

        store_id, credentials = await resolve_store_and_credentials(db, platform, raw, parsed)
        parsed["store_id"] = store_id
        provider = get_delivery_provider(platform, credentials)

        await cls._log_callback(db, platform, event, platform_order_id, None, raw)

        return await cls._dispatch_event(db, provider, platform, event, parsed, raw, credentials, platform_order_id)

    @classmethod
    async def process_verified(
        cls,
        db: AsyncSession,
        platform: str,
        headers: dict,
        body: bytes,
    ) -> DeliveryNotifyResult:
        """兼容旧调用：解析 body 后走 process_raw。"""
        text = body.decode("utf-8")
        raw = json.loads(text) if text.strip().startswith("{") else {}
        if isinstance(raw, dict) and raw.get("_verified") and isinstance(raw.get("raw"), dict):
            raw = raw["raw"]
        return await cls.process_raw(db, platform, raw)

    @classmethod
    async def process_raw(cls, db: AsyncSession, platform: str, raw: dict) -> DeliveryNotifyResult:
        """已验签的 raw 业务处理（Inbox 消费入口）。"""
        event = classify_meituan_event(raw) if platform.upper() == "MEITUAN" else classify_eleme_event(raw)
        provider = get_delivery_provider(platform)
        parsed = provider.parse_order(raw)
        parsed["event"] = event
        platform_order_id = parsed.get("platform_order_id") or ""
        store_id, credentials = await resolve_store_and_credentials(db, platform, raw, parsed)
        parsed["store_id"] = store_id
        provider = get_delivery_provider(platform, credentials)
        await cls._log_callback(db, platform, event, platform_order_id, None, raw)
        return await cls._dispatch_event(db, provider, platform, event, parsed, raw, credentials, platform_order_id)

    @classmethod
    async def _dispatch_event(
        cls,
        db,
        provider,
        platform: str,
        event: str,
        parsed: dict,
        raw: dict,
        credentials,
        platform_order_id: str,
    ) -> DeliveryNotifyResult:
        if event == DeliveryEvent.ORDER_CANCEL:
            order = await cls._handle_cancel(db, platform, platform_order_id, raw)
            deferred = []
            if order:
                from app.services.print_service import deferred_print_task, TICKET_CANCEL

                deferred.append(deferred_print_task(order.id, TICKET_CANCEL))
            return DeliveryNotifyResult(event=event, order=order, deferred_tasks=deferred)

        if event == DeliveryEvent.REFUND:
            order = await cls._handle_refund(db, platform, parsed, raw)
            return DeliveryNotifyResult(event=event, order=order, extra={"refund_pending": True})

        if event == DeliveryEvent.URGE:
            order, tasks = await cls._handle_urge(db, platform, platform_order_id, raw, credentials)
            if order:
                from app.services.print_service import deferred_print_task, TICKET_URGE

                tasks = list(tasks) + [deferred_print_task(order.id, TICKET_URGE)]
            return DeliveryNotifyResult(event=event, order=order, deferred_tasks=tasks, extra={"urge": True})

        if event == DeliveryEvent.DELIVERY:
            order = await cls._handle_delivery(db, platform, parsed, raw)
            return DeliveryNotifyResult(
                event=event,
                order=order,
                extra={
                    "logistics_status": parsed.get("logistics_status"),
                    "rider_name": parsed.get("rider_name"),
                },
            )

        if event == DeliveryEvent.ORDER_COMPLETED:
            order = await cls._handle_completed(db, platform, platform_order_id)
            return DeliveryNotifyResult(event=event, order=order)

        if event == DeliveryEvent.PRIVACY:
            order = await cls._handle_privacy(db, platform, parsed, raw)
            return DeliveryNotifyResult(event=event, order=order)

        if event == DeliveryEvent.ORDER_CONFIRMED:
            order = await cls._handle_confirmed(db, platform, platform_order_id)
            return DeliveryNotifyResult(event=event, order=order)

        # 仅明确识别为新订单的事件允许创建本地订单。
        # UNKNOWN 是开放平台新增/未知回调码，必须记录并忽略，不能按新订单落库。
        if event != DeliveryEvent.ORDER_NEW:
            logger.info("忽略未识别或不支持的外卖事件 %s: %s", event, platform_order_id)
            return DeliveryNotifyResult(event=event)

        if not platform_order_id:
            raise AppException(40051, "缺少平台订单号")

        existing = await db.execute(
            select(DeliveryOrder).where(
                DeliveryOrder.platform == platform.upper(),
                DeliveryOrder.platform_order_id == platform_order_id,
            )
        )
        d_order = existing.scalar_one_or_none()
        if d_order:
            order = await db.get(Order, d_order.order_id)
            return DeliveryNotifyResult(event=DeliveryEvent.ORDER_NEW, order=order)

        if platform.upper() == "MEITUAN" and not parsed.get("items"):
            parsed["items"] = parse_meituan_foods(raw)

        order, tasks = await cls._create_from_platform(db, provider, parsed, raw, credentials)
        if order is None:
            # 库存不足已拒单（无本地单），正常结束以 ack 平台消息，避免 Inbox 无限重试
            return DeliveryNotifyResult(
                event=DeliveryEvent.ORDER_NEW,
                order=None,
                deferred_tasks=tasks or [],
                extra={"rejected": True},
            )
        return DeliveryNotifyResult(event=DeliveryEvent.ORDER_NEW, order=order, deferred_tasks=tasks)

    @classmethod
    def _creds_dict(cls, credentials: PlatformCredentials | None) -> dict:
        if not credentials:
            return {}
        return {
            "store_id": credentials.store_id,
            "platform_shop_id": credentials.platform_shop_id,
            "access_token": credentials.access_token,
            "refresh_token": credentials.refresh_token,
            "extra": credentials.extra,
        }

    @classmethod
    async def _log_callback(
        cls,
        db: AsyncSession,
        platform: str,
        event_type: str,
        platform_order_id: str | None,
        order_id: int | None,
        raw: dict,
    ) -> None:
        # 有平台事件 ID 时优先使用；限制长度以匹配数据库列宽。
        event_id = None
        for key in ("requestId", "request_id", "msg_id", "msgid", "notify_id", "event_id"):
            if raw.get(key):
                event_id = str(raw[key]).strip()[:128] or None
                break

        # 部分平台通知没有独立事件 ID。不能仅用 event_type + order_id：
        # 同一订单可能多次产生相同类型的合法状态通知，而日志表对此有唯一约束。
        # 对规范化后的完整事件内容做摘要：完全相同的回调稳定去重，不同内容不会撞同一个业务键。
        payload = dumps_json(raw)
        if not event_id:
            canonical_payload = json.dumps(
                raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
            )
            digest = hashlib.sha256(
                f"{platform.upper()}|{event_type}|{platform_order_id or ''}|{canonical_payload}".encode("utf-8")
            ).hexdigest()
            event_id = f"sha256:{digest}"
        # 截断 payload，避免无限期保存大量 PII；重复事件日志仅在唯一键冲突时忽略。
        log_row = DeliveryCallbackLog(
            platform=platform.upper(),
            event_type=event_type,
            event_id=event_id,
            platform_order_id=platform_order_id,
            order_id=order_id,
            payload=payload,
        )
        try:
            async with db.begin_nested():
                db.add(log_row)
                await db.flush()
        except IntegrityError:
            existing = (
                await db.execute(
                    select(DeliveryCallbackLog).where(
                        DeliveryCallbackLog.platform == platform.upper(),
                        DeliveryCallbackLog.event_id == event_id,
                    )
                )
            ).scalar_one_or_none()
            if existing is None:
                raise

    @classmethod
    async def _add_item_options(
        cls,
        db: AsyncSession,
        order_item_id: int,
        option_ids: list[int],
        options_raw: list,
    ) -> None:
        for oid in option_ids:
            opt = await db.get(Option, oid)
            if not opt:
                continue
            group = await db.get(OptionGroup, opt.group_id)
            db.add(
                OrderItemOption(
                    order_item_id=order_item_id,
                    group_name_snapshot=group.name if group else "规格",
                    option_name_snapshot=opt.name,
                    option_code=opt.code,
                    extra_price_snapshot=opt.extra_price,
                )
            )
        if option_ids:
            return
        for opt in options_raw:
            if not isinstance(opt, dict):
                continue
            db.add(
                OrderItemOption(
                    order_item_id=order_item_id,
                    group_name_snapshot=str(opt.get("group") or opt.get("name") or "规格"),
                    option_name_snapshot=str(opt.get("value") or opt.get("option_name") or opt.get("name") or ""),
                    option_code=str(opt.get("code") or "EXT"),
                    extra_price_snapshot=money(opt.get("price") or 0),
                )
            )

    @classmethod
    async def _create_from_platform(
        cls,
        db,
        provider,
        parsed: dict,
        raw: dict,
        credentials: PlatformCredentials | None,
    ) -> tuple[Order, list[dict]]:
        store_id = parsed["store_id"]
        platform = parsed["platform"]
        items_data = parsed.get("items") or []
        if not items_data:
            raise AppException(40052, "外卖订单无餐品明细")

        order_items_payload: list[dict] = []
        subtotal = Decimal("0.00")

        for it in items_data:
            product, option_ids = await cls._resolve_product(db, store_id, platform, it)
            # 金额：以本系统餐品价为准，拒绝纯信平台价造成账实不符
            unit = money(product.price)
            if it.get("price") is not None and money(it["price"]) != unit:
                logger.warning(
                    "外卖单价与本地不一致 platform=%s product=%s platform_price=%s local=%s",
                    platform,
                    product.id,
                    it.get("price"),
                    unit,
                )
            qty = int(it["quantity"])
            line = money(unit * qty)
            subtotal = money(subtotal + line)
            order_items_payload.append(
                {
                    "product": product,
                    "name": it.get("name") or product.name,
                    "unit_price": unit,
                    "quantity": qty,
                    "subtotal": line,
                    "option_ids": option_ids,
                    "options_raw": it.get("options") or [],
                }
            )

        packing = money(parsed.get("packing_fee") or 0)
        delivery_fee = money(parsed.get("delivery_fee") or 0)
        local_total = money(subtotal + packing + delivery_fee)
        platform_total = money(parsed.get("total_amount") or 0)
        # 差异过大则拒绝（防篡改）；允许分位误差
        if platform_total > 0 and abs(platform_total - local_total) > Decimal("0.50"):
            raise AppException(
                40053,
                f"外卖金额与本地计算不一致 platform={platform_total} local={local_total}",
            )
        total = local_total

        # 原子扣库存（与堂食一致）。库存不足=跨平台超卖：主动取消平台订单 + 告警，不落本地单。
        from app.services.stock_service import deduct_for_order_items

        try:
            # SAVEPOINT：扣库失败回滚嵌套事务，释放库存行锁后再写告警/投递取消任务
            async with db.begin_nested():
                await deduct_for_order_items(
                    db,
                    [
                        {"product_id": row["product"].id, "quantity": row["quantity"]}
                        for row in order_items_payload
                    ],
                    store_id=store_id,
                )
        except AppException as e:
            if getattr(e, "code", None) != 40031:
                raise
            # 平台取消走 deferred，避免持库存锁或长事务等外网
            deferred = cls._reject_order_soldout_tasks(
                parsed, credentials, reason=str(e)
            )
            await cls._write_reject_alert(db, parsed, str(e))
            return None, deferred

        store = await db.get(Store, int(store_id)) if store_id else None
        order = Order(
            order_no=generate_no(
                BIZ_OD, store.store_no if store else None, None, table_placeholder=TABLE_DELIVERY
            ),
            store_id=store_id,
            status="PAID",
            payment_status="PAID",
            payment_method=platform,
            channel=platform,
            dining_type="TAKEAWAY",
            subtotal=subtotal,
            discount_amount=Decimal("0.00"),
            total_amount=total,
            remark=parsed.get("remark"),
            idempotency_key=f"{platform}:{parsed['platform_order_id']}",
            ordered_at=now_local(),
            paid_at=now_local(),
        )
        db.add(order)
        await db.flush()

        for row in order_items_payload:
            oi = OrderItem(
                order_id=order.id,
                product_id=row["product"].id,
                product_name_snapshot=row["name"],
                unit_price_snapshot=row["unit_price"],
                quantity=row["quantity"],
                subtotal=row["subtotal"],
            )
            db.add(oi)
            await db.flush()
            await cls._add_item_options(db, oi.id, row["option_ids"], row["options_raw"])

        d_order = DeliveryOrder(
            order_id=order.id,
            platform=platform,
            platform_order_id=parsed["platform_order_id"],
            platform_day_seq=parsed.get("platform_day_seq"),
            delivery_status="PENDING",
            recipient_name=parsed.get("recipient_name"),
            recipient_phone=parsed.get("recipient_phone"),
            recipient_address=parsed.get("recipient_address"),
            packing_fee=packing,
            delivery_fee=delivery_fee,
            raw_payload=dumps_json(raw),
            last_sync_at=now_local(),
        )
        db.add(d_order)
        await db.flush()

        from app.services.financial_ledger_service import FinancialLedgerService
        from app.services.status_history import record_order_status

        await record_order_status(
            db, order_id=order.id, from_status=None, to_status="PAID", source="DELIVERY", remark="外卖落单"
        )
        try:
            await FinancialLedgerService.record_sale(
                db,
                store_id=int(store_id),
                amount=total,
                channel=platform,
                provider=platform,
                order_id=order.id,
                payment_id=None,
                delivery_order_id=d_order.id,
                remark=f"delivery:{platform}:{parsed['platform_order_id']}",
            )
        except Exception as exc:
            logger.exception(
                "外卖 SALE 入账失败 order_id=%s platform=%s", order.id, platform
            )
            if get_settings().is_production:
                raise AppException(50010, "外卖财务分录写入失败，请重试回调") from exc

        from app.services.system_settings_service import SystemSettingsService

        deferred: list[dict] = []
        auto_confirm = await SystemSettingsService.effective_bool(
            db,
            "delivery_auto_confirm",
            get_settings().delivery_auto_confirm,
            store_id=int(store_id),
        )
        if auto_confirm:
            # 本地先标记 ACCEPTED，平台 confirm 失败由 deferred 回滚任务处理
            from app.services.order_lifecycle import apply_order_status

            d_order.delivery_status = "ACCEPTED"
            await apply_order_status(
                db, order, "CONFIRMED", source="DELIVERY", assert_kind="SYSTEM", remark="自动接单"
            )
            deferred.append(
                {
                    "action": "confirm_order",
                    "platform": platform,
                    "platform_order_id": parsed["platform_order_id"],
                    "credentials": cls._creds_dict(credentials),
                    "order_id": order.id,
                    "rollback_on_fail": True,
                }
            )
        else:
            # 默认：仅落库 PAID/PENDING，等待商家手动接单再调平台
            d_order.delivery_status = "PENDING"

        return order, deferred

    @classmethod
    async def merchant_confirm(cls, db: AsyncSession, order_id: int) -> tuple[Order, list[dict]]:
        """商家手动接单：本地 CONFIRMED + 异步平台 confirm。"""
        # Serialize manual-confirm attempts so concurrent double clicks cannot create
        # multiple platform confirmations. A later retry after rollback can still proceed.
        order = (
            await db.execute(
                select(Order).where(Order.id == int(order_id)).with_for_update()
            )
        ).scalar_one_or_none()
        if not order:
            raise AppException(40404, "订单不存在")
        d_order = (
            await db.execute(
                select(DeliveryOrder)
                .where(DeliveryOrder.order_id == int(order_id))
                .with_for_update()
            )
        ).scalar_one_or_none()
        if not d_order:
            raise AppException(40450, "非外卖订单")
        if d_order.delivery_status == "ACCEPTED" and order.status == "CONFIRMED":
            # 已接单重复请求视为幂等成功，不再次向平台发送 confirm。
            return order, []
        if d_order.delivery_status not in ("PENDING", "ACCEPTED"):
            raise AppException(40054, f"当前配送状态不可接单: {d_order.delivery_status}")
        credentials = await get_credentials_for_store(db, d_order.platform, order.store_id)
        d_order.delivery_status = "ACCEPTED"
        from app.services.order_lifecycle import apply_order_status

        await apply_order_status(
            db, order, "CONFIRMED", source="DELIVERY", assert_kind="SYSTEM", remark="商家接单"
        )
        deferred = [
            {
                "action": "confirm_order",
                "platform": d_order.platform,
                "platform_order_id": d_order.platform_order_id,
                "credentials": cls._creds_dict(credentials),
                "order_id": order.id,
                "rollback_on_fail": True,
            }
        ]
        return order, deferred

    @classmethod
    def _reject_order_soldout_tasks(
        cls,
        parsed: dict,
        credentials: PlatformCredentials | None,
        *,
        reason: str,
    ) -> list[dict]:
        """库存不足拒单：平台取消放入 deferred，由 run_deferred_tasks 锁外执行。"""
        platform_order_id = str(parsed.get("platform_order_id") or "")
        if not platform_order_id:
            return []
        return [
            {
                "action": "cancel_order",
                "platform": str(parsed.get("platform") or "").upper(),
                "platform_order_id": platform_order_id,
                "credentials": cls._creds_dict(credentials) if credentials else {},
                "reason": "餐品售罄，商家无法接单",
                "detail": reason[:500] if reason else None,
            }
        ]

    @classmethod
    async def _write_reject_alert(cls, db: AsyncSession, parsed: dict, reason: str) -> None:
        platform_order_id = str(parsed.get("platform_order_id") or "")
        db.add(
            DeliverySyncAlert(
                store_id=parsed.get("store_id"),
                platform=parsed.get("platform"),
                alert_type="REJECT_ORDER",
                title=f"库存不足已拒单 {platform_order_id}".strip(),
                detail=reason,
                platform_order_id=platform_order_id or None,
            )
        )
        await db.flush()

    @classmethod
    async def _resolve_product(
        cls, db: AsyncSession, store_id: int, platform: str, item: dict
    ) -> tuple[Product, list[int]]:
        sku = item.get("platform_sku_id") or item.get("app_food_code") or ""
        app_code = item.get("app_food_code") or sku
        option_codes = [str(o.get("code") or o.get("value") or "") for o in (item.get("options") or []) if isinstance(o, dict)]
        sig = ProductSyncService.build_option_signature(option_codes)

        mapping = None
        if app_code or sku:
            q = select(DeliveryProductMap).where(
                DeliveryProductMap.store_id == store_id,
                DeliveryProductMap.platform == platform,
                DeliveryProductMap.status == 1,
            )
            if sig and sig != "DEFAULT":
                result = await db.execute(q.where(DeliveryProductMap.app_food_code == app_code, DeliveryProductMap.option_signature == sig))
                mapping = result.scalar_one_or_none()
            if not mapping and app_code:
                result = await db.execute(q.where(DeliveryProductMap.app_food_code == app_code))
                mapping = result.scalar_one_or_none()
            if not mapping and sku:
                result = await db.execute(q.where(DeliveryProductMap.platform_sku_id == sku))
                mapping = result.scalar_one_or_none()

        if mapping:
            product = await db.get(Product, mapping.product_id)
            if not product:
                raise AppException(40451, f"映射餐品不存在: {mapping.product_id}")
            if int(product.store_id) != int(store_id):
                raise AppException(40301, f"外卖餐品映射跨门店，拒绝落单: {mapping.id}")
            option_ids: list[int] = []
            if mapping.option_map_json:
                # SQLAlchemy JSON 列在正常读取时已反序列化为 dict；
                # 兼容历史 TEXT 字符串，但映射损坏时必须拒绝落单，不能静默丢失规格。
                try:
                    option_map = mapping.option_map_json
                    if isinstance(option_map, str):
                        option_map = json.loads(option_map)
                    if not isinstance(option_map, dict):
                        raise ValueError("option_map_json 必须是对象")
                    option_ids = [int(v) for v in option_map.values()]
                    if any(option_id <= 0 for option_id in option_ids):
                        raise ValueError("规格选项 ID 必须为正整数")
                except (TypeError, ValueError, json.JSONDecodeError) as exc:
                    logger.exception("外卖规格映射数据无效 map_id=%s", mapping.id)
                    raise AppException(40952, "外卖规格映射配置无效，请联系门店管理员修复") from exc
            return product, option_ids

        name = item.get("name") or ""
        raise AppException(
            40452,
            f"外卖餐品未配置映射，拒绝落单: sku={sku or '-'} name={name or '-'}",
        )

    @classmethod
    async def _get_delivery_order(cls, db: AsyncSession, platform: str, platform_order_id: str) -> DeliveryOrder | None:
        result = await db.execute(
            select(DeliveryOrder).where(
                DeliveryOrder.platform == platform.upper(),
                DeliveryOrder.platform_order_id == platform_order_id,
            )
        )
        return result.scalar_one_or_none()

    @classmethod
    async def _lock_delivery_order_context(
        cls, db: AsyncSession, d_order: DeliveryOrder
    ) -> tuple[Order | None, DeliveryOrder | None]:
        """所有外卖状态回调统一锁序：Order → DeliveryOrder。

        先普通读取 DeliveryOrder 只用于取得 order_id；任何写入前都重新按关联条件加锁，
        避免与商家取消/退款流程产生反向锁序或使用已变更的关联关系。
        """
        order = (
            await db.execute(
                select(Order)
                .where(Order.id == int(d_order.order_id))
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if not order:
            return None, None
        locked_delivery = (
            await db.execute(
                select(DeliveryOrder)
                .where(
                    DeliveryOrder.id == int(d_order.id),
                    DeliveryOrder.order_id == int(order.id),
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if not locked_delivery:
            return None, None
        return order, locked_delivery

    @classmethod
    async def _handle_cancel(cls, db: AsyncSession, platform: str, platform_order_id: str, raw: dict | None = None) -> Order | None:
        d_order = await cls._get_delivery_order(db, platform, platform_order_id)
        if not d_order:
            return None
        order, d_order = await cls._lock_delivery_order_context(db, d_order)
        if order:
            if str(order.status or "").upper() not in ("COMPLETED", "CANCELLED", "REFUNDED"):
                from app.services.order_lifecycle import apply_order_status

                await apply_order_status(
                    db,
                    order,
                    "CANCELLED",
                    source="DELIVERY",
                    assert_kind="SYSTEM",
                    remark="平台取消",
                )
            # 本地员工/超时任务可能已先完成取消；迟到的平台重复回调仍需补齐
            # 外卖订单摘要状态，但不得把 COMPLETED / REFUNDED 覆盖为 CANCELLED。
            if str(order.status or "").upper() == "CANCELLED":
                d_order.delivery_status = "CANCELLED"
                d_order.last_sync_at = now_local()
                await db.flush()
        return order

    @classmethod
    async def _handle_completed(cls, db: AsyncSession, platform: str, platform_order_id: str) -> Order | None:
        d_order = await cls._get_delivery_order(db, platform, platform_order_id)
        if not d_order:
            return None
        order, d_order = await cls._lock_delivery_order_context(db, d_order)
        if order and d_order:
            if str(order.status or "").upper() not in ("COMPLETED", "CANCELLED", "REFUNDED"):
                from app.services.order_lifecycle import apply_order_status

                await apply_order_status(
                    db,
                    order,
                    "COMPLETED",
                    source="DELIVERY",
                    assert_kind="SYSTEM",
                    remark="平台完成",
                )
            # 本地 POS/KDS 可能已先完成订单；平台回调仍应幂等补齐外卖侧 DONE。
            # 但取消/退款终态不能被迟到的完成事件改写。
            if str(order.status or "").upper() == "COMPLETED":
                d_order.delivery_status = "DONE"
                d_order.logistics_status = "DELIVERED"
                d_order.completed_at = d_order.completed_at or getattr(order, "completed_at", None) or now_local()
                d_order.last_sync_at = now_local()
                await db.flush()
        return order

    @classmethod
    async def _handle_confirmed(cls, db: AsyncSession, platform: str, platform_order_id: str) -> Order | None:
        d_order = await cls._get_delivery_order(db, platform, platform_order_id)
        if not d_order:
            return None
        order, d_order = await cls._lock_delivery_order_context(db, d_order)
        if order and d_order and order.status == "PAID":
            from app.services.order_lifecycle import apply_order_status

            await apply_order_status(
                db,
                order,
                "CONFIRMED",
                source="DELIVERY",
                assert_kind="SYSTEM",
                remark="平台已确认",
            )
            d_order.delivery_status = "ACCEPTED"
            d_order.last_sync_at = now_local()
            await db.flush()
        return order

    @classmethod
    async def _handle_urge(
        cls,
        db: AsyncSession,
        platform: str,
        platform_order_id: str,
        raw: dict,
        credentials: PlatformCredentials | None,
    ) -> tuple[Order | None, list[dict]]:
        d_order = await cls._get_delivery_order(db, platform, platform_order_id)
        if not d_order:
            return None, []
        # 原子自增，避免并发催单事件基于旧快照互相覆盖计数（丢失更新）
        from sqlalchemy import update as sa_update

        await db.execute(
            sa_update(DeliveryOrder)
            .where(DeliveryOrder.id == d_order.id)
            .values(
                urge_count=DeliveryOrder.urge_count + 1,
                last_sync_at=now_local(),
            )
        )
        tasks = [
            {
                "action": "reply_urge",
                "platform": platform.upper(),
                "platform_order_id": platform_order_id,
                "raw": raw,
                "credentials": cls._creds_dict(credentials),
            }
        ]
        order = await db.get(Order, d_order.order_id)
        return order, tasks

    @classmethod
    async def _handle_delivery(cls, db: AsyncSession, platform: str, parsed: dict, raw: dict) -> Order | None:
        platform_order_id = parsed.get("platform_order_id") or ""
        d_order = await cls._get_delivery_order(db, platform, platform_order_id)
        if not d_order:
            return None

        logistics_status = parsed.get("logistics_status") or raw.get("logistics_status") or raw.get("status")
        logistics_code = parsed.get("logistics_code") or raw.get("logistics_code") or raw.get("logisticsCode")
        rider_name = parsed.get("rider_name") or raw.get("rider_name") or raw.get("courier_name")
        rider_phone = parsed.get("rider_phone") or raw.get("rider_phone") or raw.get("courier_phone")

        # 与 apply_order_status 的 Order 行锁使用相同串行化点：
        # 并发完成/取消回调先后竞争时，迟到配送事件必须读取锁后的最新终态。
        order, d_order = await cls._lock_delivery_order_context(db, d_order)
        if not order or not d_order:
            return None
        order_status = str(getattr(order, "status", "") or "").upper()
        delivery_status = str(getattr(d_order, "delivery_status", "") or "").upper()
        terminal_order = order_status in ("COMPLETED", "CANCELLED", "REFUNDED")
        terminal_delivery = delivery_status in ("DONE", "COMPLETED", "CANCELLED", "REFUNDED")

        # 配送回调可能乱序/重投。订单或外卖摘要已经进入终态时，
        # 迟到的配送中事件不得把 DELIVERED/CANCELLED 等状态回退。
        if not terminal_order and not terminal_delivery:
            d_order.logistics_status = str(logistics_status) if logistics_status else d_order.logistics_status
            d_order.logistics_code = str(logistics_code) if logistics_code else d_order.logistics_code
            if rider_name:
                d_order.rider_name = str(rider_name)
            if rider_phone:
                d_order.rider_phone = str(rider_phone)
        d_order.last_sync_at = now_local()

        # 仅向前推进：配送中 → 制作中；勿把 READY/COOKING 倒退
        if (
            not terminal_order
            and not terminal_delivery
            and order
            and str(logistics_status).upper() in ("DELIVERING", "RIDER_TAKE", "PICKUP", "配送中")
        ):
            if order_status in ("PAID", "CONFIRMED"):
                from app.services.order_lifecycle import apply_order_status

                await apply_order_status(
                    db,
                    order,
                    "PREPARING",
                    source="DELIVERY",
                    assert_kind="SYSTEM",
                    remark=f"物流={logistics_status}",
                )
        await db.flush()
        return order

    @classmethod
    async def _handle_privacy(cls, db: AsyncSession, platform: str, parsed: dict, raw: dict) -> Order | None:
        platform_order_id = parsed.get("platform_order_id") or ""
        d_order = await cls._get_delivery_order(db, platform, platform_order_id)
        if not d_order:
            return None
        phone = parsed.get("recipient_phone") or raw.get("recipient_phone") or raw.get("backup_phone")
        if phone:
            d_order.recipient_phone = str(phone)
            d_order.last_sync_at = now_local()
            await db.flush()
        return await db.get(Order, d_order.order_id)

    @classmethod
    async def _handle_refund(cls, db: AsyncSession, platform: str, parsed: dict, raw: dict) -> Order | None:
        platform_order_id = parsed.get("platform_order_id") or ""
        d_order = await cls._get_delivery_order(db, platform, platform_order_id)
        if not d_order:
            return None

        # 回调退款意图也先锁 Order，再锁 DeliveryOrder，与商家取消/退款审批保持统一锁序。
        order = (
            await db.execute(
                select(Order)
                .where(Order.id == int(d_order.order_id))
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if not order:
            raise AppException(40463, "外卖退款回调关联订单不存在")
        d_order = (
            await db.execute(
                select(DeliveryOrder)
                .where(
                    DeliveryOrder.id == int(d_order.id),
                    DeliveryOrder.order_id == int(order.id),
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if not d_order:
            raise AppException(40463, "外卖退款回调关联关系已变化")
        refund_id = str(
            raw.get("refund_id") or raw.get("refundId") or raw.get("refund_no")
            or raw.get("refundNo") or raw.get("out_refund_no") or parsed.get("refund_id") or ""
        )
        amount = money(parsed.get("refund_amount") or raw.get("refund_amount") or raw.get("refundAmount") or 0)
        reason = str(raw.get("reason") or raw.get("refund_reason") or parsed.get("reason") or "")
        if amount <= 0:
            raise AppException(40063, "外卖退款回调缺少有效退款金额，已拒绝生成退款台账")
        if not order or amount > money(order.total_amount):
            raise AppException(40063, "外卖退款金额超过订单金额或关联订单不存在")
        refund_type = "PARTIAL" if amount < money(order.total_amount) else "FULL"

        # Order 行锁串行化同一订单的退款意图。先去重，避免重放再次计入累计金额。
        fingerprint = None
        if not refund_id:
            fingerprint = _refund_event_fingerprint(
                platform, d_order.id, amount, refund_type, raw
            )
        duplicate_query = select(DeliveryRefund.id).where(
            DeliveryRefund.platform == platform.upper(),
            (
                DeliveryRefund.platform_refund_id == refund_id
                if refund_id
                else DeliveryRefund.event_fingerprint == fingerprint
            ),
        ).with_for_update()
        duplicate_id = (await db.execute(duplicate_query)).scalar_one_or_none()
        if duplicate_id is not None:
            d_order.last_sync_at = now_local()
            await db.flush()
            return order

        active_refunds = (
            await db.execute(
                select(DeliveryRefund.amount)
                .where(
                    DeliveryRefund.order_id == int(order.id),
                    DeliveryRefund.status.in_(
                        ("PENDING", "PROCESSING", "APPROVED_LEDGER_PENDING", "APPROVED")
                    ),
                )
                .with_for_update()
            )
        ).scalars().all()
        already_refunded = sum(
            (money(value) for value in active_refunds),
            start=money(0),
        )
        if already_refunded + amount > money(order.total_amount):
            raise AppException(
                40063,
                "外卖累计退款金额超过订单可退款金额，已拒绝登记本次退款",
            )

        inserted = False
        if not refund_id:
            # 部分平台回调不提供退款单号。使用原始事件规范化内容生成稳定指纹，
            # 由数据库唯一约束兜底并发/重复投递；不把合成值伪装成平台退款编号。
            fingerprint = _refund_event_fingerprint(
                platform, d_order.id, amount, refund_type, raw
            )
            from sqlalchemy.exc import IntegrityError as _IntegrityError

            try:
                async with db.begin_nested():
                    db.add(
                        DeliveryRefund(
                            delivery_order_id=d_order.id,
                            order_id=d_order.order_id,
                            platform=platform.upper(),
                            platform_refund_id=None,
                            event_fingerprint=fingerprint,
                            refund_type=refund_type,
                            amount=amount,
                            reason=reason,
                            status="PENDING",
                            raw_payload=dumps_json(raw),
                        )
                    )
                inserted = True
            except _IntegrityError:
                # 完全相同的无编号回调已存在；保持幂等，不再新增退款记录。
                pass
        else:
            # 有 refund_id：利用唯一约束原子去重，IntegrityError 时回滚 savepoint 再查已有行
            from sqlalchemy.exc import IntegrityError as _IntegrityError

            try:
                async with db.begin_nested():
                    db.add(
                        DeliveryRefund(
                            delivery_order_id=d_order.id,
                            order_id=d_order.order_id,
                            platform=platform.upper(),
                            platform_refund_id=refund_id,
                            refund_type=refund_type,
                            amount=amount,
                            reason=reason,
                            status="PENDING",
                            raw_payload=dumps_json(raw),
                        )
                    )
                inserted = True
            except _IntegrityError:
                # 并发回调：(platform, platform_refund_id) 冲突 → 已有台账，跳过
                pass

        # 只有真正创建了新退款台账才推进订单摘要状态。重复回调命中唯一约束时，
        # 不得把已 APPROVED/REJECTED 的退款状态回退成 PENDING。
        if inserted:
            d_order.refund_status = "PENDING"
        d_order.last_sync_at = now_local()
        await db.flush()
        return order

    @classmethod
    async def _has_pending_cancel_intent(
        cls,
        db: AsyncSession,
        *,
        order_id: int,
        store_id: int,
        platform: str,
        platform_order_id: str,
    ) -> bool:
        """检查所有 webhook deferred cancel 意图，不依赖 aggregate_id 的历史差异。

        商家主动取消以 delivery_order_id 作为 aggregate_id；库存拒单回调则以
        WebhookInbox.id 作为 aggregate_id。必须同时按本地 order_id 和平台订单号关联。
        """
        rows = (
            await db.execute(
                select(OutboxEvent.payload)
                .where(
                    OutboxEvent.aggregate_type == "webhook_task",
                    OutboxEvent.status.in_(("PENDING", "PROCESSING", "UNCERTAIN", "FAILED")),
                    OutboxEvent.event_kind.like("deferred_%"),
                    OutboxEvent.payload.like("%cancel_order%"),
                )
                # MySQL 默认 REPEATABLE READ 下，前面的 hint SELECT 可能已建立旧快照；
                # 必须用 locking/current read 看见等待 Order 锁期间刚提交的取消意图。
                .with_for_update()
            )
        ).scalars().all()
        for raw_payload in rows:
            try:
                payload = json.loads(raw_payload or "{}")
            except (TypeError, ValueError):
                # 候选取消事件无法解析时 fail closed，避免绕过退款互斥。
                return True
            if not isinstance(payload, dict) or str(payload.get("action") or "").lower() != "cancel_order":
                continue
            try:
                payload_order_id = int(payload.get("order_id") or 0)
            except (TypeError, ValueError):
                return True
            payload_platform = str(payload.get("platform") or "").upper()
            payload_platform_order_id = str(payload.get("platform_order_id") or "")
            try:
                payload_store_id = int(payload.get("store_id") or 0)
            except (TypeError, ValueError):
                return True
            if payload_order_id == int(order_id) or (
                payload_platform == str(platform or "").upper()
                and payload_platform_order_id
                and payload_platform_order_id == str(platform_order_id or "")
                and payload_store_id == int(store_id)
            ):
                return True
        return False

    @classmethod
    async def process_refund(
        cls,
        db: AsyncSession,
        refund_id: int,
        approve: bool,
        reason: str | None = None,
    ) -> dict:
        """订单级互斥处理退款：Order → DeliveryOrder → DeliveryRefund。

        先锁订单行，再认领退款意图；与商家取消创建 Outbox 使用同一串行化点。
        外部平台 HTTP 仍在事务提交、释放行锁之后执行。
        """
        hint = (
            await db.execute(
                select(DeliveryRefund).where(DeliveryRefund.id == int(refund_id))
            )
        ).scalar_one_or_none()
        if not hint:
            raise AppException(40453, "退款记录不存在")
        order_id = int(hint.order_id)
        delivery_order_id = int(hint.delivery_order_id)

        async def lock_context():
            order_row = (
                await db.execute(
                    select(Order)
                    .where(Order.id == order_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if not order_row:
                raise AppException(40454, "关联订单不存在，无法处理外卖退款")
            delivery_row = (
                await db.execute(
                    select(DeliveryOrder)
                    .where(
                        DeliveryOrder.id == delivery_order_id,
                        DeliveryOrder.order_id == order_id,
                    )
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if not delivery_row:
                raise AppException(40454, "关联外卖订单不存在，无法处理退款")
            refund_row = (
                await db.execute(
                    select(DeliveryRefund)
                    .where(
                        DeliveryRefund.id == int(refund_id),
                        DeliveryRefund.order_id == order_id,
                        DeliveryRefund.delivery_order_id == delivery_order_id,
                    )
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if not refund_row:
                raise AppException(40453, "退款记录不存在或关联关系已变化")
            return order_row, delivery_row, refund_row

        order, d_order, refund = await lock_context()

        if refund.status == "APPROVED_LEDGER_PENDING":
            # 平台已确认退款，但本地财务分录上次写入失败；只补记账，绝不再次调用平台退款接口。
            # 全额退款还必须补齐 Order/DeliveryOrder 终态，避免只记账却仍显示待配送。
            if refund.refund_type == "FULL":
                if order.status not in ("CANCELLED", "REFUNDED"):
                    from app.services.order_lifecycle import apply_order_status

                    await apply_order_status(
                        db,
                        order,
                        "REFUNDED",
                        source="DELIVERY",
                        payment_status="REFUNDED",
                        assert_kind="SYSTEM",
                        remark="外卖全额退款平台结果人工核实成功",
                    )
                d_order.delivery_status = "CANCELLED"
            from app.services.financial_ledger_service import FinancialLedgerService

            try:
                await FinancialLedgerService.record_refund(
                    db,
                    store_id=int(order.store_id),
                    amount=refund.amount,
                    channel=refund.platform or getattr(order, "channel", None),
                    provider=refund.platform,
                    order_id=order.id,
                    delivery_order_id=delivery_order_id,
                    delivery_refund_id=refund.id,
                    remark=f"delivery_refund:{refund.platform}:{refund.platform_refund_id or refund.id}",
                )
                refund.status = "APPROVED"
                refund.handled_at = now_local()
                d_order.refund_status = "APPROVED"
                await db.commit()
                return {
                    "ok": True,
                    "status": "APPROVED",
                    "refund_type": refund.refund_type,
                    "ledger_recovered": True,
                }
            except Exception as exc:
                await db.rollback()
                logger.exception("外卖退款财务分录补记失败 delivery_refund_id=%s", refund.id)
                raise AppException(
                    50354,
                    "平台退款已成功，但财务分录仍待补记；请稍后重试补记账，不要重复退款",
                ) from exc

        if refund.status in ("APPROVED", "REJECTED"):
            raise AppException(40053, f"退款已处理: {refund.status}")
        if refund.status == "PROCESSING":
            raise AppException(
                40953,
                "退款正在平台处理中，请勿重复提交；请先核对平台退款结果",
                status_code=409,
            )
        if refund.status != "PENDING":
            raise AppException(40053, f"退款当前状态不可处理: {refund.status}")

        # 仅在准备发起新的平台退款操作时检查取消意图。
        # APPROVED_LEDGER_PENDING 是平台已确认退款成功后的本地补账，绝不能被取消 Outbox 阻断。
        platform = str(refund.platform or "").upper()
        platform_order_id = str(d_order.platform_order_id or "")
        cancel_pending = await cls._has_pending_cancel_intent(
            db,
            order_id=order_id,
            store_id=int(order.store_id),
            platform=platform,
            platform_order_id=platform_order_id,
        )
        if cancel_pending:
            raise AppException(
                40955,
                "该外卖订单已有取消请求或取消结果待核实，暂不能处理退款",
                status_code=409,
            )

        store_id = int(order.store_id)
        credentials = await get_credentials_for_store(db, refund.platform, store_id)
        if not credentials:
            raise AppException(40061, f"门店 {store_id} 未配置 {refund.platform} 外卖凭证")

        platform_refund_id = refund.platform_refund_id or ""
        refund_type = refund.refund_type
        refund_amount = refund.amount
        order_channel = getattr(order, "channel", None)

        # 将退款意图持久化后释放 Order/DeliveryOrder/DeliveryRefund 行锁，再调平台。
        refund.status = "PROCESSING"
        await db.flush()
        await db.commit()

        provider = get_delivery_provider(platform, credentials)
        try:
            if approve:
                ok = await provider.agree_refund(platform_refund_id, platform_order_id)
            else:
                ok = await provider.disagree_refund(
                    platform_refund_id,
                    platform_order_id,
                    reason or "商家拒绝退款",
                )
        except Exception as exc:
            logger.exception("外卖退款平台结果不确定，保留 PROCESSING refund_id=%s", refund_id)
            raise AppException(
                50353,
                "平台退款结果暂不确定，退款单已锁定处理中，请先查询平台结果",
            ) from exc

        # 平台调用结束后仍使用相同锁序；PROCESSING 意图阻止商家取消抢占。
        order, d_order, refund = await lock_context()
        if refund.status in ("APPROVED", "REJECTED"):
            return {"ok": True, "status": refund.status, "refund_type": refund.refund_type}
        if refund.status != "PROCESSING":
            raise AppException(40053, f"退款已处理: {refund.status}")

        if not ok:
            refund.status = "PENDING"
            await db.flush()
            await db.commit()
            raise AppException(
                40062,
                "平台拒绝同意退款，请稍后重试或联系平台"
                if approve
                else "平台拒绝退款拒绝操作，请稍后重试或联系平台",
            )

        if approve:
            refund.status = "APPROVED"
            d_order.refund_status = "APPROVED"
            if refund_type == "FULL" and order.status not in ("CANCELLED", "REFUNDED"):
                from app.services.order_lifecycle import apply_order_status

                await apply_order_status(
                    db,
                    order,
                    "REFUNDED",
                    source="DELIVERY",
                    payment_status="REFUNDED",
                    assert_kind="SYSTEM",
                    remark="外卖全额退款同意",
                )
                d_order.delivery_status = "CANCELLED"
            try:
                from app.services.financial_ledger_service import FinancialLedgerService

                await FinancialLedgerService.record_refund(
                    db,
                    store_id=int(order.store_id),
                    amount=refund_amount,
                    channel=platform or order_channel,
                    provider=platform,
                    order_id=order.id,
                    delivery_order_id=delivery_order_id,
                    delivery_refund_id=refund.id,
                    remark=f"delivery_refund:{platform}:{platform_refund_id or refund.id}",
                )
            except Exception as exc:
                logger.exception(
                    "外卖 REFUND 入账失败 delivery_refund_id=%s order_id=%s",
                    refund.id,
                    order.id,
                )
                refund.status = "APPROVED_LEDGER_PENDING"
                d_order.refund_status = "APPROVED_LEDGER_PENDING"
                await db.flush()
                await db.commit()
                raise AppException(
                    50354,
                    "平台退款已成功，但财务分录写入失败；请重试补记账，不要再次退款",
                ) from exc
        else:
            refund.status = "REJECTED"
            d_order.refund_status = "REJECTED"

        refund.handled_at = now_local()
        await db.flush()
        await db.commit()
        return {"ok": ok, "status": refund.status, "refund_type": refund.refund_type}

    @classmethod
    async def cancel_by_merchant(cls, db: AsyncSession, delivery_order_id: int, reason: str) -> dict:
        """商家取消采用事务型 Outbox：先持久化意图，再由 worker 调用平台。"""
        # 统一采用 Order → DeliveryOrder 的加锁顺序。
        # 配送回调先锁 Order 再更新 DeliveryOrder；反过来锁会形成死锁环。
        order_id = (
            await db.execute(
                select(DeliveryOrder.order_id).where(DeliveryOrder.id == int(delivery_order_id))
            )
        ).scalar_one_or_none()
        if not order_id:
            raise AppException(40454, "外卖订单不存在")
        order = (
            await db.execute(
                select(Order).where(Order.id == int(order_id)).with_for_update()
            )
        ).scalar_one_or_none()
        if not order:
            raise AppException(40454, "关联订单不存在，无法取消外卖单")
        d_order = (
            await db.execute(
                select(DeliveryOrder)
                .where(
                    DeliveryOrder.id == int(delivery_order_id),
                    DeliveryOrder.order_id == int(order.id),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if not d_order:
            raise AppException(40954, "外卖订单关联关系已变化，请刷新后重试")
        if order.status in ("COMPLETED", "CANCELLED", "REFUNDED"):
            raise AppException(40054, "订单已结束，无法取消")

        # 与退款认领共用 Order 行锁：存在退款审核/平台处理中/待补账/已批准记录时拒绝取消。
        refund_conflict = (
            await db.execute(
                select(DeliveryRefund.id, DeliveryRefund.status)
                .where(
                    DeliveryRefund.delivery_order_id == int(delivery_order_id),
                    DeliveryRefund.status.in_(
                        ("PENDING", "PROCESSING", "APPROVED_LEDGER_PENDING", "APPROVED")
                    ),
                )
                .limit(1)
            )
        ).first()
        if refund_conflict:
            raise AppException(
                40956,
                "该外卖订单已有退款申请、退款处理中或已退款记录，暂不能发起取消",
                status_code=409,
            )

        store_id = int(order.store_id)
        platform = str(d_order.platform or "").upper()
        platform_order_id = str(d_order.platform_order_id or "")
        order_id = int(order.id)
        if platform not in {"MEITUAN", "ELEME"} or not platform_order_id:
            raise AppException(40062, "外卖平台订单信息不完整，无法取消")
        credentials = await get_credentials_for_store(db, platform, store_id)
        if not credentials:
            raise AppException(40061, f"门店 {store_id} 未配置 {platform} 外卖凭证")

        # 唯一键 (webhook_task, delivery_order_id, deferred_cancel_order)
        # 保证并发重复点击只创建一个平台取消动作。
        event, is_new = await enqueue_outbox(
            db,
            aggregate_type="webhook_task",
            aggregate_id=int(delivery_order_id),
            event_kind="deferred_cancel_order",
            payload={
                "action": "cancel_order",
                "platform": platform,
                "platform_order_id": platform_order_id,
                "store_id": store_id,
                "order_id": order_id,
                "reason": str(reason or "商家取消")[:200],
            },
        )
        await db.commit()
        status = str(event.status or "PENDING").upper()
        return {
            "ok": status == "DONE",
            "status": "CANCELLED" if status == "DONE" else status,
            "order_id": order_id,
            "outbox_id": int(event.id),
            "queued": bool(is_new),
        }

    @classmethod
    async def sync_kitchen_status(cls, db: AsyncSession, order: Order) -> None:
        """厨房状态同步到外卖平台。调用方应已 commit 释放 Order 行锁。"""
        if order.channel not in ("MEITUAN", "ELEME"):
            return
        result = await db.execute(select(DeliveryOrder).where(DeliveryOrder.order_id == order.id))
        d_order = result.scalar_one_or_none()
        if not d_order:
            return
        sync_status = STATUS_SYNC_MAP.get(order.status)
        if not sync_status:
            return
        platform = d_order.platform
        platform_order_id = d_order.platform_order_id
        store_id = order.store_id
        delivery_order_id = int(d_order.id)
        _, credentials = await resolve_store_and_credentials(
            db, platform, {}, {"store_id": store_id}
        )
        if not credentials or not credentials.platform_shop_id:
            credentials = await get_credentials_for_store(db, platform, store_id)
        # 平台 HTTP：不持有订单/外卖扩展单行锁
        provider = get_delivery_provider(platform, credentials)
        await provider.sync_status(platform_order_id, sync_status)

        d_order = await db.get(DeliveryOrder, delivery_order_id)
        if not d_order:
            return
        d_order.delivery_status = sync_status
        d_order.last_sync_at = now_local()
        if sync_status == "DONE":
            d_order.completed_at = now_local()
        await db.flush()
