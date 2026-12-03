"""Customer merge must reject unsafe wallet scope before any mutation starts."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.exceptions import AppException
from app.models import Customer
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
@pytest.mark.parametrize("ledger_scope", ["foreign", "null"])
async def test_store_merge_wallet_rejection_happens_before_any_merge_mutation(
    monkeypatch, ledger_scope
):
    """Foreign/unscoped ledger rejection must precede every merge helper."""
    target = Customer(id=202, status=1)
    source = Customer(id=101, status=1)
    db = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                _Result(rows=[target, source]),  # ordered customer FOR UPDATE
                _Result(scalar=None),  # no foreign order
                _Result(scalar=None),  # no foreign recharge
                _Result(scalar=9001),  # foreign or NULL wallet ledger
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

    with pytest.raises(AppException, match="总部或归属不明"):
        await CustomerMergeService.merge(
            db,
            target_customer_id=202,
            source_customer_id=101,
            actor_store_id=7,
        )

    assert db.execute.await_count == 4
    for name, spy in spies.items():
        spy.assert_not_awaited()
