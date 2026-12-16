/* Agent7 — Integrations & Governance Coverage.
 *
 * Loaded after app.js and reuses its globals (state, byId, endpoint, switchTab).
 * Every value from the API is escaped before it reaches the DOM: telemetry is
 * untrusted input. Integration tokens are displayed once, at creation, and are
 * never stored in browser storage.
 */
(function () {
  "use strict";

  const intState = {
    catalog: null,
    integrations: [],
    selectedId: null,
    coverage: null,
    selectedFinding: null,
    wizard: null,
    validateTimer: null,
  };

  // ── helpers ────────────────────────────────────────────────────────────
  function esc(value) {
    if (value === null || value === undefined) return "";
    return String(value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  async function api(path, options) {
    const opts = Object.assign({ credentials: "same-origin" }, options || {});
    if (opts.body && typeof opts.body !== "string") {
      opts.body = JSON.stringify(opts.body);
      opts.headers = Object.assign({ "Content-Type": "application/json" }, opts.headers || {});
    }
    const response = await fetch(endpoint(path), opts);
    let payload = null;
    try { payload = await response.json(); } catch (_) { payload = null; }
    if (!response.ok) {
      const detail = payload && payload.detail ? payload.detail : `HTTP ${response.status}`;
      throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    }
    return payload;
  }

  function systemId() {
    return (typeof state !== "undefined" && state.selectedSystemId) || "";
  }

  function ago(ts) {
    if (!ts) return "never";
    const then = new Date(ts).getTime();
    if (Number.isNaN(then)) return "-";
    const s = Math.max(0, Math.round((Date.now() - then) / 1000));
    if (s < 60) return `${s}s ago`;
    if (s < 3600) return `${Math.round(s / 60)}m ago`;
    if (s < 86400) return `${Math.round(s / 3600)}h ago`;
    return `${Math.round(s / 86400)}d ago`;
  }

  const TYPE_META = {
    gateway: { short: "Gateway", chip: "enforce", chipText: "Can block",
      icon: '<path d="M12 2 4 6v6c0 5 3.4 8.9 8 10 4.6-1.1 8-5 8-10V6l-8-4Z"/><path d="M9 12h6"/>' },
    otel_collector: { short: "OTel Collector", chip: "observe", chipText: "Observe only",
      icon: '<path d="M3 12h4l3-8 4 16 3-8h4"/>' },
    cloud_gcp: { short: "Google Cloud", chip: "config", chipText: "Config only",
      icon: '<path d="M7 18a5 5 0 0 1-.6-10A6 6 0 0 1 18 9a4.5 4.5 0 0 1-.5 9Z"/>' },
    sdk: { short: "SDK", chip: "evaluate", chipText: "In-process",
      icon: '<path d="m8 9-4 3 4 3"/><path d="m16 9 4 3-4 3"/><path d="m14 5-4 14"/>' },
    cloud_aws: { short: "AWS", chip: "none", chipText: "Design only",
      icon: '<path d="M4 15c5 3 11 3 16 0"/><path d="M6 9h12"/>' },
  };

  function typeIcon(type) {
    const meta = TYPE_META[type] || TYPE_META.sdk;
    return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${meta.icon}</svg>`;
  }

  function healthBadge(health) {
    const st = (health && health.state) || "pending";
    return `<span class="health ${esc(st)}"><span class="health-dot"></span>${esc(st)}</span>`;
  }

  function copyButton(targetId) {
    return `<button type="button" class="copy-btn" data-copy="${esc(targetId)}">Copy</button>`;
  }

  function wireCopyButtons(root) {
    root.querySelectorAll("[data-copy]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const el = document.getElementById(btn.dataset.copy);
        if (!el) return;
        try {
          await navigator.clipboard.writeText(el.textContent);
          btn.textContent = "Copied";
          setTimeout(() => { btn.textContent = "Copy"; }, 1400);
        } catch (_) { btn.textContent = "Select & copy"; }
      });
    });
  }

  function showError(where, err) {
    const el = byId(where);
    if (el) el.innerHTML = `<p class="form-error">${esc(err.message || err)}</p>`;
  }

  // ── Integrations tab ───────────────────────────────────────────────────
  async function loadIntegrations() {
    try {
      if (!intState.catalog) intState.catalog = await api("/integrations/catalog");
      renderPaths();
      const sys = systemId();
      const data = await api(`/integrations${sys ? `?system_id=${encodeURIComponent(sys)}` : ""}`);
      intState.integrations = data.integrations || [];
      renderList();
      const count = byId("navIntegrationsCount");
      if (count) count.textContent = String(intState.integrations.length);
      if (intState.selectedId) await loadDetail(intState.selectedId);
    } catch (err) {
      showError("intList", err);
    }
  }

  function renderPaths() {
    const root = byId("intPaths");
    if (!root || !intState.catalog) return;
    const order = ["gateway", "otel_collector", "cloud_gcp", "sdk"];
    root.innerHTML = order.map((type) => {
      const entry = intState.catalog.types.find((t) => t.integration_type === type);
      if (!entry) return "";
      const meta = TYPE_META[type];
      const bullets = (entry.can_enforce && entry.can_enforce.length ? entry.can_enforce : entry.can_observe).slice(0, 2);
      return `<button type="button" class="int-path" data-connect-type="${esc(type)}">
        <div class="int-path-top"><span class="int-path-icon">${typeIcon(type)}</span>
          <span class="chip ${esc(meta.chip)}">${esc(meta.chipText)}</span></div>
        <h3>${esc(entry.title)}</h3>
        <p class="persona">${esc(entry.persona)}</p>
        <ul>${bullets.map((b) => `<li>${esc(b)}</li>`).join("")}</ul>
      </button>`;
    }).join("");
    root.querySelectorAll("[data-connect-type]").forEach((btn) =>
      btn.addEventListener("click", () => openWizard(btn.dataset.connectType)));
  }

  function renderList() {
    const root = byId("intList");
    const meta = byId("intListMeta");
    if (!root) return;
    const list = intState.integrations;
    if (meta) {
      const healthy = list.filter((i) => i.health && i.health.state === "healthy").length;
      meta.textContent = list.length ? `${healthy} of ${list.length} healthy` : "none yet";
    }
    if (!list.length) {
      root.innerHTML = `<p class="int-empty">No integrations for this system yet. Choose a path above. Most customers start with the gateway (to block) plus the collector (to observe), with no application code changes.</p>`;
      return;
    }
    root.innerHTML = list.map((i) => {
      const meta2 = TYPE_META[i.integration_type] || TYPE_META.sdk;
      const h = i.health || {};
      const c = h.counters || {};
      return `<div class="int-row ${i.integration_id === intState.selectedId ? "selected" : ""}" data-int="${esc(i.integration_id)}" tabindex="0">
        <div><div class="name">${esc(i.name)}</div>
          <div class="sub">${esc(meta2.short)} for ${esc(i.system_id)}${i.environment ? `, ${esc(i.environment)}` : ""}</div></div>
        <div>${healthBadge(h)}</div>
        <div class="kv"><b>Last data</b>${esc(ago(h.last_data_at))}</div>
        <div class="kv"><b>Accepted / rejected</b>${esc(c.accepted || 0)} / ${esc(c.rejected || 0)}${c.ignored ? `, ${esc(c.ignored)} ignored` : ""}</div>
        <div><span class="chip ${esc(meta2.chip)}">${esc(meta2.chipText)}</span></div>
      </div>`;
    }).join("");
    root.querySelectorAll("[data-int]").forEach((row) => {
      row.addEventListener("click", () => selectIntegration(row.dataset.int));
      row.addEventListener("keydown", (e) => { if (e.key === "Enter") selectIntegration(row.dataset.int); });
    });
  }

  async function selectIntegration(id) {
    intState.selectedId = id;
    renderList();
    await loadDetail(id);
    const card = byId("intDetailCard");
    if (card) card.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  async function loadDetail(id) {
    const card = byId("intDetailCard");
    const body = byId("intDetailBody");
    if (!card || !body) return;
    card.classList.remove("hidden");
    body.innerHTML = '<p class="int-empty">Loading...</p>';
    let data;
    try {
      data = await api(`/integrations/${encodeURIComponent(id)}`);
    } catch (err) {
      showError("intDetailBody", err);
      return;
    }
    const i = data.integration;
    const cap = i.capabilities || {};
    const h = i.health || {};
    byId("intDetailTitle").textContent = i.name;
    byId("intDetailSub").textContent = `${cap.title || i.integration_type}. Created ${new Date(i.created_at).toLocaleString()} (${i.integration_id})`;

    const actions = [];
    if (i.integration_type === "cloud_gcp" && i.status === "active") actions.push('<button type="button" class="btn-primary" data-act="sync">Sync now</button>');
    if (i.status === "active" && i.integration_type !== "cloud_gcp") actions.push('<button type="button" class="btn-secondary" data-act="rotate">Issue new token</button>');
    if (i.status === "active") actions.push('<button type="button" class="btn-secondary" data-act="suspend">Suspend</button>');
    if (i.status === "suspended") actions.push('<button type="button" class="btn-primary" data-act="resume">Resume</button>');
    if (i.status !== "revoked") actions.push('<button type="button" class="btn-secondary" data-act="revoke">Revoke</button>');
    byId("intDetailActions").innerHTML = actions.join("");
    byId("intDetailActions").querySelectorAll("[data-act]").forEach((btn) =>
      btn.addEventListener("click", () => detailAction(i, btn.dataset.act)));

    const stats = h.counters || {};
    let html = `<div class="int-detail-grid">
      <div class="int-box"><h3>Health</h3>${healthBadge(h)}
        <p style="margin-top:8px">${esc(h.explanation)}</p>
        <div class="int-stats">
          <div class="int-stat"><b>${esc(stats.accepted || 0)}</b><span>accepted</span></div>
          <div class="int-stat"><b>${esc(stats.rejected || 0)}</b><span>rejected</span></div>
          <div class="int-stat"><b>${esc(stats.duplicates || 0)}</b><span>duplicates</span></div>
          <div class="int-stat"><b>${esc(ago(h.last_seen_at))}</b><span>last contact</span></div>
        </div></div>
      <div class="int-box"><h3>What it can see and do</h3>
        <ul class="can">${(cap.can_observe || []).map((x) => `<li>${esc(x)}</li>`).join("")}
        ${(cap.can_enforce || []).map((x) => `<li><b>Enforce:</b> ${esc(x)}</li>`).join("")}</ul></div>
      <div class="int-box"><h3>Limits (not covered)</h3>
        <ul class="cannot">${(cap.cannot || []).map((x) => `<li>${esc(x)}</li>`).join("")}</ul>
        ${cap.semconv_note ? `<p style="margin-top:8px">${esc(cap.semconv_note)}</p>` : ""}</div>
      <div class="int-box"><h3>Permissions required</h3>
        <ul>${(cap.permissions || []).map((x) => `<li>${esc(x)}</li>`).join("")}</ul></div>
    </div>`;

    if (i.integration_type === "gateway" || i.integration_type === "otel_collector") {
      html += routeMapEditor(i);
    }
    if (i.integration_type === "cloud_gcp") {
      html += cloudSection(data.connector_runs || []);
    }
    if (data.credentials && data.credentials.length) {
      html += `<div class="int-section"><h3>Credentials</h3><table class="mini-table">
        <thead><tr><th>Credential</th><th>Prefix</th><th>Created</th><th>Last used</th><th>Status</th><th></th></tr></thead><tbody>
        ${data.credentials.map((c) => `<tr><td class="mono">${esc(c.credential_id)}</td><td class="mono">${esc(c.token_prefix)}…</td>
          <td>${esc(ago(c.created_at))}</td><td>${esc(ago(c.last_used_at))}</td>
          <td>${c.revoked_at ? '<span class="chip danger">revoked</span>' : '<span class="chip enforce">active</span>'}</td>
          <td>${c.revoked_at ? "" : `<button type="button" class="link-btn danger" data-revoke-cred="${esc(c.credential_id)}">Revoke</button>`}</td></tr>`).join("")}
        </tbody></table></div>`;
    }
    const setup = data.setup || {};
    html += `<div class="int-section"><h3>Setup</h3>
      <ol style="padding-left:18px;font-size:.875rem;line-height:1.7;color:var(--text-secondary)">${(setup.steps || []).map((s) => `<li>${esc(s)}</li>`).join("")}</ol>
      <div class="snippet">${copyButton("intSnippetText")}<span id="intSnippetText">${esc(setup.snippet)}</span></div></div>`;
    if (data.audit && data.audit.length) {
      html += `<div class="int-section"><h3>Audit trail</h3><table class="mini-table"><thead><tr><th>When</th><th>Action</th><th>By</th></tr></thead><tbody>
        ${data.audit.slice(0, 12).map((a) => `<tr><td>${esc(new Date(a.created_at).toLocaleString())}</td><td class="mono">${esc(a.action)}</td><td>${esc(a.actor)}</td></tr>`).join("")}
        </tbody></table></div>`;
    }
    body.innerHTML = html;
    wireCopyButtons(body);
    body.querySelectorAll("[data-revoke-cred]").forEach((btn) => btn.addEventListener("click", async () => {
      try {
        await api(`/integrations/${encodeURIComponent(i.integration_id)}/credentials/${encodeURIComponent(btn.dataset.revokeCred)}/revoke`, { method: "POST" });
        await loadIntegrations();
      } catch (err) { showError("intDetailBody", err); }
    }));
    wireRouteEditor(i);
    if (i.integration_type === "cloud_gcp") loadObservations(i.integration_id);
  }

  function routeMapEditor(i) {
    const routes = (i.config && i.config.route_map) || [];
    const rows = routes.map((r, idx) => routeRow(r, idx)).join("");
    return `<div class="int-section"><h3>Route map <span class="int-muted">: which API route is which approved capability</span></h3>
      <table class="route-table" id="routeTable"><thead><tr><th style="width:120px">Method</th><th>Path</th><th>Capability</th><th></th></tr></thead>
      <tbody>${rows}</tbody></table>
      <div style="display:flex;gap:10px;margin-top:10px;align-items:center">
        <button type="button" class="link-btn" id="routeAdd">+ Add route</button>
        <button type="button" class="btn-primary" id="routeSave">Save route map</button>
        <span id="routeMsg" class="int-muted"></span></div>
      <div id="discoveredRoutes"></div></div>`;
  }

  function routeRow(r, idx) {
    const methods = ["GET", "POST", "PUT", "PATCH", "DELETE"];
    return `<tr data-row="${idx}">
      <td><select data-f="method">${methods.map((m) => `<option ${m === r.method ? "selected" : ""}>${m}</option>`).join("")}</select></td>
      <td><input data-f="path" value="${esc(r.path)}" placeholder="/orders/{order_id}" /></td>
      <td><input data-f="capability" value="${esc(r.capability)}" placeholder="cancel_order" /></td>
      <td><button type="button" class="link-btn danger" data-del>Remove</button></td></tr>`;
  }

  function wireRouteEditor(i) {
    const table = byId("routeTable");
    if (!table) return;
    const tbody = table.querySelector("tbody");
    const bindRemove = () => tbody.querySelectorAll("[data-del]").forEach((b) => { b.onclick = () => b.closest("tr").remove(); });
    bindRemove();
    byId("routeAdd").onclick = () => { tbody.insertAdjacentHTML("beforeend", routeRow({ method: "POST", path: "", capability: "" }, tbody.children.length)); bindRemove(); };
    byId("routeSave").onclick = async () => {
      const route_map = [...tbody.querySelectorAll("tr")].map((tr) => ({
        method: tr.querySelector('[data-f="method"]').value,
        path: tr.querySelector('[data-f="path"]').value.trim(),
        capability: tr.querySelector('[data-f="capability"]').value.trim(),
      })).filter((r) => r.path && r.capability);
      const msg = byId("routeMsg");
      try {
        await api(`/integrations/${encodeURIComponent(i.integration_id)}/config`, { method: "PATCH", body: { config: Object.assign({}, i.config, { route_map }) } });
        msg.textContent = "Saved. Takes effect on the next request.";
      } catch (err) { msg.textContent = err.message; msg.className = "form-error"; }
    };
    loadDiscovered(i);
  }

  async function loadDiscovered(i) {
    const root = byId("discoveredRoutes");
    if (!root) return;
    try {
      const cov = await api(`/systems/${encodeURIComponent(i.system_id)}/governance-coverage`);
      const routes = cov.discovered_routes || [];
      if (!routes.length) return;
      root.innerHTML = `<div class="int-box" style="margin-top:14px"><h3>Seen in traffic, not mapped (${routes.length})</h3>
        <p>These requests matched no route, so they were denied in enforce mode. Map the legitimate ones; never approve automatically.</p>
        <table class="mini-table" style="margin-top:8px"><thead><tr><th>Method</th><th>Route</th><th>Source</th><th>Count</th><th></th></tr></thead><tbody>
        ${routes.slice(0, 15).map((r) => `<tr><td>${esc(r.method)}</td><td class="mono">${esc(r.route)}</td><td>${esc(r.source)}</td><td>${esc(r.count)}</td>
        <td><button type="button" class="link-btn" data-map-method="${esc(r.method)}" data-map-path="${esc(r.route)}">Map…</button></td></tr>`).join("")}
        </tbody></table></div>`;
      root.querySelectorAll("[data-map-path]").forEach((btn) => btn.addEventListener("click", () => {
        const tbody = byId("routeTable").querySelector("tbody");
        tbody.insertAdjacentHTML("beforeend", routeRow({ method: btn.dataset.mapMethod, path: btn.dataset.mapPath, capability: "" }, tbody.children.length));
        tbody.lastElementChild.querySelector('[data-f="capability"]').focus();
      }));
    } catch (_) { /* coverage optional here */ }
  }

  function cloudSection(runs) {
    const last = runs[0];
    const perms = last ? Object.entries(last.permissions || {}) : [];
    return `<div class="int-section"><h3>Last sync</h3>
      ${last ? `<div class="int-box"><div class="row" style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
        <span class="chip ${last.status === "ok" ? "enforce" : last.status === "partial" ? "config" : "danger"}">${esc(last.status)}</span>
        <span class="int-muted">${esc(new Date(last.started_at).toLocaleString())}: ${esc((last.summary || {}).services || 0)} services, ${esc((last.summary || {}).audit_entries || 0)} audit entries</span></div>
        <table class="mini-table" style="margin-top:10px"><thead><tr><th>Permission</th><th>Result</th></tr></thead><tbody>
        ${perms.map(([p, s]) => `<tr><td class="mono">${esc(p)}</td><td><span class="chip ${s === "granted" ? "enforce" : "danger"}">${esc(s)}</span></td></tr>`).join("")}</tbody></table>
        ${(last.errors || []).length ? `<p class="form-error" style="margin-top:8px">${esc(last.errors.join(" | "))}</p>` : ""}</div>`
      : '<p class="int-empty">Never synced. Click "Sync now".</p>'}
      <div id="cloudObservations"></div></div>`;
  }

  async function loadObservations(id) {
    const root = byId("cloudObservations");
    if (!root) return;
    try {
      const data = await api(`/integrations/${encodeURIComponent(id)}/observations?kind=resource_snapshot`);
      const seen = new Set();
      const latest = data.observations.filter((o) => (seen.has(o.resource_name) ? false : seen.add(o.resource_name)));
      const bypass = data.bypass_protection || {};
      root.innerHTML = `<div class="int-section"><h3>Cloud Run services <span class="int-muted">: configuration, not actions</span></h3>
        <table class="mini-table"><thead><tr><th>Service</th><th>Ingress</th><th>Public invoke</th><th>Runtime identity</th><th>Containers</th><th>Bypass protection</th></tr></thead><tbody>
        ${latest.map((o) => { const d = o.data || {}; const b = bypass[d.service];
          return `<tr><td class="mono">${esc(d.service)}<div class="int-muted">${esc(d.region)}</div></td>
          <td>${esc((d.ingress || "").replace("INGRESS_TRAFFIC_", "").toLowerCase())}</td>
          <td>${d.invoker_public === null || d.invoker_public === undefined ? '<span class="chip none">unknown</span>' : d.invoker_public ? '<span class="chip config">public</span>' : '<span class="chip enforce">authenticated</span>'}</td>
          <td class="mono">${esc(d.service_account || "default compute SA")}</td>
          <td>${esc((d.containers || []).map((c) => c.name).join(", "))}</td>
          <td>${b ? `<span class="chip ${b.status === "verified_by_config" ? "enforce" : "unverified"}">${esc(b.status.replace(/_/g, " "))}</span>` : '<span class="int-muted">not gated</span>'}</td></tr>`; }).join("")}
        </tbody></table><p class="int-muted" style="margin-top:8px">${esc(data.note)}</p></div>`;
    } catch (err) { root.innerHTML = `<p class="form-error">${esc(err.message)}</p>`; }
  }

  async function detailAction(i, act) {
    const base = `/integrations/${encodeURIComponent(i.integration_id)}`;
    try {
      if (act === "sync") {
        const btn = document.querySelector('[data-act="sync"]');
        if (btn) { btn.disabled = true; btn.textContent = "Syncing…"; }
        await api(`${base}/sync`, { method: "POST" });
      } else if (act === "rotate") {
        const res = await api(`${base}/credentials`, { method: "POST" });
        openTokenModal("New token issued", res.token, res.setup);
      } else if (act === "revoke") {
        // In-page confirmation rather than a blocking browser dialog.
        const ok = await inlineConfirm(`Revoke "${i.name}"? Its credentials stop working immediately and it cannot be reactivated.`);
        if (!ok) return;
        await api(`${base}/revoke`, { method: "POST", body: { reason: "revoked from dashboard" } });
      } else {
        await api(`${base}/${act}`, { method: "POST", body: { reason: `${act} from dashboard` } });
      }
      await loadIntegrations();
    } catch (err) {
      showError("intDetailBody", err);
    }
  }

  function inlineConfirm(message) {
    return new Promise((resolve) => {
      openModal({
        step: "Confirm", title: "Are you sure?",
        body: `<p style="font-size:.95rem;color:var(--text-secondary);line-height:1.55">${esc(message)}</p>`,
        foot: '<button type="button" class="btn-secondary" data-m="no">Cancel</button><button type="button" class="btn-primary" data-m="yes">Revoke</button>',
        onFoot: (which) => { closeModal(); resolve(which === "yes"); },
      });
    });
  }

  // ── Modal + wizard ─────────────────────────────────────────────────────
  function openModal({ step, title, body, foot, onFoot }) {
    byId("intModalStep").textContent = step || "";
    byId("intModalTitle").textContent = title || "";
    byId("intModalBody").innerHTML = body || "";
    byId("intModalFoot").innerHTML = foot || "";
    byId("intModal").classList.remove("hidden");
    byId("intModalFoot").querySelectorAll("[data-m]").forEach((b) => b.addEventListener("click", () => onFoot && onFoot(b.dataset.m)));
    wireCopyButtons(byId("intModalBody"));
  }

  function closeModal() {
    byId("intModal").classList.add("hidden");
    // Never leave a one-time token in the DOM after the dialog closes.
    byId("intModalBody").innerHTML = "";
    byId("intModalFoot").innerHTML = "";
    if (intState.validateTimer) { clearInterval(intState.validateTimer); intState.validateTimer = null; }
    intState.wizard = null;
  }

  function openTokenModal(title, token, setup) {
    openModal({
      step: "Credential", title,
      body: tokenBlock(token) + (setup ? `<div class="snippet" style="margin-top:14px">${copyButton("tokSnip")}<span id="tokSnip">${esc(setup.snippet)}</span></div>` : ""),
      foot: '<button type="button" class="btn-primary" data-m="done">I stored it</button>',
      onFoot: () => { closeModal(); loadIntegrations(); },
    });
  }

  function tokenBlock(token) {
    if (!token) return "";
    return `<div class="token-reveal"><p><b>Shown once.</b> Store this in your secret manager now. Agent7 keeps only a hash and cannot show it again.</p>
      <div class="token-value"><code id="tokVal">${esc(token)}</code><button type="button" class="btn-secondary" data-copy="tokVal">Copy</button></div></div>`;
  }

  function openWizard(type) {
    intState.wizard = { step: 1, type: type || "gateway" };
    renderWizard();
  }

  function renderWizard() {
    const w = intState.wizard;
    if (!w) return;
    if (w.step === 1) {
      const types = ["gateway", "otel_collector", "cloud_gcp", "sdk"];
      openModal({
        step: "Step 1 of 3: choose how to connect", title: "Connect a service",
        body: `<p class="int-muted" style="margin-bottom:14px">Pick what your team has permission to change. You can add more integrations later. Gateway + collector need no application code changes.</p>
          <div class="int-type-grid">${types.map((t) => { const e = intState.catalog.types.find((x) => x.integration_type === t) || {}; const m = TYPE_META[t];
            return `<button type="button" class="int-type ${w.type === t ? "selected" : ""}" data-pick="${t}"><span class="chip ${m.chip}">${m.chipText}</span><h4>${esc(e.title)}</h4><p>${esc(e.persona)}</p></button>`; }).join("")}</div>`,
        foot: '<button type="button" class="btn-secondary" data-m="cancel">Cancel</button><button type="button" class="btn-primary" data-m="next">Continue</button>',
        onFoot: (m) => { if (m === "cancel") closeModal(); else { w.step = 2; renderWizard(); } },
      });
      byId("intModalBody").querySelectorAll("[data-pick]").forEach((b) => b.addEventListener("click", () => { w.type = b.dataset.pick; renderWizard(); }));
      return;
    }
    if (w.step === 2) {
      const sys = systemId();
      const typeFields = {
        gateway: `<label class="full">Route map <span class="help">One per line: METHOD /path/{param} capability_name. Unmapped routes are denied in enforce mode.</span>
            <textarea id="wzRoutes" rows="5" placeholder="POST /orders create_order&#10;DELETE /orders/{order_id} cancel_order">${esc(w.routes || "")}</textarea></label>`,
        otel_collector: `<p class="full int-muted">The collector exports OTLP/HTTP JSON to Agent7. HTTP routes are mapped through the gateway's route map for this system.</p>`,
        cloud_gcp: `<label>GCP project id<input id="wzProject" value="${esc(w.project || "")}" placeholder="my-project-123" /></label>
          <label>Regions <span class="help">comma separated</span><input id="wzRegions" value="${esc(w.regions || "us-central1")}" /></label>
          <label>Gated services <span class="help">Cloud Run services that must only be reachable through the gateway</span><input id="wzGated" value="${esc(w.gated || "")}" placeholder="my-agent" /></label>
          <label>Agent7 service account <span class="help">shown in the grant commands</span><input id="wzSa" value="${esc(w.sa || "")}" placeholder="agent7-api@PROJECT.iam.gserviceaccount.com" /></label>`,
        sdk: `<p class="full int-muted">The SDK sends events and asks for decisions in-process. It needs a code change in the service.</p>`,
      };
      openModal({
        step: `Step 2 of 3: ${TYPE_META[w.type].short}`, title: "Describe the deployment",
        body: `<div class="int-form">
          <label>Name<input id="wzName" value="${esc(w.name || `${TYPE_META[w.type].short} for ${sys || "system"}`)}" /></label>
          <label>System id <span class="help">the governed system (ACAP owner)</span><input id="wzSystem" value="${esc(w.system || sys)}" /></label>
          <label>Environment<input id="wzEnv" value="${esc(w.env || "production")}" /></label>
          <label>Deployment id<input id="wzDep" value="${esc(w.dep || "")}" placeholder="my-agent@cloud-run" /></label>
          ${typeFields[w.type] || ""}
          <div class="full int-box"><h3>Permissions this needs</h3><ul class="perm-list">${((intState.catalog.types.find((x) => x.integration_type === w.type) || {}).permissions || []).map((p) => `<li>${esc(p)}</li>`).join("")}</ul></div>
          <p class="full form-error" id="wzErr"></p></div>`,
        foot: '<button type="button" class="btn-secondary" data-m="back">Back</button><button type="button" class="btn-primary" data-m="create">Create integration</button>',
        onFoot: (m) => { if (m === "back") { w.step = 1; renderWizard(); } else createFromWizard(); },
      });
      return;
    }
  }

  function parseRoutes(text) {
    return (text || "").split("\n").map((l) => l.trim()).filter(Boolean).map((line) => {
      const [method, path, capability] = line.split(/\s+/);
      return { method: (method || "").toUpperCase(), path: path || "", capability: capability || "" };
    });
  }

  async function createFromWizard() {
    const w = intState.wizard;
    const val = (id) => (byId(id) ? byId(id).value.trim() : "");
    Object.assign(w, { name: val("wzName"), system: val("wzSystem"), env: val("wzEnv"), dep: val("wzDep"),
      routes: val("wzRoutes"), project: val("wzProject"), regions: val("wzRegions"), gated: val("wzGated"), sa: val("wzSa") });
    const config = {};
    if (w.type === "gateway") config.route_map = parseRoutes(w.routes);
    if (w.type === "cloud_gcp") {
      config.project_id = w.project;
      config.regions = w.regions.split(",").map((s) => s.trim()).filter(Boolean);
      config.gated_services = w.gated.split(",").map((s) => s.trim()).filter(Boolean);
      if (w.sa) config.service_account = w.sa;
    }
    try {
      const res = await api("/integrations", { method: "POST", body: {
        system_id: w.system, name: w.name, integration_type: w.type, environment: w.env || null,
        deployment_id: w.dep || null, config } });
      w.step = 3;
      w.created = res;
      renderConnected(res);
    } catch (err) {
      const e = byId("wzErr");
      if (e) e.textContent = err.message;
    }
  }

  function renderConnected(res) {
    const i = res.integration;
    const token = res.credential && res.credential.token;
    const setup = res.setup || {};
    openModal({
      step: "Step 3 of 3: install and validate", title: `${i.name} created`,
      body: `${tokenBlock(token)}
        <ol style="padding-left:18px;margin:14px 0;font-size:.9rem;line-height:1.7;color:var(--text-secondary)">${(setup.steps || []).map((s) => `<li>${esc(s)}</li>`).join("")}</ol>
        <div class="snippet">${copyButton("wzSnip")}<span id="wzSnip">${esc(setup.snippet)}</span></div>
        <div class="validate-state" id="wzValidate"><span class="spinner"></span>Waiting for first contact…</div>`,
      foot: '<button type="button" class="btn-primary" data-m="done">Done</button>',
      onFoot: () => { closeModal(); intState.selectedId = i.integration_id; loadIntegrations(); },
    });
    if (i.integration_type === "cloud_gcp") {
      byId("wzValidate").innerHTML = '<button type="button" class="btn-secondary" id="wzSync">Grant the roles above, then click to sync</button>';
      byId("wzSync").onclick = async () => {
        byId("wzValidate").innerHTML = '<span class="spinner"></span>Syncing…';
        try {
          const r = await api(`/integrations/${encodeURIComponent(i.integration_id)}/sync`, { method: "POST" });
          byId("wzValidate").innerHTML = `<span class="chip ${r.status === "ok" ? "enforce" : r.status === "partial" ? "config" : "danger"}">${esc(r.status)}</span> ${esc(r.observations)} observations${r.errors.length ? `. ${esc(r.errors[0])}` : ""}`;
        } catch (err) { byId("wzValidate").innerHTML = `<span class="form-error">${esc(err.message)}</span>`; }
      };
      return;
    }
    intState.validateTimer = setInterval(async () => {
      try {
        const d = await api(`/integrations/${encodeURIComponent(i.integration_id)}`);
        const st = d.integration.health.state;
        if (st !== "pending") {
          byId("wzValidate").innerHTML = `${healthBadge(d.integration.health)} <span class="int-muted">${esc(d.integration.health.explanation)}</span>`;
          clearInterval(intState.validateTimer);
          intState.validateTimer = null;
        }
      } catch (_) { /* keep polling */ }
    }, 3000);
  }

  // ── Coverage tab ───────────────────────────────────────────────────────
  const COV_CHIP = {
    enforced: ["enforce", "Enforced"],
    enforced_bypass_unverified: ["enforce", "Enforced, bypass unverified"],
    evaluated_not_enforced: ["evaluate", "Evaluated, not enforced"],
    observed_only: ["observe", "Observed only"],
    not_observed: ["none", "No evidence"],
  };

  async function loadCoverage() {
    const sys = systemId();
    if (!sys) return;
    try {
      const cov = await api(`/systems/${encodeURIComponent(sys)}/governance-coverage`);
      intState.coverage = cov;
      renderCoverage(cov);
      const findings = await api(`/findings?system_id=${encodeURIComponent(sys)}`);
      renderFindingList(findings.findings || []);
    } catch (err) {
      showError("covBanner", err);
    }
  }

  function renderCoverage(cov) {
    const banner = byId("covBanner");
    banner.className = `cov-banner ${cov.overall.label}`;
    banner.innerHTML = `<div><div class="label">${esc(cov.overall.label.replace(/_/g, " ").replace(/^./, (ch) => ch.toUpperCase()))}</div><div class="text">${esc(cov.overall.text)}</div></div>
      <div class="meta"><span class="chip ${cov.enforcement_mode === "enforce" ? "enforce" : "evaluate"}">mode: ${esc(cov.enforcement_mode)}</span>
      <span class="chip plain">ACAP ${esc(cov.acap_version_id || "none")}</span>
      <span class="chip plain">${esc(cov.integrations.filter((i) => i.status === "active").length)} integrations</span></div>`;

    const caps = cov.capabilities.filter((c) => c.policy_status === "approved");
    const enforced = caps.filter((c) => c.coverage.startsWith("enforced")).length;
    const observedOnly = cov.capabilities.filter((c) => c.coverage === "observed_only").length;
    const d = cov.decisions || {};
    const kpi = (label, value, accent) => `<div class="kpi-card ${accent}"><span class="kpi-label">${esc(label)}</span><span class="kpi-value kpi-number">${esc(value)}</span></div>`;
    byId("covKpis").innerHTML = [
      kpi("Approved capabilities enforced", `${enforced}/${caps.length}`, enforced === caps.length && caps.length ? "accent-ok" : "accent-warning"),
      kpi("Observed only", observedOnly, observedOnly ? "accent-warning" : "accent-info"),
      kpi("Unknown actions", cov.unknown_actions.length, cov.unknown_actions.length ? "accent-danger" : "accent-ok"),
      kpi("Allowed / blocked", `${d.allowed || 0} / ${d.blocked || 0}`, "accent-info"),
      kpi("Open findings", cov.findings.total, cov.findings.total ? "accent-danger" : "accent-ok"),
    ].join("");

    byId("covLegend").innerHTML = Object.values(COV_CHIP).filter((v, idx, arr) => arr.findIndex((x) => x[1] === v[1]) === idx)
      .map(([cls, text]) => `<span class="chip ${cls}">${esc(text)}</span>`).join("");

    byId("covCapabilities").innerHTML = cov.capabilities.length ? cov.capabilities.map((c) => {
      const [cls, text] = COV_CHIP[c.coverage] || ["none", c.coverage];
      const dec = Object.entries(c.decisions || {}).map(([k, v]) => `<span class="chip ${k === "ALLOW" ? "enforce" : k === "DENY" ? "danger" : "config"}">${esc(k)} ${esc(v)}</span>`).join("") || '<span class="int-muted">-</span>';
      const out = Object.entries(c.outcomes || {}).map(([k, v]) => `<span class="chip plain">${esc(k.replace(/_/g, " "))} ${esc(v)}</span>`).join("") || '<span class="int-muted">-</span>';
      return `<tr><td><b style="color:var(--text)">${esc(c.name)}</b><div class="sub mono">${esc(c.capability_id)}${c.argument_rules ? `, ${esc(c.argument_rules)} argument rule(s)` : ""}</div></td>
        <td><span class="chip ${c.policy_status === "approved" ? "enforce" : c.policy_status === "denied" ? "danger" : "config"}">${esc(c.policy_status.replace(/_/g, " "))}</span></td>
        <td><span class="chip ${cls}" title="${esc(c.coverage_text)}">${esc(text)}</span></td>
        <td class="mono">${(c.routes || []).map((r) => `${esc(r.method)} ${esc(r.path)}`).join("<br>") || '<span class="int-muted">not gated</span>'}</td>
        <td>${(c.observed_via || []).map((s) => `<span class="chip plain">${esc(s.replace(/_/g, " "))}</span>`).join(" ") || '<span class="int-muted">-</span>'}</td>
        <td><div class="counts">${dec}</div></td><td><div class="counts">${out}</div></td>
        <td>${esc(ago(c.last_seen))}</td></tr>`;
    }).join("") : '<tr><td colspan="8" class="int-empty">No ACAP yet. Review discovered capabilities and generate one.</td></tr>';

    byId("covGaps").innerHTML = cov.gaps.length ? cov.gaps.map((g) =>
      `<li><span class="sev ${esc(g.severity)}"></span><div><div class="gap">${esc(g.gap)}</div><div class="fix">${esc(g.fix)}</div></div></li>`).join("")
      : '<li><span class="sev low"></span><div><div class="gap">No coverage gaps detected for connected integrations.</div><div class="fix">Coverage only reflects what is connected.</div></div></li>';

    const unknown = cov.unknown_actions;
    const routes = cov.discovered_routes || [];
    byId("covUnknown").innerHTML = (unknown.length || routes.length) ? `
      ${unknown.length ? `<table class="mini-table"><thead><tr><th>Action observed outside the ACAP</th><th>Evidence</th><th>Last seen</th></tr></thead><tbody>
        ${unknown.map((u) => `<tr><td class="mono">${esc(u.name)}</td><td>${(u.observed_via || []).map((s) => `<span class="chip observe">${esc(s.replace(/_/g, " "))}</span>`).join(" ")}</td><td>${esc(ago(u.last_seen))}</td></tr>`).join("")}</tbody></table>` : ""}
      ${routes.length ? `<table class="mini-table" style="margin-top:12px"><thead><tr><th>Unmapped route</th><th>Seen by</th><th>Count</th></tr></thead><tbody>
        ${routes.slice(0, 10).map((r) => `<tr><td class="mono">${esc(r.method)} ${esc(r.route)}</td><td>${esc(r.source)}</td><td>${esc(r.count)}</td></tr>`).join("")}</tbody></table>` : ""}`
      : '<p class="int-empty">Nothing observed outside the approved boundary.</p>';
    byId("covStatement").textContent = cov.statement;
  }

  const SEV_RANK = { critical: 0, high: 1, medium: 2, low: 3, info: 4 };

  function renderFindingList(findings) {
    const root = byId("covFindings");
    findings.sort((a, b) => (SEV_RANK[a.severity] ?? 5) - (SEV_RANK[b.severity] ?? 5));
    if (!findings.length) {
      root.innerHTML = '<li class="int-empty" style="cursor:default">No findings.</li>';
      return;
    }
    root.innerHTML = findings.map((f) => `<li data-fid="${esc(f.finding_id)}" class="${f.finding_id === intState.selectedFinding ? "selected" : ""}">
      <div class="row" style="display:flex;gap:6px;align-items:center;justify-content:space-between">
        <span class="badge ${esc(f.severity === "info" ? "informational" : f.severity)}">${esc(f.severity)}</span>
        <span class="chip plain">${esc(f.evidence_refs_type === "config_observation" ? "config" : (f.evidence_class || "runtime"))}</span></div>
      <div class="title" style="margin-top:8px">${esc((f.description || f.rule_id).slice(0, 140))}</div>
      <div class="rule">${esc(f.rule_id)}</div></li>`).join("");
    root.querySelectorAll("[data-fid]").forEach((li) => li.addEventListener("click", () => {
      intState.selectedFinding = li.dataset.fid;
      root.querySelectorAll("li").forEach((x) => x.classList.toggle("selected", x === li));
      loadChain(li.dataset.fid);
    }));
  }

  async function loadChain(fid) {
    const root = byId("covChain");
    root.innerHTML = '<p class="int-empty">Tracing evidence…</p>';
    try {
      const c = await api(`/findings/${encodeURIComponent(fid)}/evidence-chain`);
      root.innerHTML = renderChain(c);
    } catch (err) { root.innerHTML = `<p class="form-error">${esc(err.message)}</p>`; }
  }

  function renderChain(c) {
    const f = c.finding;
    const steps = [];
    steps.push(`<li><span class="chain-node ${f.severity === "info" ? "ok" : "bad"}">1</span><h4>Finding</h4>
      <div class="card-lite"><div class="row"><span class="badge ${esc(f.severity === "info" ? "informational" : f.severity)}">${esc(f.severity)}</span><span class="mono">${esc(f.rule_id)}</span></div>
      <p style="margin-top:6px">${esc(f.description)}</p></div></li>`);

    const evidence = c.events.length ? c.events.map((e) => {
      const p = e.provenance || {};
      const dec = e.decision || {};
      return `<div class="card-lite"><div class="row"><span class="chip cls-${esc(e.evidence_class)}">${esc((e.evidence_class || "").replace(/_/g, " "))}</span>
        <span class="chip plain">${esc((p.trust || "").replace(/_/g, " ") || "sdk")}</span><span class="mono">${esc(e.event_type)}</span></div>
        <div class="kv" style="margin-top:6px"><b>${esc((e.tool || {}).name || "-")}</b> at ${esc(new Date(e.timestamp).toLocaleString())}, via ${esc(((e.source || {}).type || p.transport || "").replace(/_/g, " "))}
        ${e.resource && e.resource.http_route ? `, <span class="mono">${esc(e.resource.http_method)} ${esc(e.resource.http_route)}</span>` : ""}</div>
        ${dec.applied ? `<div class="kv">Applied: <b>${esc(dec.applied.replace(/_/g, " "))}</b> in <b>${esc(dec.mode)}</b> mode</div>` : ""}
        <div class="mono int-muted" style="margin-top:4px">${esc(e.event_id)}</div></div>`;
    }).join("") : c.config_observations.map((o) => `<div class="card-lite"><div class="row"><span class="chip cls-config_observation">config observation</span><span class="chip plain">provider api</span></div>
        <div class="kv" style="margin-top:6px"><b>${esc((o.data || {}).service || o.resource_name)}</b>, observed ${esc(new Date(o.observed_at).toLocaleString())}</div>
        <div class="mono int-muted">${esc(o.observation_id)}</div></div>`).join("") || '<div class="card-lite">No evidence rows found.</div>';
    steps.push(`<li><span class="chain-node">2</span><h4>Evidence</h4>${evidence}</li>`);

    if (c.decisions.length) {
      steps.push(`<li><span class="chain-node">3</span><h4>Policy decision</h4>${c.decisions.map((d) => `<div class="card-lite">
        <div class="row"><span class="chip ${d.verdict === "ALLOW" ? "enforce" : "danger"}">${esc(d.verdict)}</span><span class="mono">${esc(d.reason_code)}</span></div>
        <p style="margin-top:6px">${esc(d.reason)}</p><div class="mono int-muted">${esc(d.decision_id)}, decided by ${esc(d.decided_by)}</div></div>`).join("")}
        ${c.actions.map((a) => a.record ? `<div class="card-lite"><div class="kv">Outcome: <b>${esc((a.record.execution_status || "").replace(/_/g, " "))}</b>, executed: <b>${esc(a.record.executed)}</b>
          ${a.record.confirmed_by ? `, confirmed by <b>${esc(a.record.confirmed_by.replace(/_/g, " "))}</b>` : ""}</div></div>` : "").join("")}</li>`);
    }
    const pol = c.policy || {};
    steps.push(`<li><span class="chain-node">${c.decisions.length ? 4 : 3}</span><h4>Policy &amp; control</h4><div class="card-lite">
      <div class="kv">ACAP version: <b>${esc(pol.acap_version_id || "n/a")}</b>${pol.kill_switch_id ? `, kill switch <b>${esc(pol.kill_switch_id)}</b>` : ""}</div>
      <div class="kv">Control: <b>${esc(c.control.control_id || "unmapped")}</b> ${esc(c.control.title || "")}</div></div></li>`);
    const reqs = c.framework_requirements || [];
    steps.push(`<li><span class="chain-node ${reqs.some((r) => r.status === "fail") ? "bad" : reqs.length ? "warn" : ""}">${c.decisions.length ? 5 : 4}</span><h4>Framework requirements</h4>
      ${reqs.length ? reqs.map((r) => `<div class="card-lite"><div class="row"><span class="badge ${r.status === "pass" ? "allowed" : r.status === "fail" ? "danger" : r.status === "partial" ? "warning" : "not-applicable"}">${esc(r.status)}</span>
        <b style="color:var(--text)">${esc(r.framework_name || r.framework_id)} ${esc(r.requirement_id)}</b>${r.mapping_review_status === "pending_review" ? '<span class="chip config">mapping pending review</span>' : ""}</div>
        <div class="kv" style="margin-top:4px">${esc(r.requirement_title || "")} <span class="int-muted">(framework ${esc(r.framework_version || "")}, mapping ${esc(r.mapping_version || "")})</span></div>
        ${r.reasoning ? `<p style="margin-top:6px">${esc(r.reasoning)}</p>` : ""}
        ${r.source_ref ? `<div class="int-muted mono" style="margin-top:4px">${esc(r.source_ref)}</div>` : ""}</div>`).join("")
        : '<div class="card-lite">No reviewed framework mapping for this control. Shown as unmapped, not as compliant.</div>'}</li>`);
    const cert = c.certainty || {};
    return `<ol class="chain">${steps.join("")}</ol><div class="certainty"><b>How certain is this?</b> ${esc(cert.note)}${(cert.trust || []).length ? ` Trust: ${esc(cert.trust.join(", "))}.` : ""}</div>`;
  }

  // ── wiring ─────────────────────────────────────────────────────────────
  function onTab(tab) {
    if (tab === "integrations") loadIntegrations();
    if (tab === "coverage") loadCoverage();
  }

  document.querySelectorAll('.nav-item[data-tab="integrations"], .nav-item[data-tab="coverage"]').forEach((btn) =>
    btn.addEventListener("click", () => onTab(btn.dataset.tab)));
  const selector = byId("systemSelector");
  if (selector) selector.addEventListener("change", () => {
    intState.selectedId = null;
    intState.selectedFinding = null;
    const card = byId("intDetailCard");
    if (card) card.classList.add("hidden");
    setTimeout(() => onTab(state.activeTab), 50);
  });
  const refresh = byId("refreshBtn");
  if (refresh) refresh.addEventListener("click", () => onTab(state.activeTab));
  byId("intConnectBtn").addEventListener("click", () => {
    const go = () => openWizard("gateway");
    if (intState.catalog) go(); else api("/integrations/catalog").then((c) => { intState.catalog = c; go(); });
  });
  byId("intModalClose").addEventListener("click", closeModal);
  byId("intModal").addEventListener("click", (e) => { if (e.target === byId("intModal")) closeModal(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !byId("intModal").classList.contains("hidden")) closeModal(); });
  byId("covReassessBtn").addEventListener("click", async () => {
    const btn = byId("covReassessBtn");
    btn.disabled = true; btn.textContent = "Assessing…";
    try { await api(`/systems/${encodeURIComponent(systemId())}/reassess`, { method: "POST" }); await loadCoverage(); }
    catch (err) { showError("covBanner", err); }
    finally { btn.disabled = false; btn.textContent = "Re-assess now"; }
  });

  // ── Posture chip (top bar) ───────────────────────────────────────────
  const MODE_TEXT = { enforce: "Enforcing", shadow: "Shadow mode", observe: "Observing" };
  async function refreshPosture() {
    const chip = byId("postureChip");
    const sys = systemId();
    if (!chip) return;
    if (!sys) { chip.dataset.mode = ""; byId("postureMode").textContent = "No system"; return; }
    try {
      const m = await api(`/systems/${encodeURIComponent(sys)}/enforcement-mode`);
      chip.dataset.mode = m.mode || "";
      byId("postureMode").textContent = MODE_TEXT[m.mode] || m.mode || "Unknown";
      byId("postureSystem").textContent = sys;
      chip.title = `${sys}: effective mode ${m.mode} (${String(m.source || "").replace(/_/g, " ")}). Open Governed Actions to change it.`;
    } catch (_) {
      chip.dataset.mode = "";
      byId("postureMode").textContent = "Mode unavailable";
    }
  }
  const chip = byId("postureChip");
  if (chip) chip.addEventListener("click", () => { switchTab("actions"); document.querySelector('.nav-item[data-tab="actions"]')?.click(); });
  if (selector) selector.addEventListener("change", () => setTimeout(refreshPosture, 80));
  if (refresh) refresh.addEventListener("click", refreshPosture);
  const modeControl = byId("enforcementModeControl");
  if (modeControl) modeControl.addEventListener("click", () => setTimeout(refreshPosture, 400));
  setTimeout(refreshPosture, 600);
  setInterval(refreshPosture, 30000);

  // Keep the nav count current without visiting the tab.
  api("/integrations").then((d) => { const c = byId("navIntegrationsCount"); if (c) c.textContent = String(d.count); }).catch(() => {});
  window.agent7Integrations = { loadIntegrations, loadCoverage };
})();
