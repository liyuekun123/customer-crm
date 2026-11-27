import unittest
from unittest.mock import patch

import prospect_source_identity_resolver as R


class SourceIdentityResolverTests(unittest.TestCase):
    def test_prior_host_also_in_fresh_search_retains_history_priority(self):
        # A previously rejected company URL may be found again in fresh
        # search. Keep the audited priority when both rows share a host.
        company="Korea ABC Co., Ltd."
        prior="https://korabc.co.kr/"
        rows=[
            {"title":"Korea ABC Co., Ltd.", "description":"Korea ABC materials",
             "url":"https://aaa-chem.co.kr/about","provider":"synthetic"},
            {"title":"Korea ABC Co., Ltd.", "description":"Korea ABC materials",
             "url":"https://korabc.co.kr/company","provider":"synthetic"},
        ]
        visited=[]
        def research(website,products):
            visited.append(website)
            body="Korea ABC corporation" if website==prior else "Other producer"
            return {"pages":[{"url":website,"text":body,
                              "page_type":"homepage"}],
                    "combined_text":body,"emails":[]}
        result=R.resolve_official_site(
            {"company_name":company,
             "prior_weak_search_candidate_urls":[prior]},
            country="South Korea",search_fn=lambda query,limit:rows,
            research_fn=research,site_check_cap=1)
        self.assertEqual(result["status"],"verified",result)
        self.assertEqual(visited,[prior])
        self.assertTrue(result["resolution"]["evidence"]["prior_worker_candidate"])

    def test_country_domain_prior_leads_beat_generic_search_result_sites(self):
        name="Korea ABC Co., Ltd."
        prior="https://korabc.co.kr/"
        rows=[
            {"title":"Korea general encyclopedia",
             "url":"https://en.wikipedia.org/wiki/Korea",
             "description":"History and culture of the country"},
            {"title":"Korea ABC information",
             "url":"https://other-synthetic.example/info",
             "description":"Korea ABC chemical manufacturer"},
        ]
        checked=[]
        def research(url,products):
            checked.append(url)
            text=("Korea ABC industrial materials"
                  if url==prior else "Random unrelated company")
            return {
                "pages":[{"url":url,"page_type":"homepage","text":text}],
                "combined_text":text,"emails":[]}
        result=R.resolve_official_site(
            {"company_name":name,
             "prior_weak_search_candidate_urls":[prior]},
            country="South Korea",search_fn=lambda q,limit:rows,
            research_fn=research)
        self.assertEqual(result["status"],"verified",result)
        self.assertEqual(checked[0],prior)
        self.assertNotIn("https://en.wikipedia.org/",checked)
        self.assertEqual(result["resolution"]["domain"],"korabc.co.kr")

    def test_exact_name_directories_retained_as_non_official_hints(self):
        company="Korea ABC Co., Ltd."
        rows=[
            {"title":"Korea ABC Co Ltd | EMIS Company Profile",
             "url":"https://www.emis.com/php/company-profile/KR/Korea_ABC.html",
             "description":"Korea ABC chemical producer"},
            {"title":"Korea ABC Co Ltd directory",
             "url":"https://www.kompass.com/c/korea-abc-co-ltd/kr00001/",
             "description":"Korea ABC company address"},
            {"title":"Unrelated Germany Company",
             "url":"https://www.emis.com/php/company-profile/DE/other.html",
             "description":"No relation"},
        ]
        result=R.resolve_official_site(
            {"company_name":company},country="South Korea",
            search_fn=lambda q,limit:rows,
            research_fn=lambda url,p:{"pages":[],"combined_text":"","emails":[]})
        self.assertEqual(result["status"],"unresolved")
        hints=result["diagnostics"]["secondary_source_candidates"]
        self.assertGreaterEqual(len(hints),1)
        self.assertTrue(any("emis.com" in h["host"] for h in hints))
        self.assertFalse(any("other" in h["url"] for h in hints))
        self.assertTrue(all(h["verification"]=="search_result_hint_only"
                            for h in hints))
        self.assertEqual(result["diagnostics"]["site_checks"],0)

    def test_safe_source_failure_reports_specific_error_classification(self):
        company="Korea ABC Co., Ltd."
        def reject(url):
            raise ValueError("evidence_dns_resolved_non_public_address")
        result=R.resolve_official_site(
            {"company_name":company,
             "evidence_urls":["https://synthetic-directory.kr/company/abc"]},
            country="South Korea",search_fn=lambda q,limit:[],
            research_fn=lambda url,p:{"pages":[]},
            evidence_fetcher=reject)
        item=result["diagnostics"]["source_evidence"][0]
        self.assertEqual(item["decision"],"source_fetch_failed")
        self.assertEqual(item["error_code"],
                         "evidence_dns_resolved_non_public_address")
        self.assertNotIn("synthetic-directory.kr/company",
                         str(item.get("error_code")))

    def test_country_plus_one_distinctive_brand_can_prove_short_legal_name(self):
        # Country is stripped from the normal identity tokens, so a legal
        # name like "Korea ABC Co Ltd" has only one remaining useful token.
        # The first-party page saying "Korea ABC" still matches as a PHRASE.
        company="Korea ABC Co., Ltd."
        good="Welcome to KOREA ABC — industrial materials. Republic of Korea."
        self.assertEqual(
            R._homepage_name_evidence(company,good),(True,1.0))
        self.assertFalse(R._homepage_name_evidence(
            company,"South Korea produces industrial materials at ABC Ltd")[0])
        self.assertFalse(R._homepage_name_evidence(
            company,"Korea DEF Group supplies chemicals")[0])
        rows=[{"title":"Korea ABC company profile",
               "url":"https://korabc.co.kr/",
               "description":"Korea ABC corporate page","provider":"synthetic"}]
        result=R.resolve_official_site(
            {"company_name":company},country="South Korea",
            search_fn=lambda query,limit:rows,
            research_fn=lambda url,products:{
                "pages":[{"url":url,"text":good,"page_type":"homepage"}],
                "combined_text":good,"emails":[]})
        self.assertEqual(result["status"],"verified",result)
        self.assertEqual(result["resolution"]["domain"],"korabc.co.kr")
        self.assertTrue(result["resolution"]["evidence"]["homepage_match"])

    def test_deep_company_page_is_used_when_same_host_homepage_unreadable(self):
        company="Korea ABC Co., Ltd."
        deep="https://korabc.co.kr/index.php?module=Company&section=About"
        rows=[{"title":"Korea ABC Company - about",
               "url":deep,
               "description":"Company contact and production information",
               "provider":"synthetic"}]
        visited=[]
        def researcher(url,products):
            visited.append(url)
            if url=="https://korabc.co.kr/":
                return {"pages":[],"combined_text":"","emails":[],
                        "errors":[{"url":url,"error":"403"}]}
            return {
                "pages":[{"url":url,"page_type":"homepage",
                          "text":"Korea ABC Co Ltd / corporation"}],
                "combined_text":"Korea ABC Co Ltd / corporation","emails":[]}
        result=R.resolve_official_site(
            {"company_name":company},country="South Korea",
            search_fn=lambda query,limit:rows,research_fn=researcher)
        self.assertEqual(result["status"],"verified",result)
        self.assertEqual(visited,["https://korabc.co.kr/",deep])
        self.assertTrue(any(
            x.get("decision")=="same_host_first_party_detail_recovered"
            for x in result["diagnostics"]["candidate_checks"]))
        self.assertTrue(result["resolution"]["evidence"]["homepage_match"])

    def test_same_host_detail_never_bypasses_foreign_company_country_veto(self):
        company="Korea ABC Co., Ltd."
        deep="https://korabc.jp/about"
        rows=[{"title":"Korea ABC corporate site","url":deep,
               "description":"Korea ABC materials group","provider":"synthetic"}]
        result=R.resolve_official_site(
            {"company_name":company},country="South Korea",
            search_fn=lambda query,limit:rows,
            research_fn=lambda url,products:{
                "pages":[],"combined_text":"","emails":[]
            } if url=="https://korabc.jp/" else {
                "pages":[{"url":url,"page_type":"homepage",
                          "text":"Korea ABC 株式会社 東京都中央区 Japan"}],
                "combined_text":"Korea ABC 株式会社 東京都中央区 Japan",
                "emails":[]})
        self.assertEqual(result["status"],"unresolved")
        self.assertTrue(any(x.get("reason")==
            "official_country_identity_conflict"
            for x in result["diagnostics"]["rejected"]))

    def test_unreadable_deep_page_remains_unverified_even_with_search_title(self):
        company="Korea ABC Co., Ltd."
        deep="https://korabc.co.kr/about"
        rows=[{"title":company,"url":deep,
               "description":"Official company page"}]
        result=R.resolve_official_site(
            {"company_name":company},country="South Korea",
            search_fn=lambda q,limit:rows,
            research_fn=lambda url,products:{
                "pages":[],"combined_text":"","emails":[]})
        self.assertEqual(result["status"],"unresolved")
        self.assertFalse(result.get("resolution"))
        # A title alone cannot make an inaccessible site official.
        self.assertTrue(any(
            r.get("reason")=="official_site_unreadable"
            for r in result["diagnostics"]["rejected"]))

    def test_same_english_name_on_japanese_legal_site_is_not_korean_company(self):
        name="Example Compounding Corporation Ltd"
        fake={
            "pages":[{"url":"https://synthetic-polymer.jp/",
                      "page_type":"homepage","text":
                      "EXAMPLE COMPOUNDING CORP LTD 株式会社 総合化学"},
                     {"url":"https://synthetic-polymer.jp/about",
                      "page_type":"about","text":"東京都千代田区 会社概要"}],
            "combined_text":"EXAMPLE COMPOUNDING CORP LTD 株式会社 "
                            "東京都千代田区 会社概要",
            "emails":["info@synthetic-polymer.jp"],
        }
        rows=[{"url":"https://synthetic-polymer.jp/",
               "title":name,"description":"Company site"}]
        out=R.resolve_official_site(
            {"company_name":name},country="韩国",
            search_fn=lambda q,limit:rows,research_fn=lambda u,p:fake)
        self.assertEqual(out["status"],"unresolved",out)
        checks=out["diagnostics"]["candidate_checks"]
        self.assertEqual(checks[0]["decision"],
                         "first_party_country_identity_conflict")
        self.assertEqual(checks[0]["expected_country"],"KR")
        self.assertEqual(checks[0]["site_country"],"JP")
        self.assertEqual(
            out["diagnostics"]["rejected"][0]["reason"],
            "official_country_identity_conflict")

    def test_foreign_tld_alone_is_not_country_identity_rejection(self):
        name="Example Compounding Corporation Ltd"
        site={
            "pages":[{"url":"https://synthetic-polymer.jp/",
                      "page_type":"homepage",
                      "text":"EXAMPLE COMPOUNDING CORP LTD polymer additives"}],
            "combined_text":"EXAMPLE COMPOUNDING CORP LTD polymer additives",
            "emails":[]}
        rows=[{"url":"https://synthetic-polymer.jp/","title":name,
               "description":"Company site"}]
        out=R.resolve_official_site(
            {"company_name":name},country="South Korea",
            search_fn=lambda q,limit:rows,research_fn=lambda u,p:site)
        self.assertEqual(out["status"],"verified",out)
        self.assertEqual(out["resolution"]["domain"],"synthetic-polymer.jp")

    def test_foreign_owned_site_can_show_korean_subsidiary_evidence(self):
        text=("EXAMPLE COMPOUNDING CORP LTD, Japan-headquartered group "
              "株式会社 Example, 대한민국 경기도 production subsidiary")
        self.assertIsNone(R.official_country_identity_conflict(
            "South Korea","https://synthetic-polymer.jp/",text))
        self.assertIsNotNone(R.official_country_identity_conflict(
            "South Korea","https://synthetic-polymer.jp/",
            "株式会社 Example, 東京都中央区"))

    def test_direct_source_cannot_bypass_foreign_legal_identity_veto(self):
        name="Example Compounding Corporation Ltd"
        candidate={
            "website":"https://synthetic-polymer.jp/",
            "domain":"synthetic-polymer.jp","company_name":name,
            "score":8,"evidence":{"source_type":"submitted_evidence"},
        }
        fake={
            "pages":[{"url":"https://synthetic-polymer.jp/",
                      "page_type":"homepage",
                      "text":name+" 株式会社 東京都中央区"}],
            "combined_text":name+" 株式会社 東京都中央区",
            "emails":[]}
        with patch.object(R,"_resolve_profile_websites",
                          return_value=([candidate],[])):
            out=R.resolve_official_site(
                {"company_name":name},country="South Korea",
                search_fn=lambda q,limit:[],
                research_fn=lambda u,p:fake)
        self.assertEqual(out["status"],"unresolved")
        self.assertEqual(
            out["diagnostics"]["candidate_checks"][0]["decision"],
            "first_party_country_identity_conflict")

    def test_previous_country_conflict_host_is_not_reselected_by_search(self):
        name="Example Compounding Corporation Ltd"
        checked=[]
        rows=[
            {"url":"https://synthetic-polymer.jp/","title":name,
             "description":"Company site"},
            {"url":"https://synthetic-polymer.kr/","title":name,
             "description":"South Korea official company"},
        ]
        def researcher(url,products):
            checked.append(url)
            return {
                "pages":[{"url":url,"page_type":"homepage",
                          "text":name+" 대한민국 경기도"}],
                "combined_text":name+" 대한민국 경기도","emails":[]}
        out=R.resolve_official_site({
            "company_name":name,
            "blocked_country_conflict_hosts":["synthetic-polymer.jp"]},
            country="South Korea",
            search_fn=lambda q,limit:rows,
            research_fn=researcher)
        self.assertEqual(out["status"],"verified")
        self.assertEqual(out["resolution"]["domain"],"synthetic-polymer.kr")
        self.assertEqual(checked,["https://synthetic-polymer.kr/"])
        self.assertTrue(any(
            x["reason"]=="previous_foreign_country_identity_conflict"
            for x in out["diagnostics"]["rejected"]))

    def test_extracts_internal_profile_and_table_company_names(self):
        html = """
          <a href="/company/acme">ACME POLYMERS PVT. LTD.</a>
          <table><tr><td>Country/Region: Thailand BETA MATERIALS CO., LTD.</td></tr></table>
          <a href="/about">About Us</a>
        """
        rows = R.extract_company_identities(
            html, source_url="https://expo.example/exhibitors",
            source_type="exhibition", limit=4,
        )
        names = [x["company_name"] for x in rows]
        self.assertIn("ACME POLYMERS PVT. LTD.", names)
        self.assertTrue(any("BETA MATERIALS" in x for x in names))
        self.assertFalse(any("About Us" in x for x in names))

    def test_extraction_skips_navigation_and_ranks_public_exhibitor_company_data(self):
        html = """
          <a href="/publication">Plastic Sandesh</a>
          <a href="/register">REGISTER TO EXHIBIT</a>
          <script>
          const exhibitors = [
            {"name":"Machine Tools Private Limited","stand":"A1","country":"India"},
            {"name":"Bharti Group of Poly Additives Pvt. Ltd.","stand":"A2","country":"India"},
            {"name":"Blend Colours Private Limited","stand":"A3","country":"India"}
          ];
          </script>
        """
        rows=R.extract_company_identities(
            html,source_url="https://expo.example/exhibitors",
            source_type="exhibition",limit=2
        )
        names=[x["company_name"] for x in rows]
        self.assertEqual(names,[
            "Bharti Group of Poly Additives Pvt. Ltd.",
            "Blend Colours Private Limited",
        ])

    def test_homepage_identity_supports_exact_non_latin_company_names(self):
        self.assertEqual(R._homepage_name_evidence("شركة المثال المحدودة",
                                                   "الموقع الرسمي شركة المثال المحدودة"),
                         (True,1.0))
        self.assertEqual(R._homepage_name_evidence("شركة المثال المحدودة",
                                                    "شركة مختلفة للصناعات"),(False,0.0))

    def test_worker_saved_weak_domain_candidate_is_verified_before_unrelated_new_results(self):
        company="BAO LAN KIM TRADING CO LTD"
        identity={
            "company_name":company,
            "prior_weak_search_candidate_urls":[
                "https://blk.vn/","https://volza.com/company/blk"],
        }
        unrelated=[
            {"title":"BAO LAN KIM TRADING CO LTD - Expo",
             "url":"https://unrelated-expo.vn/","description":
                "Trade show exhibitors BAO LAN KIM TRADING CO LTD","provider":"test"},
        ]
        checked=[]
        def fetch(website,products):
            checked.append(website)
            text=("CÔNG TY TNHH THƯƠNG MẠI BẢO LAN KIM"
                  if website=="https://blk.vn/" else "Trade show expo")
            return {"pages":[{"url":website,"text":text,
                              "page_type":"homepage"}],
                    "combined_text":text,"emails":[]}
        result=R.resolve_official_site(
            identity,country="Vietnam",
            search_fn=lambda q,limit:unrelated,
            research_fn=fetch)
        self.assertEqual(result["status"],"verified")
        self.assertEqual(result["resolution"]["domain"],"blk.vn")
        self.assertEqual(checked,["https://blk.vn/"])
        self.assertTrue(result["resolution"]["evidence"]["homepage_match"])

    def test_old_weak_hint_does_not_bypass_mismatch_or_nonofficial_platform(self):
        identity={"company_name":"BAO LAN KIM TRADING CO LTD",
                  "prior_weak_search_candidate_urls":[
                      "https://www.volza.com/company-profile/blk/",
                      "http://private.test/",
                      "https://blk.vn/"]}
        visited=[]
        def fetch(website,products):
            visited.append(website)
            return {"pages":[{"url":website,
                              "page_type":"homepage","text":"Unrelated importer"}],
                    "combined_text":"Unrelated importer","emails":[]}
        result=R.resolve_official_site(
            identity,country="Vietnam",
            search_fn=lambda q,limit:[],research_fn=fetch)
        self.assertEqual(result["status"],"unresolved")
        self.assertEqual(visited,["https://blk.vn/"])
        self.assertFalse(result.get("resolution"))

    def test_vietnamese_accented_legal_name_and_acronym_beats_directory_title(self):
        """Synthetic SME name: visible Vietnamese company identity is first-party."""
        company="BAO LAN KIM TRADING CO LTD"
        identity={"company_name":company,"source_url":"","profile_url":""}
        checked=[]
        rows=[
            {"title":"BAO LAN KIM TRADING CO LTD | Vietnam expo list",
             "url":"https://expo-fixture.example/",
             "description":"Bảo Lan Kim trading company exhibitor list",
             "provider":"test"},
            {"title":"CÔNG TY TNHH THƯƠNG MẠI BẢO LAN KIM",
             "url":"https://blk.vn/",
             "description":"Plastic additives, rubber and antioxidants",
             "provider":"test"},
        ]
        def research(home,products):
            checked.append(home)
            text=("Welcome to an unrelated expo's exhibitor directory"
                  if "expo-" in home else
                  "CÔNG TY TNHH THƯƠNG MẠI BẢO LAN KIM "
                  "Plastic and rubber antioxidants RIANOX 1010 / 168 "
                  "info@blk.vn")
            return {"pages":[{"url":home,"page_type":"homepage","text":text}],
                    "combined_text":text,
                    "emails":["info@blk.vn"] if "blk.vn" in home else []}
        out=R.resolve_official_site(
            identity,country="Vietnam",
            search_fn=lambda q,limit:rows,research_fn=research)
        self.assertEqual(out["status"],"verified")
        self.assertEqual(out["resolution"]["domain"],"blk.vn")
        self.assertTrue(out["resolution"]["evidence"]["homepage_match"])
        self.assertEqual(checked[0],"https://blk.vn/")
        self.assertTrue(R._name_evidence(company,"Bảo Lan Kim - công ty")[0])
        self.assertTrue(R._homepage_name_evidence(company,
            "Công ty TNHH Thương Mại Bảo Lan Kim")[0])

    def test_brand_initials_only_allow_homepage_check_not_automatic_verified_domain(self):
        company="BAO LAN KIM TRADING CO LTD"
        rows=[{"title":"BLK Materials | chemical solutions",
               "url":"https://blk.vn/",
               "description":"chemical additive products","provider":"test"}]
        # A two-letter locale/TLD is not required to accept only the candidate
        # when its first-party content independently identifies the company.
        out=R.resolve_official_site(
            {"company_name":company},country="Vietnam",
            search_fn=lambda q,limit:rows,
            research_fn=lambda url,p:{
                "pages":[{"url":url,"text":"Unrelated company with identical initials",
                          "page_type":"homepage"}],
                "combined_text":"Unrelated company with identical initials",
                "emails":["info@blk.vn"]})
        self.assertEqual(out["status"],"unresolved")
        self.assertGreater(out["diagnostics"]["site_checks"],0)
        self.assertTrue(any(
            r["decision"]=="homepage_identity_mismatch"
            for r in out["diagnostics"]["candidate_checks"]))
        self.assertFalse(R._domain_brand_evidence(
            "BAO LAN KIM TRADING CO LTD","bk.example"))

    def test_accented_name_in_snippet_can_trigger_verified_first_party_probe(self):
        company="BAO LAN KIM TRADING CO LTD"
        rows=[{"title":"BLK — Products",
               "url":"https://fictional-additives.vn/",
               "description":"Công ty TNHH Thương Mại Bảo Lan Kim",
               "provider":"test"}]
        checked=[]
        def research(url,products):
            checked.append(url)
            return {"pages":[{"url":url,"text":
                       "CÔNG TY TNHH THƯƠNG MẠI BẢO LAN KIM chemical supplier",
                       "page_type":"homepage"}],
                    "combined_text":
                       "CÔNG TY TNHH THƯƠNG MẠI BẢO LAN KIM chemical supplier",
                    "emails":[]}
        out=R.resolve_official_site(
            {"company_name":company},country="Vietnam",
            search_fn=lambda q,limit:rows,research_fn=research)
        self.assertEqual(checked,["https://fictional-additives.vn/"])
        self.assertEqual(out["status"],"verified")
        self.assertTrue(out["resolution"]["evidence"]["homepage_match"])
    def test_resolver_accepts_matching_official_site_and_rejects_directory(self):
        identity = {
            "company_name": "Acme Polymer Pvt. Ltd.",
            "source_url": "https://directory.example/members",
        }
        search_rows = [
            {
                "title": "Acme Polymer Pvt. Ltd. - Official Website",
                "url": "https://acmepolymer.com/products",
                "description": "Acme Polymer Pvt. Ltd. manufactures polymer compounds.",
                "provider": "fake_search",
            },
            {
                "title": "Acme Polymer directory",
                "url": "https://indiamart.com/acme",
                "description": "listing",
                "provider": "fake_search",
            },
        ]
        def research(website, products):
            return {
                "pages": [{"url": website, "page_type": "homepage", "text": "Acme Polymer Pvt. Ltd. polymer compounds"}],
                "combined_text": "Acme Polymer Pvt. Ltd. polymer compounds",
                "emails": ["sales@acmepolymer.com"],
            }
        out = R.resolve_official_site(
            identity, country="India",
            search_fn=lambda q, limit: search_rows,
            research_fn=research,
        )
        self.assertEqual(out["status"], "verified")
        self.assertEqual(out["resolution"]["domain"], "acmepolymer.com")
        self.assertLessEqual(out["diagnostics"]["site_checks"], R.MAX_SITE_CHECKS_PER_IDENTITY)

    def test_resolver_rejects_brand_mismatch_even_when_site_is_readable(self):
        identity = {
            "company_name": "Acme Polymer Pvt. Ltd.",
            "source_url": "https://directory.example/members",
        }
        rows = [{
            "title": "Another Materials Company",
            "url": "https://anothermaterials.com/",
            "description": "A different company.",
            "provider": "fake_search",
        }]
        out = R.resolve_official_site(
            identity, country="India",
            search_fn=lambda q, limit: rows,
            research_fn=lambda w,p: {
                "pages":[{"url":w,"page_type":"homepage","text":"Another Materials Company"}],
                "combined_text":"Another Materials Company","emails":[]
            },
        )
        self.assertEqual(out["status"], "unresolved")
        self.assertEqual(out["diagnostics"]["site_checks"], 0)

    def test_second_query_is_checked_before_first_query_candidate_can_block_resolution(self):
        identity={"company_name":"Acme Polymer Pvt. Ltd.",
                  "source_url":"https://directory.example/members"}
        calls=[]
        checked=[]
        def search(query,limit):
            calls.append(query)
            if query.endswith("India"):
                return [{
                    "title":"Acme Polymer Pvt. Ltd.",
                    "url":"https://unrelated-site.example/",
                    "description":"Acme Polymer Pvt. Ltd. company listing",
                    "provider":"fake",
                }]
            return [{
                "title":"Acme Polymer Pvt. Ltd. Official Website",
                "url":"https://acmepolymer.example/products",
                "description":"Acme Polymer Pvt. Ltd. produces polymer compounds",
                "provider":"fake",
            }]
        def research(website,products):
            checked.append(website)
            return {"pages":[{"url":website,"page_type":"homepage",
                              "text":"Acme Polymer Pvt. Ltd. official corporate site"}],
                    "combined_text":"Acme Polymer Pvt. Ltd. official corporate site",
                    "emails":["sales@acmepolymer.example"]}
        out=R.resolve_official_site(identity,country="India",
                                    search_fn=search,research_fn=research)
        self.assertEqual(len(calls),R.MAX_SEARCH_QUERIES_PER_IDENTITY)
        self.assertEqual(out["status"],"verified")
        self.assertEqual(out["resolution"]["domain"],"acmepolymer.example")
        self.assertEqual(checked,["https://acmepolymer.example/"])
        self.assertEqual(out["diagnostics"]["site_checks"],1)
        self.assertEqual(out["diagnostics"]["unique_candidate_sites"],2)
        self.assertEqual(out["diagnostics"]["candidate_checks"][0]["decision"],
                         "first_party_identity_verified")

    def test_parent_and_subsidiary_subdomains_are_not_collapsed(self):
        identity={"company_name":"Acme Polymer Pvt. Ltd.",
                  "source_url":"https://directory.example/members"}
        checked=[]
        rows=[
            {"title":"Acme Polymer Pvt. Ltd. group","url":"https://acme.example/",
             "description":"Acme Polymer Pvt. Ltd.","provider":"fake"},
            {"title":"Acme Polymer Pvt. Ltd. subsidiary","url":"https://polymer.acme.example/",
             "description":"Acme Polymer Pvt. Ltd.","provider":"fake"},
        ]
        def search(query,limit):
            return rows
        def research(website,products):
            checked.append(website)
            if website=="https://acme.example/":
                text="Acme Holdings diversified parent group"
            else:
                text="Acme Polymer Pvt. Ltd. polymer compounding plant"
            return {"pages":[{"url":website,"page_type":"homepage","text":text}],
                    "combined_text":text,"emails":[]}
        out=R.resolve_official_site(identity,country="India",
                                    search_fn=search,research_fn=research)
        self.assertEqual(out["status"],"verified")
        self.assertEqual(out["resolution"]["domain"],"polymer.acme.example")
        self.assertEqual(checked,["https://acme.example/","https://polymer.acme.example/"])
        self.assertEqual(out["diagnostics"]["unique_candidate_sites"],2)
        self.assertEqual(out["diagnostics"]["site_checks"],2)

    def test_search_only_medium_clue_does_not_block_second_first_party_candidate(self):
        identity={"company_name":"Acme Polymer Pvt. Ltd.",
                  "source_url":"https://directory.example/members"}
        def search(query,limit):
            if query.endswith("India"):
                return [{"title":"Acme Polymer Pvt. Ltd. Official Website",
                         "url":"https://acmepolymer.example/",
                         "description":"Acme Polymer Pvt. Ltd. company",
                         "provider":"fake"}]
            return [{"title":"Acme Polymer Pvt. Ltd.",
                     "url":"https://acme-polymer.example/",
                     "description":"Polymer materials and industrial production",
                     "provider":"fake"}]
        checked=[]
        def research(website,products):
            checked.append(website)
            if website=="https://acmepolymer.example/":
                return {"pages":[],"combined_text":"","emails":[]}
            return {"pages":[{"url":website,"page_type":"homepage",
                              "text":"Acme Polymer Pvt. Ltd. official homepage"}],
                    "combined_text":"Acme Polymer Pvt. Ltd. official homepage",
                    "emails":["sales@acme-polymer.example"]}
        out=R.resolve_official_site(identity,country="India",
                                    search_fn=search,research_fn=research)
        self.assertEqual(out["status"],"verified")
        self.assertEqual(out["resolution"]["domain"],"acme-polymer.example")
        self.assertEqual(out["resolution"]["confidence"],"high")
        self.assertEqual(checked,["https://acmepolymer.example/","https://acme-polymer.example/"])
        self.assertEqual(out["diagnostics"]["candidate_checks"][0]["decision"],
                         "search_only_medium")
        self.assertEqual(out["diagnostics"]["candidate_checks"][1]["decision"],
                         "first_party_identity_verified")

    def test_same_normalized_host_urls_consume_only_one_homepage_check(self):
        identity={"company_name":"Acme Polymer Pvt. Ltd.",
                  "source_url":"https://directory.example/members"}
        calls=[]
        checked=[]
        rows=[
            {"title":"Acme Polymer Pvt. Ltd. Official Website",
             "url":"https://www.acmepolymer.example/about",
             "description":"Acme Polymer Pvt. Ltd. company","provider":"fake"},
            {"title":"Acme Polymer Pvt. Ltd. Official Website",
             "url":"https://acmepolymer.example/products",
             "description":"Acme Polymer Pvt. Ltd. company","provider":"fake"},
        ]
        def search(query,limit):
            calls.append(query)
            return rows if len(calls)==1 else [rows[1]]
        def research(website,products):
            checked.append(website)
            return {"pages":[{"url":website,"page_type":"homepage",
                              "text":"Acme Polymer Pvt. Ltd."}],
                    "combined_text":"Acme Polymer Pvt. Ltd.","emails":[]}
        out=R.resolve_official_site(identity,country="India",
                                    search_fn=search,research_fn=research)
        self.assertEqual(len(calls),2)
        self.assertEqual(out["diagnostics"]["search_results_seen"],3)
        self.assertEqual(out["diagnostics"]["unique_candidate_sites"],1)
        self.assertEqual(out["diagnostics"]["site_checks"],1)
        self.assertEqual(len(checked),1)

    def test_submitted_source_evidence_page_discovers_and_verifies_first_party_site(self):
        identity={"company_name":"Acme Polymer Pvt. Ltd.",
                  "source_url":"","profile_url":"",
                  "evidence_urls":["https://expo.example/exhibitors/acme"]}
        fetched=[]
        checked=[]
        source_html="""<h1>Acme Polymer Pvt. Ltd.</h1>
          <a href="https://acmepolymer.example/">Official Website</a>"""
        def fetch(url):
            fetched.append(url)
            return source_html
        def research(website,products):
            checked.append(website)
            return {"pages":[{"url":website,"page_type":"homepage",
                              "text":"Acme Polymer Pvt. Ltd. polymer compounding plant"}],
                    "combined_text":"Acme Polymer Pvt. Ltd. polymer compounding plant",
                    "emails":["sales@acmepolymer.example"]}
        out=R.resolve_official_site(
            identity,country="India",
            search_fn=lambda *a,**k:self.fail("source evidence should avoid web search"),
            research_fn=research,evidence_fetcher=fetch,
        )
        self.assertEqual(out["status"],"verified")
        self.assertEqual(out["resolution"]["domain"],"acmepolymer.example")
        self.assertEqual(out["resolution"]["evidence"]["verification_mode"],
                         "submitted_evidence_then_first_party_homepage")
        self.assertEqual(out["resolution"]["evidence"]["source_evidence_url"],
                         "https://expo.example/exhibitors/acme")
        self.assertEqual(fetched,["https://expo.example/exhibitors/acme"])
        self.assertEqual(checked,["https://acmepolymer.example/"])
        self.assertEqual(out["diagnostics"]["search_calls"],0)
        self.assertEqual(out["diagnostics"]["source_fetches"],1)
        self.assertEqual(out["diagnostics"]["source_evidence"][0]["decision"],
                         "source_identity_matched")

    def test_original_card_domain_fetch_needs_first_party_homepage(self):
        url="https://fictional-materials.com.tr/"
        identity={"company_name":"Fictional Materials Ltd",
                  "card_email_domain_candidate_url":url}
        visited=[]
        def research(website,products):
            visited.append(website)
            return {"pages":[{"url":url,
                "text":"Fictional Materials Ltd — Turkey chemicals",
                "page_type":"homepage"}],
                "combined_text":"Fictional Materials Ltd — Turkey chemicals",
                "emails":["contact@fictional-materials.com.tr"]}
        out=R.resolve_official_site(
            identity,country="土耳其",
            search_fn=lambda *a,**k:self.fail(
                "Exact printed card site should outrank poisoned search"),
            research_fn=research,
            evidence_fetcher=lambda x:"<h1>Fictional Materials Ltd</h1>")
        self.assertEqual(out["status"],"verified",out)
        self.assertEqual(out["resolution"]["domain"],"fictional-materials.com.tr")
        self.assertEqual(out["resolution"]["evidence"]["verification_mode"],
                         "original_card_email_domain_then_first_party_homepage")
        self.assertEqual(out["diagnostics"]["source_fetches"],1)
        self.assertEqual(out["diagnostics"]["search_calls"],0)
        self.assertEqual(visited,[url])

    def test_original_card_site_bad_dns_never_confirms_company(self):
        identity={"company_name":"Fictional Materials Ltd",
                  "card_email_domain_candidate_url":
                  "https://fictional-materials.com.tr/"}
        out=R.resolve_official_site(
            identity,country="土耳其",
            search_fn=lambda q,limit:[],
            evidence_fetcher=lambda u:(_ for _ in ()).throw(
                ValueError("evidence_dns_resolved_non_public_address")),
            research_fn=lambda *a,**k:self.fail("Unsafe site not fetched"))
        self.assertEqual(out["status"],"unresolved")
        self.assertEqual(out["diagnostics"]["site_checks"],0)
        self.assertEqual(out["diagnostics"]["source_evidence"][0]["error_code"],
                         "evidence_dns_resolved_non_public_address")

    def test_double_doh_allows_only_agreed_public_a_records(self):
        import httpx
        class Response:
            def raise_for_status(self):pass
            def json(self):
                return {"Status":0,"Question":[{"name":"fictional.com.tr.","type":1}],
                        "Answer":[{"type":1,"data":"8.8.8.8"},
                                  {"type":1,"data":"1.1.1.1"}]}
        class Client:
            def __init__(self,**kwargs):pass
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def get(self,*args,**kwargs):return Response()
        with patch.object(httpx,"Client",Client):
            self.assertEqual(R._double_doh_card_public_ips("fictional.com.tr"),
                             ["1.1.1.1","8.8.8.8"])

    def test_double_doh_rejects_disagreeing_or_private_records(self):
        import httpx
        counter=[0]
        class Response:
            def __init__(self,ip):self.ip=ip
            def raise_for_status(self):pass
            def json(self):
                return {"Status":0,"Question":[{"name":"fictional.com.tr"}],
                        "Answer":[{"type":1,"data":self.ip}]}
        class Client:
            def __init__(self,**kwargs):pass
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def get(self,*args,**kwargs):
                counter[0]+=1
                return Response("8.8.8.8" if counter[0]==1 else "1.1.1.1")
        with patch.object(httpx,"Client",Client):
            with self.assertRaisesRegex(ValueError,"no_agreed_public"):
                R._double_doh_card_public_ips("fictional.com.tr")
        counter[0]=0
        class PrivateClient(Client):
            def get(self,*args,**kwargs):
                return Response("192.168.1.20")
        with patch.object(httpx,"Client",PrivateClient):
            with self.assertRaisesRegex(ValueError,"non_public_answer"):
                R._double_doh_card_public_ips("fictional.com.tr")

    def test_private_dns_never_enters_fakeip_fallback(self):
        fake_info=[(R.socket.AF_INET,R.socket.SOCK_STREAM,6,"",
                    ("10.5.5.5",443))]
        with patch.object(R.socket,"getaddrinfo",return_value=fake_info),\
             patch.object(R,"_double_doh_card_public_ips",
                          side_effect=AssertionError("Private DNS cannot use DoH")):
            with self.assertRaisesRegex(ValueError,
                                        "evidence_dns_resolved_non_public_address"):
                R._safe_fetch_evidence_page("https://fictional.com.tr/",
                                         allow_verified_card_fakeip=True)

    def test_fake_ip_doh_fail_closed_before_http_connect(self):
        fake_info=[(R.socket.AF_INET,R.socket.SOCK_STREAM,6,"",
                    ("198.18.0.42",443))]
        with patch.object(R.socket,"getaddrinfo",return_value=fake_info),\
             patch.object(R,"_double_doh_card_public_ips",
                          side_effect=ValueError("evidence_fakeip_doh_unavailable")) as q:
            with self.assertRaisesRegex(ValueError,"evidence_fakeip_doh_unavailable"):
                R._safe_fetch_evidence_page("https://fictional.com.tr/",
                                         allow_verified_card_fakeip=True)
            q.assert_called_once_with("fictional.com.tr")

    def test_submitted_evidence_rejects_single_brand_word_and_directory_links(self):
        identity={"company_name":"Acme Polymer Pvt. Ltd.",
                  "evidence_urls":["https://expo.example/exhibitors/acme"]}
        source_html="""<h1>Acme Holdings</h1>
          <a href="https://www.indiamart.com/acme">Official Website</a>"""
        calls=[]
        out=R.resolve_official_site(
            identity,country="India",
            search_fn=lambda q,limit:(calls.append(q) or []),
            research_fn=lambda *a,**k:self.fail("directory link must not be checked"),
            evidence_fetcher=lambda _:source_html,
        )
        self.assertEqual(out["status"],"unresolved")
        self.assertEqual(out["diagnostics"]["source_evidence"][0]["decision"],
                         "source_identity_mismatch")
        self.assertEqual(out["diagnostics"]["site_checks"],0)
        self.assertEqual(len(calls),R.MAX_SEARCH_QUERIES_PER_IDENTITY)

    def test_submitted_evidence_fetch_is_capped_and_source_urls_are_audited(self):
        identity={"company_name":"Acme Polymer Pvt. Ltd.",
                  "evidence_urls":[
                      "https://expo.example/one",
                      "https://association.example/two",
                      "https://another.example/three",
                  ]}
        fetched=[]
        out=R.resolve_official_site(
            identity,country="India",
            search_fn=lambda *a,**k:[],
            research_fn=lambda *a,**k:self.fail("no official website candidate"),
            evidence_fetcher=lambda url:(fetched.append(url) or "<h1>Unrelated Holdings</h1>"),
        )
        self.assertEqual(len(fetched),R.MAX_SOURCE_FETCH_ATTEMPTS)
        self.assertEqual(fetched,identity["evidence_urls"][:R.MAX_SOURCE_FETCH_ATTEMPTS])
        self.assertEqual(out["diagnostics"]["source_fetches"],R.MAX_SOURCE_FETCH_ATTEMPTS)
        self.assertTrue(all(x["decision"]=="source_identity_mismatch"
                            for x in out["diagnostics"]["source_evidence"]))

    def test_submitted_evidence_fetch_rejects_private_dns_resolution(self):
        with patch.object(R.socket,"getaddrinfo",
                          return_value=[(R.socket.AF_INET,R.socket.SOCK_STREAM,6,"",
                                         ("127.0.0.1",443))]):
            with self.assertRaisesRegex(ValueError,"non_public_address"):
                R._safe_fetch_evidence_page("https://evidence.example/member/acme")

    def test_recover_source_is_bounded_and_read_only_contract(self):
        item = {
            "id":"SRC-X","source_name":"Test","source_type":"association",
            "country":"India","entry_url":"https://source.example/members",
            "access_mode":"static_html","crawl_health":"partial",
        }
        html = """
          <a href="/member/acme">Acme Polymer Pvt. Ltd.</a>
          <a href="/member/beta">Beta Materials Ltd.</a>
          <a href="/member/gamma">Gamma Resins Ltd.</a>
          <a href="/member/delta">Delta Plastics Ltd.</a>
        """
        calls=[]
        def search(q, limit):
            calls.append(q)
            company=q
            for suffix in (" India", " official website"):
                if company.endswith(suffix):
                    company=company[:-len(suffix)]
                    break
            stem=company.lower().split()[0]
            return [{"title":company,"url":f"https://{stem}.example/","description":company,"provider":"fake"}]
        def research(w,p):
            stem=w.split("//",1)[1].split(".",1)[0]
            name={"acme":"Acme Polymer Pvt. Ltd.","beta":"Beta Materials Ltd.","gamma":"Gamma Resins Ltd."}.get(stem,"")
            return {"pages":[{"url":w,"page_type":"homepage","text":name}],"combined_text":name,"emails":[]}
        out=R.recover_source(
            item,fetcher=lambda u:html,search_fn=search,research_fn=research,identity_limit=3
        )
        self.assertLessEqual(len(out["identities"]),3)
        self.assertLessEqual(len(calls),3*R.MAX_SEARCH_QUERIES_PER_IDENTITY)
        self.assertTrue(calls[0].startswith("Acme Polymer Pvt. Ltd. India"))
        self.assertTrue(out["pilot_ready"])

    def test_js_heavy_and_blocked_fail_closed_without_search(self):
        calls=[]
        for item in (
            {"id":"J","access_mode":"js_heavy","crawl_health":"partial"},
            {"id":"B","access_mode":"static_html","crawl_health":"blocked"},
        ):
            out=R.recover_source(item,search_fn=lambda *a,**k:calls.append(a))
            self.assertFalse(out["pilot_ready"])
        self.assertEqual(calls,[])

    def test_association_extraction_preserves_member_order_over_generic_industry_words(self):
        html = """
          <a href="/member/a1">A1 GLOBAL CO., LTD</a>
          <a href="/member/rubber">CHU PRONG RUBBER ONE MEMBER CO., LTD</a>
          <a href="/member/basf">BASF VIETNAM CO., LTD</a>
        """
        rows = R.extract_company_identities(
            html, source_url="https://assoc.example/members",
            source_type="association", limit=3,
        )
        self.assertEqual(
            [x["company_name"] for x in rows],
            ["A1 GLOBAL CO., LTD", "CHU PRONG RUBBER ONE MEMBER CO., LTD", "BASF VIETNAM CO., LTD"],
        )

    def test_source_profile_website_is_verified_only_after_first_party_homepage_check(self):
        identity = {
            "company_name": "A1 GLOBAL CO., LTD",
            "source_url": "https://assoc.example/members",
            "profile_url": "https://assoc.example/member/a1",
        }
        profile = """
          <h1>A1 GLOBAL CO., LTD</h1>
          <div>Website: www.a1global.info</div>
        """
        calls = []
        site_checks=[]
        out = R.resolve_official_site(
            identity, country="Vietnam",
            search_fn=lambda q, limit: calls.append(q) or [],
            research_fn=lambda website,products: (
                site_checks.append(website) or {
                    "pages":[{"url":website,"page_type":"homepage",
                              "text":"A1 GLOBAL CO., LTD official corporate website"}],
                    "combined_text":"A1 GLOBAL CO., LTD official corporate website",
                    "emails":["info@a1global.info"],
                }),
            profile_fetcher=lambda _: profile,
        )
        self.assertEqual(out["status"], "verified")
        self.assertEqual(out["resolution"]["domain"], "a1global.info")
        self.assertEqual(out["resolution"]["evidence"]["verification_mode"],
                         "source_profile_then_first_party_homepage")
        self.assertTrue(out["resolution"]["evidence"]["homepage_match"])
        self.assertEqual(out["resolution"]["evidence"]["website_pages_checked"],1)
        self.assertEqual(out["diagnostics"]["site_checks"],1)
        self.assertEqual(site_checks,["https://www.a1global.info/"])
        self.assertEqual(calls,[])

    def test_source_profile_website_field_alone_never_verifies_domain(self):
        identity={"company_name":"A1 GLOBAL CO., LTD",
                  "source_url":"https://assoc.example/members",
                  "profile_url":"https://assoc.example/member/a1"}
        profile="<h1>A1 GLOBAL CO., LTD</h1><div>Website: www.a1global.info</div>"
        calls=[]
        out=R.resolve_official_site(
            identity,country="Vietnam",
            search_fn=lambda q,limit:(calls.append(q) or []),
            research_fn=lambda website,products:{
                "pages":[{"url":website,"page_type":"homepage",
                          "text":"Different Holdings Group"}],
                "combined_text":"Different Holdings Group","emails":[]},
            profile_fetcher=lambda _:profile,
        )
        self.assertEqual(out["status"],"unresolved")
        self.assertEqual(out["diagnostics"]["profile_resolution"],
                         "homepage_identity_mismatch_or_unreadable")
        self.assertEqual(out["diagnostics"]["site_checks"],1)
        self.assertEqual(len(calls),R.MAX_SEARCH_QUERIES_PER_IDENTITY)

    def test_search_only_fallback_requires_domain_and_title_match(self):
        identity = {
            "company_name": "Hangzhou Jumei New Material Co., Ltd",
            "source_url": "https://expo.example/list",
        }
        rows = [{
            "title": "ABOUT US - jumeinewmaterial.com",
            "url": "https://www.jumeinewmaterial.com/about",
            "description": "Hangzhou Jumei New Material Co., Ltd engineering plastics.",
            "provider": "fake",
        }]
        out = R.resolve_official_site(
            identity, country="Thailand",
            search_fn=lambda q, limit: rows,
            research_fn=lambda w,p: {"pages": [], "combined_text": "", "emails": []},
        )
        self.assertEqual(out["status"], "verified")
        self.assertEqual(out["resolution"]["confidence"], "medium")
        self.assertFalse(out["resolution"]["evidence"]["homepage_match"])
        self.assertTrue(out["resolution"]["evidence"]["website_fetch_blocked"])

    def test_directory_and_social_search_results_remain_rejected_after_two_queries(self):
        identity={"company_name":"Acme Polymer Pvt. Ltd.",
                  "source_url":"https://directory.example/members"}
        calls=[]
        rows=[
            {"title":"Acme Polymer Pvt. Ltd. directory",
             "url":"https://www.indiamart.com/acme","description":"listing",
             "provider":"fake"},
            {"title":"Acme Polymer Pvt. Ltd. LinkedIn",
             "url":"https://www.linkedin.com/company/acme","description":"profile",
             "provider":"fake"},
        ]
        out=R.resolve_official_site(identity,country="India",
            search_fn=lambda q,limit:(calls.append(q) or rows),
            research_fn=lambda *_:self.fail("directory/social result must not be fetched"))
        self.assertEqual(len(calls),2)
        self.assertEqual(out["status"],"unresolved")
        self.assertEqual(out["diagnostics"]["site_checks"],0)
        self.assertEqual(len(out["diagnostics"]["rejected"]),2)

    def test_known_business_directory_is_never_official_site(self):
        identity = {
            "company_name": "AAR-MAC PLASTICS",
            "source_url": "https://association.example/members",
        }
        rows = [{
            "title": "Aar Mac Plastics | INDIA INDUSTRY",
            "url": "https://www.indiaindustry.biz/aar-mac",
            "description": "AAR-MAC PLASTICS Ahmedabad",
            "provider": "fake",
        }]
        out = R.resolve_official_site(
            identity, country="India",
            search_fn=lambda q, limit: rows,
            research_fn=lambda w,p: {
                "pages": [{"url":w,"page_type":"homepage","text":"AAR-MAC PLASTICS"}],
                "combined_text":"AAR-MAC PLASTICS","emails":[]
            },
        )
        self.assertEqual(out["status"], "unresolved")
        self.assertEqual(out["diagnostics"]["site_checks"], 0)

    def test_source_fetch_retry_is_bounded(self):
        item = {
            "id":"SRC-RETRY","source_name":"Retry","source_type":"association",
            "country":"Vietnam","entry_url":"https://source.example/members",
            "access_mode":"static_html","crawl_health":"partial",
        }
        calls = []
        def fetch(url):
            calls.append(url)
            if len(calls) == 1:
                raise TimeoutError("temporary")
            return '<a href="/member/a1">A1 GLOBAL CO., LTD</a>'
        out = R.recover_source(
            item, fetcher=fetch,
            search_fn=lambda q,limit: [],
            identity_limit=1,
        )
        # Two attempts are allowed for the source page itself. A later
        # bounded profile fetch is a different budget and must not be counted
        # as a third source-page retry.
        self.assertEqual(sum(url == item["entry_url"] for url in calls), 2)
        self.assertLessEqual(len(calls), 2 + R.MAX_IDENTITIES_PER_SOURCE)
        self.assertEqual(len(out["identities"]), 1)


if __name__ == "__main__":
    unittest.main()
