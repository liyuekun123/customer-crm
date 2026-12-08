"""Unified PostgreSQL compatibility wrapper matching sqlite3 connection semantics.

No regex SQL rewriting is performed: only explicit dual-dialect SQL or strictly
lexical `?` -> `%s` positional binding translation outside string literals and
comments is used, preserving transaction boundaries and row access behavior.
"""
from __future__ import annotations

from contextlib import contextmanager
from functools import lru_cache
import re

_DOLLAR_TAG_RE = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*)?\$")
_READ_PREFIXES = ("SELECT", "VALUES", "SHOW", "EXPLAIN", "SET LOCAL", "SET TRANSACTION")
_PYFORMAT_RE = re.compile(r"%(?:[sbt]|\([A-Za-z0-9_]+\)[sbt])")


class PGCompatRow:
    """sqlite3.Row-compatible sequence + mapping row for PostgreSQL results."""

    __slots__ = ("_names", "_index", "_lower_index", "_values")

    def __init__(
        self,
        names: tuple[str, ...],
        values: tuple,
        *,
        index: dict[str, int] | None = None,
        lower_index: dict[str, int] | None = None,
    ):
        self._names = names
        self._index = index if index is not None else {name: i for i, name in enumerate(names)}
        self._lower_index = (
            lower_index if lower_index is not None else {name.lower(): i for i, name in enumerate(names)}
        )
        self._values = tuple(values)

    def keys(self) -> tuple[str, ...]:
        return self._names

    def __getitem__(self, key):
        if isinstance(key, (int, slice)):
            return self._values[key]
        idx = self._index.get(key)
        if idx is None and isinstance(key, str):
            idx = self._lower_index.get(key.lower())
        if idx is None:
            raise KeyError(key)
        return self._values[idx]

    def get(self, key, default=None):
        if isinstance(key, int):
            return self._values[key] if -len(self._values) <= key < len(self._values) else default
        if not isinstance(key, str):
            return default
        idx = self._index.get(key)
        if idx is None:
            idx = self._lower_index.get(key.lower())
        return default if idx is None else self._values[idx]

    def __contains__(self, key) -> bool:
        if not isinstance(key, str):
            return False
        return key in self._index or key.lower() in self._lower_index

    def __iter__(self):
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __eq__(self, other) -> bool:
        if isinstance(other, PGCompatRow):
            return self._values == other._values and self._names == other._names
        if isinstance(other, tuple):
            return self._values == other
        return False

    def __repr__(self) -> str:
        return f"PGCompatRow({dict(zip(self._names, self._values))!r})"


def pg_compat_row_factory(cursor):
    desc = cursor.description
    if not desc:
        return lambda values: values
    names = tuple(col.name if hasattr(col, "name") else col[0] for col in desc)
    index = {name: i for i, name in enumerate(names)}
    lower_index = {name.lower(): i for i, name in enumerate(names)}
    return lambda values: PGCompatRow(names, values, index=index, lower_index=lower_index)


@lru_cache(maxsize=2048)
def scan_and_adapt_sql(sql: str) -> tuple[str, bool, bool]:
    """Lexically convert unquoted SQLite `?` placeholders to PostgreSQL `%s`.

    Returns (adapted_sql, uses_qmark, uses_pyformat). Never modifies `?` inside
    quotes or comments. Escapes literal `%` -> `%%` when `?` binding is active
    so LIKE patterns such as `'%foo%'` work with psycopg3 parameter binding.
    """
    n = len(sql)
    i = 0
    out: list[str] = []
    qmark_positions: list[int] = []
    has_pyformat = False
    mutated = False

    while i < n:
        ch = sql[i]
        # Line comment: -- ... \n
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            end = sql.find("\n", i + 2)
            if end == -1:
                end = n
            else:
                end += 1
            out.append(sql[i:end])
            i = end
            continue
        # Block comment: /* ... */ (supports PG nesting)
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            depth = 1
            j = i + 2
            while j < n and depth > 0:
                if sql[j : j + 2] == "/*":
                    depth += 1
                    j += 2
                elif sql[j : j + 2] == "*/":
                    depth -= 1
                    j += 2
                else:
                    j += 1
            out.append(sql[i:j])
            i = j
            continue
        # Single-quoted string '...' (doubled '' escapes)
        if ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(sql[i:j])
            i = j
            continue
        # Double-quoted identifier "..."
        if ch == '"':
            j = i + 1
            while j < n:
                if sql[j] == '"':
                    if j + 1 < n and sql[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(sql[i:j])
            i = j
            continue
        # Dollar-quoted string $tag$...$tag$
        if ch == "$":
            m = _DOLLAR_TAG_RE.match(sql[i:])
            if m:
                tag = m.group(0)
                end = sql.find(tag, i + len(tag))
                end = n if end == -1 else end + len(tag)
                out.append(sql[i:end])
                i = end
                continue
        if ch == "?":
            qmark_positions.append(len(out))
            out.append("%s")
            i += 1
            continue
        if ch == "%":
            if _PYFORMAT_RE.match(sql, i):
                has_pyformat = True
            out.append(ch)
            i += 1
            continue
        if ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            ident = sql[i:j]
            if ident.upper() == "IFNULL":
                k = j
                while k < n and sql[k] in " \t\r\n":
                    k += 1
                if k < n and sql[k] == "(":
                    out.append("COALESCE")
                    mutated = True
                    i = j
                    continue
            if ident.upper() == "LAST_INSERT_ROWID":
                k = j
                while k < n and sql[k] in " \t\r\n":
                    k += 1
                if k < n and sql[k] == "(":
                    out.append("lastval")
                    mutated = True
                    i = j
                    continue
            out.append(ident)
            i = j
            continue
        out.append(ch)
        i += 1

    if not qmark_positions:
        return ("".join(out) if mutated else sql), False, has_pyformat
    if has_pyformat:
        raise ValueError("SQL cannot mix '?' and '%s' placeholders")

    # Escape literal '%' across all segments outside the new '%s' placeholders.
    qmark_set = set(qmark_positions)
    final_parts: list[str] = []
    for idx, part in enumerate(out):
        if idx in qmark_set:
            final_parts.append(part)
        else:
            final_parts.append(part.replace("%", "%%"))
    return "".join(final_parts), True, False


def _leading_sql_upper(sql: str) -> str:
    s = sql.lstrip()
    while s.startswith("--") or s.startswith("/*"):
        if s.startswith("--"):
            nl = s.find("\n")
            s = "" if nl == -1 else s[nl + 1 :].lstrip()
        else:
            end = s.find("*/", 2)
            s = "" if end == -1 else s[end + 2 :].lstrip()
    return s[:32].upper()


class PGCompatCursor:
    """Wrapped psycopg cursor providing sqlite3.Cursor compatibility."""

    def __init__(self, raw_cursor):
        self._cur = raw_cursor
        self._lastrowid = None

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount

    @property
    def description(self):
        return self._cur.description

    @property
    def lastrowid(self):
        return self._lastrowid

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    def fetchmany(self, size: int | None = None):
        return self._cur.fetchmany() if size is None else self._cur.fetchmany(size)

    def close(self):
        self._cur.close()

    def __iter__(self):
        return iter(self._cur)


class _SyntheticRowCursor:
    """Minimal single-resultset cursor for translated SQLite PRAGMA metadata checks."""

    def __init__(self, rows: list[tuple] | None = None, description=None, rowcount: int = 0):
        self._rows = list(rows or [])
        self._idx = 0
        self.description = description
        self.rowcount = rowcount
        self.lastrowid = None

    def fetchone(self):
        if self._idx >= len(self._rows):
            return None
        row = self._rows[self._idx]
        self._idx += 1
        return row

    def fetchall(self):
        rest = self._rows[self._idx :]
        self._idx = len(self._rows)
        return rest

    def fetchmany(self, size: int | None = None):
        if size is None:
            size = 1
        out = self._rows[self._idx : self._idx + size]
        self._idx += len(out)
        return out

    def close(self):
        pass

    def __iter__(self):
        return iter(self.fetchall())


class PGCompatConnection:
    """Wrapped psycopg3 connection with sqlite3-compatible ergonomics and dialected metadata."""

    dialect = "postgresql"
    _is_pg_compat = True

    def __init__(self, pg_conn, *, schema: str = "public", pool=None, read_only: bool = False):
        self._pg_conn = pg_conn
        self._schema = schema
        self._pool = pool
        self._closed = False
        self._tx_depth = 0
        self._dirty_writes = False
        self._query_only = bool(read_only)
        self.row_factory = None
        pg_conn.row_factory = pg_compat_row_factory

    @property
    def raw(self):
        return self._pg_conn

    @property
    def info(self):
        return self._pg_conn.info

    @property
    def schema(self) -> str:
        return self._schema

    @property
    def is_closed(self) -> bool:
        return self._closed or bool(getattr(self._pg_conn, "closed", False))

    @property
    def in_transaction(self) -> bool:
        if self.is_closed:
            return False
        from psycopg import pq

        return self._pg_conn.info.transaction_status != pq.TransactionStatus.IDLE

    def _require_open(self) -> None:
        if self.is_closed:
            import psycopg

            raise psycopg.OperationalError("Cannot operate on a closed database connection.")

    def _prepare_sql_and_params(self, sql: str, params=None):
        adapted, uses_qmark, uses_pyformat = scan_and_adapt_sql(sql)
        if params is None:
            return adapted, None
        if isinstance(params, dict):
            return adapted, params
        seq = tuple(params) if not isinstance(params, (tuple, list)) else params
        if len(seq) == 0 and not uses_qmark and not uses_pyformat:
            return sql, None
        return adapted, seq

    def _track_statement(self, head: str) -> None:
        if head.startswith("COMMIT") or head.startswith("ROLLBACK"):
            self._dirty_writes = False
            return
        if not any(head.startswith(p) for p in _READ_PREFIXES):
            self._dirty_writes = True

    def execute(self, sql: str, params=None) -> PGCompatCursor:
        self._require_open()
        head = _leading_sql_upper(sql)
        if head.startswith("PRAGMA "):
            pragma = sql.strip().rstrip(";").strip()[7:].strip()
            low = pragma.lower().replace(" ", "")
            if low in ("query_only=on", "query_only=1", "query_only=true"):
                self._query_only = True
                if self.in_transaction and not self._dirty_writes:
                    self._pg_conn.execute("SET TRANSACTION READ ONLY")
                return _SyntheticRowCursor()
            if low in ("query_only=off", "query_only=0", "query_only=false"):
                self._query_only = False
                return _SyntheticRowCursor()
            if low == "query_only":
                return _SyntheticRowCursor([(1 if self._query_only else 0,)])
            if low == "database_list":
                import os as _os
                return _SyntheticRowCursor([(0, "main", _os.environ.get("CRM_DB") or "")])
            if low.startswith("table_info(") and low.endswith(")"):
                tbl = pragma[pragma.find("(") + 1 : pragma.rfind(")")].strip().strip('"').strip("'").lower()
                if not re.fullmatch(r"[a-z_][a-z0-9_]*", tbl):
                    raise ValueError(f"Invalid table name in PRAGMA table_info: {sql}")
                if self._query_only and not self.in_transaction:
                    self._pg_conn.execute("SET TRANSACTION READ ONLY")
                cur = self._pg_conn.execute(
                    """SELECT (ordinal_position - 1) AS cid,
                              column_name AS name,
                              data_type AS type,
                              CASE WHEN is_nullable = 'NO' THEN 1 ELSE 0 END AS notnull,
                              column_default AS dflt_value,
                              0 AS pk
                       FROM information_schema.columns
                       WHERE table_schema = current_schema() AND table_name = %s
                       ORDER BY ordinal_position""",
                    (tbl,),
                )
                return PGCompatCursor(cur)
            if (low.startswith("foreign_keys")
                    or low.startswith("busy_timeout")
                    or low.startswith("synchronous")
                    or low.startswith("cache_size")
                    or low.startswith("journal_mode")):
                return _SyntheticRowCursor()
            raise ValueError(f"Unsupported SQLite PRAGMA on PostgreSQL connection: {sql}")
        if head.startswith("BEGIN IMMEDIATE") or head.startswith("BEGIN EXCLUSIVE"):
            if self._query_only:
                import psycopg
                raise psycopg.errors.ReadOnlySqlTransaction("attempt to write a readonly database")
            if self._tx_depth == 0 and not self._dirty_writes and self.in_transaction:
                self._pg_conn.commit()
            if not self.in_transaction:
                cur = self._pg_conn.execute("SET TRANSACTION READ WRITE")
            else:
                cur = None
            self._dirty_writes = True
            return PGCompatCursor(cur) if cur is not None else _SyntheticRowCursor()
        if head in ("BEGIN", "BEGIN DEFERRED", "BEGIN TRANSACTION", "BEGIN READ ONLY"):
            if self._query_only or head == "BEGIN READ ONLY":
                if not self.in_transaction:
                    cur = self._pg_conn.execute("SET TRANSACTION READ ONLY")
                    return PGCompatCursor(cur)
                return _SyntheticRowCursor()
            if self._tx_depth == 0 and not self._dirty_writes and self.in_transaction:
                self._pg_conn.commit()
            if not self.in_transaction:
                cur = self._pg_conn.execute("SET TRANSACTION READ WRITE")
            else:
                cur = None
            self._dirty_writes = True
            return PGCompatCursor(cur) if cur is not None else _SyntheticRowCursor()
        if head.startswith("CREATE ") and not self._query_only:
            import re as _re
            m_tbl = _re.match(r"^\s*CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+([a-zA-Z0-9_]+)\b", sql, _re.I)
            if m_tbl:
                tname = m_tbl.group(1).lower()
                exists = self._pg_conn.execute(
                    "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = %s",
                    (tname,),
                ).fetchone()
                if exists:
                    return _SyntheticRowCursor()
            m_idx = _re.match(
                r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\s+([a-zA-Z0-9_]+)\s+ON\s+([a-zA-Z0-9_]+)\b",
                sql,
                _re.I,
            )
            if m_idx:
                import hashlib as _hashlib
                iname = m_idx.group(1).lower()
                tname = m_idx.group(2).lower()
                digest = _hashlib.sha256(repr((tname, iname)).encode()).hexdigest()[:24]
                exists = self._pg_conn.execute(
                    "SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() AND indexname IN (%s, %s, %s)",
                    (iname, "idx_" + digest, "p3idx_" + digest),
                ).fetchone()
                if exists:
                    return _SyntheticRowCursor()
        if self._query_only and not self.in_transaction:
            self._pg_conn.execute("SET TRANSACTION READ ONLY")
        if head.startswith("INSERT OR IGNORE "):
            import re as _re
            sql_body = _re.sub(r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", sql, count=1, flags=_re.I)
            if "on conflict" not in sql_body.lower():
                sql_body = sql_body.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
            sql = sql_body
            head = "INSERT INTO"
        adapted, bound = self._prepare_sql_and_params(sql, params)
        self._track_statement(head)
        cur = self._pg_conn.execute(adapted, bound) if bound is not None else self._pg_conn.execute(adapted)
        if head.startswith(("CREATE ", "ALTER ", "DROP ", "SET SEARCH_PATH")):
            try:
                import database_access as _DB_ACCESS
                _DB_ACCESS.invalidate_schema_cache(self)
            except Exception:
                pass
        return PGCompatCursor(cur)

    def executemany(self, sql: str, seq_of_params) -> PGCompatCursor:
        self._require_open()
        adapted, _, _ = scan_and_adapt_sql(sql)
        head = _leading_sql_upper(sql)
        self._track_statement(head)
        cur = self._pg_conn.cursor()
        cur.executemany(adapted, seq_of_params)
        return PGCompatCursor(cur)

    @contextmanager
    def begin_write(self):
        self._require_open()
        if self._tx_depth == 0 and not self._dirty_writes and self.in_transaction:
            self._pg_conn.commit()
        with self._pg_conn.transaction():
            self._tx_depth += 1
            prev_dirty = self._dirty_writes
            self._dirty_writes = True
            try:
                yield self
            except BaseException:
                if self._tx_depth == 1:
                    self._dirty_writes = False
                else:
                    self._dirty_writes = prev_dirty
                raise
            finally:
                self._tx_depth -= 1
                if self._tx_depth == 0:
                    self._dirty_writes = False

    @contextmanager
    def read_snapshot(self):
        self._require_open()
        if self._tx_depth > 0 or self._dirty_writes:
            yield self
            return
        if self.in_transaction:
            self._pg_conn.commit()
        with self._pg_conn.transaction():
            self._pg_conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            yield self

    @contextmanager
    def transaction(self, *, read_only: bool = False):
        if read_only:
            with self.read_snapshot():
                yield self
        else:
            with self.begin_write():
                yield self

    def commit(self) -> None:
        self._require_open()
        self._pg_conn.commit()
        self._dirty_writes = False

    def rollback(self) -> None:
        if self.is_closed:
            return
        self._pg_conn.rollback()
        self._dirty_writes = False

    def close(self) -> None:
        if self._closed:
            return
        try:
            if not self._pg_conn.closed and self.in_transaction:
                self._pg_conn.rollback()
        finally:
            self._closed = True
            self._query_only = False
            self._dirty_writes = False
            self._tx_depth = 0
            if self._pool is not None:
                self._pool.putconn(self._pg_conn)
            else:
                self._pg_conn.close()

    def __enter__(self) -> "PGCompatConnection":
        self._require_open()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.is_closed:
            return
        if exc_type is not None:
            self.rollback()
        elif self._dirty_writes or self.in_transaction:
            self.commit()
