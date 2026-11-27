import unittest

import prospect_web_search as PWS


class ProspectWebSearchTests(unittest.TestCase):
    def test_duck_html_parser_uses_visible_target_url(self):
        html = '''<div class="result results_links results_links_deep web-result">
        <h2 class="result__title"><a class="result__a">Alpha Chemicals</a></h2>
        <a class="result__url">alpha.example/products/ao1010</a>
        <a class="result__snippet">Antioxidant 1010 supplier in India.</a></div>'''
        rows = PWS._parse_duck_html(html, 'antioxidant 1010 India supplier', 10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["url"], "https://alpha.example/products/ao1010")
        self.assertEqual(rows[0]["provider"], "duckduckgo_html")
        self.assertIn("supplier in India", rows[0]["description"])

    def test_bing_html_parser_extracts_ranked_results(self):
        html = '''<ol id="b_results">
        <li class="b_algo"><h2><a href="https://alpha.example/products/ao1010">Alpha Chemicals</a></h2>
        <div class="b_caption"><p>Antioxidant 1010 supplier in India.</p></div></li>
        <li class="b_algo"><h2><a href="https://beta.example/antioxidant">Beta Additives</a></h2>
        <div class="b_caption"><p>Polymer additives distributor.</p></div></li>
        </ol>'''
        rows = PWS._parse_html(html, '"antioxidant 1010" supplier India', 10)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["title"], "Alpha Chemicals")
        self.assertEqual(rows[0]["provider"], "bing_html")
        self.assertIn("supplier in India", rows[0]["description"])

    def test_bing_html_parser_prefers_display_url_over_bing_redirect(self):
        html = '''<li class="b_algo"><div class="b_attribution"><cite>https://alpha.example › products › ao1010</cite></div>
        <h2><a href="https://www.bing.com/ck/a?u=opaque">Alpha Chemicals</a></h2>
        <div class="b_caption"><p>Antioxidant supplier.</p></div></li>'''
        rows = PWS._parse_html(html, "query", 5)
        self.assertEqual(rows[0]["url"], "https://alpha.example/products/ao1010")

    def test_bing_quirky_visible_cite_never_corrupts_valid_target_href(self):
        html = '''<li class="b_algo"><cite>https://www. optimal.co.th/flame - retardant</cite>
        <h2><a href="https://www.optimal.co.th/flame-retardant">Flame Retardant | Optimal Tech</a></h2>
        <p>Products for plastics.</p></li>'''
        rows=PWS._parse_html(html,"site:optimal.co.th flame retardant",5)
        self.assertEqual(rows[0]["url"],"https://www.optimal.co.th/flame-retardant")

    def test_bing_spaced_cite_recovers_target_of_tracking_href(self):
        html = '''<li class="b_algo"><cite>https://www. kawainter.com/en/anti - efflorescence - additive</cite>
        <h2><a href="https://www.bing.com/ck/a?u=opaque">Kawa Products</a></h2></li>'''
        rows=PWS._parse_html(html,"site:kawainter.com products",5)
        self.assertEqual(rows[0]["url"],"https://www.kawainter.com/en/anti-efflorescence-additive")

    def test_rss_parser_remains_fallback(self):
        rss = '''<rss><channel><item><title>Alpha</title><link>https://alpha.example/</link>
        <description>Polymer additives supplier</description></item></channel></rss>'''
        rows = PWS._parse_rss(rss, "query", 5)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["provider"], "bing_rss")


if __name__ == "__main__":
    unittest.main()
