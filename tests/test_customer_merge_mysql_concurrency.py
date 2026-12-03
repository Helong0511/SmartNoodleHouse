"""Real MySQL 8/InnoDB concurrency coverage for opposite-direction customer merges."""
from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.exceptions import AppException
from app.models import Customer, PointLedger
from app.services.audit_service import AuditService
from app.services.customer_merge_service import CustomerMergeService
from app.services.customer_service import CustomerService


@pytest.mark.mysql
@pytest.mark.asyncio
async def test_opposite_direction_customer_merges_serialize_without_partial_writes(
    db_session, monkeypatch
):
    """Two concurrent A→B / B→A merges must not deadlock or both commit."""
    if db_session.get_bind().dialect.name != "mysql":
        pytest.skip("requires MySQL 8 / InnoDB")

    engine = db_session.bind
    maker = async_sessionmaker(engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:24]

    async with maker() as setup:
        first = Customer(
            customer_no=f"CM-A-{suffix}",
            nickname="merge A",
            points=11,
        )
        second = Customer(
            customer_no=f"CM-B-{suffix}",
            nickname="merge B",
            points=17,
        )
        setup.add_all([first, second])
        await setup.commit()
        first_id, second_id = first.id, second.id

    # Keep this test focused on database row-locking and the merge transaction.
    monkeypatch.setattr(AuditService, "log", AsyncMock())
    monkeypatch.setattr(CustomerService, "recalculate_member_level", AsyncMock())

    start = asyncio.Event()

    async def merge(target_id: int, source_id: int):
        async with maker() as session:
            await start.wait()
            try:
                result = await asyncio.wait_for(
                    CustomerMergeService.merge(
                        session,
                        target_customer_id=target_id,
                        source_customer_id=source_id,
                    ),
                    timeout=12,
                )
                await session.commit()
                return ("committed", result)
            except AppException as exc:
                await session.rollback()
                return ("rejected", exc)
            except BaseException:
                await session.rollback()
                raise

    tasks = [
        asyncio.create_task(merge(first_id, second_id)),
        asyncio.create_task(merge(second_id, first_id)),
    ]
    start.set()
    try:
        outcomes = await asyncio.wait_for(asyncio.gather(*tasks), timeout=20)
        assert sorted(kind for kind, _ in outcomes) == ["committed", "rejected"]
        rejected = next(value for kind, value in outcomes if kind == "rejected")
        assert "目标顾客已禁用/已合并" in str(rejected)

        async with maker() as verify:
            customers = (
                await verify.execute(
                    select(Customer).where(Customer.id.in_([first_id, second_id]))
                )
            ).scalars().all()
            assert len(customers) == 2
            active = [row for row in customers if int(row.status or 0) != 0]
            disabled = [row for row in customers if int(row.status or 0) == 0]
            assert len(active) == len(disabled) == 1
            assert int(active[0].points or 0) == 28
            assert int(disabled[0].points or 0) == 0

            merge_ledgers = (
                await verify.execute(
                    select(PointLedger).where(
                        PointLedger.entry_type == "MERGE",
                        PointLedger.origin_customer_id.in_([first_id, second_id]),
                    )
                )
            ).scalars().all()
            assert len(merge_ledgers) == 1
            assert merge_ledgers[0].customer_id == active[0].id
            expected_delta = 17 if merge_ledgers[0].origin_customer_id == second_id else 11
            assert merge_ledgers[0].delta == expected_delta
    finally:
        async with maker() as cleanup:
            await cleanup.execute(
                PointLedger.__table__.delete().where(
                    PointLedger.origin_customer_id.in_([first_id, second_id])
                )
            )
            await cleanup.execute(
                Customer.__table__.delete().where(Customer.id.in_([first_id, second_id]))
            )
            await cleanup.commit()
