"""M6-20 original customer screen source reuse, scope and safe rendering gates.

The goal is the *original HTML customer layout + CSS*, not a second invented
CRM interface or execution of original 10k-line mutable JS bundle.
"""
import unittest
from pathlib import Path
import multi_sales_original_customer_page as ORIGINAL


class OriginalCustomerPaneTests(unittest.TestCase):
    def test_original_html_customer_pane_reused_with_identical_filters(self):
        source=(ORIGINAL.WEB/"index.html").read_text("utf-8")
        original=source.split("  <!-- ============ 客户 ============ -->",1)[1].split(
                    "  <!-- ============ 潜客候选 ============ -->",1)[0]
        output=ORIGINAL.original_customer_pane()
        self.assertEqual(output.replace(
            'class="layout view active" id="view-customers"',
            'class="layout view" id="view-customers"').replace(
            'class="primary wide" id="btnNewCustomer" disabled hidden',
            'class="primary wide" id="btnNewCustomer"'),original)
        for marker in ('id="q"','id="priority"','id="stage"','id="excluded"',
                       'id="order"','id="list"','id="listFoot"','id="detail"',
                       'customer-list-v2','detail-pane'):
            self.assertIn(marker,output)
        self.assertIn('id="btnNewCustomer" disabled hidden',output)
        self.assertIn('id="view-customers"',output)

    def test_actor_label_escaped_and_original_css_script_included(self):
        html=ORIGINAL.page({"username":"salesb@example.test",
                            "display_name":"<script>evil()</script>"})
        self.assertIn("&lt;script&gt;evil()&lt;/script&gt;",html)
        self.assertNotIn("<script>evil()</script>",html)
        self.assertIn('<link rel="stylesheet" href="/styles.css">',html)
        self.assertIn('<script src="/employee-original.js?v=7" defer>',html)
        self.assertNotIn('src="/app.js"',html)
        self.assertIn("澜晶客户开发 CRM",html)
        self.assertIn('id="view-home"',html)
        self.assertIn('id="employeeNavHome"',html)
        self.assertIn('href="#today"',html)
        self.assertIn('href="#customers"',html)
        self.assertIn('id="employeeAccountName"',html)
        self.assertIn('id="employeeAccountEmail"',html)
        self.assertIn('class="employee-account-chip"',html)
        self.assertNotIn('class="access"',html)
        self.assertIn("salesb@example.test",html)

    def test_home_and_employee_identity_are_safe_and_navigable(self):
        html=ORIGINAL.page({"username":"iris@lanjingchemical.com",
                            "display_name":"iris","role":"sales"})
        self.assertIn("我的工作台",html)
        self.assertIn("iris",html)
        self.assertIn("iris@lanjingchemical.com",html)
        self.assertIn("· sales",html)
        self.assertIn('id="employeeHomeStats"',html)
        self.assertIn('id="employeeHomeGoCustomers"',html)
        self.assertIn('aria-label="当前登录员工"',html)
        js=(ORIGINAL.WEB/"employee_original_customers.js").read_text("utf-8")
        css=(ORIGINAL.WEB/"employee_original_customers.css").read_text("utf-8")
        for token in ('function syncRoute()', 'window.addEventListener("popstate"',
                      'window.addEventListener("hashchange"','loadHome();',
                      'hydrateSession();','#tabs .tab[data-view]',
                      '$("#employeeAccountName")'):
            self.assertIn(token,js)
        self.assertIn('"/api/session/me"',js)
        self.assertIn('root+"/summary"',js)
        self.assertIn('.employee-account-chip',css)
        self.assertIn('display:inline-flex!important',css)
        self.assertIn('.employee-home-stats',css)


    def test_all_original_navigation_menus_in_exact_order(self):
        import re
        original=(ORIGINAL.WEB/"index.html").read_text("utf-8")
        original_tabs=re.findall(
            r'<nav class="tabs" id="tabs">(.*?)</nav>',original,re.S)
        self.assertEqual(len(original_tabs),1)
        original_views=re.findall(r'<button[^>]+data-view="([^"]+)"',
                                   original_tabs[0])
        expected=["today","approvals","customers","prospects","tools",
                  "notifications","attention","wa-inbox","board","search",
                  "knowledge"]
        self.assertEqual(original_views,expected)
        html=ORIGINAL.page({"username":"iris@lanjingchemical.com",
                            "display_name":"iris","role":"sales"})
        employee_tabs=re.findall(
            r'<nav class="tabs employee-nav" id="tabs"[^>]*>(.*?)</nav>',html,re.S)
        self.assertEqual(len(employee_tabs),1)
        actual_views=re.findall(r'<button[^>]+data-view="([^"]+)"',
                                  employee_tabs[0])
        self.assertEqual(actual_views,expected)
        for name in ("今日","待审批","客户","潜客候选","工具","消息",
                     "异常","WA消息","看板","检索","洛可历史知识"):
            self.assertIn(name,employee_tabs[0])
        self.assertEqual(html.count("employee-module-content"),8)
        self.assertIn(ORIGINAL.original_tools_pane(),html)
        self.assertEqual(html.count('data-tool="'),17)
        for view in expected[1:]:
            self.assertIn('id="view-'+view+'"',html)
        self.assertIn('id="view-home"',html)
        js=(ORIGINAL.WEB/"employee_original_customers.js").read_text("utf-8")
        for view in expected:
            self.assertIn('"'+view+'"',js)
        for token in ('renderOriginalModule(view)', 'renderOriginalModule(chosen)',
                      'moduleHeading(body', 'showView(view)', 'legacyViews.has(view)'):
            self.assertIn(token,js)


    def test_employee_js_is_readonly_no_legacy_bundle_or_global_api(self):
        js=(ORIGINAL.WEB/"employee_original_customers.js").read_text("utf-8")
        css=(ORIGINAL.WEB/"employee_original_customers.css").read_text("utf-8")
        self.assertIn('"/api/employee-workspace"',js)
        self.assertIn('"/customers?limit=100&offset="',js)
        self.assertIn('"/customers/"+encodeURIComponent(id)+"/detail"',js)
        self.assertIn("Worker公开证据",js)
        self.assertIn("employee-technical",js)
        self.assertNotIn('"/api/customers"',js)
        for statement in ('.post(','.patch(','.delete(','.put('):
            self.assertNotIn(statement,js)
        self.assertIn("styles.css",ORIGINAL.page(
            {"username":"iris@lanjingchemical.com","display_name":"iris"}))
        self.assertIn("original",css)


if __name__=="__main__":
    unittest.main()
