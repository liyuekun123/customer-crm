"""Read-only audit of identity and greeting quality; no research, provider or sends."""
import argparse, collections, json, re, sqlite3, sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"server"))
import contact_identity_policy as I
from urllib.parse import urlsplit

def host(url):
    return (urlsplit(url if "://" in url else "https://"+url).hostname or "").lower().removeprefix("www.")
def domain_matches(a,b):
    return bool(a and b and (a==b or a.endswith("."+b) or b.endswith("."+a)))
def evidence(row):
    source=str(row.get("source") or "")
    notes=str(row.get("notes") or "")
    if "官网" not in source and "Prospect Discovery / company_" not in source:return None
    urls=re.findall(r'https?://[^\s；，<>]+',source+" "+notes)
    url=next((u for u in urls if domain_matches(host(u),host(row.get("domain") or ""))),None)
    if not url:return None
    m=re.search(r"(?:页面摘录：|Source excerpt: )(.*?)(?:\n| / Prospect confidence:|$)",notes)
    if not m:return None
    return {"url":url,"excerpt":m.group(1)[:500]}
def run(db):
    c=sqlite3.connect(db.resolve().as_uri()+"?mode=ro",uri=True);c.row_factory=sqlite3.Row
    counts=collections.Counter(); batches=[]; proposals=[]; unresolved=[]; types=[]; byid={}
    cursor=c.execute("SELECT c.*,cu.name company,cu.domain FROM contacts c JOIN customers cu ON cu.id=c.customer_id ORDER BY c.id")
    while True:
        rows=cursor.fetchmany(100)
        if not rows:break
        n=collections.Counter()
        for raw in rows:
            row=dict(raw);byid[row["id"]]=row
            n["contacts"]+=1
            email=row.get("email")
            if not email:continue
            blank=not str(row.get("name") or "").strip()
            if blank:n["missing_name"]+=1
            kind=I.mailbox_kind(email,row.get("name"))
            if kind!=row.get("email_type"):
                types.append({"contact_id":row["id"],"old_type":row.get("email_type"),"suggested_type":kind,"email":email})
            ev=evidence(row)
            match=I.literal_identity(email,ev["excerpt"]) if ev else {}
            if blank:
                n["missing_"+kind]+=1
                if ev:n["official_excerpt"]+=1
                if match:n["literal_name_recovered"]+=1
                elif kind=="unknown":
                    unresolved.append({"contact_id":row["id"],"email":email,"company":row["company"],"official_source":ev["url"] if ev else None})
            if match and (blank or str(row["name"]).casefold()!=match["name"].casefold() or not row.get("role") or row.get("email_type")!="named"):
                proposals.append({"contact_id":row["id"],"customer_id":row["customer_id"],"company":row["company"],"email":email,"old_name":row.get("name"),"old_role":row.get("role"),"old_type":row.get("email_type"),"printed_identity":match,"evidence":ev,"status":"review_conflict" if not blank and str(row["name"]).casefold()!=match["name"].casefold() else "evidence_candidate"})
        counts.update(n);batches.append({"first":rows[0]["id"],"last":rows[-1]["id"],**n})
    drafts=[]
    for e in c.execute("SELECT id,contact_id,to_addr,body_text,review_held_at,status FROM email_outbox WHERE status IN ('draft','awaiting_approval') ORDER BY id"):
        counts["pending_drafts"]+=1
        row=byid.get(e["contact_id"],{})
        contact={**row,"email":e["to_addr"]} if row.get("email")==e["to_addr"] else {"email":e["to_addr"]}
        first=next((x.strip() for x in str(e["body_text"] or "").splitlines() if x.strip()),"")
        if re.search(r"^(?:dear|hello|hi)\b[^,]*\bteam\b",first,re.I):counts["team_greetings"]+=1
        note=I.review_greeting(contact,e["body_text"])
        if note:
            ev=evidence(row)
            m=I.literal_identity(e["to_addr"],ev["excerpt"]) if ev and row.get("email")==e["to_addr"] else {}
            drafts.append({"email_id":e["id"],"recipient":e["to_addr"],"contact_id":e["contact_id"],"held":bool(e["review_held_at"]),"first_line":first,"note":note,"recorded_name":row.get("name"),"printed_identity":m,"evidence":ev})
    counts["greeting_review_candidates"]=len(drafts);counts["identity_evidence_candidates"]=len(proposals);counts["type_review_candidates"]=len(types)
    c.close()
    return {"counts":dict(counts),"batches":batches,"identity_evidence_candidates":proposals,"unresolved_identity":unresolved,"mailbox_type_candidates":types,"greeting_review_candidates":drafts,"read_only":True}
if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--db",type=Path,required=True);p.add_argument("--out",type=Path,required=True);a=p.parse_args()
    result=run(a.db)
    a.out.parent.mkdir(parents=True,exist_ok=True);a.out.write_text(json.dumps(result,ensure_ascii=False,indent=2))
    print(json.dumps(result["counts"],ensure_ascii=False))
    print("batches",len(result["batches"]))
    for x in result["greeting_review_candidates"]:
        print(x["email_id"],x["recipient"],x["recorded_name"],x["printed_identity"],"held" if x["held"] else "pending",x["note"])
