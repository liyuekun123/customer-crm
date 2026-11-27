import unittest

import prospect_public_source_crawler as C


class PublicSourceCrawlerTests(unittest.TestCase):
    def test_one_internal_profile_hop_returns_only_external_company_site(self):
        pages = {
            "https://source.example/members": """
              <a href="/member/acme">View More</a>
              <a href="https://facebook.com/source">Facebook</a>
            """,
            "https://source.example/member/acme": """
              <h1>Acme Polymer</h1>
              <a href="https://acme-polymer.example/products">Website</a>
              <a href="https://linkedin.com/company/acme">LinkedIn</a>
            """,
        }
        result = C.crawl(
            directory_urls=["https://source.example/members"],
            country="India", product_codes=["AO-1010"],
            provider_id="association_directory", source_type="association_directory",
            fetcher=lambda url: pages[url],
        )
        self.assertEqual([r["url"] for r in result["rows"]], ["https://acme-polymer.example/"])
        self.assertEqual(result["rows"][0]["discovery_path"], "internal_profile")
        self.assertEqual(result["rows"][0]["profile_url"], "https://source.example/member/acme")
        self.assertTrue(all("source.example" not in r["url"] for r in result["rows"]))
        self.assertEqual(result["diagnostics"]["internal_profiles_fetched"], 1)

    def test_direct_external_kept_internal_never_returned_and_utility_blocked(self):
        html = """
          <a href="https://source.example/company/1">Company profile</a>
          <a href="https://real-company.example/about">Real Company</a>
          <a href="https://www.facebook.com/real">Facebook</a>
          <a href="https://maps.google.com/x">Map</a>
        """
        result = C.crawl(
            directory_urls=["https://source.example/list"],
            country="Vietnam", product_codes=[],
            provider_id="exhibition_directory", source_type="exhibition_directory",
            fetcher=lambda _: html,
        )
        self.assertEqual([r["url"] for r in result["rows"]], ["https://real-company.example/"])
        self.assertGreaterEqual(result["diagnostics"]["utility_links_blocked"], 2)

    def test_direct_link_carries_local_company_country_and_product_context(self):
        html = """
          <article class="ex-card">
            <h3>ACME CABLE COMPOUNDS CO., LTD.</h3>
            <span class="pill country">Vietnam</span>
            <div class="tags">LSZH CABLE COMPOUNDS FUNCTIONAL MASTERBATCH</div>
            <a href="https://acme.example/">Website</a>
          </article>
          <article class="ex-card">
            <h3>OTHER MACHINE CO., LTD.</h3>
            <span class="pill country">Germany</span>
            <div class="tags">butt welding machines</div>
            <a href="https://machine.example/">Website</a>
          </article>
        """
        result = C.crawl(
            directory_urls=["https://source.example/list"],
            country="Vietnam", product_codes=["AO-1010"],
            provider_id="exhibition_directory", source_type="exhibition_directory",
            fetcher=lambda _: html,
        )
        first = result["rows"][0]
        self.assertEqual(first["source_company_name"], "ACME CABLE COMPOUNDS CO., LTD.")
        self.assertEqual(first["source_country_clue"], "Vietnam")
        self.assertIn("LSZH CABLE COMPOUNDS", first["source_context_text"])
        self.assertNotIn("OTHER MACHINE", first["source_context_text"])

    def test_profile_fetch_failure_isolated(self):
        pages = {
            "https://source.example/list": """
              <a href="/company/a">A</a>
              <a href="/company/b">B</a>
            """,
            "https://source.example/company/b": '<a href="https://b.example/">B website</a>',
        }
        def fetch(url):
            if url.endswith("/company/a"):
                raise OSError("blocked")
            return pages[url]
        result = C.crawl(
            directory_urls=["https://source.example/list"],
            country="Thailand", product_codes=[],
            provider_id="public_directory", source_type="public_directory",
            fetcher=fetch,
        )
        self.assertEqual([r["url"] for r in result["rows"]], ["https://b.example/"])
        self.assertEqual(result["diagnostics"]["internal_profiles_failed"], 1)

    def test_internal_profile_budget_is_bounded(self):
        source = "https://source.example/list"
        links = "".join(f'<a href="/company/{i}">Company {i}</a>' for i in range(20))
        calls = []
        def fetch(url):
            calls.append(url)
            if url == source:
                return links
            return '<a href="https://external.example/">Website</a>'
        C.crawl(
            directory_urls=[source], country="India", product_codes=[],
            provider_id="public_directory", source_type="public_directory",
            fetcher=fetch, limit=12,
        )
        self.assertLessEqual(len(calls), 1 + C.MAX_INTERNAL_PROFILES)

    def test_private_literal_urls_are_not_fetched(self):
        called = []
        result = C.crawl(
            directory_urls=["http://127.0.0.1/private"],
            country="India", product_codes=[],
            provider_id="public_directory", source_type="public_directory",
            fetcher=lambda url: called.append(url) or "",
        )
        self.assertEqual(result["rows"], [])
        self.assertEqual(called, [])
        self.assertEqual(result["diagnostics"]["directory_pages_failed"], 1)


    def test_malformed_hostname_is_not_returned(self):
        html = '<a href="https://bad.example%20/">Bad Company Ltd.</a><a href="https://good.example/">Good Company Ltd.</a>'
        result = C.crawl(
            directory_urls=["https://source.example/list"],
            country="Thailand", product_codes=[],
            provider_id="public_directory", source_type="public_directory",
            fetcher=lambda _: html,
        )
        self.assertEqual([r["url"] for r in result["rows"]], ["https://good.example/"])


if __name__ == "__main__":
    unittest.main()
