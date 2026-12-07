"""数据库并发防线回归：结构真源与 SQLite 测试环境的一致性。

对应 docs/数据库结构与代码契合审查报告_2026-12-07.md 的 P1 项，
以及本轮新增的「每桌仅一个 OPEN 桌局」约束。
"""
import os
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

ROOT = Path(__file__).resolve().parents[1]


def _schema_parts():
    raw = (ROOT / "sql" / "struct.sql").read_text(encoding="utf-8")
    start = raw.find("-- BEGIN CANONICAL SCHEMA")
    end = raw.find("-- END CANONICAL SCHEMA")
    assert start >= 0 and end > start
    return raw[start:end], raw[end:]


def test_canonical_schema_has_concurrency_guards():
    canonical, tail = _schema_parts()
    # 每桌仅一个 OPEN 桌局（生成列 + 唯一索引）
    assert "`open_table_key` bigint UNSIGNED GENERATED ALWAYS AS" in canonical
    assert "uk_tp_one_open_per_table" in canonical
    # 热点表的 DB 层数值防线
    for name in (
        "chk_oi_qty_pos", "chk_sci_qty_pos", "chk_mfss_stock",
        "chk_payments_amount_nonneg", "chk_cust_balance_nonneg",
        "chk_oe_attempts", "chk_qt_positive", "chk_tp_revision",
    ):
        assert name in canonical, name
    # 0040/0041 旧版无外键 DDL 已从真源尾部清理
    assert "CREATE TABLE" not in tail


def test_canonical_schema_keeps_orm_fk_parity():
    canonical, _ = _schema_parts()
    for name in (
        "fk_customers_first_seen_store", "fk_customers_first_seen_table",
        "fk_bl_payment", "fk_bl_refund", "fk_prr_reviewed_by", "fk_prr_refund",
    ):
        assert name in canonical, name


@pytest.mark.asyncio
async def test_sqlite_enforces_one_open_party_per_table(db_session):
    """SQLite 侧的部分唯一索引必须与 MySQL 生成列唯一索引等价。"""
    url = os.environ.get("TEST_DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    if not url.startswith("sqlite"):
        pytest.skip("MySQL 生成列约束由真实库验证")
    insert = (
        "INSERT INTO table_parties "
        "(store_id, table_id, host_customer_id, status, revision, expires_at) "
        "VALUES (:store, :tbl, :host, 'OPEN', 1, '2030-01-01 00:00:00')"
    )
    await db_session.execute(text(insert), {"store": 1, "tbl": 1, "host": 1})
    with pytest.raises(IntegrityError):
        await db_session.execute(text(insert), {"store": 1, "tbl": 1, "host": 2})
    await db_session.rollback()


@pytest.mark.asyncio
async def test_sqlite_enforces_check_constraints(db_session):
    """新增 CHECK 已同步到 ORM，create_all() 环境同样能拒绝非法值。"""
    url = os.environ.get("TEST_DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    if not url.startswith("sqlite"):
        pytest.skip("MySQL CHECK 由真实库验证")
    with pytest.raises(IntegrityError):
        await db_session.execute(text(
            "INSERT INTO table_parties "
            "(store_id, table_id, host_customer_id, status, revision, expires_at) "
            "VALUES (2, 2, 2, 'OPEN', 0, '2030-01-01 00:00:00')"
        ))
    await db_session.rollback()
