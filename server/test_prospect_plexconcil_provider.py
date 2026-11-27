import unittest
import prospect_plexconcil_provider as P
class TestPlexconcilProvider(unittest.TestCase):
    def test_extract_and_prefilter(self):
        h='<div class="col-md-6 mb-4"><div><h5>Buyer Films Ltd</h5><table><tr><td>Website</td><td>:</td><td class="boldFont">www.buyer.test</td></tr><tr><td>Panel</td><td>:</td><td class="boldFont">Plastic Films and Sheets</td></tr><tr><td>Category</td><td>:</td><td class="boldFont">Manufacturer Exporter</td></tr></table><a data-email="sales@buyer.test"></a></div></div>'
        rows=P.extract_members(h); self.assertEqual(rows[0]["company_name"],"Buyer Films Ltd"); self.assertGreater(P.buyer_score(rows[0]),0)
    def test_raw_material_peer_not_buyer(self):
        self.assertLessEqual(P.buyer_score({"panel":"Plastic Raw Materials","category":"Manufacturer Exporter"}),0)
        self.assertEqual(P.directory_buyer_role({"panel":"Plastic Raw Materials"})["fit"],"supplier_peer")
    def test_application_ready_official_site_can_establish_buyer_icp(self):
        resolution={"status":"verified","resolution":{"website":"https://buyer.test/"}}
        def research(*_a,**_k):
            return {"combined_text":"Manufacturer of PP woven sacks, FIBC and laminated plastic packaging bags.",
                    "company_type":"manufacturer"}
        role=P.verified_site_buyer_role(resolution,research)
        self.assertEqual(role["fit"],"target_buyer")
        self.assertIn("hq03_application_ready",role["signals"])
if __name__=="__main__": unittest.main()
