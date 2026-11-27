import unittest
import prospect_nrk_provider as P


class NrkProviderTests(unittest.TestCase):
    def test_extract_member_and_fix_bad_double_scheme(self):
        h='''<a href="https://www.acodeq.nl">Acodeq Kunststoffen Industrie B.V.</a>
        <a href="https://http://www.allfo.nl/">Allfo Nederland B.V.</a>
        <a href="/internal">Internal</a>'''
        rows=P.extract_page(h)
        self.assertEqual(rows[0]["company_name"],"Acodeq Kunststoffen Industrie B.V.")
        self.assertEqual(rows[1]["website"],"https://www.allfo.nl/")

    def test_machinery_and_supplier_names_are_deprioritized(self):
        self.assertLess(P.buyer_score({"company_name":"Arburg B.V.","website":"https://arburg.test"}),0)
        self.assertLess(P.buyer_score({"company_name":"Azelis Netherlands BV","website":"https://azelis.test"}),0)

    def test_processor_name_gets_positive_score(self):
        self.assertGreater(P.buyer_score({"company_name":"Betech Injection Moulding B.V.","website":"https://betech.test"}),1)

    def test_verified_machinery_site_is_negative(self):
        resolution={"status":"verified","resolution":{"website":"https://machines.test/"}}
        def research(*_a,**_k):
            return {"combined_text":"We manufacture injection molding machines for plastics processors.","company_type":"manufacturer"}
        role=P.verified_site_buyer_role(resolution,research)
        self.assertEqual(role["fit"],"unknown")
        self.assertTrue(role["negative_nonbuyer"])


if __name__=="__main__":
    unittest.main()
