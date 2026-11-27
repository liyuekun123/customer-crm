import unittest
import prospect_abiplast_provider as P


class AbiplastProviderTests(unittest.TestCase):
    def test_extract_structured_company(self):
        h = """companies: [
        { name: "PACK BRASIL", phone: "(11) 1", email: "sales@pack.test",
          website: "https://pack.test/", catalog: "", city: "Sao Paulo", state: "SP",
          process: ["Extrus\\u00e3o"], segments: ["Embalagens"],
          products: ["Filmes pl\\u00e1sticos"], resins: ["PP","PE"], comercial: [""] },
        ]
                    segments: ["""
        rows = P.extract_companies(h)
        self.assertEqual(rows[0]["company_name"], "PACK BRASIL")
        self.assertIn("Extrusão", rows[0]["process"])
        self.assertIn("PP", rows[0]["resins"])
        self.assertGreaterEqual(P.buyer_score(rows[0]), 7)

    def test_empty_association_like_record_is_not_buyer(self):
        row = {"company_name":"Associação Teste","process":[],"segments":[],"products":[],"resins":[]}
        self.assertLess(P.buyer_score(row), 0)

    def test_structured_processor_is_buyer_icp_not_purchase_claim(self):
        row = {"company_name":"PipeCo","process":["Extrusão"],"segments":["Construção Civil"],
               "products":["Tubos em PVC"],"resins":["PVC"],"website":"https://pipe.test"}
        role = P.directory_buyer_role(row)
        self.assertEqual(role["fit"], "target_buyer")
        self.assertIn("purchase remains unverified", role["reason"])

    def test_verified_machinery_site_blocks_directory_buyer_fallback(self):
        resolution = {"status":"verified","resolution":{"website":"https://machines.test/"}}
        def research(*_a, **_k):
            return {
                "combined_text":"Fabricante de máquinas extrusoras, roscas e cilindros para reciclagem do plástico.",
                "company_type":"manufacturer",
            }
        role = P.verified_site_buyer_role(resolution, research)
        self.assertEqual(role["fit"], "unknown")
        self.assertTrue(role["negative_nonbuyer"])
        self.assertIn("official_site_machinery_nonbuyer", role["signals"])


if __name__ == "__main__":
    unittest.main()
