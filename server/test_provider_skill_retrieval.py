"""Local-only Skill source retrieval; no Codex subprocess or CRM database."""
from pathlib import Path
import tempfile
import unittest

import provider_skill_retrieval as K


class SkillSourceRetrievalTests(unittest.TestCase):
    def test_section_picks_only_selected_source_and_reflects_updates(self):
        raw=(
            "---\nname: synthetic\n---\n"
            "# Expert skills\n"
            "## Rule A\nSource mandated safety policy: exact grade only.\n"
            "### Section child\nSource deeper evidence.\n"
            "## Rule B\nOptional expensive task background.\n"
            "## Rule C\nDifferent customer task.\n")
        selected=K._paragraphs(raw,("Rule A",))
        self.assertIn("exact grade",selected)
        self.assertIn("deeper evidence",selected)
        self.assertNotIn("Optional expensive",selected)
        self.assertEqual(K._paragraphs(raw,("Rule C",)).count("Different"),1)
        with self.assertRaisesRegex(ValueError,"Required skill section missing"):
            K._paragraphs(raw,("Rule Z",))

    def test_content_change_invalidates_local_cache_without_model_tools(self):
        with tempfile.TemporaryDirectory() as td:
            parent=Path(td)
            main=parent/"SKILL.md"
            ref=parent/"references/lanjing-legacy-knowledge-and-first-touch.md"
            ref.parent.mkdir()
            ref.write_text("## 3. “澜晶初次开发”策略（覆盖原技能“换联系人不等于首次开发”的公司全局口径）\nFirst touch.\n"
                           "## 5. Company-aware 发送与历史保护\nNo send.\n",encoding="utf-8")
            main.write_text("## 2.2 分清事实、计划与推断\nTrue source alpha.\n",
                            encoding="utf-8")
            paths={"luoke_crm_maintain":str(main)}
            rev1=K.source_revision(paths)
            self.assertTrue(rev1)
            raw,sha,size=K._source(main)
            self.assertIn("alpha",raw)
            main.write_text(raw.replace("alpha","alpha UPDATED"),encoding="utf-8")
            rev2=K.source_revision(paths)
            self.assertNotEqual(rev1,rev2)
            updated,_,_=K._source(main)
            self.assertIn("UPDATED",updated)

    def test_missing_mandatory_source_fails_not_silently_stubs(self):
        with self.assertRaises(FileNotFoundError):
            K.assemble(
                {"task_name":"generate_initial_outreach_v1",
                 "skills":["luoke_crm_maintain"]},
                {"luoke_crm_maintain":"/missing/skill/SKILL.md"},
                mandatory_core="Safety invariant",display={})


if __name__=="__main__":
    unittest.main()
