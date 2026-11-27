import unittest
import prospect_polyvia_provider as P


class PolyviaProviderTests(unittest.TestCase):
    def test_listing_extract_and_category_gate(self):
        h = '''<div class="views-row"><span class="info-text font-weight-semi-bold">Plasturgiste</span>
        <div class="field--name-name"><div class="field__item">PACK FRANCE</div></div>
        <a class="link stretched-link" href="/fr/entreprise/pack-france">Voir la fiche</a></div>'''
        rows=P.extract_listing(h)
        self.assertEqual(rows[0]["company_name"],"PACK FRANCE")
        self.assertEqual(rows[0]["category"],"Plasturgiste")
        self.assertGreater(P.listing_score(rows[0]),0)

    def test_machinery_category_is_rejected(self):
        row={"company_name":"Machine Co","category":"Fabricant de machines | Mouliste"}
        self.assertLess(P.listing_score(row),0)

    def test_profile_extracts_company_domain_and_phone(self):
        page="<div>04 50 72 46 55 www.maine-peillex.com</div><a>polyvia-solutions.fr</a>"
        out=P.parse_profile(page)
        self.assertEqual(out["website"],"https://maine-peillex.com")
        self.assertEqual(out["phone"],"04 50 72 46 55")

    def test_plasturgiste_is_buyer_icp_not_purchase_claim(self):
        role=P.directory_buyer_role({"category":"Plasturgiste"})
        self.assertEqual(role["fit"],"target_buyer")
        self.assertIn("purchase remains unverified",role["reason"])

    def test_rank_prefers_plasturgiste_over_uncategorized(self):
        good={"company_name":"Z Buyer","category":"Plasturgiste"}
        neutral={"company_name":"A Neutral","category":"Autre"}
        self.assertGreater(P.listing_score(good),P.listing_score(neutral))


if __name__=="__main__":
    unittest.main()
