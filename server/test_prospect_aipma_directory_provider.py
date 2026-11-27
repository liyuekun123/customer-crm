import unittest
import prospect_aipma_directory_provider as P

HTML='''<div class="main_div" data-city="Mumbai" data-state="Maharashtra" data-name="BUYER PLASTICS PVT LTD">
<label>COMPANY: BUYER PLASTICS PVT LTD</label>
<p><strong>EMAIL:</strong> buy@example.com</p>
<p><strong>WEBSITE:</strong> https://buyer.example.com</p>
<p><strong>CATEGORY:</strong> MANUFACTURER</p>
<p><strong>PRODUCTS:</strong></p><table><tbody>
<tr><td>PVC COMPOUNDS</td><td>3904</td></tr><tr><td>PLASTIC PIPES</td><td>3917</td></tr>
</tbody></table></div>'''

class AIPMAProviderTests(unittest.TestCase):
    def test_extract_real_dom_shape(self):
        rows=P.extract_members(HTML,"https://www.aipma.net/members-directory/")
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["company_name"],"BUYER PLASTICS PVT LTD")
        self.assertEqual(rows[0]["category"],"MANUFACTURER")
        self.assertIn("PVC COMPOUNDS",rows[0]["products"])
        self.assertIn("PLASTIC PIPES",rows[0]["products"])
        self.assertGreater(P.buyer_score(rows[0]),0)

    def test_verified_site_role_demotes_additive_supplier(self):
        resolution={"status":"verified","resolution":{"website":"https://peer.example"}}
        def research(website,products,max_pages=3):
            return {"combined_text":"We manufacture polymer additives, antioxidants and stabilizers.",
                    "company_type":"manufacturer"}
        self.assertEqual(P.verified_site_buyer_role(resolution,research)["fit"],"supplier_peer")

    def test_directory_trader_is_distributor(self):
        role=P.directory_buyer_role({"category":"TRADER","source_context_text":"TRADER ADDITIVES RESINS"})
        self.assertEqual(role["fit"],"distributor_buyer")

if __name__=="__main__": unittest.main()
