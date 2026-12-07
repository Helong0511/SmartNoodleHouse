#!/usr/bin/env python3
"""Static guard: keep sql/struct.sql (canonical schema) in sync with ORM metadata.

Checks the drift classes found in the 2026-12-07 database audit:
  * table sets, ORM-only columns, generated columns
  * UNIQUE semantics (by column tuple, not index name)
  * foreign keys (table, column, referenced table)
  * strict left-prefix redundant indexes
  * FK columns without an explicit leading index
  * legacy DDL after -- END CANONICAL SCHEMA
  * a single Alembic head
  * the unified time-column standard (docs/统一时间字段规范.md):
    every table carries created_at/updated_at with the exact canonical DDL,
    every ORM model inherits TimestampMixin, and no business code writes UTC
    values into MySQL DATETIME columns

Only the Python standard library is used, so it can run in any CI job.
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STRUCT = ROOT / "sql" / "struct.sql"
MODEL_DIR = ROOT / "backend" / "app" / "models"
APP_DIR = ROOT / "backend" / "app"
MIGRATION_DIR = ROOT / "backend" / "alembic" / "versions"

# Canonical definitions from docs/统一时间字段规范.md. COMMENT text is free-form,
# so the match is deliberately anchored only on the structural prefix.
CREATED_RE = re.compile(
    r"^datetime\(3\)\s+NOT NULL\s+DEFAULT CURRENT_TIMESTAMP\(3\)", re.I)
UPDATED_RE = re.compile(
    r"^datetime\(3\)\s+NOT NULL\s+DEFAULT CURRENT_TIMESTAMP\(3\)\s+"
    r"ON UPDATE CURRENT_TIMESTAMP\(3\)", re.I)
UTC_WRITE = re.compile(r"datetime\.(?:utcnow\(|now\(\s*timezone\.utc\s*\))")
# JWT/signature and the utc_now() helper are the only legitimate UTC producers.
UTC_ALLOWED = {"core/security.py", "core/response.py"}

BLOCK = re.compile(
    r"CREATE TABLE(?: IF NOT EXISTS)?\s+`([^`]+)`\s*\((.*?)\)\s*ENGINE",
    re.I | re.S,
)
COL = re.compile(r"^`([^`]+)`\s+(.+)$")
TYPE_START = re.compile(
    r"^(bigint|int|tinyint|smallint|mediumint|varchar|char|text|longtext|mediumtext|"
    r"decimal|numeric|float|double|date|datetime|timestamp|time|json|blob|varbinary|"
    r"boolean|bool|enum|set|binary)\b", re.I)
IDX = re.compile(
    r"^(UNIQUE\s+|FULLTEXT\s+|SPATIAL\s+)?(?:INDEX|KEY)\s+`([^`]+)`\s*\((.*?)\)",
    re.I | re.S,
)
PK = re.compile(r"^PRIMARY\s+KEY\s*\((.*?)\)", re.I | re.S)
FK = re.compile(
    r"^(?:CONSTRAINT\s+`([^`]+)`\s+)?FOREIGN\s+KEY\s*\(`([^`]+)`\)\s*"
    r"REFERENCES\s+`([^`]+)`\s*\(`([^`]+)`\)",
    re.I | re.S,
)


def parse_struct() -> dict:
    text = STRUCT.read_text(encoding="utf-8")
    start = text.find("-- BEGIN CANONICAL SCHEMA")
    end = text.find("-- END CANONICAL SCHEMA")
    if start < 0 or end <= start:
        raise SystemExit("FATAL: CANONICAL SCHEMA markers missing")
    canonical, tail = text[start:end], text[end:]
    tables = {}
    for m in BLOCK.finditer(canonical):
        t, body = m.group(1), m.group(2)
        cols, indexes, fks, pk, generated = {}, {}, {}, [], set()
        # Column definitions are one line each (generated columns may span lines,
        # but their first line still carries the name and GENERATED keyword).
        for raw in body.splitlines():
            s = raw.strip().rstrip(",").strip()
            if not s or s.startswith("--"):
                continue
            if s.upper().startswith(("PRIMARY", "UNIQUE", "INDEX", "KEY", "CONSTRAINT",
                                     "CHECK", "FULLTEXT", "FOREIGN", "`")):
                # A leading backtick is still a column - handled below.
                if not s.startswith("`"):
                    continue
            cm = COL.match(s)
            if cm and s.startswith("`") and TYPE_START.match(cm.group(2)):
                cols[cm.group(1)] = cm.group(2)
                if re.search(r"GENERATED\s+ALWAYS\s+AS", cm.group(2), re.I):
                    generated.add(cm.group(1))
        # Index / PK / FK definitions are matched over the whole body so that
        # multi-line declarations keep their comma-separated column lists.
        pm = re.search(r"PRIMARY\s+KEY\s*\((.*?)\)", body, re.I | re.S)
        if pm:
            pk = re.findall(r"`([^`]+)`", pm.group(1))
        for im in re.finditer(
            r"(UNIQUE\s+|FULLTEXT\s+|SPATIAL\s+)?(?:INDEX|KEY)\s+`([^`]+)`\s*\((.*?)\)"
            r"\s*(?:USING\s+\w+)?",
            body, re.I | re.S,
        ):
            icols = re.findall(r"`([^`]+)`", im.group(3))
            indexes[im.group(2)] = (
                tuple(icols),
                bool(im.group(1) and im.group(1).strip().upper() == "UNIQUE"),
            )
        for fm in re.finditer(
            r"CONSTRAINT\s+`([^`]+)`\s+FOREIGN\s+KEY\s*\(`([^`]+)`\)\s*"
            r"REFERENCES\s+`([^`]+)`\s*\(`([^`]+)`\)",
            body, re.I | re.S,
        ):
            fks[fm.group(1)] = (fm.group(2), fm.group(3))
        tables[t] = dict(cols=cols, pk=pk, indexes=indexes, fks=fks, generated=generated)
    return dict(tables=tables, tail=tail)


def parse_models() -> tuple[dict, dict]:
    tables: dict = {}
    for path in sorted(MODEL_DIR.glob("*.py")):
        src = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(src)
        except SyntaxError as exc:
            raise SystemExit(f"FATAL: cannot parse {path.name}: {exc}")
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            tname = None
            for stmt in node.body:
                if isinstance(stmt, ast.Assign) and any(
                    isinstance(x, ast.Name) and x.id == "__tablename__" for x in stmt.targets
                ):
                    if isinstance(stmt.value, ast.Constant):
                        tname = str(stmt.value.value)
            if not tname:
                continue
            cols, uniques, fks, indexes, checks = set(), set(), set(), set(), set()
            for stmt in ast.walk(node):
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) \
                        and isinstance(stmt.value, ast.Call) \
                        and getattr(stmt.value.func, "id", "") == "mapped_column":
                    cols.add(stmt.target.id)
                if not isinstance(stmt, ast.Call):
                    continue
                fn = stmt.func.id if isinstance(stmt.func, ast.Name) else getattr(stmt.func, "attr", "")
                if fn in ("UniqueConstraint", "Index"):
                    cc = tuple(a.value for a in stmt.args if isinstance(a, ast.Constant))
                    if cc:
                        if fn == "UniqueConstraint":
                            uniques.add(cc)
                        else:
                            indexes.add(cc)
                if fn == "CheckConstraint":
                    for kw in stmt.keywords:
                        if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                            checks.add(str(kw.value.value))
            for stmt in ast.walk(node):
                if isinstance(stmt, ast.Call) and isinstance(stmt.func, ast.Name) \
                        and stmt.func.id == "mapped_column":
                    for a in stmt.args:
                        if isinstance(a, ast.Call) and isinstance(a.func, ast.Name) \
                                and a.func.id == "ForeignKey" and a.args \
                                and isinstance(a.args[0], ast.Constant):
                            target = str(a.args[0].value).split(".")[0]
                            # column name comes from the enclosing AnnAssign
                            for parent in ast.walk(node):
                                if isinstance(parent, ast.AnnAssign) and parent.value is stmt \
                                        and isinstance(parent.target, ast.Name):
                                    fks.add((parent.target.id, target))
            for stmt in ast.walk(node):
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    for a in (stmt.value.args if isinstance(stmt.value, ast.Call) else []):
                        if isinstance(a, ast.Call) and getattr(a.func, "id", "") == "ForeignKey" \
                                and a.args and isinstance(a.args[0], ast.Constant):
                            fks.add((stmt.target.id, str(a.args[0].value).split(".")[0]))
            bases = {b.id for b in node.bases if isinstance(b, ast.Name)}
            tables[tname] = dict(cols=cols, uniques=uniques, indexes=indexes,
                                 fks=fks, checks=checks,
                                 mixin="TimestampMixin" in bases)
    return tables, {}


def alembic_heads() -> list[str]:
    revs, downs = set(), set()
    for p in MIGRATION_DIR.glob("*.py"):
        src = p.read_text(encoding="utf-8")
        m = re.search(r'^revision\s*=\s*["\']([^"\']+)', src, re.M)
        d = re.search(r'^down_revision\s*=\s*["\']([^"\']+)', src, re.M)
        if m:
            revs.add(m.group(1))
        if d:
            downs.add(d.group(1))
    return sorted(revs - downs)


def main() -> int:
    sql = parse_struct()
    models, _ = parse_models()
    st, errs = sql["tables"], []

    def bad(msg):
        errs.append(msg)

    if set(st) != set(models):
        bad(f"table sets differ: SQL-only={sorted(set(st) - set(models))}, "
            f"ORM-only={sorted(set(models) - set(st))}")

    for t in sorted(set(st) & set(models)):
        s, m = st[t], models[t]
        if not s["pk"]:
            bad(f"{t}: no PRIMARY KEY")
        # 统一时间字段标准：结构真源定义精确一致，ORM 一律走 TimestampMixin。
        for col, pattern in (("created_at", CREATED_RE), ("updated_at", UPDATED_RE)):
            ddl = s["cols"].get(col)
            if ddl is None:
                bad(f"{t}: missing standard time column {col}")
            elif not pattern.match(ddl):
                bad(f"{t}.{col}: non-standard definition: {ddl}")
        if not m.get("mixin"):
            bad(f"{t}: ORM model must inherit TimestampMixin "
                f"(see docs/统一时间字段规范.md)")
        orm_extra = m["cols"] - set(s["cols"]) - {"created_at", "updated_at"}
        # TimestampMixin columns are declared on the mixin, not the class body.
        if orm_extra:
            bad(f"{t}: ORM-only columns {sorted(orm_extra)}")
        sql_unique = {tuple(c) for c, u in s["indexes"].values() if u}
        sql_unique |= {tuple(s["pk"])} if s["pk"] else set()
        for cc in m["uniques"]:
            if cc not in sql_unique and not all(c in s["generated"] for c in cc[:1]):
                bad(f"{t}: ORM UNIQUE {cc} missing in struct.sql")
        sql_fks = {(col, ref) for col, ref in s["fks"].values()}
        for col, ref in m["fks"]:
            if (col, ref) not in sql_fks:
                bad(f"{t}.{col}: FK to {ref} missing in struct.sql")
        all_idx = [c for c, _u in s["indexes"].values()] + ([tuple(s["pk"])] if s["pk"] else [])
        leading = {tuple(c) for c in all_idx if c}
        for c in all_idx:
            if not c:
                continue
            for other in all_idx:
                if other and len(other) > len(c) and tuple(other[:len(c)]) == tuple(c):
                    bad(f"{t}: redundant left-prefix index {c} covered by {other}")
                    break
        for col, _ref in sql_fks:
            if not any(c and c[0] == col for c in all_idx):
                bad(f"{t}.{col}: FK column has no explicit leading index")

    if "CREATE TABLE" in sql["tail"]:
        bad("legacy CREATE TABLE statements remain after -- END CANONICAL SCHEMA")
    # 禁止业务代码把 UTC 时间写进/比对中国本地 naive DATETIME 列。
    for path in sorted(APP_DIR.rglob("*.py")):
        rel = path.relative_to(APP_DIR).as_posix()
        if rel in UTC_ALLOWED:
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if UTC_WRITE.search(line):
                bad(f"{rel}:{lineno}: UTC datetime produced outside the allowed "
                    f"protocol helpers; use naive_local_now()")
    heads = alembic_heads()
    if len(heads) != 1:
        bad(f"Alembic heads should be exactly 1, got {heads}")

    # De-duplicate repeated messages.
    errs = sorted(set(errs))
    if errs:
        print(f"schema sync check FAILED ({len(errs)} issue(s)):")
        for e in errs[:40]:
            print("  -", e)
        return 1
    ok_time = sum(
        1 for v in st.values()
        if CREATED_RE.match(v["cols"].get("created_at", ""))
        and UPDATED_RE.match(v["cols"].get("updated_at", ""))
    )
    print(f"schema sync check OK: {len(st)} tables, "
          f"{sum(len(v['indexes']) for v in st.values())} indexes, "
          f"{sum(len(v['fks']) for v in st.values())} FKs, "
          f"time-standard={ok_time}/{len(st)}, head={heads[0]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
