"""Static synthetic site fixtures. No network, real prospects or business writes."""
import os
import tempfile
import unittest

import db
import prospect_website_research as PWR
import prospect_contact_service as PCS
import prospect_contact_role_intelligence as ROLE


class OfficialTeamProcurementDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.conn=db.get_conn(os.path.join(self.folder.name,"mock.db"))
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.products=[dict(x) for x in self.conn.execute(
            "SELECT * FROM discovery_products ORDER BY product_code"
        )]

    def website(self,docs,*,max_pages=3):
        visited=[]
        def fake_fetch(url):
            visited.append(url)
            return docs[url]
        result=PWR.research_website("fictional.example",self.products,
                                    fetcher=fake_fetch,max_pages=max_pages)
        return result,visited

    def test_homepage_with_official_mailbox_uses_team_and_product_under_three_pages(self):
        docs={
            "https://fictional.example/": """
                <h1>Fictional Polymer Distributor</h1>
                Email: info@fictional.example
                <a href="/contact">Contact</a>
                <a href="/team">Team</a>
                <a href="/products">Products</a>
            """,
            "https://fictional.example/team": """
                <article class="staff-card">
                  <h3 class="member-name">Alice Nguyen</h3>
                  <p class="position">Procurement Manager</p>
                  <a href="mailto:alice@fictional.example">Email</a>
                  <a href="https://www.linkedin.com/in/alice-n/">Profile</a>
                </article>
                <article class="staff-card">
                  <h3 class="member-name">Bob Smith</h3>
                  <p class="position">Technical Manager</p>
                  <a href="https://www.linkedin.com/in/bob-s/">Profile</a>
                </article>
            """,
            "https://fictional.example/products":
                "We distribute antioxidant 1010 and UV stabilizers to compounders.",
            "https://fictional.example/contact":"info@fictional.example",
        }
        data,visited=self.website(docs)
        self.assertEqual(visited,[
            "https://fictional.example/",
            "https://fictional.example/team",
            "https://fictional.example/products",
        ])
        self.assertEqual(len(data["pages"]),3)
        self.assertEqual(data["official_team_contact_yield"]["team_or_procurement_pages"],1)
        self.assertEqual(data["official_team_contact_yield"]["named_role_contacts"],2)
        self.assertEqual(data["official_team_contact_yield"]["named_role_with_personal_email"],1)
        self.assertTrue(data["official_team_contact_yield"]["no_budget_expansion"])
        named={x["name"]:x for x in data["contacts"] if x.get("name")}
        self.assertEqual(set(named),{"Alice Nguyen","Bob Smith"})
        self.assertEqual(named["Alice Nguyen"]["job_title"],"Procurement Manager")
        self.assertEqual(named["Alice Nguyen"]["email"],"alice@fictional.example")
        self.assertEqual(named["Alice Nguyen"]["verification_status"],"verified")
        self.assertEqual(named["Alice Nguyen"]["role_type"],"procurement")
        self.assertIn("/alice-n",named["Alice Nguyen"]["linkedin"])
        self.assertIsNone(named["Bob Smith"]["email"])
        self.assertIn("/bob-s",named["Bob Smith"]["linkedin"])
        self.assertEqual(named["Bob Smith"]["role_type"],"technical")
        self.assertFalse(ROLE.role_evidence(named["Alice Nguyen"])["purchase_proven"])
        team=next(x for x in data["pages"] if x["page_type"]=="team")
        self.assertIn("Procurement Manager alice@fictional.example",team["text"])

        now=db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,domain,website,discovery_status,created_at,updated_at)
               VALUES('PRO-MOCK','Fictional Polymer','fictional.example',
                 'https://fictional.example/','discovered',?,?)""",
            (now,now),
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('PE-MOCK','PRO-MOCK','website_page',?,?,?)""",
            (team["url"],team["text"],now),
        )
        self.conn.commit()
        buyer=PCS.upsert_contact(self.conn,"PRO-MOCK",named["Alice Nguyen"])
        candidate=dict(self.conn.execute(
            "SELECT * FROM prospect_candidates WHERE id='PRO-MOCK'"
        ).fetchone())
        proof=ROLE.named_buyer_page_proof(self.conn,candidate,buyer)
        self.assertIsNotNone(proof)
        self.assertEqual(proof["evidence_id"],"PE-MOCK")
        self.assertFalse(proof["outbound_authorized"])

    def test_explicit_procurement_link_beats_generic_contact_but_keeps_product(self):
        docs={
            "https://fictional.example/": """
                <a href="/contact">Contact us</a>
                <a href="/suppliers/procurement">Procurement Office</a>
                <a href="/products">Products</a>
            """,
            "https://fictional.example/suppliers/procurement":
                "<p>Procurement team: purchasing@fictional.example</p>",
            "https://fictional.example/products":
                "Polymer compounding antioxidant 1010 masterbatch",
            "https://fictional.example/contact":"info@fictional.example",
        }
        _,visited=self.website(docs)
        self.assertEqual(visited,[
            "https://fictional.example/",
            "https://fictional.example/suppliers/procurement",
            "https://fictional.example/products",
        ])

    def test_no_homepage_contact_channel_preserves_contact_page_over_team(self):
        docs={
            "https://fictional.example/": """
                <h1>Fictional Compounding</h1>
                <a href="/contact">Contact</a>
                <a href="/team">Team</a>
                <a href="/products">Products</a>
            """,
            "https://fictional.example/contact":"sales@fictional.example",
            "https://fictional.example/products":"Antioxidant 1010",
            "https://fictional.example/team":"<h3>Management team</h3>",
        }
        _,visited=self.website(docs)
        self.assertEqual(visited,[
            "https://fictional.example/",
            "https://fictional.example/contact",
            "https://fictional.example/products",
        ])

    def test_two_personal_emails_in_one_card_cannot_be_bound_to_a_person(self):
        page={
            "url":"https://fictional.example/team","page_type":"team",
            "html":"""
                <article class="team-member">
                  <h3 class="person-name">Alice Nguyen</h3>
                  <span class="designation">Procurement Director</span>
                  <a href="mailto:alice@fictional.example">Alice</a>
                  <a href="mailto:bob@fictional.example">Bob</a>
                </article>
            """,
        }
        found=PWR._team_contacts_from_html(page)
        self.assertEqual(len(found),1)
        self.assertEqual(found[0]["name"],"Alice Nguyen")
        self.assertIsNone(found[0]["email"])
        self.assertEqual(found[0]["role_type"],"procurement")

    def test_named_person_never_inherits_purchasing_dept_or_footer_email(self):
        page={
            "url":"https://fictional.example/team","page_type":"team",
            "html":"""
                <article class="person-card">
                  <h3 class="member-name">Alice Nguyen</h3>
                  <span class="position">Procurement Manager</span>
                  <a href="mailto:purchasing@fictional.example">Purchasing office</a>
                </article>
                <footer>
                  <a href="mailto:alice@fictional.example">Admin contact</a>
                </footer>
            """,
        }
        found=PWR._team_contacts_from_html(page)
        self.assertEqual(len(found),1)
        self.assertEqual(found[0]["name"],"Alice Nguyen")
        self.assertIsNone(found[0]["email"])
        self.assertIsNone(found[0]["linkedin"])

    def test_different_cards_do_not_cross_attach_linkedin_or_emails(self):
        page={
            "url":"https://fictional.example/team","page_type":"team",
            "html":"""
                <div class="team-member-card">
                  <h4 class="team-name">Alice Nguyen</h4>
                  <span class="job-title">Purchasing Manager</span>
                  <a href="mailto:alice@fictional.example">Email</a>
                </div>
                <div class="team-member-card">
                  <h4 class="team-name">Bob Smith</h4>
                  <span class="job-title">Technical Manager</span>
                  <a href="https://www.linkedin.com/in/bob-s/">LinkedIn</a>
                </div>
            """,
        }
        found={x["name"]:x for x in PWR._team_contacts_from_html(page)}
        self.assertEqual(found["Alice Nguyen"]["email"],"alice@fictional.example")
        self.assertIsNone(found["Alice Nguyen"]["linkedin"])
        self.assertIsNone(found["Bob Smith"]["email"])
        self.assertIn("/bob-s",found["Bob Smith"]["linkedin"])


if __name__=="__main__":
    unittest.main()
