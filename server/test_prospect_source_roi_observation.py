import json
import os
import tempfile
import unittest

import db
import prospect_source_roi_observation as O


class SourceRoiObservationTests(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix="source-roi-observation-",suffix=".db")
        os.close(fd); os.unlink(self.path)
        self.old=db.DB_PATH; db.DB_PATH=self.path
        self.conn=db.get_conn(self.path); db.init_db(self.conn)

    def tearDown(self):
        self.conn.close(); db.DB_PATH=self.old
        if os.path.exists(self.path): os.unlink(self.path)

    def _models(self, discovered=4, buyer=2, app=1, contactable=2, promoted=0, replied=0):
        quality={"sources":[]}
        roi={
            "primary_attribution":[{
                "source_key":"SRC-X","source_label":"Source X",
                "discovered":discovered,"qualified":1,"promoted":promoted,
                "contacted":promoted,"replied":replied,"quoted":0,"won":0,
                "maturity":{
                    "stage":"insufficient_data",
                    "missing_for_mature":["discovered 4/100","qualified 1/30"],
                },
            }]
        }
        portfolio={"sources":[{
            "source_id":"SRC-X","source_name":"Source X",
            "portfolio_tier":{"tier":"P2_BOUNDED_STANDARD"},
            "acceptance":{"state":"bounded_accepted"},
            "sample":{"runs":1,"buyer_icp":buyer,"application_ready":app,"contactable":contactable},
            "confidence":{"level":"low"},"efficiency":{},"diagnostic":{},"operational_health":{},
        }]}
        return quality,roi,portfolio

    def test_first_observation_is_baseline_and_same_day_updates_in_place(self):
        q,r,p=self._models()
        first=O.capture(
            self.conn,business_date="2026-10-07",observed_at="2026-10-07 09:00:00",
            quality_model=q,roi_model=r,portfolio_model=p,
        )
        self.assertEqual(first["baselines"],1)
        self.assertEqual(first["inserted"],1)
        q,r,p=self._models(discovered=5,buyer=3)
        second=O.capture(
            self.conn,business_date="2026-10-07",observed_at="2026-10-07 12:00:00",
            quality_model=q,roi_model=r,portfolio_model=p,
        )
        self.assertEqual(second["inserted"],0)
        self.assertEqual(second["updated"],1)
        row=self.conn.execute("SELECT * FROM source_roi_daily").fetchone()
        self.assertEqual(row["discovered"],5)
        self.assertEqual(row["buyer_icp"],3)
        self.assertEqual(row["is_baseline"],1)

    def test_background_snapshot_reuses_recent_and_writes_short_transaction(self):
        from unittest.mock import patch
        q,r,p=self._models()
        self.conn.commit()
        with patch.object(O.QUALITY,"build_dashboard",return_value=q) as quality,patch.object(O.ROI,"calculate",return_value=r),patch.object(O.PORTFOLIO,"calculate",return_value=p):
            first=O.capture_background(business_date="2026-10-07",observed_at="2026-10-07 09:00:00")
            self.assertEqual(first["inserted"],1)
            again=O.capture_background(business_date="2026-10-07",observed_at="2026-10-07 09:05:00")
            self.assertEqual(again["deferred"],"rolling_snapshot_cooldown")
            self.assertEqual(quality.call_count,1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM source_roi_daily").fetchone()[0],1)

    def test_second_day_delta_does_not_treat_baseline_as_today_new(self):
        q,r,p=self._models(discovered=4,buyer=2)
        O.capture(self.conn,business_date="2026-10-07",observed_at="2026-10-07 09:00:00",quality_model=q,roi_model=r,portfolio_model=p)
        q,r,p=self._models(discovered=6,buyer=3,app=2,contactable=3,promoted=1,replied=1)
        O.capture(self.conn,business_date="2026-10-08",observed_at="2026-10-08 09:00:00",quality_model=q,roi_model=r,portfolio_model=p)
        out=O.maturation_read_model(self.conn,days=7,through_date="2026-10-08")
        src=out["sources"][0]
        self.assertFalse(src["baseline_only"])
        self.assertEqual(src["change_from_previous_observed_day"]["discovered"],2)
        self.assertEqual(src["change_from_previous_observed_day"]["buyer_icp"],1)
        self.assertEqual(src["change_from_previous_observed_day"]["promoted"],1)
        self.assertEqual(src["change_from_previous_observed_day"]["replied"],1)
        self.assertFalse(out["summary"]["ds07_scaled_allocation_unlocked_by_observation"])


if __name__=="__main__":
    unittest.main()
