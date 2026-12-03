"""Real MySQL regression for customer-merge wallet-ledger store scope."""
from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.exceptions import AppException
from app.models import BalanceLedger, Customer, Store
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
        customer = Customer(customer_no=f"CMC-{suffix[:24]}", nickname="Merge scope")
        setup.add_all([local_store, foreign_store, customer])
        await setup.flush()

        ledger_store_id = {
            "same": local_store.id,
            "foreign": foreign_store.id,
            "null": None,
        }[ledger_store_kind]
        ledger = BalanceLedger(
            customer_id=customer.id,
            store_id=ledger_store_id,
            entry_type="RECHARGE",
            delta_principal=Decimal("10.00"),
            delta_gift=Decimal("0.00"),
            principal_after=Decimal("10.00"),
            gift_after=Decimal("0.00"),
            biz_no=f"CM-BIZ-{suffix[:24]}",
        )
        setup.add(ledger)
        await setup.commit()
        customer_id = customer.id
        local_store_id = local_store.id
        foreign_store_id = foreign_store.id

    try:
        async with maker() as check:
            if should_reject:
                with pytest.raises(AppException, match="总部或归属不明"):
                    await CustomerMergeService._assert_store_wallet_ledger_scope(
                        check,
                        source_customer_id=customer_id,
                        store_id=local_store_id,
                    )
            else:
                await CustomerMergeService._assert_store_wallet_ledger_scope(
                    check,
                    source_customer_id=customer_id,
                    store_id=local_store_id,
                )

            persisted = (
                await check.execute(
                    select(BalanceLedger).where(BalanceLedger.customer_id == customer_id)
                )
            ).scalars().all()
            assert len(persisted) == 1
            assert persisted[0].store_id == {
                "same": local_store_id,
                "foreign": foreign_store_id,
                "null": None,
            }[ledger_store_kind]
    finally:
        async with maker() as cleanup:
            await cleanup.execute(
                delete(BalanceLedger).where(BalanceLedger.customer_id == customer_id)
            )
            await cleanup.execute(delete(Customer).where(Customer.id == customer_id))
            await cleanup.execute(delete(Store).where(Store.id.in_([local_store_id, foreign_store_id])))
            await cleanup.commit()
