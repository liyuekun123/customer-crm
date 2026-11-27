/* 澜晶客户录入帮助。纯前端说明，不会发送 API 请求或保存令牌。 */
"use strict";

const LANJING_INTAKE_PUBLIC_BASE = "https://crm.lanjingchemical.com";
const LANJING_INTAKE_API_PATH = "/api/v1/integrations/customers";
const intakeGuideDefaults = () => ({
  base: LANJING_INTAKE_PUBLIC_BASE, company: "", website: "", country: "",
  notes: "", products: "", evidence: "", email: "", contactPage: ""
});

function intakeGuidePayload(fields) {
  const list = (text) => String(text || "").split(/[,;，；\n]/).map(x => x.trim()).filter(Boolean);
  const company = String(fields.company || "").trim();
  const website = String(fields.website || "").trim();
  const country = String(fields.country || "").trim();
  const notes = String(fields.notes || "").trim();
  const email = String(fields.email || "").trim();
  const page = String(fields.contactPage || "").trim();
  let key = "";
  try {
    if (website) key = "curated-" + new URL(website).hostname.replace(/^www\./i, "").toLowerCase();
  } catch (_e) { /* Agent must verify URL before sending. */ }
  if (!key && company) key = "curated-name-" + company.toLowerCase().replace(/\s+/g, "-").slice(0, 75);
  // Omit unknown optional facts. Once name/website is entered the copied JSON
  // is a directly valid request body; placeholders appear only if unusable.
  const payload = {};
  if (company) payload.company_name=company;
  if (website) payload.website=website;
  if (!company && !website) payload.company_name="【必须填写真实公司名或官网】";
  if (country) payload.country=country;
  if (notes) payload.notes=notes;
  payload.products=list(fields.products);
  payload.evidence_urls=list(fields.evidence);
  if (email) payload.official_contact_email = email;
  if (page) payload.official_contact_url = page;
  payload.idempotency_key = key || "【同公司固定幂等键，例如 curated-example.com】";
  return payload;
}

function intakeGuidePrompt(fields) {
  const base = String(fields.base || LANJING_INTAKE_PUBLIC_BASE).trim().replace(/\/+$/, "");
  const payload = intakeGuidePayload(fields);
  return `任务：将下面这家经过初步筛选的潜在企业客户，使用澜晶 CRM 的【外部 Agent 专用客户接入 API】提交。请实际调用接口，不要仅仅写出请求代码，也不要声称未经验证的成功。

【接入配置】
CRM 公网 HTTPS 根地址：${base}
受限客户 API：
  新建/查重：POST ${base}${LANJING_INTAKE_API_PATH}
  已有客户追加背调：POST ${base}/api/v1/integrations/customers/{customer_id}/research
  已有客户增加联系人：POST ${base}/api/v1/integrations/customers/{customer_id}/contacts
HTTP 请求头：
  Authorization: Bearer <从 Agent 私密凭据中读取 LANJING_CRM_INTAKE_TOKEN>
  Content-Type: application/json

凭据说明：
1. 我在 CRM「工具 → 客户接入」创建了你专属的 Agent Token（通常 ljint_ 开头）。请从你可用的密钥管理器/受控环境变量 LANJING_CRM_INTAKE_TOKEN 读取，不得使用 CRM 员工登录密码、Cookie、通用管理接口或数据库直连。
2. 不要把 Token 打印到回复、日志、URL、代码仓库或 JSON 正文。若你无法取得有效 Token，先告诉我如何安全配置，不要假装已提交。不得猜测凭据。
3. 仅能通过公网可达的 HTTPS 网关调用；本机 127.0.0.1:4180 不能作为外部 Agent 接口。

【要录入的客户 JSON】
${JSON.stringify(payload, null, 2)}

【执行要求】
1. 检查并替换所有【...】占位符。核实公司真实名称、官网及国家；若没有正式公司名，可以省略 company_name 仅提交官网进入待审核线索。官网与公司名称至少填一个；不要编造未证实的邮箱或产品采购记录。国家和备注不明可省略。真正发请求前请从该 Agent 的运行环境验证 HTTPS 根地址是否可达，不要把示例域名自动当成已连通。
2. official_contact_email 及 official_contact_url 都是可选的预调查线索。如果填官方联系页面，它必须是该企业同一官网域名下的 HTTPS 页面；CRM 会进一步验证网页内容与 MX，不能把它当成已经批准发信的联系人。
3. products 是建议的相关产品类别，不代表该客户已实际采购；evidence_urls 仅填写已核实的 HTTPS 证据页面。不得把臆测写成采购事实。
3a. 请尽量把已经完成的初始背调**完整录入**，而不是只录公司名称：在请求 JSON 中补充可选对象 initial_research，允许使用字段 business_type（制造商/分销商及依据）、industry、city、address、company_products（主营产品数组）、applications（应用数组）、size_summary、production_capacity、product_fit（与澜晶产品匹配依据）、potential_needs（必须标注未确认采购需求）、import_evidence（区分进口与出口、无法归属的公司记录不得作实证）、outreach_strategy、priority_hint（仅建议优先级）、researched_on（YYYY-MM-DD）和 research_report（直接保留完整原始背调报告，最多12000字），以及 contact_hints（最多12条；每条可含 name、role、email、phone、level:P0/P1/P2/P3、source_type:official/third_party/unverified、source_url、notes）。只填写有可靠来源的事实，保留不确定性，未找到则省略。来源 URL 必须为公网 HTTPS。提交后这些初调资料会出现在客户的背调正文或待审核接入记录；它们属于未复核线索，不等于真实采购事实或获准发信联系人。
4. 先在同一 HTTPS 根地址尝试 GET /api/health 验证连通性（不得附 Token）：返回 200 代表健康；受登录网关保护时返回 401/303 也可能代表网关已连通，但还不能证明专用 API 可用。出现 530、TLS 或 DNS 错误时不要提交，不得宣称写入成功。随后用同一家公司的稳定 idempotency_key 调用一次 POST，遇到连接超时可用【相同】key 限量重试（最多再试 2 次）；不要改 key 制造重复客户。POST 返回 401/403（认证/权限）或 429（限额）时停止并报告；5xx/530 应明确报告失败。
5. 解析真实响应中的 ok、created、submission_id、status、customer_id，并原样回报，不要自行编造编号：
   - pending：只创建接入线索，尚需员工在「工具 → 客户接入」审核；
   - possible_duplicate：疑似重复，交员工判断；
   - existing：已有客户，不能重复创建；获得 customer_id 后可调用增量背调和联系人 API；
   - created_hold：已建档，但只是暂时禁发、待 CRM Worker 核验；direct Token 对符合条件的新客户会直接返回此状态，无需人工确认建档；
   - rejected：被拒绝，报告理由。
   created=true 只代表这次提交记录新建，不能单凭它断言客户已建档；必须结合 status 和 customer_id。
6. Token 权限决定接入方式。submit Token 只提交 pending 线索，等待员工审核；direct Token 可由任一已启用的销售员工账号创建，符合条件且未命中重复的新客户会直接建档，无需人工确认。direct 建档仍会标记为「待背调 / 禁止外发」，并继续执行 CRM 后续核验；只有缺少已确认公司名称、命中疑似重复或已有客户时，才会保留待人工判断。不要请求改变负责人（归属跟随 Token 所属员工），不要创建/批准/发送任何邮件；客户的首封开发邮件必须经过 CRM 的人工审批，不能因 API 建档而自动发出。
7. **已有客户的持续挖掘：**如果这家客户已存在或后续找到了新事实，使用同一个 Token 的 direct 权限和首次 API 返回的 customer_id，通过 POST /api/v1/integrations/customers/{customer_id}/research 追加新的 evidence_urls、products、notes、initial_research（含完整 research_report）。每次**新调查**使用新的稳定 idempotency_key；重试同一请求保持键与内容完全一致。资料只追加到背调历史，明确标注未经核验，不得改原有事实。若发现采购人员，用 POST /api/v1/integrations/customers/{customer_id}/contacts 逐位新增，JSON 包含 idempotency_key、name、role、email/phone/whatsapp、level:P0/P1/P2/P3、source_type:official/third_party/unverified、source_url（公网HTTPS）、notes；官网来源链接必须在客户域名下。重复邮箱不覆盖旧联系人，跨公司邮箱冲突需要人工核对。**新联系人自动处于待核验、禁止发信；绝不视为已审批收件人。** 若 Token 是 submit（只提报线索），不能写入已有正式客户，应由本人另行签发 direct Token。
8. 如果你没有可调用 HTTPS POST 的工具，请明确说明无法执行，并给我可复制的 JSON/请求方案，不要虚构 CRM 结果。

【请返回】
真实提交结果（状态、submission_id、customer_id）、是否需要 CRM 人工审核，以及任何验证不足或接口异常。`;
}

let customerIntakeGuideState = null;

function openCustomerIntakeGuide(tab = "overview") {
  customerIntakeGuideState = {tab, fields: intakeGuideDefaults()};
  document.querySelector("#modal").className = "modal intake-guide-modal";
  document.querySelector("#modal").innerHTML = `
    <div class="modal-card intake-guide-card" role="dialog" aria-modal="true"
         aria-labelledby="intakeGuideHeading">
      <div class="intake-guide-header">
        <div><h3 id="intakeGuideHeading">如何添加客户 · 4 种方式</h3>
          <div class="faint">已筛选客户优先走首封安全核验；不要求全部深入背调完成，发信仍须人工审批。</div>
        </div>
        <button type="button" class="ghost" id="intakeGuideClose" aria-label="关闭添加客户教程">关闭 ×</button>
      </div>
      <nav class="intake-guide-tabs" aria-label="客户添加方式">
        <button type="button" data-intake-guide-tab="overview">4 种方式总览</button>
        <button type="button" data-intake-guide-tab="manual">① 公司名＋官网</button>
        <button type="button" data-intake-guide-tab="website">② 只有官网</button>
        <button type="button" data-intake-guide-tab="extension">③ 浏览器扩展</button>
        <button type="button" data-intake-guide-tab="agent">④ AI Agent API / 提示词</button>
      </nav>
      <div id="intakeGuideContent" class="intake-guide-content"></div>
    </div>`;
  document.querySelector("#intakeGuideClose").addEventListener("click", closeModal);
  document.querySelectorAll("[data-intake-guide-tab]").forEach(button =>
    button.addEventListener("click", () => {
      if (customerIntakeGuideState) customerIntakeGuideState.tab = button.dataset.intakeGuideTab;
      renderCustomerIntakeGuide();
    }));
  renderCustomerIntakeGuide();
}

function renderCustomerIntakeGuide() {
  const state = customerIntakeGuideState;
  const content = document.querySelector("#intakeGuideContent");
  if (!content || !state) return;
  document.querySelectorAll("[data-intake-guide-tab]").forEach(b => {
    const active = b.dataset.intakeGuideTab === state.tab;
    b.classList.toggle("active", active);
    b.setAttribute("aria-pressed", active ? "true" : "false");
  });
  const openAdd = `<button type="button" class="primary" id="intakeGuideOpenAdd">＋ 打开客户新增表单</button>`;
  const openTokens = `<button type="button" class="primary" id="intakeGuideOpenTokens">前往「工具 → 客户接入」生成 Agent Token</button>`;
  const ways = [
    ["manual", "①", "人工直接建档", "已经有公司名称，最好有官网", "客户 → ＋ 新增客户；自动查重，先技术暂禁发"],
    ["website", "②", "只有官网先提报", "已经找到网站，还没确认公司名", "只填网址先进入待审核线索，核实全名后建档"],
    ["extension", "③", "Chrome / Edge 一键提交", "正在浏览已经筛选的公司官网", "装扩展＋个人 Token；从当前网页提交官网"],
    ["agent", "④", "外部 AI Agent API", "将筛选好的公司交给另一个 Agent 添加", "复制可修改的提示词，使用其专属 Token 调用 HTTPS POST"]
  ];
  if (state.tab === "overview") {
    content.innerHTML = `
      <div class="intake-guide-way-grid">${ways.map(([tab,n,title,forWho,action]) =>
        `<button type="button" data-intake-guide-open="${tab}" class="intake-guide-way">
           <strong>${n} ${title}</strong>
           <span>${forWho}</span><small>${action}</small>
         </button>`).join("")}</div>
      <div class="intake-guide-footnote"><b>统一规则：</b>重复公司不再新增；
        <code>pending</code> 需要人工核实；<code>created_hold</code> 已建档但暂禁发；
        官方邮箱、客户当地工作时段和真正禁联限制仍需 CRM 核验；任何邮件必须人工审批。
      </div>
      <div class="row-flex" style="gap:9px;flex-wrap:wrap;margin-top:14px">
        ${openAdd}
        <button type="button" class="ghost" id="intakeGuideOpenAgent">直接制作 AI Agent 提示词</button>
      </div>`;
  } else if (state.tab === "manual") {
    content.innerHTML = `<h4>① 已调查公司：人工快速建档</h4>
      <p>在「客户」点击「＋ 新增客户」，填写<b>公司名、官网</b>（国家和备注选填）。如果已找到官网邮箱，可以展开「已有官网联系信息」，附邮箱及出现邮箱的官网页面。</p>
      <p>点击「添加到 CRM」：已有同名/同域名客户时打开原档，不新建。新公司会进入首封安全核验阶段，<b>不要求先找到具体采购型号或采购负责人</b>。</p>
      ${openAdd}`;
  } else if (state.tab === "website") {
    content.innerHTML = `<h4>② 只有网址：先进入接入审核</h4>
      <p>「＋ 新增客户」中<b>仅填写官网</b>，公司名称留空。提交后进入 <code>pending</code>（待审核）而不是随意从域名猜公司名称。</p>
      <p>到「工具 → 客户接入」找到对应记录，确认官网企业名称后点击「核实并加入」。同域名/同名客户仍会自动去重。</p>
      <div class="row-flex" style="gap:10px;flex-wrap:wrap">${openAdd}
        <button type="button" class="ghost" id="intakeGuideOpenTokens">打开客户接入审核列表</button></div>`;
  } else if (state.tab === "extension") {
    content.innerHTML = `<h4>③ 浏览器扩展：当前官网一键提交</h4>
      <p>第一次安装：Chrome 打开 <code>chrome://extensions</code>，Edge 打开
        <code>edge://extensions</code>，启用「开发者模式」→「加载已解压的扩展程序」，选取 Mac 上的目录：</p>
      <div class="intake-guide-mono" id="intakeGuideExtensionPath">~/chem_research/customer-crm/browser-extension/lanjing-intake/</div>
      <div style="margin:8px 0"><button type="button" class="ghost" id="intakeGuideCopyExtension">复制扩展安装目录</button></div>
      <p>在「工具 → 客户接入」生成自己的 Agent Token。扩展首次填写 CRM 公网 HTTPS 根地址和 Token，之后打开目标公司官网，点击扩展 →「提交当前官网」。已确认公司名和公开邮箱可选填；公开邮箱不会未经核验自动获准发信。</p>
      <p>默认 <code>submit</code> Token 只会进入人工审核；若已由管理员分配 <code>direct</code> Token 且公司名可靠，才可能直接建档但仍禁发。</p>
      ${openTokens}`;
  } else {
    const f = state.fields;
    const field = (id,label,value,hint) => `<label>${label}<input data-agent-field="${id}" value="${esc(value)}" placeholder="${esc(hint)}"></label>`;
    content.innerHTML = `
      <h4>④ 外部 AI Agent：修改公司信息，一键复制任务提示词</h4>
      <p class="faint">只需修改公司字段，下面会实时生成<b>接口说明＋认证方法＋JSON＋执行规范＋状态判断</b>。提示词会要求 Agent 将企业类型、主营产品、规模、产品匹配、进口证据和 P0–P3 联系人线索尽量填入 <code>initial_research</code>，无需在此手动填写所有字段。不会把真实 Token 嵌入提示词。</p>
      <div class="intake-guide-footnote">地址提醒：下面填写的是<strong>外部 Agent 能访问的 HTTPS 根地址</strong>，不是保证连通的永久地址。若示例域名返回 HTTP 530、TLS 失败或 Agent 无法访问内网/Tailnet，必须先修复公网接入或换成真实可达地址；不要把「复制成功」当作「客户已提交」。</div>
      <div class="intake-guide-edit-grid">
        ${field("company","公司名称",f.company,"例如 Example Masterbatch Ltd.")}
        ${field("website","公司官网",f.website,"https://example-masterbatch.com")}
        ${field("country","国家",f.country,"Turkey")}
        ${field("base","CRM 公网 HTTPS 根地址",f.base,LANJING_INTAKE_PUBLIC_BASE)}
        ${field("products","推荐产品 / 类别（逗号分隔）",f.products,"HALS-770, UV-531, AO-168")}
        ${field("email","官网公开邮箱（选填）",f.email,"info@example-masterbatch.com")}
        ${field("contactPage","官网邮箱出处页（选填）",f.contactPage,"https://example-masterbatch.com/contact")}
        ${field("evidence","官网证据网址（逗号或换行分隔）",f.evidence,"https://example-masterbatch.com/products")}
      </div>
      <label>业务背景与切入点（选填）<textarea data-agent-field="notes" rows="2" placeholder="例如：母粒厂；温室膜用 UV 母粒，推荐 HALS/UV 组合，采购需求尚待确认">${esc(f.notes)}</textarea></label>
      <div class="intake-guide-footnote"><b>凭据：</b>先到「工具 → 客户接入」生成当前员工专属 Agent Token（通常以 <code>ljint_</code> 开头）。
        在目标 Agent 的安全密钥管理器中设置 <code>LANJING_CRM_INTAKE_TOKEN</code>。
        <b>不要把 Token 粘贴进共享提示词或 CRM 帮助框。</b> <code>submit</code> 需要人工审核，<code>direct</code> 由管理员授权，仍不能发信。
      </div>
      <div class="row-flex" style="gap:8px;flex-wrap:wrap;margin:12px 0">
        <button type="button" class="primary" id="intakeGuideCopyPrompt">复制完整 Agent 提示词</button>
        <button type="button" class="ghost" id="intakeGuideCopyJson">仅复制 JSON 请求数据</button>
        <button type="button" class="ghost" id="intakeGuideOpenTokens">去生成 / 管理 Token</button>
      </div>
      <label>可直接复制给 Agent 的完整任务
        <textarea id="intakeGuideAgentPrompt" rows="13" readonly spellcheck="false"></textarea>
      </label>
      <div class="faint">只有具备 HTTP POST/联网能力且已获得有效 Token 的 Agent 才能真正执行。若尚未填写公司信息，模板中会出现【需填写】占位符，禁止把占位符当真实客户提交。</div>
    `;
    content.querySelectorAll("[data-agent-field]").forEach(el => {
      el.addEventListener("input", () => {
        state.fields[el.dataset.agentField] = el.value;
        const preview = document.querySelector("#intakeGuideAgentPrompt");
        if (preview) preview.value = intakeGuidePrompt(state.fields);
      });
    });
    const promptArea = document.querySelector("#intakeGuideAgentPrompt");
    promptArea.value = intakeGuidePrompt(state.fields);
    document.querySelector("#intakeGuideCopyPrompt").addEventListener("click", () =>
      intakeGuideCopy(promptArea.value, "完整 Agent 提示词"));
    document.querySelector("#intakeGuideCopyJson").addEventListener("click", () =>
      intakeGuideCopy(JSON.stringify(intakeGuidePayload(state.fields), null, 2), "JSON 请求数据"));
  }
  content.querySelectorAll("[data-intake-guide-open]").forEach(b =>
    b.addEventListener("click", () => {
      state.tab = b.dataset.intakeGuideOpen;
      renderCustomerIntakeGuide();
    }));
  content.querySelector("#intakeGuideOpenAgent")?.addEventListener("click", () => {
    state.tab = "agent"; renderCustomerIntakeGuide();
  });
  content.querySelector("#intakeGuideOpenAdd")?.addEventListener("click", openCustomerForm);
  content.querySelector("#intakeGuideOpenTokens")?.addEventListener("click", () => {
    closeModal();
    setView("tools");
    renderTool("customer-intake");
  });
  content.querySelector("#intakeGuideCopyExtension")?.addEventListener("click", () =>
    intakeGuideCopy("~/chem_research/customer-crm/browser-extension/lanjing-intake/", "扩展目录"));
}

function intakeGuideCopy(text, label) {
  const success = () => toast("已复制" + label + "，请按需修改并确认后使用", "ok");
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(success).catch(() => intakeGuideFallbackCopy(text, success));
  } else intakeGuideFallbackCopy(text, success);
}
function intakeGuideFallbackCopy(text, done) {
  const area=document.createElement("textarea");
  area.value=text;area.style.position="fixed";area.style.opacity="0";
  document.body.appendChild(area);area.select();
  try {
    if (document.execCommand("copy")) done();
    else toast("无法自动复制，请在文本框中手动选中", "bad");
  } catch (_e) { toast("复制失败，请手动选择文本框内容", "bad"); }
  area.remove();
}
