"""Preserve original customer identity on point and wallet ledger rows.

Revision ID: 0054_customer_ledger_origin
Revises: 0053_pos_cash_refund_shift
"""
from __future__ import annotations

import copy
import sqlalchemy as sa
from alembic import op

revision = "0054_customer_ledger_origin"
down_revision = "0053_pos_cash_refund_shift"
branch_labels = None
depends_on = None


def _origin_column(table: str, customer_id_type: sa.types.TypeEngine) -> sa.Column:
    return sa.Column("origin_customer_id", copy.copy(customer_id_type),
        sa.ForeignKey("customers.id", name=f"fk_{table}_origin_customer", ondelete="SET NULL"),
        nullable=True, comment="Original customer account that generated the ledger snapshot")


def _has_origin_fk(inspector, table: str) -> bool:
    return any(
        fk.get("referred_table") == "customers"
        and fk.get("constrained_columns") == ["origin_customer_id"]
        and fk.get("referred_columns") == ["id"]
        for fk in inspector.get_foreign_keys(table)
    )


def _add_origin_column(table: str) -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table(table):
        return
    if not inspector.has_table("customers"):
        raise RuntimeError("customers table is required for ledger origin foreign keys")
    customer_cols = {c["name"]: c for c in inspector.get_columns("customers")}
    if "id" not in customer_cols:
        raise RuntimeError("customers.id is required for ledger origin foreign keys")

    columns = {c["name"] for c in inspector.get_columns(table)}
    has_column = "origin_customer_id" in columns
    has_fk = _has_origin_fk(inspector, table)
    index_name = f"ix_{table}_origin_customer_id"
    indexes = {i["name"] for i in inspector.get_indexes(table)}

    # Repair partial application: the column, FK and index are checked separately.
    if conn.dialect.name == "sqlite":
        if not has_column or not has_fk:
            with op.batch_alter_table(table, recreate="always") as batch:
                if not has_column:
                    batch.add_column(_origin_column(table, customer_cols["id"]["type"]))
                else:
                    batch.create_foreign_key(f"fk_{table}_origin_customer", "customers",
                        ["origin_customer_id"], ["id"], ondelete="SET NULL")
    else:
        if not has_column:
            op.add_column(table, _origin_column(table, customer_cols["id"]["type"]))
        elif not has_fk:
            op.create_foreign_key(f"fk_{table}_origin_customer", table, "customers",
                ["origin_customer_id"], ["id"], ondelete="SET NULL")

    indexes = {i["name"] for i in sa.inspect(conn).get_indexes(table)}
    if index_name not in indexes:
        op.create_index(index_name, table, ["origin_customer_id"])
    # Never backfill from customer_id: legacy merges may have reassigned ownership.


def upgrade() -> None:
    _add_origin_column("point_ledger")
    _add_origin_column("balance_ledger")


def downgrade() -> None:
    conn = op.get_bind()
    for table in ("balance_ledger", "point_ledger"):
        inspector = sa.inspect(conn)
        if not inspector.has_table(table):
            continue
        columns = {c["name"] for c in inspector.get_columns(table)}
        index_name = f"ix_{table}_origin_customer_id"
        indexes = {i["name"] for i in inspector.get_indexes(table)}
        fks = [fk for fk in inspector.get_foreign_keys(table)
            if "origin_customer_id" in (fk.get("constrained_columns") or [])]
        if conn.dialect.name == "sqlite":
            if fks or index_name in indexes or "origin_customer_id" in columns:
                with op.batch_alter_table(table, recreate="always") as batch:
                    for fk in fks:
                        if fk.get("name"):
                            batch.drop_constraint(fk["name"], type_="foreignkey")
                    if index_name in indexes:
                        batch.drop_index(index_name)
                    if "origin_customer_id" in columns:
                        batch.drop_column("origin_customer_id")
        else:
            for fk in fks:
                if fk.get("name"):
                    op.drop_constraint(fk["name"], table, type_="foreignkey")
            if index_name in indexes:
                op.drop_index(index_name, table_name=table)
            if "origin_customer_id" in columns:
                op.drop_column("origin_customer_id", table_name=table)
