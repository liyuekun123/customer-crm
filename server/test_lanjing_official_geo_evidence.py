"""Synthetic first-party address evidence for country and local IANA time."""
import unittest
import lanjing_official_geo_evidence as GEO


class OfficialGeoEvidenceTests(unittest.TestCase):
    def site(self,*texts,host="https://fake-mb.com"):
        return {"pages":[{"url":host+"/contact",
                          "text":t} for t in texts]}

    def test_single_country_with_explicit_office_address(self):
        v=GEO.infer_verified_office_geo("https://fake-mb.com/",
             self.site("Fake MB Ltd\nRegistered office: Via Example 25, Milan, Italy"))
        self.assertEqual((v["country"],v["tz"]),("意大利","Europe/Rome"))
        self.assertEqual(v["evidence_kind"],
                         "verified_first_party_office_address")

    def test_us_requires_state_and_does_not_assume_new_york(self):
        unzoned=GEO.infer_verified_office_geo("https://fake-mb.com/",
             self.site("Fake MB Ltd\nAddress: United States"))
        self.assertEqual(unzoned["country"],"美国")
        self.assertIsNone(unzoned["tz"])  # country yes, local send NOT allowed
        texas=GEO.infer_verified_office_geo("https://fake-mb.com/",
             self.site("Address: 24 Industrial Park, Houston, Texas 77001, USA"))
        self.assertEqual((texas["country"],texas["tz"]),
                         ("美国","America/Chicago"))

    def test_uae_country_single_zone(self):
        a=GEO.infer_verified_office_geo("https://fake-mb.com/",
             self.site("Contact\nOffice Address: Jebel Ali Free Zone, Dubai, "
                       "United Arab Emirates"))
        self.assertEqual((a["country"],a["tz"]),("阿联酋","Asia/Dubai"))

    def test_multiple_offices_or_third_party_page_do_not_infer(self):
        both=self.site("Registered Office: Stockholm, Sweden",
                       "Registered Office: Milan, Italy")
        self.assertIsNone(GEO.infer_verified_office_geo(
            "https://fake-mb.com/",both))
        other={"pages":[{"url":"https://unrelated-company.com/contact",
                          "text":"Address: Paris, France"}]}
        self.assertIsNone(GEO.infer_verified_office_geo(
            "https://fake-mb.com/",other))

    def test_countries_in_marketing_copy_are_not_office_addresses(self):
        self.assertIsNone(GEO.infer_verified_office_geo(
            "https://fake-mb.com/",self.site(
                "Products shipped to Sweden, Italy, India and USA.")))


if __name__ == "__main__":
    unittest.main()
