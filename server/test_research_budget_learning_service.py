import datetime
import json
import os
import tempfile
import unittest

import db
import research_budget_learning_service as RBLS
import prospect_discovery_run_service as RUN


class ResearchBudgetLearningServiceTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="research-budget-learning-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        self.as_of = datetime.datetime(2026, 10, 4, 12, 0, 0)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _run(self, rid, started, *, researched, skipped, qualified):
        intent = {"buyer_type": {"website_researched": researched, "qualified_created": qualified}}
        funnel = {"research_budget_skipped": skipped, "qualified_created": qualified}
        self.conn.execute(
            """INSERT INTO discovery_runs(
                 id,status,started_at,completed_at,intent_stats_json,funnel_stats_json,
                 new_candidates,qualified_candidates
               ) VALUES(?,'completed',?,?,?,?,?,?)""",
            (
                rid, started, started,
                json.dumps(intent), json.dumps(funnel), max(qualified, 1), qualified,
            ),
        )

    def _seed_window(self, index, *, researched=5, skipped=2, qualified=1):
        start, end = RBLS._window_bounds(self.as_of)[index]
        for n in range(5):
            stamp = start + datetime.timedelta(days=n + 1)
            self._run(
                f"DR-{index}-{n}", stamp.strftime("%Y-%m-%d %H:%M:%S"),
                researched=researched, skipped=skipped, qualified=qualified,
            )
        self.conn.commit()

    def test_three_strong_windows_allow_only_plus_one_runtime_budget(self):
        for index in range(3):
            self._seed_window(index, researched=5, skipped=2, qualified=1)
        out = RBLS.calculate(self.conn, as_of=self.as_of)
        self.assertEqual(out["status"], "stable_budget_ready")
        self.assertEqual(out["stable_direction"], "increase")
        self.assertEqual(out["runtime_delta"], 1)
        self.assertFalse(out["settings_auto_apply"])
        self.assertFalse(out["mutates_settings"])
        self.assertTrue(all(x["ready"] for x in out["windows"]))

    def test_three_low_yield_windows_allow_only_minus_one_runtime_budget(self):
        for index in range(3):
            self._seed_window(index, researched=5, skipped=0, qualified=0)
        out = RBLS.calculate(self.conn, as_of=self.as_of)
        self.assertEqual(out["status"], "stable_budget_ready")
        self.assertEqual(out["stable_direction"], "decrease")
        self.assertEqual(out["runtime_delta"], -1)

    def test_conflicting_or_insufficient_windows_never_adjust_budget(self):
        self._seed_window(0, researched=5, skipped=2, qualified=1)
        self._seed_window(1, researched=5, skipped=0, qualified=0)
        self._seed_window(2, researched=1, skipped=0, qualified=0)
        out = RBLS.calculate(self.conn, as_of=self.as_of)
        self.assertEqual(out["status"], "insufficient_data")
        self.assertIsNone(out["stable_direction"])
        self.assertEqual(out["runtime_delta"], 0)

    def test_runtime_budget_overlay_is_bounded_and_requires_stable_status(self):
        increased = RUN._learning_adjusted_research_budget(3, {
            "strategy_context": {
                "research_budget": {
                    "version": RBLS.VERSION,
                    "status": "stable_budget_ready",
                    "runtime_delta": 9,
                }
            }
        })
        self.assertEqual(increased["runtime_delta"], 1)
        self.assertEqual(increased["effective_base"], 4)
        self.assertFalse(increased["mutates_settings"])

        ignored = RUN._learning_adjusted_research_budget(3, {
            "strategy_context": {
                "research_budget": {
                    "version": RBLS.VERSION,
                    "status": "insufficient_data",
                    "runtime_delta": -1,
                }
            }
        })
        self.assertEqual(ignored["runtime_delta"], 0)
        self.assertEqual(ignored["effective_base"], 3)

    def test_windows_are_non_overlapping_and_keep_maturity_lag(self):
        windows = RBLS._window_bounds(self.as_of)
        self.assertEqual(len(windows), 3)
        self.assertEqual(windows[0][1], self.as_of - datetime.timedelta(days=2))
        self.assertEqual(windows[1][1], windows[0][0])
        self.assertEqual(windows[2][1], windows[1][0])


if __name__ == "__main__":
    unittest.main()
