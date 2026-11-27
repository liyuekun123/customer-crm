"""Source-grounded requirement ledger and final reply coverage validator.

AI understands context and proposes prose; this layer checks WHAT the customer
asked and prevents deterministic quote enrichment from deleting requirements.
No price, REACH registration, supplier qualification or freight is inferred.
"""
from __future__ import annotations
import re
from typing import Any
import json

VERSION = "commercial-requirement-coverage-v1"
_CODE_RE = re.compile(r"(?<![A-Z0-9])(?:AO[-\s]*)?(168|1010|1076|225|1330|1035|626|783)(?![A-Z0-9])", re.I)
_INCOTERM_RE = re.compile(r"\b(FOB|CIF|CFR|EXW|DAP|DDP)\b", re.I)
_QUOTE_RE = re.compile(r"\b(?:best\s+offer|quote|quotation|price|pricing|offer)\b|报价|询价",re.I)
_REACH_RE = re.compile(r"\bREACH\b", re.I)
_FORM_RE = re.compile(r"\b(powder|powdered|granules?|granular|pellets?)\b",re.I)
_QTY_RE = re.compile(r"\b\d+(?:[.,]\d+)?\s*(?:kg|kgs|mt|mts|tons?|tonnes?|containers?)\b",re.I)
_DEST_RE = re.compile(r"\bCIF\s+(?:to\s+)?(?P<city>Genov[ao]|Genoa|[A-Z][a-z]{2,25})(?:,?\s+(?P<country>Italy|Italia|Germany|Spain|India|Brazil|Vietnam))?\b",re.I)


def latest_authored(text: Any) -> str:
    value=str(text or "")
    value=re.split(r"(?im)^\s*(?:On .{8,110}wrote:|Il giorno .{10,110}ha\s+scritto:|"
                   r"-{5,}\s*Original Message\s*-{5,})",value,maxsplit=1)[0]
    return value[:12000].strip()


def _code(value: str) -> str:
    return "AO-" + str(value)


def request(inbound_body: str, requested_products: list[str] | None = None) -> dict:
    text=latest_authored(inbound_body)
    modes=list(dict.fromkeys(t.upper() for t in _INCOTERM_RE.findall(text)))
    products=list(dict.fromkeys(
        str(p).strip().upper() for p in (requested_products or []) if str(p).strip()
    ))
    # Limit a quote scope to actual customer requests; background supplier
    # portfolio mentions (e.g. AO-225) must not expand the quote.
    matched=re.search(
        r"(?is)\b(?:best\s+offer|quote(?:d|\s+for)?|quotation|price(?:s)?\s+for)\b(?P<detail>[^?\n]{0,260})",text)
    scope=matched.group("detail") if matched else text
    quoted=[_code(n) for n in dict.fromkeys(_CODE_RE.findall(scope))]
    if quoted:
        products=quoted if not products else [p for p in products if p in quoted]
    if not products:
        products=quoted
    powder=bool(re.search(r"\bpowder\b|\bpowdered\b",scope,re.I))
    granules=set()
    for rx in (
        r"(?:AO[-\s]*)?(168|1010|1076|225)\s*(?:[,;\s]+also)?\s*(?:in\s+)?(?:granules?|granular|pellets?)",
        r"(?:AO[-\s]*)?(168|1010|1076|225)\s*[,;]?\s*also\s+(?:in\s+)?granules?",
    ):
        granules.update(_code(x) for x in re.findall(rx,text,re.I))
    if re.search(r"\b(?:granules?|granular)\b",scope,re.I) and not granules and len(products)==1:
        granules.add(products[0])
    variants=[]
    for p in products:
        if powder:
            variants.append({"product":p,"form":"powder"})
        elif p not in granules:
            variants.append({"product":p,"form":"unspecified"})
        if p in granules:
            variants.append({"product":p,"form":"granules"})
    dest=_DEST_RE.search(text)
    destination=(dest.group("city")+(", "+dest.group("country") if dest.group("country") else "")) if dest else None
    if destination and destination.lower().startswith("genov"):
        destination="Genova, Italy" if "ital" in destination.lower() else "Genova"
    incumbent=bool(re.search(r"\b(?:already\s+(?:have|work\s+with)|existing|current|consolidated)\b.{0,95}\bsupplier\b",text,re.I|re.S))
    alternative=bool(re.search(r"\b(?:alternative|better\s+(?:offer|price)|competitive|another\s+supplier)\b",text,re.I))
    required_reach=bool(_REACH_RE.search(text))
    # These are buyer-requested *facts*, not a mandatory sales wording style.
    # Preserve them alongside quote rows so neither AI nor a later renderer
    # can silently discard a direct company-identity/document question.
    identity_question=bool(re.search(
        r"\b(?:are|if|whether|do|is)\b[^?\n]{0,110}"
        r"\b(?:manufactur\w*|manufacting|trading|trader|factory|producer)\b"
        r"|\b(?:manufactur\w*|manufacting|trading|trader|factory)\b[^?\n]{0,55}\?",
        text,re.I))
    requested_documents=[
        kind for kind,pattern in (
            ("TDS",r"\b(?:TDS|technical\s+data\s+sheet\w*|product\s+data\s+sheet\w*)\b"),
            ("SDS",r"\b(?:MSDS|SDS|safety\s+data\s+sheet\w*)\b"),
            ("COA",r"\b(?:COA|certificate\s+of\s+analysis)\b"),
        ) if re.search(pattern,text,re.I)
    ]
    return {"version":VERSION,"quote":bool(_QUOTE_RE.search(text)),"products":products,
        "variants":variants,"incoterms":modes,"destination":destination,
        "reach_required":required_reach,
        "or_required":required_reach and bool(re.search(r"\bOR\b|only\s+representative|name\s+of\s+OR",text,re.I)),
        "registration_required":required_reach and bool(re.search(r"registration|registered\s+molecule",text,re.I)),
        "incumbent":incumbent,"alternative":alternative,
        "identity_question":identity_question,
        "requested_documents":requested_documents,
        "quantity_supplied":bool(_QTY_RE.search(scope)),
        "source_quote_excerpt":scope[:240]}


def cover_errors(requirements: dict, draft_authored: str) -> list[str]:
    text=latest_authored(draft_authored)
    errors=[]
    for entry in requirements.get("variants",[]):
        p,form=entry["product"],entry["form"]
        rx=re.escape(p).replace(r"\-",r"[-\s]*")
        formrx=(r"\bpowder\b" if form=="powder" else r"\bgranules?\b|\bgranular\b" if form=="granules" else r"")
        if not re.search(rx + r"[^\r\n]{0,70}" + formrx,text,re.I) if formrx else not re.search(rx,text,re.I):
            errors.append(f"缺少客户要求的产品形态：{p} {form}")
    for mode in requirements.get("incoterms",[]):
        if not re.search(r"\b"+re.escape(mode)+r"\b",text,re.I):
            errors.append("遗漏客户要求的贸易条款："+mode)
    if "CIF" in requirements.get("incoterms",[]) and requirements.get("destination"):
        if not re.search(r"\b(?:Genova|Genoa)\b",text,re.I) and "genov" in requirements["destination"].lower():
            errors.append("遗漏 CIF 目的港："+requirements["destination"])
    if requirements.get("reach_required") and not re.search(r"\bREACH\b",text,re.I):
        errors.append("遗漏客户 REACH 准入要求")
    # OR and registration details may be provided later. Do not force internal
    # compliance-check steps or upstream identity into customer-facing copy.
    if requirements.get("incumbent") and requirements.get("alternative"):
        if not re.search(r"\b(?:existing|current|established|incumbent)\b.{0,110}\bsupplier\b",text,re.I|re.S):
            errors.append("遗漏客户现有供应商与替代方案意愿")
    if requirements.get("identity_question"):
        explicit_answer=bool(re.search(
            r"\b(?:we|our\s+company|lanjing)\b.{0,95}"
            r"(?:\b(?:trading\s+company|trader|source\s+from\s+manufactur\w*|"
            r"(?:sourc\w*|work\w*|partner\w*|collaborat\w*).{0,55}"
            r"(?:manufactur\w*|producer\w*)|"
            r"do\s+not\s+manufactur\w*|"
            r"don't\s+manufactur\w*|not\s+a\s+manufactur\w*|"
            r"not\s+own\s+(?:a\s+)?(?:factory|plant))\b)",
            text,re.I|re.S))
        if not explicit_answer:
            errors.append("客户直接询问是否制造商/贸易商，正文尚未明确回答真实企业身份")
    for doc in requirements.get("requested_documents") or []:
        pattern={
            "TDS":r"\b(?:TDS|technical\s+data\s+sheet\w*|product\s+data\s+sheet\w*)\b",
            "SDS":r"\b(?:MSDS|SDS|safety\s+data\s+sheet\w*)\b",
            "COA":r"\b(?:COA|certificate\s+of\s+analysis)\b",
        }[doc]
        if not re.search(pattern,text,re.I):
            errors.append(f"遗漏客户要求的 {doc} 资料请求")
    return errors


def unresolved_quote_errors(requirements: dict, authored: str) -> list[str]:
    errors=cover_errors(requirements,authored)
    text=latest_authored(authored)
    if re.search(r"\b(?:USD|EUR|CNY|RMB)\s*_{2,}\s*/\s*(?:kg|mt|tonne)\b",text,re.I):
        errors.append("存在未完成的单价占位符，需补齐或明确改为非报价沟通")
    return errors



_INTERNAL_DRAFT_RE = re.compile(
    r"historical\s+(?:calculator\s+)?(?:price\s+)?references?\s+only|"
    r"form\s+pending\s+verification|"
    r"not\s+yet\s+confirmed\s+in\s+this\s+draft|"
    r"still\s+need\s+verification|"
    r"USD\s*_{2,}\s*/\s*(?:kg|mt|ton)|"
    r"(?<!\w)(?:CIF|FOB)\s*\[\s*destination\s+to\s+confirm\s*\]",
    re.I,
)


def public_copy_errors(text: str) -> list[str]:
    """Hard-stop internal process notes or unfinished cells in recipient copy.

    Inspect only authored reply, never quoted customer history.
    """
    authored = latest_authored(text)
    if _INTERNAL_DRAFT_RE.search(authored):
        return ["客户邮件含内部历史参考价、未核实标记或价格占位符，必须留在CRM内部，禁止审批/发送"]
    return []


def quote_blocking_questions(readiness: dict) -> list[dict]:
    """Only genuinely blocking compliance judgments, never missing prices.

    Missing price/form/FOB/CIF details go into an editable *unsendable* review
    draft. Unknown mandatory REACH/OR evidence may require a human answer
    before a defensible regulated offer is drafted.
    """
    if not readiness.get("required"):
        return []
    req=readiness.get("requirements") or {}
    if not req.get("reach_required") or readiness.get("reach_evidence_confirmed") or readiness.get("reach_human_attested"):
        return []
    return [{
        "question": (
            "请确认拟供货产品要求的 REACH 注册及对应制造商供应链覆盖。"
            "请提供实际制造商、Only Representative (OR) 名称、注册号码和覆盖证明。"
            "如果尚未确认，选择不确定即可；报价单价可以先留空供人工编辑。"
        ),
        "why_required": (
            "REACH 是客户明确提出的准入条件；未经核实不得在对外邮件中"
            "声称拟供货物符合注册要求。"
        ),
        "answer_type":"text",
    }]


def nonblocking_price_questions(questions: list[dict]) -> list[dict]:
    """Do not stall the provider merely for price fields the operator can edit."""
    kept=[]
    for item in questions or []:
        if not isinstance(item,dict):
            continue
        question=str(item.get("question") or "")
        rationale=str(item.get("why_required") or "")
        combined=(question+" "+rationale).lower()
        is_price=bool(re.search(r"price|quotation|quote|fob|cif|报价|单价|运费|价格|港口|有效期",combined,re.I))
        compliance=bool(re.search(
            r"reach|only representative|\\bor\\b|注册|合规|认证|certificate|法规|证书",combined,re.I))
        if is_price and not compliance:
            continue
        kept.append(item)
    return kept[:3]


def is_reach_question(item: dict) -> bool:
    value=str(item.get("question") or "") + " " + str(item.get("why_required") or "")
    return bool(re.search(r"REACH|Only Representative|OR名称|注册号|注册号码|注册覆盖",value,re.I))


def merged_blocking_questions(provider_questions: list[dict],
                              guard_questions: list[dict]) -> list[dict]:
    """Provider owns human questions; guard only fills genuinely omitted gaps."""
    filtered=nonblocking_price_questions(provider_questions)
    def regulatory(question):
        value=str(question.get("question") or "")+" "+str(question.get("why_required") or "")
        return bool(re.search(r"REACH|Only Representative|OR名称|注册号|注册号码|注册覆盖",value,re.I))
    result=filtered[:3]
    for guard in guard_questions or []:
        if len(result)>=3:
            break
        if regulatory(guard) and any(regulatory(item) for item in result):
            continue
        if any(str(guard.get("question") or "")==str(item.get("question") or "") for item in result):
            continue
        result.append(guard)
    return result


def human_quote_verified(feedback: str, requirements: dict, authored: str) -> bool:
    """Operator's affirmative REACH commercial attestation, NOT independent proof.

    The owner may take responsibility for promising available REACH coverage
    while deferring disclosure of OR and registration documents. Never infer
    coverage from a missing answer, uncertainty or an unrelated price reply.
    """
    if not requirements.get("reach_required"):
        return True
    if not feedback:
        return False
    for part in re.split(r"问题：",str(feedback)):
        if not re.search(r"REACH|Only Representative|\bOR\b|注册",part,re.I):
            continue
        answer=re.search(r"人工回答：(是|否|不确定|文字说明)",part)
        if not answer or answer.group(1) in {"否","不确定"}:
            continue
        note=part.split("说明：",1)[-1].strip()
        if len(note)<4:
            continue
        # An explicit supplier/owner promise is sufficient for DRAFTING,
        # including when actual registration files will be provided later.
        if re.search(r"不符合\s*REACH|没有\s*REACH|无\s*REACH|未注册|无法提供\s*REACH",note,re.I):
            continue
        positive=bool(re.search(
            r"(?:确认|承诺|符合|满足|具备|拥有|有|提供|覆盖|已注册|registered|compliant|confirmed|available)"
            r"[^。;\n]{0,45}REACH|REACH[^。;\n]{0,45}"
            r"(?:确认|承诺|符合|满足|具备|拥有|注册|可以提供|可提供|覆盖|已注册|registered|compliant|confirmed|available)",
            note,re.I
        ))
        named_registration=bool(re.search(r"\b\d{2}-\d{4}-\d{4}-\d{4}(?:-\d{4})?\b",note) and re.search(r"Only Representative|\bOR\b",note,re.I))
        supplier_confirmation=bool(re.search(r"\bconfirms?\s+REACH\b|\bREACH\s+(?:is\s+)?confirmed\b",note,re.I))
        if positive or named_registration or supplier_confirmation:
            return True
    return False


def quote_rows_errors(requirements: dict, authored: str) -> list[str]:
    """Check actual positive unit prices per requested grade/form and term.

    A human-readable offer can state its Incoterm once in the heading,
    followed by product/price rows. The old parser demanded a second FOB
    directly before each price, falsely rejecting such legitimate offers.
    Explicit mixed-term rows still require separate prices for each term.
    """
    text=latest_authored(authored)
    errors=[]
    price_rx=re.compile(
        r"\b(?:USD|EUR|CNY|RMB|GBP)\s*(\d+(?:\.\d+)?)\s*/\s*(?:kg|mt|ton|tonne)\b",
        re.I,
    )

    def has_price(fragment: str) -> bool:
        # A zero, blank placeholder, a bare number or a non-unit amount
        # is not an actual unit quotation.
        return any(float(m.group(1))>0 for m in price_rx.finditer(fragment))

    # An unmistakable single-term heading establishes the commercial basis
    # for the subsequent rows until another heading changes it.
    scoped_lines=[]
    heading_term=None
    for line in text.splitlines():
        modes=list(_INCOTERM_RE.finditer(line))
        mode_names={m.group().upper() for m in modes}
        looks_like_heading=bool(
            len(mode_names)==1 and not has_price(line)
            and (
                re.search(r"\b(?:offer|quotation|quote|prices?|basis|terms?|below|rates?)\b|报价|价格|如下",
                          line,re.I)
                or re.match(r"^\s*(?:FOB|CIF|CFR|EXW|DAP|DDP)\b[^\n]{0,80}:?\s*$",line,re.I)
            )
        )
        if looks_like_heading:
            heading_term=next(iter(mode_names))
        elif len(mode_names)>1 and not has_price(line):
            heading_term=None  # A mixed-term heading is not an implicit price.
        scoped_lines.append((line,heading_term))

    def priced_for_term(row: str, mode: str, implicit_mode: str | None) -> bool:
        terms=list(_INCOTERM_RE.finditer(row))
        if terms:
            # Explicit Incoterms on the product row take precedence. Never
            # attribute a CIF price to FOB (or vice versa).
            for index,m in enumerate(terms):
                if m.group().upper()!=mode:
                    continue
                until=terms[index+1].start() if index+1<len(terms) else len(row)
                if has_price(row[m.end():until]):
                    return True
                # "AO-168: USD 3.05/kg FOB Qingdao" is equally valid when
                # that is the sole explicitly quoted term on this row.
                if len(terms)==1 and has_price(row[:m.start()]):
                    return True
            return False
        return implicit_mode==mode and has_price(row)

    products=[str(v.get("product") or "") for v in requirements.get("variants") or []]
    for v in requirements.get("variants") or []:
        product,form=v["product"],v["form"]
        # The original code appears in a distinct quote row; do not mistake
        # repeated product mentions in greetings or attached customer text.
        product_rx=re.compile(
            r"(?<![A-Z0-9])"+re.escape(product).replace(r"\-",r"[-\s]*")+r"(?![A-Z0-9])",re.I
        )
        matches=[]
        for line,scope in scoped_lines:
            own=product_rx.search(line)
            if not own:
                continue
            # Do not use another grade's price when multiple grades happen to
            # share one line; conservative parsing is safer than false approval.
            next_grade=min(
                (m.start() for p in products if p!=product
                 for m in re.finditer(
                     r"(?<![A-Z0-9])"+re.escape(p).replace(r"\-",r"[-\s]*")+r"(?![A-Z0-9])",
                     line,re.I) if m.start()>own.start()),
                default=len(line),
            )
            quote_row=line[own.start():next_grade]
            if form!="unspecified" and not re.search(
                    r"\b"+re.escape(form)+r"\b",quote_row,re.I):
                continue
            matches.append((quote_row,scope))
        for mode in requirements.get("incoterms") or ["FOB"]:
            valid=any(priced_for_term(row,mode,scope) for row,scope in matches)
            if not valid:
                errors.append(f"缺少已填写的正式报价：{product} {form} {mode}")
    return errors


def requested_document_promise_errors(requirements: dict, outbox: dict) -> list[str]:
    """Do not approve a claim of already-attached buyer documents if absent.

    A future offer to provide documents is permissible. Only the claimed
    present attachment is checked; text style and future supplier promises are
    not imposed or generated by this rule.
    """
    docs=requirements.get("requested_documents") or []
    if not docs:
        return []
    authored=latest_authored(outbox.get("body_text") or "")
    authored=re.sub(
        r"\b(?:not|aren't|isn't|won't\s+be|will\s+not\s+be)"
        r"\s+(?:yet\s+)?(?:attached|enclosed)\b",
        "",authored,flags=re.I)
    if not re.search(
        r"\b(?:attached|enclosed|attachment|attachments)\b|"
        r"\b(?:we\s+have\s+(?:included|provided))\s+(?:the\s+)?"
        r"(?:requested\s+)?(?:documents|data\s+sheets?)\b",
        authored,re.I,
    ):
        return []
    try:
        import email_attachment_service as ATTACHMENTS
        audit=ATTACHMENTS.audit(outbox)
        available={
            str(item.get("doc_type") or "").upper()
            for item in audit.get("details") or []
            if item.get("exists")
        }
    except (OSError,ValueError,TypeError):
        available=set()
    return [
        f"正文声称已附 {doc}，但正式邮件缺少对应文件；请附上核验材料或改为待补充表述"
        for doc in docs if doc not in available
    ]


def approval_errors(conn, outbox: dict) -> list[str]:
    """Compare authored reply with full original request, even for old drafts."""
    try:
        meta=json.loads(outbox.get("ai_metadata_json") or "{}")
    except (ValueError,TypeError):
        return ["报价元数据无法解析，请人工核查"] if outbox.get("reply_to_inbound_id") else []
    if not isinstance(meta,dict) or not meta.get("quote_preparation_policy"):
        return public_copy_errors(outbox.get("body_text") or "")
    authored=latest_authored(outbox.get("body_text") or "")
    unsafe=public_copy_errors(authored)
    if unsafe:return unsafe
    if meta.get("quote_preparation_policy") != "lanjing-editable-quote-v3":
        if meta.get("commercial_blocking") or meta.get("quote_missing_prices") or meta.get("quote_supplier_mismatches"):
            return ["历史报价仍有核验缺口，不能把内部底稿作为正式报价发送"]
    elif meta.get("commercial_blocking") or (meta.get("commercial_requirements") or {}).get("reach_required") and not (meta.get("reach_evidence_confirmed") or meta.get("reach_human_attested")):
        return ["REACH/OR证据未确认，禁止批准报价"]

    iid=outbox.get("reply_to_inbound_id")
    if not iid:
        return ["自动报价缺少客户原文关联，停止审批"]
    source=conn.execute("SELECT body_text FROM email_inbound WHERE id=?",(iid,)).fetchone()
    if not source:
        return ["无法获取原始客户邮件，停止审批"]
    analyzed=conn.execute(
        "SELECT requested_products_json FROM email_reply_analysis WHERE inbound_id=?",
        (iid,)
    ).fetchone()
    products=[]
    if analyzed:
        try:
            products=json.loads(analyzed["requested_products_json"] or "[]")
            if not isinstance(products,list):products=[]
        except (ValueError,TypeError):
            products=[]
    needed=request(source["body_text"],products)
    if meta.get("quote_preparation_policy")=="lanjing-editable-quote-v3" and needed.get("quote"):
        # The draft remains unapprovable even if someone simply DELETES the
        # visible placeholders without supplying positive prices.
        return list(dict.fromkeys(unresolved_quote_errors(needed,authored)
                                  + quote_rows_errors(needed,authored)
                                  + requested_document_promise_errors(needed,outbox)))
    material=(len(needed["incoterms"])>1 or needed["reach_required"]
              or len(needed["variants"])>len(needed["products"])
              or needed["incumbent"] and needed["alternative"])
    if not needed["quote"] or not material:
        return public_copy_errors(outbox.get("body_text") or "")
    authored=latest_authored(outbox.get("body_text") or "")
    errors=unresolved_quote_errors(needed,authored)
    if meta.get("quote_preparation_policy")=="lanjing-editable-quote-v3":
        errors.extend(quote_rows_errors(needed,authored))
    if re.search(
        r"historical calculator references only|\(form pending verification\)|not yet confirmed in this draft",
        authored, re.I
    ):
        errors.append("当前只是历史价格参考且形态或认证未核实，不可作为正式报价审批")
    return list(dict.fromkeys(errors))


def draft_with_ledger(inbound: dict, normalized: dict, readiness: dict, term_quotes: dict) -> dict:
    """Keep AI-written business copy; add only structured, unpriced quote data.

    Historical quote rows are INTERNAL evidence only. Nothing not explicitly
    approved for this grade/form/manufacturer/trade lane is presented as a
    current price. Outbound approval is separately and strictly blocked until
    every required blank has been completed by the human reviewer.
    """
    req=request(inbound.get("body_text") or "",readiness.get("products") or [])
    quotes=readiness.get("quotes") or {}
    modes=req.get("incoterms") or ["FOB"]
    sources=[]
    missing=[]
    mismatch=[]
    for variant in req.get("variants") or []:
        product,form=variant["product"],variant["form"]
        for mode in modes:
            quote=((term_quotes.get(mode) or {}).get(product)
                   or (quotes.get(product) if mode=="FOB" else None) or {})
            prior=(term_quotes.get("FOB") or {}).get(product) or quotes.get(product) or {}
            if (mode=="CIF" and quote.get("supplier_name") and prior.get("supplier_name")
                    and str(quote["supplier_name"]).casefold()!=str(prior["supplier_name"]).casefold()):
                mismatch.append({"product":product,"form":form,
                    "FOB_supplier":prior["supplier_name"],"CIF_supplier":quote["supplier_name"],
                    "CIF_history_price":quote.get("price"),
                    "CIF_history_id":quote.get("history_id")})
            sources.append({"product":product,"form":form,"term":mode,
                "history_price":quote.get("price"),"supplier":quote.get("supplier_name"),
                "history_id":quote.get("history_id"),"destination":quote.get("destination")})
            missing.append(f"{product} {form} {mode}")
    authored=latest_authored(normalized.get("reply_body") or "")
    quote_rows=[]
    for variant in req.get("variants") or []:
        for mode in modes:
            destination=(req.get("destination") or "destination pending")
            term=f"CIF {destination}" if mode=="CIF" else (
                "FOB Qingdao" if mode=="FOB" else mode)
            # The structured row is data, not a prewritten greeting, assurance,
            # document promise or closing. Never copy the historic quote price.
            quote_rows.append(f"{variant['product']} {variant['form']} | {term}: USD ____/kg")
    # An empty AI body is an incomplete draft, not permission to synthesize a
    # customer message without the provider. Full original wording is retained.
    body=authored
    if body and quote_rows:
        table="Product / physical form | Trade term | Price" + "\n" + "\n".join(quote_rows)
        # Quote data belongs ahead of the model's optional closing, not after
        # a sign-off. This changes placement only, never rewrites sales prose.
        closing=re.search(
            r"(?im)^\s*(?:best|kind|warm)?\s*regards\s*,?\s*$|"
            r"^\s*sincerely\s*,?\s*$",
            authored,
        )
        if closing:
            body=(authored[:closing.start()].rstrip() + "\n\n" + table
                  + "\n\n" + authored[closing.start():].lstrip())
        else:
            body=authored + "\n\n" + table
    result=dict(normalized)
    result.update({
        "reply_body":body,
        "commercial_blocking":not bool(authored),
        "quote_draft":True,
        "quote_preparation_policy":"lanjing-editable-quote-v3",
        "commercial_requirements":req,
        "reach_evidence_confirmed":bool(readiness.get("reach_evidence_confirmed")),
        "reach_human_attested":bool(readiness.get("reach_human_attested")),
        "reach_documents_pending":bool(readiness.get("reach_human_attested") and not readiness.get("reach_evidence_confirmed")),
        "quote_missing_prices":list(dict.fromkeys(missing)),
        "quote_supplier_mismatches":mismatch,
        "quote_evidence_candidates":sources,
        "commercial_coverage_errors":cover_errors(req,body),
        "draft_review_warnings":[
            "价格单元格为审批前人工填写，不是有效报价；全部补齐才能批准或发送。",
            "报价计算器历史价格、厂家或运费仅作内部参考，不自动作为正式报价。",
            "客户可见商务叙述保留 AI 原文；结构化报价行仅供人工核价，空白不是完整报价。",
            "REACH 承诺来自负责人明确商业确认；OR/注册证明待厂家后续提供，非独立核实。" if readiness.get("reach_human_attested") and not readiness.get("reach_evidence_confirmed") else "REACH 按已确认资料处理；不得虚构注册号或制造商。",
        ],
    })
    return result

