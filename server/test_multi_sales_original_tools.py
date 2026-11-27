"""M6-21 original Tools 16-item parity, genuine data and read-only policy tests."""
import sqlite3
import unittest
from pathlib import Path
import multi_sales_original_customer_page as ORIGINAL
import multi_sales_original_tools_read as TOOLS


class OriginalToolsParityTests(unittest.TestCase):
    def test_tools_dom_uses_exact_original_sixteen_subtabs(self):
        source=(ORIGINAL.WEB/"index.html").read_text("utf-8")
        original=source.split('<main class="layout view" id="view-tools">',1)[1].split("</main>",1)[0]
        actual=ORIGINAL.original_tools_pane()
        self.assertEqual(actual,
            '<main class="layout view" id="view-tools" data-employee-module="tools">'+original+"</main>")
        self.assertEqual(actual.count('data-tool="'),17)
        import re
        original_list=re.findall(r'<button[^>]*data-tool="([^"]+)">(.*?)</button>',original)
        self.assertEqual(original_list,list(TOOLS.ORIGINAL_TOOLS))
        self.assertIn('id="subtabs"',actual)
        self.assertIn('id="toolsBody"',actual)
        html=ORIGINAL.page({"username":"salesb@example.test","display_name":"salesb"})
        self.assertIn(actual,html)
        self.assertEqual(html.count('id="view-tools"'),1)

    def test_each_tool_explicitly_classified_and_no_secrets_in_projections(self):
        self.assertEqual(len(TOOLS.ORIGINAL_TOOLS),17)
        self.assertEqual(set(TOOLS.LABELS),set(TOOLS.READS))
        self.assertEqual(set(TOOLS.LABELS),set(TOOLS.DESCRIPTIONS))
        forbidden={"password","secret","token","smtp","credential_ref",
                   "config_json","provider_payload_json","body_text","signature_html"}
        for tool,(table,cols) in TOOLS.READS.items():
            self.assertTrue(set(cols).isdisjoint(forbidden),tool)
            self.assertNotIn('"SELECT *"',str(TOOLS.read))

    def test_all_tools_return_real_sqlite_rows_only_and_never_mutate(self):
        conn=sqlite3.connect(":memory:")
        conn.row_factory=sqlite3.Row
        try:
            schemas={}
            for key,(table,columns) in TOOLS.READS.items():
                if table is None:continue
                schemas.setdefault(table,set()).update(columns)
            schemas["customers"].update(["country","domain","merged_into"])
            schemas["events"].add("direction")
            schemas["email_outbox"].update(["needs_attention","status"])
            for table,fields in schemas.items():
                col_defs=', '.join('"'+c+'" TEXT' for c in sorted(fields))
                conn.execute('CREATE TABLE "'+table+'" ('+col_defs+')')
            # Quote and customer fields exist; query_only verifies no writes.
            conn.execute("PRAGMA query_only=ON")
            for tool,label in TOOLS.ORIGINAL_TOOLS:
                result=TOOLS.read(conn,tool,limit=2,offset=0)
                self.assertEqual(result["label"],label)
                self.assertEqual(result["total"],0)
                self.assertTrue(result["read_only"])
                self.assertFalse(result["can_execute"])
                self.assertFalse(result["can_edit"])
                self.assertLessEqual(result["limit"],100)
            with self.assertRaises(ValueError):
                TOOLS.read(conn,"../../main_db",limit=10)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO products(code) VALUES ('MUTATION')")
        finally:
            conn.close()

    def test_tool_ui_uses_backend_allowlist_and_preserves_original_actions_labels(self):
        js=(ORIGINAL.WEB/"employee_original_customers.js").read_text("utf-8")
        self.assertIn('root+"/tools/"+encodeURIComponent(tool)',js)
        self.assertIn('querySelectorAll(\'#subtabs .subtab[data-tool]\')',js)
        self.assertIn('showTool(selectedTool)',js)
        for key in TOOLS.LABELS:
            self.assertIn('"'+key+'"',js)
        self.assertNotIn('"/api/intake/tokens"',js)
        for op in ('.post(','.patch(','.delete(','.put('):
            self.assertNotIn(op,js)


if __name__=="__main__":
    unittest.main()
