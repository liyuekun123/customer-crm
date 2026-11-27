import unittest
import prospect_mpma_directory_provider as P

HTML="""<a href="/members/polymer-link-color-additives-sdn-bhd">Polymer Link Color & Additives Sdn Bhd</a>
<a href="/members/thong-eik-masterbatch-industries-sdn-bhd">Thong Eik Masterbatch Industries Sdn Bhd</a>
<a href="/members/prima-automation-sdn-bhd">Prima Automation Sdn Bhd</a>
<a href="/members/bina-plastic-industries-sdn-bhd">Bina Plastic Industries Sdn Bhd</a>"""

class MPMAProviderTests(unittest.TestCase):
    def test_extracts_member_links(self):
        rows=P.extract_member_links(HTML,"https://www.plasticsdirectory.org.my/all-members")
        self.assertEqual(len(rows),4)
        self.assertIn("/members/polymer-link",rows[0]["profile_url"])

    def test_prefilter_excludes_nonbuyer(self):
        def fetch(url):
            if "members-by-" in url: return HTML
            if "thong-eik" in url: return '<div class="flexi value field_products-manufactured-business-line">Additives, Compounds, Masterbatches, Stabilisers</div>'
            if "polymer-link" in url: return '<div class="flexi value field_products-manufactured-business-line">Additives, Masterbatches</div>'
            if "bina-plastic" in url: return '<div class="flexi value field_products-manufactured-business-line">Plastic Products</div>'
            return '<nav>Masterbatches Additives Compounds</nav>'
        out=P.recover_source({"entry_url":"https://x"},fetcher=fetch,
            search_fn=lambda q,limit:[],research_fn=lambda w,p:{"pages":[],"combined_text":"","emails":[]})
        names=[x["company_name"] for x in out["identities"]]
        self.assertNotIn("Prima Automation Sdn Bhd",names)
        self.assertTrue(any("Masterbatch" in x for x in names))

    def test_navigation_terms_do_not_score(self):
        self.assertEqual(P.profile_buyer_score("<nav>Masterbatches Additives Compounds Stabilisers</nav>"),0)

    def test_profile_buyer_role_uses_existing_classifier(self):
        downstream='<div class="flexi value field_products-manufactured-business-line">Masterbatches, Compounds</div>'
        peer='<div class="flexi value field_products-manufactured-business-line">Manufacturer of polymer additives, antioxidants, flame retardants</div>'
        self.assertEqual(P.profile_buyer_role(downstream)["fit"],"target_buyer")
        self.assertEqual(P.profile_buyer_role(peer)["fit"],"supplier_peer")

    def test_verified_site_role_can_demote_supplier_peer(self):
        resolution={"status":"verified","resolution":{"website":"https://peer.example"}}
        def research(website,products,max_pages=3):
            return {"combined_text":"We are a manufacturer of polymer additives and antioxidants.","company_type":"manufacturer"}
        self.assertEqual(P.verified_site_buyer_role(resolution,research)["fit"],"supplier_peer")

if __name__=="__main__": unittest.main()
