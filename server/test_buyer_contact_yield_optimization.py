"""Buyer contact yield; all sites fictional and fetch calls mocked."""
import unittest

import prospect_website_research as W


class BuyerContactYieldOptimizationTests(unittest.TestCase):
    def site(self, pages, max_pages=3):
        requests=[]
        def fetch(url):
            requests.append(url)
            return pages[url]
        result=W.research_website("fictional-polymer.example",[],fetcher=fetch,
                                  max_pages=max_pages)
        return result,requests

    def test_staff_page_link_takes_contact_slot_if_real_home_channel_exists(self):
        host="https://fictional-polymer.example"
        docs={
            host+"/":"""
                <h1>Fictional Polymer</h1>
                <p>Email info@fictional-polymer.example</p>
                <a href="/contact">Contact Us</a>
                <a href="/company/our-staff">Our Staff</a>
                <a href="/products">Products</a>
            """,
            host+"/company/our-staff":"""
                <article class="staff-card">
                    <h3 class="member-name">Alice Nguyen</h3>
                    <h5>Procurement Manager</h5>
                    <a href="mailto:alice@fictional-polymer.example">Email</a>
                </article>
            """,
            host+"/products":"Polymer compounds and antioxidant 1010",
            host+"/contact":"info@fictional-polymer.example",
        }
        result,visited=self.site(docs)
        self.assertEqual(visited,[host+"/",host+"/company/our-staff",host+"/products"])
        self.assertEqual(result["official_team_contact_yield"]["named_role_with_personal_email"],1)
        named=[x for x in result["contacts"] if x.get("name")=="Alice Nguyen"]
        self.assertEqual(len(named),1)
        self.assertEqual(named[0]["job_title"],"Procurement Manager")
        self.assertEqual(named[0]["role_type"],"procurement")
        self.assertEqual(named[0]["email"],"alice@fictional-polymer.example")
        self.assertEqual(len(result["pages"]),W.DEFAULT_MAX_PAGES)

    def test_nested_team_under_generic_contact_is_classified_as_team(self):
        host="https://fictional-polymer.example"
        docs={
            host+"/":"""
                <p>Email info@fictional-polymer.example</p>
                <a href="/contact/our-people">Our People</a>
                <a href="/contact">Contact</a>
                <a href="/products">Products</a>
            """,
            host+"/contact/our-people":"""
                <article class="person-card">
                    <h3>Bob Smith</h3><span class="position">Technical Manager</span>
                    <a href="mailto:bob@fictional-polymer.example">Email</a>
                </article>
            """,
            host+"/products":"Technical polymers, antioxidants",
            host+"/contact":"info@fictional-polymer.example",
        }
        result,visits=self.site(docs)
        self.assertEqual(visits,[host+"/",host+"/contact/our-people",host+"/products"])
        self.assertEqual(result["pages"][1]["page_type"],"team")
        self.assertEqual(result["official_team_contact_yield"]["named_role_contacts"],1)
        self.assertTrue(any(c.get("email")=="bob@fictional-polymer.example"
                            and c.get("name")=="Bob Smith" for c in result["contacts"]))

    def test_contact_page_card_is_extracted_without_extra_page_fetch(self):
        host="https://fictional-polymer.example"
        docs={
            host+"/":'<a href="/contact">Contact</a><a href="/products">Products</a>',
            host+"/contact":"""
                <div class="team-member-card">
                  <h3>Carol Chen</h3><p class="job-title">Supply Chain Manager</p>
                  <a href="mailto:carol@fictional-polymer.example">Email</a>
                </div>
            """,
            host+"/products":"Polymer formulation, injection molding",
        }
        result,visits=self.site(docs)
        self.assertEqual(visits,[host+"/",host+"/contact",host+"/products"])
        self.assertTrue(any(c.get("name")=="Carol Chen"
                            and c.get("email")=="carol@fictional-polymer.example"
                            and c.get("role_type")=="supply_chain"
                            for c in result["contacts"]))
        self.assertEqual(len(visits),3)

    def test_third_party_email_does_not_replace_needed_contact_page(self):
        host="https://fictional-polymer.example"
        docs={
            host+"/":"""
                <p>Partners: partner@unrelated-vendor.example</p>
                <a href="/contact">Contact</a>
                <a href="/staff">Staff</a>
                <a href="/products">Products</a>
            """,
            host+"/contact":"info@fictional-polymer.example",
            host+"/staff":"Our international management team",
            host+"/products":"Polymer additives for injection molding",
        }
        result,visits=self.site(docs)
        self.assertEqual(visits,[host+"/",host+"/contact",host+"/products"])
        self.assertFalse(result["official_team_contact_yield"]["named_role_with_personal_email"])

    def test_multiple_card_addresses_do_not_create_fake_named_buyer(self):
        page={
            "url":"https://fictional-polymer.example/contact",
            "page_type":"contact",
            "html":"""
                <article class="person-card">
                    <h3 class="member-name">Alice Nguyen</h3>
                    <p class="position">Procurement Manager</p>
                    <a href="mailto:alice@fictional-polymer.example">Email</a>
                    <a href="mailto:office@fictional-polymer.example">Office</a>
                </article>
            """,
        }
        contacts=W._team_contacts_from_html(page)
        self.assertEqual(len(contacts),1)
        self.assertIsNone(contacts[0]["email"])
        self.assertEqual(contacts[0]["role_type"],"procurement")

    def test_three_page_budget_is_never_expanded_even_with_many_team_links(self):
        host="https://fictional-polymer.example"
        docs={host+"/":("<p>info@fictional-polymer.example</p>"
                         "<a href='/staff'>Staff</a>"
                         "<a href='/team'>Team</a>"
                         "<a href='/contact'>Contact</a>"
                         "<a href='/products'>Products</a>"),
              host+"/staff":"Our staff have experience in polymers",
              host+"/team":"Our procurement team",
              host+"/products":"Antioxidant 1010",
              host+"/contact":"General enquiries"}
        result,visits=self.site(docs)
        self.assertEqual(len(visits),3)
        self.assertEqual(len(result["pages"]),3)
        self.assertIn(host+"/products",visits)


if __name__=="__main__":
    unittest.main()
