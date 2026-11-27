"""SQLite FTS storage. No alternate-engine fallback. Keep exact search and index semantics. """

_SRC_SQL = """
    SELECT e.id, e.customer_id, c.name, e.subject, e.body, e.outcome, e.related_products
    FROM events e JOIN customers c ON c.id = e.customer_id
"""


def index_events(conn, event_ids, transform) -> int:
    """按 id 增量重建若干条事件的索引（写接口用）。"""
    ids = [i for i in (event_ids or []) if i]
    if not ids:
        return 0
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


def search_rows(conn, expr, limit, manual_author):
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
        ORDER BY e.occurred_at_bj DESC
        LIMIT ?
    """, (expr,"signed_manual_private:"+(manual_author or "<no-author>")+":%",
          limit)).fetchall()
