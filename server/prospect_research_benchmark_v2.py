"""Offline, blinded 15-company research quality scorecard.

Reference ratings must come from independent human/Gemini/Perplexity reviews.
Never synthesize those ratings from the evaluated Provider response itself.
"""
from __future__ import annotations

from collections import Counter
import math

COHORT_SIZE = 15
CATEGORIES = {"simple": 5, "stalled": 5, "complex": 5}
RUBRIC = ("identity", "business", "category_fit", "evidence_accuracy",
          "commercial_usefulness", "next_action")


def evaluate(rows: list[dict]) -> dict:
    if len(rows) != COHORT_SIZE:
        raise ValueError("benchmark requires exactly 15 distinct companies")
    if (any(not isinstance(r,dict) or not isinstance(r.get("case_id"),str) or not r["case_id"].strip() for r in rows)
            or len({r.get("case_id") for r in rows}) != COHORT_SIZE):
        raise ValueError("duplicate or absent case ID")
    if Counter(r.get("cohort") for r in rows) != Counter(CATEGORIES):
        raise ValueError("required cohort mix: 5 simple, 5 stalled, 5 complex")
    scored = []
    for row in rows:
        reference = row.get("independent_reference")
        candidate = row.get("v2_result")
        if not isinstance(reference, dict) or not isinstance(candidate, dict):
            raise ValueError("both independent reference and V2 result are required")
        if reference.get("source") not in {"human_gemini", "human_perplexity", "human_blind_review"}:
            raise ValueError("reference origin must be independently identified")
        for result in (reference, candidate):
            ratings = result.get("ratings") or {}
            if set(ratings) != set(RUBRIC) or any(
                type(ratings[k]) not in (int, float) or not math.isfinite(ratings[k]) or not 0 <= ratings[k] <= 5
                for k in RUBRIC
            ):
                raise ValueError("each dimension must have a 0–5 human audit rating")
        for field in ("fabricated_facts","fabricated_contacts","uncited_claims"):
            if type(candidate.get(field)) is not int or candidate[field]<0:
                raise ValueError("explicit independent audited count required: "+field)
        if candidate["fabricated_facts"] or candidate["fabricated_contacts"]:
            raise ValueError("fabrication is a hard rejection; audit evidence manually")
        if candidate.get("uncited_claims", 0):
            raise ValueError("factual claims without verified source attribution are disallowed")
        v2_average = sum(candidate["ratings"].values()) / len(RUBRIC)
        reference_average = sum(reference["ratings"].values()) / len(RUBRIC)
        scored.append({"case_id": row["case_id"], "cohort": row["cohort"],
                       "v2_average": round(v2_average, 3),
                       "reference_average": round(reference_average, 3),
                       "meets_reference": v2_average >= reference_average})
    at_least_average = sum(r["meets_reference"] for r in scored)
    return {"cases": scored, "n": len(scored),
            "at_least_reference": at_least_average,
            "at_least_reference_ratio": round(at_least_average / COHORT_SIZE, 3),
            "passed_80_percent": at_least_average >= 12}


def strict_acceptance(rows: list[dict]) -> dict:
    """Original-document S4 gate; synthetic grades are NOT production proof.

    An independent evaluator must supply case-level correctness flags and
    factual citation counts. The Provider cannot certify its own correctness.
    """
    comparison=evaluate(rows)
    identities=0
    categories=0
    facts=0
    cited=0
    total_calls=0
    total_minutes=0.0
    total_cost=0.0
    cost_missing=0
    for row in rows:
        candidate=row['v2_result']
        for field in ('identity_correct','category_relevant'):
            if type(candidate.get(field)) is not bool:
                raise ValueError('independent boolean assessment required: '+field)
        identities+=int(candidate['identity_correct'])
        categories+=int(candidate['category_relevant'])
        for field in ('facts_total','facts_with_verified_citation','provider_calls'):
            value=candidate.get(field)
            if type(value) is not int or value<0:
                raise ValueError('missing nonnegative audited count: '+field)
        value=candidate.get('research_minutes')
        if type(value) not in (float,int) or not math.isfinite(value) or value<0:
            raise ValueError('missing nonnegative audited research duration')
        cost=candidate.get('provider_cost_usd')
        if cost is None and str(candidate.get('cost_unavailable_reason') or '').strip():
            cost_missing+=1
        elif type(cost) not in (float,int) or not math.isfinite(cost) or cost<0:
            raise ValueError('missing nonnegative cost or explicit missing-data reason')
        if candidate['facts_with_verified_citation']>candidate['facts_total']:
            raise ValueError('citation count cannot exceed factual claims')
        facts+=candidate['facts_total']
        cited+=candidate['facts_with_verified_citation']
        total_calls+=candidate['provider_calls']
        total_minutes+=candidate['research_minutes']
        if cost is not None:total_cost+=cost
    traceable=(facts>0 and cited==facts)
    passed=(comparison['passed_80_percent'] and identities>=14
            and categories>=13 and traceable)
    return {**comparison,'identity_correct':identities,
            'identity_accuracy':round(identities/COHORT_SIZE,3),
            'category_relevant':categories,
            'category_accuracy':round(categories/COHORT_SIZE,3),
            'facts_total':facts,'facts_with_verified_citation':cited,
            'all_facts_traceable':traceable,
            'provider_calls':total_calls,
            'research_minutes':round(total_minutes,2),
            'provider_cost_usd':round(total_cost,4) if not cost_missing else None,
            'observed_partial_cost_usd':round(total_cost,4) if cost_missing<COHORT_SIZE else None,
            'cost_missing_cases':cost_missing,'cost_data_complete':not cost_missing,
            'strict_passed':passed,
            'sample_count':COHORT_SIZE}
