"""Private persistence of researched discovery facts; no search or promotion."""
import json
from urllib.parse import urlsplit
from db import now_str
from postgres_runtime_pool import RuntimePool,endpoint
from prospect_discovery_repository import DiscoveryRepository
from prospect_score_repository import ProspectScoreRepository
import prospect_discovery_service as D
import prospect_discovery_run_service as R
import prospect_score_service as S

ID_QUERIES={
    "PRO":"SELECT COALESCE(max(substring(id from 5)::bigint),0)+1 FROM prospect_candidates WHERE id ~ '^PRO-[0-9]{1,15}$'",
    "PEV":"SELECT COALESCE(max(substring(id from 5)::bigint),0)+1 FROM prospect_evidence WHERE id ~ '^PEV-[0-9]{1,15}$'",
    "PMT":"SELECT COALESCE(max(substring(id from 5)::bigint),0)+1 FROM prospect_product_matches WHERE id ~ '^PMT-[0-9]{1,15}$'",
}


def _allocate(c,prefix):
    return f"{prefix}-{c.execute(ID_QUERIES[prefix]).fetchone()[0]:04d}"


class PrivateProspectDiscovery:
    def __init__(self,pool):
        if not isinstance(pool,RuntimePool) or pool.role!="p3_prospect_discovery":
            raise ValueError("Private discovery role required")
        endpoint(pool.root,pool.role,"rehearsal-marker")
        self.pool=pool

    def dedup(self,*,company_name,website):
        with self.pool.transaction(read_only=True) as c:
            return D.dedup_from_repository(DiscoveryRepository(c,dialect="postgresql"),
                company_name=company_name,website=website)

    def persist_official_pages(self,*,run_id,researched_name,website,target_country,pages,search_title=""):
        """Narrow cached official-page lane, not the full discovery controller.

        Input is already fetched by a trusted research caller. New records
        remain discovered until the complete qualification workflow is ported.
        A name-only duplicate or ambiguous identity never receives evidence.
        """
        domain=D.normalize_candidate_identity(researched_name,website)["domain"]
        if not domain or urlsplit(website).scheme!="https" or target_country in D.HARD_EXCLUDED_COUNTRIES:
            raise ValueError("Unsupported website or target country")
        if not 1<=len(pages)<=20:raise ValueError("Bounded official pages required")
        for page in pages:
            url=page.get("url") or ""
            if urlsplit(url).scheme!="https" or D.extract_domain(url)!=domain:
                raise ValueError("Cross-domain or non-HTTPS page")
            if not isinstance(page.get("text"),str) or len(page["text"])>120000:
                raise ValueError("Invalid page text")
        if not any(p.get("page_type")=="homepage" and p["text"].strip() for p in pages):
            raise ValueError("Official homepage required")
        research={"pages":pages,"combined_text":"\n".join(p["text"] for p in pages)}
        company=R._final_candidate_company_name(researched_name,domain,research,search_result_title=search_title)
        if not company or R._looks_like_directory_or_portal_site(company,domain,research):
            return {"status":"identity_unresolved","candidate_id":None}
        country=D.validate_candidate_country(target_country,domain,research)
        if D.detect_hard_excluded_country(country)["blocked"] or country["status"]=="mismatch":
            return {"status":"country_rejected","candidate_id":None}
        with self.pool.transaction() as c:
            # All private discovery writes use this transaction fence. It is
            # not a production cross-writer/ID allocation guarantee.
            c.execute("SELECT pg_advisory_xact_lock(76431004)")
            if not c.execute("SELECT 1 FROM discovery_runs WHERE id=%s AND status IN ('pending','running')",(run_id,)).fetchone():
                raise ValueError("Active discovery run required")
            repo=DiscoveryRepository(c,dialect="postgresql")
            identity=D.dedup_from_repository(repo,company_name=company,website=website)
            if identity["status"]=="existing_crm_customer" or repo.customer_domain(domain):
                return {"status":"existing_crm_customer","candidate_id":None}
            matches=[]
            for product in c.execute('SELECT * FROM discovery_products WHERE is_active=1 ORDER BY product_code COLLATE "C"'):
                hits=[]
                for page in pages:
                    hit=D.match_product(dict(product),page["text"])
                    if hit and hit.match_type=="negative":
                        hits=[];break
                    if hit and R._is_specific_product_match({"match_type":hit.match_type,"match_score":hit.match_score}):
                        hits.append((hit,page))
                if hits:
                    best=max((h for h,p in hits),key=lambda h:(h.match_type=="strong",h.match_score))
                    matches.append({"product_code":best.product_code,"match_type":best.match_type,
                        "match_score":best.match_score,"reason":best.reason,"evidence_count":len({p["url"] for h,p in hits}),"hits":hits})
            if not matches:return {"status":"no_specific_match","candidate_id":None}
            ctype=D.classify_company_type(research["combined_text"])
            fit=D.classify_buyer_fit(research["combined_text"],ctype,matches)
            if fit["fit"] not in {"target_buyer","distributor_buyer","mixed_peer_buyer"}:
                return {"status":"buyer_fit_unresolved","candidate_id":None}
            created=identity["status"]=="new"
            if created:
                cid=_allocate(c,"PRO")
                mvp=D.simple_score(exact=any(m["match_type"]=="strong" for m in matches),
                    category=any(m["match_type"]=="medium" for m in matches),
                    distributor=ctype in {"distributor","trader"},compounder=ctype in {"compounder","masterbatch"})
                priority=D.compute_review_priority(buyer_fit=fit["fit"],matches=matches,
                    country_validation_status=country["status"],has_contact=False,total_score=mvp["total_score"])
                stamp=now_str()
                repo.insert("prospect_candidates",(cid,run_id,company,identity["normalized_name"],country.get("country"),target_country,
                    country["status"],country.get("reason"),json.dumps(country.get("signals") or [],ensure_ascii=False),
                    website,domain,ctype,fit["fit"],fit.get("reason"),json.dumps(fit.get("signals") or [],ensure_ascii=False),
                    priority["score"],priority["tier"],priority["reason"],research["combined_text"][:1200],
                    None,None,None,"discovered",mvp["total_score"],stamp,stamp))
            else:
                cid=identity["prospect_id"]
                row=c.execute("SELECT * FROM prospect_candidates WHERE id=%s",(cid,)).fetchone()
                if (not row or row["domain"]!=domain or row["normalized_name"]!=identity["normalized_name"]
                    or row["discovery_status"] not in {"discovered","qualified","on_hold"} or row["crm_customer_id"]
                    or c.execute("SELECT count(*) FROM prospect_candidates WHERE domain=%s",(domain,)).fetchone()[0]!=1
                    or (row["country"] and country.get("country") and row["country"]!=country["country"])):
                    return {"status":"duplicate_requires_review","candidate_id":cid}
            evidence_added=0
            matches_changed=0
            for page in pages:
                evidence_added+=repo.evidence_once(lambda:_allocate(c,"PEV"),candidate_id=cid,product_code=None,
                    evidence_type="website_page",source_url=page["url"],source_title=page.get("page_type"),
                    raw_text=page["text"][:8000],confidence=.80,provenance="private_cached_discovery")
            for match in matches:
                matches_changed+=repo.upsert_match(lambda:_allocate(c,"PMT"),cid,match)
                for hit,page in match["hits"]:
                    evidence_added+=repo.evidence_once(lambda:_allocate(c,"PEV"),candidate_id=cid,product_code=match["product_code"],
                        evidence_type="website_product_match",source_url=page["url"],source_title=page.get("page_type"),
                        raw_text=json.dumps({"reason":hit.reason,"matched_terms":hit.matched_terms,"match_type":hit.match_type},ensure_ascii=False),
                        confidence=.90 if hit.match_type=="strong" else .75,provenance="private_cached_discovery")
            score=S.recalculate_from_repository(ProspectScoreRepository(c,dialect="postgresql"),cid)
            return {"status":"created" if created else "existing","candidate_id":cid,
                "evidence_added":evidence_added,"matches_changed":matches_changed,"v2_score":score["total_score"]}
