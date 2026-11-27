"""Focus-product categories are not precision-grade claims (synthetic tests)."""
import unittest
from unittest.mock import patch
import tempfile
import json
from pathlib import Path

import first_touch_focus_policy as POLICY
import email_ai_provider as AIP
import provider_result_receipt as RECEIPTS


def example(rule):
    if "enum" in rule:
        return rule["enum"][0]
    if rule["type"]=="object":
        return {k:example(v) for k,v in rule["properties"].items()}
    if rule["type"]=="array":return []
    if rule["type"]=="string":return "synthetic"
    if rule["type"]=="number":return 0.75
    raise AssertionError(rule)


class FocusFamilyTests(unittest.TestCase):
    def test_chinese_family_0412_is_allowed_when_uv_family_verified(self):
        self.assertEqual(POLICY.rejected_focus_entries(
            ["紫外线吸收剂"],
            authorized_codes=set(),authorized_families={"uv_absorber"}),[])
        self.assertEqual(POLICY.rejected_focus_entries(
            ["UV absorbers"],authorized_codes=set(),
            authorized_families={"uv_absorber"}),[])

    def test_unrelated_family_or_grade_cannot_pass_category_exception(self):
        for entry in ("UV-P","UV-531","3988","6PPD","抗氧剂","未知稳定剂"):
            with self.subTest(entry=entry):
                self.assertEqual(POLICY.rejected_focus_entries(
                    [entry],authorized_codes=set(),
                    authorized_families={"uv_absorber"}),[entry])
        self.assertEqual(POLICY.rejected_focus_entries(
            ["UV-P"],authorized_codes={"UV-P"},
            authorized_families=set()),[])

    def test_replayed_receipt_requires_actual_completed_integrity_verified_file(self):
        schema=AIP._codex_schema("generate_initial_outreach_v1")
        result=example(schema)
        result["focus_products"]=["紫外线吸收剂"]
        result["suggested_subject"]="UV absorber supplier — procurement contact"
        result["suggested_body"]=(
            "Hello, we supply UV absorbers for potential outdoor PVC "
            "applications. Please forward this email to purchasing.")
        result["research"]["sources"]=[
            {"url":"https://company.example/products","title":"Products",
             "excerpt":"PVC electrical conduits",
             "finding":"Public PVC product catalogue"}]
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            receipt=root/"provider_receipts"/("a"*64)
            receipt.mkdir(parents=True)
            RECEIPTS.commit(receipt,result)
            (receipt/"tool_events.jsonl").write_text(json.dumps({
                "type":"item.completed",
                "item":{"id":"search1","type":"web_search"}})+"\n")
            with (
                patch.object(AIP,"RUNTIME_SETTINGS_PATH",root/"settings.json"),
                patch.object(AIP.subprocess,"run",side_effect=AssertionError(
                    "existing receipt must not create new model/web process"))
            ):
                copy=AIP.load_completed_initial_outreach_receipt("a"*20)
                self.assertEqual(copy["focus_products"],["紫外线吸收剂"])
                self.assertFalse(copy["_provider_audit"]["new_provider_call"])
                self.assertEqual(copy["_provider_audit"]["research_activity"]["web_calls"],1)
                # Tampered completed receipt must never be accepted.
                (receipt/"receipt.json").write_text("{}")
                with self.assertRaises(Exception):
                    AIP.load_completed_initial_outreach_receipt("a"*20)

if __name__=="__main__":unittest.main()
