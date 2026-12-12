"use strict";

const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const pct = (v) => (v == null ? "–" : Math.round(v * 100) + "%");
const avatar = (u) => (u ? esc(u) + (u.includes("?") ? "&" : "?") + "s=80" : "");
const STORE = "dup-scanner-settings";

/* ------------------------------------------------------------ tag inputs */
const tagInputs = {};
document.querySelectorAll(".tags").forEach((box) => {
  const name = box.dataset.name;
  const splitComma = name !== "custom_queries"; // query bisa mengandung koma
  const values = [];
  const input = document.createElement("input");
  input.placeholder = box.dataset.placeholder || "";
  box.appendChild(input);

  const render = () => {
    box.querySelectorAll(".tag").forEach((t) => t.remove());
    values.forEach((v, i) => {
      const t = document.createElement("span");
      t.className = "tag";
      t.innerHTML = `${esc(v)}<button type="button" aria-label="hapus ${esc(v)}">×</button>`;
      t.querySelector("button").onclick = () => { values.splice(i, 1); render(); };
      box.insertBefore(t, input);
    });
    box.dispatchEvent(new Event("tagschange", { bubbles: true }));
  };
  const add = (raw) => {
    const parts = splitComma ? raw.split(",") : [raw];
    parts.map((p) => p.trim()).filter(Boolean).forEach((p) => {
      if (!values.some((v) => v.toLowerCase() === p.toLowerCase())) values.push(p);
    });
    render();
  };
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || (splitComma && e.key === ",")) {
      e.preventDefault();
      add(input.value); input.value = "";
    } else if (e.key === "Backspace" && !input.value && values.length) {
      values.pop(); render();
    }
  });
  input.addEventListener("blur", () => { if (input.value.trim()) { add(input.value); input.value = ""; } });
  input.addEventListener("paste", (e) => {
    if (!splitComma) return;
    e.preventDefault();
    add((e.clipboardData.getData("text") || "").replace(/\n/g, ","));
  });
  box.addEventListener("click", () => input.focus());
  tagInputs[name] = {
    get: () => [...values],
    set: (arr) => {
      values.length = 0;
      (arr || []).map((v) => String(v).trim()).filter(Boolean).forEach((v) => values.push(v));
      render();
    },
  };
});

/* ------------------------------------------------------------ form */
const form = $("#scan-form");
const minScore = form.elements.min_score;
minScore.addEventListener("input", () => ($("#min_score_val").textContent = minScore.value + "%"));

function collect() {
  const f = form.elements;
  return {
    target: f.target.value.trim() || null,
    token: f.token.value.trim() || null,
    include_keywords: tagInputs.include_keywords.get(),
    include_mode: form.querySelector("[name=include_mode]:checked").value,
    exclude_keywords: tagInputs.exclude_keywords.get(),
    exclude_owners: tagInputs.exclude_owners.get(),
    custom_queries: tagInputs.custom_queries.get(),
    match_fields: [...form.querySelectorAll("[name=match_fields]:checked")].map((c) => c.value),
    env_patterns: tagInputs.env_patterns.get(),
    language: f.language.value.trim() || null,
    min_stars: +f.min_stars.value || 0,
    min_score: +f.min_score.value / 100,
    include_forks: f.include_forks.checked,
    use_code_search: f.use_code_search.checked,
    max_candidates: +f.max_candidates.value || 60,
    wait_on_rate_limit: f.wait_on_rate_limit.checked,
    max_wait_minutes: +f.max_wait_minutes.value || 65,
  };
}

function saveSettings(data) {
  const copy = { ...data };
  if (!$("#remember-token").checked) delete copy.token;
  copy.remember_token = $("#remember-token").checked;
  localStorage.setItem(STORE, JSON.stringify(copy));
}

function loadSettings() {
  let s;
  try { s = JSON.parse(localStorage.getItem(STORE) || "null"); } catch { s = null; }
  if (!s) return;
  const f = form.elements;
  f.target.value = s.target || "";
  if (s.token) f.token.value = s.token;
  $("#remember-token").checked = !!s.remember_token;
  ["include_keywords", "exclude_keywords", "exclude_owners", "custom_queries", "env_patterns"].forEach((k) => tagInputs[k].set(s[k]));
  form.querySelector(`[name=include_mode][value=${s.include_mode === "all" ? "all" : "any"}]`).checked = true;
  form.querySelectorAll("[name=match_fields]").forEach((c) => (c.checked = (s.match_fields || []).includes(c.value)));
  f.language.value = s.language || "";
  f.min_stars.value = s.min_stars ?? 0;
  f.min_score.value = Math.round((s.min_score ?? 0.3) * 100);
  $("#min_score_val").textContent = f.min_score.value + "%";
  f.include_forks.checked = s.include_forks ?? true;
  f.use_code_search.checked = s.use_code_search ?? true;
  f.max_candidates.value = s.max_candidates ?? 60;
  f.wait_on_rate_limit.checked = s.wait_on_rate_limit ?? true;
  f.max_wait_minutes.value = s.max_wait_minutes ?? 65;
}

/* ------------------------------------------------------------ scan lifecycle */
let currentJob = null, pollTimer = null, lastData = null;

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!updateHint()) { form.elements.target.focus(); return; }
  const data = collect();
  saveSettings(data);
  $("#scan-btn").disabled = true;
  $("#scan-btn").textContent = "Scanning…";
  resetView();
  try {
    const r = await fetch("/api/scan", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
    });
    const body = await r.json();
    if (!r.ok) throw new Error(typeof body.detail === "string" ? body.detail
      : (body.detail || []).map((e) => String(e.msg).replace(/^Value error, /, "")).join("; "));
    currentJob = body.id;
    poll();
  } catch (err) {
    showError(err.message);
    doneButton();
  }
});

function resetView() {
  clearTimeout(pollTimer);
  openModal();
  lastData = null;
  $("#status").classList.remove("hidden");
  ["#target-card", "#toolbar", "#rejected-box", "#queries-box"].forEach((s) => $(s).classList.add("hidden"));
  $("#error").classList.add("hidden");
  $("#result-list").innerHTML = "";
  $("#warnings").innerHTML = "";
  $("#waiting").classList.add("hidden");
  $("#stage").textContent = "Memulai…";
  $("#bar-fill").className = "indet";
}

function doneButton() {
  $("#scan-btn").disabled = false;
  $("#scan-btn").textContent = "▶ run scan";
}

/* Hasil scan tampil dalam modal; form tetap bersih di belakang. */
function openModal() {
  $("#result-modal").classList.remove("hidden");
  $("#reopen-results").classList.add("hidden");
  document.body.classList.add("modal-open");
}
function closeModal() {
  $("#result-modal").classList.add("hidden");
  document.body.classList.remove("modal-open");
  $("#reopen-results").classList.toggle("hidden", !lastData); // tombol buka-lagi bila ada hasil
}
document.querySelectorAll("#result-modal [data-close]").forEach((el) => el.addEventListener("click", closeModal));
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("#result-modal").classList.contains("hidden")) closeModal();
});
$("#reopen-results").addEventListener("click", openModal);

function showError(msg) {
  $("#status").classList.remove("hidden");
  $("#error").textContent = "⚠ " + msg;
  $("#error").classList.remove("hidden");
  $("#bar-fill").className = "";
}

async function poll() {
  try {
    const r = await fetch(`/api/scan/${currentJob}`);
    if (!r.ok) throw new Error("Job hilang (server mungkin di-restart)");
    const d = await r.json();
    lastData = d;
    render(d);
    if (d.status === "running" || d.status === "queued") pollTimer = setTimeout(poll, 1000);
    else { doneButton(); loadHistory(); }
  } catch (err) {
    showError(err.message);
    doneButton();
  }
}

/* ------------------------------------------------------------ rendering */
function render(d) {
  $("#stage").textContent = d.stage;
  $("#elapsed").textContent = d.elapsed + " dtk";
  const fill = $("#bar-fill");
  if (d.status === "done") { fill.className = ""; fill.style.width = "100%"; }
  else if (d.total) { fill.className = ""; fill.style.width = (100 * d.progress / d.total) + "%"; }
  else fill.className = "indet";
  if (d.error) showError(d.error);
  renderWaiting(d);
  $("#warnings").innerHTML = d.warnings.map((w) => `<li>${esc(w)}</li>`).join("");

  if (d.rate && d.rate.limit) {
    const reset = new Date(d.rate.reset * 1000).toLocaleTimeString();
    $("#rate").textContent = `API ${d.rate.resource}: ${d.rate.remaining}/${d.rate.limit} tersisa · reset ${reset}`;
  }
  if (d.target) renderTarget(d.target); else $("#target-card").classList.add("hidden");
  renderResults();

  $("#rejected-count").textContent = d.rejected.length;
  $("#rejected-list").innerHTML = d.rejected
    .map((r) => `<li><a href="https://github.com/${esc(r.full_name)}" target="_blank" rel="noopener">${esc(r.full_name)}</a> — ${esc(r.reason)}</li>`).join("");
  $("#rejected-box").classList.toggle("hidden", !d.rejected.length);
  $("#queries-list").innerHTML = d.queries.map((q) => `<li><code>${esc(q)}</code></li>`).join("");
  $("#queries-box").classList.toggle("hidden", !d.queries.length);

  $("#export-csv").href = `/api/scan/${d.id}/export?format=csv`;
  $("#export-json").href = `/api/scan/${d.id}/export?format=json`;
}

const fmtDur = (s) => {
  s = Math.max(0, Math.round(s));
  const m = Math.floor(s / 60), sec = s % 60;
  return m ? `${m} mnt ${String(sec).padStart(2, "0")} dtk` : `${sec} dtk`;
};

function renderWaiting(d) {
  const box = $("#waiting");
  const running = d.status === "running" || d.status === "queued";
  // Tombol batal selalu tersedia selama scan berjalan; teks tunggu hanya saat menunggu reset.
  box.classList.toggle("hidden", !running);
  if (!running) return;
  if (d.waiting_until) {
    const left = d.waiting_until - d.now;
    const at = new Date(d.waiting_until * 1000).toLocaleTimeString();
    $("#waiting-text").textContent =
      `⏳ Rate limit ${d.waiting_resource} habis — menunggu reset ${fmtDur(left)} lagi (±${at}), lalu scan dilanjutkan otomatis.`;
  } else {
    $("#waiting-text").textContent = "Scan berjalan…";
  }
}

$("#cancel-btn").addEventListener("click", async () => {
  if (!currentJob) return;
  $("#cancel-btn").disabled = true;
  try { await fetch(`/api/scan/${currentJob}/cancel`, { method: "POST" }); }
  finally { $("#cancel-btn").disabled = false; }
});

function sharedFilesHtml(r) {
  const files = r.shared_files || [];
  if (!files.length) return "";
  const base = r.html_url ? r.html_url.replace(/\/$/, "") : "";
  const link = (p) => base
    ? `<li><a href="${esc(base)}/blob/HEAD/${esc(p)}" target="_blank" rel="noopener"><code>${esc(p)}</code></a></li>`
    : `<li><code>${esc(p)}</code></li>`;
  return `<details class="sharedfiles"><summary>${files.length} file dengan isi identik</summary>
    <ul>${files.map(link).join("")}</ul></details>`;
}

function envHtml(r) {
  const files = r.env_files || [];
  if (!files.length) return "";
  const chip = (e) => `<span class="envfile ${e.kind === "secret" ? "leak" : ""}" title="${e.kind === "secret" ? "file env asli ter-commit" : "file contoh"}">${esc(e.path)}</span>`;
  return `<div class="envbox${r.env_leak ? " leak" : ""}">
    ${r.env_leak ? `<b>⚠ ${r.env_secret_count} file .env asli ter-commit</b> ` : `<b>file env:</b> `}
    ${files.map(chip).join(" ")}</div>`;
}

function renderTarget(t) {
  const el = $("#target-card");
  el.classList.remove("hidden");
  el.innerHTML = `
    <div class="label">Repository target</div>
    <div class="target">
      ${t.owner_avatar ? `<img src="${avatar(t.owner_avatar)}" alt="">` : ""}
      <div>
        <h3 style="margin:0"><a href="${esc(t.html_url)}" target="_blank" rel="noopener">${esc(t.full_name)}</a></h3>
        <div class="muted">${esc(t.description || "")}</div>
        <div class="meta">
          <span>★ ${t.stars ?? 0}</span><span>⑂ ${t.forks ?? 0}</span>
          ${t.language ? `<span>${esc(t.language)}</span>` : ""}
          <span>${t.files} file</span>
          <span>README: ${t.has_readme ? "ada" : "tidak ada"}</span>
          ${t.root_commit ? `<span>root commit <code>${esc(t.root_commit.slice(0, 7))}</code></span>` : ""}
        </div>
        ${t.tree_truncated ? `<div class="trunc">⚠ daftar file terpotong (repo sangat besar)</div>` : ""}
        ${envHtml(t)}
      </div>
    </div>`;
}

function sortRows(rows, sortKey) {
  return [...rows].sort((a, b) => sortKey === "pushed_at"
    ? String(b.pushed_at).localeCompare(String(a.pushed_at))
    : (b[sortKey] ?? 0) - (a[sortKey] ?? 0));
}

function renderResults() {
  const d = lastData;
  if (!d) return;
  const q = $("#result-filter").value.trim().toLowerCase();
  const sortKey = $("#sort").value;
  const match = (r) => !q || `${r.full_name} ${r.description || ""} ${r.reasons.join(" ")}`.toLowerCase().includes(q);
  const list = $("#result-list");
  const empty = d.status === "done" ? `<div class="panel nores">Tidak ada duplikat yang lolos filter.</div>` : "";

  if (d.mode === "keywords") {
    $("#toolbar").classList.toggle("hidden", !d.groups.length);
    const groups = d.groups.filter((g) => g.members.some(match));
    if (!groups.length) { list.innerHTML = empty; return; }
    list.innerHTML = groups.map((g) => {
      const cls = g.max_score >= 0.8 ? "s-high" : g.max_score >= 0.5 ? "s-mid" : "s-low";
      return `
      <section class="group">
        <div class="group-head">
          <div><b>Grup ${g.id}</b> <span class="muted">· ${g.size} repo · kemungkinan asli:
            <a href="https://github.com/${esc(g.original)}" target="_blank" rel="noopener">${esc(g.original)}</a></span>
            ${g.shared_commit ? `<span class="chip strong">commit awal sama</span>` : ""}</div>
          <div class="score ${cls}"><b>${pct(g.max_score)}</b> <span class="label">mirip</span></div>
        </div>
        ${sortRows(g.members, sortKey).map(card).join("")}
      </section>`;
    }).join("");
    return;
  }

  $("#toolbar").classList.toggle("hidden", !d.results.length);
  const rows = sortRows(d.results.filter(match), sortKey);
  list.innerHTML = rows.length ? rows.map(card).join("") : empty;
}

function card(r) {
  const cls = r.score >= 0.8 ? "s-high" : r.score >= 0.5 ? "s-mid" : "s-low";
  const strong = new Set(["fork langsung", "commit awal sama", "⚠ .env ter-commit"]);
  const sig = (label, v) => `
    <div class="sig">${label} <b>${pct(v)}</b>
      <div class="mini"><div style="width:${v == null ? 0 : Math.round(v * 100)}%"></div></div>
    </div>`;
  return `
  <article class="card">
    ${r.owner_avatar ? `<img src="${avatar(r.owner_avatar)}" alt="" loading="lazy">` : "<span></span>"}
    <div>
      <h4><a href="${esc(r.html_url)}" target="_blank" rel="noopener">${esc(r.full_name)}</a></h4>
      ${r.best_match ? `<div class="match">paling mirip dengan <b>${esc(r.best_match)}</b></div>` : ""}
      ${r.description ? `<div class="desc">${esc(r.description)}</div>` : ""}
      <div class="chips">
        ${r.reasons.map((x) => `<span class="chip ${strong.has(x) ? "strong" : ""}">${esc(x)}</span>`).join("")}
        ${r.likely_original ? `<span class="chip orig">kemungkinan asli (tertua)</span>` : ""}
        ${r.fork ? `<span class="chip">fork</span>` : ""}
      </div>
      <div class="meta">
        <span>★ ${r.stars ?? 0}</span>
        ${r.language ? `<span>${esc(r.language)}</span>` : ""}
        ${r.created_at ? `<span>dibuat ${esc(r.created_at.slice(0, 10))}</span>` : ""}
        ${r.pushed_at ? `<span>update ${esc(r.pushed_at.slice(0, 10))}</span>` : ""}
      </div>
      <div class="signals">
        ${sig("Isi", r.signals.content)}${sig("README", r.signals.readme)}${sig("File", r.signals.tree)}
        ${sig("Nama", r.signals.name)}${sig("Deskripsi", r.signals.description)}
      </div>
      ${sharedFilesHtml(r)}
      ${r.tree_truncated ? `<div class="trunc">⚠ daftar file repo ini terpotong; skor isi/struktur mungkin kurang akurat</div>` : ""}
      ${envHtml(r)}
    </div>
    <div class="score ${cls}"><b>${pct(r.score)}</b><span class="label">mirip</span></div>
  </article>`;
}

$("#result-filter").addEventListener("input", renderResults);
$("#sort").addEventListener("change", renderResults);

/* ------------------------------------------------------------ init */
loadSettings();
if (!tagInputs.env_patterns.get().length) tagInputs.env_patterns.set([".env", ".env.*"]);

// Catatan biaya API saat memilih field yang perlu request tambahan.
function updateFieldsHint() {
  const sel = [...form.querySelectorAll("[name=match_fields]:checked")].map((c) => c.value);
  const notes = [];
  if (sel.includes("commits")) notes.push("<b>Pesan commit</b>: +1 request per repo.");
  if (sel.includes("env")) notes.push("<b>File env</b>: isi diambil hanya dari file contoh (+request per repo); file <code>.env</code> asli hanya didata namanya.");
  if (sel.includes("files")) notes.push("<b>Path file</b>: gratis (pakai data yang sudah diambil).");
  $("#fields-hint").innerHTML = notes.join(" ");
}
form.querySelectorAll("[name=match_fields]").forEach((c) => c.addEventListener("change", updateFieldsHint));
updateFieldsHint();
// true bila form bisa dijalankan; pesan mode ditampilkan di bawah kolom target.
const updateHint = () => {
  const hint = $("#mode-hint");
  const hasTarget = !!form.elements.target.value.trim();
  const inc = tagInputs.include_keywords.get().length, exc = tagInputs.exclude_keywords.get().length;
  const queries = tagInputs.custom_queries.get().length;
  let msg, ok = true;
  if (hasTarget) {
    msg = "<b>Mode target</b>: mencari salinan dari repo ini."
      + (inc ? "" : " Include kosong = semua kandidat diterima.")
      + (exc ? "" : " Exclude kosong = tidak ada yang dibuang.");
  } else if (inc || queries) {
    msg = "<b>Mode keyword</b>: cari repo dari include keyword"
      + (queries ? " / query tambahan" : "") + ", lalu kelompokkan yang saling duplikat."
      + (exc ? " Exclude ikut dipakai sebagai <code>NOT</code> di pencarian." : "");
  } else {
    ok = false;
    msg = exc
      ? "⚠ <b>Exclude saja tidak cukup</b> tanpa repo target: isi repo target, atau tambahkan minimal 1 include keyword sebagai kata pencarian."
      : "Isi repo target (<b>mode target</b>), atau kosongkan dan isi include keyword (<b>mode keyword</b>).";
  }
  hint.innerHTML = msg;
  hint.classList.toggle("warn", !ok && exc > 0);
  return ok;
};
form.elements.target.addEventListener("input", updateHint);
form.addEventListener("tagschange", updateHint);
updateHint();
fetch("/api/config").then((r) => r.json()).then((c) => {
  if (c.server_token) $("#token-hint").textContent = "(server sudah memakai GITHUB_TOKEN; isi untuk override)";
}).catch(() => {});

/* ------------------------------------------------------------ bandingkan 2 repo */
$("#cmp-btn").addEventListener("click", async () => {
  const a = $("#cmp-a").value.trim(), b = $("#cmp-b").value.trim();
  const out = $("#cmp-result");
  if (!a || !b) { out.innerHTML = `<p class="hint warn">Isi kedua repo.</p>`; return; }
  $("#cmp-btn").disabled = true;
  out.innerHTML = `<p class="muted">Membandingkan…</p>`;
  try {
    const r = await fetch("/api/compare", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ a, b, token: form.elements.token.value.trim() || null, env_patterns: tagInputs.env_patterns.get() }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : JSON.stringify(d.detail));
    const cls = d.score >= 0.8 ? "s-high" : d.score >= 0.5 ? "s-mid" : "s-low";
    const sig = (l, v) => `<div class="sig">${l} <b>${pct(v)}</b><div class="mini"><div style="width:${v == null ? 0 : Math.round(v * 100)}%"></div></div></div>`;
    out.innerHTML = `
      <div class="card cmp-card">
        <span></span>
        <div>
          <h4>${esc(d.a.full_name)} <span class="muted">vs</span> ${esc(d.b.full_name)}</h4>
          <div class="chips">${d.reasons.map((x) => `<span class="chip ${x === "commit awal sama" || x === "isi file identik" ? "strong" : ""}">${esc(x)}</span>`).join("")}</div>
          <div class="signals">
            ${sig("Isi", d.signals.content)}${sig("README", d.signals.readme)}${sig("File", d.signals.tree)}
            ${sig("Nama", d.signals.name)}${sig("Deskripsi", d.signals.description)}
          </div>
          ${sharedFilesHtml({ shared_files: d.shared_files, html_url: d.a.html_url })}
        </div>
        <div class="score ${cls}"><b>${pct(d.score)}</b><span class="label">mirip</span></div>
      </div>`;
  } catch (err) {
    out.innerHTML = `<p class="hint warn">⚠ ${esc(err.message)}</p>`;
  } finally {
    $("#cmp-btn").disabled = false;
  }
});

/* ------------------------------------------------------------ riwayat scan */
async function loadHistory() {
  try {
    const scans = await (await fetch("/api/scans")).json();
    const box = $("#history-box"), sel = $("#history");
    box.classList.toggle("hidden", !scans.length);
    const cur = sel.value;
    sel.innerHTML = `<option value="">— pilih scan sebelumnya —</option>` + scans.map((s) => {
      const n = s.mode === "keywords" ? `${s.groups} grup` : `${s.results} hasil`;
      return `<option value="${esc(s.id)}">${esc(s.label)} · ${esc(s.status)} · ${n}</option>`;
    }).join("");
    sel.value = cur;
  } catch { /* abaikan */ }
}

$("#history").addEventListener("change", async (e) => {
  const id = e.target.value;
  if (!id) return;
  clearTimeout(pollTimer);
  currentJob = id;
  resetView();
  const d = await (await fetch(`/api/scan/${id}`)).json();
  lastData = d;
  render(d);
  if (d.status === "running" || d.status === "queued") poll();
});

loadHistory();
