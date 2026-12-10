"""End-to-end integration tests for Customs Bill-of-Lading Anomaly Radar.

Verifies:
1. Tendata .xlsx (with title banners + dirty weight strings + CN/EN headers) and
   .csv incremental 30-day overlap import with idempotent deduplication.
2. Automatic filtering of forwarders / TO ORDER, PVC Ca-Zn noise, and Russia/Iran.
3. All 4 anomaly signals end-to-end:
   - trial_lcl (small / air shipment from brand-new supplier within 60d)
   - supplier_drop (core supplier silent >=90d)
   - volume_growth (recent 6m volume >= +40% & >= +2t)
   - high_price_single (single global supplier >=80% & price >= +15% vs median)
4. Real FastAPI HTTP endpoints: preview, commit, overview, buyers, buyer detail
   drawer (stacked series + price series), buyer-mark, blocklist, settings,
   supplier reverse-lookup, batch delete rollback, xlsx & html exports, /api/health.
5. Strict CRM isolation: customers / contacts / email_outbox remain untouched.
6. PGCompatRow / PostgreSQL DDL dialect check and frontend wiring contract.
"""
from __future__ import annotations

import base64
import csv
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openpyxl import Workbook, load_workbook

SERVER_DIR = Path(__file__).resolve().parent
WEB_DIR = SERVER_DIR.parent / "web"
sys.path.insert(0, str(SERVER_DIR))

import db  # noqa: E402
import customs_radar_service as CR  # noqa: E402


def _make_xlsx_b64(rows: list[list[object]]) -> str:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _make_csv_b64(rows: list[list[object]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    for r in rows:
        w.writerow(r)
    return base64.b64encode(buf.getvalue().encode("utf-8-sig")).decode("ascii")


class CustomsRadarEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="test-customs-radar-")
        self.db_path = os.path.join(self._tmpdir.name, "test_crm.db")
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "CRM_DB": self.db_path,
                "CRM_DB_ENGINE": "sqlite",
                "CRM_ALLOW_LEGACY_SQLITE": "1",
                "CRM_TEST_MODE": "1",
                "CRM_ACTIVE_COMPANY": "LANJING",
                "CRM_MULTI_USER_AUTH_ENABLED": "0",
            },
            clear=False,
        )
        self._env_patch.start()
        self._db_path_patch = mock.patch.object(db, "DB_PATH", self.db_path)
        self._db_path_patch.start()
        CR.reset_schema_cache()
        db.init_db()

    def tearDown(self) -> None:
        self._db_path_patch.stop()
        self._env_patch.stop()
        self._tmpdir.cleanup()

    def _build_synthetic_tendata_xlsx(self) -> str:
        # Simulate real Tendata export: 2 banner rows before actual Chinese header
        rows: list[list[object]] = [
            ["腾道数据导出报告 - 塑料助剂 2025-2026"],
            ["筛选条件：HS 381239 / 291829 / 291450"],
            [
                "交易日期", "采购商名称", "目的国", "供应商名称", "起运国",
                "HS编码", "产品描述", "净重", "重量单位", "金额(USD)",
                "运输方式", "起运港", "目的港", "提单号",
            ],
            # --- Buyer 1 (Vietnam): Vina Masterbatch — historical BASF buyer, BASF goes silent >90d,
            #     and new Chinese supplier ships 450 kg via air within 60d -> triggers trial_lcl + supplier_drop ---
            ["2025-05-10", "Vina Masterbatch Co., Ltd.", "越南", "BASF South East Asia Pte Ltd", "Singapore", "291450", "CHIMASSORB 81 UV-531 ABSORBER", "3,000 KGS", "", "18000", "Sea", "SINGAPORE", "HO CHI MINH", "BL-VN-001"],
            ["2025-08-12", "VINA MASTERBATCH COMPANY LIMITED", "Vietnam", "BASF South East Asia Pte Ltd", "Singapore", "291450", "CHIMASSORB 81 UV-531", "3.2 MT", "", "19200", "Sea", "SINGAPORE", "HO CHI MINH", "BL-VN-002"],
            ["2025-11-15", "Vina Masterbatch Co., Ltd.", "Vietnam", "BASF South East Asia Pte Ltd", "Singapore", "291450", "UV-531 OCTABENZONE", "3,500", "KG", "21000", "Sea", "SINGAPORE", "HO CHI MINH", "BL-VN-003"],
            ["2026-02-20", "Vina Masterbatch Co., Ltd.", "Vietnam", "BASF South East Asia Pte Ltd", "Singapore", "291450", "UV-531 OCTABENZONE", "3,000", "KG", "18000", "Sea", "SINGAPORE", "HO CHI MINH", "BL-VN-004"],
            ["2026-06-18", "Vina Masterbatch Co., Ltd.", "Vietnam", "BASF South East Asia Pte Ltd", "Singapore", "291450", "UV-531 OCTABENZONE", "3,000", "KG", "18000", "Sea", "SINGAPORE", "HO CHI MINH", "BL-VN-005"],
            # BASF silent after 2026-06-18 (>150d before anchor 2026-11-28)
            ["2026-10-05", "Vina Masterbatch Co., Ltd.", "Vietnam", "Songwon Industrial Co Ltd", "South Korea", "291450", "UV-531 LIGHT STABILIZER", "2,000", "KG", "11000", "Sea", "BUSAN", "HO CHI MINH", "BL-VN-006"],
            ["2026-11-12", "Vina Masterbatch Co., Ltd.", "Vietnam", "Qingdao Jade New Material Co Ltd", "China", "291450", "UV-531 BP-12 SAMPLE", "450", "KG", "2250", "Air", "QINGDAO", "HO CHI MINH", "BL-VN-007"],
            # --- Buyer 2 (Germany): EuroCompound GmbH — 100% BASF single-supplier + high price $11.50/kg vs peer ~$5.80 ---
            ["2025-07-01", "EuroCompound GmbH", "德国", "BASF SE", "Germany", "291829", "IRGANOX 1010 ANTIOXIDANT", "5,000", "KG", "57500", "Sea", "HAMBURG", "HAMBURG", "BL-DE-001"],
            ["2026-01-15", "EuroCompound GmbH", "Germany", "BASF SE", "Germany", "291829", "IRGANOX 1010 ANTIOXIDANT", "5,000", "KG", "57500", "Sea", "HAMBURG", "HAMBURG", "BL-DE-002"],
            ["2026-07-20", "EuroCompound GmbH", "Germany", "BASF SE", "Germany", "291829", "IRGANOX 1010 ANTIOXIDANT", "5,000", "KG", "57500", "Sea", "HAMBURG", "HAMBURG", "BL-DE-003"],
            ["2026-11-25", "EuroCompound GmbH", "Germany", "BASF SE", "Germany", "291829", "IRGANOX 1010 ANTIOXIDANT", "5,000", "KG", "57500", "Sea", "HAMBURG", "HAMBURG", "BL-DE-004"],
            # Peer antioxidant shipments for realistic median (~$5.50/kg)
            ["2026-08-01", "PoliPack S.r.l.", "Italy", "Rianlon Corporation", "China", "291829", "AO-1010 ANTIOXIDANT", "4,000", "KG", "22000", "Sea", "TIANJIN", "GENOA", "BL-IT-001"],
            ["2026-09-01", "PlastTech Sp. z o.o.", "Poland", "Rianlon Corporation", "China", "291829", "AO-1010 ANTIOXIDANT", "4,000", "KG", "22400", "Sea", "TIANJIN", "GDANSK", "BL-PL-001"],
            ["2026-10-01", "Benelux Film B.V.", "Netherlands", "Suqian Unitech Corp", "China", "291829", "AO-1010 ANTIOXIDANT", "4,000", "KG", "21600", "Sea", "SHANGHAI", "ROTTERDAM", "BL-NL-001"],
            # --- Buyer 3 (South Korea): HanPoly — significant 6m volume growth (+150%, +12t) ---
            ["2026-01-10", "HanPoly Masterbatch Co., Ltd.", "韩国", "Songwon Industrial Co Ltd", "South Korea", "381239", "HALS-944 LIGHT STABILIZER", "4,000", "KG", "28000", "Sea", "BUSAN", "INCHEON", "BL-KR-001"],
            ["2026-03-15", "HanPoly Masterbatch Co., Ltd.", "South Korea", "Songwon Industrial Co Ltd", "South Korea", "381239", "HALS-944 LIGHT STABILIZER", "4,000", "KG", "28000", "Sea", "BUSAN", "INCHEON", "BL-KR-002"],
            ["2026-07-10", "HanPoly Masterbatch Co., Ltd.", "South Korea", "Songwon Industrial Co Ltd", "South Korea", "381239", "HALS-944 LIGHT STABILIZER", "10,000", "KG", "68000", "Sea", "BUSAN", "INCHEON", "BL-KR-003"],
            ["2026-10-20", "HanPoly Masterbatch Co., Ltd.", "South Korea", "Songwon Industrial Co Ltd", "South Korea", "381239", "HALS-944 LIGHT STABILIZER", "10,000", "KG", "68000", "Sea", "BUSAN", "INCHEON", "BL-KR-004"],
            # --- Filtered rows: forwarder, PVC Ca-Zn noise, Russia excluded country ---
            ["2026-10-12", "DHL Global Forwarding Vietnam", "Vietnam", "BASF SE", "Germany", "381239", "IRGANOX 1010", "2,000", "KG", "12000", "Sea", "HAMBURG", "HO CHI MINH", "BL-FWD-001"],
            ["2026-10-14", "TO ORDER OF SHIPPER", "Vietnam", "BASF SE", "Germany", "381239", "IRGANOX 1010", "2,000", "KG", "12000", "Sea", "HAMBURG", "HO CHI MINH", "BL-FWD-002"],
            ["2026-10-16", "Saigon PVC Pipe JSC", "Vietnam", "Some Stabilizer Co", "China", "381239", "CALCIUM ZINC STABILIZER FOR PVC PIPE", "15,000", "KG", "22500", "Sea", "QINGDAO", "HO CHI MINH", "BL-NOISE-001"],
            ["2026-10-18", "Moscow Polymer LLC", "Russia", "Some Supplier", "China", "291829", "AO-1010 ANTIOXIDANT", "5,000", "KG", "25000", "Land", "MANZHOULI", "MOSCOW", "BL-EXCL-001"],
        ]
        return _make_xlsx_b64(rows)

    def test_full_end_to_end_pipeline_and_crm_isolation(self) -> None:
        from fastapi.testclient import TestClient
        import app as crm_app

        client = TestClient(crm_app.app)

        # Verify empty overview & /api/health wiring
        ov0 = client.get("/api/customs-radar/overview")
        self.assertEqual(ov0.status_code, 200)
        self.assertEqual(ov0.json()["active_shipments"], 0)

        h0 = client.get("/api/health")
        self.assertEqual(h0.status_code, 200)
        self.assertIn("customs_radar", h0.json())

        # Baseline CRM table counts (must remain 0 untouched)
        conn0 = db.get_conn()
        try:
            cust_before = conn0.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
            cont_before = conn0.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
            out_before = conn0.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0]
        finally:
            conn0.close()

        # 1) Preview .xlsx with 2 banner rows
        xlsx_b64 = self._build_synthetic_tendata_xlsx()
        prev_r = client.post(
            "/api/customs-radar/imports/preview",
            json={"filename": "tendata_VN_EU_KR_202505-202611.xlsx", "content_b64": xlsx_b64},
        )
        self.assertEqual(prev_r.status_code, 200, prev_r.text)
        prev = prev_r.json()
        self.assertEqual(prev["header_row_index"], 2)
        self.assertEqual(prev["missing_required"], [])
        self.assertIn("trade_date", prev["suggested_map"])
        self.assertIn("buyer_raw", prev["suggested_map"])

        # 2) Commit .xlsx import
        com_r = client.post(
            "/api/customs-radar/imports/commit",
            json={"filename": "tendata_VN_EU_KR_202505-202611.xlsx", "content_b64": xlsx_b64},
        )
        self.assertEqual(com_r.status_code, 200, com_r.text)
        com = com_r.json()
        self.assertTrue(com["ok"])
        self.assertEqual(com["forwarder_rows"], 2)
        self.assertEqual(com["noise_rows"], 1)
        self.assertEqual(com["excluded_country_rows"], 1)
        batch1_id = com["batch_id"]

        # 3) Incremental 30-day overlap CSV import (1 duplicate + 1 brand-new shipment)
        csv_b64 = _make_csv_b64([
            ["Date", "Importer", "Destination Country", "Exporter", "Origin Country", "HS Code", "Product Description", "Net Weight", "Total Value", "Mode of Transport", "B/L No"],
            # Duplicate of BL-VN-007
            ["2026-11-12", "Vina Masterbatch Co., Ltd.", "Vietnam", "Qingdao Jade New Material Co Ltd", "China", "291450", "UV-531 BP-12 SAMPLE", "450", "2250", "Air", "BL-VN-007"],
            # Brand-new shipment for Vina Masterbatch
            ["2026-11-28", "Vina Masterbatch Co., Ltd.", "Vietnam", "Qingdao Jade New Material Co Ltd", "China", "291450", "UV-531 BP-12 TRIAL 2", "500", "2500", "Air", "BL-VN-008"],
        ])
        com2_r = client.post(
            "/api/customs-radar/imports/commit",
            json={"filename": "tendata_VN_inc_90d.csv", "content_b64": csv_b64},
        )
        self.assertEqual(com2_r.status_code, 200, com2_r.text)
        com2 = com2_r.json()
        self.assertEqual(com2["duplicate_rows"], 1)
        self.assertEqual(com2["inserted_rows"], 1)

        # 4) Verify all 4 anomaly signals in /buyers
        buyers_r = client.get("/api/customs-radar/buyers?signal=all&page_size=50")
        self.assertEqual(buyers_r.status_code, 200)
        by_norm = {x["buyer_norm"]: x for x in buyers_r.json()["items"]}

        # Filtered entities must NOT appear
        self.assertNotIn("DHL GLOBAL FORWARDING VIETNAM", by_norm)
        self.assertNotIn("SAIGON PVC PIPE", by_norm)
        self.assertNotIn("MOSCOW POLYMER", by_norm)

        # Vina Masterbatch: merged legal suffix variants + trial_lcl + supplier_drop
        vina = by_norm["VINA MASTERBATCH"]
        self.assertGreater(vina["score_trial"], 0)
        self.assertGreater(vina["score_drop"], 0)
        self.assertIn("BP-12", vina["grades"])
        self.assertEqual(vina["shipment_count"], 8)

        # EuroCompound GmbH: high_price_single (BASF 100% & $11.50/kg vs ~$5.50 median)
        euro = by_norm["EUROCOMPOUND"]
        self.assertGreater(euro["score_high_price"], 0)
        self.assertIn("AO-1010", euro["grades"])

        # HanPoly Masterbatch: volume_growth (+150%, +12t)
        han = by_norm["HANPOLY MASTERBATCH"]
        self.assertGreater(han["score_growth"], 0)
        self.assertIn("HALS-944", han["grades"])

        # 5) Buyer Detail Drawer endpoint (stacked series + price series + raw shipments)
        det_r = client.get("/api/customs-radar/buyers/VINA%20MASTERBATCH")
        self.assertEqual(det_r.status_code, 200, det_r.text)
        det = det_r.json()
        self.assertGreaterEqual(len(det["stacked_series"]["months"]), 12)
        self.assertGreaterEqual(len(det["suppliers"]), 3)
        self.assertEqual(det["shipments_total"], 8)

        # 6) Supplier Reverse Lookup (BASF -> finds Vina & EuroCompound, flags EuroCompound as >=80% vulnerable)
        sup_r = client.get("/api/customs-radar/supplier-buyers?q=BASF")
        self.assertEqual(sup_r.status_code, 200)
        sup = sup_r.json()
        self.assertGreaterEqual(sup["total_buyers"], 2)
        self.assertGreaterEqual(sup["vulnerable_buyers"], 1)

        # 7) Buyer Mark (star + note) & Settings update + Blocklist add
        mk_r = client.post(
            "/api/customs-radar/buyer-mark?buyer_norm=VINA%20MASTERBATCH",
            json={"mark_status": "starred", "note": "重点跟进 UV-531 二供试样"},
        )
        self.assertEqual(mk_r.status_code, 200)
        starred = client.get("/api/customs-radar/buyers?signal=starred&mark=starred").json()
        self.assertEqual(starred["total"], 1)

        set_r = client.put("/api/customs-radar/settings", json={"trial_max_kg": 1500})
        self.assertEqual(set_r.status_code, 200)
        self.assertEqual(set_r.json()["settings"]["trial_max_kg"], 1500.0)

        # Blocklist an entity as forwarder -> disappears after recompute
        bl_r = client.post(
            "/api/customs-radar/blocklist",
            json={"kind": "forwarder_name", "pattern": "BENELUX FILM"},
        )
        self.assertEqual(bl_r.status_code, 200)
        buyers_after_bl = {x["buyer_norm"] for x in client.get("/api/customs-radar/buyers?signal=all").json()["items"]}
        self.assertNotIn("BENELUX FILM", buyers_after_bl)

        # 8) Export Excel & Offline HTML report
        xlsx_out = client.get("/api/customs-radar/export/xlsx?signal=all")
        self.assertEqual(xlsx_out.status_code, 200)
        wb_out = load_workbook(io.BytesIO(xlsx_out.content))
        self.assertIn("异动总榜", wb_out.sheetnames)
        self.assertIn("拼箱空运试样", wb_out.sheetnames)

        html_out = client.get("/api/customs-radar/export/html?signal=all")
        self.assertEqual(html_out.status_code, 200)
        self.assertIn("Vina Masterbatch", html_out.text)

        # 9) Batch delete rollback
        del_r = client.delete(f"/api/customs-radar/batches/{batch1_id}")
        self.assertEqual(del_r.status_code, 200)
        self.assertGreater(del_r.json()["deleted_shipments"], 10)

        # 10) Strict zero-mutation CRM isolation check
        conn1 = db.get_conn()
        try:
            self.assertEqual(conn1.execute("SELECT COUNT(*) FROM customers").fetchone()[0], cust_before)
            self.assertEqual(conn1.execute("SELECT COUNT(*) FROM contacts").fetchone()[0], cont_before)
            self.assertEqual(conn1.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], out_before)
        finally:
            conn1.close()

        # 11) Structured runtime counters on /api/health
        h1 = client.get("/api/health").json()
        self.assertGreaterEqual(h1["customs_radar"]["import_ok"], 2)
        self.assertGreaterEqual(h1["customs_radar"]["recompute_runs"], 2)

    def test_postgres_dialect_ddl_and_pgcompat_row(self) -> None:
        import psycopg
        from postgres_compat import PGCompatConnection, PGCompatRow

        executed: list[str] = []

        class _FakeCursor:
            description = [("cnt",)]
            rowcount = 1
            _last_sql = ""
            def execute(self, sql, params=None):
                self._last_sql = str(sql)
                executed.append(self._last_sql)
            def fetchone(self):
                if "information_schema.tables" in self._last_sql or "pg_indexes" in self._last_sql:
                    return None
                return (0,)
            def fetchall(self):
                return []
            def close(self):
                pass

        class _FakeInfo:
            transaction_status = psycopg.pq.TransactionStatus.IDLE

        class _FakeRawConn:
            info = _FakeInfo()
            closed = False
            def execute(self, sql, params=None):
                cur = _FakeCursor()
                cur.execute(sql, params)
                return cur
            def cursor(self):
                return _FakeCursor()
            def commit(self):
                pass
            def rollback(self):
                pass
            def close(self):
                self.closed = True

        CR.reset_schema_cache()
        pg_conn = PGCompatConnection(_FakeRawConn())
        try:
            CR.ensure_tables(pg_conn)
        finally:
            pg_conn.close()

        ddl_blob = "\n".join(executed)
        self.assertIn("BIGSERIAL PRIMARY KEY", ddl_blob)
        self.assertNotIn("AUTOINCREMENT", ddl_blob)
        self.assertIn("CREATE TABLE IF NOT EXISTS customs_radar_shipments", ddl_blob)

        # Verify PGCompatRow contract compatibility
        row = PGCompatRow(["buyer_norm", "score_total"], ("VINA MASTERBATCH", 75.0))
        self.assertEqual(row["buyer_norm"], "VINA MASTERBATCH")
        self.assertEqual(dict(row)["score_total"], 75.0)

    def test_frontend_contract(self) -> None:
        idx = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        cr_js = (WEB_DIR / "customs_radar.js").read_text(encoding="utf-8")
        self.assertIn('data-view="customs-radar"', idx)
        self.assertIn('id="view-customs-radar"', idx)
        self.assertIn("/customs_radar.js", idx)
        self.assertIn("renderCustomsRadar", app_js)
        self.assertIn("/api/customs-radar/overview", cr_js)
        self.assertIn("/api/customs-radar/imports/commit", cr_js)


if __name__ == "__main__":
    unittest.main()
