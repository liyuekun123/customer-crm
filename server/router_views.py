"""只读接口：看板 / 工作台 / 检索 / 资料台账 / 重复合并 / 字段缺口 / 产品库 / 导入审计。"""
import datetime
import os
import re
import subprocess
from typing import Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse

import queries as Q
import commercial_progress_projector as CPP
import search as S
import services as SV
import p1_retry_lifecycle as P1RL
from db import get_conn
from taxonomy import taxonomy

router = APIRouter(prefix="/api", tags=["views"])

# 启动脚本会把实际端口 export 成 CRM_PORT，便于 /api/access 拼出正确地址
_PORT = int(os.environ.get("CRM_PORT", 4180))


def _scan_backup_dir() -> dict:
    import backup as BK
    if BK._active_engine() == "postgresql":
        items = list(reversed(BK.list_pg_joint_backups(BK.PG_BACKUP_DIR)))
        return {"dir": BK.PG_BACKUP_DIR, "engine": "postgresql", "count": len(items), "items": items[:40]}
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "backups")
    if not os.path.isdir(base):
        return {"dir": base, "engine": "sqlite", "count": 0, "items": []}
    items = []
    for f in sorted(os.listdir(base), reverse=True):
        p = os.path.join(base, f)
        if os.path.isfile(p):
            st = os.stat(p)
            items.append({"name": f, "engine": "sqlite", "size_kb": round(st.st_size / 1024, 1),
                          "mtime": datetime.datetime.fromtimestamp(
                              st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")})
    return {"dir": base, "engine": "sqlite", "count": len(items), "items": items[:40]}


@router.get("/taxonomy")
def get_taxonomy():
    return taxonomy()


def collect_routes() -> list:
    """收集本服务**实际注册**的全部接口，返回 [(method, path), ...]。

    为什么要这么绕：FastAPI 0.141 把 `include_router` 的结果包成 `_IncludedRouter`
    这个不透明对象（`app.routes` 里只剩它一个，看不到子路由），
    真正的 APIRoute 挂在它的 `original_router.routes` 上，必须展开一次。
    文档里那张路由表就是拿这个函数的输出去渲染的 —— 保证「写了什么」== 「实际有什么」。
    """
    try:
        import app as app_mod                      # 延迟导入：app.py 会 import 本模块
        top = app_mod.app.routes
    except Exception:                              # 拿不到就返回空表，不让文档接口 500
        return []
    out: list = []

    def walk(rs) -> None:
        for r in rs:
            if type(r).__name__ == "_IncludedRouter":
                walk(getattr(getattr(r, "original_router", None), "routes", None) or [])
                continue
            path = getattr(r, "path", None)
            methods = getattr(r, "methods", None)
            if not path or not methods:
                continue
            for m in methods:
                if m in ("HEAD", "OPTIONS"):       # 自动生成的，不占篇幅
                    continue
                out.append((m, path))

    walk(top)
    return out


@router.get("/guide")
def get_guide(fmt: str = "markdown"):
    """Agent 自助说明书：怎么读、怎么写、有什么禁忌。

    `fmt=markdown`（默认）返回可直接喂给模型的中文说明书；
    `fmt=json` 返回结构化版本，便于 Agent 程序化取路由清单。
    """
    from guide import API_GUIDE, routes_table
    rows = collect_routes()
    if fmt == "json":
        return {"markdown": API_GUIDE + routes_table(rows),
                "service": "customer-crm",
                "base_url": f"http://127.0.0.1:{_PORT}",
                "route_count": len(rows),
                "routes": [{"method": m, "path": p} for m, p in
                           sorted(set(rows), key=lambda x: (x[1], x[0]))]}
    return PlainTextResponse(API_GUIDE + routes_table(rows),
                             media_type="text/markdown; charset=utf-8")


@router.get("/commercial-progress/projector/status")
def commercial_progress_projector_status():
    conn = get_conn()
    try:
        facts = conn.execute(
            "SELECT status,COUNT(*) n FROM commercial_projection_facts GROUP BY status"
        ).fetchall()
        return {
            "ok": True,
            **CPP.status(),
            "facts": {str(r["status"]): int(r["n"] or 0) for r in facts},
            "provider_required": False,
        }
    finally:
        conn.close()


@router.get("/board")
def get_board(excluded: str = "0", limit_per_col: int = 60):
    conn = get_conn()
    try:
        return Q.board(conn, excluded=excluded, limit_per_col=limit_per_col)
    finally:
        conn.close()


@router.get("/workbench")
def get_workbench(
    date: Optional[str] = None, wa_in_hours: int = 1, wa_window: int = 1,
    compact: int = 0, summary: int = 0,
):
    """工作台。

    `compact=1` 保留完整计数，但只返回 Today 首屏实际会展示的少量行，避免手机端
    下载数百 KB 的 followup/waiting/WA 明细。`summary=1` 只返回日期和计数，供顶部
    状态栏使用。两者都是只读投影，不改变工作台业务口径。
    """
    conn = get_conn()
    try:
        out = Q.workbench(conn, today=date,
                          wa_in_hours=bool(wa_in_hours), wa_window=bool(wa_window),
                          compact=bool(compact or summary))
        if summary:
            return {"date": out["date"], "counts": out["counts"]}
        if compact:
            limits = {
                "reply_pending": 30, "overdue": 30, "due_today": 30,
                "soon": 12, "undated": 8, "linkedin": 12, "ready": 12,
                "info": 8, "waiting": 12, "followup": 12, "stale": 12,
            }
            task_keys = {
                "id", "customer_id", "customer_name", "action", "due_date",
                "country", "priority", "virtual", "is_p1_attention",
                "p1_latest_conclusion", "p1_latest_checked_at", "linkedin_url",
                "opportunity_id", "opportunity_context",
            }
            customer_keys = {"id", "name", "country", "priority", "days_since_last", "cadence"}
            def pick(row, keys):
                return {k: row.get(k) for k in keys if k in row}
            for key, cap in limits.items():
                rows = (out.get(key) or [])[:cap]
                keys = customer_keys if key in {"followup", "stale"} else task_keys
                out[key] = [pick(row, keys) for row in rows]
            wa = dict(out.get("wa") or {})
            wa["items"] = [
                pick(row, {"id", "name", "local", "contact"})
                for row in (wa.get("items") or [])[:12]
            ]
            # Today only needs these groups' counts, not their full customer rows.
            wa["no_tz"] = []
            wa["touched_today"] = []
            wa["closed"] = []
            out["wa"] = wa
            out["compact"] = True
            out["display_limits"] = limits
        return out
    finally:
        conn.close()


@router.get("/agent-daily-activity")
def get_agent_daily_activity(date: Optional[str] = None, limit: int = 30):
    """Today 页：只读返回后台真实执行日志与独立的有效业务变更统计。"""
    conn = get_conn()
    try:
        try:
            return Q.agent_daily_activity(conn, date=date, limit=limit)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    finally:
        conn.close()


@router.get("/outreach-plan")
def get_outreach_plan(owner: Optional[str] = None):
    """每日外联计划（只读）：按价值/市场/时效排序与车道分配，不批准、不发送。"""
    import daily_outreach_planner as PLANNER
    conn = get_conn()
    try:
        names = {r[0]: (r[1] or r[0]) for r in conn.execute(
            "SELECT id, COALESCE(display_name, username, id) FROM crm_users"
        ).fetchall()}
        if owner:
            plan = PLANNER.build_plan(conn, owner_user_id=owner)
            plan["owner_name"] = names.get(owner, owner)
            return {
                "ok": True,
                "mode": plan["mode"],
                "configured_mode": plan.get("configured_mode"),
                "activate_on": plan.get("activate_on"),
                "plans": [plan],
            }
        owners = [r[0] for r in conn.execute(
            """SELECT DISTINCT owner_user_id FROM customers
               WHERE excluded=0 AND COALESCE(merged_into,'')=''
                 AND COALESCE(owner_user_id,'')<>'' ORDER BY owner_user_id""").fetchall()]
        plans = []
        for uid in owners:
            p = PLANNER.build_plan(conn, owner_user_id=uid)
            p["owner_name"] = names.get(uid, uid)
            plans.append(p)
        return {
            "ok": True,
            "mode": PLANNER.mode(),
            "configured_mode": PLANNER.configured_mode(),
            "activate_on": (PLANNER.activate_date().isoformat() if PLANNER.configured_mode() == "auto" and PLANNER.activate_date() else None),
            "plans": plans,
        }
    finally:
        conn.close()


@router.get("/outreach-calibration")
def get_outreach_calibration(days: int = 30):
    """每周按市场/员工统计验收指标与付款质量/推进概率校准（只读）。"""
    import outreach_weekly_calibration as CAL
    conn = get_conn()
    try:
        return CAL.compute_report(conn, days=days)
    finally:
        conn.close()


@router.get("/today")
def get_today():
    """兼容旧路径：只返回逾期待办。"""
    conn = get_conn()
    try:
        w = Q.workbench(conn)
        # 旧前端读的是 overdue 列表
        return {"date": w["date"], "overdue": w["overdue"],
                "counts": w["counts"], "due_today": w["due_today"]}
    finally:
        conn.close()


@router.get("/search")
def get_search(q: str = "", limit: int = 60):
    conn = get_conn()
    try:
        items = S.search(conn, q, limit=limit,
                         manual_author="usr_alex") if q.strip() else []
        return {"q": q, "total": len(items), "items": items}
    finally:
        conn.close()


@router.get("/quotes")
def get_quotes(product: str = "", customer: str = "", limit: int = 300):
    conn = get_conn()
    try:
        where, args = ["1=1"], []
        if product:
            where.append("(q.product_code LIKE ? OR q.product_name LIKE ?)")
            args += [f"%{product}%"] * 2
        if customer:
            where.append("q.customer_id=?")
            args.append(customer)
        rows = [dict(r) for r in conn.execute(f"""
            SELECT q.*, c.name customer_name, c.country, e.occurred_at_bj,
                   o.title opportunity_title, o.stage opportunity_stage
            FROM quotes q
            LEFT JOIN customers c ON c.id=q.customer_id
            LEFT JOIN events e ON e.id=q.event_id
            LEFT JOIN sales_opportunities o ON o.id=q.opportunity_id AND o.customer_id=q.customer_id
            WHERE {' AND '.join(where)}
            ORDER BY e.occurred_at_bj DESC, q.id DESC LIMIT ?""", args + [limit])]
        # 顺带给出按牌号聚合的概览，便于比价
        import database_access as DB_ACCESS
        cur_expr = DB_ACCESS.sql_for(
            conn,
            sqlite="GROUP_CONCAT(DISTINCT currency)",
            pg="STRING_AGG(DISTINCT currency, ',')",
        )
        agg = [dict(r) for r in conn.execute(f"""
            SELECT product_code, COUNT(*) n, COUNT(DISTINCT customer_id) n_cust,
                   MIN(price) min_price, MAX(price) max_price,
                   {cur_expr} currencies
            FROM quotes WHERE COALESCE(product_code,'')<>''
            GROUP BY product_code ORDER BY n DESC LIMIT 60""")]
        return {"total": len(rows), "items": rows, "by_product": agg}
    finally:
        conn.close()


@router.get("/dossier")
def get_dossier(product: str = "", file_type: str = "", customer: str = ""):
    conn = get_conn()
    try:
        return Q.dossier(conn, product=product, file_type=file_type, customer_id=customer)
    finally:
        conn.close()


@router.get("/products")
def get_products(q: str = "", category: str = "", limit: int = 600):
    conn = get_conn()
    try:
        where, args = ["1=1"], []
        if q:
            import database_access as DB_ACCESS
            op = DB_ACCESS.sql_for(conn, sqlite="LIKE", pg="ILIKE")
            where.append(f"(code {op} ? OR name {op} ? OR COALESCE(cas,'') {op} ? "
                         f"OR COALESCE(applications,'') {op} ? OR COALESCE(aliases,'') {op} ?)")
            args += [f"%{q}%"] * 5
        if category:
            where.append("category=?")
            args.append(category)
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM products WHERE {' AND '.join(where)} ORDER BY category, code LIMIT ?",
            args + [limit])]
        cats = [dict(r) for r in conn.execute(
            "SELECT COALESCE(category,'未分类') category, COUNT(*) n FROM products "
            "GROUP BY category ORDER BY n DESC")]
        return {"total": len(rows), "items": rows, "categories": cats}
    finally:
        conn.close()


@router.get("/products/check")
def check_products(codes: str = ""):
    """牌号是否在当前澜晶产品库中（UP-08 风控）。codes 逗号分隔。

    命中规则：精确 code → code 模糊 → aliases 精确 → aliases 模糊。
    否则 `UV-531`（BP-12 的别名）、`PS800`（AO-DLTDP 的别名）会被误判为清单外。
    """
    conn = get_conn()
    try:
        want = [c.strip() for c in re.split(r"[,，;；\s]+", codes) if c.strip()]
        known, unknown = [], []
        for w in want:
            u = w.upper()
            row = conn.execute(
                """SELECT code, name, category, cas, aliases FROM products
                   WHERE UPPER(code)=?
                      OR UPPER(COALESCE(aliases,'')) LIKE ?
                      OR UPPER(code) LIKE ?
                      OR UPPER(COALESCE(aliases,'')) LIKE ?
                   ORDER BY (UPPER(code)=?) DESC,
                            (UPPER(COALESCE(aliases,'')) LIKE ?) DESC LIMIT 1""",
                (u, f"%{u}%", f"%{u}%", f"%{u}%", u, f"%{u}%")).fetchone()
            if row:
                d = dict(row)
                d["input"] = w
                known.append(d)
            else:
                unknown.append({"input": w, "hint": "不在澜晶产品清单内，请先核实可供货及产品资料"})
        return {"ok": not unknown, "known": known, "unknown": unknown,
                "total_in_catalog": conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]}
    finally:
        conn.close()


@router.get("/imports")
def get_imports(limit: int = 100):
    conn = get_conn()
    try:
        return {"items": [dict(r) for r in conn.execute(
            "SELECT * FROM imports ORDER BY imported_at DESC LIMIT ?", (limit,))]}
    finally:
        conn.close()


@router.get("/duplicates")
def get_duplicates(min_score: float = 0.72):
    conn = get_conn()
    try:
        items = Q.dup_candidates(conn, min_score=min_score)
        conn.execute("""CREATE TABLE IF NOT EXISTS dup_dismissed (
            a TEXT NOT NULL, b TEXT NOT NULL, dismissed_at TEXT, PRIMARY KEY (a, b))""")
        gone = {(r["a"], r["b"]) for r in conn.execute(
            "SELECT a,b FROM dup_dismissed")} | {(r["b"], r["a"]) for r in conn.execute(
            "SELECT a,b FROM dup_dismissed")}
        items = [it for it in items
                 if (it["a"]["id"], it["b"]["id"]) not in gone]
        return {"total": len(items), "items": items}
    finally:
        conn.close()


@router.get("/digest")
def get_digest(date: Optional[str] = None):
    """UP-18 每日待办汇总：一份可直接读的文字版当天要做什么。"""
    conn = get_conn()
    try:
        w = Q.workbench(conn, today=date)
        c = w["counts"]
        lines = [f"# {w['date']} 客户跟进待办", ""]
        lines.append(f"真实推进：逾期 {c['overdue']} · 今日 {c['due_today']} · 7 天内 {c['soon']}"
                     f" · 未排期 {c['ready']}；非待办：节奏提醒 {c['followup']} · 监控/等待 {c['waiting']} · 停摆 {c['stale']}")
        lines.append("")

        def block(title, rows, fmt):
            lines.append(f"## {title}（{len(rows)}）")
            if not rows:
                lines.append("无")
            for r in rows[:40]:
                lines.append("- " + fmt(r))
            lines.append("")

        block("逾期待办", w["overdue"],
              lambda r: f"**{r['customer_name']}**（{r.get('country') or '—'}）"
                        f"{str(r.get('due_date') or '')[:10]} ｜ {r.get('action') or ''}")
        block("今日到期", w["due_today"],
              lambda r: f"**{r['customer_name']}**（{r.get('country') or '—'}）"
                        f"｜ {r.get('action') or ''}")
        block("节奏提醒（非待办）", w["followup"],
              lambda r: f"**{r['name']}**（{r.get('country') or '—'}）停 "
                        f"{r.get('days_since_last')} 天 ｜ {r['cadence']['stage']}："
                        f"{r['cadence']['action']}")
        block("已停摆 ≥30 天", w["stale"],
              lambda r: f"**{r['name']}**（{r.get('country') or '—'}）停 "
                        f"{r.get('days_since_last')} 天，考虑安静收尾")
        return {"date": w["date"], "counts": c, "markdown": "\n".join(lines),
                "workbench": {k: w[k] for k in ("overdue", "due_today", "followup", "stale")}}
    finally:
        conn.close()


@router.get("/gaps")
def get_gaps(field: str = "", limit: int = 300):
    conn = get_conn()
    try:
        return Q.gaps(conn, field=field, limit=limit)
    finally:
        conn.close()


@router.get("/customers/{cid}/sendplan")
def get_sendplan(cid: str, ref: Optional[str] = None):
    conn = get_conn()
    try:
        r = conn.execute("SELECT country, tz, send_local_time FROM customers WHERE id=?",
                         (cid,)).fetchone()
        if not r:
            raise HTTPException(404, "customer not found")
        import datetime
        refdt = None
        if ref:
            try:
                refdt = datetime.datetime.fromisoformat(ref)
            except ValueError:
                raise HTTPException(400, "ref 需为 ISO 时间")
        p = SV.send_plan(r["country"], r["tz"], ref=refdt)
        p["local_time"] = r["send_local_time"] or "09:00"
        return p
    finally:
        conn.close()


@router.get("/p1-history")
def get_p1_history(q: str = "", phase: str = "", source_kind: str = "", status: str = "", risk_code: str = "", limit: int = 200):
    """Cross-customer, read-only P1 history with lifecycle filters."""
    conn = get_conn()
    try:
        cap = max(1, min(int(limit), 500))
        rows = conn.execute("""SELECT t.id,t.customer_id,t.status,t.action,t.created_at,t.updated_at,t.done_at,
                                      c.name customer_name,c.country
                               FROM tasks t JOIN customers c ON c.id=t.customer_id
                               WHERE t.note LIKE '【系统高风险异常待处理】%'
                               ORDER BY t.created_at DESC,t.id DESC LIMIT ?""", (cap * 3,)).fetchall()
        needle = str(q or "").strip().lower()
        out = []
        for r in rows:
            d = dict(r)
            chain = P1RL.chain(conn, d["id"])
            if phase and chain.get("phase") != phase:
                continue
            if source_kind and chain.get("source_kind") != source_kind:
                continue
            if status and d.get("status") != status:
                continue
            if risk_code and chain.get("risk_code") != risk_code:
                continue
            if needle:
                hay = " ".join(str(x or "") for x in (
                    d.get("customer_name"), d.get("customer_id"), d.get("action"),
                    chain.get("issue_key"), chain.get("phase_label"), chain.get("source_ref_id"),
                    chain.get("risk_code"), chain.get("risk_reason"),
                )).lower()
                if needle not in hay:
                    continue
            d["chain"] = chain
            out.append(d)
            if len(out) >= cap:
                break
        counts = {}
        for x in out:
            ph = (x.get("chain") or {}).get("phase") or "unknown"
            counts[ph] = counts.get(ph, 0) + 1
        return {"ok": True, "items": out, "total": len(out), "phase_counts": counts}
    finally:
        conn.close()


@router.get("/customers/{cid}/p1-history")
def get_customer_p1_history(cid: str, limit: int = 50):
    """Read-only P1 history, including closed tasks and their retry/final-result chains."""
    conn = get_conn()
    try:
        customer = conn.execute("SELECT id FROM customers WHERE id=?", (cid,)).fetchone()
        if not customer:
            raise HTTPException(404, "customer not found")
        rows = conn.execute("""SELECT id,status,action,created_at,updated_at,done_at
                               FROM tasks WHERE customer_id=?
                                 AND note LIKE '【系统高风险异常待处理】%'
                               ORDER BY created_at DESC,id DESC LIMIT ?""",
                            (cid, max(1, min(int(limit), 200)))).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            try:
                d["chain"] = P1RL.chain(conn, d["id"])
            except KeyError:
                d["chain"] = None
            items.append(d)
        return {"ok": True, "customer_id": cid, "items": items, "total": len(items)}
    finally:
        conn.close()


@router.get("/customers/{cid}/changes")
def get_changes(cid: str, limit: int = 200, scope: str = "all"):
    """客户变更历史。

    scope=all（默认）会把这家客户的联系人 / 事件 / 待办 / 报价 / 邮件草稿的变更
    一并按时间倒序合并展示 —— 只查 customers 本表会漏掉最常见的
    「改了收件人邮箱」「改了报价单价」这两类。
    """
    conn = get_conn()
    try:
        if scope == "self":
            items = SV.changes_of(conn, "customers", cid, limit)
        else:
            items = [dict(r) for r in conn.execute(
                """SELECT * FROM change_log
                   WHERE field!='communication_context_note' AND (
                    (entity='customers' AND entity_id=?)
                      OR (entity='contacts' AND entity_id IN
                            (SELECT id FROM contacts WHERE customer_id=?))
                      OR (entity='events'   AND entity_id IN
                            (SELECT id FROM events   WHERE customer_id=?))
                      OR (entity='tasks'    AND entity_id IN
                            (SELECT id FROM tasks    WHERE customer_id=?))
                      OR (entity='quotes'   AND entity_id IN
                            (SELECT id FROM quotes   WHERE customer_id=?))
                      OR (entity='email_outbox' AND entity_id IN
                            (SELECT id FROM email_outbox WHERE customer_id=?)))
                   ORDER BY id DESC LIMIT ?""",
                (cid, cid, cid, cid, cid, cid, limit))]
        return {"items": items, "total": len(items)}
    finally:
        conn.close()


@router.get("/backups")
def get_backups():
    return _scan_backup_dir()


# ---------------------------------------------------------------- 手机访问地址
@router.get("/access")
def get_access():
    """返回本机所有可被手机/其他设备访问的地址。

    手机端默认开启后，用户需要在桌面端把地址抄到手机上（或扫码）。
    让后端算出来，省得去 terminal 敲 ifconfig 猜哪个是 Wi-Fi 网卡。
    """
    import company_runtime_scope as COMPANY_SCOPE
    if COMPANY_SCOPE.active_company() == "LANJING":
        # The application listens on loopback; mobile access is through the
        # authenticated HTTPS gateway, never an advertised LAN backend URL.
        url = str(os.environ.get("CRM_PUBLIC_URL") or "").strip().rstrip("/")
        from urllib.parse import urlparse
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            url = ""
        return {"port": _PORT, "items": [], "urls": [url] if url else [],
                "authentication_required": True, "note": "通过已登录的 HTTPS 网关访问"}
    out = []
    try:
        ifaces = subprocess.run(["ifconfig", "-l"], capture_output=True, text=True,
                               timeout=5).stdout.split()
    except Exception:
        ifaces = []
    for iface in ifaces:
        try:
            ip = subprocess.run(["ipconfig", "getifaddr", iface],
                                capture_output=True, text=True, timeout=5).stdout.strip()
        except Exception:
            continue
        if not ip or ip.startswith(("127.", "169.254.")):
            continue
        kind = "隧道/VPN" if iface.startswith("utun") else "局域网"
        out.append({"iface": iface, "ip": ip, "kind": kind})
    return {
        "hostname": subprocess.run(["hostname"], capture_output=True, text=True
                                   ).stdout.strip(),
        "port": _PORT,
        "items": out,
        "urls": [f"http://{x['ip']}:{_PORT}" for x in out if x["kind"] == "局域网"],
        "note": ("本服务没有登录鉴权，同网络内任何设备都能看到全部客户资料；"
                 "不可信 Wi-Fi 下请用 CRM_HOST=127.0.0.1 只监听本机"),
    }
