"""Add (status, expires_at) index for coupon expiry sweeps.

Revision ID: 0056_coupon_expiry_index
Revises: 0055_customer_write_gates
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0056_coupon_expiry_index"
down_revision = "0055_customer_write_gates"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table("customer_coupons"):
        return
    names = {idx["name"] for idx in inspector.get_indexes("customer_coupons")}
    if "ix_cc_status_expires" in names:
        return
    op.create_index(
        "ix_cc_status_expires",
        "customer_coupons",
        ["status", "expires_at"],
        unique=False,
    )


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table("customer_coupons"):
        return
    names = {idx["name"] for idx in inspector.get_indexes("customer_coupons")}
    if "ix_cc_status_expires" in names:
        op.drop_index("ix_cc_status_expires", table_name="customer_coupons")
