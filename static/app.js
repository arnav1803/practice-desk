/* Practice Desk UI - plain JS, no build step. All document-derived text is HTML-escaped before rendering. */
"use strict";

const S = { me: null, firmId: null, clients: [], role: null, clientId: null, tab: "docs", docs: [], poll: null, inspect: null, fixtures: null, demo: null };
const $ = (sel, el = document) => el.querySelector(sel);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtNum = (v) => (v === null || v === undefined ? '<span class="muted">-</span>' : Number(v).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }));

async function api(path, opts = {}) {
  const init = { credentials: "same-origin", headers: {}, ...opts };
  if (opts.json !== undefined) { init.body = JSON.stringify(opts.json); init.headers["Content-Type"] = "application/json"; }
  const res = await fetch(path, init);
  const text = await res.text();
  let data; try { data = text ? JSON.parse(text) : {}; } catch { data = { raw: text }; }
  if (!res.ok) { const e = new Error((data && data.detail && (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail))) || res.statusText); e.status = res.status; e.data = data; throw e; }
  return data;
}

// ------------------------------------------------------------------ boot / auth
async function boot() {
  const hash = location.hash || "";
  if (hash.startsWith("#/invite/")) return renderInvite(hash.slice(9));
  try { S.me = await api("/api/me"); } catch { return renderAuth(); }
  S.firmId = S.me.active_firm_id;
  if (!S.firmId) { $("#app").innerHTML = `<main><div class="card">You are not a member of any firm.</div></main>`; return; }
  await loadClients();
  renderShell();
}

async function renderAuth(msg = "") {
  try { S.demo = await api("/api/demo/info"); } catch { S.demo = null; }
  const demo = S.demo && S.demo.accounts && S.demo.accounts.length
    ? `<div class="card" style="grid-column: 1 / -1"><h3>Demo accounts</h3><p class="small muted">Synthetic data only. Password for all: <span class="mono">${esc(S.demo.password)}</span></p>
       <table><tr><th>Email</th><th>Firm</th><th>Role</th><th>Can open</th></tr>${S.demo.accounts.map((a) => `<tr><td><a href="#" data-email="${esc(a.email)}" class="fill">${esc(a.email)}</a></td><td>${esc(a.firm)}</td><td>${esc(a.role)}</td><td>${esc(a.access)}</td></tr>`).join("")}</table></div>` : "";
  $("#app").innerHTML = `
  <div class="auth">
    <div class="card"><h3>Sign in</h3>
      <form id="login"><input type="email" name="email" placeholder="Email" required><input type="password" name="password" placeholder="Password" required>
      <button class="btn">Sign in</button><div class="err" id="login-err">${esc(msg)}</div></form></div>
    <div class="card"><h3>Start a practice</h3><p class="small muted">Creates a new, empty firm owned by you. Joining an existing firm requires an invite from its owner or admin.</p>
      <form id="signup"><input type="text" name="name" placeholder="Your name" required><input type="email" name="email" placeholder="Email" required>
      <input type="password" name="password" placeholder="Password (min 8 chars)" required minlength="8"><input type="text" name="firm_name" placeholder="Practice / firm name" required>
      <button class="btn">Create practice</button><div class="err" id="signup-err"></div></form></div>
    ${demo}
  </div>`;
  $("#login").onsubmit = async (e) => {
    e.preventDefault(); const f = new FormData(e.target);
    try { await api("/api/auth/login", { method: "POST", json: { email: f.get("email"), password: f.get("password") } }); location.hash = ""; boot(); }
    catch (err) { $("#login-err").textContent = err.message; }
  };
  $("#signup").onsubmit = async (e) => {
    e.preventDefault(); const f = new FormData(e.target);
    try { await api("/api/auth/signup", { method: "POST", json: Object.fromEntries(f) }); boot(); }
    catch (err) { $("#signup-err").textContent = err.message; }
  };
  document.querySelectorAll(".fill").forEach((a) => a.onclick = (e) => { e.preventDefault(); $("#login [name=email]").value = a.dataset.email; $("#login [name=password]").value = S.demo.password; });
}

async function renderInvite(token) {
  let info; try { info = await api(`/api/invites/${encodeURIComponent(token)}`); } catch (e) { $("#app").innerHTML = `<main><div class="card err">${esc(e.message)}</div></main>`; return; }
  $("#app").innerHTML = `<div class="auth"><div class="card" style="grid-column:1/-1"><h3>Join ${esc(info.firm_name)} as ${esc(info.role)}</h3>
    <p class="small muted">Invite for <b>${esc(info.email)}</b>${info.accepted ? " (already used)" : ""}.</p>
    <form id="inv"><input type="text" name="name" placeholder="Your name" required><input type="email" name="email" value="${esc(info.email)}" readonly>
    <input type="password" name="password" placeholder="Password (min 8 chars)" minlength="8" required><button class="btn">Create account and join</button><div class="err" id="inv-err"></div></form></div></div>`;
  $("#inv").onsubmit = async (e) => {
    e.preventDefault(); const f = new FormData(e.target);
    try { await api("/api/auth/signup", { method: "POST", json: { name: f.get("name"), email: f.get("email"), password: f.get("password"), invite_token: token } }); location.hash = ""; boot(); }
    catch (err) { $("#inv-err").textContent = err.message; }
  };
}

async function loadClients() {
  const r = await api(`/api/firms/${S.firmId}/clients`);
  S.clients = r.clients; S.role = r.role;
  const saved = sessionStorage.getItem("pd_client_" + S.firmId);
  S.clientId = S.clients.find((c) => c.id === saved) ? saved : (S.clients[0] && S.clients[0].id) || null;
}

// ------------------------------------------------------------------ shell
function renderShell() {
  const firm = S.me.firms.find((f) => f.id === S.firmId);
  const client = S.clients.find((c) => c.id === S.clientId);
  const manager = ["owner", "admin"].includes(S.role);
  $("#app").innerHTML = `
  <div class="topbar">
    <div class="brand">Practice Desk</div>
    <div class="ctx">
      <label>Firm</label><select id="firm-sel">${S.me.firms.map((f) => `<option value="${esc(f.id)}" ${f.id === S.firmId ? "selected" : ""}>${esc(f.name)}</option>`).join("")}</select>
      <label>Client</label><select id="client-sel">${S.clients.length ? S.clients.map((c) => `<option value="${esc(c.id)}" ${c.id === S.clientId ? "selected" : ""}>${esc(c.name)}</option>`).join("") : "<option>(no assigned clients)</option>"}</select>
    </div>
    <div class="user"><span>${esc(S.me.email)} &middot; ${esc(S.role)}</span><button class="btn ghost small" id="logout" style="color:#fff;border-color:#fff">Sign out</button></div>
  </div>
  <div class="banner">
    <span>Active firm: <b style="color:var(--firm)">${esc(firm ? firm.name : "?")}</b></span>
    <span>Active client workspace: <b>${esc(client ? client.name : "none")}</b></span>
    <span class="muted small">Everything below is limited to this client workspace and enforced on the server.</span>
  </div>
  <div class="tabs">
    ${tabBtn("docs", "Documents")}${tabBtn("ask", "Ask")}${manager ? tabBtn("admin", "Firm admin") : ""}${tabBtn("ops", "Ops")}
  </div>
  <main id="main"></main>`;
  $("#firm-sel").onchange = async (e) => { await api("/api/me/active-firm", { method: "POST", json: { firm_id: e.target.value } }); S.firmId = e.target.value; await loadClients(); renderShell(); };
  $("#client-sel").onchange = (e) => { S.clientId = e.target.value; sessionStorage.setItem("pd_client_" + S.firmId, S.clientId); S.inspect = null; renderShell(); };
  $("#logout").onclick = async () => { await api("/api/auth/logout", { method: "POST" }).catch(() => {}); location.reload(); };
  document.querySelectorAll(".tab").forEach((b) => (b.onclick = () => { S.tab = b.dataset.tab; renderShell(); }));
  renderTab();
}
const tabBtn = (id, label) => `<button class="tab ${S.tab === id ? "active" : ""}" data-tab="${id}">${label}</button>`;

function renderTab() {
  clearInterval(S.poll); S.poll = null;
  if (!S.clientId && S.tab !== "admin" && S.tab !== "ops") { $("#main").innerHTML = `<div class="card">No client workspace is assigned to you in this firm.</div>`; return; }
  const tab = S.tab, client = S.clientId;
  $("#main").innerHTML = `<div class="card muted">Loading...</div>`;
  Promise.resolve()
    .then(() => ({ docs: renderDocs, ask: renderAsk, admin: renderAdmin, ops: renderOps })[tab]())
    .catch((err) => {
      if (S.tab !== tab || S.clientId !== client) return; // user already moved on
      $("#main").innerHTML = `<div class="card"><div class="err">Could not load this tab: ${esc(err.message || String(err))}</div>
        <button class="btn ghost small" id="retry-tab" style="margin-top:8px">Try again</button></div>`;
      $("#retry-tab").onclick = renderTab;
    });
}

// ------------------------------------------------------------------ documents
async function renderDocs() {
  const reviewer = `
    <details><summary>Reviewer tools: bundled demo files and fault injection</summary>
      <div class="row" style="margin-top:8px">
        <select id="fixture" class="grow"><option value="">Choose a bundled demo file...</option></select>
        <button class="btn ghost" id="fixture-up">Upload selected demo file</button>
        <a id="fixture-dl" class="small" href="#">download it</a>
      </div>
      <div class="row small" style="margin-top:8px">
        <label>Simulate transient failure in <select id="fault-stage"><option value="">(none)</option><option value="extract">extraction</option><option value="index">indexing</option></select></label>
        <label>for <input id="fault-times" type="number" value="1" min="1" max="10" style="width:56px"> attempt(s)</label>
        <label>slow extraction by <input id="slow" type="number" value="0" min="0" max="60" style="width:56px"> s</label>
        <span class="muted">Retries: up to 3 attempts per stage with backoff; more failures than that ends in Failed + manual retry.</span>
      </div>
    </details>`;
  $("#main").innerHTML = `
    <div class="card"><h3>Upload</h3>
      <div class="drop" id="drop">Drop PDF / PNG / JPEG files here or <input type="file" id="file" multiple accept=".pdf,.png,.jpg,.jpeg,application/pdf,image/png,image/jpeg"></div>
      <div class="small muted" id="limits" style="margin-top:6px"></div>
      <div id="upload-result" class="small" style="margin-top:8px"></div>
      ${reviewer}
    </div>
    <div class="card"><div class="row"><h3 class="grow">Documents</h3><a class="btn ghost small" href="/api/clients/${S.clientId}/export.json">Export workspace JSON</a></div><div id="doc-table">Loading...</div></div>
    <div id="inspector"></div>`;
  const drop = $("#drop");
  drop.ondragover = (e) => { e.preventDefault(); drop.classList.add("over"); };
  drop.ondragleave = () => drop.classList.remove("over");
  drop.ondrop = (e) => { e.preventDefault(); drop.classList.remove("over"); uploadFiles(e.dataTransfer.files); };
  $("#file").onchange = (e) => uploadFiles(e.target.files);
  loadFixtures();
  await refreshDocs();
  S.poll = setInterval(refreshDocs, 2000);
  if (S.inspect) inspectDoc(S.inspect);
}

function faultParams() {
  return { stage: $("#fault-stage").value, times: $("#fault-times").value, slow: $("#slow").value };
}

async function uploadFiles(files) {
  if (!files || !files.length) return;
  const fd = new FormData();
  [...files].forEach((f) => fd.append("files", f));
  const fp = faultParams();
  if (fp.stage) { fd.append("fault_stage", fp.stage); fd.append("fault_times", fp.times); }
  if (Number(fp.slow) > 0) fd.append("slow_seconds", fp.slow);
  $("#upload-result").textContent = "Uploading...";
  try {
    const r = await fetch(`/api/clients/${S.clientId}/documents`, { method: "POST", body: fd, credentials: "same-origin" });
    const data = await r.json();
    showUploadResult(data.results || [{ accepted: false, error: data.detail }]);
  } catch (e) { $("#upload-result").textContent = e.message; }
  refreshDocs();
}

function showUploadResult(results) {
  $("#upload-result").innerHTML = results.map((r) => r.accepted
    ? `<div>${r.duplicate ? '<span class="chip warn">duplicate</span>' : '<span class="chip ok">accepted</span>'} ${esc(r.filename)} &rarr; <span class="mono">${esc(r.document_id)}</span> ${esc(r.message || r.note || "")}</div>`
    : `<div><span class="chip bad">rejected</span> ${esc(r.filename || "")}: ${esc(r.error)}</div>`).join("");
}

async function loadFixtures() {
  try {
    if (!S.fixtures) S.fixtures = (await api("/api/demo/fixtures")).fixtures;
    $("#fixture").innerHTML += S.fixtures.map((f) => `<option value="${esc(f.path)}">${esc(f.path)}</option>`).join("");
    $("#fixture").onchange = () => { $("#fixture-dl").href = "/api/demo/fixtures/file?path=" + encodeURIComponent($("#fixture").value); };
    $("#fixture-up").onclick = async () => {
      const path = $("#fixture").value; if (!path) return;
      const fp = faultParams();
      const r = await api(`/api/clients/${S.clientId}/demo-upload`, { method: "POST", json: { path, fault_stage: fp.stage || null, fault_times: Number(fp.times), slow_seconds: Number(fp.slow) } }).catch((e) => ({ results: [{ accepted: false, filename: path, error: e.message }] }));
      showUploadResult(r.results); refreshDocs();
    };
  } catch { /* fixtures optional */ }
}

async function refreshDocs() {
  if (S.tab !== "docs" || !$("#doc-table")) return;
  let r; try { r = await api(`/api/clients/${S.clientId}/documents`); } catch (e) { $("#doc-table").innerHTML = `<div class="err">${esc(e.message)}</div>`; return; }
  S.docs = r.documents;
  $("#limits").textContent = `Limits: ${r.limits.max_documents} documents per workspace (${r.documents.length} used), ${r.limits.max_upload_mb} MB per file, ${r.limits.max_pdf_pages} pages per PDF. Type is detected from file contents. Index version ${r.index_version}.`;
  if (!r.documents.length) { $("#doc-table").innerHTML = `<p class="muted">No documents yet.</p>`; return; }
  $("#doc-table").innerHTML = `<table><tr><th>File</th><th>Type</th><th>Status</th><th class="num">Pages</th><th class="num">Warnings</th><th></th></tr>
    ${r.documents.map((d) => `<tr>
      <td>${esc(d.filename)}<div class="small muted mono">${esc(d.id)} &middot; sha256 ${esc(d.sha256.slice(0, 12))}</div></td>
      <td>${esc(d.doc_type || "")}</td>
      <td><span class="badge ${esc(d.status)}">${esc(d.status)}</span> ${d.stage ? `<span class="small muted">${esc(d.stage)}</span>` : ""}
        ${d.status === "Failed" ? `<div class="small" style="color:var(--bad)">Failed in <b>${esc(d.failed_stage)}</b>: ${esc(d.error)}</div>` : d.error ? `<div class="small muted">${esc(d.error)}</div>` : ""}</td>
      <td class="num">${esc(d.page_count ?? "")}</td><td class="num">${d.warnings ? `<span class="chip warn">${d.warnings}</span>` : ""}</td>
      <td style="white-space:nowrap">${d.status === "Ready" ? `<button class="btn small ghost" data-inspect="${esc(d.id)}">Inspect</button>` : ""}
        ${d.status === "Failed" ? `<button class="btn small" data-retry="${esc(d.id)}">Retry</button>` : ""}
        ${S.role !== "client" ? `<button class="btn small danger" data-del="${esc(d.id)}">Delete</button>` : ""}</td></tr>`).join("")}</table>`;
  document.querySelectorAll("[data-inspect]").forEach((b) => (b.onclick = () => inspectDoc(b.dataset.inspect)));
  document.querySelectorAll("[data-retry]").forEach((b) => (b.onclick = async () => { await api(`/api/clients/${S.clientId}/documents/${b.dataset.retry}/retry`, { method: "POST" }).catch((e) => alertBox(e.message)); refreshDocs(); }));
  document.querySelectorAll("[data-del]").forEach((b) => (b.onclick = async () => { if (!confirm("Delete this document and its search records?")) return; await api(`/api/clients/${S.clientId}/documents/${b.dataset.del}`, { method: "DELETE" }); refreshDocs(); }));
}
function alertBox(msg) { $("#upload-result").innerHTML = `<div class="err">${esc(msg)}</div>`; }

// ------------------------------------------------------------------ inspector
async function inspectDoc(id) {
  S.inspect = id;
  const el = $("#inspector"); if (!el) return;
  el.innerHTML = `<div class="card">Loading extraction...</div>`;
  let x; try { x = await api(`/api/clients/${S.clientId}/documents/${id}/extraction`); } catch (e) { el.innerHTML = `<div class="card err">${esc(e.message)}</div>`; return; }
  const st = x.structured, inv = st.invoice;
  const src = (s) => s ? `<button class="cite" data-doc="${esc(id)}" data-page="${s.page}" data-bbox="${esc((s.bbox || []).join(","))}" data-anchor="${esc(s.anchor || "")}">p${s.page}</button>` : "";
  const field = (label, f) => `<div>${label}</div><div>${f ? `${esc(f.value)} ${src(f.source)}` : '<span class="muted">not found</span>'}</div>`;
  let invHtml = "";
  if (inv) {
    invHtml = `<div class="card"><h3>Invoice fields</h3><div class="kv">
      ${field("Vendor (seller)", inv.vendor)}${field("Bill-to", inv.bill_to)}${field("Invoice / document no.", inv.invoice_number)}${inv.references_invoice ? field("References invoice", inv.references_invoice) : ""}
      ${field("Date", inv.date)}${field("Currency", inv.currency)}
      <div>Rows sum</div><div>${fmtNum(inv.rows_sum)} <span class="muted small">(${inv.line_items.length} line items)</span></div>
      <div>Subtotal (as printed)</div><div>${inv.subtotal ? `${fmtNum(inv.subtotal.value)} ${src(inv.subtotal.source)}` : '<span class="muted">not printed</span>'}</div>
      ${inv.taxes.map((t) => `<div>${esc(t.label)}</div><div>${fmtNum(t.value)} ${src(t.source)}</div>`).join("")}
      ${inv.charges.map((t) => `<div>${esc(t.label)}</div><div>${fmtNum(t.value)} ${src(t.source)}</div>`).join("")}
      <div><b>Total (as printed)</b></div><div><b>${inv.total ? fmtNum(inv.total.value) : '<span class="muted">not found</span>'}</b> ${inv.total ? src(inv.total.source) : ""}</div>
      </div>
      <h3 style="margin-top:14px">Reconciliation (reported, never corrected)</h3>
      ${inv.reconciliation.map((c) => `<div><span class="chip ${c.ok ? "ok" : "bad"}">${c.ok ? "OK" : "MISMATCH"}</span> ${esc(c.check)}: computed ${fmtNum(c.rows_sum ?? c.expected)} vs printed ${fmtNum(c.displayed)} ${src(c.source)}</div>`).join("") || '<span class="muted">No totals to check.</span>'}
      <h3 style="margin-top:14px">Line items</h3>
      <div style="max-height:360px;overflow:auto"><table><tr><th>#</th><th>SKU</th><th>Description</th><th class="num">Qty</th><th>UOM</th><th class="num">Unit price</th><th class="num">Amount</th><th>Source</th></tr>
      ${inv.line_items.map((i) => `<tr><td>${i.index}</td><td>${esc(i.sku ?? "")}${i.flags.includes("format_outlier") ? ' <span class="chip warn">verify</span>' : ""}</td><td>${esc(i.description ?? "")}${i.flags.includes("ambiguous") ? ' <span class="chip bad">ambiguous</span>' : ""}</td>
        <td class="num">${i.quantity ?? '<span class="muted">-</span>'}</td><td>${esc(i.uom ?? "")}</td><td class="num">${fmtNum(i.unit_price)}</td><td class="num">${fmtNum(i.amount)}</td><td>${src(i.source)}</td></tr>`).join("")}
      </table></div></div>`;
  }
  const parties = (st.parties || []).length ? `<div class="card"><h3>Parties (roles kept separate)</h3><table><tr><th>Role</th><th>Name</th><th>GSTIN</th><th>Source</th></tr>
    ${st.parties.map((p) => `<tr><td>${esc(p.role)}</td><td>${esc(p.name ?? "")}</td><td>${p.gstin ? esc(p.gstin) : p.gstin_raw ? `<span class="muted">"${esc(p.gstin_raw)}" (not a valid GSTIN format)</span>` : '<span class="muted">-</span>'}</td><td>${src(p.sources.name || p.sources.gstin)}</td></tr>`).join("")}</table></div>` : "";
  const regs = (st.registrations || []).length ? `<div class="card"><h3>GST registration</h3>${st.registrations.map((r) => `<div class="kv"><div>Legal name</div><div>${esc(r.legal_name)} ${src(r.sources.legal_name)}</div><div>Trade name</div><div>${esc(r.trade_name ?? "-")}</div><div>GSTIN</div><div>${esc(r.gstin ?? "-")} ${src(r.sources.gstin)}</div></div>`).join("")}</div>` : "";
  const warns = `<div class="card"><h3>Warnings and review flags (${st.warnings.length})</h3>${st.warnings.length ? st.warnings.map((w) => `<div><span class="chip warn">${esc(w.code)}</span> ${esc(w.message)} ${src(w.source)}</div>`).join("") : '<span class="muted">None</span>'}</div>`;
  el.innerHTML = `<div class="card"><div class="row"><h3 class="grow">${esc(x.document.filename)} <span class="muted small">${esc(st.doc_type)} &middot; ${x.pages.length} page(s) &middot; ${esc(x.extraction_version)} &middot; ${st.pipeline.seconds}s, OCR pages: ${st.pipeline.ocr_pages}</span></h3>
      <a class="btn ghost small" href="/api/clients/${S.clientId}/documents/${id}/export.json">JSON export</a>
      <a class="btn ghost small" target="_blank" href="/api/clients/${S.clientId}/documents/${id}/original">Original file</a>
      <button class="btn ghost small" id="close-insp">Close</button></div></div>
    ${warns}${invHtml}${parties}${regs}
    <div class="card"><h3>Pages: transcription in reading order, with layout boxes</h3>
      <div class="row"><label>Page <select id="pg">${x.pages.map((p) => `<option value="${p.page}">${p.page} (${esc(p.method)}${p.rotation ? `, rotated ${p.rotation}` : ""})</option>`).join("")}</select></label></div>
      <div class="split" style="margin-top:10px"><div id="pg-img"></div><pre class="transcript" id="pg-text"></pre></div></div>`;
  $("#close-insp").onclick = () => { S.inspect = null; el.innerHTML = ""; };
  bindCites(el);
  const showPage = (n) => {
    const p = x.pages.find((q) => q.page === Number(n));
    $("#pg-text").textContent = p.transcription || "(no text)";
    const boxes = [];
    p.blocks.forEach((b) => {
      if (b.type === "table") b.rows.forEach((r) => boxes.push({ bbox: r.bbox, label: r.cells.map((c) => c ?? "").join(" | ") }));
      else (b.lines || []).forEach((l) => boxes.push({ bbox: l.bbox, label: l.text }));
    });
    p.flags.forEach((f) => boxes.push({ bbox: f.bbox, label: `${f.kind}: ${f.message}`, flag: true }));
    $("#pg-img").innerHTML = `<div class="page-wrap"><img src="/api/clients/${S.clientId}/documents/${id}/pages/${p.page}/image" alt="page ${p.page}">
      ${boxes.map((b) => `<div class="box ${b.flag ? "flag" : ""}" title="${esc(b.label)}" style="left:${b.bbox[0] * 100}%;top:${b.bbox[1] * 100}%;width:${(b.bbox[2] - b.bbox[0]) * 100}%;height:${(b.bbox[3] - b.bbox[1]) * 100}%"></div>`).join("")}</div>
      <div class="small muted">Hover a box to see its extracted text; red boxes are review flags.</div>`;
  };
  $("#pg").onchange = (e) => showPage(e.target.value);
  showPage(x.pages[0].page);
}

function bindCites(root) {
  root.querySelectorAll(".cite[data-doc]").forEach((b) => (b.onclick = () => openEvidence({ document_id: b.dataset.doc, page: Number(b.dataset.page), bbox: b.dataset.bbox ? b.dataset.bbox.split(",").map(Number) : null, anchor: b.dataset.anchor })));
}

function openEvidence(c) {
  const doc = S.docs.find((d) => d.id === c.document_id);
  const hl = c.bbox && c.bbox.length === 4 ? `?hl=${c.bbox.join(",")}` : "";
  $("#viewer-title").innerHTML = `<b>${esc(c.filename || (doc && doc.filename) || c.document_id)}</b> &middot; page ${esc(c.page)}`;
  $("#viewer-img").src = `/api/clients/${S.clientId}/documents/${c.document_id}/pages/${c.page}/image${hl}`;
  $("#viewer-side").innerHTML = `
    ${c.anchor ? `<h4>Cited text</h4><blockquote class="answer">${esc(c.anchor)}</blockquote>` : ""}
    ${c.section ? `<h4>Section</h4><div class="small">${esc(c.section)}</div>` : ""}
    ${c.context ? `<h4>Surrounding context</h4><div class="small" style="white-space:pre-wrap">${esc(c.context)}</div>` : ""}
    ${c.bbox ? `<h4>Highlighted crop</h4><img style="max-width:100%;border:1px solid var(--line)" src="/api/clients/${S.clientId}/documents/${c.document_id}/pages/${c.page}/crop?bbox=${c.bbox.join(",")}">` : ""}
    <p class="small muted">Document <span class="mono">${esc(c.document_id)}</span>, page ${esc(c.page)} (1-based)${c.bbox ? `, bbox ${esc(c.bbox.join(", "))}` : ""}.</p>
    <a class="btn ghost small" target="_blank" href="/api/clients/${S.clientId}/documents/${c.document_id}/original">Open original file</a>`;
  $("#viewer").classList.remove("hidden");
}
$("#viewer-close").onclick = () => $("#viewer").classList.add("hidden");
$("#viewer").onclick = (e) => { if (e.target.id === "viewer") $("#viewer").classList.add("hidden"); };

// ------------------------------------------------------------------ ask
async function renderAsk() {
  const docs = (await api(`/api/clients/${S.clientId}/documents`)).documents;
  S.docs = docs;
  const ready = docs.filter((d) => d.status === "Ready");
  const pending = docs.filter((d) => d.status === "Queued" || d.status === "Processing");
  const client = S.clients.find((c) => c.id === S.clientId);
  $("#main").innerHTML = `
    <div class="card">
      <div class="row"><h3 class="grow">Ask about ${esc(client ? client.name : "")}</h3>
        <label class="small">Scope <select id="scope"><option value="">All ${ready.length} Ready documents</option>${ready.map((d) => `<option value="${esc(d.id)}">${esc(d.filename)}</option>`).join("")}</select></label>
        <button class="btn ghost small" id="clear-chat">Clear history</button></div>
      ${pending.length ? `<div class="small" style="color:var(--warn)">${pending.length} document(s) still processing are not searched yet: ${pending.map((d) => esc(d.filename)).join(", ")}</div>` : ""}
      <form id="ask-form" class="row" style="margin-top:10px"><input type="text" id="q" class="grow" placeholder="e.g. Who supplied our steel and what GSTIN belongs to the manufacturer?" autocomplete="off"><button class="btn">Ask</button></form>
      <div class="small muted" style="margin-top:6px">Answers quote the documents with page citations. If the evidence is not there, the answer says so.</div>
    </div>
    <div class="chat" id="chat"></div>`;
  $("#ask-form").onsubmit = async (e) => {
    e.preventDefault();
    const q = $("#q").value.trim(); if (!q) return;
    $("#q").value = "";
    addMsg("user", { text: q });
    const pendingEl = addMsg("assistant", null);
    try {
      const r = await api(`/api/clients/${S.clientId}/chat`, { method: "POST", json: { question: q, document_id: $("#scope").value || null } });
      pendingEl.replaceWith(msgEl("assistant", r));
    } catch (err) { pendingEl.innerHTML = `<div class="err">${esc(err.message)}</div>`; }
  };
  $("#clear-chat").onclick = async () => { await api(`/api/clients/${S.clientId}/chat`, { method: "DELETE" }); $("#chat").innerHTML = ""; };
  const hist = await api(`/api/clients/${S.clientId}/chat`);
  hist.messages.forEach((m) => addMsg(m.role, m.content));
}

function addMsg(role, content) { const el = msgEl(role, content); $("#chat").appendChild(el); el.scrollIntoView({ block: "end" }); return el; }

function msgEl(role, c) {
  const el = document.createElement("div");
  el.className = "msg " + role;
  if (role === "user") { el.textContent = c.text; return el; }
  if (!c) { el.innerHTML = '<span class="muted">Searching...</span>'; return el; }
  const cites = c.citations || [];
  el.innerHTML = `<div class="answer ${c.status === "not_found" ? "notfound" : ""}">${renderAnswer(c.answer || "")}</div>
    ${cites.length ? `<div class="citations">${cites.map((ci) => `<div><button class="cite" data-n="${ci.n}">[${ci.n}]</button> ${esc(ci.filename)} &middot; page ${esc(ci.page)} <span class="muted">${esc(ci.role || "")}</span> &middot; <span class="muted">${esc((ci.anchor || "").slice(0, 110))}</span></div>`).join("")}</div>` : ""}
    ${c.closest_insufficient && c.closest_insufficient.length ? `<details class="small"><summary>Closest passages (not sufficient to answer)</summary>${c.closest_insufficient.map((h) => `<div>${esc(h.filename)} p${h.page}: ${esc(h.text)}</div>`).join("")}</details>` : ""}
    <div class="meta"><span class="chip">${esc(c.mode || "")}</span>${c.cache ? `<span class="chip ${c.cache.status === "hit" ? "ok" : ""}">cache ${esc(c.cache.status)} &middot; key ${esc(c.cache.key)} &middot; index v${esc(c.cache.index_version)}</span>` : ""}
      ${c.elapsed_ms !== undefined ? `<span>${esc(c.elapsed_ms)} ms</span>` : ""}${c.scope ? `<span>scope: ${esc(c.scope.client_name)}${c.scope.document_id ? " / one document" : " / all Ready documents"}</span>` : ""}
      ${c.pending_documents && c.pending_documents.length ? `<span style="color:var(--warn)">${c.pending_documents.length} document(s) still processing were not searched</span>` : ""}</div>`;
  el.querySelectorAll(".cite[data-n]").forEach((b) => (b.onclick = () => { const ci = cites.find((x) => x.n === Number(b.dataset.n)); if (ci) openEvidence(ci); }));
  return el;
}

function renderAnswer(text) {
  // Escape first, then apply a tiny markdown subset (bold, quotes, bullets) and clickable [n] citations.
  const lines = esc(text).split("\n");
  let html = "", inList = false;
  for (const raw of lines) {
    let line = raw.replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/\[(\d+)\]/g, '<button class="cite" data-n="$1">[$1]</button>');
    const m = line.match(/^(\s*)- (.*)$/);
    if (m) { if (!inList) { html += "<ul>"; inList = true; } html += `<li style="margin-left:${m[1].length * 8}px">${m[2]}</li>`; continue; }
    if (inList) { html += "</ul>"; inList = false; }
    if (line.startsWith("&gt; ")) html += `<blockquote>${line.slice(5)}</blockquote>`;
    else if (line.trim()) html += `<p>${line}</p>`;
  }
  if (inList) html += "</ul>";
  return html;
}

// ------------------------------------------------------------------ admin
async function renderAdmin() {
  const [cl, mem] = await Promise.all([api(`/api/firms/${S.firmId}/clients`), api(`/api/firms/${S.firmId}/members`)]);
  $("#main").innerHTML = `
    <div class="card"><h3>Client workspaces</h3>
      <form id="new-client" class="row"><input type="text" name="name" placeholder="New client name" required><button class="btn">Create client workspace</button></form>
      <table style="margin-top:10px"><tr><th>Client</th><th>Documents</th><th>ID</th></tr>${cl.clients.map((c) => `<tr><td>${esc(c.name)}</td><td>${esc(Object.entries(c.documents).map(([k, v]) => `${k}: ${v}`).join(", ") || "-")}</td><td class="mono">${esc(c.id)}</td></tr>`).join("")}</table></div>
    <div class="card"><h3>Members and client assignments</h3>
      <p class="small muted">Owners and admins see every client. Accountants and client users only see clients ticked here.</p>
      <table><tr><th>Member</th><th>Role</th>${cl.clients.map((c) => `<th>${esc(c.name)}</th>`).join("")}</tr>
      ${mem.members.map((m) => `<tr><td>${esc(m.name)}<div class="small muted">${esc(m.email)}</div></td><td>${esc(m.role)}</td>
        ${cl.clients.map((c) => ["owner", "admin"].includes(m.role) ? `<td class="muted small">all</td>` : `<td><input type="checkbox" data-u="${esc(m.id)}" data-c="${esc(c.id)}" ${m.assigned_clients.includes(c.id) ? "checked" : ""}></td>`).join("")}</tr>`).join("")}</table>
      <div id="assign-err" class="err"></div></div>
    <div class="card"><h3>Invite a person</h3>
      <form id="invite" class="row"><input type="email" name="email" placeholder="email@example.com" required>
        <select name="role"><option value="accountant">accountant</option><option value="admin">admin</option><option value="client">client user</option></select>
        <select name="client_id"><option value="">(assign to client...)</option>${cl.clients.map((c) => `<option value="${esc(c.id)}">${esc(c.name)}</option>`).join("")}</select>
        <button class="btn">Create invite link</button></form>
      <div id="invite-out" class="small" style="margin-top:8px"></div></div>`;
  $("#new-client").onsubmit = async (e) => { e.preventDefault(); try { await api(`/api/firms/${S.firmId}/clients`, { method: "POST", json: { name: new FormData(e.target).get("name") } }); await loadClients(); renderShell(); } catch (err) { alert(err.message); } };
  document.querySelectorAll("input[data-u]").forEach((cb) => (cb.onchange = async () => {
    try {
      if (cb.checked) await api(`/api/firms/${S.firmId}/clients/${cb.dataset.c}/assignments`, { method: "POST", json: { user_id: cb.dataset.u } });
      else await api(`/api/firms/${S.firmId}/clients/${cb.dataset.c}/assignments/${cb.dataset.u}`, { method: "DELETE" });
    } catch (err) { cb.checked = !cb.checked; $("#assign-err").textContent = err.message; }
  }));
  $("#invite").onsubmit = async (e) => {
    e.preventDefault(); const f = Object.fromEntries(new FormData(e.target)); if (!f.client_id) delete f.client_id;
    try { const r = await api(`/api/firms/${S.firmId}/invites`, { method: "POST", json: f }); const url = location.origin + "/" + r.invite_url; $("#invite-out").innerHTML = `Share this link with ${esc(r.email)}: <a class="mono" href="${esc(url)}">${esc(url)}</a>`; }
    catch (err) { $("#invite-out").innerHTML = `<span class="err">${esc(err.message)}</span>`; }
  };
}

// ------------------------------------------------------------------ ops
async function renderOps() {
  const m = await api("/api/ops/metrics");
  $("#main").innerHTML = `<div class="card"><h3>Processing backlog (all firms, counts only)</h3>
    <table><tr><th>Status</th><th>Stage</th><th class="num">Jobs</th></tr>${m.queue.by_status.map((r) => `<tr><td>${esc(r.status)}</td><td>${esc(r.stage)}</td><td class="num">${r.count}</td></tr>`).join("")}</table>
    <p class="small">Oldest queued job age: <b>${m.queue.oldest_queued_age_seconds ?? 0}</b> s</p></div>
    <div class="card"><h3>Answer cache</h3><div class="kv">${Object.entries(m.cache).map(([k, v]) => `<div>${esc(k)}</div><div>${esc(v)}</div>`).join("")}</div></div>`;
}

boot();
