"""Deterministic commercial fact -> CRM projection. No Provider/network calls."""
from __future__ import annotations
import json
import re
from typing import Any

from db import IdGen, get_conn, now_str
import opportunity_service as OPS
import opportunity_signal_service as OSS
import services as SV

VERSION = "commercial-progress-projector-v1"
QUOTE_PARSER_VERSION = "known-product-form-v4"
_LAST = {"version": VERSION, "last_run_at": None, "last_result": None}
STAGE_RANK = {
    "new": 0, "researching": 1, "ready_to_contact": 2, "contacted": 3,
    "engaged": 4, "qualified": 5, "quote_sample": 6, "trial": 7,
    "negotiating": 8, "nurture": 2,
}
PRICE_RE = re.compile(
    r"^\s*(?:[-*•·]\s*)?"
    r"(?P<product>[A-Za-z0-9][A-Za-z0-9 _./+®\-()（）]{0,70}?)\s*[:：]\s*"
    r"(?P<currency>USD|US\$|\$)\s*(?P<price>\d+(?:\.\d+)?)\s*/\s*"
    r"(?P<unit>kg|kgs|mt|mts|ton|tons|tonne|tonnes|pc|pcs)\b"
    r"(?P<tail>[^\r\n]*)$", re.I)
# CRM editor quotes can use rows like
# "AO-1010 powder | CIF Genova, Italy: USD 3.27/kg".  These are genuine
# commercial offers, but the legacy product:price parser ignores them.
TABLE_PRICE_RE = re.compile(
    r"^\s*(?P<product>[A-Za-z0-9][A-Za-z0-9 _./+®\-()（）]{0,70}?)\s*\|\s*"
    r"(?P<mode>FOB|CIF|EXW)\b\s*(?P<dest>[^:|\r\n]*?)\s*[:：|]\s*"
    r"(?P<currency>USD|US\$|\$)\s*(?P<price>\d+(?:\.\d+)?)\s*/\s*"
    r"(?P<unit>kg|kgs|mt|mts|ton|tons|tonne|tonnes|pc|pcs)\b\s*$", re.I)
# Product codes and exact known aliases must match our product master. Recognize
# packaging / physical forms as a trailing descriptor, not a product-code suffix.
# Do not strip arbitrary words (that could misidentify unrelated materials).
PRODUCT_FORM_SUFFIX_RE = re.compile(
    r"\s+(?:powder|granule|granules|granular|pellet|pellets|liquid|flakes|prills)\s*$",
    re.I,
)
# A quote may include numeric quantity/container descriptors alongside a
# real grade (e.g. "HALS-770 powder - 1 FCL").  A stripped product still
# has to resolve against the verified supplier catalog.
PRODUCT_QUOTE_QTY_SUFFIX_RE = re.compile(
    r"\s*(?:[-–—]\s*|\s+)(?P<qty>\d+(?:\.\d+)?\s*"
    r"(?:FCL|MT|MTS|KG|KGS|TON|TONS|TONNE|TONNES|"
    r"CONTAINER|CONTAINERS|PALLET|PALLETS|BAG|BAGS))\s*$",
    re.I,
)
GLOBAL_TERM_RE = re.compile(
    r"(?im)^\s*(?:Incoterm|Trade\s*term|Price\s*term)\s*[:：]\s*"
    r"(?P<mode>FOB|CIF|EXW)\b\s*(?P<dest>[^\r\n]*)$")
QUOTED_MARKERS = [
    re.compile(r"(?im)^\s*-{2,}\s*Original Message\s*-{2,}\s*$"),
    re.compile(r"(?im)^\s*Original Message\s*$"),
    re.compile(r"(?im)^\s*On .+ wrote:\s*$"),
    re.compile(r"(?im)^\s*Begin forwarded message:\s*$"),
    re.compile(r"(?im)^\s*From:\s*.+\n\s*(?:Sent|Date):\s*"),
    re.compile(r"(?im)^\s*发件人[:：].*\n\s*(?:发送时间|日期)[:：]"),
]


def status() -> dict[str, Any]:
    return dict(_LAST)


def _j(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def authored_body(value: Any) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    cut = len(text)
    for pattern in QUOTED_MARKERS:
        match = pattern.search(text)
        if match:
            cut = min(cut, match.start())
    return text[:cut].strip()


def _norm(value: Any) -> str:
    return re.sub(
        r"\s+", " ",
        str(value or "").strip().upper()
        .replace("–", "-").replace("—", "-").replace("−", "-").replace("®", ""),
    )


def _aliases(conn) -> dict[str, str]:
    out: dict[str, str] = {}
    for row in conn.execute("SELECT code,name,aliases FROM products"):
        code = str(row["code"] or "").strip()
        values = [code, row["name"]]
        if row["aliases"]:
            values += re.split(r"\s*[,;|]\s*", str(row["aliases"]))
        for value in values:
            key = _norm(value)
            if key:
                out.setdefault(key, code)
    return out


def canonical_product(conn, raw: Any, amap: dict[str, str] | None = None) -> str | None:
    amap = amap or _aliases(conn)
    raw = str(raw or "").strip()
    bare_parenthesis = re.sub(r"\s*[（(][^）)]*[）)]\s*$", "", raw).strip()
    tries = [raw, bare_parenthesis]
    for value in (raw, bare_parenthesis):
        without_form = PRODUCT_FORM_SUFFIX_RE.sub("", value).strip()
        if without_form != value:
            tries.append(without_form)
    return next((amap[_norm(x)] for x in tries if _norm(x) in amap), None)


def _quote_product_details(conn, raw: Any, amap: dict[str, str]) -> tuple[str | None, str, str | None]:
    source = str(raw or "").strip()
    code = canonical_product(conn, source, amap)
    if code:
        return code, source, None
    suffix = PRODUCT_QUOTE_QTY_SUFFIX_RE.search(source)
    if suffix:
        product = source[:suffix.start()].strip()
        code = canonical_product(conn, product, amap)
        if code:
            return code, product, " ".join(suffix.group("qty").upper().split())
    return None, source, None


def _dest(value: Any) -> str | None:
    text = str(value or "").strip(" \t:-–—;,.")
    if not text:
        return None
    text = re.split(r"\s*[;,(]\s*", text, maxsplit=1)[0].strip()
    return " ".join(text.split()[:5]) or None


def _global_term(body: str) -> tuple[str | None, str | None]:
    match = GLOBAL_TERM_RE.search(body)
    if match:
        return match.group("mode").upper(), _dest(match.group("dest"))
    match = re.search(
        r"(?i)\b(CIF|FOB|EXW)\s+([A-Za-z][A-Za-z .'-]{1,40})\s+(?:offer|quotation)\b",
        body,
    )
    return (match.group(1).upper(), _dest(match.group(2))) if match else (None, None)


def parse_explicit_quotes(conn, body: Any) -> list[dict[str, Any]]:
    body = authored_body(body)
    if not body:
        return []
    amap = _aliases(conn)
    global_mode, global_dest = _global_term(body)
    out, seen = [], set()
    for line in body.splitlines():
        match = PRICE_RE.match(line)
        table_match = None if match else TABLE_PRICE_RE.match(line)
        match = match or table_match
        if not match:
            continue
        code, product, qty = _quote_product_details(conn, match.group("product"), amap)
        if not code:
            continue
        price = float(match.group("price"))
        if price <= 0:
            continue
        unit_raw = match.group("unit").lower()
        unit = (
            "kg" if unit_raw in {"kg", "kgs"}
            else "mt" if unit_raw in {"mt", "mts", "ton", "tons", "tonne", "tonnes"}
            else "pc"
        )
        if table_match:
            mode = match.group("mode").upper()
            destination = _dest(match.group("dest"))
        else:
            inline = re.search(r"(?i)\b(FOB|CIF|EXW)\b\s*([^\r\n]*)", match.group("tail") or "")
            mode = inline.group(1).upper() if inline else global_mode
            destination = _dest(inline.group(2)) if inline else global_dest
        key = (code, price, unit, mode or "", destination or "", qty or "")
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "product_code": code,
            "source_product": product, "qty": qty,
            "price": price, "currency": "USD", "unit": unit,
            "incoterm": mode, "destination": destination,
            "source_line": line.strip(),
        })
    return out


def _fact(conn, source_kind: str, source_id: str, fact_key: str) -> dict | None:
    row = conn.execute(
        """SELECT * FROM commercial_projection_facts
           WHERE source_kind=? AND source_id=? AND fact_key=?""",
        (source_kind, source_id, fact_key),
    ).fetchone()
    return dict(row) if row else None


def _record(
    conn, source_kind: str, source_id: str, fact_key: str, customer_id: str | None,
    payload: Any, target_kind: str | None = None, target_id: str | None = None,
    state: str = "projected",
) -> str:
    now = now_str()
    old = _fact(conn, source_kind, source_id, fact_key)
    if old:
        conn.execute(
            """UPDATE commercial_projection_facts
               SET customer_id=?,payload_json=?,target_kind=?,target_id=?,status=?,updated_at=?
               WHERE id=?""",
            (customer_id, _j(payload), target_kind, target_id, state, now, old["id"]),
        )
        return old["id"]
    fid = IdGen(conn, "commercial_projection_facts", "CPF").next()
    conn.execute(
        """INSERT INTO commercial_projection_facts(
             id,source_kind,source_id,fact_key,customer_id,payload_json,
             target_kind,target_id,status,created_at,updated_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (fid, source_kind, source_id, fact_key, customer_id, _j(payload),
         target_kind, target_id, state, now, now),
    )
    return fid


def _customer(conn, cid: str) -> dict | None:
    row = conn.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
    return dict(row) if row else None


def _active(conn, cid: str) -> list[dict[str, Any]]:
    rows = []
    for row in conn.execute(
        """SELECT * FROM sales_opportunities
           WHERE customer_id=? AND stage NOT IN ('won','lost')
           ORDER BY COALESCE(updated_at,created_at) DESC,id DESC""", (cid,)):
        item = dict(row)
        try:
            item["product_codes"] = json.loads(item.get("product_codes_json") or "[]")
        except Exception:
            item["product_codes"] = []
        rows.append(item)
    return rows

def _bound_opportunity(conn, event_id: str, cid: str) -> str | None:
    checks = [
        ("""SELECT t.opportunity_id FROM email_outbox e JOIN tasks t ON t.id=e.task_id
            WHERE e.crm_event_id=? AND e.customer_id=? AND COALESCE(t.opportunity_id,'')<>''
            ORDER BY e.updated_at DESC LIMIT 1""", (event_id, cid)),
        ("""SELECT opportunity_id FROM tasks
            WHERE sent_event_id=? AND customer_id=? AND COALESCE(opportunity_id,'')<>''
            ORDER BY updated_at DESC LIMIT 1""", (event_id, cid)),
        ("""SELECT t.opportunity_id FROM whatsapp_outbox w JOIN tasks t ON t.id=w.task_id
            WHERE w.sent_event_id=? AND w.customer_id=? AND COALESCE(t.opportunity_id,'')<>''
            ORDER BY w.updated_at DESC LIMIT 1""", (event_id, cid)),
    ]
    for sql, args in checks:
        row = conn.execute(sql, args).fetchone()
        if row:
            return str(row["opportunity_id"] or "").strip()
    return None


def _ensure_quote_opportunity(conn, cid: str, products: list[str], event_id: str, actor: str):
    customer = _customer(conn, cid)
    if not customer:
        return None
    opportunity = None
    bound = _bound_opportunity(conn, event_id, cid)
    bound_existing = False
    if bound:
        try:
            opportunity = OPS.get_opportunity(conn, bound)
        except Exception:
            opportunity = None
        if opportunity and opportunity.get("is_closed"):
            opportunity = None
        elif opportunity:
            bound_existing = True

    if not opportunity:
        active = _active(conn, cid)
        if active:
            pset = set(products)
            active.sort(
                key=lambda x: (
                    len(pset.intersection(set(x.get("product_codes") or []))),
                    str(x.get("updated_at") or x.get("created_at") or ""),
                ),
                reverse=True,
            )
            opportunity = OPS.get_opportunity(conn, active[0]["id"])

    if not opportunity:
        if (
            int(customer.get("excluded") or 0)
            or customer.get("merged_into")
            or customer.get("status") == "不再开发"
        ):
            return None
        return OPS.create_opportunity(
            conn, cid,
            title=" / ".join(products[:3]) + " - 已发送报价",
            stage="quote_sample",
            priority="high" if customer.get("priority") == "A" else "normal",
            product_codes=products,
            demand_summary=f"确定性商业事实：真实外发报价事件 {event_id}。",
            commercial_context=f"{VERSION}; source_event={event_id}",
            actor=actor,
        )

    patch = {}
    old_products = list(opportunity.get("product_codes") or [])
    merged = old_products + [x for x in products if x not in old_products]
    if merged != old_products:
        patch["product_codes"] = merged
    stage = str(opportunity.get("stage") or "")
    if (
        not bound_existing
        and stage not in OPS.CLOSED_STAGES
        and STAGE_RANK.get(stage, -1) < STAGE_RANK["quote_sample"]
    ):
        patch["stage"] = "quote_sample"
    if patch:
        opportunity = OPS.update_opportunity(
            conn, opportunity["id"], patch, actor=actor,
            reason=f"{VERSION}：真实外发报价事实推进商业阶段 / event {event_id}",
        )
    return opportunity


def project_event(conn, event_id: str, *, actor: str = "commercial_projector") -> dict[str, Any]:
    row = conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
    if not row:
        return {"ok": False, "event_id": event_id, "reason": "event_not_found"}
    event = dict(row)
    cid = str(event.get("customer_id") or "")
    if str(event.get("direction") or "").lower() not in {"out", "outbound"}:
        return {"ok": True, "event_id": event_id, "reason": "not_outbound", "quotes_created": 0}

    parsed = parse_explicit_quotes(conn, event.get("body"))
    if not parsed:
        _record(
            conn, "event_scan", event_id, VERSION, cid,
            {"reason": "no_explicit_quote", "parser_version": QUOTE_PARSER_VERSION}, state="no_evidence",
        )
        return {"ok": True, "event_id": event_id, "reason": "no_explicit_quote", "quotes_created": 0}

    products = list(dict.fromkeys(x["product_code"] for x in parsed))
    opportunity = _ensure_quote_opportunity(conn, cid, products, event_id, actor)
    created, reused = [], []

    for quote in parsed:
        old = conn.execute(
            """SELECT * FROM quotes
               WHERE customer_id=? AND event_id=? AND product_code=?
                 AND ABS(COALESCE(price,0)-?)<0.000001
                 AND COALESCE(unit,'')=?
                 AND COALESCE(incoterm,'')=?
                 AND COALESCE(destination,'')=?
                 AND COALESCE(qty,'')=?
               ORDER BY id LIMIT 1""",
            (cid, event_id, quote["product_code"], quote["price"],
             quote["unit"], quote.get("incoterm") or "",
             quote.get("destination") or "", quote.get("qty") or ""),
        ).fetchone()
        historical_unbound = False
        if not old and event.get("occurred_at_bj"):
            old = conn.execute(
                """SELECT * FROM quotes
                   WHERE customer_id=? AND COALESCE(event_id,'')=''
                     AND product_code=? AND ABS(COALESCE(price,0)-?)<0.000001
                     AND substr(COALESCE(created_at,''),1,10)=substr(?,1,10)
                   ORDER BY id LIMIT 1""",
                (cid, quote["product_code"], quote["price"], event["occurred_at_bj"]),
            ).fetchone()
            historical_unbound = bool(old)
        if old:
            qid = old["id"]
            reused.append(qid)
            if historical_unbound:
                conn.execute("UPDATE quotes SET event_id=? WHERE id=?", (event_id, qid))
                SV.log_change(
                    conn, "quotes", qid, "event_id", None, event_id,
                    reason=f"{VERSION}：同日历史报价与真实外发事件自动绑定",
                    actor=actor,
                )
            if opportunity and not old["opportunity_id"]:
                conn.execute(
                    "UPDATE quotes SET opportunity_id=? WHERE id=?",
                    (opportunity["id"], qid),
                )
        else:
            qid = IdGen(conn, "quotes", "QUO").next()
            conn.execute(
                """INSERT INTO quotes(
                     id,customer_id,event_id,opportunity_id,product_code,product_name,
                     price,currency,unit,incoterm,destination,qty,note,created_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    qid, cid, event_id, (opportunity or {}).get("id"),
                    quote["product_code"], quote["source_product"], quote["price"],
                    "USD", quote["unit"], quote.get("incoterm"), quote.get("destination"),
                    quote.get("qty"),
                    f"{VERSION} 自动投影；原始行：{quote['source_line']}",
                    event.get("occurred_at_bj") or event.get("created_at") or now_str(),
                ),
            )
            SV.log_change(
                conn, "quotes", qid, "created", None, quote["product_code"],
                reason=f"{VERSION}：从真实外发事件 {event_id} 自动登记明确报价",
                actor=actor,
            )
            created.append(qid)
        _record(
            conn, "event_quote", event_id,
            "quote:" + _j({k: quote.get(k) for k in (
                "product_code", "price", "unit", "incoterm", "destination", "qty"
            )}),
            cid, quote, "quote", qid,
        )

    _record(
        conn, "event_scan", event_id, VERSION, cid,
        {"quote_ids": created + reused, "opportunity_id": (opportunity or {}).get("id")},
        "sales_opportunity" if opportunity else None,
        (opportunity or {}).get("id"),
    )
    return {
        "ok": True, "event_id": event_id, "customer_id": cid,
        "opportunity_id": (opportunity or {}).get("id"),
        "quotes_created": len(created), "quotes_reused": len(reused),
        "created": created, "reused": reused,
    }


def project_customer(conn, customer_id: str, *, actor: str = "commercial_projector") -> dict[str, Any]:
    customer = _customer(conn, customer_id)
    if not customer:
        return {"ok": False, "customer_id": customer_id, "reason": "customer_not_found"}
    if customer.get("status") != "样品/报价中":
        return {"ok": True, "customer_id": customer_id, "created": False, "reason": "status_not_sample_quote"}

    active = _active(conn, customer_id)
    if active:
        _record(
            conn, "customer_status", customer_id, "样品/报价中", customer_id,
            {"status": "样品/报价中"}, "sales_opportunity", active[0]["id"], "reused",
        )
        return {
            "ok": True, "customer_id": customer_id, "created": False,
            "opportunity_id": active[0]["id"], "reason": "active_opportunity_exists",
        }

    products = [
        r["product_code"]
        for r in conn.execute(
            """SELECT DISTINCT q.product_code FROM quotes q
               JOIN products p ON p.code=q.product_code
               WHERE q.customer_id=?
               ORDER BY q.created_at DESC LIMIT 20""", (customer_id,))
    ]
    opportunity = OPS.create_opportunity(
        conn, customer_id,
        title=(" / ".join(products[:3]) + " - 历史报价/样品阶段" if products else "历史报价/样品阶段"),
        stage="quote_sample",
        priority="high" if customer.get("priority") == "A" else "normal",
        product_codes=products,
        demand_summary="确定性兜底：客户主状态为“样品/报价中”；不据此伪造报价或物流事实。",
        commercial_context=f"{VERSION}; customer_status=样品/报价中",
        actor=actor,
    )
    _record(
        conn, "customer_status", customer_id, "样品/报价中", customer_id,
        {"status": "样品/报价中"}, "sales_opportunity", opportunity["id"],
    )
    return {
        "ok": True, "customer_id": customer_id, "created": True,
        "opportunity_id": opportunity["id"],
    }

def _task_kv(note: Any) -> dict[str, str]:
    out = {}
    for line in str(note or "").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            out[key.strip()] = value.strip()
    return out


def _sent_binding(conn, task: dict) -> dict | None:
    if task.get("sent_event_id"):
        event = conn.execute(
            "SELECT channel,occurred_at_bj FROM events WHERE id=? AND direction='out'",
            (task["sent_event_id"],),
        ).fetchone()
        if event:
            return {
                "event_id": task["sent_event_id"], "channel": event["channel"],
                "sent_at": event["occurred_at_bj"], "source_ref_id": task["id"],
            }

    email = conn.execute(
        """SELECT id,crm_event_id,sent_at FROM email_outbox
           WHERE task_id=? AND status IN ('sent','sent_archive_failed')
             AND COALESCE(crm_event_id,'')<>''
           ORDER BY sent_at DESC,updated_at DESC LIMIT 1""",
        (task["id"],),
    ).fetchone()
    if email:
        return {
            "event_id": email["crm_event_id"], "channel": "email",
            "sent_at": email["sent_at"], "source_ref_id": email["id"],
        }

    wa = conn.execute(
        """SELECT id,sent_event_id,executed_at,send_at_beijing FROM whatsapp_outbox
           WHERE task_id=? AND status='sent' AND COALESCE(sent_event_id,'')<>''
           ORDER BY COALESCE(executed_at,send_at_beijing) DESC,updated_at DESC LIMIT 1""",
        (task["id"],),
    ).fetchone()
    if wa:
        return {
            "event_id": wa["sent_event_id"], "channel": "whatsapp",
            "sent_at": wa["executed_at"] or wa["send_at_beijing"],
            "source_ref_id": wa["id"],
        }
    return None


def project_task(conn, task_id: str, *, actor: str = "commercial_projector") -> dict[str, Any]:
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        return {"ok": False, "task_id": task_id, "reason": "task_not_found"}

    task = dict(row)
    kv = _task_kv(task.get("note"))
    work = {
        x.strip().lower()
        for x in str(kv.get("commercial_work") or "").split(",")
        if x.strip()
    }
    if "sample" not in work:
        return {
            "ok": True, "task_id": task_id, "applied": False,
            "reason": "no_structured_sample_work",
        }
    if not task.get("opportunity_id"):
        return {
            "ok": True, "task_id": task_id, "applied": False,
            "reason": "sample_task_missing_opportunity",
        }

    amap = _aliases(conn)
    products = []
    for raw in str(kv.get("commercial_products") or kv.get("products") or "").split(","):
        code = canonical_product(conn, raw.strip(), amap)
        if code and code not in products:
            products.append(code)
    if not products:
        return {
            "ok": True, "task_id": task_id, "applied": False,
            "reason": "sample_task_missing_valid_products",
        }

    sent = _sent_binding(conn, task)
    if not sent:
        _record(
            conn, "task_sample", task_id, "sample_sent_signal",
            task["customer_id"], {"products": products, "reason": "no_real_sent_evidence"},
            "sales_opportunity", task["opportunity_id"], "waiting_evidence",
        )
        return {
            "ok": True, "task_id": task_id, "applied": False,
            "reason": "no_real_sent_evidence", "products": products,
        }

    signal = OSS.on_outbound_sent(
        conn,
        task_id=task_id,
        customer_id=task["customer_id"],
        event_id=sent["event_id"],
        sent_at=sent["sent_at"],
        channel=sent["channel"],
        source_ref_id=sent["source_ref_id"],
        actor=actor,
    )
    samples = [
        dict(x) for x in conn.execute(
            """SELECT id,product_code,status,tracking_no,shipped_at
               FROM opportunity_samples WHERE source_task_id=? ORDER BY id""",
            (task_id,),
        )
    ]
    _record(
        conn, "task_sample", task_id, "sample_sent_signal",
        task["customer_id"],
        {"products": products, "signal": signal, "samples": samples},
        "sales_opportunity", task["opportunity_id"],
    )
    return {
        "ok": True, "task_id": task_id,
        "applied": bool(signal.get("applied")),
        "reused": bool(signal.get("reused")),
        "sample_rows": samples, "signal": signal,
    }


def run_once(conn=None, *, limit: int = 500, actor: str = "commercial_projector") -> dict[str, Any]:
    own = conn is None
    conn = conn or get_conn()
    cap = max(1, min(int(limit or 500), 5000))
    result = {
        "ok": True, "version": VERSION,
        "events_checked": 0, "quote_rows_created": 0, "quote_rows_reused": 0,
        "customers_checked": 0, "status_opportunities_created": 0,
        "tasks_checked": 0, "sample_tasks_applied": 0, "errors": [],
    }
    try:
        for row in conn.execute(
            """SELECT id FROM customers
               WHERE status='样品/报价中' AND excluded=0 AND COALESCE(merged_into,'')=''
               ORDER BY updated_at DESC LIMIT ?""", (cap,)):
            result["customers_checked"] += 1
            try:
                out = project_customer(conn, row["id"], actor=actor)
                result["status_opportunities_created"] += int(bool(out.get("created")))
            except Exception as exc:
                result["errors"].append({
                    "source": "customer", "id": row["id"], "error": str(exc)
                })

        # Recheck old no-evidence scans only if they resemble a unit quote.
        # This recovers v2 table offers and v3 quantity-qualified offers
        # without continuously scanning ordinary correspondence.
        import database_access as DB_ACCESS
        recheck_pred = DB_ACCESS.sql_for(
            conn,
            sqlite="""f.status='no_evidence'
                        AND COALESCE(json_extract(f.payload_json,'$.parser_version'),'')<>?
                        AND instr(COALESCE(e.body,''),'/')>0
                        AND (instr(upper(COALESCE(e.body,'')),'USD')>0
                             OR instr(COALESCE(e.body,''),char(36))>0)""",
            pg="""f.status='no_evidence'
                        AND COALESCE(CASE WHEN pg_input_is_valid(f.payload_json,'jsonb') THEN f.payload_json::jsonb->>'parser_version' ELSE NULL END,'')<>?
                        AND strpos(COALESCE(e.body,''),'/')>0
                        AND (strpos(upper(COALESCE(e.body,'')),'USD')>0
                             OR strpos(COALESCE(e.body,''),chr(36))>0)""",
        )
        events = conn.execute(
            f"""SELECT e.id FROM events e
               LEFT JOIN commercial_projection_facts f
                 ON f.source_kind='event_scan' AND f.source_id=e.id AND f.fact_key=?
               WHERE e.direction='out' AND (
                   f.id IS NULL OR ({recheck_pred})
               )
               ORDER BY COALESCE(e.occurred_at_bj,e.created_at),e.id LIMIT ?""",
            (VERSION, QUOTE_PARSER_VERSION, cap),
        ).fetchall()
        for row in events:
            result["events_checked"] += 1
            try:
                out = project_event(conn, row["id"], actor=actor)
                result["quote_rows_created"] += int(out.get("quotes_created") or 0)
                result["quote_rows_reused"] += int(out.get("quotes_reused") or 0)
            except Exception as exc:
                result["errors"].append({
                    "source": "event", "id": row["id"], "error": str(exc)
                })

        tasks = conn.execute(
            """SELECT t.id FROM tasks t
               LEFT JOIN commercial_projection_facts f
                 ON f.source_kind='task_sample' AND f.source_id=t.id
                AND f.fact_key='sample_sent_signal'
               WHERE t.opportunity_id IS NOT NULL
                 AND t.note LIKE '%commercial_work=%'
                 AND (f.id IS NULL OR f.status='waiting_evidence')
               ORDER BY t.updated_at DESC LIMIT ?""", (cap,)
        ).fetchall()
        for row in tasks:
            result["tasks_checked"] += 1
            try:
                out = project_task(conn, row["id"], actor=actor)
                result["sample_tasks_applied"] += int(bool(
                    out.get("applied") or out.get("reused")
                ))
            except Exception as exc:
                result["errors"].append({
                    "source": "task", "id": row["id"], "error": str(exc)
                })

        result["ok"] = not result["errors"]
        if own:
            conn.commit()
    except Exception:
        if own:
            conn.rollback()
        raise
    finally:
        if own:
            conn.close()

    _LAST["last_run_at"] = now_str()
    _LAST["last_result"] = result
    return result
