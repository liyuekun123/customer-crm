import os
import tempfile
import unittest

import db
import prospect_website_research as PWR


class ProspectWebsiteResearchTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="prospect-web-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        self.products = [
            dict(r) for r in self.conn.execute(
                "SELECT * FROM discovery_products ORDER BY product_code"
            )
        ]

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_exact_rianox_branded_antioxidant_catalogue_matches_generic_ao_with_source(self):
        root="https://synthetic-vietadditives.test/"
        category=root+"ung-dung-san-pham/nganh-nhua/"
        html={
            root:"<html><body>Vietnamese additives distributor "
                 "info@synthetic-vietadditives.test"
                 "<a href='/ung-dung-san-pham/nganh-nhua/'>Ngành Nhựa</a>"
                 "</body></html>",
            category:"<html><body>Chất chống oxy hóa RIANOX 1010, "
                     "RIANOX 1076 and RIANOX 168.</body></html>",
        }
        r=PWR.research_website(
            root,self.products,fetcher=lambda u:html[u],max_pages=3)
        by_code={m["product_code"]:m for m in r["matches"]}
        for grade in ("1010","1076","168"):
            code="AO-"+grade
            self.assertIn(code,by_code)
            match=by_code[code]
            self.assertEqual(match["match_type"],"strong")
            evidence=next(e for e in match["evidence"]
                          if e.get("published_grade_alias"))
            self.assertEqual(evidence["source_url"],category)
            self.assertEqual(evidence["published_grade_alias"],
                             "RIANOX "+grade)
            self.assertIn("not purchase proof",evidence["reason"])
            self.assertEqual(evidence["generic_grade_key"],code)
        self.assertFalse(any("AO-1010" in page["text"] for page in r["pages"]))
        # Unbranded numeric data is never turned into a synthetic AO match.
        self.assertEqual(PWR._published_rianox_ao_aliases(
            "2007 1010 1076 168 shipment weight 1010 tonnes"),{})
        self.assertEqual(PWR._published_rianox_ao_aliases(
            "RIANOX 9999, RIANOX news and RIANOX 10101"),{})

    def test_public_corporate_mailbox_reserves_sector_product_page_over_news_and_job_post(self):
        """A 5-page Vietnamese SME crawl must not waste its fit slot on SEO."""
        root="https://synthetic-vietadditives.test/"
        index=root+"ung-dung-san-pham/"
        plastics=root+"ung-dung-san-pham/nganh-nhua/"
        root_html=(
            "<html><body><h1>Công Ty TNHH Thương Mại Bảo Lan Kim</h1>"
            "<p>Email: info@synthetic-vietadditives.test</p>"
            "<a href='/lien-he/'>Liên hệ</a>"
            "<a href='/ung-dung-san-pham/'>Ứng dụng & Sản phẩm</a>"
            "<a href='/ung-dung-san-pham/nganh-nhua/'>Ngành Nhựa</a>"
            "<a href='/thong-bao-tuyen-dung/'>Sản phẩm tuyển dụng</a>"
            "<a href='/hoa-chat-cho-nganh-in-an/'>Sản phẩm ngành in ấn</a>"
            "</body></html>"
        )
        docs={
            root:root_html,
            root+"lien-he/":"<html><body>Contact info@synthetic-vietadditives.test</body></html>",
            index:"<html><body><h2>Ứng dụng & Sản phẩm</h2></body></html>",
            plastics:(
                "<html><body>Plastic antioxidant products: "
                "RIANOX 1010, RIANOX 1076, RIANOX 168, RIANOX 626"
                "</body></html>"
            ),
            root+"thong-bao-tuyen-dung/":"<html><body>Job vacancy</body></html>",
            root+"hoa-chat-cho-nganh-in-an/":"<html><body>Blog article</body></html>",
        }
        visited=[]
        r=PWR.research_website(
            root,self.products,fetcher=lambda u:visited.append(u) or docs[u],
            max_pages=5)
        self.assertIn(plastics,visited)
        self.assertLess(visited.index(plastics),visited.index(root+"hoa-chat-cho-nganh-in-an/")
                        if root+"hoa-chat-cho-nganh-in-an/" in visited else 999)
        self.assertLessEqual(len(r["pages"]),5)
        self.assertIn("RIANOX 1010",r["combined_text"])
        self.assertIn("info@synthetic-vietadditives.test",r["emails"])

    def test_product_overview_finds_second_level_vietnamese_sector(self):
        root="https://synthetic-vietadditives.test/"
        index=root+"ung-dung-san-pham/"
        sector=root+"ung-dung-san-pham/nganh-nhua/"
        pages={
            root:"<html><body>Polymer supplier info@synthetic-vietadditives.test"
                 "<a href='/ung-dung-san-pham/'>Ứng dụng & Sản phẩm</a>"
                 "<a href='/lien-he/'>Liên hệ</a>"
                 "<a href='/blog/'>Product innovation news</a></body></html>",
            index:"<html><body>Danh mục ứng dụng"
                  "<a href='/ung-dung-san-pham/nganh-nhua/'>Ngành Nhựa</a>"
                  "<a href='/ung-dung-san-pham/nganh-cao-su/'>Ngành Cao su</a>"
                  "</body></html>",
            sector:"<html><body>RIANOX 1010 antioxidant for plastic</body></html>",
            root+"lien-he/":"<html><body>Contact info@synthetic-vietadditives.test</body></html>",
            root+"blog/":"<html><body>Unrelated news post</body></html>",
        }
        visited=[]
        r=PWR.research_website(
            root,self.products,fetcher=lambda u:visited.append(u) or pages[u],
            max_pages=4)
        self.assertIn(sector,visited)
        self.assertLessEqual(len(r["pages"]),4)
        self.assertIn("RIANOX 1010",r["combined_text"])

    def test_vietnamese_named_hotline_and_product_grade_on_official_pages(self):
        root="https://synthetic-vietadditives.test/"
        product=root+"ung-dung-san-pham/nganh-nhua/"
        doc={
            root:(
                "<html><body><h1>CÔNG TY TNHH THƯƠNG MẠI BẢO LAN KIM</h1>"
                "<a href='/lien-he/'>Liên hệ</a>"
                "<a href='/ung-dung-san-pham/nganh-nhua/'>Sản phẩm ngành nhựa</a>"
                "<p>Email: info@synthetic-vietadditives.test</p>"
                "<p>Hotline: Nguyễn Thị Minh Nguyệt - +84 903 907 231</p>"
                "<p>Hotline: Võ Thị Châu - +84 327 317 213</p>"
                "</body></html>"
            ),
            root+"lien-he/":(
                "<html><body><p>Contact: info@synthetic-vietadditives.test</p>"
                "</body></html>"
            ),
            product:(
                "<html><body><h2>Antioxidants for plastic materials</h2>"
                "<p>AO-1010, AO-1076, AO-168</p>"
                "</body></html>"
            ),
        }
        visited=[]
        def fetch(url):
            visited.append(url)
            return doc[url]
        result=PWR.research_website(root,self.products,fetcher=fetch,max_pages=5)
        self.assertIn(product,visited)
        self.assertIn("info@synthetic-vietadditives.test",result["emails"])
        named=[x for x in result["contacts"] if x.get("name")]
        self.assertEqual({x["name"] for x in named},
                         {"Nguyễn Thị Minh Nguyệt","Võ Thị Châu"})
        for contact in named:
            self.assertIsNone(contact.get("email"))
            self.assertIsNone(contact.get("whatsapp"))
            self.assertIsNone(contact.get("job_title"))
            self.assertNotEqual(contact.get("role_type"),"procurement")
            self.assertTrue(contact.get("source_url","").startswith(root))
        self.assertIn("1010",result["combined_text"])
        self.assertIn("1076",result["combined_text"])
        self.assertIn("168",result["combined_text"])

    def test_hotline_does_not_invent_person_from_ambiguous_or_company_name(self):
        page={
            "url":"https://fictional-viet.test/","page_type":"homepage",
            "html":(
                "<footer>"
                "<p>Hotline: SAMPLE CHEMICAL TRADING CO LTD +84 903 111 222</p>"
                "<p>Hotline: Nguyễn Thị Lan - +84 903 111 223 / +84 903 111 224</p>"
                "<p>Contact: info@fictional-viet.test +84 903 111 225</p>"
                "</footer>"
            ),
            "text":""
        }
        self.assertEqual(PWR._official_named_hotline_contacts(page),[])
    def test_saved_mailbox_hint_is_confirmed_only_on_independently_fetched_official_page(self):
        homepage="https://fictionalpolymer.test/"
        initial={"website":homepage,"pages":[{
            "url":homepage,"page_type":"homepage",
            "text":"Fictional Polymer Co.", "links":[
                ("/contact.html","Contact"),("/products.html","Products"),
                ("https://directory.example.net/data","Directory")],
        }]}
        docs={
            "https://fictionalpolymer.test/contact.html":
                "<html><body>Call our team by phone.</body></html>",
            "https://fictionalpolymer.test/products.html":
                "<html><body>Polymer goods; contact "
                "<a href='mailto:info@fictionalpolymer.test'>Email us</a>"
                "</body></html>",
        }
        visited=[]
        def fake_fetch(url):
            visited.append(url)
            return docs[url]
        result=PWR.confirm_published_mailbox_hints(
            initial,["info@fictionalpolymer.test"],fetcher=fake_fetch)
        self.assertEqual(visited,[
            "https://fictionalpolymer.test/contact.html",
            "https://fictionalpolymer.test/products.html"])
        self.assertEqual(len(result["contacts"]),1)
        self.assertEqual(result["contacts"][0]["source_url"],
                         "https://fictionalpolymer.test/products.html")
        self.assertEqual(result["contacts"][0]["email"],"info@fictionalpolymer.test")
        self.assertTrue(all("fictionalpolymer.test" in u for u in visited))
        # A saved third-party lead is never sufficient by itself.
        no_match=PWR.confirm_published_mailbox_hints(
            initial,["info@fictionalpolymer.test"],fetcher=fake_fetch,
            extra_pages=0)
        self.assertFalse(no_match["contacts"])

    def test_mailbox_hint_does_not_accept_external_domains_or_unlinked_urls(self):
        initial={"website":"https://fictionalpolymer.test/",
                 "pages":[{"url":"https://fictionalpolymer.test/",
                           "page_type":"homepage","text":"Contact us",
                           "links":[("https://outside.test/products.html","Products")]}]}
        calls=[]
        result=PWR.confirm_published_mailbox_hints(
            initial,["info@fictionalpolymer.test","info@other.test"],
            fetcher=lambda u:calls.append(u) or "fake")
        self.assertEqual(result["contacts"],[])
        self.assertTrue(all(u.startswith("https://fictionalpolymer.test/") for u in calls))
        self.assertNotIn("https://outside.test/products.html",calls)

    def test_sitemap_discovers_official_service_mailbox_after_linked_pages_fail(self):
        root="https://fictionalpolymer.test/"
        sample={"website":root,"pages":[{
            "url":root,"page_type":"homepage",
            "text":"Fictional Polymer Supply",
            "links":[("/contact.html","Contact")]}]}
        docs={
            root+"contact.html":"<html><body>Please call us.</body></html>",
            root+"robots.txt":"User-agent: *\nSitemap: "+root+"sitemap.xml",
            root+"sitemap.xml":(
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                "<url><loc>"+root+"toll-service.html</loc></url></urlset>"),
            root+"toll-service.html":(
                "<html><body>For service enquiries "
                "<a href='mailto:sales@fictionalpolymer.test'>Email</a>"
                "</body></html>"),
        }
        visited=[]
        def fetch(url):
            visited.append(url)
            return docs[url]
        result=PWR.confirm_published_mailbox_hints(
            sample,["info@fictionalpolymer.test"],fetcher=fetch,
            extra_pages=4)
        self.assertIn(root+"sitemap.xml",visited)
        self.assertIn(root+"toll-service.html",result["sitemap_checked_urls"])
        self.assertEqual(len(result["contacts"]),1)
        self.assertEqual(result["contacts"][0]["email"],
                         "sales@fictionalpolymer.test")
        self.assertEqual(result["contacts"][0]["source_type"],
                         "company_contact_page")
        self.assertTrue(all(url.startswith(root) for url in visited))
    def test_localized_homepage_footer_outweighs_deep_product_navigation(self):
        """A human-visible footer on /en/ must not be missed by product-priority crawl."""
        root="https://synthetic-materials.test/"
        article=root+"en/company/about-us.html"
        contact=root+"en/contact-01.html"
        locale=root+"en/"
        docs={
            locale:(
                "<html><body><footer>CONTACT - SYNTHETIC MATERIALS VIETNAM "
                "COMPANY LIMITED. RUBBER / PLASTICS. "
                "Email: info@synthetic-materials.test/ "
                "sales@synthetic-materials.test "
                "</footer></body></html>"),
            root+"en/products/performance-chemicals.html":
                "<html><body>Polymer products</body></html>",
        }
        initial={"website":article,"pages":[
            {"url":article,"page_type":"homepage","text":"Materials and rubber",
             "links":[("/en/products/performance-chemicals.html","Products"),
                      ("/en/","Home")]},
            {"url":contact,"page_type":"contact","text":"General enquiry form",
             "links":[("/en/products/performance-chemicals.html","Products")]},
        ]}
        fetched=[]
        def fake_fetch(url):
            fetched.append(url)
            return docs[url]
        result=PWR.confirm_published_mailbox_hints(
            initial,["info@synthetic-materials.test",
                     "sales@synthetic-materials.test"],
            fetcher=fake_fetch,extra_pages=4)
        self.assertEqual(fetched,[locale])
        self.assertEqual(
            {x["email"] for x in result["contacts"]},
            {"info@synthetic-materials.test","sales@synthetic-materials.test"})
        self.assertTrue(all(x["source_url"]==locale for x in result["contacts"]))
        self.assertEqual(result["checked_urls"],[locale])

    def test_localized_home_requires_fetched_official_article_and_html_proof(self):
        root="https://synthetic-materials.test/"
        initial={"website":root,"pages":[{
            "url":root,"page_type":"homepage","text":"Company products",
            "links":[("/en/","English"),("/en/products/grades.html","Grades")]}]}
        visited=[]
        fake={"https://synthetic-materials.test/en/":
              "<html><footer>Call us; no public email</footer></html>",
              "https://synthetic-materials.test/en/products/grades.html":
              "<html>Products without email</html>"}
        result=PWR.confirm_published_mailbox_hints(
            initial,["info@synthetic-materials.test"],
            fetcher=lambda u:visited.append(u) or fake[u],extra_pages=2,
            rendered_fetcher=lambda u:{})
        self.assertEqual(visited[0],root+"en/")
        self.assertEqual(result["contacts"],[])
        # A third-party site must never be treated as the official locale.
        rogue={"website":root,"pages":[{
            "url":"https://external-directory.test/en/about.html",
            "page_type":"homepage","text":"info@synthetic-materials.test",
            "links":[("/en/","English")]}]}
        rejected=PWR.confirm_published_mailbox_hints(
            rogue,["info@synthetic-materials.test"],extra_pages=0)
        self.assertFalse(rejected["contacts"])

    def test_proxy_fake_ip_requires_two_public_doh_confirmations(self):
        import socket
        from unittest.mock import patch
        checks=[]
        class FakeResponse:
            def raise_for_status(self): pass
            def json(self):
                return {"Status":0,
                        "Question":[{"name":"synthetic-materials.test.","type":1}],
                        "Answer":[{"type":1,"data":"104.20.23.154"}]}
        class FakeClient:
            def __init__(self,**kwargs):pass
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def get(self,endpoint,*,params,headers):
                checks.append((endpoint,params["name"]))
                return FakeResponse()
        info=[(socket.AF_INET,socket.SOCK_STREAM,6,"",("198.18.0.119",443))]
        with patch("socket.getaddrinfo",return_value=info), \
             patch.object(PWR.httpx,"Client",FakeClient):
            PWR._assert_safe_browser_dns("synthetic-materials.test")
        self.assertEqual(len(checks),2)
        self.assertEqual({name for _,name in checks},
                         {"synthetic-materials.test"})
        self.assertEqual(
            {endpoint for endpoint,_ in checks},
            {"https://dns.google/resolve","https://cloudflare-dns.com/dns-query"})

    def test_fake_ip_cannot_authorize_real_private_ip_or_fake_public_doh(self):
        import socket
        from unittest.mock import patch
        private=[(socket.AF_INET,socket.SOCK_STREAM,6,"",("192.168.1.4",443))]
        with patch("socket.getaddrinfo",return_value=private), \
             patch.object(PWR.httpx,"Client",side_effect=AssertionError(
                 "No public DoH for genuine private address")):
            with self.assertRaisesRegex(ValueError,"non-public DNS"):
                PWR._assert_safe_browser_dns("synthetic-materials.test")
        fake=[(socket.AF_INET,socket.SOCK_STREAM,6,"",("198.18.0.119",443))]
        class FakeResponse:
            def raise_for_status(self):pass
            def json(self):
                return {"Status":0,
                        "Question":[{"name":"synthetic-materials.test","type":1}],
                        "Answer":[{"type":1,"data":"10.0.0.2"}]}
        class FakeClient:
            def __init__(self,**kwargs):pass
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def get(self,*a,**kw):return FakeResponse()
        with patch("socket.getaddrinfo",return_value=fake), \
             patch.object(PWR.httpx,"Client",FakeClient):
            with self.assertRaisesRegex(ValueError,"independent public DNS"):
                PWR._assert_safe_browser_dns("synthetic-materials.test")

    def test_js_rendered_localized_footer_is_first_party_evidence_only_after_render(self):
        root="https://synthetic-materials.test/"
        article=root+"en/company/about-us.html"
        locale=root+"en/"
        initial={"website":article,"pages":[{
            "url":article,"page_type":"homepage",
            "text":"Synthetic materials chemistry company",
            "links":[("/en/products/rubber.html","Rubber products")]}]}
        docs={
            locale:"<html><body><div id='footer'></div><script>"
                   "renderFooterIntoDOM()</script></body></html>",
            root+"en/products/rubber.html":
                "<html><body>Product pages without emails</body></html>",
        }
        visited=[]
        rendered=[]
        def static_fetch(url):
            visited.append(url)
            return docs[url]
        def visible_browser(url):
            rendered.append(url)
            return {"url":url,"page_type":"homepage",
                    "text":"Synthetic Materials footer Email: "
                           "info@synthetic-materials.test / "
                           "sales@synthetic-materials.test",
                    "links":[]}
        result=PWR.confirm_published_mailbox_hints(
            initial,["info@synthetic-materials.test",
                     "sales@synthetic-materials.test"],
            fetcher=static_fetch,rendered_fetcher=visible_browser,
            allow_rendered=True,extra_pages=2)
        self.assertEqual(visited[0],locale)
        self.assertEqual(rendered,[locale])
        self.assertEqual(
            {c["email"] for c in result["contacts"]},
            {"info@synthetic-materials.test",
             "sales@synthetic-materials.test"})
        self.assertEqual(result["rendered_checked_urls"],[locale])
        self.assertEqual(result["rendered_errors"],[])

    def test_rendered_browser_cross_domain_final_url_is_not_evidence(self):
        root="https://synthetic-materials.test/"
        initial={"website":root+"en/contact.html","pages":[{
            "url":root+"en/contact.html",
            "page_type":"homepage","text":"No mailbox in HTML",
            "links":[("/en/","Home")]}]}
        result=PWR.confirm_published_mailbox_hints(
            initial,["info@synthetic-materials.test"],extra_pages=1,
            fetcher=lambda url:"<html><body>Loading...</body></html>",
            allow_rendered=True,rendered_fetcher=lambda url:{
                "url":"https://forged-directory.test/page",
                "page_type":"homepage",
                "text":"info@synthetic-materials.test",
                "links":[]})
        self.assertEqual(result["contacts"],[])
        self.assertEqual(result["rendered_checked_urls"],[root+"en/"])

    def test_department_mailboxes_are_not_mislabeled_by_adjacent_rd_heading(self):
        page={"url":"https://sekai.co.th/contact","page_type":"contact","text":"Email piraya@sekai.co.th | sale@sekai.co.th purchase@sekai.co.th nattapat@sekai.co.th Product Inquiries For Offering R&D Services"}
        contacts=PWR._contact_candidates(page)
        by_email={c.get("email"):c for c in contacts if c.get("email")}
        self.assertEqual(by_email["purchase@sekai.co.th"]["role_type"],"procurement")
        self.assertIsNone(by_email["purchase@sekai.co.th"]["job_title"])
        self.assertEqual(by_email["sale@sekai.co.th"]["role_type"],"sales_referral")
        self.assertIsNone(by_email["sale@sekai.co.th"]["job_title"])
        self.assertNotEqual(by_email["nattapat@sekai.co.th"]["role_type"],"procurement")

    def test_bounded_same_domain_research_extracts_pages_contacts_and_matches(self):
        docs = {
            "https://example.com/": """
                <html><body>
                <h1>Example Polymer Additives Distributor</h1>
                <a href="/products">Products</a>
                <a href="/applications">Applications</a>
                <a href="/about">About</a>
                <a href="/contact">Contact</a>
                <a href="https://outside.example.net/products">Other</a>
                </body></html>
            """,
            "https://example.com/products": """
                <html><body>We supply Antioxidant 1010 and hindered amine light stabilizer products.</body></html>
            """,
            "https://example.com/applications": """
                <html><body>Solutions for outdoor plastics, masterbatch and engineering plastics.</body></html>
            """,
            "https://example.com/about": """
                <html><body>We are a polymer additives distributor serving compound manufacturers.</body></html>
            """,
            "https://example.com/contact": """
                <html><body>
                sales@example.com +971 6 555 1212
                <a href="https://www.linkedin.com/company/example-polymer">LinkedIn</a>
                </body></html>
            """,
        }
        calls = []

        def fetch(url):
            calls.append(url)
            if url not in docs:
                raise RuntimeError("not found")
            return docs[url]

        r = PWR.research_website("example.com", self.products, fetcher=fetch, max_pages=5)
        self.assertEqual(len(r["pages"]), 5)
        self.assertTrue(all("example.com" in p["url"] for p in r["pages"]))
        self.assertEqual(r["company_type"], "distributor")
        self.assertTrue(r["company_type_evidence"]["source_url"].startswith("https://example.com"))
        self.assertIn("sales@example.com", r["emails"])
        self.assertTrue(r["email_evidence"][0]["source_urls"])
        self.assertTrue(any("+971" in p for p in r["phones"]))
        self.assertTrue(r["phone_evidence"][0]["source_urls"])
        self.assertEqual(r["linkedin_url"], "https://www.linkedin.com/company/example-polymer")
        self.assertEqual(r["linkedin_source_url"], "https://example.com/contact")
        self.assertIn("antioxidant 1010", [x.lower() for x in r["product_keywords"]])
        self.assertIn("outdoor plastics", [x.lower() for x in r["application_keywords"]])
        match = next(x for x in r["matches"] if x["product_code"] == "AO-1010")
        self.assertEqual(match["match_type"], "strong")
        self.assertGreaterEqual(match["evidence_count"], 1)
        self.assertTrue(all(x["source_url"].startswith("https://example.com") for x in match["evidence"]))
        self.assertNotIn("https://outside.example.net/products", calls)

    def test_equipment_company_industry_page_never_becomes_masterbatch_buyer(self):
        root="https://synthetic-jotam.example/"
        industry=root+"industries/plastic-masterbatch/"
        docs={
            root: ("""<html><body><h1>Industrial Lift Systems and Inspection Products</h1>
                    Vacuum conveying, check weigher, industrial manipulator,
                    X-ray inspection, metal detector.
                    <a href="/industries/plastic-masterbatch/">Plastics and Masterbatch</a>
                    </body></html>"""),
            industry: ("""<html><body>Our vacuum conveying machines serve
                        plastics and masterbatch processors.
                        Polypropylene applications and antioxidants are industry terms.
                        </body></html>"""),
        }
        result=PWR.research_website(
            root,self.products,fetcher=lambda url:docs[url],max_pages=4)
        self.assertEqual(result["company_type"],"industrial_equipment_supplier")
        self.assertIn("masterbatch",result["served_industries"])
        self.assertEqual(result["matches"],[])
        self.assertEqual(result["application_keywords"],[])
        self.assertEqual(result["company_type_evidence"]["source_url"],root)

    def test_real_masterbatch_maker_keeps_identity_without_a_named_grade(self):
        root="https://synthetic-masterbatch.example/"
        result=PWR.research_website(
            root,self.products,
            fetcher=lambda url:(
                "<html><body>We manufacture color and additive masterbatches "
                "for PE and PP film applications.</body></html>"))
        self.assertEqual(result["company_type"],"masterbatch")

    def test_homepage_nav_masterbatch_plus_industries_does_not_make_producer(self):
        root="https://synthetic-systems.example/"
        industry=root+"industries/masterbatch/"
        docs={
            root: ('<html><body>Engineering and automation solutions. '
                   '<a href="/industries/masterbatch/">Masterbatch industry</a>'
                   '</body></html>'),
            industry:"<html><body>Equipment applications serving masterbatch factories.</body></html>",
        }
        result=PWR.research_website(
            root,self.products,fetcher=lambda u:docs[u],max_pages=3)
        self.assertIsNone(result["company_type"])
        self.assertIn("masterbatch",result["served_industries"])

    def test_default_research_budget_is_three_pages(self):
        docs = {
            "https://example.com/": '<a href="/products">Products</a><a href="/applications">Applications</a><a href="/about">About</a><a href="/contact">Contact</a>',
            "https://example.com/products": 'Antioxidant 1010',
            "https://example.com/applications": 'masterbatch',
            "https://example.com/about": 'polymer distributor',
            "https://example.com/contact": 'sales@example.com',
        }
        r = PWR.research_website("example.com", self.products, fetcher=lambda u: docs[u])
        self.assertEqual(len(r["pages"]), 3)
        self.assertEqual(
            [p["page_type"] for p in r["pages"]],
            ["homepage","contact","products"],
        )

    def test_default_three_pages_capture_contact_and_product_even_with_team_and_about(self):
        docs={
            "https://example.com/": (
                '<a href="/about">About</a><a href="/team">Team</a>'
                '<a href="/contact">Contact</a><a href="/products">Products</a>'
                '<a href="https://other.example.net/products">External supplier</a>'
            ),
            "https://example.com/about":"Corporate introduction",
            "https://example.com/team":"Our directors",
            "https://example.com/contact":"Sales enquiries sales@example.com",
            "https://example.com/products":(
                "Our products include Antioxidant 1010 and UV stabilizers "
                "supplied for plastic masterbatch producers."
            ),
        }
        requests=[]
        def fetch(url):
            requests.append(url)
            return docs[url]
        out=PWR.research_website("example.com",self.products,fetcher=fetch)
        self.assertEqual(requests,[
            "https://example.com/",
            "https://example.com/contact",
            "https://example.com/products",
        ])
        self.assertIn("sales@example.com",out["emails"])
        self.assertTrue(any(
            m["product_code"]=="AO-1010" and m["match_type"]=="strong"
            for m in out["matches"]
        ))
        self.assertEqual(len(out["pages"]),PWR.DEFAULT_MAX_PAGES)
        self.assertNotIn("https://other.example.net/products",requests)

    def test_localized_product_and_contact_navigation_uses_same_three_page_budget(self):
        docs={
            "https://example.com/":(
                '<a href="/azienda">About</a>'
                '<a href="/contatti">Contatti</a>'
                '<a href="/prodotti">Prodotti</a>'
            ),
            "https://example.com/contatti":"Informazioni email: info@example.com",
            "https://example.com/prodotti":(
                "La nostra azienda produce additivi e antiossidanti "
                "per materie plastiche."
            ),
        }
        visited=[]
        def fetch(url):
            visited.append(url)
            return docs[url]
        out=PWR.research_website("example.com",self.products,fetcher=fetch)
        self.assertEqual(visited,[
            "https://example.com/",
            "https://example.com/contatti",
            "https://example.com/prodotti",
        ])
        self.assertEqual(
            [p["page_type"] for p in out["pages"]],
            ["homepage","contact","products"],
        )

    def test_http_redirect_must_remain_on_company_domain(self):
        from unittest.mock import patch
        class Response:
            def __init__(self,status,headers,text=""):
                self.status_code=status
                self.headers=headers
                self.text=text
            def raise_for_status(self):
                if self.status_code>=400:
                    raise RuntimeError("unexpected HTTP error")
            def __enter__(self):return self
            def __exit__(self,*_):pass
            def iter_text(self,chunk_size=65536):
                for i in range(0,len(self.text),chunk_size):
                    yield self.text[i:i+chunk_size]
        class Client:
            def __init__(self,responses):
                self.responses=responses
                self.requests=[]
            def __enter__(self):
                return self
            def __exit__(self,*args):
                pass
            def stream(self,method,url):
                assert method=="GET"
                self.requests.append(url)
                return self.responses[url]
        start="https://example.com/contact"
        outside="https://outside.example.net/contact"
        external=Client({
            start:Response(302,{"location":outside}),
            outside:Response(200,{"content-type":"text/html"},"sales@outside.example.net"),
        })
        with patch.object(PWR.httpx,"Client",return_value=external):
            with self.assertRaisesRegex(ValueError,"outside official company domain"):
                PWR._default_fetch(start)
        self.assertEqual(external.requests,[start])
        inside="https://example.com/en/contact"
        allowed=Client({
            start:Response(301,{"location":"/en/contact"}),
            inside:Response(200,{"content-type":"text/html"},"info@example.com"),
        })
        with patch.object(PWR.httpx,"Client",return_value=allowed):
            self.assertEqual(PWR._default_fetch(start),"info@example.com")
        self.assertEqual(allowed.requests,[start,inside])

    def test_secondary_page_contact_discovery_with_same_three_page_cap(self):
        docs={
            "https://example.com/":(
                '<a href="/products">Our polymer solutions</a>'
                '<a href="/about">Company profile</a>'
            ),
            "https://example.com/products":(
                'We manufacture polymer masterbatch compounds for converters. '
                '<a href="/sales/contacto">Contact sales team</a>'
                '<a href="https://outside.example.net/contact">Wrong domain</a>'
            ),
            "https://example.com/about":"We supply plastic compounds.",
            "https://example.com/sales/contacto":(
                "For inquiries, email ventas@example.com. "
                "Industrial polymers, engineered compounding."
            ),
        }
        visited=[]
        def fetch(url):
            visited.append(url)
            return docs[url]
        r=PWR.research_website("example.com",self.products,fetcher=fetch)
        self.assertEqual(visited,[
            "https://example.com/",
            "https://example.com/products",
            "https://example.com/sales/contacto",
        ])
        self.assertEqual(len(r["pages"]),PWR.DEFAULT_MAX_PAGES)
        self.assertEqual(r["pages"][2]["page_type"],"contact")
        self.assertIn("ventas@example.com",r["emails"])
        self.assertNotIn("https://outside.example.net/contact",visited)

    def test_large_official_html_is_allowed_only_within_strict_new_ceiling(self):
        from unittest.mock import patch
        class Response:
            status_code=200
            headers={"content-type":"text/html; charset=utf-8"}
            def __init__(self, text): self.text=text
            def raise_for_status(self): pass
            def __enter__(self):return self
            def __exit__(self,*_):pass
            def iter_text(self,chunk_size=65536):
                for i in range(0,len(self.text),chunk_size):
                    yield self.text[i:i+chunk_size]
        class Client:
            def __init__(self, text): self.text=text
            def __enter__(self): return self
            def __exit__(self,*_): pass
            def stream(self,method,_url):
                assert method=="GET"
                return Response(self.text)
        source="https://mock-corp.example/products"
        # Inline CSS/script is a normal reason for an HTML page to exceed
        # 256K characters. The parser ignores it, but provenance stays
        # attached to the complete original page rather than a truncation.
        allowed=("<html><script>"+("x"*320000)+"</script>"
                 "<body><h1>Polymer Film</h1></body></html>")
        with patch.object(PWR.httpx,"Client",return_value=Client(allowed)):
            body=PWR._default_fetch(source)
        self.assertIn("Polymer Film",body)
        visible,_=PWR._parse_html(body)
        self.assertIn("Polymer Film",visible)
        self.assertNotIn("xxxx",visible)
        oversized="<html>"+("z"*(PWR.MAX_OFFICIAL_DOCUMENT_CHARS+1))+"</html>"
        with patch.object(PWR.httpx,"Client",return_value=Client(oversized)):
            with self.assertRaisesRegex(ValueError,"official visible document exceeds semantic size cap"):
                PWR._default_fetch(source)

    def test_very_large_script_is_skipped_but_real_late_product_and_contact_survive(self):
        from unittest.mock import patch
        huge=("<html><head><script>"+("window.stuff='x';"*250000)+
              "</script><style>"+("body{}"*100000)+"</style></head>"
              '<body><a href="/contact">Contact</a>'
              '<main><h1>Industrial Polymer Film Manufacturer</h1>'
              '<p>We manufacture polyethylene films and packaging.</p>'
              '<a href="mailto:sales@mock-corp.example">Email</a>'
              '<a href="/products">Our products</a></main></body></html>')
        class Response:
            status_code=200
            headers={"content-type":"text/html; charset=utf-8"}
            def __enter__(self):return self
            def __exit__(self,*_):pass
            def raise_for_status(self):pass
            def iter_text(self,chunk_size=65536):
                for i in range(0,len(huge),chunk_size):
                    yield huge[i:i+chunk_size]
        class Client:
            def __enter__(self):return self
            def __exit__(self,*_):pass
            def stream(self,method,url):return Response()
        with patch.object(PWR.httpx,"Client",return_value=Client()):
            body=PWR._default_fetch("https://mock-corp.example/")
        self.assertLess(len(body),2000)
        text,links=PWR._parse_html(body)
        self.assertIn("polyethylene films",text)
        self.assertNotIn("window.stuff",text)
        self.assertIn(("/contact","Contact"),links)
        self.assertIn(("/products","Our products"),links)
        self.assertIn("sales@mock-corp.example",text)
        output=PWR.research_website("mock-corp.example",self.products,
                                    fetcher=lambda url: body,max_pages=1)
        self.assertEqual(output["pages"][0]["url"],"https://mock-corp.example/")
        self.assertIn("sales@mock-corp.example",output["emails"])

    def test_streaming_hard_limit_rejects_unread_document_and_never_pretends_evidence(self):
        from unittest.mock import patch
        class Response:
            status_code=200
            headers={"content-type":"text/html"}
            def __enter__(self):return self
            def __exit__(self,*_):pass
            def raise_for_status(self):pass
            def iter_text(self,chunk_size=65536):
                yield '<body><p>Business in plastics</p><script>'
                yield "a"*50000
                yield "</script></body>"
        class Client:
            def __enter__(self):return self
            def __exit__(self,*_):pass
            def stream(self,method,url):return Response()
        with patch.object(PWR,"MAX_OFFICIAL_STREAM_BYTES",20000),\
             patch.object(PWR.httpx,"Client",return_value=Client()):
            with self.assertRaisesRegex(ValueError,"hard streaming size cap"):
                PWR._default_fetch("https://mock-corp.example/")

    def test_nested_relative_japanese_contact_link_does_not_escape_domain(self):
        docs={
            "https://example.com/":'<a href="/jp/about/">会社概要</a>',
            "https://example.com/jp/about/":(
                '<a href="../お問い合わせ">お問い合わせ</a>'
                '<a href="javascript:alert(1)">Not a contact</a>'
                '<a href="https://foreign.example/contact">Not our company</a>'
            ),
            "https://example.com/jp/お問い合わせ":"info@example.com",
        }
        visited=[]
        out=PWR.research_website(
            "example.com",self.products,
            fetcher=lambda url:(visited.append(url) or docs[url]),
        )
        self.assertEqual(visited,[
            "https://example.com/","https://example.com/jp/about/",
            "https://example.com/jp/お問い合わせ",
        ])
        self.assertEqual(len(out["pages"]),3)
        self.assertIn("info@example.com",out["emails"])

    def test_secondary_link_ignored_when_product_page_already_has_company_mailbox(self):
        docs={
            "https://example.com/":(
                '<a href="/products">Products</a><a href="/about">About</a>'
            ),
            "https://example.com/products":(
                "Our additives sales@example.com "
                '<a href="/contact">Contact</a>'
            ),
            "https://example.com/about":"Polymer compounds.",
            "https://example.com/contact":"info@example.com",
        }
        calls=[]
        result=PWR.research_website(
            "example.com",self.products,
            fetcher=lambda u:(calls.append(u) or docs[u]),
        )
        self.assertEqual(calls,[
            "https://example.com/","https://example.com/products",
            "https://example.com/about",
        ])
        self.assertEqual(len(result["pages"]),3)
        self.assertIn("sales@example.com",result["emails"])

    def test_unavailable_product_page_falls_back_to_next_same_domain_link(self):
        docs={
            "https://example.com/":(
                '<a href="/contact">Contact</a>'
                '<a href="/products">Products</a>'
                '<a href="/team">Team</a>'
            ),
            "https://example.com/contact":"info@example.com",
            "https://example.com/team":"Our technical management and R&D team",
        }
        visited=[]
        def fetch(url):
            visited.append(url)
            if url not in docs:raise RuntimeError("page unavailable")
            return docs[url]
        out=PWR.research_website("example.com",self.products,fetcher=fetch)
        self.assertEqual(visited,[
            "https://example.com/","https://example.com/contact",
            "https://example.com/products","https://example.com/team",
        ])
        self.assertEqual(len(out["pages"]),3)
        self.assertEqual(len(out["errors"]),1)
        self.assertIn("info@example.com",out["emails"])

    def test_product_overview_outranks_deep_grade_and_preserves_public_inbox(self):
        pages={
            "https://example.com/":(
                '<a href="/contact.html">Contact</a>'
                '<a href="/additives/product-variants.html">Our products</a>'
                '<a href="/products.html">Products</a>'),
            "https://example.com/contact.html":"General phone 1 800 444 3333",
            "https://example.com/additives/product-variants.html":"Antioxidants",
            "https://example.com/products.html":(
                "Polymer processing additives; email us info@example.com"),
        }
        result=PWR.research_website(
            "example.com",self.products,fetcher=lambda u:pages[u],max_pages=3)
        self.assertEqual([p["url"] for p in result["pages"]],[
            "https://example.com/",
            "https://example.com/contact.html",
            "https://example.com/products.html",
        ])
        self.assertIn("info@example.com",result["emails"])
        self.assertTrue(any(c.get("email")=="info@example.com"
                            for c in result["contacts"]))

    def test_two_page_cap_preserves_contact_first_and_never_fetches_product(self):
        links=[
            ("/contact","Contact"),
            ("/team","Management"),
            ("/products","Products"),
        ]
        prioritized=PWR._balanced_research_links(
            "https://example.com/",links,2,
        )
        self.assertEqual(prioritized[0][1],"contact")
        out=PWR.research_website("example.com",self.products,max_pages=2,
            fetcher=lambda u:{
                "https://example.com/":(
                    '<a href="/contact">Contact</a>'
                    '<a href="/products">Products</a>'
                ),
                "https://example.com/contact":"info@example.com",
            }[u])
        self.assertEqual(
            [p["page_type"] for p in out["pages"]],
            ["homepage","contact"],
        )

    def test_contact_research_prioritizes_contact_pages_and_extracts_explicit_channels(self):
        docs = {
            "https://example.com/": '<a href="/products">Products</a><a href="/contact-us">Contact</a><a href="/team">Team</a>',
            "https://example.com/contact-us": 'Ms. Alice Nguyen - Procurement Manager alice@example.com WhatsApp +84 912 345 678',
            "https://example.com/team": '<a href="https://www.linkedin.com/in/alice-nguyen/?trk=x">Alice LinkedIn</a>',
            "https://example.com/products": 'Antioxidant 1010',
        }
        calls=[]
        def fetch(url): calls.append(url); return docs[url]
        r=PWR.research_website('example.com',self.products,fetcher=fetch,max_pages=3)
        self.assertEqual(calls[1], 'https://example.com/contact-us')
        self.assertEqual(r['contact_research_status'],'contact_found')
        c=next(x for x in r['contacts'] if x.get('email')=='alice@example.com')
        self.assertEqual(c['role_type'],'procurement')
        self.assertEqual(c['whatsapp'], '+84 912 345 678')
        self.assertEqual(c['source_type'],'company_contact_page')
        self.assertEqual(c['verification_status'], 'verified')
        self.assertIn('official_company_source', c['verification_signals_json'])

    def test_explicit_wa_me_link_marks_only_matching_phone_as_whatsapp(self):
        docs={
          'https://example.com/':'<a href="/contact">Contact</a>',
          'https://example.com/contact':'sales@example.com +91 98122 88460 +91 70156 51522 <a href="https://wa.me/919812288460?text=hello">WhatsApp</a>',
        }
        r=PWR.research_website('example.com',self.products,fetcher=lambda u:docs[u],max_pages=2)
        c=next(x for x in r['contacts'] if x.get('phone') and '98122' in x['phone'])
        self.assertEqual(c['whatsapp'],'+919812288460')
        other=next(x for x in r['contacts'] if x.get('phone') and '70156' in x['phone'])
        self.assertIsNone(other['whatsapp'])

    def test_multiple_contact_channels_are_not_paired_by_list_index(self):
        docs={
          'https://example.com/':'<a href="/contact">Contact</a>',
          'https://example.com/contact':'info@example.com HQ +61 433 833 053 Pakistan +92 300 9422704 sales@example.com Sales +92 333 4335558 <a href="https://wa.me/923334335558">WhatsApp</a>',
        }
        r=PWR.research_website('example.com',self.products,fetcher=lambda u:docs[u],max_pages=2)
        info=next(x for x in r['contacts'] if x.get('email')=='info@example.com')
        sales=next(x for x in r['contacts'] if x.get('email')=='sales@example.com')
        self.assertIsNone(info.get('phone')); self.assertIsNone(info.get('whatsapp'))
        self.assertIsNone(sales.get('phone')); self.assertIsNone(sales.get('whatsapp'))
        phones={x.get('phone') for x in r['contacts'] if x.get('phone')}
        wa=next(x for x in r['contacts'] if x.get('phone')=='+92 333 4335558')
        self.assertEqual(wa.get('whatsapp'),'+923334335558')
        self.assertIn('+61 433 833 053',phones); self.assertIn('+92 300 9422704',phones)

    def test_plain_phone_is_not_assumed_whatsapp_and_page_failure_is_nonfatal(self):
        docs={
            'https://example.com/':'<a href="/contact">Contact</a><a href="/team">Team</a>',
            'https://example.com/contact':'info@example.com +84 912 345 678',
        }
        def fetch(url):
            if url.endswith('/team'): raise RuntimeError('team unavailable')
            return docs[url]
        r=PWR.research_website('example.com',self.products,fetcher=fetch,max_pages=3)
        c=next(x for x in r['contacts'] if x.get('email')=='info@example.com')
        self.assertIsNone(c['whatsapp'])
        self.assertEqual(c['role_type'],'general')
        self.assertEqual(r['contact_research_status'],'general_contact_only')
        self.assertEqual(len(r['errors']),1)

    def test_contact_phone_extraction_rejects_fax_and_equipment_output(self):
        docs={
          'https://example.com/':'<a href="/contact">Contact</a><a href="/about">About</a>',
          'https://example.com/contact':'Tel: +971 4 456 0833 Fax: +971 4 456 0834 info@example.com',
          'https://example.com/about':'Twin screw output 800-1200kg/hr. Sales: sales@example.com',
        }
        r=PWR.research_website('example.com',self.products,fetcher=lambda u:docs[u],max_pages=3)
        phones=[c.get('phone') for c in r['contacts'] if c.get('phone')]
        self.assertIn('+971 4 456 0833',phones); self.assertNotIn('+971 4 456 0834',phones); self.assertNotIn('800-1200',phones)
        sales=next(c for c in r['contacts'] if c.get('email')=='sales@example.com'); self.assertEqual(sales['role_type'],'sales_referral')

    def test_persist_deduplicates_returned_rows_as_well_as_database_rows(self):
        now=db.now_str(); self.conn.execute("INSERT INTO prospect_candidates(id,company_name,normalized_name,created_at,updated_at) VALUES(?,?,?,?,?)",('PRO-DUP','Dup Co','dup co',now,now)); self.conn.commit()
        c={'email':'info@example.com','source_type':'company_contact_page','source_url':'https://example.com/contact','source_text':'info@example.com'}
        saved=PWR.persist_researched_contacts(self.conn,'PRO-DUP',{'contact_research_status':'general_contact_only','contacts':[c,c,c]})
        self.assertEqual(len(saved),1); self.assertEqual(self.conn.execute("select count(*) from prospect_contacts where candidate_id='PRO-DUP'").fetchone()[0],1)

    def test_role_does_not_cross_contact_section_boundaries(self):
        docs={
          'https://example.com/':'Performance Colour Systems Directors A Person (Managing Director) Certifications BEE ISO CONTACT INFO +27 11 961 2700 info@example.com',
        }
        r=PWR.research_website('example.com',self.products,fetcher=lambda u:docs[u],max_pages=1)
        info=next(c for c in r['contacts'] if c.get('email')=='info@example.com')
        phone=next(c for c in r['contacts'] if c.get('phone'))
        self.assertEqual(info['role_type'],'general'); self.assertIsNone(info['job_title'])
        self.assertEqual(phone['role_type'],'unknown'); self.assertIsNone(phone['job_title'])

    def test_agency_block_does_not_inherit_previous_sales_role(self):
        docs={
          'https://example.com/':'Sales Ivan Cecil Internal Sales Tafflene Govender Agencies: Zambia Proplast Ltd +260 21 123 4595',
        }
        r=PWR.research_website('example.com',self.products,fetcher=lambda u:docs[u],max_pages=1)
        phone=next(c for c in r['contacts'] if c.get('phone'))
        self.assertEqual(phone['role_type'],'unknown'); self.assertIsNone(phone['job_title'])

    def test_bare_product_navigation_does_not_become_contact_job_title(self):
        docs={
          'https://example.com/':'PVC PRODUCTS DOWNLOAD PRODUCT RANGE +27 31 791 0600',
        }
        r=PWR.research_website('example.com',self.products,fetcher=lambda u:docs[u],max_pages=1)
        phone=next(c for c in r['contacts'] if c.get('phone'))
        self.assertEqual(phone['role_type'],'unknown'); self.assertIsNone(phone['job_title'])

    def test_role_keyword_must_be_near_contact_channel(self):
        docs={
          'https://example.com/':'<a href="/about">About</a>',
          'https://example.com/about':'Sales Office in Dubai. Our technical laboratory serves customers. ' + ('X '*100) + 'info@example.com +971 4 555 1212',
        }
        r=PWR.research_website('example.com',self.products,fetcher=lambda u:docs[u],max_pages=2)
        info=next(c for c in r['contacts'] if c.get('email')=='info@example.com'); self.assertEqual(info['role_type'],'general'); self.assertIsNone(info['job_title'])

    def test_navigation_rd_label_does_not_become_phone_role_or_fake_name(self):
        docs={
          'https://example.com/':'<a href="/contact">Contact</a>',
          'https://example.com/contact':'Industries Batteries E & E Automobiles Rubber Miscellaneous Compounds R&D CONTACT US CONTACT US Call us at : +91 2066359377',
        }
        r=PWR.research_website('example.com',self.products,fetcher=lambda u:docs[u],max_pages=2)
        c=next(x for x in r['contacts'] if x.get('phone'))
        self.assertIsNone(c['name']); self.assertIsNone(c['job_title']); self.assertEqual(c['role_type'],'unknown')

    def test_footer_role_after_corporate_phone_does_not_relabel_phone(self):
        docs={
          'https://example.com/':'<a href="/contact">Contact</a>',
          'https://example.com/contact':'Corporate Headquarters DIC Corporation Business Support Department Tel No : +81-(3) 6733-3000 Technical Center Contact Us',
        }
        r=PWR.research_website('example.com',self.products,fetcher=lambda u:docs[u],max_pages=2)
        c=next(x for x in r['contacts'] if x.get('phone'))
        self.assertIsNone(c['job_title']); self.assertEqual(c['role_type'],'unknown')

    def test_explicit_name_title_separator_still_extracts_person(self):
        docs={
          'https://example.com/':'<a href="/contact">Contact</a>',
          'https://example.com/contact':'Ms. Alice Nguyen - Procurement Manager alice@example.com',
        }
        r=PWR.research_website('example.com',self.products,fetcher=lambda u:docs[u],max_pages=2)
        c=next(x for x in r['contacts'] if x.get('email')=='alice@example.com')
        self.assertEqual(c['name'],'Alice Nguyen'); self.assertEqual(c['role_type'],'procurement')

    def test_persist_researched_contacts_updates_candidate_status_without_accepting(self):
        now=db.now_str()
        self.conn.execute("INSERT INTO prospect_candidates(id,company_name,normalized_name,created_at,updated_at) VALUES(?,?,?,?,?)",('PRO-WEB','Web Co','web co',now,now)); self.conn.commit()
        research={'contact_research_status':'contact_found','contacts':[{'name':'Alice','job_title':'Procurement Manager','role_type':'procurement','email':'Alice@Example.com','source_type':'company_contact_page','source_url':'https://example.com/contact','source_text':'Alice Procurement Manager','confidence':.85,'verification_status':'likely'}]}
        saved=PWR.persist_researched_contacts(self.conn,'PRO-WEB',research)
        self.assertEqual(len(saved),1); self.assertEqual(saved[0]['verification_status'],'likely')
        self.assertEqual(saved[0]['email'],'alice@example.com')
        status=self.conn.execute("SELECT contact_research_status FROM prospect_candidates WHERE id='PRO-WEB'").fetchone()[0]
        self.assertEqual(status,'contact_found')

    def test_template_placeholder_channels_are_not_contacts(self):
        docs={
          'https://example.test/':'<a href="mailto:contact@example.com">contact@example.com</a><a href="https://www.linkedin.com/yourpage">LinkedIn</a> Phone +1 234 567 890',
        }
        r=PWR.research_website('example.test',self.products,fetcher=lambda u:docs[u],max_pages=1)
        self.assertFalse(any(c.get('email')=='contact@example.com' for c in r['contacts']))
        self.assertFalse(any((c.get('linkedin') or '').rstrip('/').endswith('/yourpage') for c in r['contacts']))
        self.assertFalse(any(__import__('re').sub(r'\D','',c.get('phone') or '')=='1234567890' for c in r['contacts']))

    def test_malaysia_registration_tax_numbers_are_not_phones(self):
        vals=PWR._phone_candidates("Company No. 199101005598 SST No: B16-2506-22000037 TIN No: C4894469060 Tel +603-5103 4557")
        digits=[__import__('re').sub(r"\D","",x) for x in vals]
        self.assertIn("60351034557",digits)
        self.assertNotIn("199101005598",digits)
        self.assertNotIn("16250622000037",digits)
        self.assertNotIn("4894469060",digits)

    def test_thai_switchboard_range_keeps_first_line_and_skips_fax(self):
        vals=PWR._phone_candidates("Tel. +66 (0)2-867-7771-4 Fax. +66 (0)2-867-7770")
        digits=[__import__('re').sub(r"\D","",x) for x in vals]
        self.assertIn("66028677771",digits)
        self.assertNotIn("660286777714",digits)
        self.assertNotIn("66028677770",digits)

    def test_multiple_local_phones_are_not_concatenated_into_one_number(self):
        vals=PWR._phone_candidates("Phone : (6221) 87916450 87916509 - 87916516 Other (021) 5521968 (021) 5521969")
        digits=[__import__('re').sub(r"\D","",x) for x in vals]
        self.assertIn("622187916450",digits)
        self.assertIn("0215521968",digits)
        self.assertIn("0215521969",digits)
        self.assertFalse(any(len(x)>15 for x in digits))

    def test_year_and_event_ranges_are_not_phone_numbers(self):
        vals=PWR._phone_candidates("All contents 1999-2016. ISO 9001-2008. IGATEX 2006 26-29 April. Call (21) 255-0093-98")
        digits=[__import__('re').sub(r"\D","",x) for x in vals]
        self.assertIn("21255009398",digits)
        self.assertNotIn("19992016",digits)
        self.assertNotIn("90012008",digits)
        self.assertNotIn("20062629",digits)

    def test_local_area_phone_stops_before_adjacent_slider_numbers(self):
        vals=PWR._phone_candidates("İletişim (322) 394 39 90 01 23 Senelik Tecrübe")
        digits=[__import__('re').sub(r"\D","",x) for x in vals]
        self.assertIn("3223943990",digits)
        self.assertNotIn("32239439900123",digits)

    def test_international_and_local_mobile_list_are_split(self):
        vals=PWR._phone_candidates("Mobile: +20 1026000019 - 01026000020 Email")
        digits=[__import__('re').sub(r"\D","",x) for x in vals]
        self.assertIn("201026000019",digits)
        self.assertIn("01026000020",digits)
        self.assertFalse(any(len(x)>15 for x in digits))

    def test_local_3_3_4_phone_stops_before_street_number(self):
        vals=PWR._phone_candidates("Head Office 011 452 6940 38 Mopedi Road")
        digits=[__import__('re').sub(r"\D","",x) for x in vals]
        self.assertIn("0114526940",digits)
        self.assertNotIn("011452694038",digits)

    def test_south_africa_mobile_stops_before_street_number(self):
        vals=PWR._phone_candidates("Call +27 82 850 9483 89 Blue Crane Street Hermanus")
        digits=[__import__('re').sub(r"\D","",x) for x in vals]
        self.assertIn("27828509483", digits)
        self.assertNotIn("2782850948389", digits)

    def test_vat_registration_number_is_not_extracted_as_phone(self):
        vals=PWR._phone_candidates("Tel +27 31 791 0600 VAT: 4850218522")
        digits=[__import__('re').sub(r"\D","",x) for x in vals]
        self.assertIn("27317910600", digits)
        self.assertNotIn("4850218522", digits)

    def test_indonesian_warehouse_block_range_is_not_extracted_as_phone(self):
        vals=PWR._phone_candidates("Factory Pergudangan Safe n Lock Blok A 1269-1271 Jl. Lingkar Timur KM5.5 Sidoarjo")
        digits=[__import__('re').sub(r"\D","",x) for x in vals]
        self.assertNotIn("12691271", digits)
        real=PWR._phone_candidates("Phone 1269-1271")
        self.assertIn("12691271", [__import__('re').sub(r"\D","",x) for x in real])

    def test_unclosed_support_hours_suffix_is_trimmed_from_phone(self):
        vals=PWR._phone_candidates("WhatsApp Support +91 98122-88460 / +91 70156-51522 (24/7 Response)")
        digits=[__import__('re').sub(r"\D","",x) for x in vals]
        self.assertIn("917015651522", digits)
        self.assertNotIn("91701565152224", digits)

    def test_cas_registry_number_is_not_extracted_as_phone(self):
        vals=PWR._phone_candidates("Antioxidant 626 CAS 26741-53-7 Antioxidant 168 CAS 31570-04-4 Tel +86 531 8866 7470")
        digits=[__import__('re').sub(r"\D","",x) for x in vals]
        self.assertIn("8653188667470", digits)
        self.assertNotIn("26741537", digits)
        self.assertNotIn("31570044", digits)

    def test_brazilian_cnpj_is_not_extracted_as_phone(self):
        vals=PWR._phone_candidates("Contato +55 11 4552-6882 CNPJ: 45.123.456.0001-87")
        digits=[__import__('re').sub(r"\D","",x) for x in vals]
        self.assertIn("551145526882", digits)
        self.assertNotIn("45123456000187", digits)

    def test_hidden_mailto_link_is_extracted_as_email_channel(self):
        docs={'https://example.com/':'<p>Cape Town Regional Sales Manager Chris Botha <a href="mailto:cbotha@example.com">Email Chris</a> +27 76 011 5768</p>'}
        r=PWR.research_website('example.com',self.products,fetcher=lambda u:docs[u],max_pages=1)
        self.assertIn('cbotha@example.com',r['emails'])
        self.assertTrue(any(c.get('email')=='cbotha@example.com' for c in r['contacts']))

    def test_hyphenated_international_phone_stops_before_adjacent_number(self):
        vals=PWR._phone_candidates("Call +27-31-500-1755 21 Industrial Road")
        digits=[__import__('re').sub(r"\D","",x) for x in vals]
        self.assertIn("27315001755",digits)
        self.assertNotIn("2731500175521",digits)

    def test_international_area_phone_stops_before_adjacent_slider_numbers(self):
        vals=PWR._phone_candidates("İletişim +90(322) 394 39 90 01 23 Senelik Tecrübe")
        digits=[__import__('re').sub(r"\D","",x) for x in vals]
        self.assertIn("903223943990",digits)
        self.assertNotIn("9032239439900123",digits)

    def test_certificate_ids_and_calendar_dates_are_not_phone_numbers(self):
        vals=PWR._phone_candidates("Belgelerimiz ISO 9001 2015 ISO 10002-2018 ISO 14001-2015 PAH-CC-210139508 Reach - TURT210139150 rohs-CC-210139509 Event 08.10.2025 – 15.10.2025 Phone +90 534 261 56 00")
        digits=[__import__('re').sub(r"\D","",x) for x in vals]
        self.assertIn("905342615600",digits)
        for fake in ("90012015","100022018","140012015","210139508","210139150","210139509","08102025","15102025"):
            self.assertNotIn(fake,digits)

    def test_compact_dates_and_buddhist_year_ranges_are_not_phones(self):
        vals=PWR._phone_candidates("News 24 09 2026, 26/06/2026, 2026-07-03; report 2550-2549; Tel 0 2763 7999")
        digits=[__import__('re').sub(r"\D","",x) for x in vals]
        for fake in ("24092026","26062026","20260703","25502549"):
            self.assertNotIn(fake,digits)
        self.assertIn("027637999",digits)

    def test_brazilian_cep_is_not_phone_and_explicit_whatsapp_link_creates_channel(self):
        docs={'https://example.com/':'<p>CEP 05163-060</p><p>Tel.: 11 3465-4664</p><a href="https://wa.me/5511984891076">Commercial WhatsApp</a>'}
        r=PWR.research_website('example.com',self.products,fetcher=lambda u:docs[u],max_pages=1)
        digits=[__import__('re').sub(r"\D","",c.get('phone') or '') for c in r['contacts']]
        self.assertNotIn('05163060',digits)
        self.assertTrue(any(c.get('whatsapp')=='+5511984891076' for c in r['contacts']))

    def test_select_country_options_do_not_pollute_visible_text(self):
        text,links=PWR._parse_html('<h1>Kafrit Israel</h1><select><option>Israel</option><option>Korea</option><option>Thailand</option></select><p>Kibbutz Kfar Aza</p>')
        self.assertIn('Kafrit Israel',text)
        self.assertIn('Kibbutz Kfar Aza',text)
        self.assertNotIn('Korea',text)
        self.assertNotIn('Thailand',text)

    def test_nrj_style_cloudflare_gateway_and_management_team_are_structured(self):
        docs={
          'https://nrjltd.com/': '''
            <div class="call-us-text"><h4 class="title">Mobile</h4>
              <a href="tel:+8801718277222">+880 1718 277 222</a></div>
            <div class="call-us-text"><h4 class="title">Phone</h4>
              <a href="tel:+8802222271390">+880 2222271390</a></div>
            <div class="mail-us-text"><h4 class="title">Mail</h4>
              <span class="details"><a href="/cdn-cgi/l/email-protection#x">
                <span class="__cf_email__" data-cfemail="0c65626a634c627e66607868226f6361">[email protected]</span>
              </a></span></div>
            <a href="/About/Management.html">Management Team</a>
            NRJ Limited is a filler masterbatch and compounds manufacturer.
          ''',
          'https://nrjltd.com/About/Management.html': '''
            <div class="indurance-team-item">
              <div class="team-image"><a href="https://www.linkedin.com/in/mohammad-naeem-79aa6a1bb/">LinkedIn</a></div>
              <div class="team-content"><h6 class="title">Mr. Md. Naeem Hossen Rony</h6><span class="designation">Director</span></div>
            </div>
            <div class="indurance-team-item">
              <div class="team-content"><h6 class="title">Mr. Iqbal Chowdhury</h6><span class="designation">AGM- SALES &amp; MARKETTING</span></div>
            </div>
          ''',
        }
        r=PWR.research_website('nrjltd.com',self.products,fetcher=lambda u:docs[u],max_pages=2)
        gateway=next(c for c in r['contacts'] if c.get('email')=='info@nrjltd.com')
        self.assertEqual(__import__('re').sub(r'\D','',gateway['phone']),'8801718277222')
        self.assertIsNone(gateway['whatsapp'])
        self.assertTrue(gateway['is_gateway'])
        self.assertIn('official company',gateway['gateway_reason'])
        naeem=next(c for c in r['contacts'] if c.get('name')=='Mr. Md. Naeem Hossen Rony')
        self.assertEqual(naeem['job_title'],'Director')
        self.assertEqual(naeem['role_type'],'management')
        self.assertEqual(naeem['linkedin'].rstrip('/'),'https://www.linkedin.com/in/mohammad-naeem-79aa6a1bb')
        iqbal=next(c for c in r['contacts'] if c.get('name')=='Mr. Iqbal Chowdhury')
        self.assertIn('AGM-',iqbal['job_title'])
        self.assertEqual(iqbal['role_type'],'sales_referral')
        self.assertEqual(r['contact_research_status'],'contact_found')

    def test_fetch_failure_is_recorded_not_invented(self):
        def fail(_url):
            raise RuntimeError("network down")

        r = PWR.research_website("https://broken.example", self.products, fetcher=fail)
        self.assertEqual(r["pages"], [])
        self.assertEqual(r["matches"], [])
        self.assertEqual(r["company_type"], None)
        self.assertEqual(r["contact_research_status"], "needs_manual_review")
        self.assertEqual(len(r["errors"]), 1)

    def test_intro_sentence_procurement_does_not_leak_to_next_department_email(self):
        docs = {
            "https://elachem.example/": (
                "<p>Our team covers materials and applications, R&amp;D, regulatory affairs, "
                "sustainability, plant &amp; production and procurement.</p>"
                "<h3>Polyurethane Systems</h3>"
                "<p>marco.valieri@elachem.example</p>"
                "<h3>Plant &amp; Production</h3>"
                "<p>giuseppe.galante@elachem.example</p>"
                "<h3>Procurement</h3>"
                "<p>marco.calzoni@elachem.example</p>"
            )
        }
        r = PWR.research_website("elachem.example", self.products, fetcher=lambda u: docs[u], max_pages=1)
        by_email = {c["email"]: c for c in r["contacts"] if c.get("email")}
        self.assertIn("marco.valieri@elachem.example", by_email)
        self.assertIn("marco.calzoni@elachem.example", by_email)
        # Intro prose "...and procurement." must NOT label Polyurethane Systems contact as procurement
        self.assertNotEqual(by_email["marco.valieri@elachem.example"].get("role_type"), "procurement")
        self.assertIsNone(by_email["marco.valieri@elachem.example"].get("job_title"))
        # Direct "Procurement" section heading MUST still label the actual procurement email
        self.assertEqual(by_email["marco.calzoni@elachem.example"].get("role_type"), "procurement")


if __name__ == "__main__":
    unittest.main()
