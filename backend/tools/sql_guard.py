"""SQL guard: the first of several layers that keep agent SQL safe.

Checks, in order:
1. Parses as exactly one PostgreSQL statement.
2. The statement is a read-only query (SELECT / WITH / UNION ...), with no SELECT INTO,
   no row locks and no data-changing statement anywhere in the tree.
3. Every table is in the catalog allowlist (system catalogs and other schemas are refused).
4. No blocked (PII) columns, and no SELECT * on a table that has blocked columns.
5. Functions: any function sqlglot does not recognise must be on a small allowlist.
   This blocks set_config/current_setting (which could change row-level security),
   pg_sleep, pg_read_file, dblink, lo_* and similar.

The database enforces the same rules again (read-only role, column grants, row-level
security, statement timeout), so a gap here is not by itself a data leak.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

ALLOWED_ANONYMOUS_FUNCTIONS = {
    "age", "date_part", "to_char", "to_number", "initcap", "split_part", "btrim", "ltrim", "rtrim",
    "regexp_replace", "width_bucket", "percent_rank", "cume_dist", "stddev", "stddev_samp",
    "stddev_pop", "variance", "var_samp", "var_pop", "corr", "covar_pop", "covar_samp",
    "regr_slope", "regr_intercept", "bool_and", "bool_or", "every", "mode", "justify_interval",
    "isfinite", "date_bin", "array_agg", "array_length", "unnest", "trunc", "sign", "ceil", "floor",
}

FORBIDDEN_NODE_TYPES = (
    exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop, exp.Alter,
    exp.Command, exp.Copy, exp.Set, exp.Use, exp.Grant, exp.TruncateTable,
    exp.Attach, exp.Detach, exp.Install, exp.Pragma,
)


@dataclass
class GuardResult:
    ok: bool
    error: str | None = None
    tables: list[str] = field(default_factory=list)
    sql: str | None = None  # the statement as parsed (comments and trailing semicolon removed)


class SqlGuard:
    def __init__(self, allowed_tables: set[str], blocked_columns: dict[str, set[str]],
                 default_schema: str = "sales", dialect: str = "postgres"):
        self.allowed_tables = {t.lower() for t in allowed_tables}
        self.blocked_columns = {t.lower(): {c.lower() for c in cols} for t, cols in blocked_columns.items()}
        self.default_schema = default_schema
        self.dialect = dialect

    def check(self, sql: str) -> GuardResult:
        if not sql or not sql.strip():
            return GuardResult(False, "Empty SQL.")
        try:
            statements = [s for s in sqlglot.parse(sql, read=self.dialect) if s is not None]
        except ParseError as e:
            return GuardResult(False, f"SQL does not parse: {str(e).splitlines()[0]}")
        if len(statements) != 1:
            return GuardResult(False, f"Exactly one statement is allowed; found {len(statements)}.")
        tree = statements[0]

        if not isinstance(tree, (exp.Select, exp.SetOperation)):
            return GuardResult(False, f"Only read-only SELECT queries are allowed; got {tree.key.upper()}.")
        for node in tree.walk():
            if isinstance(node, FORBIDDEN_NODE_TYPES):
                return GuardResult(False, f"Statement type {node.key.upper()} is not allowed.")
            if isinstance(node, exp.Select):
                if node.args.get("into"):
                    return GuardResult(False, "SELECT INTO is not allowed.")
                if node.args.get("locks"):
                    return GuardResult(False, "Row locks (FOR UPDATE/SHARE) are not allowed.")

        # Tables, ignoring CTE names defined in the query.
        cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
        tables: list[str] = []
        alias_to_table: dict[str, str] = {}
        for table in tree.find_all(exp.Table):
            name = table.name.lower()
            if not name:
                return GuardResult(False, "Table functions in FROM are not allowed.")
            schema = (table.db or "").lower()
            if table.catalog:
                return GuardResult(False, "Cross-database references are not allowed.")
            if not schema and name in cte_names:
                continue
            full = f"{schema or self.default_schema}.{name}"
            if full not in self.allowed_tables:
                allowed = ", ".join(sorted(self.allowed_tables))
                return GuardResult(False, f"Table {full} is not allowed. Allowed tables: {allowed}.")
            tables.append(full)
            alias_to_table[(table.alias or name).lower()] = full
        tables = sorted(set(tables))

        # Blocked (PII) columns.
        blocked_here = {t: self.blocked_columns[t] for t in tables if t in self.blocked_columns}
        if blocked_here:
            blocked_names = set().union(*blocked_here.values())
            for col in tree.find_all(exp.Column):
                if col.name.lower() in blocked_names:
                    owner = alias_to_table.get(col.table.lower()) if col.table else None
                    if owner is None or owner in blocked_here:
                        return GuardResult(False, f"Column {col.name} is restricted (PII) and cannot be queried.")
            for star in tree.find_all(exp.Star):
                parent_col = star.parent if isinstance(star.parent, exp.Column) else None
                star_table = parent_col.table.lower() if parent_col is not None and parent_col.table else None
                if isinstance(star.parent, exp.Count) or isinstance(star.parent, exp.Func):
                    continue  # COUNT(*)
                if star_table is None or alias_to_table.get(star_table) in blocked_here:
                    return GuardResult(False, "SELECT * is not allowed on tables with restricted columns "
                                              f"({', '.join(blocked_here)}); list the columns you need.")

        # Functions.
        for fn in tree.find_all(exp.Anonymous):
            fname = str(fn.name).lower()
            if fname not in ALLOWED_ANONYMOUS_FUNCTIONS:
                return GuardResult(False, f"Function {fname}() is not allowed.")

        return GuardResult(True, tables=tables, sql=tree.sql(dialect=self.dialect))
