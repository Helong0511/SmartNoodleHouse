"""Customer merge acquires customer row locks in deterministic ID order."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.exceptions import AppException
from app.models import Customer
from app.services.customer_merge_service import CustomerMergeService


class _EmptyScalars:
    def all(self):
        return []


class _EmptyResult:
    def scalars(self):
        return _EmptyScalars()


@pytest.mark.asyncio
async def test_merge_orders_customer_rows_before_for_update():
    db = SimpleNamespace(execute=AsyncMock(return_value=_EmptyResult()))

    with pytest.raises(AppException, match="顾客不存在"):
        await CustomerMergeService.merge(
            db,
            target_customer_id=20,
            source_customer_id=10,
        )

    statement = db.execute.await_args.args[0]
    order_by = tuple(statement._order_by_clauses)

    assert len(order_by) == 1
    assert order_by[0].compare(Customer.id.property.columns[0])
