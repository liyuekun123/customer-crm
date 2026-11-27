"""Stage already-approved accounts' historical contacts and verify syntax/MX only.

Default is read-only planning. --apply snapshots the Lanjing database, then uses
the original CRM endpoints. Does not call AI, approve, send or enable any worker.
"""
from __future__ import annotations

import argparse
import datetime
import json
import sqlite3
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = {
    "CUS-0001": "Plexchem Technologies Pte Ltd", "CUS-0002": "Kanpur Plastipack Ltd.",
    "CUS-0003": "Chemvera", "CUS-0004": "IP Harwal Polymer", "CUS-0005": "İlhan Plastik",
}
BASE = "http://127.0.0.1:4180"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def api(path, payload=None):
    request = urllib.request.Request(BASE + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json"}, method="POST" if payload is not None else "GET")
    with OPENER.open(request, timeout=40) as response:
        return json.load(response)


def prepare(apply=False):
    scope = api("/api/runtime-control")["workspace"]
    if (scope.get("active_company") != "LANJING" or not scope.get("operational_db_is_lanjing")
            or not scope.get("safe_mode") or scope.get("outbound_enabled") or scope.get("whatsapp_outbound_enabled")):
        raise RuntimeError("Expected Lanjing preparation scope and outbound locks")
    items = []
    for cid, name in EXPECTED.items():
        current = api("/api/customers/" + cid)["customer"]
        if current["name"] != name:
            raise RuntimeError("Approved account identity has changed; inspect before staging")
        readiness = api(f"/api/customers/{cid}/initial-outreach-readiness")
        if readiness["business_relation_state"] != "not_contacted":
            raise RuntimeError("Account already has new-company activity; inspect before staging")
        for contact in readiness["historical_contact_suggestions"]:
            items.append({"customer_id": cid, "company": name, **contact})
    result = {"company_id": "LANJING", "apply": apply, "candidates": items,
              "verification_scope": "syntax_and_domain_MX_only", "sent": False, "approval_changed": False}
    if not apply:
        return result
    timestamp = datetime.datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d_%H%M%S")
    backup = ROOT / "backups" / ("lanjing_contact_candidates_" + timestamp)
    backup.mkdir(mode=0o700)
    source = sqlite3.connect((ROOT / "server/data/lanjing_crm.db").as_uri() + "?mode=ro", uri=True)
    snapshot = sqlite3.connect(backup / "lanjing_crm_before.db")
    try:
        source.backup(snapshot)
    finally:
        snapshot.close(); source.close()
    result["backup"] = str(backup)
    result["verified"] = []
    # Every step is API-idempotent and captured; partial success is never
    # described as a complete batch if a later recipient fails validation.
    try:
        for item in items:
            staged = api(f"/api/customers/{item['customer_id']}/initial-outreach-contacts", {
                "legacy_contact_id": item["legacy_contact_id"], "email": item["email"]})
            verified = api(f"/api/contacts/{staged['contact_id']}/verify", {
                "check_mx": True, "reason": "澜晶候选联系人准备：仅格式与MX核验，历史职务和任职待核实"})
            result["verified"].append({"customer_id": item["customer_id"], "contact_id": staged["contact_id"],
                "created": staged["created"], **verified["result"]})
        result["completed"] = True
    finally:
        (backup / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(json.dumps(prepare(args.apply), ensure_ascii=False, indent=2))
