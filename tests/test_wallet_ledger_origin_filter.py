"""Wallet ledger filtering must retain original-customer history without leaking identity."""

from types import SimpleNamespace

from sqlalchemy.dialects import mysql

from app.api.wallet import _ledger_customer_filter, _wallet_customer_search_item


def test_ledger_customer_filter_matches_current_or_original_customer():
    sql = str(_ledger_customer_filter(17).compile(dialect=mysql.dialect()))
    assert "balance_ledger.customer_id" in sql
    assert "balance_ledger.origin_customer_id" in sql
    assert " OR " in sql


def test_ledger_customer_filter_uses_integer_customer_id():
    sql = str(_ledger_customer_filter("17").compile(dialect=mysql.dialect()))
    assert "customer_id" in sql


def test_merged_source_search_result_contains_no_personal_data_or_balance():
    customer = SimpleNamespace(
        id=17, customer_no="C017", display_name="Sensitive Name",
        nickname="Sensitive Nick", phone="13800000000", avatar_url="private.jpg",
    )
    result = _wallet_customer_search_item(customer, merged_source=True)
    assert result == {
        "id": 17,
        "customer_no": "C017",
        "display_name": "已合并顾客 #17",
        "nickname": None,
        "phone": None,
        "avatar_url": None,
    }
    assert "balance_principal" not in result
    assert "Sensitive" not in str(result)
