"""UP-13 · 事件全文检索（SQLite FTS5）。

中文处理：FTS5 默认 unicode61 分词器会把一整串汉字当成一个 token，
导致「搜 292 找不到 HALS-292 的报价」这类问题。这里在入库与查询两端
都把 CJK 字符逐字用空格切开，于是中文可以做到近似子串匹配。

查询串一律拆成 token 后用 AND 连接并加引号，避免用户输入被当作
FTS5 语法（如 `-` `"` `*`）而报错。
"""
import re
from typing import List, Optional

CJK = re.compile(r"([\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af])")
# 中日韩字符 + 全角标点：用于把 snippet 里被切开的汉字重新粘回去
CJKISH = r"\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uff00-\uffef"
CJK_PAIR = re.compile(rf"(?<=[{CJKISH}])\s+(?=[{CJKISH}])")
TOKEN = re.compile(r"[0-9A-Za-z\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")


def fts_text(s: Optional[str]) -> str:
    """入库前处理：CJK 逐字切开。"""
    if not s:
        return ""
    return CJK.sub(r" \1 ", str(s))


def despace(s: Optional[str]) -> str:
    """展示前处理：收掉逐字切分留下的空格，并合并相邻的高亮标记。

    「碳」「氢」「树」「脂」 → 「碳氢树脂」
    """
    if not s:
        return ""
    return CJK_PAIR.sub("", str(s)).replace("」「", "")


def fts_query(q: Optional[str]) -> Optional[str]:
    """构造 MATCH 表达式。返回 None 表示没有可用 token。

    ⚠️ 必须先过 fts_text 把中文逐字切开，否则「碳氢树脂」会变成单个
    token「"碳氢树脂"」，跟索引里被切开的「碳 氢 树 脂」永远匹配不上。
    """
    if not q:
        return None
    toks: List[str] = TOKEN.findall(fts_text(q))
    if not toks:
        return None
    return " AND ".join('"%s"' % t.replace('"', "") for t in toks)


_SRC_SQL = """
    SELECT e.id, e.customer_id, c.name, e.subject, e.body, e.outcome, e.related_products
    FROM events e JOIN customers c ON c.id = e.customer_id
"""


def _fts_row(r) -> tuple:
    """把一行事件转成 events_fts 的一行（CJK 逐字切开）。

    ⚠️ only_missing 分支曾直接把原文塞进索引，中文没切开 → 新导入的事件
    搜不到。所有写入路径都必须走这里，别再用纯 SQL INSERT ... SELECT。
    """
    return (r[0], r[1], fts_text(r[2]), fts_text(r[3]), fts_text(r[4]),
            fts_text(r[5]), fts_text(r[6]))


def index_events(conn, event_ids) -> int:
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
        [_fts_row(r) for r in rows],
    )
    return len(rows)


def reindex(conn, only_missing: bool = False) -> int:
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
        [_fts_row(r) for r in rows],
    )
    n = conn.execute("SELECT COUNT(*) FROM events_fts").fetchone()[0]
    conn.commit()
    return n


def search(conn, q: str, limit: int = 60, *, manual_author: str | None = None) -> List[dict]:
    """返回命中事件（含客户名与高亮片段）。"""
    expr = fts_query(q)
    if not expr:
        return []
    rows = conn.execute("""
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
    out = []
    for r in rows:
        d = dict(r)
        d["snip"] = despace(d.get("snip"))
        out.append(d)
    return out
