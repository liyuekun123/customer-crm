"""Synthetic mail attachment audits with branded Lanjing filenames."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import email_attachment_service as ATT


class BrandedAttachmentNameTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(prefix="fake-lanjing-attachment-audit-")
        self.addCleanup(temp.cleanup)
        base=Path(temp.name)
        reference=base/"reference"
        reference.mkdir()
        self.uploaded=base/"uploads"
        self.uploaded.mkdir()
        for grade in ("HALS-944","HALS-783","HALS-622"):
            (reference/f"{grade}_TDS.pdf").write_bytes(b"%PDF-1.7\nreference")
        self.root_patch=patch.object(ATT,"BRANDED_DIR",reference)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)

    def _file(self,name):
        path=self.uploaded/name
        path.write_bytes(b"%PDF-1.7\nfictional")
        return str(path)

    def _draft(self,files):
        return {"subject":"Re: Polymer additive supply",
            "body_text":("Dear fictional buyer,\n\nPlease find attached the TDS "
                "for HALS-944, HALS-622 and HALS-783, along with our "
                "product catalogue for your review."),
            "attachments_json":json.dumps(files)}

    def test_all_three_branded_tds_satisfy_body_attachment_promise(self):
        files=[self._file(f"Lanjing_{grade}_TDS.pdf")
               for grade in ("HALS-944","HALS-783","HALS-622")]
        files.insert(0,self._file("Lanjing_Chemical_Catalogue.pdf"))
        audited=ATT.audit(self._draft(files))
        self.assertTrue(audited["ok"],audited["errors"])
        self.assertEqual(audited["errors"],[])
        self.assertEqual(set(audited["products"]),
                         {"HALS-944","HALS-622","HALS-783"})
        self.assertEqual({d["product"] for d in audited["details"] if d["doc_type"]},
                         {"HALS-944","HALS-622","HALS-783"})
        self.assertIsNone(audited["details"][0]["doc_type"])

    def test_missing_real_tds_still_reports_exact_grade(self):
        files=[self._file("Lanjing_HALS-944_TDS.pdf"),
               self._file("Lanjing_HALS-783_TDS.pdf")]
        audited=ATT.audit(self._draft(files))
        self.assertTrue(audited["ok"])
        self.assertEqual(audited["errors"],[])
        self.assertEqual(audited["warnings"],["缺少正文所述附件: HALS-622 TDS"])
        self.assertEqual(ATT.validation_errors(self._draft(files)),[])

    def test_branding_and_grade_separators_but_not_arbitrary_prefixes(self):
        cases={
            "Lanjing_HALS-944_TDS.pdf":("HALS-944","TDS"),
            "Lanjing_Chemical_HALS_622_TDS.pdf":("HALS-622","TDS"),
            "Qingdao_Lanjing_UV_531_TDS.pdf":("UV-531","TDS"),
            "Luoke_AO_168_COA.pdf":("AO-168","COA"),
            "ManufacturerX_HALS-944_TDS.pdf":("MANUFACTURERX_HALS-944","TDS"),
            "Lanjing_Chemical_Catalogue.pdf":(None,None),
        }
        for filename,expected in cases.items():
            with self.subTest(filename=filename):
                self.assertEqual(ATT._doc_identity(Path(filename)),expected)


if __name__=="__main__":
    unittest.main()
