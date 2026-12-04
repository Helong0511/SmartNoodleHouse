"""Provision durable per-customer write-gate rows.

Revision ID: 0055_customer_write_gates
Revises: 0054_customer_ledger_origin

This migration owns only the gate table and MySQL provisioning triggers.
Flash-sale lifecycle columns and application write-path integration are separate.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0055_customer_write_gates"
down_revision = "0054_customer_ledger_origin"
branch_labels = None
depends_on = None


def _normalize_sql(value: str) -> str:
    return " ".join(str(value).replace("`", "").strip().rstrip(";").lower().split())


def _ensure_mysql_trigger(
    conn: sa.engine.Connection,
    *,
    name: str,
    table: str,
    timing: str,
    event: str,
    action: str,
    create_sql: str,
) -> None:
    """Create a trigger or verify an identical pre-existing partial-DDL artifact."""
    existing = conn.execute(
        sa.text(
            "SELECT EVENT_OBJECT_TABLE, ACTION_TIMING, EVENT_MANIPULATION, ACTION_STATEMENT "
            "FROM information_schema.TRIGGERS "
            "WHERE TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME = :name"
        ),
        {"name": name},
    ).mappings().one_or_none()

    if existing is None:
        conn.exec_driver_sql(create_sql)
        return

    metadata = (
        str(existing["EVENT_OBJECT_TABLE"]).lower(),
        str(existing["ACTION_TIMING"]).upper(),
        str(existing["EVENT_MANIPULATION"]).upper(),
    )
    expected = (table.lower(), timing.upper(), event.upper())
    if metadata != expected or _normalize_sql(existing["ACTION_STATEMENT"]) != _normalize_sql(action):
        raise RuntimeError(
            f"Existing trigger {name!r} differs from migration 0055; "
            "reconcile it manually before retrying."
        )


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)

    if not inspector.has_table("customers"):
        raise RuntimeError("customers table is required before provisioning customer write gates")

    if not inspector.has_table("customer_write_gates"):
        op.create_table(
            "customer_write_gates",
            sa.Column(
                "customer_id",
                sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
                primary_key=True,
                nullable=False,
            ),
            comment="Per-customer transaction mutex; contains no business state",
            mysql_engine="InnoDB",
            mysql_charset="utf8mb4",
            mysql_collate="utf8mb4_unicode_ci",
        )

    # Refuse to reuse a same-named but structurally incompatible partial artifact.
    gate_inspector = sa.inspect(conn)
    gate_columns = {column["name"] for column in gate_inspector.get_columns("customer_write_gates")}
    gate_pk = gate_inspector.get_pk_constraint("customer_write_gates").get("constrained_columns") or []
    if "customer_id" not in gate_columns or gate_pk != ["customer_id"]:
        raise RuntimeError(
            "Existing customer_write_gates table must have customer_id as its sole primary key"
        )
    if conn.dialect.name == "mysql":
        customer_id_column = next(
            column for column in gate_inspector.get_columns("customer_write_gates")
            if column["name"] == "customer_id"
        )
        if str(customer_id_column["type"]).upper() != "BIGINT" or customer_id_column["nullable"]:
            raise RuntimeError("customer_write_gates.customer_id must be a non-null BIGINT")
        engine_name = (gate_inspector.get_table_options("customer_write_gates").get("mysql_engine") or "").lower()
        if engine_name != "innodb":
            raise RuntimeError("customer_write_gates must use InnoDB for transactional row locking")

    # MySQL commits trigger DDL independently from Alembic's transaction.
    # Each trigger is independently retryable after a partial migration.
    if conn.dialect.name == "mysql":
        _ensure_mysql_trigger(
            conn,
            name="trg_customers_create_write_gate",
            table="customers",
            timing="AFTER",
            event="INSERT",
            action=(
                "INSERT IGNORE INTO customer_write_gates (customer_id) "
                "VALUES (NEW.id)"
            ),
            create_sql=(
                "CREATE TRIGGER trg_customers_create_write_gate "
                "AFTER INSERT ON customers FOR EACH ROW "
                "INSERT IGNORE INTO customer_write_gates (customer_id) VALUES (NEW.id)"
            ),
        )
        _ensure_mysql_trigger(
            conn,
            name="trg_customers_delete_write_gate",
            table="customers",
            timing="AFTER",
            event="DELETE",
            action="DELETE FROM customer_write_gates WHERE customer_id = OLD.id",
            create_sql=(
                "CREATE TRIGGER trg_customers_delete_write_gate "
                "AFTER DELETE ON customers FOR EACH ROW "
                "DELETE FROM customer_write_gates WHERE customer_id = OLD.id"
            ),
        )

    # Re-inspect after DDL and backfill missing rows without overwriting locks.
    if sa.inspect(conn).has_table("customers"):
        op.execute(
            sa.text(
                "INSERT INTO customer_write_gates (customer_id) "
                "SELECT c.id FROM customers AS c "
                "LEFT JOIN customer_write_gates AS g ON g.customer_id = c.id "
                "WHERE g.customer_id IS NULL"
            )
        )


def downgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name == "mysql":
        op.execute("DROP TRIGGER IF EXISTS trg_customers_delete_write_gate")
        op.execute("DROP TRIGGER IF EXISTS trg_customers_create_write_gate")

    if sa.inspect(conn).has_table("customer_write_gates"):
        op.drop_table("customer_write_gates")
