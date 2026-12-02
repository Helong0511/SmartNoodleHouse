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
