import unittest
import prospect_unionplast_provider as P


class UnionplastProviderTests(unittest.TestCase):
    def test_extract_unionplast_transformer_card(self):
        h='''<div class="br-element hubspot-post company-post">
        <span class="tag-label"><i></i> Unionplast</span>
        <span class="tag-label"><i></i> Trasformatore</span>
        <h3 class="hubspot-post-title"><span>ALPAK SRL<small>Associato dal 2010</small></span></h3>
        <a href="https://example.test/alpak/" title="Vai alla scheda">Vai alla scheda</a></div>'''
        row=P.extract_cards(h)[0]
        self.assertEqual(row["company_name"],"ALPAK SRL")
        self.assertEqual(row["category"],"Trasformatore")

    def test_profile_extracts_structured_contacts_and_activity(self):
        h='''<a itemprop="telephone" href="tel:+390123">x</a>
        <a itemprop="email" href="mailto:info@alpak.it">x</a>
        <a itemprop="url" href="//www.alpak.it">x</a>
        <span itemprop="addressRegion">PUGLIA</span>
        <p class="company-activity mx-3">FILM BARRIERA FLESSIBILI PER IL SOTTOVUOTO</p>'''
        x=P.parse_profile(h)
        self.assertEqual(x["website"],"https://www.alpak.it")
        self.assertEqual(x["email"],"info@alpak.it")
        self.assertEqual(x["phone"],"+390123")
        self.assertIn("FILM BARRIERA",x["activity"])

    def test_downstream_transformer_is_buyer_icp_not_purchase_claim(self):
        row={"category":"Trasformatore","activity":"IMBALLAGGI E FILM PLASTICI","website":"https://x.test"}
        role=P.directory_buyer_role(row)
        self.assertEqual(role["fit"],"target_buyer")
        self.assertIn("purchase remains unverified",role["reason"])

    def test_machinery_only_profile_is_rejected(self):
        row={"category":"Trasformatore","activity":"MACCHINE E IMPIANTI","website":"https://x.test"}
        self.assertLess(P.profile_score(row),0)


if __name__=="__main__":
    unittest.main()
