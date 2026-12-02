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
    return sa.Column(
        "origin_customer_id",
        copy.copy(customer_id_type),
        sa.ForeignKey(
            "customers.id",
            name=f"fk_{table}_origin_customer",
            ondelete="SET NULL",
        ),
        nullable=True,
        comment="Original customer account that generated the ledger snapshot",
    )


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

    customer_columns = {
        column["name"]: column for column in inspector.get_columns("customers")
    }
    if "id" not in customer_columns:
        raise RuntimeError("customers.id is required for ledger origin foreign keys")

    columns = {column["name"] for column in inspector.get_columns(table)}
    has_column = "origin_customer_id" in columns
    has_fk = _has_origin_fk(inspector, table)
    index_name = f"ix_{table}_origin_customer_id"
    indexes = {index["name"] for index in inspector.get_indexes(table)}

    # Recover each artifact independently. MySQL DDL may have committed the
    # nullable column before a later FK/index operation failed.
    if conn.dialect.name == "sqlite":
        if not has_column or not has_fk:
            with op.batch_alter_table(table, recreate="always") as batch:
                if not has_column:
                    batch.add_column(
                        _origin_column(table, customer_columns["id"]["type"])
                    )
                else:
                    batch.create_foreign_key(
                        f"fk_{table}_origin_customer",
                        "customers",
                        ["origin_customer_id"],
                        ["id"],
                        ondelete="SET NULL",
                    )
    else:
        if not has_column:
            op.add_column(
                table,
                _origin_column(table, customer_columns["id"]["type"]),
            )
        elif not has_fk:
            op.create_foreign_key(
                f"fk_{table}_origin_customer",
                table,
                "customers",
                ["origin_customer_id"],
                ["id"],
                ondelete="SET NULL",
            )

    # Re-inspect after DDL so a partially completed run can safely resume.
    indexes = {index["name"] for index in sa.inspect(conn).get_indexes(table)}
    if index_name not in indexes:
        op.create_index(index_name, table, ["origin_customer_id"])

    # Do not infer legacy origins from customer_id: previous merges may have
    # reassigned ownership, so NULL is the only truthful value for old rows.


def upgrade() -> None:
    _add_origin_column("point_ledger")
    _add_origin_column("balance_ledger")


def downgrade() -> None:
    conn = op.get_bind()
    for table in ("balance_ledger", "point_ledger"):
        inspector = sa.inspect(conn)
        if not inspector.has_table(table):
            continue

        columns = {column["name"] for column in inspector.get_columns(table)}
        index_name = f"ix_{table}_origin_customer_id"
        indexes = {index["name"] for index in inspector.get_indexes(table)}
        foreign_keys = [
            fk for fk in inspector.get_foreign_keys(table)
            if "origin_customer_id" in (fk.get("constrained_columns") or [])
        ]

        if conn.dialect.name == "sqlite":
            if foreign_keys or index_name in indexes or "origin_customer_id" in columns:
                with op.batch_alter_table(table, recreate="always") as batch:
                    for fk in foreign_keys:
                        if fk.get("name"):
                            batch.drop_constraint(fk["name"], type_="foreignkey")
                    if index_name in indexes:
                        batch.drop_index(index_name)
                    if "origin_customer_id" in columns:
                        batch.drop_column("origin_customer_id")
        else:
            for fk in foreign_keys:
                if fk.get("name"):
                    op.drop_constraint(fk["name"], table, type_="foreignkey")
            if index_name in indexes:
                op.drop_index(index_name, table_name=table)
            if "origin_customer_id" in columns:
                op.drop_column(table, "origin_customer_id")
