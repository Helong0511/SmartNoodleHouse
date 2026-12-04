"""Regression tests for migration 0055 customer write-gate bootstrap."""
from __future__ import annotations

import importlib.util
import os
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "backend" / "alembic" / "versions" / "0055_customer_write_gates.py"
)


def _load():
    spec = importlib.util.spec_from_file_location("migration_0055_customer_write_gates", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(conn, operation: str) -> None:
    migration = _load()
    migration.op = Operations(MigrationContext.configure(conn))
    getattr(migration, operation)()


def _schema(conn) -> None:
    conn.exec_driver_sql("CREATE TABLE customers (id INTEGER PRIMARY KEY, name VARCHAR(80))")


@contextmanager
def _isolated_mysql_engine(url: str):
    """Give each migration test a clean schema, independent of CI migration order."""
    admin_engine = sa.create_engine(url.replace("mysql+aiomysql://", "mysql+pymysql://"))
    database = f"customer_gate_test_{uuid.uuid4().hex}"
    test_engine = None
    try:
        with admin_engine.begin() as conn:
            conn.exec_driver_sql(f"CREATE DATABASE `{database}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        # Keep the URL object intact: str(URL) masks the password as '***'.
        test_url = admin_engine.url.set(database=database)
        test_engine = sa.create_engine(test_url)
        with test_engine.begin() as conn:
            conn.exec_driver_sql(
                "CREATE TABLE customers (id BIGINT NOT NULL PRIMARY KEY, name VARCHAR(80)) ENGINE=InnoDB"
            )
        yield test_engine
    finally:
        if test_engine is not None:
            test_engine.dispose()
        with admin_engine.begin() as conn:
            conn.exec_driver_sql(f"DROP DATABASE IF EXISTS `{database}`")
        admin_engine.dispose()


def test_upgrade_creates_gate_table_and_backfills_existing_customers_idempotently():
    engine = sa.create_engine("sqlite:///:memory:")
    try:
        with engine.begin() as conn:
            _schema(conn)
            conn.exec_driver_sql("INSERT INTO customers(id, name) VALUES (1, 'a'), (2, 'b')")
            _run(conn, "upgrade")
            _run(conn, "upgrade")
            assert conn.exec_driver_sql(
                "SELECT customer_id FROM customer_write_gates ORDER BY customer_id"
            ).scalars().all() == [1, 2]
            assert sa.inspect(conn).get_pk_constraint("customer_write_gates")["constrained_columns"] == ["customer_id"]
    finally:
        engine.dispose()


def test_upgrade_recovers_when_gate_table_was_created_before_interruption():
    engine = sa.create_engine("sqlite:///:memory:")
    try:
        with engine.begin() as conn:
            _schema(conn)
            conn.exec_driver_sql("INSERT INTO customers(id, name) VALUES (7, 'existing')")
            conn.exec_driver_sql(
                "CREATE TABLE customer_write_gates (customer_id INTEGER PRIMARY KEY)"
            )
            conn.exec_driver_sql("INSERT INTO customer_write_gates(customer_id) VALUES (7)")
            _run(conn, "upgrade")
            assert conn.exec_driver_sql(
                "SELECT COUNT(*) FROM customer_write_gates WHERE customer_id=7"
            ).scalar_one() == 1
    finally:
        engine.dispose()


def test_upgrade_requires_customers_table_before_creating_gate_table():
    engine = sa.create_engine("sqlite:///:memory:")
    try:
        with engine.begin() as conn:
            with pytest.raises(RuntimeError, match="customers table is required"):
                _run(conn, "upgrade")
            assert not sa.inspect(conn).has_table("customer_write_gates")
    finally:
        engine.dispose()


def test_downgrade_removes_gate_table_and_is_safe_when_repeated():
    engine = sa.create_engine("sqlite:///:memory:")
    try:
        with engine.begin() as conn:
            _schema(conn)
            _run(conn, "upgrade")
            _run(conn, "downgrade")
            _run(conn, "downgrade")
            assert not sa.inspect(conn).has_table("customer_write_gates")
    finally:
        engine.dispose()


@pytest.mark.mysql
def test_mysql_upgrade_retries_and_installs_exact_customer_triggers():
    url = os.getenv("TEST_DATABASE_URL")
    if not url or not url.startswith("mysql"):
        pytest.skip("TEST_DATABASE_URL must point to the disposable MySQL CI schema")
    with _isolated_mysql_engine(url) as engine:
        with engine.begin() as conn:
            conn.exec_driver_sql("INSERT INTO customers(id, name) VALUES (11, 'existing')")
            _run(conn, "upgrade")
            _run(conn, "upgrade")
            inspector = sa.inspect(conn)
            assert inspector.has_table("customer_write_gates")
            assert conn.exec_driver_sql(
                "SELECT customer_id FROM customer_write_gates"
            ).scalars().all() == [11]
            triggers = {
                row["TRIGGER_NAME"]: row
                for row in conn.execute(sa.text(
                    "SELECT TRIGGER_NAME, EVENT_OBJECT_TABLE, ACTION_TIMING, "
                    "EVENT_MANIPULATION, ACTION_STATEMENT "
                    "FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=DATABASE() "
                    "AND TRIGGER_NAME IN ('trg_customers_create_write_gate', "
                    "'trg_customers_delete_write_gate')"
                )).mappings()
            }
            assert set(triggers) == {
                "trg_customers_create_write_gate",
                "trg_customers_delete_write_gate",
            }
            create = triggers["trg_customers_create_write_gate"]
            assert (create["EVENT_OBJECT_TABLE"], create["ACTION_TIMING"], create["EVENT_MANIPULATION"]) == ("customers", "AFTER", "INSERT")
            assert "INSERT IGNORE INTO customer_write_gates" in create["ACTION_STATEMENT"]
            delete = triggers["trg_customers_delete_write_gate"]
            assert (delete["EVENT_OBJECT_TABLE"], delete["ACTION_TIMING"], delete["EVENT_MANIPULATION"]) == ("customers", "AFTER", "DELETE")
            assert "DELETE FROM customer_write_gates" in delete["ACTION_STATEMENT"]

            # Exercise the triggers, not just their information_schema definitions.
            conn.exec_driver_sql("INSERT INTO customers(id, name) VALUES (12, 'trigger-created')")
            assert conn.exec_driver_sql(
                "SELECT COUNT(*) FROM customer_write_gates WHERE customer_id=12"
            ).scalar_one() == 1
            conn.exec_driver_sql("DELETE FROM customers WHERE id=11")
            assert conn.exec_driver_sql(
                "SELECT COUNT(*) FROM customer_write_gates WHERE customer_id=11"
            ).scalar_one() == 0

            # MySQL DDL is independently committed; verify downgrade removes
            # both triggers and the table, then a fresh upgrade recreates them.
            _run(conn, "downgrade")
            assert not sa.inspect(conn).has_table("customer_write_gates")
            remaining = conn.exec_driver_sql(
                "SELECT COUNT(*) FROM information_schema.TRIGGERS "
                "WHERE TRIGGER_SCHEMA=DATABASE() AND TRIGGER_NAME IN "
                "('trg_customers_create_write_gate', 'trg_customers_delete_write_gate')"
            ).scalar_one()
            assert remaining == 0
            _run(conn, "upgrade")
            assert sa.inspect(conn).has_table("customer_write_gates")
            assert conn.exec_driver_sql(
                "SELECT customer_id FROM customer_write_gates"
            ).scalars().all() == [12]


@pytest.mark.mysql
def test_mysql_upgrade_rejects_conflicting_existing_trigger_definition():
    url = os.getenv("TEST_DATABASE_URL")
    if not url or not url.startswith("mysql"):
        pytest.skip("TEST_DATABASE_URL must point to the disposable MySQL CI schema")
    trigger = "trg_customers_create_write_gate"
    with _isolated_mysql_engine(url) as engine:
        with engine.begin() as conn:
            # Model a partially-applied migration: the gate table exists, but
            # the same-named trigger has a definition that must fail closed.
            conn.exec_driver_sql(
                "CREATE TABLE customer_write_gates (customer_id BIGINT NOT NULL PRIMARY KEY) ENGINE=InnoDB"
            )
            conn.exec_driver_sql(
                f"CREATE TRIGGER {trigger} AFTER INSERT ON customers FOR EACH ROW "
                "INSERT IGNORE INTO customer_write_gates (customer_id) VALUES (NEW.id + 0)"
            )
            with pytest.raises(RuntimeError, match="differs from migration 0055"):
                _run(conn, "upgrade")


def test_upgrade_rejects_incompatible_preexisting_gate_table():
    engine = sa.create_engine("sqlite:///:memory:")
    try:
        with engine.begin() as conn:
            _schema(conn)
            conn.exec_driver_sql(
                "CREATE TABLE customer_write_gates (id INTEGER PRIMARY KEY, customer_id INTEGER)"
            )
            with pytest.raises(RuntimeError, match="sole primary key"):
                _run(conn, "upgrade")
    finally:
        engine.dispose()


@pytest.mark.mysql
def test_mysql_upgrade_rejects_incompatible_gate_key_type():
    url = os.getenv("TEST_DATABASE_URL")
    if not url or not url.startswith("mysql"):
        pytest.skip("TEST_DATABASE_URL must point to the disposable MySQL CI schema")
    with _isolated_mysql_engine(url) as engine:
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "CREATE TABLE customer_write_gates (customer_id VARCHAR(32) NOT NULL PRIMARY KEY) ENGINE=InnoDB"
            )
            with pytest.raises(RuntimeError, match="non-null BIGINT"):
                _run(conn, "upgrade")
