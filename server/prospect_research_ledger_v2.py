"""Versioned, first-party-only prospect evidence ledger on existing tables.

Never promote a model claim, snippet or unrelated candidate to verified.
No schema migration is required: verified facts live in prospect_evidence,
while rejected/weak leads remain in the source research task's audit note.
"""
from __future__ import annotations

import hashlib
import json

from db import IdGen, now_str

VERSION = 'prospect-research-ledger-v2'
EVIDENCE_TYPE = 'research_v2_first_party_checked'
PROVENANCE = 'prospect_research_v2_independent_original_quote'
SECONDARY_TYPE = 'research_v2_secondary_original_checked'
SECONDARY_PROVENANCE = 'prospect_research_v2_independent_public_quote'
SECONDARY_VERIFICATION = 'independent_public_page_exact_quote'
DIMENSIONS = frozenset({'identity', 'business', 'category', 'contact'})
VERIFICATION = 'original_first_party_page_exact_quote'
# Historic Provider outputs used descriptive Chinese labels because the
# structured schema accepted any string. Only unambiguous labels are mapped:
# mixed/ambiguous labels stay in task audit for human review, never verified.
DIMENSION_ALIASES = {
    '主体识别': 'identity', '公司身份': 'identity', '企业身份': 'identity',
    '业务模式': 'business', '主营业务': 'business',
    '经营模式': 'business', '商业模式': 'business',
    '具体产品经营': 'business', '母粒业务角色': 'business',
    '制造业务': 'business', '服务市场': 'business',
    '添加剂类别机会': 'category', '光稳定剂类别机会': 'category',
    '抗氧剂类别机会': 'category', '抗氧化类别机会': 'category',
    '类别机会': 'category', '具体改性方向': 'category',
    '公开联系渠道': 'contact',
}


def canonical_dimension(value: object) -> str | None:
    raw = str(value or '').strip()
    return raw if raw in DIMENSIONS else DIMENSION_ALIASES.get(raw)


def normalize_verified(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """Normalize labels, retaining unclassified quotes for review in audit."""
    accepted, rejected = [], []
    for row in rows[:24]:
        if not isinstance(row, dict):
            continue
        original = str(row.get('dimension') or '').strip()
        dimension = canonical_dimension(original)
        if not dimension:
            rejected.append({'dimension': original[:80],
                             'reason': 'unknown_or_ambiguous_dimension',
                             'source_url': str(row.get('source_url') or '')[:400],
                             'excerpt': str(row.get('excerpt') or '')[:1000],
                             'claim': str(row.get('claim') or '')[:500],
                             'verification':str(row.get('verification') or '')[:80]})
            continue
        normalized = dict(row, dimension=dimension)
        if original != dimension:
            normalized['source_dimension'] = original[:80]
        accepted.append(normalized)
    return accepted, rejected


def _candidate_id(conn, customer_id: str) -> str | None:
    rows = conn.execute(
        """SELECT p.id FROM prospect_candidates p JOIN customers c
             ON c.id=p.crm_customer_id WHERE c.id=?
               AND c.source_primary='Prospect Discovery'
               AND IFNULL(c.merged_into,'')='' AND c.excluded=0
             ORDER BY p.id LIMIT 2""", (customer_id,)
    ).fetchall()
    # Multiple candidates for one account might mean a mistaken merge.
    # Do not silently attribute one company's source to another candidate.
    return rows[0]['id'] if len(rows) == 1 else None


def read_verified(conn, customer_id: str, *, limit: int = 50) -> list[dict]:
    candidate_id = _candidate_id(conn, customer_id)
    if not candidate_id:
        return []
    rows = conn.execute(
        """SELECT source_url,raw_text,metadata_json,observed_at,id
           FROM prospect_evidence WHERE candidate_id=? AND evidence_type=?
             AND provenance=? ORDER BY observed_at DESC,id DESC LIMIT ?""",
        (candidate_id, EVIDENCE_TYPE, PROVENANCE, max(0, min(limit, 100))),
    ).fetchall()
    verified = []
    for row in rows:
        try:
            meta = json.loads(row['metadata_json'] or '{}')
        except (TypeError, ValueError):
            continue
        if (meta.get('verification') != VERIFICATION
                or meta.get('dimension') not in DIMENSIONS):
            continue
        verified.append({
            'dimension':meta['dimension'], 'claim':meta.get('claim') or '',
            'source_url':row['source_url'], 'excerpt':row['raw_text'],
            'verification':VERIFICATION, 'observed_at':row['observed_at'],
            'evidence_id':row['id'],
            'claim_status':'model_interpretation_unverified',
            'source_text_status':'original_quote_verified',
        })
    return verified


def append_verified(conn, customer_id: str, verified_rows: list[dict],
                    *, secondary: bool = False) -> dict:
    """Call only on independently fetched, exact-quote verifier output.

    The verifier label alone is not permission for arbitrary external callers
    to write evidence. The owner-scoped research worker invokes this after its
    own fetch/verification step and never exposes it through an API.
    """
    candidate_id = _candidate_id(conn, customer_id)
    if not candidate_id:
        return {'linked':False, 'inserted':0, 'duplicates':0,
                'reason':'missing_or_ambiguous_candidate_binding'}
    created = 0
    duplicates = 0
    evidence_type = SECONDARY_TYPE if secondary else EVIDENCE_TYPE
    provenance = SECONDARY_PROVENANCE if secondary else PROVENANCE
    expected_verification = SECONDARY_VERIFICATION if secondary else VERIFICATION
    idgen = IdGen(conn, 'prospect_evidence', 'PEV')
    accepted_rows, rejected_dimensions = normalize_verified(verified_rows)
    for row in accepted_rows:
        if not isinstance(row, dict):
            continue
        dimension = str(row.get('dimension') or '')
        url = str(row.get('source_url') or '')[:400]
        excerpt = str(row.get('excerpt') or '')[:1000]
        if (row.get('verification') != expected_verification
                or dimension not in DIMENSIONS or not url.startswith('https://')
                or len(excerpt.strip()) < 20):
            continue
        digest = hashlib.sha256((url+'\n'+dimension+'\n'+excerpt).encode()).hexdigest()
        already = conn.execute(
            """SELECT 1 FROM prospect_evidence WHERE candidate_id=?
               AND evidence_type=? AND provenance=? AND raw_text=? AND source_url=?
               AND json_extract(metadata_json,'$.dimension')=? LIMIT 1""",
            (candidate_id,evidence_type,provenance,excerpt,url,dimension),
        ).fetchone()
        if already:
            duplicates += 1
            continue
        moment = now_str()
        metadata = {
            'version':VERSION, 'dimension':dimension,
            'source_dimension':str(row.get('source_dimension') or dimension)[:80],
            'claim':str(row.get('claim') or '')[:500],
            'verification':expected_verification,'content_sha256':digest,
            'evidence_tier':'external_corroboration_not_buyer_proof' if secondary else 'first_party_original_quote',
            'claim_status':'model_interpretation_unverified',
            'buyer_purchase_proven':False,'contact_current_role_proven':False,
        }
        conn.execute(
            """INSERT INTO prospect_evidence(
                id,candidate_id,product_code,evidence_type,source_url,source_title,
                raw_text,confidence,metadata_json,provenance,observed_at,created_at)
               VALUES(?,?,NULL,?,?,NULL,?,?,?,?,?,?)""",
            (idgen.next(),candidate_id,evidence_type,url,excerpt,1.0,
             json.dumps(metadata,ensure_ascii=False),provenance,moment,moment),
        )
        created += 1
    return {'linked':True,'candidate_id':candidate_id,
            'inserted':created,'duplicates':duplicates,
            'rejected_dimensions':rejected_dimensions}


def read_secondary(conn, customer_id: str, *, limit: int = 25) -> list[dict]:
    candidate_id=_candidate_id(conn,customer_id)
    if not candidate_id:
        return []
    output=[]
    for row in conn.execute(
        """SELECT source_url,raw_text,metadata_json FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type=? AND provenance=?
           ORDER BY observed_at DESC,id DESC LIMIT ?""",
        (candidate_id,SECONDARY_TYPE,SECONDARY_PROVENANCE,max(0,min(limit,50))),
    ):
        try: meta=json.loads(row['metadata_json'] or '{}')
        except (TypeError,ValueError): continue
        if (meta.get('verification') != SECONDARY_VERIFICATION or
                meta.get('dimension') not in DIMENSIONS):
            continue
        output.append({'dimension':meta['dimension'],'claim':meta.get('claim') or '',
                       'source_url':row['source_url'],'excerpt':row['raw_text'],
                       'verification':SECONDARY_VERIFICATION,
                       'claim_status':'model_interpretation_unverified',
                       'buyer_purchase_proven':False})
    return output
