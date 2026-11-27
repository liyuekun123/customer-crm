import unittest
import prospect_vpa_members_provider as P

class VPAProviderTests(unittest.TestCase):
    def test_index_recovery_is_bounded_and_vpa_only(self):
        rows=[
            {"title":f"CÔNG TY NHỰA TEST {i} - VPA","url":f"https://vpas.vn/en/members/test-{i}/","description":"Vietnam Plastics Association member"}
            for i in range(8)
        ]+[{"title":"CÔNG TY NGOÀI","url":"https://example.com/","description":"unrelated"}]
        out=P.indexed_member_identities(source_url="https://vpas.vn/en/members/",limit=5,search_fn=lambda q,limit:rows)
        self.assertEqual(len(out),5)
        self.assertTrue(all(x["extraction_method"]=="vpa_search_index" for x in out))

    def test_index_recovery_rejects_navigation_and_association_self(self):
        rows=[
            {"title":"Members","url":"https://vpas.vn/en/members/","description":"Vietnam Plastics Association"},
            {"title":"Vietnam Plastics Association","url":"https://vpas.vn/en/members/about/","description":"association"},
            {"title":"Về chúng tôi","url":"https://vpas.vn/en/members/about-us/","description":"VPA"},
            {"title":"CÔNG TY CỔ PHẦN Q.M.T - JT PLASTIC - VPA","url":"https://vpas.vn/en/members/qmt-jt-plastic/","description":"Hồ sơ doanh nghiệp"},
        ]
        out=P.indexed_member_identities(source_url="https://vpas.vn/en/members/",limit=5,search_fn=lambda q,limit:rows)
        self.assertEqual([x["company_name"] for x in out],["CÔNG TY CỔ PHẦN Q.M.T - JT PLASTIC"])

    def test_official_member_list_snippet_can_recover_company_identity(self):
        rows=[{"title":"Members - VPA","url":"https://vpas.vn/en/members/","description":"CÔNG TY TNHH THƯƠNG MẠI VÀ DỊCH VỤ XUẤT NHẬP KHẨU LIÊN MINH"}]
        out=P.indexed_member_identities(source_url="https://vpas.vn/en/members/",limit=5,search_fn=lambda q,limit:rows)
        self.assertEqual(len(out),1)
        self.assertIn("LIÊN MINH",out[0]["company_name"])

    def test_fetch_failure_uses_index_then_official_site_resolver(self):
        def fail(_): raise OSError("blocked")
        def search(q,limit):
            if q.startswith("site:vpas.vn"):
                return [{"title":"CÔNG TY NHỰA BUYER - VPA","url":"https://vpas.vn/en/members/buyer/","description":"Vietnam Plastics Association member"}]
            return [{"title":"CÔNG TY NHỰA BUYER","url":"https://buyer.example/","description":"CÔNG TY NHỰA BUYER Vietnam plastics"}]
        research=lambda w,p:{"pages":[{"url":w,"page_type":"homepage","text":"CÔNG TY NHỰA BUYER Vietnam plastics"}],"combined_text":"CÔNG TY NHỰA BUYER Vietnam plastics","emails":[]}
        out=P.recover_source({"id":"VPA","entry_url":"https://vpas.vn/en/members/","country":"Vietnam"},identity_limit=5,fetcher=fail,search_fn=search,research_fn=research)
        self.assertEqual(out["selected_count"],1)
        self.assertTrue(out["fetch_status"].startswith("indexed_recovery_after_"))
        self.assertEqual(len(out["resolutions"]),1)

if __name__=="__main__": unittest.main()
