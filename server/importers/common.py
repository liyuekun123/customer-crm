"""导入公共模块：归一化、身份归并、事件幂等、审计。

对齐 docs/客户跟进系统-设计文档-V1.md §8 与 SOP §0。
"""
import hashlib
import json
import re

LEGAL_TOKENS = {
    "co", "ltd", "limited", "llc", "llp", "inc", "incorporated", "gmbh", "gmbhco",
    "sa", "sas", "sarl", "srl", "spa", "sl", "bv", "nv", "oy", "ab", "as", "kft",
    "kk", "pte", "pty", "pvt", "private", "corp", "corporation", "sp", "zoo", "zoo",
    "doo", "ag", "plc", "se", "kg", "sro", "aktiengesellschaft", "spzoo", "s",
    "a", "o", "the", "and",
}

_PHONE_RE = re.compile(r"[^\d]")
_DATE_RE = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})")
_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")

# 公共邮箱域：绝不可作为客户身份归并键（多人/多公司共用）
PUBLIC_MAIL = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "yahoo.in", "yahoo.co.uk",
    "yahoo.com.tw", "hotmail.com", "outlook.com", "live.com", "msn.com", "naver.com",
    "daum.net", "hanmail.net", "nate.com", "qq.com", "163.com", "126.com", "sina.com",
    "sohu.com", "rediffmail.com", "mail.ru", "yandex.com", "yandex.ru", "gmx.de",
    "gmx.com", "web.de", "aol.com", "icloud.com", "me.com", "protonmail.com", "zoho.com",
    "mail.com", "inbox.com", "foxmail.com", "yeah.net", "naver.com", "paran.com",
}
# 占位/无效域：源表中以文本形式出现的空值
PLACEHOLDER_DOMAINS = {"none", "null", "n a", "na", "n", "-", "www", "无", "website",
                       "http", "https", "unknown", "n/a"}

COUNTRY_MAP = {
    "india": "印度", "italy": "意大利", "italia": "意大利", "turkey": "土耳其",
    "türkiye": "土耳其", "turkiye": "土耳其", "thailand": "泰国", "south korea": "韩国",
    "korea": "韩国", "germany": "德国", "poland": "波兰", "spain": "西班牙",
    "france": "法国", "vietnam": "越南", "indonesia": "印度尼西亚", "portugal": "葡萄牙",
    "usa": "美国", "united states": "美国", "canada": "加拿大", "mexico": "墨西哥",
    "guinea": "几内亚", "switzerland": "瑞士", "japan": "日本", "netherlands": "荷兰",
    "romania": "罗马尼亚", "greece": "希腊", "united kingdom": "英国", "uk": "英国",
    "brazil": "巴西", "brasil": "巴西", "venezuela": "委内瑞拉", "palestine": "巴勒斯坦地区",
    "iran": "伊朗", "russia": "俄罗斯", "u.s. united states": "美国",
    "malaysia": "马来西亚", "singapore": "新加坡", "philippines": "菲律宾",
    "pakistan": "巴基斯坦", "bangladesh": "孟加拉", "sri lanka": "斯里兰卡",
    "egypt": "埃及", "south africa": "南非", "morocco": "摩洛哥",
    "nigeria": "尼日利亚", "kenya": "肯尼亚", "tunisia": "突尼斯",
    "uganda": "乌干达",
    "argentina": "阿根廷", "chile": "智利", "colombia": "哥伦比亚", "peru": "秘鲁",
    "ecuador": "厄瓜多尔", "uruguay": "乌拉圭", "paraguay": "巴拉圭",
    "australia": "澳大利亚", "new zealand": "新西兰",
    "united arab emirates": "阿联酋", "uae": "阿联酋",
    "saudi arabia": "沙特阿拉伯", "israel": "以色列",
    "belgium": "比利时", "austria": "奥地利", "sweden": "瑞典",
    "denmark": "丹麦", "finland": "芬兰", "norway": "挪威", "ireland": "爱尔兰",
    "czech republic": "捷克", "czechia": "捷克", "slovakia": "斯洛伐克",
    "slovenia": "斯洛文尼亚", "serbia": "塞尔维亚", "croatia": "克罗地亚",
    "hungary": "匈牙利", "bulgaria": "保加利亚", "ukraine": "乌克兰",
}

# 仅当号码带显式国际前缀（+ 或 "CC-" / "CC " 分隔）时才据此前推国家，避免误判
PHONE_CC = {"91": "印度", "82": "韩国", "86": "中国", "62": "印度尼西亚", "66": "泰国",
            "39": "意大利", "90": "土耳其", "48": "波兰", "49": "德国", "84": "越南",
            "65": "新加坡", "60": "马来西亚", "92": "巴基斯坦", "880": "孟加拉国",
            "81": "日本", "31": "荷兰", "34": "西班牙", "33": "法国", "44": "英国",
            "1": "美国", "52": "墨西哥", "40": "罗马尼亚", "30": "希腊", "351": "葡萄牙",
            "55": "巴西", "58": "委内瑞拉", "41": "瑞士", "971": "阿联酋", "972": "以色列"}


def normalize_country(s) -> str | None:
    if not s:
        return None
    t = str(s).strip()
    return COUNTRY_MAP.get(t.lower(), t) or None


def infer_country_phone(phone) -> str | None:
    """仅在号码带 '+' 或以 'CC- '/'CC ' 形式出现时推断国家，裸号码不推断。"""
    if not phone:
        return None
    s = str(phone).strip()
    has_prefix_sep = s.startswith("+") or bool(re.match(r"^\d{1,3}[\s-]", s))
    if not has_prefix_sep:
        return None
    d = _PHONE_RE.sub("", s)
    for ln in (3, 2, 1):
        if d[:ln] in PHONE_CC:
            return PHONE_CC[d[:ln]]
    return None



def norm_name(s) -> str:
    if not s:
        return ""
    s = str(s).lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", s)
    toks = [t for t in s.split() if t and t not in LEGAL_TOKENS]
    return " ".join(toks)


def norm_email(s) -> str:
    return (str(s).strip().lower() if s else "")


def norm_phone(s) -> str:
    if not s:
        return ""
    digits = _PHONE_RE.sub("", str(s))
    return ("+" + digits) if digits else ""


def looks_like_email(s) -> bool:
    return bool(s) and "@" in str(s)


def looks_like_phone(s) -> bool:
    if not s:
        return False
    d = _PHONE_RE.sub("", str(s))
    return len(d) >= 7


def extract_domain(url) -> str | None:
    if not url:
        return None
    u = str(url).strip().lower().replace(",", ".")
    u = re.sub(r"^https?://", "", u)
    u = u.split("/")[0].split("?")[0]
    u = re.sub(r"^www\.", "", u)
    u = u.strip(". ")
    if not u or u in PLACEHOLDER_DOMAINS or u in PUBLIC_MAIL or "." not in u:
        return None
    return u


def email_domain(email) -> str | None:
    e = norm_email(email)
    if "@" not in e:
        return None
    d = e.split("@")[-1].strip()
    if not d or d in PUBLIC_MAIL or d in PLACEHOLDER_DOMAINS or "." not in d:
        return None
    return d


def domain_company_stem(domain) -> str | None:
    """Return a conservative company-like stem for cross-TLD duplicate checks."""
    d = extract_domain(domain)
    if not d:
        return None
    parts = [p for p in d.split(".") if p]
    if len(parts) < 2:
        return None
    common_second_level = {"co", "com", "net", "org", "ac", "gov"}
    idx = -3 if len(parts) >= 3 and parts[-2] in common_second_level else -2
    stem = re.sub(r"[^a-z0-9]+", "", parts[idx].lower())
    return stem if len(stem) >= 5 else None


def make_source_hash(channel, direction, occurred_at_bj, recipient, subject, body) -> str:
    key = "|".join([
        (channel or "").lower().strip(),
        (direction or "").lower().strip(),
        (occurred_at_bj or "").strip(),
        re.sub(r"\s+", "", (recipient or "").lower()),
        re.sub(r"\s+", " ", (subject or "").strip().lower()),
        re.sub(r"\s+", " ", (body or "")[:200].strip().lower()),
    ])
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def parse_dt(s) -> str | None:
    """从杂乱字符串中提取 YYYY-MM-DD HH:MM。找不到返回 None。"""
    if not s:
        return None
    m = _DATE_RE.search(str(s))
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    t = _TIME_RE.search(str(s)[m.end():])
    hh, mm = (int(t.group(1)), int(t.group(2))) if t else (0, 0)
    if hh > 23 or mm > 59:
        hh, mm = 0, 0
    return f"{y:04d}-{mo:02d}-{d:02d} {hh:02d}:{mm:02d}"


def is_yellow_fill(fill) -> bool:
    """openpyxl 单元格填充是否为纯黄 (FFFFFF00)。"""
    if not fill or not fill.patternType:
        return False
    rgb = getattr(fill.start_color, "rgb", None)
    if isinstance(rgb, str) and rgb.upper() in ("FFFFFF00", "00FFFF00", "FFFF00"):
        return True
    return False


def row_is_yellow(ws, row: int, col_start: int = 1, col_end: int = 10) -> bool:
    """数据区任一格为纯黄即视为整行黄标。"""
    hits = 0
    total = 0
    for c in range(col_start, col_end + 1):
        cell = ws.cell(row, c)
        if cell.value is not None:
            total += 1
            if is_yellow_fill(cell.fill):
                hits += 1
    return total > 0 and hits == total


# ---------- 归并 / 写入 ----------

_GENERIC_DOMAIN_STEMS = {
    "masterbatch", "plastic", "plastics", "polymer", "polymers",
    "chemical", "chemicals", "additive", "additives",
    "color", "colour", "industry", "industries",
    "international", "global", "trading", "company", "group",
    "product", "products", "solution", "solutions",
    "material", "materials",
}


def _cross_tld_stem_can_merge(stem: str, name, norm_value, aliases_value) -> bool:
    """Distinctive stems can corroborate identity alone; generic stems also need exact name/alias."""
    if stem not in _GENERIC_DOMAIN_STEMS:
        return True
    return _identity_name_matches(name, norm_value, aliases_value)


def _identity_name_matches(name, norm_value, aliases_value) -> bool:
    """Require exact normalized identity corroboration for cross-TLD stem matches."""
    nn = norm_name(name)
    if not nn:
        return False
    if norm_value and str(norm_value).strip() == nn:
        return True
    try:
        aliases = json.loads(aliases_value) if aliases_value else []
    except (ValueError, TypeError):
        aliases = []
    for alias in aliases if isinstance(aliases, list) else []:
        if norm_name(alias) == nn:
            return True
    return False


def find_customer(conn, name=None, domain=None, email=None, phone=None) -> str | None:
    if domain:
        r = conn.execute("SELECT id FROM customers WHERE domain=?", (domain,)).fetchone()
        if r:
            return r["id"]
        stem = domain_company_stem(domain)
        if stem:
            rows = conn.execute(
                """SELECT id,norm_name,aliases FROM customers
                   WHERE lower(coalesce(domain,'')) LIKE ?""",
                (f"{stem}.%",),
            ).fetchall()
            for r in rows:
                if _cross_tld_stem_can_merge(stem, name, r["norm_name"], r["aliases"]):
                    return r["id"]
            rows = conn.execute(
                """SELECT c.customer_id,u.norm_name,u.aliases
                   FROM contacts c
                   JOIN customers u ON u.id=c.customer_id
                   WHERE lower(coalesce(c.email,'')) LIKE ?""",
                (f"%@{stem}.%",),
            ).fetchall()
            for r in rows:
                if _cross_tld_stem_can_merge(stem, name, r["norm_name"], r["aliases"]):
                    return r["customer_id"]
    ed = email_domain(email) if email else None
    if ed:
        r = conn.execute("SELECT id FROM customers WHERE domain=?", (ed,)).fetchone()
        if r:
            return r["id"]
        r = conn.execute(
            "SELECT customer_id FROM contacts WHERE email LIKE ? LIMIT 1", (f"%@{ed}",)
        ).fetchone()
        if r:
            return r["customer_id"]
    nn = norm_name(name)
    if nn:
        r = conn.execute("SELECT id FROM customers WHERE norm_name=? LIMIT 1", (nn,)).fetchone()
        if r:
            return r["id"]
        rows = conn.execute(
            "SELECT id,aliases FROM customers WHERE aliases IS NOT NULL AND aliases<>''"
        ).fetchall()
        for r in rows:
            try:
                aliases = json.loads(r["aliases"]) if r["aliases"] else []
            except (ValueError, TypeError):
                aliases = []
            for alias in aliases if isinstance(aliases, list) else []:
                if norm_name(alias) == nn:
                    return r["id"]
    if phone:
        p = norm_phone(phone)
        if p:
            r = conn.execute(
                "SELECT customer_id FROM contacts WHERE phone=? OR whatsapp=? LIMIT 1", (p, p)
            ).fetchone()
            if r:
                return r["customer_id"]
    return None


_FIELDS = ["country", "region", "customer_type", "size_match", "priority", "score",
           "status", "source_primary", "notes", "profile_md"]


def upsert_customer(conn, idgen, *, name, source_file=None, source_ref=None,
                    domain=None, aliases=None, exclude_reason=None, **fields):
    """按归并键查找或新建客户；已存在则合并非空字段并追加来源。返回 (id, action)。"""
    from db import now_str
    domain = extract_domain(domain) if domain else None
    email = fields.pop("email", None)
    phone = fields.pop("phone", None)
    cid = find_customer(conn, name=name, domain=domain, email=email, phone=phone)

    src_entry = {"file": source_file, "ref": source_ref} if source_file else None

    if cid:
        row = conn.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
        sets, vals = [], []
        for f in _FIELDS:
            v = fields.get(f)
            if v not in (None, "") and (row[f] in (None, "")):
                sets.append(f"{f}=?")
                vals.append(v)
        if domain and not row["domain"]:
            sets.append("domain=?")
            vals.append(domain)
        if name and not row["norm_name"]:
            sets.append("norm_name=?")
            vals.append(norm_name(name))
        if src_entry:
            try:
                existing = json.loads(row["sources"]) if row["sources"] else []
            except (ValueError, TypeError):
                existing = []
            if src_entry not in existing:
                existing.append(src_entry)
            sets.append("sources=?")
            vals.append(json.dumps(existing, ensure_ascii=False))
        if aliases:
            try:
                ex = json.loads(row["aliases"]) if row["aliases"] else []
            except (ValueError, TypeError):
                ex = []
            for a in (aliases if isinstance(aliases, list) else [aliases]):
                if a and a not in ex:
                    ex.append(a)
            sets.append("aliases=?")
            vals.append(json.dumps(ex, ensure_ascii=False))
        if exclude_reason and not row["excluded"]:
            sets.append("excluded=1")
            sets.append("exclude_reason=?")
            vals.append(exclude_reason)
        sets.append("updated_at=?")
        vals.append(now_str())
        vals.append(cid)
        conn.execute(f"UPDATE customers SET {', '.join(sets)} WHERE id=?", vals)
        return cid, "merged"

    cid = idgen.next()
    aliases_json = json.dumps(aliases if isinstance(aliases, list) else ([aliases] if aliases else []),
                              ensure_ascii=False)
    conn.execute(
        """INSERT INTO customers
           (id,name,norm_name,domain,aliases,country,region,customer_type,size_match,
            priority,score,status,source_primary,sources,excluded,exclude_reason,
            notes,profile_md,created_at,updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (cid, name, norm_name(name), domain, aliases_json,
         fields.get("country"), fields.get("region"), fields.get("customer_type"),
         fields.get("size_match"), fields.get("priority"), fields.get("score"),
         fields.get("status"), fields.get("source_primary"),
         json.dumps([src_entry], ensure_ascii=False) if src_entry else None,
         1 if exclude_reason else 0, exclude_reason,
         fields.get("notes"), fields.get("profile_md"), now_str(), now_str()),
    )
    return cid, "created"


def add_contact(conn, idgen, customer_id, *, name=None, role=None, role_class=None,
                level=None, email=None, email_type=None, phone=None, whatsapp=None,
                email_status=None, is_primary=0, is_fallback=0, is_do_not_send=0,
                source=None, notes=None):
    email = norm_email(email) or None
    phone = norm_phone(phone) or None
    whatsapp = norm_phone(whatsapp) or None
    if not any([email, phone, whatsapp, name]):
        return None
    row = None
    if email:
        row = conn.execute("SELECT * FROM contacts WHERE customer_id=? AND email=?",
                           (customer_id, email)).fetchone()
    if row is None and whatsapp:
        row = conn.execute("SELECT * FROM contacts WHERE customer_id=? AND whatsapp=?",
                           (customer_id, whatsapp)).fetchone()
    if row is None and name and role:
        row = conn.execute("SELECT * FROM contacts WHERE customer_id=? AND name=? AND role=?",
                           (customer_id, name, role)).fetchone()
    if row:
        sets, vals = [], []
        for f, v in [("role", role), ("role_class", role_class), ("level", level),
                     ("email", email), ("email_type", email_type), ("phone", phone),
                     ("whatsapp", whatsapp), ("email_status", email_status),
                     ("is_do_not_send", is_do_not_send), ("notes", notes)]:
            if v not in (None, "", 0) and row[f] in (None, "", 0):
                sets.append(f"{f}=?")
                vals.append(v)
        if is_primary and not row["is_primary"]:
            sets.append("is_primary=1")
        if is_fallback and not row["is_fallback"]:
            sets.append("is_fallback=1")
        if sets:
            vals.append(row["id"])
            conn.execute(f"UPDATE contacts SET {', '.join(sets)} WHERE id=?", vals)
        return row["id"]

    cid = idgen.next()
    conn.execute(
        """INSERT INTO contacts
           (id,customer_id,name,role,role_class,level,email,email_type,phone,whatsapp,
            email_status,is_primary,is_fallback,is_do_not_send,source,notes)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (cid, customer_id, name, role, role_class, level, email, email_type, phone,
         whatsapp, email_status, is_primary, is_fallback, is_do_not_send, source, notes),
    )
    return cid


def add_event(conn, idgen, customer_id, *, channel, direction, event_type=None,
              occurred_at_bj=None, occurred_at_local=None, tz=None, subject=None,
              body=None, summary=None, attachments=None, related_products=None,
              outcome=None, source=None, contact_id=None, message_id=None):
    from db import now_str
    recipient = None
    if contact_id:
        row = conn.execute("SELECT email,whatsapp,phone FROM contacts WHERE id=?",
                           (contact_id,)).fetchone()
        if row:
            recipient = row["email"] or row["whatsapp"] or row["phone"]
    h = make_source_hash(channel, direction, occurred_at_bj, recipient, subject, body)
    cid = idgen.next()
    cur = conn.execute(
        """INSERT OR IGNORE INTO events
           (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,
            occurred_at_local,tz,subject,body,summary,attachments,related_products,
            outcome,message_id,source,source_hash,created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (cid, customer_id, contact_id, channel, direction, event_type, occurred_at_bj,
         occurred_at_local, tz, subject, body, summary,
         json.dumps(attachments, ensure_ascii=False) if attachments else None,
         json.dumps(related_products, ensure_ascii=False) if related_products else None,
         outcome, message_id, source, h, now_str()),
    )
    if cur.rowcount == 0:
        return None  # 幂等：已存在
    return cid


def add_task(
    conn, idgen, customer_id, *, action, due_date=None, event_id=None,
    opportunity_id=None,
):
    from db import now_str
    if not action:
        return None
    if opportunity_id:
        row = conn.execute(
            """SELECT id FROM tasks
               WHERE customer_id=? AND action=? AND IFNULL(due_date,'')=IFNULL(?,'')
                 AND opportunity_id=?""",
            (customer_id, action, due_date, opportunity_id),
        ).fetchone()
    else:
        row = conn.execute(
            """SELECT id FROM tasks
               WHERE customer_id=? AND action=? AND IFNULL(due_date,'')=IFNULL(?,'')
                 AND opportunity_id IS NULL""",
            (customer_id, action, due_date),
        ).fetchone()
    if row:
        return row["id"]
    tid = idgen.next()
    conn.execute(
        """INSERT INTO tasks
           (id,customer_id,event_id,opportunity_id,action,due_date,status,created_at)
           VALUES (?,?,?,?,?,?,'open',?)""",
        (tid, customer_id, event_id, opportunity_id, action, due_date, now_str()),
    )
    return tid


def add_structured_task(
    conn,
    idgen,
    customer_id,
    *,
    action,
    task_type,
    due_date=None,
    event_id=None,
    kind="action",
    opportunity_id=None,
    priority=None,
    note=None,
    is_send=0,
    trigger_type=None,
    trigger_at=None,
    attempt_index=0,
    max_attempts=None,
    requires_approval=True,
    auto_policy=None,
    policy=None,
    source_task_id=None,
    source_event_id=None,
    worker_state="pending",
    next_worker_at=None,
    return_created=False,
    event_scoped=False,
):
    """Create one P2 Task Rule task without inferring machine logic from note.

    Existing exact legacy Tasks are returned as-is rather than silently
    migrated. This keeps P2.4 forward-only; P2.5 owns legacy migration.
    """
    from db import now_str
    import task_rule_policy as TRP

    if not action:
        return None
    if event_scoped and event_id:
        # Inbound review work belongs to one immutable reply event. Never
        # reuse a done task solely because its display action and due minute
        # happen to match a genuinely new reply.
        row = conn.execute(
            """SELECT id FROM tasks
               WHERE customer_id=? AND (event_id=? OR source_event_id=?)
                 AND status='open' AND kind=? AND task_type=?
                 AND COALESCE(opportunity_id,'')=COALESCE(?,'')
               ORDER BY created_at DESC,id DESC LIMIT 1""",
            (customer_id,event_id,event_id,kind,task_type,opportunity_id),
        ).fetchone()
    elif opportunity_id:
        row = conn.execute(
            """SELECT id FROM tasks
               WHERE customer_id=? AND action=? AND IFNULL(due_date,'')=IFNULL(?,'')
                 AND opportunity_id=? AND task_type=?""",
            (customer_id, action, due_date, opportunity_id, task_type),
        ).fetchone()
    else:
        row = conn.execute(
            """SELECT id FROM tasks
               WHERE customer_id=? AND action=? AND IFNULL(due_date,'')=IFNULL(?,'')
                 AND opportunity_id IS NULL""",
            (customer_id, action, due_date),
        ).fetchone()
    if row:
        return (row["id"], False) if return_created else row["id"]

    rule = TRP.normalize_task_rule(
        task_type=task_type,
        policy=policy,
        trigger_type=trigger_type,
        trigger_at=trigger_at,
        attempt_index=attempt_index,
        max_attempts=max_attempts,
        requires_approval=requires_approval,
        auto_policy=auto_policy,
        source_task_id=source_task_id,
        source_event_id=source_event_id or event_id,
        worker_state=worker_state,
        next_worker_at=next_worker_at,
    )
    tid = idgen.next()
    created = now_str()
    conn.execute(
        """INSERT INTO tasks(
             id,customer_id,event_id,opportunity_id,action,due_date,kind,priority,note,status,
             created_at,updated_at,is_send,task_type,rule_version,trigger_type,
             trigger_at,attempt_index,max_attempts,requires_approval,auto_policy,
             policy_json,source_task_id,source_event_id,worker_state,next_worker_at
           ) VALUES(
             ?,?,?,?,?,?,?,?,?,'open',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
           )""",
        (
            tid, customer_id, event_id, opportunity_id, action, due_date, kind, priority, note,
            created, created, 1 if is_send else 0,
            rule["task_type"], rule["rule_version"], rule["trigger_type"],
            rule["trigger_at"], rule["attempt_index"], rule["max_attempts"],
            rule["requires_approval"], rule["auto_policy"], rule["policy_json"],
            rule["source_task_id"], rule["source_event_id"], rule["worker_state"],
            rule["next_worker_at"],
        ),
    )
    return (tid, True) if return_created else tid


def record_import(conn, idgen, *, source_file, sha, read, created, merged, skipped, notes=None):
    from db import now_str
    conn.execute(
        """INSERT INTO imports (id,source_file,source_sha256,imported_at,rows_read,
           rows_created,rows_merged,rows_skipped,notes) VALUES (?,?,?,?,?,?,?,?,?)""",
        (idgen.next(), source_file, sha, now_str(), read, created, merged, skipped, notes),
    )


def file_sha256(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def infer_channel(text) -> str:
    t = (text or "").lower()
    if "whatsapp" in t or "wa" == t.strip():
        return "whatsapp"
    if "linkedin" in t:
        return "linkedin"
    if "电话" in t or "phone" in t or "switchboard" in t or "call" in t:
        return "phone"
    if "邮件" in t or "email" in t or "mail" in t:
        return "email"
    return "other"


def role_class_of(role) -> str | None:
    r = (role or "").lower()
    if any(k in r for k in ["purchas", "procure", "sourcing", "scm", "supply", "采购", "供应链", "acquisti", "satinalma", "tedarik"]):
        return "采购"
    if any(k in r for k in ["r&d", "research", "technolog", "technical", "研发", "技术", "development", "formulation"]):
        return "R&D"
    if any(k in r for k in ["ceo", "owner", "founder", "chair", "president", "managing director", "director general", "总经理", "老板"]):
        return "老板"
    if any(k in r for k in ["sales", "commercial", "export", "marketing", "销售", "市场"]):
        return "销售"
    if role:
        return "其他"
    return None
