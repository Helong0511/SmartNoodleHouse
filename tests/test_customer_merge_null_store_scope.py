"""Customer merge store-scope checks must reject NULL ownership."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import mysql

from app.core.exceptions import AppException
from app.models import Customer, Order, RechargeOrder
from app.services.customer_merge_service import CustomerMergeService


class _Result:
    def __init__(self, *, rows=None, scalar=None):
        self._rows = rows or []
        self._scalar = scalar

    def scalars(self):
        return self

    def all(self):
        return self._rows

    def scalar_one_or_none(self):
        return self._scalar


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "expected_table"),
    [(Order, "orders"), (RechargeOrder, "recharge_orders")],
)
async def test_store_merge_rejects_null_store_order_and_recharge_before_mutation(
    monkeypatch, model, expected_table
):
    """NULL store ownership is not evidence that a record belongs to this store."""
    target = Customer(id=202, status=1)
    source = Customer(id=101, status=1)
    db = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                _Result(rows=[target, source]),
                _Result(scalar=9001)
                if model is Order
                else _Result(scalar=None),
                _Result(scalar=9001)
                if model is RechargeOrder
                else _Result(scalar=None),
            ]
        )
    )

    mutation_helpers = (
        "_merge_platform_accounts",
        "_merge_identities",
        "_merge_dining_sessions",
        "_reassign_orders_payments",
        "_merge_coupons",
        "_merge_preferences",
        "_merge_faces",
        "_merge_social_benefits",
        "_reassign_simple",
        "_reassign_ledger",
        "_merge_wallet",
        "_merge_points_and_meta",
    )
    spies = {}
    for name in mutation_helpers:
        spy = AsyncMock()
        spies[name] = spy
        monkeypatch.setattr(CustomerMergeService, name, spy)

    with pytest.raises(AppException, match="其他门店有订单或充值"):
        await CustomerMergeService.merge(
            db,
            target_customer_id=202,
            source_customer_id=101,
            actor_store_id=7,
        )

    expected_query_index = 1 if model is Order else 2
    assert db.execute.await_count == 3
    statement = db.execute.await_args_list[expected_query_index].args[0]
    compiled = str(statement.compile(dialect=mysql.dialect()))
    assert f"{expected_table}.store_id IS NULL" in compiled
    assert f"{expected_table}.store_id !=" in compiled
    for spy in spies.values():
        spy.assert_not_awaited()
