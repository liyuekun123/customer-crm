"""Synthetic engineering regression; no real contacts, public pages or paid AI."""
import os,ssl,unittest,datetime as dt
from unittest.mock import patch,Mock
import shared_business_transport as T
import shared_business_evidence as E
import prospect_website_research as W
import lanjing_intake_dependency_recovery as D
import lanjing_intake_progress_service as P
import lanjing_intake_research_service as R
import test_lanjing_intake_dependency_recovery as FIX
import db

class TransportTests(unittest.TestCase):
    def test_nonpublic_dns_and_cross_host_block_before_connection(self):
        with self.assertRaisesRegex(ValueError,"nonpublic"):
            T.fetch("https://company.example/",resolver=lambda h:["192.168.0.1"],connection=lambda *a:self.fail("private connection"))
        for url in ("http://company.example/","https://user@company.example/","https://127.0.0.1/","https://company.example:444/"):
            with self.assertRaises(ValueError):T.validated_url(url)
        with self.assertRaises(ValueError):T.validated_url("https://other.example/","https://company.example/")
    def test_fakeip_needs_two_agreed_public_dns_answers(self):
        fake=[(2,1,6,"",("198.18.1.2",443))]
        with patch.object(T.socket,"getaddrinfo",return_value=fake),patch("prospect_source_identity_resolver._double_doh_card_public_ips",return_value=["8.8.8.8"]) as doh:
            self.assertEqual(T._resolve.__wrapped__("company.example",0),("8.8.8.8",))
            doh.assert_called_once_with("company.example")
        with patch.object(T.socket,"getaddrinfo",return_value=fake),patch("prospect_source_identity_resolver._double_doh_card_public_ips",return_value=["127.0.0.1"]):
            with self.assertRaises(ValueError):T._resolve.__wrapped__("company.example",0)
        with patch.object(T.socket,"getaddrinfo",return_value=fake+[(2,1,6,"",("192.168.1.2",443))]),patch("prospect_source_identity_resolver._double_doh_card_public_ips") as doh:
            with self.assertRaises(ValueError):T._resolve.__wrapped__("company.example",0)
            doh.assert_not_called()
    def test_certificate_failure_is_not_retried_insecurely(self):
        c=Mock()
        c.getresponse.side_effect=ssl.SSLCertVerificationError("certificate verify failed")
        factory=Mock(return_value=c)
        with self.assertRaises(ssl.SSLCertVerificationError):
            T.fetch("https://company.example/",resolver=lambda h:["8.8.8.8","1.1.1.1"],connection=factory)
        factory.assert_called_once();c.close.assert_called_once()
    def test_pin_and_retry_second_ip_and_no_offsite_redirect(self):
        bad=Mock();bad.getresponse.side_effect=ssl.SSLEOFError("eof")
        good=Mock();r=good.getresponse.return_value;r.status=200
        r.getheader.side_effect=lambda k:{"Content-Type":"text/html; charset=utf-8"}.get(k)
        r.read.return_value=b"<html>original</html>"
        f=Mock(side_effect=[bad,good])
        self.assertEqual(T.fetch("https://company.example/",resolver=lambda h:["8.8.8.8","1.1.1.1"],connection=f),"<html>original</html>")
        self.assertEqual(f.call_count,2)
        c=Mock();r=c.getresponse.return_value;r.status=302;r.getheader.return_value="https://wrong.example/"
        f=Mock(return_value=c)
        with self.assertRaisesRegex(ValueError,"cross_company"):
            T.fetch("https://company.example/",resolver=lambda h:["8.8.8.8"],connection=f)
        f.assert_called_once()
    def test_normal_research_recovers_tls_with_same_shared_engine(self):
        html="<html><h1>Synthetic Polymer</h1>Produces plastic films</html>"
        with patch.dict(os.environ,{"CRM_SHARED_EVIDENCE_RECOVERY_V1":"1"}),patch.object(W,"_default_fetch",side_effect=ssl.SSLEOFError("eof")) as normal,patch.object(T,"fetch",return_value=html) as pinned:
            r=W.research_website("https://synthetic.example",[],max_pages=1)
        self.assertEqual(len(r["pages"]),1)
        normal.assert_called_once();pinned.assert_called_once()
    def test_shared_website_recovery_uses_https_and_www(self):
        seen=[]
        def fake(url):
            seen.append(url)
            if "www." not in url:raise ssl.SSLEOFError("eof")
            return "<html><h1>Synthetic Polymer</h1>Manufacturer of masterbatches</html>"
        with patch.dict(os.environ,{"CRM_SHARED_EVIDENCE_RECOVERY_V1":"1"}),patch.object(T,"fetch",side_effect=fake):
            r=W.research_website("http://synthetic.example",[],max_pages=1,recovery_transport=True)
        self.assertEqual(seen,["https://synthetic.example/","https://www.synthetic.example/"])
        self.assertEqual(len(r["pages"]),1)
        self.assertEqual(r["errors"][0]["error_class"],"tls")

class EvidenceTests(unittest.TestCase):
    setUp=FIX.IntakeDependencies.setUp
    def set_sources(self):
        flag=patch.dict(os.environ,{"CRM_SHARED_EVIDENCE_RECOVERY_V1":"1"})
        flag.start();self.addCleanup(flag.stop)
        for sid,typ,host in (("SRC-A","association","association.example"),("SRC-B","exhibition","expo.example"),("SRC-C","government","gov.example")):
            self.c.execute("""INSERT INTO discovery_source_registry(id,source_name,source_type,provider_type,country,entry_url,is_enabled,is_public,source_only)
                 VALUES(?,?,?,?,?,?,1,1,1)""",(sid,sid,typ,"directory","Turkey","https://"+host+"/members"))
        self.c.commit()
    def customer(self):return dict(self.c.execute("SELECT * FROM customers WHERE id=?",(self.cid,)).fetchone())
    def pages(self,*,name=None,domain=None):
        c=self.customer();name=name or c["name"];domain=domain or c["domain"] or "synthetic-film-polymer.com"
        return {u: '<html><h1>'+name+'</h1><p>'+name+' in Turkey. '+sentence+'.</p><a href="https://'+domain+'/">Company website</a></html>'
                for u,sentence in (("https://association.example/profile/synthetic","Manufactures plastic films"),("https://expo.example/exhibitors/synthetic","Produces polyethylene films for packaging"))}
    def collect(self,pages):
        return E.collect(self.c,self.customer(),searcher=lambda *a,**k:[{"url":url,"title":"untrusted search summary"} for url in pages],fetcher=lambda url:pages[url])
    def test_two_independent_originals_admit_business_not_mailbox_or_purchase(self):
        self.set_sources()
        p=self.collect(self.pages())
        self.assertTrue(p["ready"],p)
        self.assertEqual(p["categories"],["plastic_processing"])
        self.assertEqual(p["publisher_count"],2)
        self.assertFalse(p["purchase_proven"]);self.assertFalse(p["contact_proven"])
        E.record(self.c,self.customer(),p)
        self.assertTrue(E.stored(self.c,self.customer())["ready"])
        self.c.execute("UPDATE crm_intake_trial_jobs SET stage='category_evidence_waiting',last_error='insufficient_verified_business_category',next_attempt_at='2000-01-01' WHERE customer_id=?",(self.cid,))
        self.c.execute("UPDATE crm_intake_research_jobs SET status='needs_human',result_json='{}' WHERE customer_id=?",(self.cid,))
        progress=P.project(self.c,self.cid)
        self.assertTrue(all(s["done"] for s in progress["stages"][:3]),progress)
        self.assertEqual(progress["business_evidence_basis"],"independent_original_profiles")
        self.assertEqual(D.reconcile_business(self.c)["resumed"],1)
        self.assertEqual(self.c.execute("SELECT excluded FROM customers WHERE id=?",(self.cid,)).fetchone()[0],1)
        self.assertEqual(self.c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
        cached=E.collect(self.c,self.customer(),searcher=lambda *a,**k:self.fail("cached originals need no new search"),fetcher=lambda u:self.fail("cached originals need no fetch"))
        self.assertTrue(cached["ready"]);self.assertEqual(cached["reused_source_count"],2)
        self.c.execute("UPDATE discovery_source_registry SET is_enabled=0 WHERE id='SRC-B'")
        self.assertFalse(E.stored(self.c,self.customer())["ready"])
    def test_search_snippet_wrong_company_and_same_source_fail(self):
        self.set_sources()
        pages=self.pages()
        self.assertFalse(self.collect(dict(list(pages.items())[:1]))["ready"])
        self.assertFalse(self.collect(self.pages(name="Unrelated Polymer Company"))["ready"])
        self.assertFalse(self.collect(self.pages(domain="wrong-company.example"))["ready"])
        pages={"https://association.example/profile/synthetic":next(iter(pages.values())),
               "https://association.example/profile/second":list(pages.values())[1]}
        self.assertFalse(self.collect(pages)["ready"])
        p=self.collect({"https://unregistered.example/profile/1":next(iter(pages.values()))})
        self.assertFalse(p["ready"]);self.assertEqual(p["fetch_calls"],1)
        self.assertEqual(len(p["publisher_review_candidates"]),1)
    def test_government_and_public_company_profile_are_country_bound(self):
        self.set_sources()
        self.c.execute("UPDATE discovery_source_registry SET is_enabled=0 WHERE id LIKE 'SRC-%'")
        pages=self.pages()
        htmls=list(pages.values())
        result=self.collect({"https://registry.gov.tr/company/synthetic":htmls[0],"https://www.linkedin.com/company/synthetic-polymer/about":htmls[1]})
        self.assertTrue(result["ready"],result)
        self.assertFalse(self.collect({"https://registry.gov.in/company/synthetic":htmls[0],"https://www.linkedin.com/in/synthetic":htmls[1]})["ready"])
        self.assertFalse(self.collect({"https://www.linkedin.com/company/synthetic-polymer":htmls[0],"https://www.linkedin.com/company/synthetic-polymer/about":htmls[1]})["ready"])
    def test_identical_syndication_is_not_independent(self):
        self.set_sources();pages=self.pages();html=next(iter(pages.values()))
        self.assertFalse(self.collect({u:html for u in pages})["ready"])
    def test_country_mismatch_and_missing_operations_do_not_pass(self):
        self.set_sources()
        pages={u:v.replace("Turkey","France") for u,v in self.pages().items()}
        self.assertFalse(self.collect(pages)["ready"])
        pages={u:v.replace("Manufactures plastic films","sells machinery").replace("Produces polyethylene films for packaging","sells machinery") for u,v in self.pages().items()}
        self.assertFalse(self.collect(pages)["ready"])
    def test_two_sources_can_resolve_missing_domain_without_official_claim(self):
        self.set_sources()
        self.c.execute("UPDATE customers SET domain=NULL WHERE id=?",(self.cid,))
        self.c.commit()
        result=self.collect(self.pages())
        self.assertFalse(result["ready"]);self.assertEqual(result["domain_candidate"],"synthetic-film-polymer.com")
        self.assertTrue(E.adopt_domain(self.c,self.customer(),result))
        E.record(self.c,self.customer(),E.assess(self.c,self.customer(),result["sources"]))
        self.assertTrue(E.stored(self.c,self.customer())["ready"])
        self.assertEqual(self.c.execute("SELECT excluded FROM customers WHERE id=?",(self.cid,)).fetchone()[0],1)
    def test_actual_intake_worker_retains_failed_website_and_resumes_on_external_originals(self):
        self.set_sources()
        proof=self.collect(self.pages());self.assertTrue(proof["ready"])
        self.c.execute("UPDATE crm_intake_trial_jobs SET stage='category_evidence_waiting',last_error='insufficient_verified_business_category' WHERE customer_id=?",(self.cid,))
        self.c.execute("UPDATE crm_intake_research_jobs SET status='retry',attempts=3,last_error=?,due_at='2000-01-01',result_json='{}' WHERE customer_id=?",(E.QUEUED,self.cid))
        self.c.commit()
        with patch.object(R,"get_conn",side_effect=lambda:db.get_conn(self.path)),patch.object(R.SCOPE,"active_company",return_value="LANJING"),patch.object(R.CONTACT,"research_customer_contacts",return_value={"ok":False,"reason":"no_official_evidence","errors":[{"error":"TLS EOF"}]}),patch.object(E,"collect",return_value=proof):
            out=R.run_once()
        self.assertEqual(out["action"],"independent_business_ready",out)
        self.assertEqual(P.project(self.c,self.cid)["business_evidence_basis"],"independent_original_profiles")
        self.assertEqual(D.reconcile_business(self.c)["resumed"],1)
        self.assertEqual(self.c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
    def test_bounded_queue_is_idempotent_and_keeps_attempts(self):
        self.set_sources()
        self.c.execute("UPDATE crm_intake_trial_jobs SET stage='category_evidence_waiting' WHERE customer_id=?",(self.cid,))
        self.c.execute("UPDATE crm_intake_research_jobs SET status='needs_human',attempts=3,last_error='SSL EOF' WHERE customer_id=?",(self.cid,))
        self.assertEqual(E.queue_intake(self.c),[self.cid])
        self.assertEqual(E.queue_intake(self.c),[])
        r=self.c.execute("SELECT status,attempts,last_error FROM crm_intake_research_jobs WHERE customer_id=?",(self.cid,)).fetchone()
        self.assertEqual(tuple(r),("retry",3,E.QUEUED))
        self.assertEqual(self.c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)


class ProjectionTests(unittest.TestCase):
    def test_independent_originals_survive_first_touch_projection(self):
        import ai_writing_input_projection as I
        proof={"ready":True,"categories":["masterbatch"],"sources":[
            {"source_url":"https://association.example/company","operations":["masterbatch production"]}],
            "purchase_proven":True,"contact_proven":True,"website_verified":True}
        p=I.merge_legacy({"commercial_context_hash":"fixture"},{"independent_business_evidence":proof},lane="first_touch")
        self.assertEqual(p["independent_business_evidence"]["sources"],proof["sources"])
        for k in ("purchase_proven","contact_proven","website_verified"):
            self.assertFalse(p["independent_business_evidence"][k])
        q=I.merge_legacy({"commercial_context_hash":"fixture"},{"independent_business_evidence":{**proof,"ready":False}},lane="first_touch")
        self.assertNotIn("independent_business_evidence",q)
