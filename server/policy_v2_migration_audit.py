"""CLI for P2-03 read-only migration audit."""
import argparse,json
from db import get_conn
from customer_followup_policy_v2_migration_audit import audit_all,audit_customer
def main():
    p=argparse.ArgumentParser(); p.add_argument("--customer-id"); p.add_argument("--limit",type=int,default=2000); p.add_argument("--summary-only",action="store_true"); a=p.parse_args()
    c=get_conn()
    try:
        out=audit_customer(c,a.customer_id) if a.customer_id else audit_all(c,limit=a.limit)
        if a.summary_only and "items" in out: out={k:v for k,v in out.items() if k!="items"}
        print(json.dumps(out,ensure_ascii=False,indent=2,default=str))
    finally:c.close()
if __name__=="__main__":main()
