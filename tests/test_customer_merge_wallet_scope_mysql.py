"""Real MySQL regression for customer-merge wallet-ledger store scope."""
from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.exceptions import AppException
from app.models import BalanceLedger, Customer, PointLedger, Store
from app.services.customer_merge_service import CustomerMergeService


@pytest.mark.mysql
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ledger_store_kind", "should_reject"),
    [("same", False), ("foreign", True), ("null", True)],
)
async def test_store_merge_wallet_ledger_scope_uses_real_mysql_rows(
    db_session, ledger_store_kind, should_reject
):
    """NULL and foreign ledger ownership fail closed; same-store rows remain valid."""
    if db_session.get_bind().dialect.name != "mysql":
        pytest.skip("requires MySQL 8 / InnoDB")

    engine = db_session.bind
    maker = async_sessionmaker(engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    async with maker() as setup:
        local_store = Store(store_no=f"CM-{suffix[:20]}", name="Merge scope local")
        foreign_store = Store(store_no=f"CF-{suffix[:20]}", name="Merge scope foreign")
        source = Customer(
            customer_no=f"CMC-{suffix[:20]}",
            nickname="Merge scope source",
            status=1,
            points=4,
            balance_principal=Decimal("12.00"),
            balance_gift=Decimal("3.00"),
        )
        target = Customer(
            customer_no=f"CMC-T-{suffix[:18]}",
            nickname="Merge scope target",
            status=1,
            points=2,
            balance_principal=Decimal("5.00"),
            balance_gift=Decimal("1.00"),
        )
        setup.add_all([local_store, foreign_store, source, target])
        await setup.flush()

        ledger_store_id = {
            "same": local_store.id,
            "foreign": foreign_store.id,
            "null": None,
        }[ledger_store_kind]
        point_ledger = PointLedger(
            customer_id=source.id,
            origin_customer_id=source.id,
            delta=4,
            balance_after=4,
            entry_type="EARN",
        )
        ledger = BalanceLedger(
            customer_id=source.id,
            origin_customer_id=source.id,
            store_id=ledger_store_id,
            entry_type="RECHARGE",
            delta_principal=Decimal("10.00"),
            delta_gift=Decimal("0.00"),
            principal_after=Decimal("10.00"),
            gift_after=Decimal("0.00"),
            biz_no=f"CM-BIZ-{suffix[:24]}",
        )
        setup.add_all([ledger, point_ledger])
        await setup.commit()
        source_id = source.id
        target_id = target.id
        local_store_id = local_store.id
        foreign_store_id = foreign_store.id
        ledger_id = ledger.id
        point_ledger_id = point_ledger.id

    try:
        async with maker() as check:
            if should_reject:
                # Exercise the full merge entry point on real MySQL rows. The
                # preflight must reject before changing either customer or ledger.
                with pytest.raises(AppException, match="总部或归属不明"):
                    await CustomerMergeService.merge(
                        check,
                        target_customer_id=target_id,
                        source_customer_id=source_id,
                        actor_store_id=local_store_id,
                    )
                await check.rollback()
            else:
                await CustomerMergeService._assert_store_wallet_ledger_scope(
                    check,
                    source_customer_id=source_id,
                    store_id=local_store_id,
                )

            persisted = (
                await check.execute(
                    select(BalanceLedger).where(BalanceLedger.id == ledger_id)
                )
            ).scalar_one()
            assert persisted.customer_id == source_id
            assert persisted.origin_customer_id == source_id
            assert persisted.entry_type == "RECHARGE"
            assert persisted.delta_principal == Decimal("10.00")
            assert persisted.delta_gift == Decimal("0.00")
            assert persisted.principal_after == Decimal("10.00")
            assert persisted.gift_after == Decimal("0.00")
            persisted_points = (
                await check.execute(
                    select(PointLedger).where(PointLedger.id == point_ledger_id)
                )
            ).scalar_one()
            assert persisted_points.customer_id == source_id
            assert persisted_points.origin_customer_id == source_id
            assert persisted_points.delta == 4
            assert persisted_points.balance_after == 4
            assert persisted.store_id == {
                "same": local_store_id,
                "foreign": foreign_store_id,
                "null": None,
            }[ledger_store_kind]

            if should_reject:
                customers = {
                    int(c.id): c
                    for c in (
                        await check.execute(
                            select(Customer).where(Customer.id.in_([source_id, target_id]))
                        )
                    ).scalars()
                }
                assert customers[source_id].status == 1
                assert customers[target_id].status == 1
                assert customers[source_id].points == 4
                assert customers[target_id].points == 2
                assert customers[source_id].balance_principal == Decimal("12.00")
                assert customers[target_id].balance_principal == Decimal("5.00")
                assert customers[source_id].balance_gift == Decimal("3.00")
                assert customers[target_id].balance_gift == Decimal("1.00")
    finally:
        async with maker() as cleanup:
            await cleanup.execute(delete(BalanceLedger).where(BalanceLedger.id == ledger_id))
            await cleanup.execute(delete(PointLedger).where(PointLedger.id == point_ledger_id))
            await cleanup.execute(delete(Customer).where(Customer.id.in_([source_id, target_id])))
            await cleanup.execute(delete(Store).where(Store.id.in_([local_store_id, foreign_store_id])))
            await cleanup.commit()
