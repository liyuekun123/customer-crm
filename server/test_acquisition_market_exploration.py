"""Only bounded, policy-preserving scope selection; never live sales work."""
import datetime as dt
import json
import sqlite3
import unittest

import db
import daily_acquisition_controller as DAC


class MarketCoverageTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        db.init_db(self.c)
        self.addCleanup(self.c.close)
        self.now=dt.datetime(2026,10,26,13,0,0)
        self.c.execute("UPDATE discovery_countries SET is_enabled=0")
        for country in ("Italy","France","Germany","South Korea","Argentina"):
            self.c.execute(
                "UPDATE discovery_countries SET is_enabled=1,priority='normal' WHERE country=?",
                (country,),
            )
        self.c.commit()

    def seed(self,count,*,new_last=0,created_by="daily_acquisition",found=20):
        for i in range(count):
            stamp=(self.now-dt.timedelta(minutes=count-i)).strftime("%Y-%m-%d %H:%M:%S")
            country="Italy" if i%2 else "France"
            self.c.execute(
                """INSERT INTO discovery_runs(
                   id,status,created_by,started_at,completed_at,
                   country_scope,product_scope,found_companies,
                   new_candidates,qualified_candidates)
                   VALUES(?,'completed',?,?,?,?,?,?,?,0)""",
                (f"DRN-SYN-{i}",created_by,stamp,stamp,
                 json.dumps([country]),'["AO-168"]',found,
                 new_last if i==count-1 else 0),
            )
        self.c.commit()

    def countries(self):
        return [
            dict(r) for r in self.c.execute(
                "SELECT country,priority FROM discovery_countries WHERE is_enabled=1 ORDER BY country"
            )
        ]

    def test_six_zero_runs_do_not_displace_source_priority_without_slot(self):
        self.seed(6)
        before=self.c.total_changes
        chosen,policy=DAC._stagnant_market_exploration(
            self.c,self.countries(),as_of=self.now,
        )
        self.assertIsNone(chosen)
        self.assertEqual(policy["reason"],"normal_source_priority_slot")
        self.assertEqual(self.c.total_changes,before)

    def test_eight_zero_runs_explore_localized_untried_country_in_same_band(self):
        self.seed(8)
        chosen,policy=DAC._stagnant_market_exploration(
            self.c,self.countries(),as_of=self.now,
        )
        self.assertEqual(chosen,"Germany")
        self.assertTrue(policy["applied"])
        self.assertEqual(policy["max_run_share"],"1_in_4")
        self.assertTrue(policy["no_additional_search_runs"])
        self.assertEqual(policy["eligible_unexplored_markets"],3)

    def test_recovering_recent_source_yield_suppresses_market_hop(self):
        self.seed(8,new_last=1)
        chosen,policy=DAC._stagnant_market_exploration(
            self.c,self.countries(),as_of=self.now,
        )
        self.assertIsNone(chosen)
        self.assertEqual(policy["reason"],"not_stagnant")

    def test_low_result_volume_must_not_look_like_saturated_market(self):
        self.seed(8,found=3)
        chosen,policy=DAC._stagnant_market_exploration(
            self.c,self.countries(),as_of=self.now,
        )
        self.assertIsNone(chosen)
        self.assertEqual(policy["reason"],"not_stagnant")

    def test_manual_api_runs_do_not_influence_autonomous_country_policy(self):
        self.seed(8,created_by="manual_api")
        chosen,policy=DAC._stagnant_market_exploration(
            self.c,self.countries(),as_of=self.now,
        )
        self.assertIsNone(chosen)
        self.assertEqual(policy["reason"],"insufficient_completed_runs")

    def test_manual_priority_band_is_never_crossed(self):
        self.seed(8)
        self.c.execute(
            "UPDATE discovery_countries SET priority='high' WHERE country='Italy'"
        )
        self.c.commit()
        ordered=[
            dict(r) for r in self.c.execute(
                """SELECT country,priority FROM discovery_countries WHERE is_enabled=1
                   ORDER BY CASE priority WHEN 'high' THEN 0 ELSE 1 END,country"""
            )
        ]
        chosen,policy=DAC._stagnant_market_exploration(
            self.c,ordered,as_of=self.now,
        )
        self.assertIsNone(chosen)
        self.assertEqual(policy["reason"],"all_priority_band_markets_already_sampled")

    def test_disabled_country_never_selected(self):
        self.seed(8)
        self.c.execute("UPDATE discovery_countries SET is_enabled=0 WHERE country='Germany'")
        self.c.commit()
        chosen,policy=DAC._stagnant_market_exploration(
            self.c,self.countries(),as_of=self.now,
        )
        self.assertEqual(chosen,"South Korea")
        self.assertNotEqual(chosen,"Germany")

    def test_history_limit_does_not_turn_one_in_four_into_every_run(self):
        self.seed(121)
        chosen,meta=DAC._stagnant_market_exploration(
            self.c,self.countries(),as_of=self.now,
        )
        self.assertIsNone(chosen)
        self.assertEqual(meta["total_completed_runs_7d"],121)
        self.assertEqual(meta["reason"],"normal_source_priority_slot")
        for i in range(3):
            stamp=(self.now-dt.timedelta(seconds=30-i)).strftime("%Y-%m-%d %H:%M:%S")
            self.c.execute(
                """INSERT INTO discovery_runs(
                   id,created_by,status,started_at,country_scope,product_scope,
                   found_companies,new_candidates)
                   VALUES(?,'daily_acquisition','completed',?,'["Italy"]','["AO-168"]',20,0)""",
                ("DRN-LATE-"+str(i),stamp),
            )
        self.c.commit()
        chosen,meta=DAC._stagnant_market_exploration(
            self.c,self.countries(),as_of=self.now,
        )
        self.assertEqual(meta["total_completed_runs_7d"],124)
        self.assertEqual(chosen,"Germany")

    def test_existing_controller_scope_uses_same_market_without_extra_run(self):
        self.seed(8)
        before=self.c.execute('SELECT COUNT(*) FROM discovery_runs').fetchone()[0]
        old=DAC._stagnant_market_exploration
        try:
            DAC._stagnant_market_exploration=lambda c,rows:old(c,rows,as_of=self.now)
            s=DAC.select_discovery_scope(self.c)
        finally:
            DAC._stagnant_market_exploration=old
        self.assertEqual(s["country"],"Germany")
        self.assertTrue(s["learning_overlay"]["market_exploration"]["applied"])
        self.assertEqual(
            self.c.execute('SELECT COUNT(*) FROM discovery_runs').fetchone()[0],
            before,
        )
        self.assertEqual(self.c.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],0)
        self.assertEqual(self.c.execute('SELECT COUNT(*) FROM customers').fetchone()[0],0)


if __name__=="__main__":
    unittest.main()
