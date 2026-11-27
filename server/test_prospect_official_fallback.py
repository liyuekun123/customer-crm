"""Synthetic crawler tests. No external HTTP or production customer access."""
import unittest

import prospect_website_research as PWR


def urlset(*urls):
    return ('<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/'
            'schemas/sitemap/0.9">'
            +''.join('<url><loc>'+url+'</loc></url>' for url in urls)
            +'</urlset>')


class Official403RecoveryTest(unittest.TestCase):
    def test_home_403_uses_only_fetched_official_subpages(self):
        base="https://cromex-fixture.example"
        docs={
            base+"/robots.txt":"User-agent: *\nSitemap: "+base+"/sitemap.xml",
            base+"/sitemap.xml":urlset(
                base+"/produtos/",base+"/contato/",
                "https://thirdparty.invalid/this-is-not-company-evidence",
                "http://127.0.0.1/admin"),
            base+"/produtos/":"<h1>Official masterbatch additives</h1>"
                              "<p>UV stabilizer and antioxidant masterbatch</p>",
            base+"/contato/":"<p>Contact info@cromex-fixture.example</p>",
        }
        calls=[]
        def fetch(url):
            calls.append(url)
            if url==base+"/":
                raise RuntimeError("403 Forbidden")
            return docs[url]
        result=PWR.research_website(
            base,[],fetcher=fetch,rescue_403=True)
        self.assertEqual(len(result["pages"]),2)
        self.assertTrue(all(p["url"].startswith(base) for p in result["pages"]))
        self.assertIn("info@cromex-fixture.example",result["emails"])
        self.assertNotIn("https://thirdparty.invalid/this-is-not-company-evidence",calls)
        self.assertNotIn("http://127.0.0.1/admin",calls)
        self.assertEqual(result["pages"][0]["page_type"],"contact")
        self.assertIn(base+"/sitemap.xml",calls)
        self.assertNotIn("sitemap.xml",str(result["pages"]))

    def test_sitemap_index_resolves_one_nested_same_domain_sitemap(self):
        base="https://masterbatch-fixture.example"
        index=('<?xml version="1.0"?><sitemapindex>'
               '<sitemap><loc>'+base+'/image-sitemap.xml</loc></sitemap>'
               '<sitemap><loc>'+base+'/page-sitemap.xml</loc></sitemap>'
               '</sitemapindex>')
        docs={
            base+"/robots.txt":"User-agent: *",
            base+"/sitemap.xml":index,
            base+"/page-sitemap.xml":urlset(base+"/contact/"),
            base+"/contact/":"<p>Official company email: info@masterbatch-fixture.example</p>",
        }
        def fetch(url):
            if url==base+"/":raise RuntimeError("HTTP 403")
            return docs[url]
        result=PWR.research_website(base,[],fetcher=fetch,rescue_403=True)
        self.assertEqual([x["url"] for x in result["pages"]],[base+"/contact/"])
        self.assertIn("info@masterbatch-fixture.example",result["emails"])

    def test_everything_403_remains_blocked_no_fabricated_first_party_evidence(self):
        calls=[]
        def blocked(url):
            calls.append(url)
            raise RuntimeError("403 Forbidden")
        result=PWR.research_website(
            "https://blocked-fixture.example",[],
            fetcher=blocked,rescue_403=True)
        self.assertEqual(result["pages"],[])
        self.assertEqual(result["emails"],[])
        self.assertEqual(result["contact_research_status"],"needs_manual_review")
        self.assertLessEqual(len(calls),8)
        self.assertFalse(any("thirdparty" in x for x in calls))

    def test_disabled_by_default_preserves_existing_crawler(self):
        calls=[]
        def blocked(url):
            calls.append(url)
            raise RuntimeError("403 Forbidden")
        result=PWR.research_website(
            "https://blocked-fixture.example",[],fetcher=blocked)
        self.assertEqual(result["pages"],[])
        self.assertEqual(calls,["https://blocked-fixture.example/"])

    def test_trusted_hint_is_attempted_and_only_real_html_becomes_evidence(self):
        page="https://fixture-masterbatch.example/products/uv"
        result=PWR.research_website(
            page,[],exact_official_hint=True,
            fetcher=lambda url:"<h1>Polymer additive masterbatches</h1>")
        self.assertEqual([p["url"] for p in result["pages"]],[page])
        self.assertEqual(
            PWR._official_page_address(
                "https://fixture-masterbatch.example/","https://evil.example/products/"),
            False)
        self.assertFalse(PWR._official_page_address(
            "https://fixture-masterbatch.example/",
            "https://fixture-masterbatch.example:8080/products"))

    def test_robots_disallow_prevents_following_sitemap_prohibited_path(self):
        base="https://safe-fixture.example"
        calls=[]
        def fetch(url):
            calls.append(url)
            if url==base+"/":raise RuntimeError("403 Forbidden")
            return {
                base+"/robots.txt":"User-agent: *\nDisallow: /contact/\n"
                                     "Sitemap: "+base+"/sitemap.xml",
                base+"/sitemap.xml":urlset(base+"/contact/",base+"/products/"),
                base+"/products/":"<h2>Official plastics additives</h2>",
            }[url]
        result=PWR.research_website(base,[],fetcher=fetch,rescue_403=True)
        self.assertNotIn(base+"/contact/",calls)
        self.assertEqual(len(result["pages"]),1)
        self.assertEqual(result["pages"][0]["url"],base+"/products/")

    def test_robots_disallow_root_prevents_all_subpage_fallback(self):
        base="https://private-fixture.example"
        calls=[]
        def fetch(url):
            calls.append(url)
            if url==base+"/":raise RuntimeError("403 Forbidden")
            if url==base+"/robots.txt":return "User-agent: *\nDisallow: /"
            self.fail("robots denied access; never fetch "+url)
        result=PWR.research_website(base,[],fetcher=fetch,rescue_403=True)
        self.assertEqual(calls,[base+"/",base+"/robots.txt"])
        self.assertEqual(result["pages"],[])
        self.assertTrue(any("robots_disallow_all" in e["error"]
                            for e in result["errors"]))


if __name__=="__main__":
    unittest.main()
