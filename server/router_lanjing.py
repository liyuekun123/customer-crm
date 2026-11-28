"""Lanjing new workspace + read-only historical customer intelligence routes.

Available only via local loopback or authenticated HTTPS gateway proxying to
loopback. Legacy Luoke endpoints remain permanently read-only and frozen.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

import customer_knowledge_service as KNOWLEDGE
import legacy_customer_knowledge as LUOKE_ARCHIVE
import lanjing_workspace_service as LANJING


router = APIRouter(prefix="/api",tags=["lanjing-workspace"])
LOOPBACK = frozenset({"127.0.0.1","::1"})


def _require_gateway(request: Request) -> None:
    # Auth gateway forwards requests internally via 127.0.0.1:4180.
    # Direct LAN requests cannot access the new history/PII endpoints.
    peer = request.client.host if request.client else ""
    if peer not in LOOPBACK:
        raise HTTPException(status_code=403,detail="请通过已登录的 CRM HTTPS 网关访问")


def _require_archive_reader(request: Request) -> None:
    # NativeEmployeeGate sets this server-side flag only after verifying the
    # active administrator's signed request. Proxy client IP is not identity.
    if getattr(request.state,"crm_native_signed_admin",False) is True:
        return
    import multi_sales_native_asgi_m640 as NATIVE
    if NATIVE.native_ready():
        raise HTTPException(status_code=403,detail="请使用已登录的 CRM 管理员账号查看历史资料")
    # Preserve local legacy-mode tooling, not a public or unsigned native route.
    _require_gateway(request)


def _error(exc: Exception) -> HTTPException:
    if isinstance(exc, (KNOWLEDGE.KnowledgeQueryError, LANJING.WorkspaceError)):
        return HTTPException(status_code=409,detail=str(exc))
    return HTTPException(status_code=503,detail="知识库暂不可用")


@router.get("/shared-knowledge/status")
def shared_knowledge_status(request: Request):
    _require_gateway(request)
    try:return KNOWLEDGE.status()
    except (KNOWLEDGE.KnowledgeQueryError, OSError) as e:raise _error(e) from e


@router.get("/shared-knowledge/search")
def shared_knowledge_search(request: Request, query: str, limit: int=12):
    _require_gateway(request)
    try:return KNOWLEDGE.search_companies(query,limit=limit)
    except (KNOWLEDGE.KnowledgeQueryError, OSError) as e:raise _error(e) from e


@router.get("/shared-knowledge/customer/{legacy_id}")
def shared_knowledge_customer(request: Request, legacy_id: str,
                              email: str="", max_evidence: int=50):
    _require_gateway(request)
    try:
        return KNOWLEDGE.history(legacy_id,contact_email=email,
                                 max_evidence=max_evidence)
    except (KNOWLEDGE.KnowledgeQueryError, OSError) as e:raise _error(e) from e


@router.get("/lanjing/status")
def lanjing_status(request: Request):
    _require_gateway(request)
    try:return LANJING.current_state()
    except (LANJING.WorkspaceError, OSError) as e:raise _error(e) from e


def _archive_merge_context(legacy_customer_id: str):
    """Return only an explicit and uniquely resolved Luoke archive merge pointer."""
    target=LUOKE_ARCHIVE.exact_archive_merge_target(legacy_customer_id)
    if not target:
        return None
    with LANJING._open() as conn:
        links=conn.execute(
            "SELECT lanjing_customer_id FROM lanjing_history_links WHERE legacy_customer_id=?",
            (target["legacy_customer_id"],)
        ).fetchall()
    return {**target, "lanjing_customer_id":links[0]["lanjing_customer_id"] if len(links)==1 else None}


@router.get("/lanjing/accounts/{customer_id}/historical-context")
def lanjing_account_historical_context(request: Request, customer_id: str):
    """Original CRM customer detail may reference Luoke history, never old progress."""
    _require_archive_reader(request)
    import re
    if not re.fullmatch(r"CUS-[0-9]+", customer_id or ""):
        raise HTTPException(status_code=400, detail="Invalid Lanjing customer ID")
    with LANJING._open() as conn:
        relation = conn.execute(
            "SELECT l.legacy_customer_id,c.name FROM lanjing_history_links l "
            "JOIN customers c ON c.id=l.lanjing_customer_id "
            "WHERE c.id=?",
            (customer_id,),
        ).fetchone()
        customer = conn.execute(
            "SELECT id,name FROM customers WHERE id=?", (customer_id,)
        ).fetchone()
    if not customer:
        raise HTTPException(status_code=404, detail="Lanjing customer not found")
    if not relation:
        return {
            "ok":True, "company_id":"LANJING",
            "lanjing_customer_id":customer_id, "has_legacy_history":False,
            "lanjing_first_touch_is_new":True,
        }
    try:
        info = KNOWLEDGE.history(relation["legacy_customer_id"],max_evidence=28)
        archived = LUOKE_ARCHIVE.history_by_id(relation["legacy_customer_id"],events_limit=15)
        archived_merge = _archive_merge_context(relation["legacy_customer_id"])
    except (KNOWLEDGE.KnowledgeQueryError, LUOKE_ARCHIVE.LegacyKnowledgeError, OSError) as e:
        raise _error(e) from e
    return {
        "ok":True, "company_id":"LANJING",
        "lanjing_customer_id":customer_id,
        "has_legacy_history":True,
        "historical_company_id":"LUOKE",
        "legacy_customer_id":relation["legacy_customer_id"],
        "legacy_company_name":info["company"]["name"],
        "legacy_status_reference_only":info["historical_only"]["status"],
        "legacy_last_touch_reference_only":info["historical_only"]["last_contact_at"],
        "legacy_profile_md": archived["customer_identity"]["last_verified_company_profile"],
        "legacy_notes": archived["customer_identity"]["legacy_notes"],
        "legacy_excluded_reference_only": archived["contact_suppression"]["legacy_customer_excluded"],
        "legacy_exclude_reason_reference_only": archived["contact_suppression"]["legacy_customer_exclusion_reason"],
        "legacy_restriction_summary": {
            "email_hard_blocks":sum(r["severity"]=="hard_block" and r["channel"]=="email"
                                    for r in info["restrictions"]),
            "company_hard_blocks":sum(r["severity"]=="hard_block" and r["channel"]=="all"
                                      for r in info["restrictions"]),
            "review_holds":sum(r["severity"]=="manual_review_hold"
                               for r in info["restrictions"]),
        },
        "legacy_view_path":"/luoke-history.html?account="+customer_id,
        "archive_merge_target": archived_merge,
        "legacy_interests":info["historical_product_mentions"][:15],
        "contact_eligibility":info["contact_eligibility"],
        "contacts":info["contacts"][:12],
        "evidence":info["evidence"][:28],
        "restrictions":info["restrictions"][:20],
        "first_touch_rule":"Lanjing must introduce itself as a new supplier; Luoke activity is background only.",
    }


@router.get("/lanjing/accounts/{customer_id}/luoke-archive")
def lanjing_customer_luoke_archive(request: Request, customer_id: str, full: bool=False):
    """Exact linked Luoke read-only detail via the existing CRM gateway session."""
    _require_archive_reader(request)
    import re
    if not re.fullmatch(r"CUS-[0-9]+",customer_id or ""):
        raise HTTPException(400, "Invalid Lanjing customer ID")
    with LANJING._open() as conn:
        row=conn.execute(
            """SELECT l.legacy_customer_id,c.name
               FROM lanjing_history_links l
               JOIN customers c ON c.id=l.lanjing_customer_id
               WHERE c.id=?""",(customer_id,)
        ).fetchone()
    if not row:
        raise HTTPException(404, "No verified historical link for this Lanjing account")
    try:
        archive=(LUOKE_ARCHIVE.full_history_by_id(row["legacy_customer_id"])
                 if full else LUOKE_ARCHIVE.history_by_id(row["legacy_customer_id"],events_limit=65))
        archived_merge = _archive_merge_context(row["legacy_customer_id"])
    except (LUOKE_ARCHIVE.LegacyKnowledgeError,OSError,ValueError) as exc:
        raise _error(exc) from exc
    # Shared knowledge is secondary to the original Luoke snapshot. A missing
    # projection must not prevent the operator from reading an existing archive.
    try:
        evidence=KNOWLEDGE.history(row["legacy_customer_id"],max_evidence=40)
        restrictions=evidence["restrictions"]
        projection_warning=None
    except (KNOWLEDGE.KnowledgeQueryError,OSError) as exc:
        restrictions=[]
        projection_warning="共享客户知识投影不可用；请以原始档案中的禁联信息为准"
    return {
        **archive,
        "ok":True,
        "read_only":True,
        "lanjing_customer_id":customer_id,
        "lanjing_customer_name":row["name"],
        "archive_merge_target":archived_merge,
        "luoke_contact_restrictions":restrictions,
        "knowledge_projection_warning":projection_warning,
        "historical_usage_only":True,
        "no_cross_company_send_authorization":True,
    }


@router.get("/lanjing/accounts")
def lanjing_accounts(request: Request, limit: int=100):
    _require_gateway(request)
    try:return LANJING.list_accounts(limit=limit)
    except (LANJING.WorkspaceError, OSError) as e:raise _error(e) from e


@router.get("/lanjing/accounts/{customer_id}/unified-contacts")
def lanjing_unified_contacts(request: Request, customer_id: str):
    """One source-attributed Luoke+Lanjing contact view, read-only, no sending."""
    _require_gateway(request)
    import re
    import lanjing_unified_contact_directory as DIRECTORY
    if not re.fullmatch(r"CUS-[0-9]+",customer_id or ""):
        raise HTTPException(status_code=400,detail="Invalid customer ID")
    with LANJING._open() as conn:
        customer=conn.execute(
            "SELECT id,name,excluded,merged_into FROM customers WHERE id=?",
            (customer_id,)).fetchone()
        if not customer:
            raise HTTPException(status_code=404,detail="Customer not found")
        unified=DIRECTORY.load(conn,customer_id)
    return {
        "ok":True,"read_only":True,"customer_id":customer_id,
        "company":"LANJING","canonical_contact_directory":unified,
        "sync_pending":unified is None,
        "cross_company_send_consent_inherited":False,
        "old_luoke_suppression_requires_review":True,
    }


class LinkHistoricalCustomer(BaseModel):
    identity_id: str = Field(min_length=8,max_length=50)


class LanjingCountryOwnerApproval(BaseModel):
    confirmed: bool = False
    expected_policy: str = Field(min_length=8,max_length=64)


@router.get("/lanjing/country-admission/preview")
def lanjing_country_admission_preview(request: Request):
    """Authorized owner's read-only country-policy plan, never edits customers."""
    _require_gateway(request)
    import lanjing_country_only_policy as POLICY
    with LANJING._open() as conn:
        return POLICY.plan(conn)


@router.post("/lanjing/country-admission/apply")
def lanjing_country_admission_apply(request: Request,
                                   payload: LanjingCountryOwnerApproval):
    """Explicit authenticated owner action, not a scheduled/background action."""
    _require_gateway(request)
    import lanjing_country_only_policy as POLICY
    if not payload.confirmed or payload.expected_policy != POLICY.VERSION:
        raise HTTPException(status_code=409,
            detail="请先查看澜晶国家准入预览，并明确批准当前版本")
    with LANJING._open(writable=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result=POLICY.reconcile(
                conn,actor="authenticated_owner_country_admission",
                owner_confirmed=True)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {**result,"owner_confirmed":True,"sent":False}


@router.post("/lanjing/accounts")
def add_lanjing_customer(request: Request, payload: LinkHistoricalCustomer):
    _require_gateway(request)
    try:
        return LANJING.select_historical_customer(
            identity_id=payload.identity_id,
            operator="authenticated_CRM_human_selection",
        )
    except (LANJING.WorkspaceError, KNOWLEDGE.KnowledgeQueryError) as e:
        raise _error(e) from e

@router.get('/lanjing/accounts/{customer_id}/first-touch-preview')
def lanjing_first_touch_preview(request: Request, customer_id: str):
    """Read-only, approval-required first introduction; never queues mail."""
    _require_gateway(request)
    import lanjing_first_touch_policy as POLICY
    from lanjing_country_release_service import has_owner_release
    with LANJING._open() as conn:
        row=conn.execute(
            """SELECT c.id,c.name,c.country,c.excluded,l.legacy_customer_id
               FROM customers c LEFT JOIN lanjing_history_links l
                 ON l.lanjing_customer_id=c.id WHERE c.id=?""",(customer_id,)
        ).fetchone()
        account=dict(row) if row else None
        owner_released=bool(account and not account.get('excluded') and
                            has_owner_release(conn,customer_id))
    if account is None:
        raise HTTPException(status_code=404, detail='澜晶客户不存在')
    if not account.get('legacy_customer_id'):
        raise HTTPException(status_code=409, detail='没有可验证的历史客户关联')
    try:
        history = KNOWLEDGE.history(account['legacy_customer_id'], max_evidence=30)
    except (KNOWLEDGE.KnowledgeQueryError, OSError) as e:
        raise _error(e) from e
    # Owner-reviewed company-level migration hold is cleared; address-level
    # bounces and opt-outs remain enforced when choosing actual recipients.
    relevant = history['restrictions'] if not owner_released else [
        r for r in history['restrictions']
        if r.get('severity')=='hard_block' and r.get('channel')=='all'
    ]
    blockers = [r.get('reason') or r.get('category') or 'historical_restriction'
                for r in relevant if r.get('severity') in ('hard_block','manual_review_hold')]
    if account.get('excluded'):
        blockers.append('account_requires_manual_review')
    products = history.get('historical_product_mentions', [])[:3]
    # Historical product interest is context, not evidence of a Lanjing relationship.
    product_text = ', '.join(products) if products else 'polymer additives and stabilizers'
    name = account['name']
    return {'ok': True, 'company': 'LANJING', 'customer_id': customer_id,
            'preview_only': True, 'saved': False, 'queued': False,
            'approval_required': True, 'send_allowed': False,
            'blockers': blockers,
            'owner_country_release_approved':owner_released,
            'subject': 'Introduction | Qingdao Lanjing Chemical',
            'body': (f'Dear {name} Team,\n\n'
                     'My name is Alex Li from Qingdao Lanjing Chemical Co., Ltd. '
                     'We supply additives for plastics and related applications, '
                     f'including {product_text}.\n\n'
                     'Would you be the right person to discuss your current sourcing needs? '
                     'I would be glad to share technical details, pricing and samples for your review.\n\n'
                     'Best regards,\nAlex Li\nQingdao Lanjing Chemical Co., Ltd.\n'
                     'www.lanjingchemical.com'),
            'historical_evidence_count': len(history.get('evidence', [])),
            'warning': '历史信息仅用于选品参考；未假定澜晶与客户曾有联系。联系人及禁联状态需人工确认。'}

class LanjingDraftPayload(BaseModel):
    customer_id: str
    recipient: str = ''
    subject: str
    body: str
    draft_id: str | None = None

@router.post('/lanjing/first-touch-drafts')
def save_lanjing_draft(request: Request, payload: LanjingDraftPayload):
    _require_gateway(request)
    import lanjing_draft_service as DRAFT
    try:return DRAFT.save(**payload.model_dump())
    except LANJING.WorkspaceError as e:raise _error(e) from e

@router.post('/lanjing/first-touch-drafts/{draft_id}/review')
def review_lanjing_draft(request: Request, draft_id: str):
    _require_gateway(request)
    import lanjing_draft_service as DRAFT
    try:return DRAFT.review(draft_id)
    except LANJING.WorkspaceError as e:raise _error(e) from e


class LanjingBatchSelection(BaseModel):
    identities: list[str] = Field(min_length=1,max_length=20)
    confirmed: bool = False

@router.post('/lanjing/accounts/batch-preview')
def lanjing_batch_preview(request: Request, payload: LanjingBatchSelection):
    _require_gateway(request)
    import lanjing_batch_import as BATCH
    try:return BATCH.preview(payload.identities)
    except (LANJING.WorkspaceError, KNOWLEDGE.KnowledgeQueryError) as e:raise _error(e) from e

@router.post('/lanjing/accounts/batch-import')
def lanjing_batch_import(request: Request, payload: LanjingBatchSelection):
    _require_gateway(request)
    import lanjing_batch_import as BATCH
    try:return BATCH.import_selected(payload.identities,confirmed=payload.confirmed)
    except (LANJING.WorkspaceError, KNOWLEDGE.KnowledgeQueryError) as e:raise _error(e) from e

class LanjingProspectIntake(BaseModel):
    company_name: str = Field(min_length=1,max_length=200)
    website: str = Field(min_length=4,max_length=500)
    country: str = Field(default='',max_length=100)
    source: str = Field(default='manual',max_length=100)

@router.get('/lanjing/prospects')
def lanjing_prospects(request: Request):
    _require_gateway(request)
    import lanjing_prospect_service as P
    return P.list_prospects()

@router.post('/lanjing/prospects')
def lanjing_prospect_intake(request: Request,payload:LanjingProspectIntake):
    _require_gateway(request)
    import lanjing_prospect_service as P
    try:return P.intake(name=payload.company_name,website=payload.website,country=payload.country,source=payload.source)
    except LANJING.WorkspaceError as e:raise _error(e) from e

class LanjingProspectEvaluate(BaseModel):
    website_text: str = Field(min_length=1,max_length=30000)
    has_contact: bool = False
    exact_product_evidence: bool = False
    additive_category_evidence: bool = False

@router.post('/lanjing/prospects/{prospect_id}/evaluate')
def lanjing_prospect_evaluate(request:Request,prospect_id:int,payload:LanjingProspectEvaluate):
    _require_gateway(request)
    import lanjing_prospect_service as P
    try:return P.evaluate(prospect_id=prospect_id,website_text=payload.website_text,
      has_contact=payload.has_contact,exact=payload.exact_product_evidence,
      category=payload.additive_category_evidence)
    except LANJING.WorkspaceError as e:raise _error(e) from e
