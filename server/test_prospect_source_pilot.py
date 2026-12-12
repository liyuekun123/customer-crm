import json
import pathlib
import sqlite3
import unittest

import prospect_source_pilot as P
import db


class SourcePilotTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        self.conn.executescript((pathlib.Path(__file__).parent/"schema.sql").read_text())
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def _source(self, source_id, source_type, country, *, direct=False, recovery=False):
        notes={}
        if direct:
            notes["ds03a_compatibility"]={"status":"compatible"}
        if recovery:
            notes["ds03b_recovery"]={"status":"recovery_compatible","pilot_ready":True}
        provider="exhibition_directory" if source_type=="exhibition" else "association_directory"
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO discovery_source_registry(
               id,source_name,source_type,provider_type,country,entry_url,access_mode,
               is_enabled,quality_tier,crawl_health,notes,source_only,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,1,'A',?,?,1,?,?)""",
            (
                source_id,source_id,source_type,provider,country,
                f"https://{source_id.lower()}.example/list","static_html",
                "healthy" if direct else "partial",json.dumps(notes),now,now,
            ),
        )
        self.conn.commit()

    def test_direct_source_is_capped_and_attributed(self):
        self._source("SRC-D","association","Thailand",direct=True)
        stats={}
        def discoverer(**kwargs):
            self.assertEqual(kwargs["limit"],P.PILOT_PREFILTER_POOL_CAP)
            return [
                {"title":f"Company {i} Ltd.","url":f"https://c{i}.example/","source_type":"association_directory"}
                for i in range(20)
            ]
        rows=P.collect_enabled_source_results(
            self.conn,source_type="association",country="Thailand",product_codes=["AO-1010"],
            stats=stats,direct_discoverer=discoverer,
        )
        self.assertEqual(len(rows),P.PILOT_SOURCE_RESULT_CAP)
        self.assertTrue(all(r["source_id"]=="SRC-D" and r["provider_id"]=="SRC-D" for r in rows))
        self.assertEqual(stats["SRC-D"]["fetched"],20)
        self.assertEqual(stats["SRC-D"]["identity_extracted"],20)
        self.assertEqual(stats["SRC-D"]["resolved_company_domains"],20)
        self.assertEqual(stats["SRC-D"]["source_pool_scanned"],20)
        self.assertEqual(stats["SRC-D"]["source_pool_selected"],P.PILOT_SOURCE_RESULT_CAP)

    def test_resolution_row_preserves_structured_source_contacts(self):
        source={
            "id":"SRC-X","source_name":"Source X","source_type":"association",
            "provider_type":"association_directory","entry_url":"https://source.example/",
        }
        resolution={
            "resolution":{"website":"https://buyer.example/","domain":"buyer.example"},
            "identity":{"company_name":"Buyer Co","email":"sales@buyer.example","phone":"01 23 45 67 89"},
            "site_buyer_role":{"fit":"target_buyer","reason":"structured buyer"},
        }
        row=P._row_from_resolution(source,resolution,country="France",product_codes=["AO-1010"])
        self.assertEqual(row["email"],"sales@buyer.example")
        self.assertEqual(row["phone"],"01 23 45 67 89")


    def test_supply_recovery_allowlist_runs_only_selected_source(self):
        self._source("SRC-A","association","Thailand",direct=True)
        self._source("SRC-B","association","Thailand",direct=True)
        stats={}
        seen=[]
        def discoverer(**kwargs):
            seen.extend(kwargs.get("directory_urls") or [])
            return [{
                "title":"Selected Polymer Co.",
                "url":"https://selected.example/",
                "source_type":"association_directory",
            }]
        rows=P.collect_enabled_source_results(
            self.conn,
            source_type="association",
            country="Thailand",
            product_codes=["AO-1010"],
            stats=stats,
            direct_discoverer=discoverer,
            allowed_source_ids={"SRC-B"},
        )
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["source_id"],"SRC-B")
        self.assertEqual(seen,["https://src-b.example/list"])
        self.assertNotIn("SRC-A",stats)
        self.assertIn("SRC-B",stats)

    def test_direct_source_prefilters_wider_pool_before_final_cap(self):
        self._source("SRC-PRE","exhibition","Vietnam",direct=True)
        stats={}
        def discoverer(**kwargs):
            rows=[]
            for i in range(5):
                rows.append({
                    "title":f"Foreign Machine {i} GmbH",
                    "url":f"https://foreign{i}.example/",
                    "source_type":"exhibition_directory",
                    "source_country_clue":"Germany",
                    "source_context_text":"butt welding machines and cable machinery",
                })
            for i in range(3):
                rows.append({
                    "title":f"Vietnam Polymer Pack {i} Co., Ltd.",
                    "url":f"https://vnpack{i}.example/",
                    "source_type":"exhibition_directory",
                    "source_country_clue":"Vietnam",
                    "source_context_text":"flexible plastic packaging and polymer compounds",
                })
            return rows

        rows=P.collect_enabled_source_results(
            self.conn,source_type="exhibition",country="Vietnam",product_codes=["AO-1010"],
            stats=stats,direct_discoverer=discoverer,
        )
        self.assertEqual(len(rows),3)
        self.assertTrue(all("vnpack" in r["url"] for r in rows))
        bucket=stats["SRC-PRE"]
        self.assertEqual(bucket["source_pool_scanned"],8)
        self.assertEqual(bucket["source_pool_prefilter_rejected"],5)
        self.assertEqual(bucket["country_reject"],5)
        self.assertEqual(bucket["source_pool_selected"],3)

    def test_direct_source_empty_result_is_visible_in_telemetry(self):
        self._source("SRC-EMPTY","association","Thailand",direct=True)
        stats={}
        rows=P.collect_enabled_source_results(
            self.conn,source_type="association",country="Thailand",product_codes=["AO-1010"],
            stats=stats,direct_discoverer=lambda **kwargs: [],
        )
        self.assertEqual(rows,[])
        self.assertIn("direct_provider_no_rows",stats["SRC-EMPTY"]["errors"])

    def test_recovery_source_uses_verified_domains_only(self):
        self._source("SRC-R","exhibition","India",recovery=True)
        stats={}
        def recovery(source,identity_limit):
            self.assertEqual(identity_limit,P.PILOT_SOURCE_RESULT_CAP)
            return {
                "identities":[{"company_name":f"C{i} Ltd."} for i in range(3)],
                "resolutions":[
                    {"status":"verified","identity":{"company_name":"C1 Ltd."},"resolution":{"website":"https://c1.example/","domain":"c1.example","evidence":{},"confidence":"high"}},
                    {"status":"unresolved","identity":{"company_name":"C2 Ltd."}},
                    {"status":"verified","identity":{"company_name":"C3 Ltd."},"resolution":{"website":"https://c3.example/","domain":"c3.example","evidence":{},"confidence":"high"}},
                ],
            }
        rows=P.collect_enabled_source_results(
            self.conn,source_type="exhibition",country="India",product_codes=["AO-1010"],
            stats=stats,recovery_fn=recovery,
        )
        self.assertEqual([r["url"] for r in rows],["https://c1.example/","https://c3.example/"])
        self.assertEqual(stats["SRC-R"]["identity_extracted"],3)
        self.assertEqual(stats["SRC-R"]["resolved_company_domains"],2)

    def test_mpma_branch_emits_only_buyer_ready_verified_domains(self):
        self._source("SRC-MY-ASSOC-MPMA","association","Malaysia")
        stats={}
        old=P.PMPMA.recover_source
        P.PMPMA.recover_source=lambda source,identity_limit: {
            "scanned_count":38,
            "identities":[{"company_name":f"M{i} Sdn Bhd"} for i in range(5)],
            "resolutions":[
                {"status":"verified","identity":{"company_name":"Buyer A Sdn Bhd"},"resolution":{"website":"https://a.example/","domain":"a.example","evidence":{},"confidence":"high"},"site_buyer_role":{"fit":"target_buyer"}},
                {"status":"verified","identity":{"company_name":"Peer B Sdn Bhd"},"resolution":{"website":"https://b.example/","domain":"b.example","evidence":{},"confidence":"high"},"site_buyer_role":{"fit":"supplier_peer"}},
                {"status":"verified","identity":{"company_name":"Unknown C Sdn Bhd"},"resolution":{"website":"https://c.example/","domain":"c.example","evidence":{},"confidence":"high"},"site_buyer_role":{"fit":"unknown"}},
                {"status":"verified","identity":{"company_name":"Buyer D Sdn Bhd"},"resolution":{"website":"https://d.example/","domain":"d.example","evidence":{},"confidence":"high"},"site_buyer_role":{"fit":"distributor_buyer"}},
            ],
        }
        try:
            rows=P.collect_enabled_source_results(
                self.conn,source_type="association",country="Malaysia",product_codes=["AO-1010"],stats=stats,
            )
        finally:
            P.PMPMA.recover_source=old
        self.assertEqual([r["url"] for r in rows],["https://a.example/","https://d.example/"])
        bucket=stats["SRC-MY-ASSOC-MPMA"]
        self.assertEqual(bucket["source_pool_scanned"],38)
        self.assertEqual(bucket["resolved_company_domains"],4)
        self.assertEqual(bucket["prefilter_pass"],2)
        self.assertEqual(bucket["source_pool_selected"],2)
        self.assertEqual(bucket["source_pool_prefilter_rejected"],3)
        self.assertEqual(bucket["supplier_peer_reject"],1)

    def test_prefilter_telemetry_rejects_high_confidence_but_passes_uncertain(self):
        self._source("SRC-P","exhibition","Vietnam",direct=True)
        stats={}
        source=dict(self.conn.execute("SELECT * FROM discovery_source_registry WHERE id='SRC-P'").fetchone())
        P.ensure_bucket(stats,source)
        reject_row={
            "source_id":"SRC-P","title":"Machine GmbH","url":"https://machine.de/",
            "source_country_clue":"Germany","source_context_text":"butt welding machines",
        }
        uncertain_row={
            "source_id":"SRC-P","title":"Local Materials Ltd.","url":"https://local.example/",
        }
        rejected=P.prefilter_result(
            stats,reject_row,target_country="Vietnam",product_codes=["AO-1010"]
        )
        passed=P.prefilter_result(
            stats,uncertain_row,target_country="Vietnam",product_codes=["AO-1010"]
        )
        self.assertEqual(rejected["decision"],"reject")
        self.assertEqual(stats["SRC-P"]["country_reject"],1)
        self.assertEqual(stats["SRC-P"]["funnel_rejected"],1)
        self.assertEqual(passed["reason_code"],"uncertain_pass")
        self.assertEqual(stats["SRC-P"]["prefilter_pass"],1)
        self.assertEqual(stats["SRC-P"]["uncertain_pass"],1)

    def test_country_and_enabled_filter_is_strict(self):
        self._source("SRC-A","association","India",direct=True)
        self._source("SRC-B","association","Vietnam",direct=True)
        self.conn.execute("UPDATE discovery_source_registry SET is_enabled=0 WHERE id='SRC-B'")
        self.conn.commit()
        rows=P.enabled_registry_sources(self.conn,source_type="association",country="India")
        self.assertEqual([r["id"] for r in rows],["SRC-A"])


if __name__=="__main__":
    unittest.main()
