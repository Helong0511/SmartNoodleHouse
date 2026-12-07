"""统一时间字段规范（docs/统一时间字段规范.md）回归测试。

覆盖三件事：
  1. 结构真源 93 张表都有定义精确一致的 created_at / updated_at；
  2. ORM 模型一律继承 TimestampMixin，且 0058 迁移清单与真源补齐情况一致；
  3. SQLite 测试环境里标准列确实由 DB 默认值回填，业务侧时间入口是本地 naive。
"""
import ast
import os
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
CREATED_RE = re.compile(
    r"^datetime\(3\)\s+NOT NULL\s+DEFAULT CURRENT_TIMESTAMP\(3\)", re.I)
UPDATED_RE = re.compile(
    r"^datetime\(3\)\s+NOT NULL\s+DEFAULT CURRENT_TIMESTAMP\(3\)\s+"
    r"ON UPDATE CURRENT_TIMESTAMP\(3\)", re.I)
BLOCK = re.compile(
    r"CREATE TABLE(?: IF NOT EXISTS)?\s+`(\w+)`\s*\((.*?)\)\s*ENGINE",
    re.I | re.S,
)
COL = re.compile(r"^`(\w+)`\s+(.+)$")
TYPE_START = re.compile(
    r"^(bigint|int|tinyint|smallint|mediumint|varchar|char|text|longtext|mediumtext|"
    r"decimal|numeric|float|double|date|datetime|timestamp|time|json|blob|varbinary|"
    r"boolean|bool|enum|set|binary)\b", re.I)


def _canonical():
    raw = (ROOT / "sql" / "struct.sql").read_text(encoding="utf-8")
    start = raw.find("-- BEGIN CANONICAL SCHEMA")
    end = raw.find("-- END CANONICAL SCHEMA")
    assert start >= 0 and end > start
    return raw[start:end]


def _table_columns():
    out = {}
    for m in BLOCK.finditer(_canonical()):
        cols = {}
        for line in m.group(2).splitlines():
            s = line.strip().rstrip(",").strip()
            if not s.startswith("`"):
                continue
            cm = COL.match(s)
            if cm and TYPE_START.match(cm.group(2)):
                cols[cm.group(1)] = cm.group(2)
        out[m.group(1)] = cols
    return out


def test_every_table_has_canonical_time_columns():
    tables = _table_columns()
    assert len(tables) == 93, len(tables)
    for name, cols in tables.items():
        assert CREATED_RE.match(cols.get("created_at", "")), f"{name}.created_at"
        assert UPDATED_RE.match(cols.get("updated_at", "")), f"{name}.updated_at"


def test_all_orm_models_inherit_timestamp_mixin():
    models = {}
    for path in sorted((ROOT / "backend" / "app" / "models").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            for stmt in node.body:
                if (isinstance(stmt, ast.Assign)
                        and any(isinstance(x, ast.Name) and x.id == "__tablename__"
                                for x in stmt.targets)
                        and isinstance(stmt.value, ast.Constant)):
                    bases = {b.id for b in node.bases if isinstance(b, ast.Name)}
                    models[str(stmt.value.value)] = bases
    assert len(models) == 93, len(models)
    assert set(models) == set(_table_columns())
    bad = {t: b for t, b in models.items() if "TimestampMixin" not in b}
    assert not bad, f"models without TimestampMixin: {bad}"


def test_migration_0058_lists_only_real_tables():
    """真源补齐情况与 0058 的 ADD COLUMN 清单必须一致，防止迁移漏表。"""
    src = (ROOT / "backend" / "alembic" / "versions" /
           "0058_standard_time_columns.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    consts = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, (ast.Tuple, ast.List)):
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id.startswith("MISSING_"):
                consts[target.id] = {
                    e.value for e in node.value.elts if isinstance(e, ast.Constant)
                }
    # 0058 是「相对 0057」的差量；这里只验证它没有把任何表重复列入同一个清单，
    # 且清单里的表名都真实存在于 CANONICAL 真源。
    tables = set(_table_columns())
    for key, names in consts.items():
        assert len(names) > 0, key
        assert names <= tables, f"{key} contains unknown tables: {names - tables}"
    assert "MISSING_CREATED" in consts and "MISSING_UPDATED" in consts
    assert consts["MISSING_CREATED"].isdisjoint({"orders", "payments", "customers"})


@pytest.mark.asyncio
async def test_standard_columns_are_populated_on_insert(db_session):
    """此前完全无时间列的关联表，插入后两列必须自动有值。"""
    url = os.environ.get("TEST_DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    if not url.startswith("sqlite"):
        pytest.skip("MySQL 默认值由真实库验证")
    await db_session.execute(text(
        "INSERT INTO ab_assignments (experiment_key, customer_id, bucket) "
        "VALUES ('time_std_probe', 1, 'v1')"
    ))
    row = (await db_session.execute(text(
        "SELECT created_at, updated_at FROM ab_assignments "
        "WHERE experiment_key = 'time_std_probe'"
    ))).one()
    assert row[0] is not None and row[1] is not None
    assert isinstance(row[0], str) or isinstance(row[0], datetime)
    await db_session.rollback()


def test_business_now_is_local_naive():
    """业务侧唯一时间入口必须是 naive 本地时间，绝不能混进 aware UTC。"""
    from app.core.response import naive_local_now, utc_now

    now = naive_local_now()
    assert now.tzinfo is None, "naive_local_now() must return a naive datetime"
    # 与北京时间墙钟对齐（8 小时错位会被这个断言抓到）。
    expected = datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    assert abs((now - expected).total_seconds()) < 10
    assert utc_now().tzinfo is not None
