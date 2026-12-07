"""节日券模板发放窗 + 活动出窗作废未用券。"""
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.core.exceptions import AppException
from app.core.response import naive_local_now
from app.models import (
    CouponTemplate,
    Customer,
    CustomerCoupon,
    CustomerSegment,
    MarketingCampaign,
    MarketingTask,
    MemberLevel,
    Store,
    SystemSetting,
)
from app.services.coupon_service import CouponService
from app.services.marketing_service import MarketingService
from app.services.segment_service import SegmentService
from app.services.system_settings_service import SystemSettingsService
from app.utils import campaign_schedule as cs


async def _seed(db):
    store = Store(store_no="FEST01", name="节日时效测店", status=1)
    db.add(store)
    await db.flush()
    lv = MemberLevel(name="普通", min_points=0, discount_rate=Decimal("1.00"))
    db.add(lv)
    await db.flush()
    c = Customer(
        customer_no="C-FEST-1",
        display_name="节日客",
        member_status="MEMBER",
        account_status="ACTIVE",
        status=1,
        member_level_id=lv.id,
        registered_store_id=store.id,
    )
    db.add(c)
    tmpl = CouponTemplate(
        store_id=None,
        name="教师节满20减3测",
        coupon_type="FIXED",
        discount_value=Decimal("3.00"),
        min_order_amount=Decimal("20.00"),
        valid_days=5,
        status=1,
        schedule_mode="ANNUAL_MD",
        schedule_calendar="SOLAR",
        annual_start_month=9,
        annual_start_day=9,
        annual_end_month=9,
        annual_end_day=11,
    )
    db.add(tmpl)
    db.add(SystemSetting(setting_key="marketing_weekly_cap", setting_value="10"))
    await db.flush()
    SystemSettingsService.invalidate_cache_local()
    await SystemSettingsService._load_raw(db)
    await db.commit()
    return {"store": store, "customer": c, "tmpl": tmpl}


@pytest.mark.asyncio
async def test_festival_template_blocks_issue_outside_window(db_session, monkeypatch):
    seed = await _seed(db_session)
    monkeypatch.setattr(cs, "today_beijing", lambda: date(2026, 10, 22))
    with pytest.raises(AppException) as ei:
        await CouponService.issue_by_template_id(
            db_session,
            customer_id=int(seed["customer"].id),
            template_id=int(seed["tmpl"].id),
        )
    assert ei.value.code == 40001
    assert "发放窗口" in str(ei.value.message) or "有效期" in str(ei.value.message)


@pytest.mark.asyncio
async def test_festival_template_allows_issue_inside_window(db_session, monkeypatch):
    seed = await _seed(db_session)
    monkeypatch.setattr(cs, "today_beijing", lambda: date(2026, 9, 10))
    issued = await CouponService.issue_by_template_id(
        db_session,
        customer_id=int(seed["customer"].id),
        template_id=int(seed["tmpl"].id),
        client_request_id="fest-in-window-1",
    )
    assert len(issued) == 1
    assert issued[0].status == "AVAILABLE"


@pytest.mark.asyncio
async def test_annual_campaign_pause_expires_unused_coupons(db_session, monkeypatch):
    """RUNNING→出窗 PAUSED 时，本季 mkt: 未用券作废。"""
    seed = await _seed(db_session)
    in_day = date(2026, 9, 10)
    out_day = date(2026, 9, 12)
    monkeypatch.setattr(cs, "today_beijing", lambda: in_day)
    monkeypatch.setattr("app.services.marketing_service.today_beijing", lambda: in_day)

    seg = await SegmentService.upsert(
        db_session,
        store_id=seed["store"].id,
        code="teacher_seg",
        name="教师测",
        rules_json={"all": [{"field": "member_status", "op": "eq", "value": "MEMBER"}]},
    )
    camp = await MarketingService.upsert_campaign(
        db_session,
        store_id=seed["store"].id,
        code="festival_teacher_ttl",
        name="教师节时效",
        campaign_type="FESTIVAL",
        segment_id=int(seg.id),
        coupon_template_id=int(seed["tmpl"].id),
        schedule_mode="ANNUAL_MD",
        schedule_calendar="SOLAR",
        annual_start_month=9,
        annual_start_day=9,
        annual_end_month=9,
        annual_end_day=11,
    )
    pub = await MarketingService.publish(db_session, int(camp.id))
    assert pub["campaign"]["status"] == "RUNNING"
    await db_session.commit()

    stats = await MarketingService.process_pending_tasks(db_session, limit=20)
    await db_session.commit()
    assert stats["success"] >= 1

    avail = int(
        await db_session.scalar(
            select(func.count())
            .select_from(CustomerCoupon)
            .where(
                CustomerCoupon.customer_id == seed["customer"].id,
                CustomerCoupon.status == "AVAILABLE",
            )
        )
        or 0
    )
    assert avail >= 1

    # 出窗
    monkeypatch.setattr(cs, "today_beijing", lambda: out_day)
    monkeypatch.setattr("app.services.marketing_service.today_beijing", lambda: out_day)
    adv = await MarketingService.advance_campaign_lifecycle(db_session)
    await db_session.commit()
    assert adv["paused"] >= 1

    camp2 = await db_session.get(MarketingCampaign, int(camp.id))
    assert camp2.status == "PAUSED"

    expired = int(
        await db_session.scalar(
            select(func.count())
            .select_from(CustomerCoupon)
            .where(
                CustomerCoupon.customer_id == seed["customer"].id,
                CustomerCoupon.status == "EXPIRED",
                CustomerCoupon.status_reason == "campaign_window_end",
            )
        )
        or 0
    )
    assert expired >= 1


@pytest.mark.asyncio
async def test_cross_campaign_same_template_skipped(db_session, monkeypatch):
    """两活动共用同模板：第一活动发成功后，第二活动应对同顾客 SKIPPED。"""
    seed = await _seed(db_session)
    in_day = date(2026, 9, 10)
    monkeypatch.setattr(cs, "today_beijing", lambda: in_day)
    monkeypatch.setattr("app.services.marketing_service.today_beijing", lambda: in_day)

    seg = await SegmentService.upsert(
        db_session,
        store_id=seed["store"].id,
        code="teacher_seg_dup",
        name="教师防重测",
        rules_json={"all": [{"field": "member_status", "op": "eq", "value": "MEMBER"}]},
    )
    camp_a = await MarketingService.upsert_campaign(
        db_session,
        store_id=seed["store"].id,
        code="festival_teacher_a",
        name="教师节A",
        campaign_type="FESTIVAL",
        segment_id=int(seg.id),
        coupon_template_id=int(seed["tmpl"].id),
        schedule_mode="ANNUAL_MD",
        schedule_calendar="SOLAR",
        annual_start_month=9,
        annual_start_day=9,
        annual_end_month=9,
        annual_end_day=11,
    )
    camp_b = await MarketingService.upsert_campaign(
        db_session,
        store_id=seed["store"].id,
        code="festival_teacher_b",
        name="教师节B",
        campaign_type="FESTIVAL",
        segment_id=int(seg.id),
        coupon_template_id=int(seed["tmpl"].id),
        schedule_mode="ANNUAL_MD",
        schedule_calendar="SOLAR",
        annual_start_month=9,
        annual_start_day=9,
        annual_end_month=9,
        annual_end_day=11,
    )
    await MarketingService.publish(db_session, int(camp_a.id))
    await MarketingService.publish(db_session, int(camp_b.id))
    await db_session.commit()

    stats = await MarketingService.process_pending_tasks(db_session, limit=50)
    await db_session.commit()
    assert stats["success"] >= 1
    assert stats["skipped"] >= 1

    avail = int(
        await db_session.scalar(
            select(func.count())
            .select_from(CustomerCoupon)
            .where(
                CustomerCoupon.customer_id == seed["customer"].id,
                CustomerCoupon.template_id == seed["tmpl"].id,
                CustomerCoupon.status == "AVAILABLE",
            )
        )
        or 0
    )
    assert avail == 1

    skipped_task = (
        await db_session.execute(
            select(MarketingTask).where(
                MarketingTask.campaign_id == int(camp_b.id),
                MarketingTask.customer_id == int(seed["customer"].id),
                MarketingTask.status == "SKIPPED",
            )
        )
    ).scalars().first()
    # A/B 谁先 claim 不定：至少一个 SKIPPED，且 reason 为防重
    if skipped_task is None:
        skipped_task = (
            await db_session.execute(
                select(MarketingTask).where(
                    MarketingTask.campaign_id == int(camp_a.id),
                    MarketingTask.customer_id == int(seed["customer"].id),
                    MarketingTask.status == "SKIPPED",
                )
            )
        ).scalars().first()
    assert skipped_task is not None
    assert (skipped_task.result_json or {}).get("reason") in (
        "template_held",
        "season_already_issued",
    )


@pytest.mark.asyncio
async def test_expire_stale_only_touches_overdue_available(db_session):
    """定时任务只作废「已过期 + AVAILABLE」，不动未到期和下单预占（RESERVED）。"""
    seed = await _seed(db_session)
    now = naive_local_now()
    overdue = CustomerCoupon(
        customer_id=int(seed["customer"].id),
        template_id=int(seed["tmpl"].id),
        coupon_no="C-OVERDUE-EXP",
        status="AVAILABLE",
        expires_at=now - timedelta(days=1),
    )
    future = CustomerCoupon(
        customer_id=int(seed["customer"].id),
        template_id=int(seed["tmpl"].id),
        coupon_no="C-FUTURE-EXP",
        status="AVAILABLE",
        expires_at=now + timedelta(days=3),
    )
    reserved = CustomerCoupon(
        customer_id=int(seed["customer"].id),
        template_id=int(seed["tmpl"].id),
        coupon_no="C-RESERVED-EXP",
        status="RESERVED",
        expires_at=now - timedelta(days=1),
    )
    db_session.add_all([overdue, future, reserved])
    await db_session.commit()

    changed = await CouponService.expire_stale(db_session)
    await db_session.commit()
    assert changed == 1

    await db_session.refresh(overdue)
    await db_session.refresh(future)
    await db_session.refresh(reserved)
    assert overdue.status == "EXPIRED"
    assert overdue.status_reason == "expired"
    assert future.status == "AVAILABLE"
    assert reserved.status == "RESERVED"

    # 幂等：再跑一次不再产生变更
    assert await CouponService.expire_stale(db_session) == 0


@pytest.mark.asyncio
async def test_admin_coupon_list_marks_overdue_available_as_expired(db_session):
    """定时任务未执行时，管理端列表也要把过期券显示为已过期，且筛选口径一致。"""
    seed = await _seed(db_session)
    now = naive_local_now()
    overdue = CustomerCoupon(
        customer_id=int(seed["customer"].id),
        template_id=int(seed["tmpl"].id),
        coupon_no="C-OVERDUE-ADMIN",
        status="AVAILABLE",
        expires_at=now - timedelta(days=2),
    )
    future = CustomerCoupon(
        customer_id=int(seed["customer"].id),
        template_id=int(seed["tmpl"].id),
        coupon_no="C-FUTURE-ADMIN",
        status="AVAILABLE",
        expires_at=now + timedelta(days=2),
    )
    db_session.add_all([overdue, future])
    await db_session.commit()

    items, total = await CouponService.list_customer_coupons_admin(
        db_session, status="AVAILABLE", page_size=100
    )
    assert total == 1
    assert [it["coupon_no"] for it in items] == ["C-FUTURE-ADMIN"]
    assert items[0]["status"] == "AVAILABLE"

    items, total = await CouponService.list_customer_coupons_admin(
        db_session, status="EXPIRED", page_size=100
    )
    assert total == 1
    assert [it["coupon_no"] for it in items] == ["C-OVERDUE-ADMIN"]
    # 落库仍是 AVAILABLE，但展示层必须派生为 EXPIRED
    assert items[0]["status"] == "EXPIRED"

    items, _ = await CouponService.list_customer_coupons_admin(db_session, page_size=100)
    by_no = {it["coupon_no"]: it["status"] for it in items}
    assert by_no["C-OVERDUE-ADMIN"] == "EXPIRED"
    assert by_no["C-FUTURE-ADMIN"] == "AVAILABLE"
