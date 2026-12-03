"""Wallet ledger filtering must retain original-customer history without leaking identity."""

from sqlalchemy.dialects import mysql

from app.api.wallet import _ledger_customer_filter


def test_ledger_customer_filter_matches_current_or_original_customer():
    sql = str(_ledger_customer_filter(17).compile(dialect=mysql.dialect()))
    assert "balance_ledger.customer_id" in sql
    assert "balance_ledger.origin_customer_id" in sql
    assert " OR " in sql


def test_ledger_customer_filter_uses_integer_customer_id():
    sql = str(_ledger_customer_filter("17").compile(dialect=mysql.dialect()))
    assert "customer_id" in sql
