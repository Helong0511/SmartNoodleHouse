"""Regression tests for the MySQL 8.4 LTS compatibility guard."""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "check_mysql84_compat", ROOT / "scripts" / "check_mysql84_compat.py"
)
assert _spec is not None and _spec.loader is not None
compat = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(compat)


def _flagged(snippet: str) -> bool:
    if any(pattern.search(snippet) for pattern, _ in compat.REMOVED):
        return True
    return any(
        compat.SORT_DIRECTION.search(match.group("expr"))
        for match in compat.GROUP_BY_TAIL.finditer(snippet)
    )


def test_repository_sources_have_no_mysql84_violations():
    assert compat.main() == 0


def test_ci_service_image_is_mysql_84_lts():
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert re.search(r"^\s*image:\s*mysql:8\.4\b", workflow, re.M)
    assert not re.search(r"^\s*image:\s*mysql:8\.0\b", workflow, re.M)


FORBIDDEN = [
    "mysqld --default-authentication-plugin=mysql_native_password",  # mysql84-compat: ignore
    "mysqld --admin-ssl=ON",  # mysql84-compat: ignore
    "CHANGE MASTER TO MASTER_HOST='db'",  # mysql84-compat: ignore
    "GRANT SET_USER_ID ON *.* TO 'u'@'%'",  # mysql84-compat: ignore
    "CREATE TABLE t (id FLOAT AUTO_INCREMENT PRIMARY KEY)",  # mysql84-compat: ignore
    "SELECT a, COUNT(*) FROM t GROUP BY a DESC",  # mysql84-compat: ignore
    "  MANUAL varchar(20) NOT NULL",  # mysql84-compat: ignore
    "SELECT a AS PARALLEL FROM t",  # mysql84-compat: ignore
]


@pytest.mark.parametrize("snippet", FORBIDDEN)
def test_removed_constructs_are_detected(snippet):
    assert _flagged(snippet), f"guard missed removed syntax: {snippet}"


LEGAL = [
    "SELECT status, COUNT(*) AS cnt FROM orders GROUP BY status ORDER BY cnt DESC",
    "`source` varchar(10) DEFAULT 'AUTO' COMMENT 'MANUAL=人工微调'",
    "source = 'MANUAL' if overrides else 'AUTO'",
    "SELECT id FROM orders ORDER BY created_at DESC",
]


@pytest.mark.parametrize("snippet", LEGAL)
def test_valid_sql_is_not_flagged(snippet):
    assert not _flagged(snippet), f"guard produced a false positive: {snippet}"
