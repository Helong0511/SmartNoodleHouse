"""顾客合并事务边界回归测试。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request


@pytest.mark.asyncio
async def test_customer_merge_does_not_commit_before_staff_audit(monkeypatch):
    """员工审计失败时，不能留下已提交但缺少员工审计的顾客合并。"""
    from app.api import customers
    from app.services import store_scope

    db = SimpleNamespace(commit=AsyncMock())
    user = SimpleNamespace(id=17)
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/customers/2/merge",
            "headers": [],
            "query_string": b"",
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 12345),
            "scheme": "http",
        }
    )

    monkeypatch.setattr(store_scope, "require_bound_store", lambda *_args: None)
    monkeypatch.setattr(
        customers.CustomerMergeService,
        "merge",
        AsyncMock(
            return_value={
                "target_customer_id": 2,
                "source_customer_id": 1,
                "stats": {},
            }
        ),
    )
    monkeypatch.setattr(
        customers.AuditService,
        "log_staff",
        AsyncMock(side_effect=RuntimeError("staff audit storage unavailable")),
    )

    with pytest.raises(RuntimeError, match="staff audit storage unavailable"):
        await customers.merge_customers(
            target_id=2,
            body=customers.CustomerMergeBody(source_customer_id=1),
            request=request,
            db=db,
            user=user,
        )

    db.commit.assert_not_awaited()
    customers.CustomerMergeService.merge.assert_awaited_once()
    customers.AuditService.log_staff.assert_awaited_once()


@pytest.mark.asyncio
async def test_request_database_dependency_rolls_back_endpoint_failure(monkeypatch):
    """get_db owns the request transaction and rolls it back when the endpoint raises."""
    from app.core import database

    class FakeSession:
        def __init__(self):
            self.sync_session = SimpleNamespace(info={})
            self.commit = AsyncMock()
            self.rollback = AsyncMock()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    session = FakeSession()
    monkeypatch.setattr(database, "AsyncSessionLocal", lambda: session)

    dependency = database.get_db()
    yielded = await anext(dependency)
    assert yielded is session

    with pytest.raises(RuntimeError, match="staff audit failed"):
        await dependency.athrow(RuntimeError("staff audit failed"))

    session.commit.assert_not_awaited()
    session.rollback.assert_awaited_once()



@pytest.mark.asyncio
async def test_store_merge_rejects_unscoped_balance_ledger():
    """总部/未知归属流水必须在门店合并前阻断。"""
    from sqlalchemy import select
    from app.core.exceptions import AppException
    from app.models import BalanceLedger
    from app.services.customer_merge_service import CustomerMergeService

    class Result:
        def scalar_one_or_none(self):
            return 9001

    db = SimpleNamespace(execute=AsyncMock(return_value=Result()))

    with pytest.raises(AppException, match="总部或归属不明"):
        await CustomerMergeService._assert_store_wallet_ledger_scope(
            db, source_customer_id=101, store_id=7
        )

    statement = db.execute.await_args.args[0]
    compiled = str(statement.compile())
    assert "balance_ledger.store_id IS NULL" in compiled
    assert "balance_ledger.store_id !=" in compiled


@pytest.mark.asyncio
async def test_store_merge_allows_only_same_store_wallet_ledgers():
    """无异店/NULL流水时不阻断本店合并。"""
    from app.services.customer_merge_service import CustomerMergeService

    class Result:
        def scalar_one_or_none(self):
            return None

    db = SimpleNamespace(execute=AsyncMock(return_value=Result()))
    await CustomerMergeService._assert_store_wallet_ledger_scope(
        db, source_customer_id=101, store_id=7
    )
    db.execute.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["PointLedger", "BalanceLedger"])
async def test_customer_merge_preserves_original_ledger_customer(model_name):
    """合并流水时只填充首次来源，不覆盖已记录的原顾客。"""
    from app.models import BalanceLedger, PointLedger
    from app.services.customer_merge_service import CustomerMergeService

    model = {"PointLedger": PointLedger, "BalanceLedger": BalanceLedger}[model_name]

    class Result:
        rowcount = 3

    db = SimpleNamespace(execute=AsyncMock(return_value=Result()), flush=AsyncMock())
    stats = {}

    await CustomerMergeService._reassign_ledger(
        db, model, source_id=101, target_id=202, stat_key="moved", stats=stats
    )

    statement = db.execute.await_args.args[0]
    compiled = str(statement.compile(compile_kwargs={"literal_binds": True}))
    assert "coalesce" in compiled.lower()
    assert "origin_customer_id" in compiled
    assert "customer_id" in compiled
    assert "101" in compiled
    assert "202" in compiled
    assert stats["moved"] == 3
    db.flush.assert_awaited_once()
