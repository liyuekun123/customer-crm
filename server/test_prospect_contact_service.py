import os, tempfile, unittest
import db
import prospect_contact_service as PCS

class ProspectContactServiceTests(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix='pcs-',suffix='.db'); os.close(fd); os.unlink(self.path)
        self.conn=db.get_conn(self.path); db.init_db(self.conn); now=db.now_str()
        self.conn.execute("INSERT INTO prospect_candidates(id,company_name,normalized_name,created_at,updated_at) VALUES(?,?,?,?,?)",('PRO-1','Example','example',now,now)); self.conn.commit()
    def tearDown(self):
        self.conn.close(); os.unlink(self.path)
    def test_normalizers(self):
        self.assertEqual(PCS.normalize_email(' MAILTO:Alice@Example.COM?subject=x '),'alice@example.com')
        self.assertEqual(PCS.normalize_phone('+84 (915) 997-102'),'+84915997102')
        self.assertEqual(PCS.normalize_phone('0915 997 102'),'0915997102')
        self.assertEqual(PCS.normalize_linkedin('linkedin.com/in/Alice/?trk=x'),'https://www.linkedin.com/in/Alice')
    def test_phone_does_not_invent_country_and_phone_does_not_become_whatsapp(self):
        c=PCS.normalized_contact({'phone':'0915 997 102'})
        self.assertEqual(c['phone'],'0915997102'); self.assertIsNone(c['whatsapp'])
    def test_same_person_multi_source_merges_missing_channels(self):
        a=PCS.upsert_contact(self.conn,'PRO-1',{'name':'Alice','email':'Alice@Example.com','source_type':'company_team_page','source_url':'https://example.com/team','confidence':.8})
        b=PCS.upsert_contact(self.conn,'PRO-1',{'name':'Alice','email':'mailto:alice@example.com','phone':'+84 912 345 678','source_type':'company_contact_page','source_url':'https://example.com/contact','confidence':.9})
        self.assertEqual(a['id'],b['id']); self.assertEqual(b['phone'],'+84912345678')
        self.assertEqual(self.conn.execute("SELECT count(*) FROM prospect_contacts").fetchone()[0],1)
    def test_gateway_fields_persist_and_do_not_imply_whatsapp(self):
        row=PCS.upsert_contact(self.conn,'PRO-1',{
            'email':'info@example.com','phone':'+1 415 555 0101',
            'source_type':'company_homepage','source_url':'https://example.com',
            'is_gateway':True,'gateway_reason':'official company mobile channel',
        })
        self.assertEqual(row['is_gateway'],1)
        self.assertEqual(row['gateway_reason'],'official company mobile channel')
        self.assertEqual(row['wa_lookup_status'],'not_checked')
        self.assertIsNone(row['whatsapp'])

    def test_generic_mailbox_does_not_merge_two_named_people(self):
        a=PCS.upsert_contact(self.conn,'PRO-1',{'name':'Alice','email':'sales@example.com'})
        b=PCS.upsert_contact(self.conn,'PRO-1',{'name':'Bob','email':'SALES@example.com'})
        self.assertNotEqual(a['id'],b['id'])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM prospect_contacts").fetchone()[0],2)
    def test_upsert_can_upgrade_general_mailbox_role_to_sales_referral(self):
        now=db.now_str()
        self.conn.execute("INSERT INTO prospect_candidates(id,company_name,normalized_name,created_at,updated_at) VALUES('PRO-R','Role Co','role co',?,?)",(now,now))
        self.conn.execute("""INSERT INTO prospect_contacts(id,candidate_id,role_type,email,source_type,confidence,verification_status,created_at,updated_at) VALUES('PCO-R','PRO-R','general','sales@example.com','company_homepage',.6,'likely',?,?)""",(now,now)); self.conn.commit()
        row=PCS.upsert_contact(self.conn,'PRO-R',{'email':'sales@example.com','source_type':'company_homepage','source_url':'https://example.com','confidence':.6,'verification_status':'likely'})
        self.assertEqual(row['role_type'],'sales_referral')

    def test_department_mailbox_role_outranks_adjacent_page_role(self):
        purchase=PCS.classify_role("R&D", email="purchase@sekai.co.th")
        self.assertEqual(purchase["role_type"],"procurement")
        self.assertEqual(purchase["priority"],"P1")
        sale=PCS.classify_role("R&D", email="sale@sekai.co.th")
        self.assertEqual(sale["role_type"],"sales_referral")
        self.assertEqual(sale["priority"],"P3")

    def test_turkish_purchasing_term_classifies_as_procurement(self):
        r=PCS.classify_role("Satınalma")
        self.assertEqual(r["role_type"],"procurement")
        self.assertEqual(r["priority"],"P1")

    def test_spanish_gerente_classifies_as_management(self):
        r=PCS.classify_role("Gerente")
        self.assertEqual(r["role_type"],"management")
        self.assertEqual(r["priority"],"P2")

    def test_spanish_portuguese_general_mailboxes(self):
        self.assertTrue(PCS.is_general_email("contacto@example.com"))
        self.assertTrue(PCS.is_general_email("contato@example.com"))

    def test_official_page_can_prove_cross_domain_general_mailbox_gateway(self):
        r=PCS.evaluate_contact({
            "name":"General Contact",
            "email":"contacto@brandmail.com",
            "source_type":"company_homepage",
            "source_url":"https://example.com/",
            "source_text":"Contact us at contacto@brandmail.com",
        }, company_domain="example.com")
        self.assertTrue(r["is_gateway"])
        self.assertEqual(r["gateway_reason"],"official company general mailbox")

    def test_same_phone_digits_dedupe_with_or_without_explicit_plus(self):
        a=PCS.normalized_contact({'phone':'+91 2066359377'})
        b=PCS.normalized_contact({'phone':'912066359377'})
        self.assertTrue(PCS._same_person(a,b))

    def test_same_linkedin_dedupes(self):
        a=PCS.upsert_contact(self.conn,'PRO-1',{'name':'Alice','linkedin':'https://www.linkedin.com/in/alice/?trk=abc'})
        b=PCS.upsert_contact(self.conn,'PRO-1',{'linkedin':'linkedin.com/in/alice/'})
        self.assertEqual(a['id'],b['id'])
if __name__=='__main__': unittest.main()
