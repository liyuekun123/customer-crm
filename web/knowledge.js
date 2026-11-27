/* LJ-01: read-only shared customer knowledge UI.
 * Loaded before app.js; functions are called after the CRM app initializes.
 * Customer text is rendered through textContent, never unsanitized HTML.
 */
(function () {
  "use strict";

  const $k = (selector, root = document) => root.querySelector(selector);

  function element(tag, className, value) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (value !== undefined && value !== null) node.textContent = String(value);
    return node;
  }

  function phrase(value, fallback = "未知") {
    const text = String(value == null ? "" : value).trim();
    return text || fallback;
  }

  function clearAndAppend(target, ...nodes) {
    target.replaceChildren(...nodes.filter(Boolean));
  }

  function makeCompanyCard(name, status, count, description, isLocked) {
    const card = element("div", "knowledge-status-card");
    const header = element("header");
    const title = element("h3", "", name);
    const tag = element("span", "knowledge-status-tag" + (isLocked ? " locked" : ""), status);
    header.append(title, tag);
    card.append(header, element("strong", "value", count), element("p", "", description));
    return card;
  }

  window.renderKnowledge = async function renderKnowledge() {
    const target = $k("#knowledgeStatus");
    if (!target) return;
    try {
      const response = await api("/api/workspaces");
      const active = response.active_company || {};
      const archive = response.historical_company || {};
      const activeCounts = active.business_counts || {};
      const knowledge = (response.shared_knowledge || {}).counts || {};
      clearAndAppend(target,
        makeCompanyCard(
          "澜晶 · 新业务", "尚未激活发信", activeCounts.customers || 0,
          "澜晶客户从零开始，所有报价、样品和商机另行统计", true
        ),
        makeCompanyCard(
          "洛可 · 历史档案", archive.frozen ? "永久只读" : "待核查",
          knowledge.shared_customer_identity || 0,
          "旧公司历史客户仅作证据查询，不参与新的开发进度", false
        ),
        makeCompanyCard(
          "共享客户知识", "仅供历史参考",
          knowledge.luoke_evidence_pointer || 0,
          String(knowledge.shared_contact_reference || 0) + " 位联系人 · " +
          String(knowledge.contact_restrictions || 0) + " 条联系限制", false
        )
      );
    } catch (error) {
      clearAndAppend(target, element("div", "knowledge-warning",
        "工作区读取失败：" + error.message));
    }
  };

  let queryVersion = 0;
  window.searchKnowledge = async function searchKnowledge() {
    const target = $k("#knowledgeResults");
    if (!target) return;
    const query = ($k("#knowledgeQ")?.value || "").trim();
    const current = ++queryVersion;
    if (query.length < 2) {
      clearAndAppend(target, element("div", "knowledge-muted",
        "输入至少两个字符进行查询。"));
      return;
    }
    clearAndAppend(target, element("div", "knowledge-muted",
      "正在查询洛可历史客户知识…"));
    try {
      const result = await api("/api/workspaces/knowledge/search?q=" +
        encodeURIComponent(query) + "&limit=30");
      if (current !== queryVersion) return;
      const items = result.items || [];
      if (!items.length) {
        clearAndAppend(target, element("div", "knowledge-muted",
          "没有找到匹配的洛可历史企业，可在澜晶作为全新客户研究。"));
        return;
      }
      clearAndAppend(target, ...items.map((entry) => {
        const button = element("button", "knowledge-result");
        button.type = "button";
        button.dataset.legacyCustomerId = entry.legacy_customer_id || "";
        button.append(
          element("div", "name", entry.company_name),
          element("div", "meta",
            phrase(entry.country,"国家待核查") + " · " +
            phrase(entry.domain,"官网待核查") + " · " +
            phrase(entry.legacy_customer_id)),
          element("div", "old-stage",
            "洛可历史：" + phrase(entry.legacy_status_only, "未分类")),
          element("div", "new-stage", "澜晶：尚未首次联系"),
          element("div", "meta",
            String(entry.contact_count || 0) + " 位联系人 · " +
            String(entry.evidence_count || 0) + " 条历史证据")
        );
        if (entry.historical_do_not_contact_flags ||
            entry.historical_manual_review_flags) {
          button.append(element("div","knowledge-warning",
            "存在历史联系限制，请先检查"));
        }
        return button;
      }));
    } catch (error) {
      if (current === queryVersion) {
        clearAndAppend(target, element("div","knowledge-warning",
          "历史搜索失败：" + error.message));
      }
    }
  };

  function infoLine(content) {
    return element("p", "", content);
  }

  function makeSide(title, lines) {
    const container = element("div", "knowledge-detail-col");
    container.append(element("strong", "", title),
      ...lines.map((line) => infoLine(line)));
    return container;
  }

  function detailsHeading(title) {
    return element("h4", "", title);
  }

  let detailVersion = 0;
  window.showKnowledgeCustomer = async function showKnowledgeCustomer(customerId) {
    const target = $k("#knowledgeDetail");
    if (!target) return;
    target.hidden = false;
    const current = ++detailVersion;
    clearAndAppend(target, element("div","knowledge-muted",
      "正在读取洛可历史证据…"));
    try {
      const data = await api("/api/workspaces/knowledge/customers/" +
        encodeURIComponent(customerId) + "?max_evidence=18");
      if (current !== detailVersion) return;
      const profile = data.shared_identity || {};
      const history = data.historical_luoke || {};
      const references = data.historical_contacts || [];
      const evidence = data.historical_evidence || [];
      const restrictions = data.contact_restrictions || [];

      const heading = element("div");
      heading.append(
        element("h3", "", profile.company_name || customerId),
        infoLine(phrase(profile.country,"国家待核查") + " · " +
          phrase(profile.domain,"官网待核查"))
      );

      const status = element("div", "knowledge-detail-grid");
      status.append(
        makeSide("洛可历史 · 只读", [
          "原业务阶段：" + phrase(history.old_stage_only),
          "原最近联系：" + phrase(history.old_last_touch,"无记录")
        ]),
        makeSide("澜晶 · 全新开发关系", [
          "当前状态：尚未首次联系",
          "报价 0 · 样品 0 · 新发件 0",
          "历史偏好可以用于首次开发信，但不代表澜晶已报价"
        ])
      );

      const contactCol = element("div","knowledge-detail-col");
      contactCol.append(detailsHeading("历史联系人（澜晶发送前需复核）"));
      if (!references.length) {
        contactCol.append(element("p","knowledge-muted","暂无旧联系人。"));
      }
      for (const item of references) {
        const row = element("div","knowledge-contact");
        row.append(
          element("b","",phrase(item.name,"姓名待核查")),
          element("span","", " · " + phrase(item.role,"角色未核实") +
            " · " + phrase(item.email || item.whatsapp,"联系渠道待核查")),
          element("div","knowledge-muted",
            "旧核验日期：" + phrase(item.last_verified_at))
        );
        if (item.do_not_send) row.append(
          element("strong","knowledge-warning"," · 禁止发送"));
        contactCol.append(row);
      }

      const nextCol = makeSide("澜晶首次开发建议", [
        "利用历史实际需求、技术应用、客户偏好，重新介绍 Qingdao Lanjing Chemical。",
        "必须以澜晶身份发首封 Email、WA 或 LinkedIn 消息。",
        "澜晶新邮箱尚未通过真实发送验收，因此当前不显示发送按钮。"
      ]);
      const cols = element("div", "knowledge-detail-grid");
      cols.append(contactCol,nextCol);

      const evidenceBlock = element("section");
      evidenceBlock.append(detailsHeading("洛可历史证据（最近 " +
        evidence.length + " 条）"));
      if (!evidence.length) evidenceBlock.append(
        element("p","knowledge-muted","暂无可查询的历史事件摘要。"));
      for (const record of evidence) {
        const item = element("div","knowledge-evidence");
        item.append(
          element("div","meta",
            "洛可 " + phrase(record.channel || record.source_table,"历史") +
            " · " + phrase(record.direction,"历史") +
            " · " + phrase(record.occurred_at,"日期未知") +
            " · " + phrase(record.source_record_id)),
          element("div","detail",phrase(record.summary_excerpt,"旧事件，无独立摘要"))
        );
        if (record.product_mentions) item.append(
          element("div","knowledge-muted",
            "产品线索：" + record.product_mentions));
        evidenceBlock.append(item);
      }

      const parts = [heading,status];
      if (restrictions.length) parts.push(
        element("div","knowledge-block-note",
          "历史联系限制 " + restrictions.length +
          " 条。禁发、退订与待人工复核需先核查，不能换公司绕过。"));
      parts.push(cols,evidenceBlock);
      clearAndAppend(target,...parts);
      target.scrollIntoView({behavior:"smooth",block:"nearest"});
    } catch (error) {
      if (current === detailVersion) clearAndAppend(target,
        element("div","knowledge-warning",
          "读取历史档案失败：" + error.message));
    }
  };
}());
