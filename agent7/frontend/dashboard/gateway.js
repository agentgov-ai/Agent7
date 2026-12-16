/* Gateway tab: tool registry, held tool calls, usage, trace and audit chain.
 *
 * Reads and writes the operator endpoints under /proxy and /audit. Everything is
 * set with textContent, never markup strings, because tool names, reasons and
 * argument names come from callers and must not be rendered as markup.
 * Only operators reach these routes; the dashboard shows a clear message when
 * the operator login is missing.
 */
"use strict";

function gwEl(tag, text, className) {
  const el = document.createElement(tag);
  if (text !== undefined && text !== null) el.textContent = String(text);
  if (className) el.className = className;
  return el;
}

function gwSystem() {
  return (typeof state !== "undefined" && state.selectedSystemId) || "";
}

async function gwGet(path) {
  try {
    return await readJson(path);
  } catch (_) {
    return null;
  }
}

async function gwPost(path) {
  const response = await fetch(endpoint(path), { method: "POST", headers: { Accept: "application/json" } });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(body.detail || `request failed (${response.status})`);
  }
  return body;
}

function gwTable(headers, rows) {
  const table = gwEl("table", undefined, "gw-table");
  const head = gwEl("thead");
  const headRow = gwEl("tr");
  for (const label of headers) headRow.append(gwEl("th", label));
  head.append(headRow);
  table.append(head);
  const body = gwEl("tbody");
  for (const cells of rows) {
    const tr = gwEl("tr");
    for (const cell of cells) {
      const td = gwEl("td");
      if (cell instanceof Node) td.append(cell);
      else td.textContent = cell === null || cell === undefined ? "-" : String(cell);
      tr.append(td);
    }
    body.append(tr);
  }
  table.append(body);
  return table;
}

function gwList(items) {
  const ul = gwEl("ul", undefined, "gw-list");
  for (const item of items) ul.append(gwEl("li", item));
  return ul;
}

function gwNotice(container, message) {
  container.replaceChildren(gwEl("p", message, "int-empty"));
}

function gwStatus(message, ok) {
  const el = byId("gwStatus");
  if (!el) return;
  el.textContent = message;
  el.className = `result-text ${ok ? "wf-success" : "wf-error"}`;
  el.hidden = false;
}

async function loadGateway() {
  const sid = gwSystem();
  if (!sid) {
    await loadGwAudit();
    for (const id of ["gwApprovals", "gwTools", "gwMetrics"]) {
      const box = byId(id);
      if (box) gwNotice(box, "Select a system to see its gateway activity.");
    }
    return;
  }
  const enc = encodeURIComponent(sid);
  await Promise.all([loadGwAudit(), loadGwApprovals(enc), loadGwTools(enc), loadGwMetrics(enc)]);
}

async function loadGwAudit() {
  const box = byId("gwAudit");
  const meta = byId("gwAuditMeta");
  if (!box) return;
  const data = await gwGet("/audit/verify");
  if (!data) {
    gwNotice(box, "Operator login is required to check the audit chain.");
    return;
  }
  meta.textContent = `${data.status} - ${data.entries} entries`;
  const rows = [
    ["Status", data.status],
    ["Chained entries", data.entries],
    ["Backfilled entries", data.backfilled_entries],
    ["Rows not chained", data.unchained_rows],
    ["Keyed (HMAC)", data.keyed ? "yes" : "no"],
  ];
  const parts = [gwTable(["Check", "Result"], rows)];
  if (data.scope && data.scope.not_covered) {
    parts.push(gwEl("p", "Not covered by this chain:", "int-muted"));
    parts.push(gwList(data.scope.not_covered));
  }
  if (data.problems && data.problems.length) {
    parts.push(gwEl("p", "Problems:", "int-muted"));
    parts.push(gwList(data.problems.map(p => `${p.problem} at seq ${p.seq}`)));
  }
  box.replaceChildren(...parts);
}

async function loadGwApprovals(enc) {
  const box = byId("gwApprovals");
  const meta = byId("gwApprovalsMeta");
  const nav = byId("navGatewayCount");
  if (!box) return;
  const data = await gwGet(`/proxy/approvals?system_id=${enc}`);
  if (!data) {
    gwNotice(box, "Operator login is required to see held tool calls.");
    return;
  }
  const pending = (data.approvals || []).filter(a => a.status === "pending");
  meta.textContent = `${pending.length} pending`;
  if (nav) nav.textContent = String(pending.length);
  if (!pending.length) {
    gwNotice(box, "No held tool calls. A call is held when its tool needs a human decision.");
    return;
  }
  const rows = pending.map(a => {
    const actions = gwEl("div", undefined, "gw-actions");
    const approve = gwEl("button", "Approve", "btn-primary");
    const reject = gwEl("button", "Reject", "btn-secondary");
    approve.type = "button";
    reject.type = "button";
    approve.addEventListener("click", () => gwDecide(a.approval_id, "approve"));
    reject.addEventListener("click", () => gwDecide(a.approval_id, "reject"));
    actions.append(approve, reject);
    return [a.tool_name, (a.argument_keys || []).join(", ") || "-", a.expires_at, actions];
  });
  box.replaceChildren(gwTable(["Tool", "Argument names", "Expires", "Decision"], rows));
}

async function gwDecide(approvalId, action) {
  try {
    await gwPost(`/proxy/approvals/${encodeURIComponent(approvalId)}/${action}`);
    gwStatus(`Approval ${action === "approve" ? "approved" : "rejected"}.`, true);
  } catch (err) {
    gwStatus(err.message, false);
  }
  loadGateway();
}

async function loadGwTools(enc) {
  const box = byId("gwTools");
  const meta = byId("gwToolsMeta");
  if (!box) return;
  const data = await gwGet(`/proxy/tools?system_id=${enc}`);
  if (!data) {
    gwNotice(box, "Operator login is required to see registered tools.");
    return;
  }
  const tools = data.tools || [];
  meta.textContent = `${tools.length} registered`;
  if (!tools.length) {
    gwNotice(box, "No tools registered for this system. Register one with POST /proxy/tools.");
    return;
  }
  const rows = tools.map(t => {
    const actions = gwEl("div", undefined, "gw-actions");
    if (t.status === "pending") {
      const approve = gwEl("button", "Approve tool", "btn-primary");
      approve.type = "button";
      approve.addEventListener("click", async () => {
        try {
          await gwPost(`/proxy/tools/${enc}/${encodeURIComponent(t.tool_name)}/approve`);
          gwStatus(`Tool ${t.tool_name} approved.`, true);
        } catch (err) {
          gwStatus(err.message, false);
        }
        loadGateway();
      });
      actions.append(approve);
    } else {
      actions.append(gwEl("span", "approved", "int-muted"));
    }
    const who = t.allowed_agents == null
      ? "every agent of this system"
      : (t.allowed_agents.map(a => `${a.agent_name || a.credential_id}${a.department ? ` (${a.department})` : ""}`
          + (a.active ? "" : " [revoked]")).join(", ") || "no agent");
    return [t.tool_name, t.status, who, t.downstream_url, actions];
  });
  box.replaceChildren(gwTable(["Tool", "Status", "Who may call", "Downstream (query and credentials hidden)",
    "Action"], rows));
}

async function loadGwMetrics(enc) {
  const box = byId("gwMetrics");
  if (!box) return;
  const data = await gwGet(`/proxy/metrics?system_id=${enc}`);
  if (!data) {
    gwNotice(box, "Operator login is required to see gateway usage.");
    return;
  }
  const verdicts = Object.entries(data.decisions_by_verdict || {}).map(([k, v]) => `${k}: ${v}`);
  const denials = Object.entries(data.denials_by_reason || {}).map(([k, v]) => `${k}: ${v}`);
  const outcomes = (data.outcomes_by_status || []).map(o => [o.status, o.n, o.avg_ms, o.max_ms]);
  const usage = data.usage || {};
  const agents = (data.usage_by_agent || []).map(a => [
    a.agent_name || a.integration_id, a.calls, a.prompt_tokens, a.completion_tokens,
    `${a.cache_write_tokens || 0} / ${a.cache_read_tokens || 0}`, a.cost_usd,
    a.month_cost_usd, a.agent_budget_usd == null ? "system cap only" : a.agent_budget_usd,
  ]);
  const parts = [
    gwEl("p", "Decisions", "int-muted"),
    verdicts.length ? gwList(verdicts) : gwEl("p", "No decisions yet.", "int-empty"),
    gwEl("p", "Denials by reason", "int-muted"),
    denials.length ? gwList(denials) : gwEl("p", "No denials.", "int-empty"),
    gwEl("p", "Outcomes", "int-muted"),
    outcomes.length
      ? gwTable(["Status", "Count", "Avg ms", "Max ms"], outcomes)
      : gwEl("p", "No outcomes yet.", "int-empty"),
    gwEl("p", "Model usage", "int-muted"),
    gwTable(["Calls", "Prompt tokens", "Completion tokens", "Cost (USD)"],
      [[usage.calls, usage.prompt_tokens, usage.completion_tokens, usage.cost_usd]]),
    gwEl("p", "Model spend by agent", "int-muted"),
    agents.length
      ? gwTable(["Agent", "Calls", "Prompt tokens", "Completion tokens", "Cache write / read", "Cost (USD)",
        "This month", "Agent budget"],
        agents)
      : gwEl("p", "No model calls yet.", "int-empty"),
    gwEl("p", data.latency_note, "int-muted"),
  ];
  box.replaceChildren(...parts);
  await loadGwChargeback(box, enc);
}

async function loadGwChargeback(box, enc) {
  const month = new Date().toISOString().slice(0, 7);  // UTC month, same as the server
  const [charge, routes, departments] = await Promise.all([
    gwGet(`/proxy/chargeback?month=${month}&system_id=${enc}`),
    gwGet(`/proxy/routes?system_id=${enc}`),
    gwGet("/proxy/budgets/departments"),
  ]);
  if (charge) {
    const rows = (charge.rows || []).map(r => [
      r.department, r.team, r.agent_name || r.integration_id || "unattributed", r.model, r.calls, r.cost_usd]);
    const csv = gwEl("a", "Download CSV");
    csv.href = `/proxy/chargeback?month=${month}&system_id=${enc}&format=csv`;
    csv.setAttribute("download", `agent7-chargeback-${month}.csv`);
    box.append(
      gwEl("p", `Chargeback ${month} (estimate from operator prices, not an invoice)`, "int-muted"),
      rows.length
        ? gwTable(["Department", "Team", "Agent", "Model", "Calls", "Cost (USD)"], rows)
        : gwEl("p", "No model spend this month.", "int-empty"),
      csv,
    );
  }
  if (departments) {
    const rows = (departments.budgets || []).map(b => [b.department, b.monthly_usd, b.spent_this_month_usd]);
    box.append(
      gwEl("p", "Department budgets (all systems in the organization)", "int-muted"),
      rows.length
        ? gwTable(["Department", "Monthly cap (USD)", "Spent this month"], rows)
        : gwEl("p", "No department budgets.", "int-empty"),
    );
  }
  if (routes) {
    const rows = (routes.routes || []).map(r => [r.task, r.model]);
    box.append(
      gwEl("p", "Model routing (model \"auto\" + task)", "int-muted"),
      rows.length ? gwTable(["Task", "Routed to"], rows) : gwEl("p", "No routing rules.", "int-empty"),
    );
  }
}

async function gwTrace(decisionId) {
  const box = byId("gwTrace");
  if (!box) return;
  const data = await gwGet(`/proxy/trace?decision_id=${encodeURIComponent(decisionId)}`);
  if (!data) {
    gwNotice(box, "No decision with that id, or operator login is missing.");
    return;
  }
  const d = data.decision || {};
  const outcome = data.outcome || null;
  const usage = data.usage || null;
  const parts = [
    gwTable(["Field", "Value"], [
      ["Decision", data.decision_id],
      ["Verdict", d.verdict],
      ["Reason code", d.reason_code],
      ["Reason", d.reason],
      ["Governed action", data.governed_action ? data.governed_action.action_type : "-"],
      ["Outcome", outcome ? `${outcome.status} (evidence: ${outcome.evidence_class || "-"})` : "none recorded"],
      ["Usage", usage ? `${usage.prompt_tokens} + ${usage.completion_tokens} tokens` : "none"],
      ["Audit entries", (data.audit_entries || []).length],
    ]),
  ];
  if ((data.approvals || []).length) {
    parts.push(gwEl("p", "Approvals", "int-muted"));
    parts.push(gwList(data.approvals.map(a => `${a.approval_id}: ${a.status}`)));
  }
  parts.push(gwEl("p", "Not recorded for this decision:", "int-muted"));
  parts.push(gwList(data.not_recorded || []));
  box.replaceChildren(...parts);
}

const GW_NAV = `<button type="button" class="nav-item" data-tab="gateway">
  <svg class="nav-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" aria-hidden="true"><path d="M4 7h16M4 12h10M4 17h7"/></svg>
  Gateway
  <span class="nav-count" id="navGatewayCount">0</span>
</button>`;

const GW_PANEL = `<div id="tab-gateway" class="tab-panel">
  <div class="tab-header"><div>
    <h1>Gateway</h1>
    <p class="tab-subtitle">Tools and model calls routed through Agent7: held calls, decisions, usage, trace and audit chain</p>
  </div></div>
  <section class="card"><div class="card-head"><h2>Audit chain</h2><span class="int-muted" id="gwAuditMeta">-</span></div>
    <div id="gwAudit"><p class="int-empty">Loading...</p></div></section>
  <section class="card"><div class="card-head"><h2>Held tool calls</h2><span class="int-muted" id="gwApprovalsMeta">-</span></div>
    <div id="gwApprovals"></div><p id="gwStatus" class="result-text" hidden></p></section>
  <section class="card"><div class="card-head"><h2>Registered tools</h2><span class="int-muted" id="gwToolsMeta">-</span></div>
    <div id="gwTools"></div></section>
  <section class="card"><div class="card-head"><h2>Usage and outcomes</h2></div><div id="gwMetrics"></div></section>
  <section class="card"><div class="card-head"><h2>Trace a decision</h2></div>
    <form id="gwTraceForm" class="gw-form"><input id="gwTraceId" type="text" maxlength="80" placeholder="DEC-..." aria-label="Decision id"><button type="submit" class="btn-primary">Trace</button></form>
    <div id="gwTrace"></div></section>
</div>`;

const GW_CSS = `.gw-table{width:100%;border-collapse:collapse;font-size:13px}
.gw-table th,.gw-table td{text-align:left;padding:6px 8px;border-bottom:1px solid #e5e5e5;vertical-align:top;word-break:break-word}
.gw-list{margin:4px 0 12px;padding-left:18px;font-size:13px}
.gw-actions{display:flex;gap:8px;flex-wrap:wrap}
.gw-form{display:flex;gap:8px;margin-bottom:12px}
.gw-form input{flex:1;min-width:0;padding:8px;font:inherit}`;

function gwBuild() {
  if (byId("tab-gateway")) return;
  const style = gwEl("style");
  style.textContent = GW_CSS;
  document.head.append(style);
  const coverageNav = document.querySelector('.nav-item[data-tab="coverage"]');
  if (coverageNav) coverageNav.insertAdjacentHTML("beforebegin", GW_NAV);
  const coveragePanel = byId("tab-coverage");
  if (coveragePanel) coveragePanel.insertAdjacentHTML("beforebegin", GW_PANEL);
  const nav = document.querySelector('.nav-item[data-tab="gateway"]');
  if (nav) {
    nav.addEventListener("click", () => {
      switchTab("gateway");
      loadGateway();
    });
  }
  const form = byId("gwTraceForm");
  if (form) {
    form.addEventListener("submit", event => {
      event.preventDefault();
      const value = (byId("gwTraceId").value || "").trim();
      if (value) gwTrace(value);
    });
  }
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", gwBuild);
} else {
  gwBuild();
}
