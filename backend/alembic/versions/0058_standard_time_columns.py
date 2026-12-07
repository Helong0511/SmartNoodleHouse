"""Give every table the standard created_at / updated_at pair.

Revision ID: 0058_standard_time_columns
Revises: 0057_concurrency_and_schema_sync

The 2026-12-07 "unified time column standard" audit found 30 of 93 tables
without one or both standard columns (14 missing created_at, 25 missing
updated_at, 9 missing both). sql/struct.sql CANONICAL SCHEMA is now complete,
so fresh installs built by 0001_baseline already have them; this migration
brings databases upgraded from 0057 in line.

Standard (see docs/统一时间字段规范.md):
    created_at datetime(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
    updated_at datetime(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
               ON UPDATE CURRENT_TIMESTAMP(3)
Both store China-local naive time (UTC+08:00); MySQL session time_zone is
pinned by the application connection, never by the server default.

All operations are idempotent: 0001_baseline builds the columns from the
canonical DDL, so re-running this migration on a fresh database must be a
no-op. On SQLite (test-only) ON UPDATE is not supported; the ORM
TimestampMixin.onupdate hook provides the equivalent behaviour.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0058_standard_time_columns"
down_revision = "0057_concurrency_and_schema_sync"
branch_labels = None
depends_on = None

# Tables that lacked the standard column before this migration.
MISSING_CREATED = (
    "ab_assignments",
    "archived_order_snapshots",
    "category_sort_schedule_items",
    "customer_coupons",
    "customer_preferences",
    "customer_taste_profiles",
    "leader_fencing_state",
    "order_item_options",
    "order_items",
    "product_option_groups",
    "role_permissions",
    "store_settings",
    "system_settings",
    "webhook_inbox",
)
MISSING_UPDATED = (
    "ab_assignments",
    "archived_order_snapshots",
    "balance_ledger",
    "category_sort_schedule_items",
    "customer_behavior_events",
    "customer_coupons",
    "customer_segment_members",
    "delivery_callback_logs",
    "delivery_refunds",
    "delivery_sync_alerts",
    "financial_ledger",
    "operation_logs",
    "order_item_options",
    "order_items",
    "order_status_history",
    "payment_callback_receipts",
    "payment_status_history",
    "point_ledger",
    "processed_messages",
    "product_images",
    "product_option_groups",
    "role_permissions",
    "visitor_events",
    "webhook_inbox",
    "welcome_logs",
)

CREATED_DDL = (
    "ADD COLUMN `created_at` datetime(3) NOT NULL "
    "DEFAULT CURRENT_TIMESTAMP(3) COMMENT '创建时间'"
)
UPDATED_DDL = (
    "ADD COLUMN `updated_at` datetime(3) NOT NULL "
    "DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3) "
    "COMMENT '更新时间'"
)
# SQLite cannot express datetime(3)/ON UPDATE; DEFAULT keeps inserts working
# and TimestampMixin.onupdate handles the rest at the ORM layer.
CREATED_SQLITE = "ADD COLUMN created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP"
UPDATED_SQLITE = "ADD COLUMN updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP"


def _column_exists(conn, table: str, column: str) -> bool:
    if conn.dialect.name == "sqlite":
        rows = conn.execute(sa.text(f"PRAGMA table_info({table})")).fetchall()
        return any(r[1] == column for r in rows)
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t AND COLUMN_NAME = :c"
            ),
            {"t": table, "c": column},
        ).scalar()
    )


def _add_standard_column(conn, table: str, column: str) -> None:
    if _column_exists(conn, table, column):
        return
    sqlite = conn.dialect.name == "sqlite"
    if column == "created_at":
        ddl = CREATED_SQLITE if sqlite else CREATED_DDL
    else:
        ddl = UPDATED_SQLITE if sqlite else UPDATED_DDL
    conn.execute(sa.text(f"ALTER TABLE `{table}` {ddl}"))


def upgrade() -> None:
    conn = op.get_bind()
    for table in MISSING_CREATED:
        _add_standard_column(conn, table, "created_at")
    for table in MISSING_UPDATED:
        _add_standard_column(conn, table, "updated_at")


def downgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name == "mysql":
        for table in MISSING_CREATED:
            if _column_exists(conn, table, "created_at"):
                conn.execute(sa.text(f"ALTER TABLE `{table}` DROP COLUMN `created_at`"))
        for table in MISSING_UPDATED:
            if _column_exists(conn, table, "updated_at"):
                conn.execute(sa.text(f"ALTER TABLE `{table}` DROP COLUMN `updated_at`"))
        return
    # SQLite needs batch mode to rebuild the table when dropping a column.
    for table, column in (
        [(t, "created_at") for t in MISSING_CREATED]
        + [(t, "updated_at") for t in MISSING_UPDATED]
    ):
        if _column_exists(conn, table, column):
            with op.batch_alter_table(table) as batch_op:
                batch_op.drop_column(column)
