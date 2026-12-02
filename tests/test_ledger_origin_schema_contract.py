"""Contract tests keeping ledger-origin ORM metadata and canonical DDL aligned."""
from __future__ import annotations

from pathlib import Path

import app.models  # noqa: F401 - register all mapped tables
from app.core.database import Base


SCHEMA_PATH = Path(__file__).resolve().parents[1] / "sql" / "struct.sql"


def test_ledger_origin_columns_match_orm_and_canonical_schema():
    schema = SCHEMA_PATH.read_text(encoding="utf-8")

    for table_name, index_name, foreign_key_name in (
        (
            "point_ledger",
            "ix_point_ledger_origin_customer_id",
            "fk_point_ledger_origin_customer",
        ),
        (
            "balance_ledger",
            "ix_balance_ledger_origin_customer_id",
            "fk_balance_ledger_origin_customer",
        ),
    ):
        table = Base.metadata.tables[table_name]
        column = table.c.origin_customer_id
        assert column.nullable is True

        foreign_key = next(iter(column.foreign_keys))
        assert foreign_key.target_fullname == "customers.id"
        assert foreign_key.ondelete == "SET NULL"

        indexes = {index.name: index for index in table.indexes}
        assert index_name in indexes
        assert column in indexes[index_name].columns

        start = schema.index(f"CREATE TABLE IF NOT EXISTS `{table_name}`")
        end = schema.index(";", start)
        ddl = schema[start:end]
        assert "`origin_customer_id`" in ddl
        assert f"INDEX `{index_name}`" in ddl
        assert f"CONSTRAINT `{foreign_key_name}`" in ddl
        assert "ON DELETE SET NULL" in ddl
