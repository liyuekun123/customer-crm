"""Event FTS search storage (SQLite FTS5 + PostgreSQL lexical token parity)."""
import re
import database_access as DB_ACCESS

_SRC_SQL = """
    SELECT e.id, e.customer_id, c.name, e.subject, e.body, e.outcome, e.related_products
    FROM events e JOIN customers c ON c.id = e.customer_id
"""


def index_events(conn, event_ids, transform) -> int:
    """按 id 增量重建若干条事件的索引（写接口用）。"""
    ids = [i for i in (event_ids or []) if i]
    if not ids:
        return 0
    if DB_ACCESS.db_dialect(conn) == "postgresql" and not DB_ACCESS.table_exists(conn, "events_fts"):
        return len(ids)
    q = ",".join("?" * len(ids))
    conn.execute(f"DELETE FROM events_fts WHERE event_id IN ({q})", ids)
    rows = conn.execute(_SRC_SQL + f"WHERE e.id IN ({q})", ids).fetchall()
    conn.executemany(
        """INSERT INTO events_fts (event_id, customer_id, customer_name, subject, body, outcome, products)
           VALUES (?,?,?,?,?,?,?)""",
        [transform(r) for r in rows],
    )
    return len(rows)


def reindex(conn, only_missing: bool, transform) -> int:
    """重建 events_fts。only_missing=True 时只补索引里没有的事件。"""
    if DB_ACCESS.db_dialect(conn) == "postgresql" and not DB_ACCESS.table_exists(conn, "events_fts"):
        return int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
    target = _SRC_SQL
    if only_missing:
        target += "WHERE e.id NOT IN (SELECT event_id FROM events_fts)"
    else:
        conn.execute("DELETE FROM events_fts")
    rows = conn.execute(target).fetchall()
    conn.executemany(
        """INSERT INTO events_fts (event_id, customer_id, customer_name, subject, body, outcome, products)
           VALUES (?,?,?,?,?,?,?)""",
        [transform(r) for r in rows],
    )
    n = conn.execute("SELECT COUNT(*) FROM events_fts").fetchone()[0]
    conn.commit()
    return n


def _pg_snippet(body: str, tokens: list[str]) -> str:
    text = str(body or "")
    if not text or not tokens:
        return ""
    lowered = text.lower()
    pos = -1
    matched_tok = ""
    for tok in tokens:
        idx = lowered.find(tok.lower())
        if idx != -1 and (pos == -1 or idx < pos):
            pos = idx
            matched_tok = tok
    if pos == -1:
        return text[:80] + (" … " if len(text) > 80 else "")
    start = max(0, pos - 24)
    end = min(len(text), pos + len(matched_tok) + 36)
    excerpt = text[start:end]
    for tok in sorted(set(tokens), key=len, reverse=True):
        excerpt = re.sub(re.escape(tok), lambda m: f"「{m.group(0)}」", excerpt, flags=re.IGNORECASE)
    if start > 0:
        excerpt = " … " + excerpt
    if end < len(text):
        excerpt = excerpt + " … "
    return excerpt


def search_rows(conn, expr, limit, manual_author):
    if DB_ACCESS.db_dialect(conn) == "postgresql" and not DB_ACCESS.table_exists(conn, "events_fts"):
        tokens = [t.strip('"') for t in re.findall(r'"([^"]+)"', str(expr or "")) if t.strip('"')]
        if not tokens:
            return []
        hay = (
            "COALESCE(c.name,'') || ' ' || COALESCE(e.subject,'') || ' ' || "
            "COALESCE(e.body,'') || ' ' || COALESCE(e.outcome,'') || ' ' || COALESCE(e.related_products,'')"
        )
        preds = []
        args = []
        for tok in tokens:
            if re.fullmatch(r"[0-9A-Za-z]+", tok):
                preds.append(f"({hay}) ~* %s")
                args.append(f"(^|[^0-9A-Za-z]){re.escape(tok)}($|[^0-9A-Za-z])")
            else:
                preds.append(f"pg_catalog.strpos({hay}, %s) > 0")
                args.append(tok)
        rows = conn.execute(
            f"""SELECT e.id AS event_id, e.customer_id, e.subject, e.body,
                       c.name AS customer_name, c.country, c.priority, c.status,
                       e.channel, e.direction, e.event_type, e.occurred_at_bj
                FROM events e
                JOIN customers c ON c.id = e.customer_id
                WHERE {' AND '.join(preds)}
                  AND (e.source IS NULL OR
                       e.source NOT LIKE 'signed_manual_private:%%' OR
                       e.source LIKE %s)
                ORDER BY e.occurred_at_bj DESC NULLS LAST, e.id ASC
                LIMIT %s""",
            (*args, "signed_manual_private:" + (manual_author or "<no-author>") + ":%", limit),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["snip"] = _pg_snippet(d.get("body") or "", tokens)
            out.append(d)
        return out
    return conn.execute("""
        SELECT f.event_id, f.customer_id, e.subject, e.body,
               c.name customer_name, c.country, c.priority, c.status,
               e.channel, e.direction, e.event_type, e.occurred_at_bj,
               snippet(events_fts, 4, '「', '」', ' … ', 14) AS snip
        FROM events_fts f
        JOIN events e    ON e.id = f.event_id
        JOIN customers c ON c.id = f.customer_id
        WHERE events_fts MATCH ?
          AND (e.source IS NULL OR
               e.source NOT LIKE 'signed_manual_private:%' OR
               e.source LIKE ?)
        ORDER BY e.occurred_at_bj DESC, e.id ASC
        LIMIT ?
    """, (expr,"signed_manual_private:"+(manual_author or "<no-author>")+":%",
          limit)).fetchall()
