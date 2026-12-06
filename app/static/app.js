"use strict";
/* DocIntel UI. No framework, no build step, no external requests.
   Document text comes from untrusted files, so every interpolated value goes through esc(). */

const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const S = { token: sessionStorage.getItem("di_token"), tenant: sessionStorage.getItem("di_tenant") || "", claims: null,
            docs: [], types: {}, view: null, review: [], pages: new Map(), poll: null };

const DOC_STATUS = { queued: ["Queued", "idle"], ocr: ["Reading pages", "idle"], embedding: ["Indexing", "idle"],
                     extracting: ["Extracting fields", "idle"], done: ["Done", "ok"], needs_review: ["Needs review", "warn"], failed: ["Failed", "bad"] };
const BUSY = ["queued", "ocr", "embedding", "extracting"];
const FIELD_STATUS = { verified: ["Verified", "ok"], human_verified: ["Approved", "ok"], human_corrected: ["Corrected", "ok"],
                       low_confidence: ["Check", "warn"], ungrounded: ["No source", "bad"], unverified_citation: ["Source not found", "bad"],
                       missing_required: ["Missing", "bad"], human_rejected: ["Rejected", "idle"] };
const SEVERITY = ["missing_required", "unverified_citation", "ungrounded", "low_confidence", "human_corrected", "human_verified", "verified", "human_rejected"];

const pretty = p => String(p || "").replace(/\[(\d+)\]/g, (_, n) => " " + (+n + 1)).replace(/\./g, " › ").replace(/_/g, " ");
const valueText = v => v === null || v === undefined || v === "" ? "(empty)" : typeof v === "object" ? JSON.stringify(v) : String(v);
const pct = x => Math.round((x ?? 0) * 100) + "%";
const chip = (label, cls) => `<span class="chip ${cls}">${esc(label)}</span>`;
const canReview = () => ["reviewer", "admin"].includes(S.claims?.app_role);

function toast(msg, bad = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "show" + (bad ? " bad" : "");
  clearTimeout(toast.t);
  toast.t = setTimeout(() => (t.className = ""), 5000);
}

async function api(path, { method = "GET", json, form, blob } = {}) {
  const headers = {};
  if (S.token) headers.Authorization = "Bearer " + S.token;
  let body;
  if (json !== undefined) { headers["Content-Type"] = "application/json"; body = JSON.stringify(json); } else if (form) body = form;
  const r = await fetch(path, { method, headers, body });
  if (r.status === 401 && S.token) { signOut(); throw new Error("Session expired. Sign in again."); }
  if (!r.ok) {
    let msg = r.statusText;
    try {
      const j = await r.json(), d = j.detail;
      msg = typeof d === "string" ? d : Array.isArray(d) ? d.map(x => x.msg).join("; ") : d?.message || JSON.stringify(d);
    } catch { /* keep statusText */ }
    throw new Error(msg);
  }
  if (blob) return r.blob();
  return r.status === 204 ? null : r.json();
}

/* ------------------------------------------------------------------ session */
$("#signin-form").addEventListener("submit", async e => {
  e.preventDefault();
  try {
    const r = await api("/auth/dev-token", { method: "POST", json: Object.fromEntries(new FormData(e.target)) });
    S.token = r.token; S.tenant = r.tenant_name;
    sessionStorage.setItem("di_token", r.token); sessionStorage.setItem("di_tenant", r.tenant_name);
    boot();
  } catch (err) { toast(err.message, true); }
});

function signOut() {
  sessionStorage.clear(); S.token = null; S.view = null; S.pages.clear(); clearTimeout(S.poll); boot();
}
$("#signout").addEventListener("click", signOut);

function boot() {
  const authed = !!S.token;
  $("#signin").hidden = authed; $("#app").hidden = !authed;
  if (!authed) return;
  S.claims = JSON.parse(atob(S.token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/")));
  $("#who").textContent = `${S.claims.sub}, ${S.claims.app_role}, ${S.tenant}`;
  api("/doc-types").then(t => {
    S.types = Object.fromEntries(t.map(x => [x.key, x]));
    $("#doc-type").innerHTML = t.map(x => `<option value="${esc(x.key)}">${esc(x.label)}</option>`).join("");
  });
  loadDocs(); loadReview();
}

$("#tabs").addEventListener("click", e => { const b = e.target.closest("button[data-tab]"); if (b) switchTab(b.dataset.tab); });
function switchTab(name) {
  $$("#tabs button").forEach(b => b.dataset.tab === name ? b.setAttribute("aria-current", "page") : b.removeAttribute("aria-current"));
  $$(".tab").forEach(t => (t.hidden = t.id !== "tab-" + name));
  if (name === "review") loadReview();
  if (name === "audit") loadAudit();
  if (name === "ask") fillAskDocs();
}

/* ------------------------------------------------------------------ page images and evidence crops */
function pageImg(docId, page) {
  const k = `${docId}:${page}`;
  if (!S.pages.has(k)) {
    S.pages.set(k, api(`/documents/${docId}/pages/${page}/image`, { blob: true }).then(b => {
      const url = URL.createObjectURL(b);
      return new Promise((res, rej) => {
        const im = new Image();
        im.onload = () => res({ url, aspect: im.naturalHeight / im.naturalWidth });
        im.onerror = rej; im.src = url;
      });
    }));
  }
  return S.pages.get(k);
}

/* A cropped strip of the real page around the cited lines, with the marker laid over them. */
async function crop(docId, page, bboxes, width = 340) {
  const el = document.createElement("div");
  el.className = "crop";
  try {
    const { url, aspect } = await pageImg(docId, page);
    const x0 = Math.min(...bboxes.map(b => b[0])), y0 = Math.min(...bboxes.map(b => b[1]));
    const x1 = Math.max(...bboxes.map(b => b[2])), y1 = Math.max(...bboxes.map(b => b[3]));
    const rw = Math.min(1, Math.max(0.5, x1 - x0 + 0.06));
    const rx = Math.min(Math.max(0, (x0 + x1) / 2 - rw / 2), 1 - rw);
    const ry = Math.max(0, y0 - 0.008), rh = Math.min(1 - ry, y1 - y0 + 0.016);
    const dw = width / rw, dh = dw * aspect;
    Object.assign(el.style, { width: width + "px", height: Math.max(28, rh * dh) + "px", backgroundImage: `url(${url})`,
                              backgroundSize: `${dw}px ${dh}px`, backgroundPosition: `${-rx * dw}px ${-ry * dh}px` });
    const m = document.createElement("i");
    m.className = "mark";
    Object.assign(m.style, { left: (x0 - rx) * dw - 2 + "px", top: (y0 - ry) * dh - 1 + "px", width: (x1 - x0) * dw + 4 + "px", height: (y1 - y0) * dh + 2 + "px" });
    el.append(m);
  } catch { el.textContent = "Page preview unavailable"; }
  return el;
}

async function showPage(page, marks = []) {
  const v = S.view; if (!v) return;
  v.page = page;
  const sheet = $("#sheet");
  try {
    const { url } = await pageImg(v.doc.id, page);
    if (S.view !== v || v.page !== page) return;
    sheet.innerHTML = `<img alt="Page ${page} of ${esc(v.doc.filename)}" src="${url}"><div class="marks"></div>`;
    marks.forEach(b => {
      const m = document.createElement("i");
      m.className = "mark";
      Object.assign(m.style, { left: b[0] * 100 + "%", top: b[1] * 100 + "%", width: (b[2] - b[0]) * 100 + "%", height: (b[3] - b[1]) * 100 + "%" });
      $(".marks", sheet).append(m);
    });
    $("#pageinfo").textContent = `Page ${page} of ${v.doc.page_count}`;
    $("#prev").disabled = page <= 1; $("#next").disabled = page >= v.doc.page_count;
    const first = $(".marks .mark", sheet);
    if (first) first.scrollIntoView({ block: "center", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
  } catch (e) { sheet.innerHTML = `<p class="empty">${esc(e.message)}</p>`; }
}
$("#prev").addEventListener("click", () => S.view && showPage(S.view.page - 1));
$("#next").addEventListener("click", () => S.view && showPage(S.view.page + 1));

/* ------------------------------------------------------------------ documents */
async function loadDocs() {
  try { S.docs = await api("/documents"); } catch (e) { return toast(e.message, true); }
  renderDocs();
  if (S.view) {
    const cur = S.docs.find(d => d.id === S.view.doc.id);
    if (cur && cur.status !== S.view.doc.status) openDoc(cur.id, undefined, true);
  }
  clearTimeout(S.poll);
  if (S.docs.some(d => BUSY.includes(d.status))) S.poll = setTimeout(loadDocs, 2500);
}

function renderDocs() {
  $("#doc-list").innerHTML = S.docs.map(d => {
    const [label, cls] = d.status === "needs_review" ? [`${d.open_reviews} to review`, "warn"] : DOC_STATUS[d.status] || [d.status, "idle"];
    return `<li tabindex="0" data-id="${esc(d.id)}" aria-selected="${S.view?.doc.id === d.id}">
      <span class="name">${esc(d.filename)}</span>
      <span class="meta">${chip(label, cls)}<span>${esc(S.types[d.doc_type]?.label || d.doc_type)}</span>
      ${d.confidence != null ? `<span class="num">${pct(d.confidence)} confidence</span>` : ""}</span></li>`;
  }).join("") || `<li class="empty">No documents yet. Upload one to begin.</li>`;
}
const openFromList = e => { const li = e.target.closest("li[data-id]"); if (li) openDoc(li.dataset.id).catch(err => toast(err.message, true)); };
$("#doc-list").addEventListener("click", openFromList);
$("#doc-list").addEventListener("keydown", e => e.key === "Enter" && openFromList(e));

$("#upload-form").addEventListener("submit", async e => {
  e.preventDefault();
  const btn = $("button", e.target); btn.disabled = true;
  try {
    const r = await api("/documents", { method: "POST", form: new FormData(e.target) });
    e.target.reset(); toast("Uploaded. Reading the document now.");
    await loadDocs(); await openDoc(r.id);
  } catch (err) { toast(err.message, true); } finally { btn.disabled = false; }
});

async function openDoc(id, focus, stay = false) {
  const r = await api(`/documents/${id}`);
  S.view = { doc: r.document, ex: r.extraction, page: focus?.page || (S.view?.doc.id === id ? S.view.page : 1), selected: null };
  if (!stay) switchTab("documents");
  renderDocs(); renderLedger();
  if (r.document.page_count > 0) await showPage(S.view.page, focus?.bboxes || []);
  else $("#sheet").innerHTML = `<p class="empty">Pages appear here once reading finishes.</p>`;
}

function renderLedger() {
  const { doc, ex } = S.view, L = $("#ledger");
  const [label, cls] = DOC_STATUS[doc.status] || [doc.status, "idle"];
  const admin = S.claims.app_role === "admin";
  const head = `<div class="lhead"><h3>${esc(doc.filename)}</h3><div class="row">${chip(label, cls)}
    ${ex ? `<span class="num">${pct(ex.confidence)} overall confidence</span>` : ""}</div>
    <div class="row">${ex ? `<button id="copy-json" class="ghost">Copy JSON</button><button id="dl-json" class="ghost">Download JSON</button>` : ""}
    ${admin ? `<button id="reprocess" class="ghost">Reprocess</button><button id="delete-doc" class="danger">Delete document</button>` : ""}</div></div>`;
  if (!ex) {
    const msg = doc.status === "failed" ? `Processing failed: ${esc(doc.error || "unknown error")}`
      : BUSY.includes(doc.status) ? "Working on it. This page updates by itself."
      : "This document is indexed for search. It has no structured fields.";
    L.innerHTML = head + `<p class="empty">${msg}</p>`; wireLedger(); return;
  }
  const order = ex.fields.map((f, i) => [f, i]).sort((a, b) => SEVERITY.indexOf(a[0].status) - SEVERITY.indexOf(b[0].status));
  L.innerHTML = head + `<ul class="fields">${order.map(([f, i]) => {
    const [fl, fc] = FIELD_STATUS[f.status] || [f.status, "idle"];
    return `<li class="field" tabindex="0" data-i="${i}" aria-selected="false">
      <div class="fhead"><span class="fname">${esc(pretty(f.path))}</span>${chip(fl, fc)}</div>
      <div class="fval ${f.value == null ? "none" : ""}">${esc(valueText(f.value))}</div>
      ${f.reasons?.length ? `<div class="why">${esc(f.reasons.join("; "))}</div>` : ""}
      <div class="evi" data-i="${i}">${f.citation ? "" : `<span class="fname">No source line found</span>`}</div>
      <div class="fname num">${pct(f.confidence)} confidence${f.citation ? `, page ${f.citation.page}, lines ${f.citation.line_start}${f.citation.line_end > f.citation.line_start ? "-" + f.citation.line_end : ""}` : ""}</div></li>`;
  }).join("")}</ul>`;
  ex.fields.forEach((f, i) => f.citation && crop(doc.id, f.citation.page, f.citation.bboxes).then(el => $(`.evi[data-i="${i}"]`, L)?.append(el)));
  wireLedger();
}

function wireLedger() {
  const L = $("#ledger"), { doc, ex } = S.view;
  const pick = e => { const li = e.target.closest(".field"); if (!li) return; const f = ex.fields[+li.dataset.i];
    $$(".field", L).forEach(x => x.setAttribute("aria-selected", x === li)); if (f.citation) showPage(f.citation.page, f.citation.bboxes); };
  L.onclick = pick; L.onkeydown = e => e.key === "Enter" && pick(e);
  $("#copy-json", L)?.addEventListener("click", () => navigator.clipboard.writeText(JSON.stringify(ex.data, null, 2)).then(() => toast("JSON copied")));
  $("#dl-json", L)?.addEventListener("click", () => {
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([JSON.stringify({ document: doc.filename, extraction: ex.data, fields: ex.fields }, null, 2)], { type: "application/json" }));
    a.download = doc.filename.replace(/\.[^.]+$/, "") + ".json"; a.click();
  });
  $("#reprocess", L)?.addEventListener("click", async () => { try { await api(`/documents/${doc.id}/reprocess`, { method: "POST" }); toast("Reprocessing"); loadDocs(); } catch (e) { toast(e.message, true); } });
  $("#delete-doc", L)?.addEventListener("click", async () => {
    if (!confirm(`Permanently delete "${doc.filename}", its extracted data and its search index?`)) return;
    try { await api(`/documents/${doc.id}`, { method: "DELETE" }); S.view = null; L.innerHTML = ""; $("#sheet").innerHTML = `<p class="empty">Document deleted.</p>`; toast("Deleted"); loadDocs(); loadReview(); } catch (e) { toast(e.message, true); }
  });
}

/* ------------------------------------------------------------------ review queue */
async function loadReview() {
  try { S.review = await api("/review?status=open"); } catch (e) { return toast(e.message, true); }
  const n = S.review.length, b = $("#review-count");
  b.hidden = !n; b.textContent = n;
  renderReview();
}

function renderReview() {
  const ro = !canReview();
  $("#review-list").innerHTML = S.review.map(it => {
    const ev = it.evidence || {}, isRag = it.kind === "rag_answer";
    const main = isRag
      ? `<div class="head">Answer to check</div><div>${esc(ev.question || "")}</div>${ev.answer ? `<p>${esc(ev.answer)}</p>` : ""}`
      : `<div class="head">${esc(pretty(it.field_path))}${it.filename ? ` in <a data-open="${esc(it.document_id)}" data-page="${+ev.page || 1}">${esc(it.filename)}</a>` : ""}</div>
         <div>Proposed value: <b>${esc(valueText(it.proposed?.value))}</b></div>`;
    return `<li class="ritem" data-id="${esc(it.id)}"><div>${main}<div class="why">${esc(it.reason)}</div>
      <div class="fname num">${pct(it.confidence)} confidence</div></div><div class="evi"></div>
      <div class="actions">${ro ? `<span class="fname">Only reviewers and admins can resolve items.</span>` : `
        <button data-act="approve" class="primary">${isRag ? "Accept answer" : "Approve value"}</button>
        ${isRag ? "" : `<input aria-label="Corrected value" placeholder="Correct value" maxlength="500"><button data-act="correct">Save correction</button>`}
        <button data-act="reject" class="danger">${isRag ? "Reject answer" : "Reject value"}</button>`}</div></li>`;
  }).join("") || `<li class="empty">Nothing to review. Items appear here when a value cannot be verified with enough confidence.</li>`;
  S.review.forEach(it => {
    const ev = it.evidence || {}, host = $(`.ritem[data-id="${it.id}"] .evi`);
    const c = it.kind === "rag_answer" ? ev.citations?.[0] : ev.bboxes ? { document_id: it.document_id, ...ev } : null;
    if (c && host) crop(c.document_id, c.page, c.bboxes).then(el => { host.append(el); if (ev.quote || c.quote) host.insertAdjacentHTML("beforeend", `<div class="quote">${esc(ev.quote || c.quote)}</div>`); });
  });
}

$("#review-list").addEventListener("click", async e => {
  const open = e.target.closest("[data-open]");
  if (open) { const it = S.review.find(x => x.document_id === open.dataset.open && x.evidence?.page == open.dataset.page); return openDoc(open.dataset.open, { page: +open.dataset.page, bboxes: it?.evidence?.bboxes || [] }); }
  const btn = e.target.closest("button[data-act]"); if (!btn) return;
  const row = btn.closest(".ritem"), act = btn.dataset.act;
  const body = { action: act };
  if (act === "correct") { body.value = $("input", row).value.trim(); if (!body.value) return toast("Enter the corrected value first.", true); }
  btn.disabled = true;
  try { await api(`/review/${row.dataset.id}/resolve`, { method: "POST", json: body }); toast(act === "approve" ? "Approved" : act === "correct" ? "Correction saved" : "Rejected"); await loadReview(); loadDocs(); if (S.view) openDoc(S.view.doc.id, undefined, true); }
  catch (err) { toast(err.message, true); btn.disabled = false; }
});

/* ------------------------------------------------------------------ ask */
function fillAskDocs() {
  $("#ask-docs").innerHTML = S.docs.filter(d => d.page_count > 0).map(d => `<option value="${esc(d.id)}">${esc(d.filename)}</option>`).join("");
}
$("#ask-form").addEventListener("submit", async e => {
  e.preventDefault();
  const btn = $("button", e.target), out = $("#answer"); btn.disabled = true; out.innerHTML = `<p class="sub">Searching and checking the sources...</p>`;
  const ids = $$("#ask-docs option:checked").map(o => o.value);
  try {
    const r = await api("/query", { method: "POST", json: { question: e.target.question.value, document_ids: ids.length ? ids : null } });
    out.innerHTML = renderAnswer(r);
    r.citations.forEach(c => crop(c.document_id, c.page, c.bboxes).then(el => $(`.cites li[data-n="${c.n}"] .evi`, out)?.append(el)));
    out.onclick = ev => {
      const o = ev.target.closest("[data-open]"), n = ev.target.closest(".cite");
      const c = r.citations.find(x => x.n == (o?.dataset.n || n?.dataset.n));
      if (c) openDoc(c.document_id, { page: c.page, bboxes: c.bboxes });
    };
    if (r.needs_review) loadReview();
  } catch (err) { out.innerHTML = ""; toast(err.message, true); } finally { btn.disabled = false; }
});

function renderAnswer(r) {
  if (!r.answer) return `<div class="notice"><b>No verified answer.</b> ${esc(r.reason || "")} A reviewer has been notified.</div>`;
  const body = esc(r.answer).replace(/\[(\d+)\]/g, '<button class="cite" data-n="$1" aria-label="Open source $1">[$1]</button>');
  return `<p class="answer">${body}</p>
    <p>${chip(pct(r.confidence) + " confidence", r.needs_review ? "warn" : "ok")}</p>
    ${r.needs_review ? `<div class="notice">Confidence is below the review threshold, so this answer was sent to the review queue.</div>` : ""}
    ${r.reason ? `<p class="fname">${esc(r.reason)}.</p>` : ""}
    <ul class="cites">${r.citations.map(c => `<li data-n="${c.n}"><div><b>[${c.n}]</b> ${esc(c.filename)}, page ${c.page}, lines ${c.line_start}${c.line_end > c.line_start ? "-" + c.line_end : ""}
      <button class="cite" data-open data-n="${c.n}">Open page</button></div><div class="evi"></div><div class="quote">${esc(c.quote)}</div>
      ${c.numbers_supported ? "" : `<div class="why">A number in this statement does not appear in the source.</div>`}</li>`).join("")}</ul>`;
}

/* ------------------------------------------------------------------ audit */
async function loadAudit() {
  try {
    const rows = await api("/audit?limit=200");
    $("#audit-table tbody").innerHTML = rows.map(r => `<tr><td class="num">${esc(new Date(r.created_at).toLocaleString())}</td><td>${esc(r.actor)}</td>
      <td>${esc(r.action)}</td><td class="mono">${esc((r.entity_id || "").slice(0, 8))}</td><td class="mono">${esc(JSON.stringify(r.detail))}</td><td class="mono">${esc(r.hash)}</td></tr>`).join("")
      || `<tr><td colspan="6" class="empty">No activity yet.</td></tr>`;
  } catch (e) { toast(e.message, true); }
}
$("#verify-chain").addEventListener("click", async () => {
  try {
    const r = await api("/audit/verify");
    $("#chain-result").innerHTML = r.ok ? chip(`Chain intact, ${r.entries} entries`, "ok") : chip(`Chain broken at entry ${r.broken_at_id}`, "bad");
  } catch (e) { toast(e.message, true); }
});

boot();
