#!/usr/bin/env python3
"""Static guard for MySQL 8.4 LTS removed/deprecated syntax.

MySQL 8.0 reached community EOL on 2026-04-30. This checker keeps removed
server options, replication syntax, privileges and reserved-word usage out of
the SQL/ORM/migration sources so that switching the CI image to ``mysql:8.4``
cannot silently break a later module. It is intentionally conservative: only
constructs documented as removed in 8.4 are treated as errors.

Scope: sql/*.sql, backend/**/*.py, tests/**/*.py, and the CI service image tag.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# (pattern, human-readable reason). Patterns are matched per line, case-insensitive.
REMOVED: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"default[_-]authentication[_-]plugin", re.I),
        "8.4 removed default_authentication_plugin; use authentication_policy / explicit IDENTIFIED WITH",
    ),
    (
        re.compile(r"--(?:admin-)?ssl(?:\s|=|$)", re.I),
        "8.4 removed --ssl / --admin-ssl; use --tls-version / --admin-tls-version",
    ),
    (
        re.compile(r"\bCHANGE\s+MASTER\s+TO\b|\bSHOW\s+SLAVE\s+STATUS\b|\bMASTER_(?:HOST|PASSWORD|PORT|USER|LOG_FILE|LOG_POS)\b", re.I),
        "8.4 removed legacy replication terminology; use CHANGE REPLICATION SOURCE TO / SHOW REPLICA STATUS",
    ),
    (
        re.compile(r"\bGRANT\b[^;]*\bSET_USER_ID\b", re.I),
        "8.4 removed the SET_USER_ID privilege; GRANT ALL no longer includes it",
    ),
    (
        re.compile(r"\bmysql_native_password\b", re.I),
        "8.4 disables mysql_native_password by default; migrate accounts to caching_sha2_password",
    ),
    (
        re.compile(r"\bAUTO_INCREMENT\b[^;\n]*\b(?:FLOAT|DOUBLE)\b|\b(?:FLOAT|DOUBLE)\b[^;\n]*\bAUTO_INCREMENT\b", re.I),
        "8.4 removed AUTO_INCREMENT on FLOAT/DOUBLE columns",
    ),
    (
        re.compile(r"^\s*(?:MANUAL|PARALLEL|QUALIFY|TABLESAMPLE)\s+\w+", re.I),
        "MANUAL/PARALLEL/QUALIFY/TABLESAMPLE are new 8.4 reserved words; quote bare identifiers with backticks",
    ),
    (
        re.compile(r"\bAS\s+(?:MANUAL|PARALLEL|QUALIFY|TABLESAMPLE)\b", re.I),
        "MANUAL/PARALLEL/QUALIFY/TABLESAMPLE are new 8.4 reserved words; quote bare aliases with backticks",
    ),
)

# GROUP BY ... ASC|DESC was removed in 8.4; ORDER BY ... DESC is still valid.
GROUP_BY_TAIL = re.compile(
    r"\bGROUP\s+BY\b(?P<expr>.*?)(?=\bORDER\s+BY\b|\bHAVING\b|\bLIMIT\b|;|$)",
    re.I | re.S,
)
SORT_DIRECTION = re.compile(r"\b(?:ASC|DESC)\b", re.I)

SQL_SUFFIXES = {".sql"}
PY_SUFFIXES = {".py"}
# Allows the checker's own regression fixtures to spell out forbidden syntax.
IGNORE_MARKER = "mysql84-compat: ignore"


def sources() -> list[Path]:
    files = [p for p in (ROOT / "sql").glob("*.sql") if p.suffix in SQL_SUFFIXES]
    for base in ("backend", "tests"):
        files.extend(
            p for p in (ROOT / base).rglob("*.py")
            if p.suffix in PY_SUFFIXES and "__pycache__" not in p.parts
        )
    return sorted(set(files))


def strip_python_noise(line: str) -> str:
    """Remove string literals and comments so docs/constants do not trigger SQL patterns."""
    line = re.sub(r"'''.*?'''|\"\"\".*?\"\"\"", "", line)
    line = re.sub(r"#.*$", "", line)
    return line


def main() -> int:
    errors: list[str] = []
    scanned = 0
    for path in sources():
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        scanned += 1
        rel = path.relative_to(ROOT).as_posix()
        for lineno, raw in enumerate(text.splitlines(), 1):
            if IGNORE_MARKER in raw or (path.suffix == ".sql" and raw.lstrip().startswith("--")):
                continue
            line = raw if path.suffix == ".sql" else strip_python_noise(raw)
            for pattern, reason in REMOVED:
                if pattern.search(line):
                    errors.append(f"{rel}:{lineno}: {reason}\n    {raw.strip()[:160]}")
            for match in GROUP_BY_TAIL.finditer(line):
                if SORT_DIRECTION.search(match.group("expr")):
                    errors.append(
                        f"{rel}:{lineno}: 8.4 removed GROUP BY ... ASC/DESC; "
                        f"use ORDER BY for sorting\n    {raw.strip()[:160]}"
                    )

    for workflow in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        text = workflow.read_text(encoding="utf-8")
        for lineno, raw in enumerate(text.splitlines(), 1):
            if re.search(r"^\s*image:\s*mysql:8\.0\b", raw):
                errors.append(
                    f"{workflow.relative_to(ROOT).as_posix()}:{lineno}: "
                    "MySQL 8.0 is EOL (2026-04-30); use mysql:8.4 LTS"
                )

    if errors:
        print(f"MySQL 8.4 compatibility check FAILED ({len(errors)} finding(s)):", file=sys.stderr)
        for error in errors:
            print(f" - {error}", file=sys.stderr)
        return 1
    print(f"MySQL 8.4 compatibility check OK: {scanned} source files scanned")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
