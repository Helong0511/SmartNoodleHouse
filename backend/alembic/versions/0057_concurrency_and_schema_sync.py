"""Align canonical schema with ORM/query reality; retire unused write-gate table.

Revision ID: 0057_concurrency_and_schema_sync
Revises: 0056_coupon_expiry_index

Changes (all idempotent, because 0001_baseline already builds them from
sql/struct.sql CANONICAL SCHEMA on a fresh install):
1. 40 indexes: ORM-declared indexes missing from the canonical DDL,
   explicit indexes for FK columns, and 5s/10s scheduler sweep indexes.
2. 6 foreign keys that existed only in ORM metadata.
3. 16 DB-level CHECK guards for high-concurrency / ledger tables.
4. One-open-party-per-table generated column + unique index (P1 concurrency fix).
5. delivery_orders fee/status columns aligned to NOT NULL (ORM already assumes it).
6. Backfill the 11 flash-sale FKs on databases upgraded through 0040/0041.
7. Retire customer_write_gates + its 2 MySQL triggers: runtime code never
   selects it FOR UPDATE; customers rows are already the mutex. Keeping a
   half-wired object in the schema would keep baseline and head out of sync.

MySQL 8.0.16+ is required for CHECK enforcement; on SQLite the ORM
CheckConstraint and tests/conftest.py partial indexes provide the parity.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0057_concurrency_and_schema_sync"
down_revision = "0056_coupon_expiry_index"
branch_labels = None
depends_on = None

INDEXES = [('balance_ledger', 'ix_bl_order_id', ['order_id'], False),
 ('cashier_shifts', 'idx_shift_closed_by', ['closed_by'], False),
 ('customer_preferences', 'ix_cp_category_customer', ['category', 'customer_id'], False),
 ('customers', 'idx_customers_first_seen_store', ['first_seen_store_id'], False),
 ('customers', 'idx_customers_first_seen_table', ['first_seen_table_id'], False),
 ('customers', 'idx_customers_status_created', ['status', 'created_at'], False),
 ('table_parties', 'uk_tp_one_open_per_table', ['open_table_key'], True),
 ('face_profiles', 'ix_fp_consent_customer', ['consent_status', 'customer_id'], False),
 ('financial_ledger', 'ix_financial_ledger_payment_id', ['payment_id'], False),
 ('financial_ledger', 'ix_financial_ledger_refund_id', ['refund_id'], False),
 ('financial_ledger', 'idx_fl_delivery_order', ['delivery_order_id'], False),
 ('financial_ledger', 'idx_fl_delivery_refund', ['delivery_refund_id'], False),
 ('orders', 'idx_orders_customer_coupon', ['customer_coupon_id'], False),
 ('orders', 'idx_orders_customer_voucher', ['customer_voucher_id'], False),
 ('outbox_events', 'idx_oe_locked_by', ['locked_by', 'status'], False),
 ('pos_refund_requests', 'idx_prr_reviewed_by', ['reviewed_by'], False),
 ('pos_refund_requests', 'idx_prr_refund_id', ['refund_id'], False),
 ('webhook_inbox', 'idx_wi_attempt_count', ['attempt_count'], False),
 ('customer_favorite_products', 'ix_customer_favorite_products_product_id', ['product_id'], False),
 ('customer_favorite_products', 'ix_customer_favorite_products_store_id', ['store_id'], False),
 ('invoice_requests', 'ix_invoice_requests_status', ['status'], False),
 ('invoice_requests', 'ix_invoice_customer', ['customer_id'], False),
 ('queue_tickets', 'ix_queue_tickets_status', ['status'], False),
 ('customer_social_identities', 'idx_csi_status', ['status', 'customer_id'], False),
 ('customer_social_identities', 'idx_csi_reviewed_by', ['reviewed_by'], False),
 ('social_benefit_rules', 'idx_sbr_coupon_template', ['coupon_template_id'], False),
 ('social_benefit_rules', 'idx_sbr_gift_product', ['gift_product_id'], False),
 ('social_benefit_redemptions', 'ix_social_benefit_redemptions_store_id', ['store_id'], False),
 ('social_benefit_redemptions', 'idx_sbrd_coupon', ['coupon_id'], False),
 ('social_benefit_redemptions', 'idx_sbrd_operator', ['operator_user_id'], False),
 ('marketing_campaigns', 'idx_mc_segment', ['segment_id'], False),
 ('marketing_campaigns', 'idx_mc_coupon_template', ['coupon_template_id'], False),
 ('marketing_campaigns', 'idx_mc_created_by', ['created_by'], False),
 ('marketing_tasks', 'idx_mt_store', ['store_id'], False),
 ('marketing_message_logs', 'idx_mml_store', ['store_id'], False),
 ('campaign_attributions', 'idx_ca_store', ['store_id'], False),
 ('campaign_attributions', 'idx_ca_coupon', ['coupon_id'], False),
 ('marketing_flash_sales', 'idx_mfs_product', ['product_id'], False),
 ('marketing_flash_sale_claims', 'idx_mfsc_store', ['store_id'], False),
 ('marketing_flash_sale_claims', 'idx_mfsc_verified_by', ['verified_by'], False)]
FOREIGN_KEYS = [('balance_ledger', 'fk_bl_payment', 'payment_id', 'payments', 'id', 'RESTRICT', 'RESTRICT'),
 ('balance_ledger', 'fk_bl_refund', 'refund_id', 'payment_refunds', 'id', 'RESTRICT', 'RESTRICT'),
 ('customers',
  'fk_customers_first_seen_store',
  'first_seen_store_id',
  'stores',
  'id',
  'RESTRICT',
  'RESTRICT'),
 ('customers',
  'fk_customers_first_seen_table',
  'first_seen_table_id',
  'tables',
  'id',
  'RESTRICT',
  'RESTRICT'),
 ('pos_refund_requests', 'fk_prr_reviewed_by', 'reviewed_by', 'users', 'id', 'RESTRICT', 'RESTRICT'),
 ('pos_refund_requests', 'fk_prr_refund', 'refund_id', 'payment_refunds', 'id', 'RESTRICT', 'RESTRICT')]
CHECKS = [('balance_ledger', 'chk_bl_after_nonneg', '`principal_after` >= 0 AND `gift_after` >= 0'),
 ('customers',
  'chk_cust_balance_nonneg',
  '`balance_principal` >= 0 AND `balance_gift` >= 0 AND `points` >= 0'),
 ('delivery_orders', 'chk_do_fees', '`delivery_fee` >= 0 AND `packing_fee` >= 0 AND `platform_fee` >= 0'),
 ('table_parties', 'chk_tp_revision', '`revision` >= 1'),
 ('shared_cart_items', 'chk_sci_qty_pos', '`quantity` >= 1'),
 ('order_items', 'chk_oi_qty_pos', '`quantity` >= 1'),
 ('order_items', 'chk_oi_amounts', '`unit_price_snapshot` >= 0 AND `subtotal` >= 0'),
 ('orders',
  'chk_orders_amounts',
  '`subtotal` >= 0 AND `discount_amount` >= 0 AND `total_amount` >= 0 AND `coupon_discount` >= 0 AND '
  '`voucher_discount` >= 0 AND `packing_fee` >= 0'),
 ('outbox_events', 'chk_oe_attempts', '`attempt_count` >= 0 AND `max_attempts` >= 0'),
 ('payment_refunds', 'chk_refund_amount_pos', '`amount` > 0'),
 ('payments', 'chk_payments_amount_nonneg', '`amount` >= 0'),
 ('point_ledger', 'chk_pl_balance_nonneg', '`balance_after` >= 0'),
 ('webhook_inbox', 'chk_wi_attempts', '`attempt_count` >= 0'),
 ('queue_tickets', 'chk_qt_positive', '`number` >= 1 AND `people_count` >= 1'),
 ('marketing_flash_sale_stocks',
  'chk_mfss_stock',
  '`total_quantity` >= 0 AND `remaining_quantity` >= 0 AND `remaining_quantity` <= `total_quantity`'),
 ('marketing_flash_sale_claims', 'chk_mfsc_unit_pos', '`unit_no` >= 1')]
FLASH_SALE_FKS = [('marketing_campaign_stores',
  'fk_mcs_campaign',
  'campaign_id',
  'marketing_campaigns',
  'id',
  'CASCADE',
  'RESTRICT'),
 ('marketing_campaign_stores', 'fk_mcs_store', 'store_id', 'stores', 'id', 'CASCADE', 'RESTRICT'),
 ('marketing_flash_sales',
  'fk_mfs_campaign',
  'campaign_id',
  'marketing_campaigns',
  'id',
  'CASCADE',
  'RESTRICT'),
 ('marketing_flash_sales', 'fk_mfs_product', 'product_id', 'products', 'id', 'RESTRICT', 'RESTRICT'),
 ('marketing_flash_sale_stocks',
  'fk_mfss_campaign',
  'campaign_id',
  'marketing_campaigns',
  'id',
  'CASCADE',
  'RESTRICT'),
 ('marketing_flash_sale_stocks', 'fk_mfss_store', 'store_id', 'stores', 'id', 'CASCADE', 'RESTRICT'),
 ('marketing_flash_sale_stocks', 'fk_mfss_product', 'product_id', 'products', 'id', 'RESTRICT', 'RESTRICT'),
 ('marketing_flash_sale_claims',
  'fk_mfsc_campaign',
  'campaign_id',
  'marketing_campaigns',
  'id',
  'CASCADE',
  'RESTRICT'),
 ('marketing_flash_sale_claims', 'fk_mfsc_store', 'store_id', 'stores', 'id', 'CASCADE', 'RESTRICT'),
 ('marketing_flash_sale_claims', 'fk_mfsc_customer', 'customer_id', 'customers', 'id', 'CASCADE', 'RESTRICT'),
 ('marketing_flash_sale_claims', 'fk_mfsc_verified_by', 'verified_by', 'users', 'id', 'SET NULL', 'RESTRICT')]
NULLABLE_COLUMNS = [('delivery_orders', 'platform_fee', 'decimal(10, 2)', False),
 ('delivery_orders', 'packing_fee', 'decimal(10, 2)', False),
 ('delivery_orders', 'delivery_fee', 'decimal(10, 2)', False),
 ('delivery_orders', 'refund_status', 'varchar(30)', False)]
# These 3 config tables gained TimestampMixin in ORM; SQL used to only have
# created_at. Kept in sync on both fresh and upgraded databases.
ADDED_TIMESTAMP_COLUMNS = ('coupon_templates', 'member_levels', 'permissions')


def _index_exists(conn, table: str, name: str) -> bool:
    if conn.dialect.name == "sqlite":
        rows = conn.execute(sa.text(f"PRAGMA index_list({table})")).fetchall()
        return any(r[1] == name for r in rows)
    return bool(conn.execute(
        sa.text("SELECT 1 FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t AND INDEX_NAME = :n"),
        {"t": table, "n": name},
    ).scalar())


def _fk_exists(conn, table: str, name: str) -> bool:
    if conn.dialect.name == "sqlite":
        return False
    return bool(conn.execute(
        sa.text("SELECT 1 FROM information_schema.TABLE_CONSTRAINTS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t "
                "AND CONSTRAINT_NAME = :n AND CONSTRAINT_TYPE = 'FOREIGN KEY'"),
        {"t": table, "n": name},
    ).scalar())


def _check_exists(conn, table: str, name: str) -> bool:
    if conn.dialect.name == "sqlite":
        return False
    return bool(conn.execute(
        sa.text("SELECT 1 FROM information_schema.TABLE_CONSTRAINTS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t "
                "AND CONSTRAINT_NAME = :n AND CONSTRAINT_TYPE = 'CHECK'"),
        {"t": table, "n": name},
    ).scalar())


def _column_exists(conn, table: str, column: str) -> bool:
    if conn.dialect.name == "sqlite":
        rows = conn.execute(sa.text(f"PRAGMA table_info({table})")).fetchall()
        return any(r[1] == column for r in rows)
    return bool(conn.execute(
        sa.text("SELECT 1 FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t AND COLUMN_NAME = :c"),
        {"t": table, "c": column},
    ).scalar())


def _add_index(conn, table, name, cols, unique):
    if _index_exists(conn, table, name):
        return
    collist = ", ".join("`" + c + "`" for c in cols)
    if conn.dialect.name == "sqlite":
        conn.execute(sa.text(
            f"CREATE {'UNIQUE ' if unique else ''}INDEX IF NOT EXISTS {name} "
            f"ON {table} ({', '.join(cols)})"
        ))
    else:
        conn.execute(sa.text(
            f"ALTER TABLE `{table}` ADD {'UNIQUE ' if unique else ''}INDEX `{name}` ({collist})"
        ))


def _add_fk(conn, table, name, col, ref_table, ref_col, on_delete, on_update):
    if conn.dialect.name != "mysql" or _fk_exists(conn, table, name):
        return
    # 0057 INDEXES already declares explicit supporting indexes for every FK
    # column; MySQL creates an implicit one for any legacy gap.
    conn.execute(sa.text(
        f"ALTER TABLE `{table}` ADD CONSTRAINT `{name}` "
        f"FOREIGN KEY (`{col}`) REFERENCES `{ref_table}` (`{ref_col}`) "
        f"ON DELETE {on_delete} ON UPDATE {on_update}"
    ))


def upgrade() -> None:
    conn = op.get_bind()
    mysql = conn.dialect.name == "mysql"
    inspector = sa.inspect(conn)
    existing = set(inspector.get_table_names())

    for table, name, cols, unique in INDEXES:
        # uk_tp_one_open_per_table depends on the generated column added below.
        if name == "uk_tp_one_open_per_table":
            continue
        if table in existing:
            _add_index(conn, table, name, cols, unique)

    for table in ADDED_TIMESTAMP_COLUMNS:
        if table in existing and not _column_exists(conn, table, "updated_at"):
            if mysql:
                conn.execute(sa.text(
                    f"ALTER TABLE `{table}` ADD COLUMN `updated_at` datetime(3) NOT NULL "
                    "DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3) "
                    "COMMENT '更新时间' AFTER `created_at`"
                ))
            else:
                conn.execute(sa.text(
                    f"ALTER TABLE {table} ADD COLUMN updated_at DATETIME DEFAULT CURRENT_TIMESTAMP"
                ))

    # Per-table OPEN uniqueness. SQLite uses a partial unique index instead.
    if "table_parties" in existing and not _index_exists(conn, "table_parties", "uk_tp_one_open_per_table"):
        if mysql:
            if not _column_exists(conn, "table_parties", "open_table_key"):
                conn.execute(sa.text(
                    "ALTER TABLE `table_parties` ADD COLUMN `open_table_key` "
                    "bigint UNSIGNED GENERATED ALWAYS AS "
                    "(IF(`status` = 'OPEN', `table_id`, NULL)) STORED"
                ))
            conn.execute(sa.text(
                "ALTER TABLE `table_parties` ADD UNIQUE INDEX "
                "`uk_tp_one_open_per_table` (`open_table_key`)"
            ))
        else:
            conn.execute(sa.text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uk_tp_one_open_per_table "
                "ON table_parties(table_id) WHERE status = 'OPEN'"
            ))

    # Nullable alignment (MySQL only; SQLite cannot MODIFY COLUMN).
    if mysql:
        for table, col, type_, nullable in NULLABLE_COLUMNS:
            if table in existing and not nullable:
                default = "0.00" if "decimal" in type_ else "'NONE'"
                conn.execute(sa.text(
                    f"UPDATE `{table}` SET `{col}` = {default} WHERE `{col}` IS NULL"
                ))
                conn.execute(sa.text(
                    f"ALTER TABLE `{table}` MODIFY `{col}` {type_} NOT NULL DEFAULT {default}"
                ))

    for row in FOREIGN_KEYS:
        if row[0] in existing:
            _add_fk(conn, *row)

    # Legacy databases upgraded through 0040/0041 lack these FKs.
    for row in FLASH_SALE_FKS:
        if row[0] in existing:
            _add_fk(conn, *row)

    if mysql:
        for table, name, expr in CHECKS:
            if table in existing and not _check_exists(conn, table, name):
                conn.execute(sa.text(
                    f"ALTER TABLE `{table}` ADD CONSTRAINT `{name}` CHECK ({expr})"
                ))

    # Retire the half-wired per-customer write gate created by 0055.
    if mysql:
        conn.execute(sa.text("DROP TRIGGER IF EXISTS trg_customers_delete_write_gate"))
        conn.execute(sa.text("DROP TRIGGER IF EXISTS trg_customers_create_write_gate"))
    if "customer_write_gates" in set(sa.inspect(conn).get_table_names()):
        op.drop_table("customer_write_gates")


def downgrade() -> None:
    """Reverse the schema changes; re-provision the 0055 gate objects on MySQL."""
    conn = op.get_bind()
    mysql = conn.dialect.name == "mysql"
    inspector = sa.inspect(conn)
    existing = set(inspector.get_table_names())

    if mysql:
        for table, name, expr in CHECKS:
            if table in existing and _check_exists(conn, table, name):
                conn.execute(sa.text(f"ALTER TABLE `{table}` DROP CHECK `{name}`"))
        for row in reversed(FOREIGN_KEYS + FLASH_SALE_FKS):
            table, name = row[0], row[1]
            if table in existing and _fk_exists(conn, table, name):
                conn.execute(sa.text(f"ALTER TABLE `{table}` DROP FOREIGN KEY `{name}`"))
        for table, name, cols, unique in INDEXES:
            if table in existing and _index_exists(conn, table, name):
                conn.execute(sa.text(f"ALTER TABLE `{table}` DROP INDEX `{name}`"))
        if _index_exists(conn, "table_parties", "uk_tp_one_open_per_table"):
            conn.execute(sa.text("ALTER TABLE `table_parties` DROP INDEX `uk_tp_one_open_per_table`"))
        if _column_exists(conn, "table_parties", "open_table_key"):
            conn.execute(sa.text("ALTER TABLE `table_parties` DROP COLUMN `open_table_key`"))
        for table in ADDED_TIMESTAMP_COLUMNS:
            if table in existing and _column_exists(conn, table, "updated_at"):
                conn.execute(sa.text(f"ALTER TABLE `{table}` DROP COLUMN `updated_at`"))

    if "customer_write_gates" not in set(sa.inspect(conn).get_table_names()):
        op.create_table(
            "customer_write_gates",
            sa.Column("customer_id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
                      primary_key=True, nullable=False),
            mysql_engine="InnoDB", mysql_charset="utf8mb4",
            mysql_collate="utf8mb4_unicode_ci",
        )
        if mysql and "customers" in existing:
            conn.execute(sa.text(
                "INSERT INTO customer_write_gates (customer_id) "
                "SELECT c.id FROM customers AS c "
                "LEFT JOIN customer_write_gates AS g ON g.customer_id = c.id "
                "WHERE g.customer_id IS NULL"
            ))
            conn.execute(sa.text(
                "CREATE TRIGGER trg_customers_create_write_gate AFTER INSERT ON customers "
                "FOR EACH ROW INSERT IGNORE INTO customer_write_gates (customer_id) VALUES (NEW.id)"
            ))
            conn.execute(sa.text(
                "CREATE TRIGGER trg_customers_delete_write_gate AFTER DELETE ON customers "
                "FOR EACH ROW DELETE FROM customer_write_gates WHERE customer_id = OLD.id"
            ))
