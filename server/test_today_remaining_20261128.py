"""Synthetic regression: no real business actions or provider calls."""
import json
import unittest
from unittest.mock import patch
import httpx
import sales_auth_context as AUTH
import ai_reply_clarification_service as CL
import test_multi_sales_original_ui_contract as UI
import test_multi_sales_native_gateway_e2e_m640 as E2E

class EmployeeClarificationTests(unittest.TestCase):
    def test_scoped_read_and_answer(self):
        f=UI.OriginalUIContractTests("test_canonical_alex_html_and_javascript_bytes_not_copied")
        f.setUp();self.addCleanup(f.doCleanups)
        c=f.conn
        for account,uid in (("MAIL-A","usr_alex"),("MAIL-I","usr_fake_iris")):
            c.execute("""INSERT INTO channel_accounts(id,company_id,channel,address_normalized,verification_status,enabled)
                VALUES(?,'LANJING','email',?,'verified',1)""",(account,account+"@example.test"))
            c.execute("""INSERT INTO user_channel_bindings(user_id,account_id,permission,is_default,active)
                VALUES(?,?,'owner',1,1)""",(uid,account))
        for n,cid,mail in (("A","CUS-FAKE","MAIL-A"),("I","CUS-IRIS","MAIL-I"),
                           ("CROSS","CUS-IRIS","MAIL-A"),("UNBOUND","CUS-IRIS",None)):
            iid="INB-"+n
            c.execute("""INSERT INTO email_inbound(id,customer_id,mailbox_account_id,imap_folder,imap_uid,
                kind,match_status,subject,body_text,from_addr)
                VALUES(?,?,?,'INBOX',?,'reply','applied',?,'Synthetic question','sender@example.test')""",
                (iid,cid,mail,n,n))
            row=dict(c.execute("SELECT * FROM email_inbound WHERE id=?",(iid,)).fetchone())
            questions=[{"id":"q1","question":"Can we confirm this product?","why_required":"Synthetic material fact","answer_type":"yes_no_text"}]
            c.execute("""INSERT INTO ai_reply_clarifications(id,inbound_id,customer_id,round,source_hash,
                questions_json,state,created_at,updated_at) VALUES(?,?,?,1,?,?,'pending','2026-11-28','2026-11-28')""",
                ("AIQ-"+n,iid,cid,CL.source_hash(row),json.dumps(questions)))
        c.commit()
        path="/api/ai-reply/clarifications"
        for uid,expected in (("usr_fake_iris","AIQ-I"),("usr_alex","AIQ-A")):
            r=f.get(path,uid=uid);self.assertEqual(r.status_code,200,r.text)
            self.assertEqual([x["id"] for x in r.json()["items"]],[expected])
            self.assertEqual(r.json()["counts"]["pending"],1)
        def answer(q):
            p=path+"/"+q+"/answer"
            b=json.dumps({"answers":[{"id":"q1","answer":"unknown","note":""}]}).encode()
            return f.client.post(p,content=b,headers={**AUTH.make_headers("POST",p,b,"usr_fake_iris",UI.SIGNING_KEY),"content-type":"application/json"})
        for q in ("AIQ-A","AIQ-CROSS","AIQ-UNBOUND"):self.assertEqual(answer(q).status_code,404)
        r=answer("AIQ-I");self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(c.execute("SELECT state FROM ai_reply_clarifications WHERE id='AIQ-I'").fetchone()[0],"answered")
        self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

class GatewaySignatureTests(unittest.TestCase):
    def test_fresh_signature_on_internal_read_retry_only(self):
        f=E2E.NativeEndToEndTests("test_two_accounts_one_4181_and_4180_same_business_db")
        f.setUp();self.addCleanup(f.doCleanups)
        self.assertEqual(f.login(f.alex,"alexli","fictional-alex").status_code,303)
        import auth_gateway as G
        from fastapi.testclient import TestClient
        calls=[]
        async def proxy(req):
            target=req.url.raw_path.decode()
            self.assertEqual(AUTH.verify_headers(req.method,target,req.content,req.headers,E2E.SECRET),"usr_alex")
            calls.append((req.method,req.headers[AUTH.HDR_TIME]))
            if len(calls)==1 or req.method=="POST":
                return httpx.Response(401,json={"detail":"Invalid employee signature"})
            return httpx.Response(200,json={"ok":True})
        gw=G.create_app(username="alexli",password="fictional-alex",session_secret=E2E.SECRET,
            multi_user=True,users_db_path=str(f.fixture.path),
            upstream_base_url="http://127.0.0.1:4180",upstream_transport=httpx.MockTransport(proxy),
            user_password_resolver=lambda u:"fictional-alex")
        with TestClient(gw,base_url="https://synthetic.local") as client:
            self.assertEqual(f.login(client,"alexli","fictional-alex").status_code,303)
            real=AUTH.make_headers
            forward=[]
            def capture(*args,**kwargs):
                # Backend verification recomputes using an explicit timestamp.
                if "timestamp" not in kwargs:forward.append(args[0])
                return real(*args,**kwargs)
            with patch.object(AUTH,"make_headers",side_effect=capture):
                self.assertEqual(client.get("/api/today/owner-work").status_code,200)
                self.assertEqual(client.post("/api/fake-write",json={}).status_code,401)
            self.assertEqual(forward,["GET","GET","POST"])
            self.assertEqual([x[0] for x in calls],["GET","GET","POST"])
