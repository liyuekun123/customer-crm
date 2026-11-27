import unittest
import prospect_contact_service as PCS

class RoleClassificationTests(unittest.TestCase):
    def test_all_role_classes(self):
        cases={
          'Procurement Manager':'procurement','Purchasing Officer':'procurement','Strategic Sourcing Lead':'procurement',
          'Supply Chain Manager':'supply_chain','R&D Manager':'rd','Research and Development Head':'rd',
          'Technical Manager':'technical','Product Manager':'product','Commercial Manager':'commercial',
          'Export Sales Manager':'sales_referral','Managing Director':'management','Owner':'management',
        }
        for title,want in cases.items():
            with self.subTest(title=title): self.assertEqual(PCS.classify_role(title)['role_type'],want)
        self.assertEqual(PCS.classify_role(email='info@example.com')['role_type'],'general')
        self.assertEqual(PCS.classify_role('Chemist')['role_type'],'unknown')
    def test_procurement_wins_mixed_title_and_sales_never_becomes_procurement(self):
        self.assertEqual(PCS.classify_role('Procurement and Export Sales Manager')['role_type'],'procurement')
        self.assertEqual(PCS.classify_role('Export Sales Director')['role_type'],'sales_referral')
    def test_department_mailbox_without_fake_name(self):
        r=PCS.classify_role(email='purchasing@example.com')
        self.assertEqual(r['role_type'],'procurement'); self.assertIn('mailbox',r['reason'])

class ContactConfidenceTests(unittest.TestCase):
    def test_official_named_procurement_can_verify(self):
        r=PCS.evaluate_contact({'name':'Alice Nguyen','job_title':'Procurement Manager','email':'alice@example.com','source_type':'company_contact_page'},'example.com')
        self.assertEqual(r['role_type'],'procurement'); self.assertEqual(r['verification_status'],'verified')
        self.assertGreaterEqual(r['confidence'],.8); self.assertIn('official_company_source',r['verification_signals'])
    def test_official_procurement_mailbox_can_verify_without_name(self):
        r=PCS.evaluate_contact({'email':'procurement@example.com','source_type':'company_contact_page'},'example.com')
        self.assertEqual(r['role_type'],'procurement'); self.assertEqual(r['verification_status'],'verified')
    def test_general_official_email_is_likely_not_verified(self):
        r=PCS.evaluate_contact({'email':'info@example.com','source_type':'company_contact_page'},'example.com')
        self.assertEqual(r['role_type'],'general'); self.assertEqual(r['verification_status'],'likely')
    def test_third_party_stays_discovered(self):
        r=PCS.evaluate_contact({'name':'Alice','job_title':'Procurement Manager','email':'alice@example.com','source_type':'public_directory'},'example.com')
        self.assertEqual(r['verification_status'],'discovered'); self.assertLess(r['confidence'],.8)
    def test_phone_is_not_whatsapp_and_explicit_whatsapp_adds_signal(self):
        plain=PCS.evaluate_contact({'phone':'+84 912 345 678','source_type':'company_contact_page'},'example.com')
        wa=PCS.evaluate_contact({'phone':'+84 912 345 678','whatsapp':'+84 912 345 678','source_type':'company_contact_page'},'example.com')
        self.assertNotIn('explicit_whatsapp',plain['verification_signals']); self.assertIn('explicit_whatsapp',wa['verification_signals'])
    def test_linkedin_is_only_public_url_signal(self):
        r=PCS.evaluate_contact({'linkedin':'https://linkedin.com/in/alice','source_type':'company_team_page'},'example.com')
        self.assertIn('public_linkedin_url',r['verification_signals']); self.assertNotEqual(r['verification_status'],'verified')
    def test_manual_terminal_status_is_preserved(self):
        for status in ('accepted','rejected','stale'):
            r=PCS.evaluate_contact({'name':'Alice','job_title':'Procurement Manager','email':'alice@example.com','source_type':'company_contact_page'},'example.com',current_status=status)
            self.assertEqual(r['verification_status'],status)

if __name__=='__main__': unittest.main()
