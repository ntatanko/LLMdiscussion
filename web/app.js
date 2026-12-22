"use strict";

const S = { catalog: null, themes: [], slug: null, d: null, tab: "setup", es: null, live: {}, saveT: null,
  nav: 0, plan: null, dec: { note: "", rounds: 1, pin: true }, finished: {} };
const MAXP = 6;
const $ = (sel, root = document) => root.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
// model text is untrusted: no remote images (a URL could carry text out while an answer streams),
// no form controls, styles or ids (an answer must not cover the page or take over #run / #note)
const MD_PURIFY = { FORBID_TAGS: ["img", "picture", "source", "video", "audio", "iframe", "object", "embed", "style",
  "form", "input", "button", "textarea", "select", "option", "link", "meta", "base", "svg", "math"],
  FORBID_ATTR: ["id", "name", "style", "class", "srcset", "background", "poster", "formaction"] };
const md = (s) => (window.marked && window.DOMPurify) ? DOMPurify.sanitize(marked.parse(s || ""), MD_PURIFY) : `<pre>${esc(s)}</pre>`;
// a link in an answer opens in its own tab, not over the app
if (window.DOMPurify) DOMPurify.addHook("afterSanitizeAttributes", (el) => {
  if (el.tagName === "A") { el.setAttribute("target", "_blank"); el.setAttribute("rel", "noopener noreferrer"); }
});
// A closed dialog remembers its last button. Clear it first, so closing with Esc never counts as OK.
const openDialog = (sel) => { const dlg = $(sel); dlg.returnValue = ""; dlg.showModal(); };
try { S.decMin = localStorage.getItem("ld.decMin") === "1"; } catch { S.decMin = false; }
const STATUS = { idle: "Not started", running: "Running", awaiting_decision: "Your move", finished: "Finished" };
// what a chat is doing, e.g. "Running discussion round 3" or "Generating report", instead of a bare "Running"
const statusText = (t) => (t.status === "running" && t.activity) || STATUS[t.status] || t.status;
const ACCESS = {
  readonly: ["Hybrid · read-only tools", "Pinned files go into the prompt; models can open and search other files in the chat themselves. Shell commands, reads outside the chat and URL fetches are refused by the CLIs. Any change they make is reverted. Only Docker also enforces this at the OS level."],
  paste: ["Paste only", "Only pinned files, pasted into the prompt. No file tools: fastest and most predictable."],
  full: ["Full agent", "Pinned files are pasted; models may read everything and write drafts to work/. Each change is committed to the chat's git repo."],
};

// The API needs a session cookie (see main.py:local_only). Without it, explain how to get one.
function showSignIn() {
  if (document.getElementById("signin")) return;
  document.body.innerHTML = `<div id="signin" class="signin">
    <h1>Sign in to LLM Discussion</h1>
    <p>The app needs its sign-in link once per browser. It keeps processes inside the container (such as a Gemini turn running shell commands) away from your chats.</p>
    <p>Get the link from the server log, in the project folder:</p>
    <pre>docker compose logs app | grep token</pre>
    <p>or paste the token from <span class="mono">chats/.app-secret</span>:</p>
    <form id="signin-form" class="row" style="gap:8px"><input id="signin-token" placeholder="token" autocomplete="off" style="flex:1"><button class="primary">Sign in</button></form>
  </div>`;
  document.getElementById("signin-form").onsubmit = (e) => {
    e.preventDefault();
    const t = document.getElementById("signin-token").value.trim();
    if (t) location.href = `/?token=${encodeURIComponent(t)}`;
  };
}
async function api(method, url, body) {
  const opt = { method, headers: {} };
  if (body instanceof FormData) opt.body = body;
  else if (body !== undefined) { opt.body = JSON.stringify(body); opt.headers["Content-Type"] = "application/json"; }
  const r = await fetch(url, opt);
  if (r.status === 401) { showSignIn(); throw new Error("not signed in"); }
  if (!r.ok) {
    let msg = r.statusText;
    try { const j = await r.json(); msg = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail); } catch {}
    alert(`${method} ${url}: ${msg}`);
    throw Object.assign(new Error(msg), { status: r.status });
  }
  return r.json();
}

// ---------- catalog helpers ----------
const models = (be) => S.catalog.backends[be]?.models || [];
const efforts = (be, m) => S.catalog.backends[be]?.efforts?.[m] || S.catalog.backends[be]?.all_efforts || ["default"];
const modelLabel = (be, m) => models(be).find((x) => x.id === m)?.label || m;
const modelInfo = (be, m) => models(be).find((x) => x.id === m)?.info || null;
const dots = (n) => "●".repeat(n) + "○".repeat(5 - n);
// model options with their token-use level, e.g. "Claude Opus 5.5 · tokens: high"
// Orchestrator models plan and delegate rather than discuss: listed last, marked
const modelOpts = (be) => [...models(be)].sort((a, b) => a.id.includes("orchestrator") - b.id.includes("orchestrator"))
  .map((m) => ({ id: m.id, older: m.older, label: (m.info ? `${m.label} · tokens: ${m.info.tokens_label}` : m.label) + (m.id.includes("orchestrator") ? " (orchestrator: not for discussion)" : "") }));
// <option>s for a model list: older models in a group of their own. A chosen model that is no longer
// listed stays visible, or the menu would show another one as chosen.
function mopts(list, sel, keep = true) {
  const older = list.filter((o) => o.older);
  const gone = keep && sel && !list.some((o) => o.id === sel) ? [{ id: sel, label: `${sel.replace(/^(claude|agy):/, "")} (not in the list now)` }] : [];
  return opts([...gone, ...list.filter((o) => !o.older)], sel)
    + (older.length ? `<optgroup label="Older models">${opts(older, sel)}</optgroup>` : "");
}
// ----- model lists: the server asks both CLIs every few hours; here you can ask now or add one by name -----
async function reloadCatalog() {
  const r = await fetch("/api/catalog"); if (!r.ok) return;
  S.catalog = await r.json(); S.catalogAt = Date.now();
}
// a page left open picks up new models when you come back to it (menus show them when next drawn)
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && S.catalog && Date.now() - (S.catalogAt || 0) > 10 * 60e3) reloadCatalog().catch(() => {});
});
function modelsBar() {
  const at = S.catalog.models_checked, mine = models("claude").filter((m) => m.added);
  return `<div class="models-bar muted">
    <span>Models${at ? ` checked ${esc(new Date(at * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }))}` : " not checked yet"}</span>
    <button class="link" id="models-check" title="Ask the claude and agy CLIs which models they offer. Uses no tokens.">↻ Check now</button>
    <button class="link" id="models-add" title="For a model the claude CLI doesn't list yet">+ Add a Claude model by name</button>
    ${mine.map((m) => `<span>Added: ${esc(m.label)} <button class="link danger" data-model-rm="${esc(m.id)}" title="Remove from the list" aria-label="Remove ${esc(m.label)}">✕</button></span>`).join("")}
    <span id="models-msg" role="status">${esc(S.modelsMsg || "")}</span></div>`;
}
function wireModelsBar() {
  const run = async (busy, work) => {
    const bar = document.querySelectorAll(".models-bar button"), slug = S.slug;
    bar.forEach((b) => { b.disabled = true; }); $("#models-msg").textContent = busy; S.modelsMsg = "";
    try { S.modelsMsg = await work(); await reloadCatalog(); } catch {}  // api() has shown the error
    if (S.slug !== slug || S.tab !== "setup" || !$("#models-msg")) { S.modelsMsg = ""; return; }
    await flushSave(); renderSetup(); S.modelsMsg = "";
  };
  $("#models-check").onclick = () => run("Checking…", async () => {
    const r = await api("POST", "/api/models/refresh");
    return [r.new.length ? `New: ${r.new.join(", ")}.` : r.errors.length ? "" : "No new models.", ...r.errors].filter(Boolean).join(" ");
  });
  $("#models-add").onclick = () => {
    const name = prompt("Full name of the Claude model, for example claude-opus-5-6.\n\nIt is tested with one short call, which uses a few tokens.", "claude-");
    if (!name || name.trim() === "claude-") return;
    run("Testing the model…", async () => `${(await api("POST", "/api/models", { model: name.trim() })).label} is in the list.`);
  };
  document.querySelectorAll("[data-model-rm]").forEach((b) => b.onclick = () => run("Removing…", async () => {
    await api("DELETE", `/api/models/${encodeURIComponent(b.dataset.modelRm)}`); return "Removed. Chats that use it keep it.";
  }));
}
function infoBox(be, model, effort) {
  const i = modelInfo(be, model), e = S.catalog.effort_info?.[effort];
  if (!i && !e) return "";
  return `<div class="model-info">
    ${i ? `<div>${esc(i.good_for)}</div>
      <div class="mi-row"><span title="Relative token use at the same effort (1–5)">Tokens <b class="dots">${dots(i.tokens)}</b> ${esc(i.tokens_label)}</span><span>Speed: ${esc(i.speed)}</span></div>
      ${i.note ? `<div class="muted">${esc(i.note)}</div>` : ""}` : `<div class="muted">No description for this model yet.</div>`}
    ${e ? `<div class="mi-effort"><b>Effort ${esc(effort)}:</b> ${esc(e)}</div>` : ""}
  </div>`;
}
// the preset that matches the participants, so the bar keeps showing it:
// a saved preset matches the whole lineup (CLI, model, effort, role, prompt), a built-in one the roles
const SEAT_KEYS = ["backend", "model", "effort", "role", "role_prompt"];
function presetOf(ps) {
  const seat = (p) => SEAT_KEYS.map((k) => p[k] || "").join("\u0001");
  const lineup = ps.map(seat).join("\u0002");
  const mine = Object.entries(S.catalog.user_presets || {}).find(([, v]) => v.participants.map(seat).join("\u0002") === lineup);
  if (mine) return mine[0];
  const roles = ps.map((p) => p.role).join(",");
  return Object.entries(S.catalog.presets).find(([, v]) => v.roles.join(",") === roles)?.[0] || "";
}

function presetSelect(t, busy) {
  const cur = presetOf(t.participants), mine = Object.entries(S.catalog.user_presets || {});
  const builtIn = opts(Object.entries(S.catalog.presets).map(([k, v]) => ({ id: k, label: `${v.label} (${v.roles.length} participants)` })), cur);
  const saved = opts(mine.map(([k, v]) => ({ id: k, label: `${v.label} (${v.participants.length} participants)` })), cur);
  return `<select id="preset" ${busy ? "disabled" : ""}><option value="">${cur ? "Apply…" : "Custom"}</option>
    <optgroup label="Built-in">${builtIn}</optgroup>${mine.length ? `<optgroup label="My presets">${saved}</optgroup>` : ""}</select>`;
}

function opts(list, sel) {
  return list.map((o) => {
    const [v, l] = typeof o === "string" ? [o, o] : [o.id, o.label];
    return `<option value="${esc(v)}" ${v === sel ? "selected" : ""}>${esc(l)}</option>`;
  }).join("");
}

// ---------- theme ----------
// "system" follows the operating system; "light"/"dark" set data-theme on <html> (see the top of style.css).
function setTheme(t) {
  if (t === "light" || t === "dark") document.documentElement.dataset.theme = t;
  else delete document.documentElement.dataset.theme;
  try { localStorage.setItem("ld.theme", t); } catch {}
  document.querySelectorAll("[data-theme-set]").forEach((b) => {
    const on = b.dataset.themeSet === t; b.classList.toggle("on", on); b.setAttribute("aria-checked", on);
  });
}
document.querySelectorAll("[data-theme-set]").forEach((b) => b.onclick = () => setTheme(b.dataset.themeSet));
setTheme((() => { try { return localStorage.getItem("ld.theme") || "system"; } catch { return "system"; } })());

// ---------- boot ----------
async function boot() {
  // the server may still be starting (e.g. right after `docker compose up`): retry quietly
  for (let i = 0; ; i++) {
    try {
      const r = await fetch("/api/catalog");
      if (r.status === 401) return showSignIn();
      if (r.ok) { S.catalog = await r.json(); S.catalogAt = Date.now(); break; }
    } catch {}
    if (i === 30) { $("#empty").innerHTML = "<h1>Server not reachable</h1><p>Start it with <code>docker compose up -d</code>, then reload this page.</p>"; return; }
    if (i === 1) $("#empty").innerHTML = "<h1>Connecting to the server…</h1>";
    await new Promise((r) => setTimeout(r, 2000));
  }
  $("#empty").innerHTML = `<h1>Claude × Gemini discussions</h1><p>Create a chat to start. Each chat gets its own folder with context files, round transcripts and results.</p>`;
  $("#themes-dir").textContent = `Chats folder: ${S.catalog.themes_dir}`;
  await loadThemes();
  const h = decodeURIComponent(location.hash.slice(1));
  if (h.startsWith("project/") && S.projects.some((p) => p.slug === h.slice(8))) openProject(h.slice(8));
  else if (h && S.themes.some((t) => t.slug === h)) openTheme(h);
  else if (S.themes[0]) openTheme(S.themes[0].slug);
}

// Collapsed projects in the sidebar (remembered).
// ----- side panel: drag its edge to resize, double-click the edge to reset, « to hide -----
const SIDE = { min: 180, max: 560, normal: 260 };
function setSide({ width, hidden }, keep = true) {
  const root = document.documentElement;
  if (width) {
    width = Math.round(Math.max(SIDE.min, Math.min(SIDE.max, innerWidth * 0.6, width)));
    root.style.setProperty("--side-w", `${width}px`); $("#side-grip").setAttribute("aria-valuenow", width);
  }
  if (hidden != null) {
    root.classList.toggle("side-hidden", hidden);
    const b = $("#side-toggle"); b.textContent = hidden ? "»" : "«"; b.title = hidden ? "Show the side panel" : "Hide the side panel";
    b.setAttribute("aria-label", b.title); b.setAttribute("aria-expanded", String(!hidden));
  }
  if (keep) try {
    if (width) localStorage.setItem("ld.sideW", width);
    if (hidden != null) localStorage.setItem("ld.sideHidden", hidden ? "1" : "");
  } catch {}
}
(() => {
  let w = 0, h = false; try { w = +localStorage.getItem("ld.sideW"); h = localStorage.getItem("ld.sideHidden") === "1"; } catch {}
  setSide({ width: w || SIDE.normal, hidden: h }, false);
  const grip = $("#side-grip"), now = () => $("#sidebar").getBoundingClientRect().width;
  $("#side-toggle").onclick = () => setSide({ hidden: !document.documentElement.classList.contains("side-hidden") });
  grip.onpointerdown = (e) => { e.preventDefault(); grip.setPointerCapture(e.pointerId); document.documentElement.classList.add("side-drag"); };
  grip.onpointermove = (e) => { if (grip.hasPointerCapture(e.pointerId)) setSide({ width: e.clientX }, false); };
  grip.onlostpointercapture = () => { document.documentElement.classList.remove("side-drag"); setSide({ width: now() }); };
  grip.ondblclick = () => setSide({ width: SIDE.normal });
  grip.onkeydown = (e) => { const d = { ArrowLeft: -20, ArrowRight: 20 }[e.key]; if (d) { e.preventDefault(); setSide({ width: now() + d }); } };
})();

const closedProjects = () => { try { return new Set(JSON.parse(localStorage.getItem("ld.projClosed") || "[]")); } catch { return new Set(); } };
async function loadThemes() {
  [S.themes, S.projects] = await Promise.all([api("GET", "/api/themes"), api("GET", "/api/projects")]);
  const chat = (t, inProj) => `
    <a href="#${esc(t.slug)}" data-slug="${esc(t.slug)}" class="${t.slug === S.slug ? "active" : ""} ${inProj ? "in-proj" : ""}">
      <div class="t">${esc(t.title)}</div>
      <div class="s"><span class="dot ${t.status}"></span>${esc(statusText(t))} · ${t.rounds} round${t.rounds === 1 ? "" : "s"}</div>
    </a>`;
  const closed = closedProjects(), known = new Set(S.projects.map((p) => p.slug));
  const projects = S.projects.map((p) => {
    const chats = S.themes.filter((t) => t.project === p.slug), open = !closed.has(p.slug);
    return `<div class="proj">
      <div class="proj-head ${p.slug === S.pslug ? "active" : ""}">
        <button class="caret" data-toggle="${esc(p.slug)}" title="${open ? "Collapse" : "Expand"}">${open ? "▾" : "▸"}</button>
        <a href="#project/${esc(p.slug)}" data-project="${esc(p.slug)}"><span class="t">📁 ${esc(p.title)}</span> <span class="muted">${chats.length}</span></a>
      </div>
      ${open ? chats.map((t) => chat(t, true)).join("") || `<div class="muted in-proj" style="padding:4px 10px">No chats yet.</div>` : ""}
    </div>`;
  }).join("");
  const loose = S.themes.filter((t) => !t.project || !known.has(t.project));
  const html = (projects + (S.projects.length && loose.length ? `<div class="side-label">Chats</div>` : "") +
    loose.map((t) => chat(t, false)).join("")) || `<div class="muted" style="padding:8px">No chats yet.</div>`;
  if (html !== S.sideHtml) { S.sideHtml = html; $("#theme-list").innerHTML = html; }  // unchanged: leave it be
}
// every few seconds, so chats running in the background show their progress too (not while the tab is hidden)
setInterval(() => { if (!document.hidden) loadThemes().catch(() => {}); }, 4000);

$("#theme-list").addEventListener("click", (e) => {
  const tg = e.target.closest("[data-toggle]");
  if (tg) {
    const c = closedProjects(); c.has(tg.dataset.toggle) ? c.delete(tg.dataset.toggle) : c.add(tg.dataset.toggle);
    try { localStorage.setItem("ld.projClosed", JSON.stringify([...c])); } catch {}
    loadThemes(); return;
  }
  const pa = e.target.closest("a[data-project]");
  if (pa) { e.preventDefault(); openProject(pa.dataset.project); return; }
  const a = e.target.closest("a[data-slug]");
  if (a) { e.preventDefault(); openTheme(a.dataset.slug); }
});

// ---------- projects ----------
$("#new-project").onclick = () => { $("#project-form").reset(); openDialog("#project-dialog"); };
$("#project-dialog").addEventListener("close", async () => {
  if ($("#project-dialog").returnValue !== "ok") return;
  const f = new FormData($("#project-form"));
  const p = await api("POST", "/api/projects", { title: f.get("title"), instructions: f.get("instructions") || "" });
  await loadThemes();
  openProject(p.slug);
});

// closing or reloading the tab still sends a pending project edit
addEventListener("pagehide", () => {
  const send = (url, patch) => fetch(url, { method: "PUT", keepalive: true,
    headers: { "Content-Type": "application/json" }, body: JSON.stringify(patch) });
  const ps = pendingSave, cs = S.pending;
  pendingSave = null; S.pending = null;
  if (ps) { clearTimeout(ps.timer); send(`/api/projects/${encodeURIComponent(ps.slug)}`, ps.patch); }
  if (cs) { clearTimeout(S.saveT); send(`/api/themes/${encodeURIComponent(cs.slug)}`, cs.patch); }
});
async function openProject(pslug) {
  const nav = ++S.nav;
  if (!await flushAll()) return;
  // load first, switch after: until then the old page stays whole, so an edit in it can't hit the new one
  const pd = await api("GET", `/api/projects/${encodeURIComponent(pslug)}`);
  if (nav !== S.nav) return;  // another page was opened meanwhile
  if (S.es) { S.es.close(); S.es = null; }
  S.slug = null; S.d = null; S.pslug = pslug; S.pd = pd;
  history.replaceState(null, "", `#project/${encodeURIComponent(pslug)}`);
  $("#empty").hidden = true; $("#theme").hidden = true; $("#project").hidden = false;
  renderProject();
  loadThemes();
}
// files models can't read (Office), or that cost fewer tokens as Markdown
const CONVERTIBLE = /\.(docx|pptx|xlsx|xlsm|html?|pdf)$/i;
const CONVERT_TIP = "Convert to Markdown: the models get clean text. Pictures are left out; the original is kept in originals/. Don't convert HTML code you want reviewed: scripts and markup are lost.";
// not offered for HTML inside an added folder: that is code
const canConvert = (f, label) => CONVERTIBLE.test(f.path) && (label === f.path || !/\.html?$/i.test(f.path));
const origLink = (f, url) => f.original ? `<a class="muted" href="${url(f.original)}" target="_blank" title="Converted to Markdown from this file. Models see only the Markdown.">original</a>` : "";
const uploadWarnings = (r) => { if (r.warnings?.length) alert(r.warnings.join("\n\n")); };

// ---------- adding a folder ----------
// The browser reads the folder and sends its files. S.catalog.folder_rules (app/folders.py) says what
// to leave out, so node_modules and the like are never read; the server checks again.
function folderSkip(rel, size) {
  const R = S.catalog.folder_rules, parts = rel.toLowerCase().split("/"), name = parts[parts.length - 1];
  if (parts.includes(".git") || parts.slice(1, -1).some((p) => R.dirs.includes(p))) return "dirs";
  if (parts.slice(0, -1).some((p) => R.secret_dirs.includes(p))) return "secret";
  for (const k of ["secret", "generated", "binary"]) if (new RegExp(R[k]).test(name)) return k;
  return size > (new RegExp(R.office).test(name) ? R.max_office : R.max_file) ? "big" : "";
}
// dropped items: the plain files, and [{ rel, file }] of the folders among them
async function readDropped(dt) {
  const entries = [...dt.items].map((i) => i.webkitGetAsEntry?.()).filter(Boolean);
  if (!entries.some((e) => e.isDirectory)) return { files: [...dt.files], items: [], left: {}, folder: false };
  const files = [], items = [], left = {}, most = S.catalog.folder_rules.max_files * 10;
  const fileOf = (e) => new Promise((ok, no) => e.file(ok, no));
  const walk = async (dir, rel) => {
    const rd = dir.createReader();
    for (;;) {  // readEntries gives at most 100 at a time
      const part = await new Promise((ok, no) => rd.readEntries(ok, no));
      if (!part.length) return;
      for (const e of part) {
        const r = `${rel}/${e.name}`;
        if (e.isDirectory) {
          const why = folderSkip(`${r}/x`, 0);
          if (why) (left[why] ||= []).push(`${r}/`); else await walk(e, r);
          continue;
        }
        const why = folderSkip(r, 0);  // by name: no need to open it
        if (why) { (left[why] ||= []).push(r); continue; }
        if (items.length >= most) throw new Error(`This folder has more than ${most} files. Add a smaller folder.`);
        try { items.push({ rel: r, file: await fileOf(e) }); }
        catch { (left.unreadable ||= []).push(r); }  // e.g. a broken link
      }
    }
  };
  for (const e of entries) { if (e.isDirectory) await walk(e, e.name); else files.push(await fileOf(e)); }
  return { files, items, left, folder: true };
}
// Files first, then folders: a problem with one doesn't stop the other.
async function dropInto(dt, addFiles, addFolders) {
  let got;
  try { got = await readDropped(dt); } catch (e) { alert(`Nothing was added. ${e.message || "The folder could not be read."}`); return; }
  try { await addFiles(got.files); }
  catch (e) { if (e instanceof TypeError) alert(`The files could not be sent: ${e.message}`); }  // api() has shown other errors
  if (got.folder) await addFolders(got.items, got.left);
}
const pickedFolder = (input) => [...input.files].map((file) => ({ rel: file.webkitRelativePath, file }));
// have: paths already in the chat or project. Returns true when something was added.
async function addFolder(url, items, have, left = {}) {
  const send = [];
  for (const it of items) {
    const why = folderSkip(it.rel, it.file.size);
    if (why) (left[why] ||= []).push(it.rel); else send.push(it);
  }
  const R = S.catalog.folder_rules, total = send.reduce((n, it) => n + it.file.size, 0);
  if (!send.length) { alert("There is nothing to add: the folder is empty, or everything in it is left out (dependencies, build output, possible secrets, generated files, pictures and other binaries)."); return false; }
  if (send.length > R.max_files || total > R.max_total) {
    alert(`This folder is too big: ${send.length} files, ${fmtSize(total)} after leaving out dependencies, build output and binaries. Files covered by .gitignore still count here. The limit is ${R.max_files} files and ${fmtSize(R.max_total)}. Add a smaller folder.`);
    return false;
  }
  const tops = [...new Set(send.map((it) => it.rel.split("/")[0]))];
  const again = tops.filter((t) => have.some((p) => p.startsWith(`context/${t}/`)));
  if (again.length && !confirm(`Replace ${again.map((t) => `context/${t}/`).join(", ")} with the version you are adding? Files that are no longer in the folder are removed from the copy.`)) return false;
  const fd = new FormData();
  fd.append("paths", JSON.stringify(send.map((it) => it.rel)));
  for (const it of send) fd.append("files", it.file, "f");
  const r = await api("POST", url, fd);
  const WHY = { dirs: "dependencies, build output, version control", secret: "may hold passwords or keys", generated: "lock files and generated files",
    binary: "pictures and other binary files", big: "over 2 MB (Office files: over 20 MB)", unreadable: "could not be read" };
  for (const [k, v] of Object.entries(r.skipped)) WHY[k] = v.why;
  const rows = Object.keys(WHY).map((k) => {
    const mine = left[k] || [], s = r.skipped[k], n = mine.length + (s?.count || 0);
    const ex = [...mine, ...(s?.examples || [])].slice(0, k === "dirs" ? 8 : 3).join(", ");  // a folder called build may be code
    return n ? `• ${WHY[k]}: ${k === "dirs" ? "" : `${n} file${n === 1 ? "" : "s"}, `}e.g. ${ex}` : "";
  }).filter(Boolean);
  alert([...r.folders.map((f) => `Added ${f.path}: ${f.files} file${f.files === 1 ? "" : "s"}${f.replaced ? `, ${f.changed} new or changed` : ""}.`),
    ...(rows.length ? ["", "Left out:", ...rows] : []), ...(r.warnings.length ? ["", ...r.warnings] : [])].join("\n"));
  return true;
}
// file rows, with the files of each folder in context/ folded under one line
const openFolders = new Set();
function fileList(files, row, delAttr) {
  const top = (p) => p.match(/^((?:project\/)?context\/[^/]+\/)/)?.[1];
  const groups = new Map(), out = [];
  for (const f of files) {
    const d = top(f.path);
    if (!d) { out.push(row(f, f.path)); continue; }
    if (!groups.has(d)) { groups.set(d, []); out.push(d); }
    groups.get(d).push(f);
  }
  return out.map((x) => !groups.has(x) ? x : `
    <details class="folder" data-folder="${esc(x)}" ${openFolders.has(x) ? "open" : ""}>
      <summary><span class="name">📁 ${esc(x)}</span>
        <span class="muted">${groups.get(x).length} file${groups.get(x).length === 1 ? "" : "s"} · ${fmtSize(groups.get(x).reduce((n, f) => n + f.size, 0))}</span>
        ${delAttr ? `<button class="link" ${delAttr}="${esc(x)}" title="Delete the folder">✕</button>` : ""}</summary>
      ${groups.get(x).map((f) => row(f, f.path.slice(x.length))).join("")}
    </details>`).join("");
}
document.addEventListener("toggle", (e) => {
  const d = e.target.dataset?.folder; if (d) e.target.open ? openFolders.add(d) : openFolders.delete(d);
}, true);
const ADD_FOLDER = (id) => `<p style="margin:8px 0"><button id="${id}">📁 Add folder</button>
  <span class="muted">or drop it above. Subfolders are kept; dependencies, build output, secrets and binaries are left out.</span>
  <input type="file" id="${id}-in" webkitdirectory hidden></p>`;

const projectApi = (path = "", pslug = S.pslug) => `/api/projects/${encodeURIComponent(pslug)}${path}`;
// edits are merged per project and sent after a pause; leaving the page sends them at once
let pendingSave = null;   // { slug, patch, timer }
function saveProject(patch) {
  if (pendingSave && pendingSave.slug !== S.pslug) flushProjectSave();
  if (!pendingSave) pendingSave = { slug: S.pslug, patch: {} };
  Object.assign(pendingSave.patch, patch);
  clearTimeout(pendingSave.timer);
  pendingSave.timer = setTimeout(flushProjectSave, 400);
}
// like save() for chats: one at a time, and only the newest answer is kept, with waiting edits on top
let projectQueue = Promise.resolve(), projectN = 0;
// The save on its way, if any: unlike the queues it fails when the save fails, so whoever waits for it
// before leaving the page or changing files hears about it. Cleared once settled.
const onItsWay = { chat: null, project: null, suggestion: null };
function track(kind, run) {
  onItsWay[kind] = run;
  run.catch(() => {}).then(() => { if (onItsWay[kind] === run) onItsWay[kind] = null; });
}
const withPending = (project, pslug) => pendingSave?.slug === pslug ? Object.assign(project, pendingSave.patch) : project;
async function flushProjectSave() {
  const ps = pendingSave; if (!ps) return onItsWay.project;
  pendingSave = null; clearTimeout(ps.timer);
  const n = ++projectN;
  let saved;
  try {
    const run = projectQueue.then(() => api("PUT", projectApi("", ps.slug), ps.patch));
    projectQueue = run.catch(() => {}); track("project", run);
    saved = await run;
  }
  catch (e) {  // keep the edit: the next change, or leaving the page, sends it again
    if (!pendingSave || pendingSave.slug === ps.slug) pendingSave = { ...ps, ...pendingSave, patch: { ...ps.patch, ...pendingSave?.patch } };
    throw e;
  }
  if (S.pslug === ps.slug && S.pd && n === projectN) S.pd.project = withPending(saved, ps.slug);
  if (ps.patch.title) loadThemes();
}
async function reloadProject(pslug) {
  const pd = await api("GET", `/api/projects/${encodeURIComponent(pslug)}`);
  if (S.pslug === pslug) { withPending(pd.project, pslug); S.pd = pd; renderProject(); }
}
function renderProject() {
  const { project: p, files, chats } = S.pd;
  const loose = S.themes.filter((t) => !t.project);
  $("#project").innerHTML = `
  <header class="proj-header">
    <input id="ptitle" class="title-input" value="${esc(p.title)}" aria-label="Project title">
    <span class="pill">Project · ${chats.length} chat${chats.length === 1 ? "" : "s"}</span>
    <span class="sp"></span>
    <button id="pdelete" class="link danger" title="Delete this project (its chats are kept)">🗑 Delete project</button>
  </header>
  <div class="proj-body"><div class="setup-grid">
    <div class="card">
      <h2>Project instructions</h2>
      <textarea id="pinstr" rows="8" placeholder="Rules and background for every chat in this project, e.g. 'SI units. Target hardware: …'">${esc(p.instructions || "")}</textarea>
      <p class="muted">Sent with every turn of every chat in this project, before the chat's own instructions.</p>
    </div>
    <div class="card">
      <h2>Shared files</h2>
      <div class="drop" id="pdrop">Drop files here or click to add<br><span class="muted">Word, PowerPoint and Excel files are converted to Markdown</span><input type="file" id="pfile-in" multiple hidden></div>
      ${ADD_FOLDER("pfolder")}
      <div class="files">${fileList(files, (f, label) => `
        <div class="file">
          <input type="checkbox" data-ppin="${esc(f.path)}" ${(p.pinned || []).includes(f.path) ? "checked" : ""} title="Pin for every chat: paste into every prompt">
          <a class="name" href="${projectApi(`/raw?path=${encodeURIComponent(f.path)}`)}" target="_blank" title="${esc(f.path)}">${esc(label)}</a>
          <span class="muted">${fmtSize(f.size)}</span>
          ${origLink(f, (o) => projectApi(`/raw?path=${encodeURIComponent(o)}`))}
          ${canConvert(f, label) ? `<button class="link" data-pconv="${esc(f.path)}" title="${CONVERT_TIP}">→ .md</button>` : ""}
          <button class="link" data-pdel="${esc(f.path)}" title="Delete">✕</button>
        </div>`, "data-pdel") || `<div class="muted">No shared files yet.</div>`}</div>
      <p class="muted">Every chat in the project sees these as <span class="mono">project/context/…</span>. ☑ = pinned for all of them: the full text goes into every prompt.</p>
    </div>
    <div class="card span2">
      <div class="row" style="gap:8px;align-items:center"><h2 class="grow" style="margin:0">Chats</h2>
        ${loose.length ? `<select id="padd-chat"><option value="">Add an existing chat…</option>${loose.map((t) => `<option value="${esc(t.slug)}">${esc(t.title)}</option>`).join("")}</select>` : ""}
        <button id="pnew-chat" class="primary">+ New chat in this project</button></div>
      <div class="proj-chats">${chats.map((t) => `
        <a href="#${esc(t.slug)}" data-open="${esc(t.slug)}"><span class="dot ${t.status}"></span><b>${esc(t.title)}</b>
          <span class="muted">${esc(statusText(t))} · ${t.rounds} round${t.rounds === 1 ? "" : "s"}</span></a>`).join("") ||
        `<p class="muted">No chats yet. Each chat has its own topic, participants and discussion, and shares this project's files and instructions.</p>`}</div>
      <p class="muted">Folder: <span class="mono">${esc(S.pd.path)}</span></p>
    </div>
  </div></div>`;
  $("#ptitle").onchange = (e) => { const v = e.target.value.trim(); if (v) saveProject({ title: v }); };
  $("#pinstr").oninput = (e) => saveProject({ instructions: e.target.value });
  const drop = $("#pdrop"), fin = $("#pfile-in");
  const up = async (fl) => {
    if (!fl?.length) return;
    const fd = new FormData(); for (const f of fl) fd.append("files", f);
    await flushProjectSave();  // pins ticked just before
    uploadWarnings(await api("POST", projectApi("/files", p.slug), fd));
    await reloadProject(p.slug);
  };
  drop.onclick = () => fin.click(); fin.onchange = () => up(fin.files);
  drop.ondragover = (e) => { e.preventDefault(); drop.classList.add("over"); };
  drop.ondragleave = () => drop.classList.remove("over");
  // p and files belong to this page, also if another one is opened while a folder is being read
  drop.ondrop = (e) => { e.preventDefault(); drop.classList.remove("over"); return dropInto(e.dataTransfer, up, upFolder); };
  const upFolder = async (items, left) => {
    await flushProjectSave();
    if (await addFolder(projectApi("/folder", p.slug), items, files.map((f) => f.path), left)) await reloadProject(p.slug);
  };
  $("#pfolder").onclick = () => $("#pfolder-in").click();
  $("#pfolder-in").onchange = async (e) => { const items = pickedFolder(e.target); e.target.value = ""; await upFolder(items); };
  document.querySelectorAll("[data-ppin]").forEach((c) => c.onchange = () => {
    const pinned = new Set(S.pd.project.pinned || []); c.checked ? pinned.add(c.dataset.ppin) : pinned.delete(c.dataset.ppin);
    S.pd.project.pinned = [...pinned];  // at once: the next tick may come before the server answers
    saveProject({ pinned: [...pinned] });
  });
  document.querySelectorAll("[data-pconv]").forEach((b) => b.onclick = async () => {
    b.disabled = true; b.textContent = "converting…";
    try { await flushProjectSave(); await api("POST", projectApi("/convert", p.slug), { path: b.dataset.pconv }); } finally { await reloadProject(p.slug); }
  });
  document.querySelectorAll("[data-pdel]").forEach((b) => b.onclick = async () => {
    if (!confirm(`Delete ${b.dataset.pdel} from the project? Every chat in it loses this file. It is moved to chats/.trash/project-files.`)) return;
    await flushProjectSave();
    await api("DELETE", projectApi(`/files?path=${encodeURIComponent(b.dataset.pdel)}`, p.slug));
    await reloadProject(p.slug);
  });
  document.querySelectorAll("[data-open]").forEach((a) => a.onclick = (e) => { e.preventDefault(); openTheme(a.dataset.open); });
  $("#pnew-chat").onclick = () => newChatDialog(S.pslug);
  if ($("#padd-chat")) $("#padd-chat").onchange = async (e) => {
    if (!e.target.value) return;
    await api("PUT", `/api/themes/${encodeURIComponent(e.target.value)}/project`, { project: S.pslug });
    await loadThemes(); await reloadProject(p.slug);
  };
  $("#pdelete").onclick = async () => {
    if (!confirm(`Delete the project "${p.title}"? Its ${chats.length} chat(s) are kept and become ungrouped, but they lose the shared files and instructions. The project folder goes to chats/.trash.`)) return;
    if (pendingSave) { clearTimeout(pendingSave.timer); pendingSave = null; }
    await api("DELETE", projectApi("", p.slug));
    S.pslug = null; await loadThemes();
    if (chats[0]) openTheme(chats[0].slug); else if (S.themes[0]) openTheme(S.themes[0].slug);
    else { $("#project").hidden = true; $("#empty").hidden = false; }
  };
}

function newChatDialog(project) {
  $("#new-form").reset();
  $("#new-project-sel").innerHTML = `<option value="">No project</option>` +
    S.projects.map((p) => `<option value="${esc(p.slug)}" ${p.slug === project ? "selected" : ""}>${esc(p.title)}</option>`).join("");
  $("#new-project-sel").closest("label").hidden = !S.projects.length;
  openDialog("#new-dialog");
}
// a new chat goes into the project you are looking at (or the open chat's project)
$("#new-theme").onclick = () => newChatDialog(S.pslug || S.d?.theme.project || "");
$("#new-dialog").addEventListener("close", async () => {
  if ($("#new-dialog").returnValue !== "ok") return;
  const f = new FormData($("#new-form"));
  const t = await api("POST", "/api/themes", { title: f.get("title"), brief: f.get("brief"), project: f.get("project") || null });
  await loadThemes();
  S.tab = "setup";
  openTheme(t.slug);
});

async function openTheme(slug) {
  const nav = ++S.nav;
  if (!await flushAll()) return;
  const [d, sug] = await loadChat(slug);  // load first, switch after (see openProject)
  if (nav !== S.nav) return;  // another chat or project was opened meanwhile
  S.advAnswers = null;
  if (S.es) { S.es.close(); S.es = null; }
  S.pslug = null; $("#project").hidden = true;
  S.slug = slug; S.live = {}; S.finished = {}; S.plan = null; S.outSel = null; S.dec = { note: "", rounds: 1, pin: true };
  history.replaceState(null, "", `#${encodeURIComponent(slug)}`);
  refreshDone = ++refreshN; S.d = d; S.sug = sug;
  for (const l of S.d.live) S.live[l.turn_id] = l;
  if (!S.d.rounds.length && S.tab === "discussion") S.tab = "setup";
  else if (S.d.rounds.length && S.tab === "setup" && S.d.theme.status !== "idle") S.tab = "discussion";
  connect();
  renderAll();
  loadThemes();
}

function loadChat(slug) {
  const s = encodeURIComponent(slug);
  return Promise.all([api("GET", `/api/themes/${s}`), api("GET", `/api/themes/${s}/suggestion`)]);
}
// S.nav counts page changes and refreshN requests: an answer that arrives after the user moved on,
// or after a newer answer, is dropped instead of drawn over the current chat.
let refreshN = 0, refreshDone = 0;
async function refresh() {
  if (!S.slug) return;
  const was = S.slug, n = ++refreshN;
  const [d, sug] = await loadChat(was);
  if (S.slug !== was || n < refreshDone) return;
  refreshDone = n; S.d = d;
  // the card's fields write into S.sug: keep the object while it is the same suggestion
  if (sug && S.sug && S.sug.at === sug.at) Object.assign(S.sug, { applied: sug.applied, apply_notes: sug.apply_notes });
  else S.sug = sug;
  if (S.pending?.slug === was) Object.assign(S.d.theme, S.pending.patch);  // typed, not sent yet
  if (sug && S.sugPending?.slug === was && S.sugPending.at === sug.at) markEdited(S.sug, S.sugPending.patch);
  for (const l of S.d.live) S.live[l.turn_id] = l;
}

// ---------- live events ----------
function connect() {
  const es = new EventSource(`/api/themes/${encodeURIComponent(S.slug)}/events`);
  S.es = es;
  // after an await: is this still the open chat's stream? (if not, there is nothing to draw)
  const reload = async () => { await refresh(); return S.es === es && !!S.d; };
  es.onmessage = async (m) => {
    if (S.es !== es) return;
    const ev = JSON.parse(m.data);
    switch (ev.type) {
      case "hello":
        S.live = {}; for (const l of ev.live) S.live[l.turn_id] = l;
        if (ev.live.length) renderDiscussion();
        paintAdvisor();
        break;
      case "turn_start":
        S.live[ev.turn_id] = { ...ev, text: "", tools: [] };
        renderDiscussion(); paintAdvisor();  // follows only if the page was at the bottom
        break;
      case "delta": {
        const l = S.live[ev.turn_id]; if (!l) break;
        l.text += ev.text; paintLive(ev.turn_id); paintAdvisor();
        break;
      }
      case "reset": {  // e.g. falling back from the claude CLI to agy: clear the partial text
        const l = S.live[ev.turn_id]; if (!l) break;
        l.text = ""; l.tools.push(ev.text); paintLive(ev.turn_id); paintAdvisor();
        break;
      }
      case "tool": {
        const l = S.live[ev.turn_id]; if (!l) break;
        l.tools.push(ev.text); paintLive(ev.turn_id); paintAdvisor();
        break;
      }
      case "suggestion":
        if (!await reload()) break;
        S.advAnswers = null; renderSetup();
        break;
      case "turn_end":
        delete S.live[ev.turn.id];
        // in a parallel step the round is saved only when the whole step ends: keep the answer visible
        if (ev.round > 0) S.finished[ev.turn.id] = { ...ev.turn, _round: ev.round };
        if (await reload()) { renderDiscussion(); renderDecision(); }
        break;
      case "round_start": case "round_end":
        if (await reload()) renderDiscussion();
        break;
      case "output":
        if (!await reload()) break;
        if (ev.document) {  // the report is ready: show it
          // open the new one, with the bottom card minimized so the report has the room (until expanded; not
          // saved as the preference, so after a reload the card is as the moderator left it)
          S.tab = "outputs"; S.outSel = ev.file; S.decMin = true; renderAll();
        } else renderOutputs();
        break;
      case "status":
        if (await reload()) renderAll();
        loadThemes();
        if (ev.status !== "running") loadQuota(true);  // a round just used quota
        break;
      case "activity":
        if (S.d) { S.d.activity = ev.text; paintStatus(); }
        loadThemes();
        break;
      case "error":
        alert(ev.message);
        break;
    }
  };
}

// how long a model has been at it: a model that is thinking sends nothing, so the clock shows it is alive
const elapsed = (since) => { const s = Math.max(0, Math.round(Date.now() / 1000 - since)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`; };
const sinceHtml = (l) => l.since ? `<span class="muted" data-since="${+l.since}" title="minutes:seconds since it started">${elapsed(l.since)}</span>` : "";
setInterval(() => document.querySelectorAll("[data-since]").forEach((el) => { el.textContent = elapsed(+el.dataset.since); }), 1000);
const paintTimers = {};
function paintLive(tid) {
  if (paintTimers[tid]) return;
  paintTimers[tid] = setTimeout(() => {
    delete paintTimers[tid];
    const l = S.live[tid]; const el = document.getElementById(`live-${tid}`);
    if (!l || !el) return;
    // the card has a fixed size and scrolls inside: it follows the text unless you scrolled up in it
    const body = $(".body", el), follow = body.scrollHeight - body.scrollTop - body.clientHeight < 40;
    $(".tools", el).innerHTML = l.tools.slice(-4).map((t) => `<div>⚙ ${esc(t)}</div>`).join("");
    body.innerHTML = l.text ? md(l.text) : `<div class="waiting">thinking… ${sinceHtml(l)}</div>`;
    body.classList.toggle("typing", !!l.text);
    if (follow && l.readAt == null) body.scrollTop = body.scrollHeight;
    else if (l.readAt != null) { body.scrollTop = l.readAt; l.readAt = null; }  // the card was drawn again
  }, (S.live[tid]?.text.length || 0) > 20000 ? 500 : 120);  // a long answer is re-rendered whole each time
}
function isNearBottom() { const b = $("#tab-discussion"); return b.scrollHeight - b.scrollTop - b.clientHeight < 160; }
function scrollToEnd() { const b = $("#tab-discussion"); b.scrollTop = b.scrollHeight; }

// ---------- rendering ----------
function paintStatus() {
  if (!S.d) return;
  const st = S.d.busy ? "running" : S.d.theme.status;
  $("#status-pill").className = `pill ${st}`;
  $("#status-pill").textContent = statusText({ status: st, activity: S.d.activity });
  const bar = $("#running-text"); if (bar) bar.textContent = S.d.activity || "Running…";
}
function renderAll() {
  $("#empty").hidden = !!S.d; $("#theme").hidden = !S.d;
  if (!S.d) return;
  const t = S.d.theme;
  const pr = S.d.project;
  $("#crumb").hidden = !pr;
  $("#crumb").innerHTML = pr ? `📁 <a href="#project/${esc(t.project)}" data-crumb="${esc(t.project)}">${esc(pr.title)}</a> ›` : "";
  if (pr) $("#crumb a").onclick = (e) => { e.preventDefault(); openProject(t.project); };
  if (document.activeElement !== $("#title")) $("#title").value = t.title;
  paintStatus();
  $("#notice").hidden = !t.notice; $("#notice").textContent = t.notice || "";
  document.querySelectorAll(".tabs button").forEach((b) => { const on = b.dataset.tab === S.tab; b.classList.toggle("active", on); b.setAttribute("aria-selected", on); });
  for (const k of ["setup", "discussion", "outputs"]) $(`#tab-${k}`).hidden = k !== S.tab;
  renderSetup(); renderDiscussion(); renderOutputs(); renderDecision();
}

document.querySelectorAll(".tabs button").forEach((b) => b.onclick = () => { S.tab = b.dataset.tab; renderAll(); if (S.tab === "discussion") scrollToEnd(); });
$("#title").addEventListener("change", (e) => save({ title: e.target.value.trim() || S.d.theme.title }).then(loadThemes));

// ----- setup -----
function renderSetup() {
  const t = S.d.theme, busy = S.d.busy;
  const ctx = S.d.files.filter((f) => f.area === "context"), work = S.d.files.filter((f) => f.area === "work");
  const shared = S.d.files.filter((f) => f.area === "project"), pr = S.d.project;
  const prPins = new Set((pr?.pinned || []).map((x) => `project/${x}`));
  const sharedRow = (f, label) => `
    <div class="file">
      <input type="checkbox" data-pin="${esc(f.path)}" ${prPins.has(f.path) || t.pinned.includes(f.path) ? "checked" : ""} ${prPins.has(f.path) ? `disabled title="Pinned by the project for all its chats"` : `title="Pin in this chat only"`}>
      <a class="name" href="/api/themes/${encodeURIComponent(S.slug)}/raw?path=${encodeURIComponent(f.path)}" target="_blank" title="${esc(f.path)}">${esc(label)}</a>
      <span class="muted">${fmtSize(f.size)}</span>
      ${origLink(f, (o) => `/api/themes/${encodeURIComponent(S.slug)}/raw?path=${encodeURIComponent(o)}`)}
    </div>`;
  const fileRow = (f, label) => `
    <div class="file">
      <input type="checkbox" data-pin="${esc(f.path)}" ${t.pinned.includes(f.path) ? "checked" : ""} title="Pin: paste into every prompt">
      <a class="name" href="/api/themes/${encodeURIComponent(S.slug)}/raw?path=${encodeURIComponent(f.path)}" target="_blank" title="${esc(f.path)}">${esc(label)}</a>
      <span class="muted">${fmtSize(f.size)}</span>
      ${origLink(f, (o) => `/api/themes/${encodeURIComponent(S.slug)}/raw?path=${encodeURIComponent(o)}`)}
      ${f.area === "context" && canConvert(f, label) ? `<button class="link" data-conv="${esc(f.path)}" title="${CONVERT_TIP}">→ .md</button>` : ""}
      ${f.area === "context" ? `<button class="link" data-del="${esc(f.path)}" title="Delete">✕</button>` : ""}
    </div>`;
  $("#tab-setup").innerHTML = `
  <div class="setup-grid">
    <div class="card">
      <h2>Topic / question</h2>
      <textarea id="brief" rows="8" placeholder="What should the models discuss or decide?">${esc(t.brief)}</textarea>
      <p class="muted">Folder: <span class="mono">${esc(S.d.path)}</span></p>
      <label class="inline" style="color:var(--text)">Project
        <select id="chat-project" ${busy ? "disabled" : ""} style="width:auto"><option value="">None</option>${(S.projects || []).map((p) => `<option value="${esc(p.slug)}" ${p.slug === t.project ? "selected" : ""}>${esc(p.title)}</option>`).join("")}</select>
        <span class="muted">shared files and instructions</span></label>
    </div>
    <div class="card">
      <h2>Chat instructions</h2>
      <textarea id="instructions" class="instr-input" rows="8" placeholder="Standing rules for every model, every turn. E.g. 'Answer in Russian. Max 200 words. Cite file names when you use them. Prefer numbers over adjectives.'">${esc(t.instructions || "")}</textarea>
      <p class="muted">Sent with every turn and to the synthesis. You can also edit them on the Discussion tab between rounds.${S.d.project?.instructions?.trim() ? ` The project's instructions are sent first (<a href="#project/${esc(t.project)}" data-goproject>edit them in the project</a>).` : ""}</p>
    </div>
    <div class="card">
      <h2>Context files</h2>
      <div class="drop" id="drop">Drop files here or click to add<br><span class="muted">Word, PowerPoint and Excel files are converted to Markdown</span><input type="file" id="file-in" multiple hidden></div>
      ${ADD_FOLDER("folder")}
      <div class="files">${fileList(ctx, fileRow, "data-del") || `<div class="muted">No files yet.</div>`}</div>
      ${work.length ? `<p class="muted" style="margin:10px 0 2px">Written by models (work/):</p><div class="files">${work.map((f) => fileRow(f, f.path)).join("")}</div>` : ""}
      ${pr ? `<p class="muted" style="margin:10px 0 2px">Shared by the project <a href="#project/${esc(t.project)}" data-goproject>${esc(pr.title)}</a>:</p>
        <div class="files">${fileList(shared, sharedRow) || `<div class="muted">No shared files.</div>`}</div>` : ""}
      <p class="muted">☑ = pinned: the full text goes into every prompt (PDFs are converted to text).</p>
    </div>
    <div class="card">
      <h2>File access</h2>
      <div class="access">${Object.entries(ACCESS).map(([k, [l, d]]) => `
        <label><input type="radio" name="access" value="${k}" ${t.access === k ? "checked" : ""} ${busy ? "disabled" : ""}>
          <span><b>${l}</b><span class="muted">${d}</span></span></label>`).join("")}</div>
      <label class="inline" style="margin-top:12px;align-items:flex-start"><input type="checkbox" id="web-search" ${t.web_search ? "checked" : ""} ${busy ? "disabled" : ""}>
        <span><b>Web search</b> <span class="muted">Claude and Gemini participants can look up current facts and must name their sources. Uses more tokens, and the search terms, which can reflect your files, go to outside services. When off, Claude can't search and Gemini is told not to.</span></span></label>
      ${!S.catalog.sandbox && t.access !== "paste" && t.participants.some((p) => p.backend === "agy") ? `<p class="warn-note">⚠ Running outside Docker: read-only isn't enforced for agy (Gemini). It could write files outside this chat. Use Docker, or <b>Paste only</b>, for files you don't fully trust.</p>` : ""}
    </div>
    ${advisorCard(t)}
    <div class="card">
      <h2>Run settings</h2>
      <label>Timeout per turn (minutes)<input type="number" id="timeout" min="1" max="120" value="${Math.round((t.turn_timeout_s || 1200) / 60)}"></label>
      <label class="inline" style="color:var(--text);margin-bottom:6px"><input type="checkbox" id="claude-fallback" ${t.claude_fallback !== false ? "checked" : ""}>
        If the claude CLI hits its subscription limit, retry the turn via agy</label>
      <p class="muted" style="margin-top:0">Uses the nearest Claude model on agy (effort up to high) and your Antigravity quota. Marked "via agy" on the answer. Helpers (Scout, Round reviewer, Digest) and the setup advisor never fall back.</p>
      <label class="inline" style="color:var(--text)">Don't fall back when that Antigravity quota is over
        <input type="number" id="fallback-max" min="0" max="100" step="5" value="${t.fallback_max_used ?? 80}" style="width:64px"> % used</label>
      <p class="muted">You set rounds, the round plan and moderator notes in the bar at the bottom before each run.</p>
    </div>
    ${saversCard(t)}
    ${helpersCard(t)}
    <div class="card span2">
      <div class="row" style="margin-bottom:10px;flex-wrap:wrap;gap:8px">
        <h2 class="grow" style="margin:0;white-space:nowrap">Participants (${t.participants.length}/${MAXP})</h2>
        <label style="margin:0;display:flex;gap:6px;align-items:center;font-weight:400;white-space:nowrap">Role preset
          ${presetSelect(t, busy)}</label>
        ${S.catalog.user_presets?.[presetOf(t.participants)] ? `<button id="del-preset" class="danger" title="Delete this saved preset (chats are not affected)" ${busy ? "disabled" : ""}>Delete preset</button>` : ""}
        <span id="save-preset-box" class="row" style="gap:6px;display:none"><input id="preset-name" placeholder="Preset name" maxlength="80" style="width:180px"><button id="save-preset-ok" class="primary">Save</button><button id="save-preset-cancel">Cancel</button></span>
        <button id="save-preset" title="Save these participants (names, roles, prompts, CLI, model, effort) as a preset for all chats">Save as preset</button>
        <button id="add-p" ${t.participants.length >= MAXP || busy ? "disabled" : ""}>+ Add participant</button>
      </div>
      ${modelsBar()}
      <div class="participants">${t.participants.map(pCard).join("")}</div>
    </div>
  </div>`;
  wireSetup();
}

function pCard(p, i) {
  const busy = S.d.busy, dis = busy ? "disabled" : "";
  const roleOpts = Object.entries(S.catalog.roles).map(([k, v]) => ({ id: k, label: v.label }));
  return `
  <div class="pcard ${p.backend}" data-i="${i}">
    <div class="row" style="margin-bottom:8px">
      <input class="grow" data-f="name" value="${esc(p.name)}" ${dis} aria-label="Name" style="font-weight:600">
      <button class="link" data-up="${i}" ${i === 0 || busy ? "disabled" : ""} title="Speak earlier">↑</button>
      <button class="link danger" data-rm="${i}" ${S.d.theme.participants.length <= 2 || busy ? "disabled" : ""} title="Remove">✕</button>
    </div>
    <div class="two">
      <label>CLI<select data-f="backend" ${dis}>${opts(Object.entries(S.catalog.backends).map(([k, v]) => ({ id: k, label: v.label })), p.backend)}</select></label>
      <label>Effort<select data-f="effort" ${dis}>${opts(efforts(p.backend, p.model), p.effort)}</select></label>
    </div>
    <label>Model<select data-f="model" ${dis}>${mopts(modelOpts(p.backend), p.model)}</select></label>
    ${infoBox(p.backend, p.model, p.effort)}
    <label>Role<select data-f="role" ${dis}>${opts(roleOpts, p.role)}</select></label>
    <label>Role prompt<textarea data-f="role_prompt" rows="4" ${dis}>${esc(p.role_prompt)}</textarea></label>
  </div>`;
}

function wireSetup() {
  // always read S.d.theme here, never a copy: edits are saved without drawing Setup again
  wireAdvisor();
  wireModelsBar();
  $("#brief").addEventListener("input", (e) => debounceSave({ brief: e.target.value }));
  $("#instructions").addEventListener("input", (e) => debounceSave({ instructions: e.target.value }));
  $("#claude-fallback").addEventListener("change", (e) => save({ claude_fallback: e.target.checked }));
  $("#fallback-max").addEventListener("change", (e) => {
    const v = Math.max(0, Math.min(100, Math.round(+e.target.value || 0))); e.target.value = v; save({ fallback_max_used: v });
  });
  document.querySelectorAll("[data-helper]").forEach((el) => el.addEventListener("change", async () => {
    const [grp, k] = el.dataset.helper.split(".");
    let patch;
    if (k === "model") {
      const [backend, model] = el.value.split(":"), ef = efforts(backend, model);
      const cur = { ...S.catalog.helper_defaults[grp], ...((S.d.theme.helpers || {})[grp] || {}) };
      patch = { backend, model, effort: ef.includes(cur.effort) ? cur.effort : ef[0] };
    } else {
      patch = { [k]: el.type === "checkbox" ? el.checked : el.type === "number" ? Math.max(0, +el.value || 0) : el.value };
    }
    await save({ helpers: { [grp]: patch } });
    await refresh(); renderSetup(); renderDecision();
  }));
  const scoutBtn = $("#scout-run");
  if (scoutBtn) scoutBtn.onclick = async () => {
    await api("POST", `/api/themes/${encodeURIComponent(S.slug)}/scout`);
    S.tab = "discussion"; await refresh(); renderAll();
  };
  document.querySelectorAll("[data-saver]").forEach((el) => el.addEventListener("change", () => {
    const k = el.dataset.saver;
    let v = el.type === "checkbox" ? el.checked : el.tagName === "SELECT" ? el.value : Math.max(0, +el.value || 0);
    if (k === "digest_model") { const [backend, model] = v.split(":"); v = { backend, model, effort: "low" }; }
    save({ token_savers: { [k]: v } });
  }));
  $("#timeout").addEventListener("change", (e) => save({ turn_timeout_s: Math.max(60, Math.round(+e.target.value * 60)) }));
  $("#web-search").onchange = (e) => save({ web_search: e.target.checked }).then(renderDecision);
  document.querySelectorAll('input[name="access"]').forEach((r) => r.onchange = () => save({ access: r.value }).then(renderAll));
  $("#chat-project").onchange = async (e) => {
    const to = e.target.value || null;
    if (S.d.theme.project && !confirm(to ? "Move this chat to another project? It loses this project's files and instructions (and its pins of them)."
      : "Take this chat out of its project? It loses the shared files and instructions (and its pins of them).")) { e.target.value = S.d.theme.project; return; }
    await api("PUT", `/api/themes/${encodeURIComponent(S.slug)}/project`, { project: to });
    await refresh(); await loadThemes(); renderAll();
  };
  document.querySelectorAll("[data-goproject]").forEach((gp) => gp.onclick = (e) => { e.preventDefault(); openProject(S.d.theme.project); });
  const drop = $("#drop"), fin = $("#file-in");
  drop.onclick = () => fin.click();
  fin.onchange = () => upload(fin.files);
  const slug = S.slug, have = S.d.files.map((f) => f.path);  // of this chat, also if another one is opened meanwhile
  drop.ondragover = (e) => { e.preventDefault(); drop.classList.add("over"); };
  drop.ondragleave = () => drop.classList.remove("over");
  drop.ondrop = (e) => { e.preventDefault(); drop.classList.remove("over");
    return dropInto(e.dataTransfer, (files) => upload(files, false, slug), upFolder);
  };
  const upFolder = async (items, left) => {
    await flushSave();
    if (await addFolder(`/api/themes/${encodeURIComponent(slug)}/folder`, items, have, left)) await redrawFiles(slug);
  };
  $("#folder").onclick = () => $("#folder-in").click();
  $("#folder-in").onchange = async (e) => { const items = pickedFolder(e.target); e.target.value = ""; await upFolder(items); };
  document.querySelectorAll("[data-pin]").forEach((c) => c.onchange = () => {
    const pinned = new Set(S.d.theme.pinned); c.checked ? pinned.add(c.dataset.pin) : pinned.delete(c.dataset.pin);
    S.d.theme.pinned = [...pinned];  // at once: the next tick may come before the server answers
    save({ pinned: [...pinned] });
  });
  document.querySelectorAll("[data-conv]").forEach((b) => b.onclick = async () => {
    b.disabled = true; b.textContent = "converting…";
    try { await flushSave(); await api("POST", `/api/themes/${encodeURIComponent(slug)}/convert`, { path: b.dataset.conv }); }
    finally { await redrawFiles(slug); }
  });
  document.querySelectorAll("[data-del]").forEach((b) => b.onclick = async () => {
    if (!confirm(`Delete ${b.dataset.del}? (It stays in the chat's git history.)`)) return;
    await flushSave();
    await api("DELETE", `/api/themes/${encodeURIComponent(slug)}/files?path=${encodeURIComponent(b.dataset.del)}`);
    await redrawFiles(slug);
  });
  $("#add-p").onclick = () => {
    const ps = structuredClone(S.d.theme.participants);
    ps.push(newParticipant(ps, "judge"));
    saveParticipants(ps);
  };
  const box = $("#save-preset-box"), nameIn = $("#preset-name");
  $("#save-preset").onclick = () => {
    const cur = S.catalog.user_presets?.[presetOf(S.d.theme.participants)];
    nameIn.value = cur ? cur.label : ""; box.style.display = "flex"; $("#save-preset").style.display = "none"; nameIn.focus();
  };
  $("#save-preset-cancel").onclick = () => { box.style.display = "none"; $("#save-preset").style.display = ""; };
  const doSave = async () => {
    const label = nameIn.value.trim(); if (!label) { nameIn.focus(); return; }
    const exists = Object.values(S.catalog.user_presets || {}).some((v) => v.label.toLowerCase() === label.toLowerCase());
    if (exists && $("#save-preset-ok").textContent !== "Overwrite?") { $("#save-preset-ok").textContent = "Overwrite?"; return; }
    await api("POST", "/api/presets", { label, participants: S.d.theme.participants.map(({ id, ...seat }) => seat) });
    S.catalog.user_presets = await api("GET", "/api/presets"); renderSetup();
  };
  $("#save-preset-ok").onclick = doSave;
  nameIn.oninput = () => { $("#save-preset-ok").textContent = "Save"; };
  nameIn.onkeydown = (e) => { if (e.key === "Enter") doSave(); if (e.key === "Escape") $("#save-preset-cancel").onclick(); };
  if ($("#del-preset")) $("#del-preset").onclick = async (e) => {
    if (e.target.textContent !== "Really delete?") { e.target.textContent = "Really delete?"; return; }
    await api("DELETE", `/api/presets/${encodeURIComponent(presetOf(S.d.theme.participants))}`);
    S.catalog.user_presets = await api("GET", "/api/presets"); renderSetup();
  };
  $("#preset").onchange = (e) => {
    const mine = S.catalog.user_presets?.[e.target.value];
    if (mine) {
      // a saved lineup replaces every seat; the first seats keep their ids so the round plan stays
      const ps = mine.participants.map((seat, i) => ({ ...seat, id: S.d.theme.participants[i]?.id || Math.random().toString(16).slice(2, 10) }));
      saveParticipants(ps); return;
    }
    const pr = S.catalog.presets[e.target.value]; if (!pr) return;
    // one participant per role: keep the first ones (and their models), add or remove the rest
    const ps = structuredClone(S.d.theme.participants).slice(0, pr.roles.length);
    while (ps.length < pr.roles.length) ps.push(newParticipant(ps, pr.roles[ps.length]));
    const roleNames = new Set(Object.values(S.catalog.roles).map((r) => r.label.replace("…", "")));
    pr.roles.forEach((role, i) => {
      const label = S.catalog.roles[role].label;
      // a seat the app named after its old role gets the new role's name; your own names stay
      const auto = roleNames.has(ps[i].name.replace(/ \d+$/, ""));
      Object.assign(ps[i], { role, role_prompt: S.catalog.roles[role].prompt }, auto ? { name: label } : {});
    });
    ps.forEach((p, i) => { if (ps.some((q, j) => j < i && q.name === p.name)) p.name = `${p.name} ${i + 1}`; });
    if (pr.plan) {  // the preset also sets who speaks when, e.g. two in parallel, then a checker
      S.plan = null;
      save({ participants: ps, round_plan: pr.plan.map((st) => st.map((i) => ps[i].id)) }).then(() => { renderSetup(); renderDecision(); });
      return;
    }
    saveParticipants(ps);
  };
  document.querySelectorAll(".pcard[data-i]").forEach((card) => {
    const i = +card.dataset.i;
    card.querySelectorAll("[data-f]").forEach((el) => {
      const ev = el.tagName === "SELECT" ? "change" : "input";
      el.addEventListener(ev, () => {
        const ps = structuredClone(S.d.theme.participants), p = ps[i], f = el.dataset.f;
        p[f] = el.value;
        if (f === "backend") { p.model = models(p.backend)[0]?.id || ""; }
        if (f === "backend" || f === "model") {
          const ef = efforts(p.backend, p.model); if (!ef.includes(p.effort)) p.effort = ef.includes("high") ? "high" : ef[ef.length - 1];
          if (f === "backend" && /^Participant|^Claude$|^Gemini$/.test(p.name)) p.name = p.backend === "claude" ? "Claude" : "Gemini";
        }
        if (f === "role" && el.value !== "custom") p.role_prompt = S.catalog.roles[el.value].prompt;
        if (f === "role_prompt" && p.role !== "custom" && el.value !== S.catalog.roles[p.role]?.prompt) {
          p.role = "custom"; card.querySelector('[data-f="role"]').value = "custom";  // no re-render: keep focus
        }
        if (f === "name" || f === "role_prompt") debounceSave({ participants: ps }, () => { S.d.theme.participants = ps; });
        else saveParticipants(ps);
      });
    });
  });
  document.querySelectorAll("[data-rm]").forEach((b) => b.onclick = () => saveParticipants(S.d.theme.participants.filter((_, j) => j !== +b.dataset.rm)));
  document.querySelectorAll("[data-up]").forEach((b) => b.onclick = () => {
    const ps = structuredClone(S.d.theme.participants), j = +b.dataset.up; [ps[j - 1], ps[j]] = [ps[j], ps[j - 1]]; saveParticipants(ps);
  });
}

function newParticipant(ps, role) {
  // alternate CLIs so a new seat brings a different model family
  const be = ps.filter((p) => p.backend === "claude").length > ps.filter((p) => p.backend === "agy").length ? "agy" : "claude";
  const m = models(be)[0]?.id || "", ef = efforts(be, m);
  let name = S.catalog.roles[role]?.label?.replace("…", "") || `Participant ${ps.length + 1}`;
  if (ps.some((p) => p.name === name)) name = `${name} ${ps.length + 1}`;
  return { id: Math.random().toString(16).slice(2, 10), name, backend: be, model: m,
    effort: ef.includes("high") ? "high" : ef[0], role, role_prompt: S.catalog.roles[role]?.prompt || "" };
}

async function saveParticipants(ps) { await save({ participants: ps }); renderSetup(); renderDecision(); }
// saves go to the chat they were made in, even if another chat is open by the time they are sent
// Saves go out one at a time, in order. Only the newest answer is kept, with any edit typed since on top.
let saveQueue = Promise.resolve(), saveN = 0;
function save(patch, slug = S.slug) {
  const n = ++saveN;
  // this patch was built from the current settings, so an older waiting edit of the same field must not follow it
  if (S.pending?.slug === slug) for (const k of Object.keys(patch)) delete S.pending.patch[k];
  const run = saveQueue.then(async () => {
    const theme = await api("PUT", `/api/themes/${encodeURIComponent(slug)}`, patch);
    if (slug === S.slug && S.d && n === saveN) {
      S.d.theme = theme;
      if (S.pending?.slug === slug) Object.assign(S.d.theme, S.pending.patch);
    }
    return theme;
  });
  saveQueue = run.catch(() => {}); track("chat", run);
  return run;
}
function debounceSave(patch, local) {
  if (local) local(); else Object.assign(S.d.theme, patch);
  if (S.pending && S.pending.slug !== S.slug) flushSave();
  clearTimeout(S.saveT);
  S.pending = { slug: S.slug, patch: { ...(S.pending?.patch || {}), ...patch } };
  S.saveT = setTimeout(flushSave, 500);
}
// after a chat's files changed: draw them, unless another page was opened meanwhile
async function redrawFiles(slug) {
  if (S.slug !== slug) return;
  await refresh();
  if (S.slug === slug && S.d) { renderSetup(); renderDecision(); }
}
async function upload(fileList, pin = false, slug = S.slug) {
  if (!fileList?.length) return;
  const fd = new FormData(); for (const f of fileList) fd.append("files", f);
  if (pin) fd.append("pin", "true");
  await flushSave();  // pins ticked just before
  uploadWarnings(await api("POST", `/api/themes/${encodeURIComponent(slug)}/files`, fd));
  await redrawFiles(slug);
}
const fmtSize = (n) => n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(1)} MB`;

// ----- token accounting -----
const kt = (n) => `${((n || 0) / 1000).toFixed(1)}k`;
function tokText(u) {
  if (u.input_tokens == null) return "";
  const cached = u.cache_read_tokens || 0;
  const title = `Read ${u.input_tokens} tokens: ${u.fresh_input_tokens ?? "?"} new, ${cached} from cache (much cheaper), ${u.cache_write_tokens || 0} written to cache. Wrote ${u.output_tokens || 0} (incl. ${u.thinking_tokens || 0} thinking).`;
  return `<span title="${esc(title)}">${kt(u.input_tokens)} in${cached ? ` (${kt(cached)} cached)` : ""} · ${kt(u.output_tokens)} out</span>`;
}
function roundTotals(r) {
  const sum = (k) => r.turns.reduce((a, t) => a + ((t.usage || {})[k] || 0), 0);
  const tin = sum("input_tokens"); if (!tin) return "";
  return `<span class="badge" title="All turns of this round: tokens read (cached part) and written">Σ ${kt(tin)} in${sum("cache_read_tokens") ? ` (${kt(sum("cache_read_tokens"))} cached)` : ""} · ${kt(sum("output_tokens"))} out</span>`;
}
function saversCard(t) {
  const s = { ...S.catalog.token_saver_defaults, ...(t.token_savers || {}) };
  const dm = `${s.digest_model.backend}:${s.digest_model.model}`;
  const dmOpts = [...models("claude").map((m) => ({ older: m.older, id: `claude:${m.id}`, label: `${m.label} (claude CLI)` })),
    ...models("agy").filter((m) => !m.id.includes("orchestrator")).map((m) => ({ id: `agy:${m.id}`, label: `${m.label} (agy)` }))];
  const log = (t.digest_log || []).slice(-1)[0];
  return `<div class="card">
    <h2>Token savers</h2>
    <label class="inline saver"><input type="checkbox" data-saver="lean_system" ${s.lean_system ? "checked" : ""}>
      Short system prompt for Claude turns <span class="muted">(instead of Claude Code's coding-agent prompt)</span></label>
    <label class="inline saver">Paste all context files when they total up to
      <input type="number" class="num" data-saver="auto_paste_kb" min="0" max="2000" value="${s.auto_paste_kb}"> KB
      <span class="muted">(0 = off; then models open files with tools)</span></label>
    <label class="inline saver"><input type="checkbox" data-saver="auto_digest" ${s.auto_digest ? "checked" : ""}>
      Compress older rounds when the history exceeds
      <input type="number" class="num" data-saver="digest_threshold" min="500" step="500" value="${s.digest_threshold}"> tokens,
      keeping the last <input type="number" class="num" data-saver="keep_rounds" min="0" max="20" value="${s.keep_rounds}"> rounds in full</label>
    <label class="inline saver">Digest written by <select data-saver="digest_model">${mopts(dmOpts, dm)}</select> <span class="muted">at low effort</span></label>
    <p class="muted">The digest is for the participants. The synthesis at the end always reads every round in full.</p>
    ${log ? `<p class="muted">Last digest: rounds 1–${log.upto} by ${esc(log.by)}, ${kt(log.usage?.input_tokens)} in · ${kt(log.usage?.output_tokens)} out.</p>` : ""}
  </div>`;
}

// ----- setup advisor: a model suggests the whole setup from the topic and files -----
const PART_LABELS = { brief: "Questions to answer → topic", instructions: "Chat instructions", participants: "Participants",
  rounds: "Round plan", helpers: "Helpers", token_savers: "Token savers", access: "File access", web_search: "Web search", pinned: "Pinned files" };
function advisorModelOpts() {
  return [...models("claude").map((m) => ({ older: m.older, id: `claude:${m.id}`, label: `${m.label} (claude CLI)` })),
    ...models("agy").filter((m) => m.id.startsWith("gemini") && !m.id.includes("orchestrator")).map((m) => ({ id: `agy:${m.id}`, label: `${m.label} (agy)` }))];
}
function advisorSpec() {
  const d = S.catalog.advisor_default || { backend: "claude", model: "claude-sonnet-5-5", effort: "high" };
  let v = {}; try { v = JSON.parse(localStorage.getItem("ld.advisor") || "{}"); } catch {}
  const sp = { ...d, ...v };
  if (!models(sp.backend).some((m) => m.id === sp.model)) Object.assign(sp, d);
  const ef = efforts(sp.backend, sp.model); if (!ef.includes(sp.effort)) sp.effort = ef.includes("high") ? "high" : ef[ef.length - 1];
  return sp;
}
const advRunning = () => S.d.busy && /^Suggesting the setup/.test(S.d.activity || "");
function advisorProgress() {
  const l = Object.values(S.live).find((x) => x.participant?.name === "Advisor");
  if (!l) return "Starting…";  // the chat is being prepared, no model is called yet
  return `${l.tools.slice(-3).map((x) => `<div>⚙ ${esc(x)}</div>`).join("")}<div><span class="dot running"></span> ${l.text ? `Writing the suggestion… ${l.text.length.toLocaleString()} characters` : "Reading the topic and files, thinking…"} ${sinceHtml(l)}</div>`;
}
function paintAdvisor() {
  const el = $("#adv-progress"); if (el) el.innerHTML = advisorProgress();
}
// These parts replace what you set yourself, so they say so.
const ADV_REPLACES = new Set(["instructions", "participants", "helpers", "token_savers", "access", "web_search", "pinned"]);
// Round-plan names that won't match a participant after applying (participants ticked or not).
function roundNameWarn(sug, t, withParticipants) {
  const names = new Set(((withParticipants ? sug.participants : t.participants) || []).map((p) => p.name.toLowerCase()));
  const wanted = [...new Set((sug.rounds || []).flatMap((r) => r.steps.flat()))];
  const miss = wanted.filter((n) => !names.has(n.toLowerCase()));
  if (!miss.length) return "";
  return miss.length === wanted.length
    ? `None of these names match ${withParticipants ? "the suggested" : "your current"} participants: tick Participants too, or the plan can't be applied.`
    : `No participant named ${miss.join(", ")}: they'd be left out of the plan.`;
}
// Ticks of the suggestion's parts. Everything suggested starts ticked, except what is already applied;
// your own ticks are kept while the page redraws, until another suggestion arrives.
function advTicks() {
  const key = `${S.slug}|${S.sug?.at || ""}`;
  if (S.advTick?.key !== key) S.advTick = { key, own: {} };
  return S.advTick.own;
}
// ----- editing the suggestion: S.sug holds the edited version, the server saves it in the suggestion's file -----
const EDIT_PART = { discussion_questions: "brief", moderator_facts: "brief", instructions: "instructions",
  participants: "participants", rounds: "rounds", pause_after: "rounds" };  // the same as advisor.py:EDITABLE
// an edited part no longer counts as applied
function markEdited(sug, patch) {
  const keys = Object.keys(patch).filter((k) => EDIT_PART[k]), parts = new Set(keys.map((k) => EDIT_PART[k]));
  sug.edited = [...new Set([...(sug.edited || []), ...keys])];
  sug.applied = (sug.applied || []).filter((p) => !parts.has(p));
}
function sugEdit(...keys) {
  const patch = Object.fromEntries(keys.map((k) => [k, structuredClone(S.sug[k])]));
  if (keys.includes("participants")) patch.synthesis_by = S.sug.synthesis?.by || "";
  markEdited(S.sug, patch);
  S.sugPending = { slug: S.slug, at: S.sug.at, patch: { ...(S.sugPending?.patch || {}), ...patch } };
  clearTimeout(S.sugT); S.sugT = setTimeout(() => flushSugSave().catch(() => {}), 500);
  for (const part of new Set(keys.map((k) => EDIT_PART[k]))) {  // in place: a redraw would lose the focus
    const st = $(`[data-state="${part}"]`), tick = $(`[data-part="${part}"]`);
    if (st) st.innerHTML = advState(S.sug, part);
    if (tick) tick.checked = advTicked(S.sug, part);
  }
}
let sugQueue = Promise.resolve();
async function flushSugSave() {
  const p = S.sugPending; if (!p) return onItsWay.suggestion;
  S.sugPending = null; clearTimeout(S.sugT);
  const run = sugQueue.then(() => api("PUT", `/api/themes/${encodeURIComponent(p.slug)}/suggestion`, { at: p.at, ...p.patch }));
  sugQueue = run.catch(() => {}); track("suggestion", run);
  try { await run; }
  catch (e) {
    if (e.status === 404 || e.status === 409) return;  // discarded or replaced meanwhile: nothing to edit any more
    if (!S.sugPending || S.sugPending.slug === p.slug) S.sugPending = { ...p, patch: { ...p.patch, ...S.sugPending?.patch } };
    throw e;
  }
}
const advPartEdited = (sug, part) => (sug.edited || []).some((k) => EDIT_PART[k] === part);
function advHas(sug, part) {  // is there something to apply? (an emptied part counts: applying it clears yours)
  if (part === "brief") return !!(sug.discussion_questions.length || sug.moderator_facts?.length) || advPartEdited(sug, part);
  if (part === "instructions") return !!sug.instructions || advPartEdited(sug, part);
  if (part === "rounds") return (sug.rounds || []).some((r) => r.steps.flat().length);
  return true;
}
const advTicked = (sug, part) => advTicks()[part] ?? (!(sug.applied || []).includes(part) && advHas(sug, part));
const advState = (sug, part) => [
  (sug.applied || []).includes(part) ? `<span class="ok">applied ✓</span>` : ADV_REPLACES.has(part) ? `<span class="muted">· replaces yours</span>` : "",
  advPartEdited(sug, part) ? `<span class="muted">· edited by you</span>` : ""].filter(Boolean).join(" ");
// the round plan goes by name, so every participant needs one of its own
function advName(ps, i, typed) {
  const base = typed.trim().slice(0, 90) || `Participant ${i + 1}`;
  let name = base, k = 2;
  while (ps.some((p, j) => j !== i && p.name.toLowerCase() === name.toLowerCase())) name = `${base} ${k++}`;
  return name;
}
const stepOf = (r, name) => r.steps.findIndex((st) => st.includes(name)) + 1;  // 0: not in this round
function setStep(r, names, name, k) {
  const at = new Map(names.map((n) => [n, n === name ? k : stepOf(r, n)]));
  // empty steps stay here (the server drops them), so the other numbers don't jump while you edit
  r.steps = Array.from({ length: Math.max(0, ...at.values()) }, (_, i) => names.filter((n) => at.get(n) === i + 1));
}
const roundPreview = (r) => r.steps.filter((st) => st.length).map((st, i) => `<span class="step"><b>${i + 1}</b> ${st.map(esc).join(" <span class=par>‖</span> ")}</span>`).join(`<span class="arrow">→</span>`)
  || `<span class="warnline">Nobody speaks: this round is skipped.</span>`;
const editList = (key, items, add) => `<div class="adv-elist">${items.map((x, i) => `<div class="adv-erow"><span class="muted">${i + 1}.</span>
    <textarea rows="1" data-fit data-li="${key}" data-n="${i}" aria-label="${add} ${i + 1}">${esc(x)}</textarea>
    <button class="link" data-lrm="${key}" data-n="${i}" title="Remove">✕</button></div>`).join("")}
  <button class="link" data-ladd="${key}">+ Add ${add}</button></div>`;
function advPCard(p, i, n) {
  const roleOpts = Object.entries(S.catalog.roles).map(([k, v]) => ({ id: k, label: v.label }));
  const preset = S.catalog.roles[p.role]?.prompt;
  return `<div class="pcard ${p.backend}" data-ap="${i}">
    <div class="row" style="margin-bottom:8px">
      <input class="grow" data-af="name" value="${esc(p.name)}" maxlength="90" aria-label="Name" style="font-weight:600">
      <button class="link danger" data-aprm="${i}" ${n <= 2 ? "disabled" : ""} title="${n <= 2 ? "A discussion needs at least 2 participants" : "Remove"}">✕</button>
    </div>
    <div class="two">
      <label>CLI<select data-af="backend">${opts(Object.entries(S.catalog.backends).map(([k, v]) => ({ id: k, label: v.label })), p.backend)}</select></label>
      <label>Effort<select data-af="effort">${opts(efforts(p.backend, p.model), p.effort)}</select></label>
    </div>
    <label>Model<select data-af="model">${mopts(modelOpts(p.backend), p.model)}</select></label>
    <label>Role <span class="muted" data-adapted ${p.role !== "custom" && p.role_prompt !== preset ? "" : "hidden"}>(adapted)</span><select data-af="role">${opts(roleOpts, p.role)}</select></label>
    <label>Role prompt<textarea data-af="role_prompt" data-fit rows="3" maxlength="20000">${esc(p.role_prompt)}</textarea></label>
    ${p.why ? `<p class="adv-why">💡 ${esc(p.why)}</p>` : ""}
  </div>`;
}
function advRound(r, i, ps, n) {
  return `<div class="adv-round" data-ar="${i}">
    <div class="row"><b>Round ${i + 1}</b><span class="grow"></span>
      <button class="link" data-arup="${i}" ${i ? "" : "disabled"} title="Earlier">↑</button>
      <button class="link" data-arup="${i + 1}" ${i < n - 1 ? "" : "disabled"} title="Later">↓</button>
      <button class="link danger" data-arrm="${i}" title="Remove this round">✕</button></div>
    <div class="plan">${ps.map((p, j) => `<label class="pchip ${p.backend}" title="Same step number = answer in parallel. Later steps see earlier answers."><span data-pn="${j}">${esc(p.name)}</span>
      <select data-as="${j}">${opts([{ id: "0", label: "skip" }, ...ps.map((_, k) => ({ id: String(k + 1), label: `step ${k + 1}` }))], String(stepOf(r, p.name)))}</select></label>`).join("")}</div>
    <div class="plan-preview">${roundPreview(r)}</div>
    <textarea rows="1" data-fit data-goal maxlength="5000" placeholder="Goal of this round (becomes the moderator note)" aria-label="Goal of round ${i + 1}">${esc(r.goal)}</textarea>
  </div>`;
}
function redrawAdvisor() {
  const el = $(".advisor"), body = $("#tab-setup"); if (!el) return;
  const top = body.scrollTop;
  el.outerHTML = advisorCard(S.d.theme); wireAdvisor();
  body.scrollTop = top;
}
function wireAdvisorEdit() {
  const card = $(".advisor"), sug = S.sug, ps = sug.participants || [], rounds = sug.rounds || [];
  const all = (sel, f) => card.querySelectorAll(sel).forEach(f);
  const focusLast = (sel) => [...document.querySelectorAll(`.advisor ${sel}`)].pop()?.focus();
  // questions and facts
  all("[data-li]", (el) => el.addEventListener("input", () => { sug[el.dataset.li][+el.dataset.n] = el.value; sugEdit(el.dataset.li); }));
  all("[data-lrm]", (b) => b.onclick = () => { const k = b.dataset.lrm; sug[k].splice(+b.dataset.n, 1); sugEdit(k); redrawAdvisor(); });
  all("[data-ladd]", (b) => b.onclick = () => { const k = b.dataset.ladd; (sug[k] ||= []).push(""); sugEdit(k); redrawAdvisor(); focusLast(`[data-li="${k}"]`); });
  const ins = card.querySelector("#adv-instr"); if (ins) ins.addEventListener("input", () => { sug.instructions = ins.value; sugEdit("instructions"); });
  // round plan
  const names = () => ps.map((p) => p.name);
  const warn = () => {
    const w = $("#adv-round-warn"); if (!w) return;
    const msg = roundNameWarn(sug, S.d.theme, !!card.querySelector('[data-part="participants"]')?.checked);
    w.hidden = !msg; w.textContent = msg ? `⚠ ${msg}` : "";
  };
  const paint = (el, r) => { el.querySelector(".plan-preview").innerHTML = roundPreview(r); };
  all("[data-ar]", (el) => {
    const r = rounds[+el.dataset.ar];
    el.querySelectorAll("[data-as]").forEach((s) => s.onchange = () => { setStep(r, names(), ps[+s.dataset.as].name, +s.value); sugEdit("rounds"); paint(el, r); warn(); });
    el.querySelector("[data-goal]").addEventListener("input", (e) => { r.goal = e.target.value; sugEdit("rounds"); });
  });
  all("[data-arup]", (b) => b.onclick = () => { const j = +b.dataset.arup; [rounds[j - 1], rounds[j]] = [rounds[j], rounds[j - 1]]; sugEdit("rounds"); redrawAdvisor(); });
  all("[data-arrm]", (b) => b.onclick = () => { rounds.splice(+b.dataset.arrm, 1); sugEdit("rounds"); redrawAdvisor(); });
  if ($("#adv-radd")) $("#adv-radd").onclick = () => {
    // a new round starts with the plan of the one before it
    (sug.rounds ||= []).push({ steps: structuredClone(rounds[rounds.length - 1]?.steps || [names()]), goal: "" });
    sugEdit("rounds"); redrawAdvisor(); focusLast("[data-goal]");
  };
  if ($("#adv-pause")) $("#adv-pause").onchange = (e) => { e.target.value = sug.pause_after = Math.max(1, Math.min(10, Math.round(+e.target.value || 1))); sugEdit("pause_after"); };
  // participants
  all("[data-ap]", (el) => {
    const i = +el.dataset.ap, p = ps[i];
    const nameIn = el.querySelector('[data-af="name"]');
    nameIn.addEventListener("input", () => {
      const was = p.name; p.name = advName(ps, i, nameIn.value);
      for (const r of rounds) r.steps = r.steps.map((st) => st.map((n) => n === was ? p.name : n));
      if (sug.synthesis?.by === was) { sug.synthesis.by = p.name; $("#adv-synth-by").textContent = p.name; }
      sugEdit("participants", "rounds");
      all(`[data-pn="${i}"]`, (s) => { s.textContent = p.name; });
      all("[data-ar]", (x) => paint(x, rounds[+x.dataset.ar])); warn();
    });
    nameIn.addEventListener("change", () => { nameIn.value = p.name; });  // blank or already taken: show the name it got
    const rp = el.querySelector('[data-af="role_prompt"]');
    rp.addEventListener("input", () => {
      p.role_prompt = rp.value; sugEdit("participants");
      el.querySelector("[data-adapted]").hidden = p.role === "custom" || rp.value === S.catalog.roles[p.role]?.prompt;
    });
    el.querySelectorAll("select[data-af]").forEach((s) => s.onchange = () => {
      const f = s.dataset.af;
      if (f === "role" && s.value !== "custom" && p.role_prompt.trim() && p.role_prompt !== S.catalog.roles[p.role]?.prompt
        && !confirm("Replace this role prompt with the standard one for the new role?")) { s.value = p.role; return; }
      p[f] = s.value;
      if (f === "role" && s.value !== "custom") p.role_prompt = S.catalog.roles[s.value].prompt;
      if (f === "backend") p.model = models(p.backend)[0]?.id || "";
      if (f === "backend" || f === "model") {
        const ef = efforts(p.backend, p.model); if (!ef.includes(p.effort)) p.effort = ef.includes("high") ? "high" : ef[ef.length - 1];
      }
      sugEdit("participants"); redrawAdvisor();
    });
  });
  all("[data-aprm]", (b) => b.onclick = () => {
    const [gone] = ps.splice(+b.dataset.aprm, 1);
    for (const r of rounds) r.steps = r.steps.map((st) => st.filter((n) => n !== gone.name)).filter((st) => st.length);
    if (sug.synthesis?.by === gone.name) sug.synthesis.by = "";
    sugEdit("participants", "rounds"); redrawAdvisor();
  });
  if ($("#adv-padd")) $("#adv-padd").onclick = () => {
    const { id, ...p } = newParticipant(ps, "judge");
    p.name = advName(ps, ps.length, p.name); p.why = ""; ps.push(p);
    for (const r of rounds) if (r.steps.flat().length) r.steps.push([p.name]);  // like in the bottom bar: speaks after everyone else
    sugEdit("participants", "rounds"); redrawAdvisor(); focusLast('[data-af="name"]');
  };
}
const OTHER = "Other";  // the same name as advisor.py:OTHER
// a suggestion made at another point of the chat (before round 1, or after an earlier round) doesn't plan from here
function advStale() {
  const nR = S.d.rounds.length;
  return !S.sug || (nR > 0 && (S.sug.continues_after || 0) !== nR);
}
function advisorCard(t) {
  const sp = advisorSpec(), sug = S.sug, busy = S.d.busy;
  const nR = S.d.rounds.length, stale = advStale();
  const canRun = nR || (t.brief || "").trim() || S.d.files.some((f) => f.area === "context" || f.area === "project");
  const head = `<div class="row" style="flex-wrap:wrap;gap:8px;align-items:center">
      <h2 class="grow" style="margin:0">✨ ${nR ? `Suggest the next rounds <span class="muted" style="font-size:13px;font-weight:400">after round ${nR}</span>` : "Suggest the setup"}</h2>
      <select id="adv-model" style="max-width:260px" ${busy ? "disabled" : ""}>${mopts(advisorModelOpts(), `${sp.backend}:${sp.model}`)}</select>
      <select id="adv-effort" ${busy ? "disabled" : ""}>${opts(efforts(sp.backend, sp.model), sp.effort)}</select>
      <button id="adv-run" class="${sug && !stale ? "" : "primary"}" ${busy || !canRun ? "disabled" : ""} title="${canRun ? (sug ? "Start over with a new suggestion; your answers are remembered. One call; nothing changes until you apply it" : "One call; nothing changes until you apply it") : "Write the topic or add files first"}">${sug && !stale ? "Suggest again" : nR ? "Suggest next rounds" : "Suggest setup"}</button>
    </div>`;
  const goal = nR ? `<div class="adv-qs"><label>What should the discussion do next? <span class="muted">(the participants get it as the goal of the next rounds)</span>
      <textarea id="adv-goal" data-fit rows="2" maxlength="10000" placeholder="e.g. “Write the questions we must ask the client before we can quote, grouped by topic, each with why it matters.”">${esc(t.next_goal || "")}</textarea></label></div>` : "";
  const note = goal + `<div class="adv-qs"><label>Instructions for the advisor <span class="muted">(optional · only the advisor sees them)</span>
      <textarea id="adv-note" data-fit rows="2" maxlength="10000" placeholder="e.g. “Use 3 participants, at least one Gemini. Plan for 4 rounds. Focus on cost, and keep it cheap.”">${esc(t.advisor_note || "")}</textarea></label></div>`;
  if (advRunning()) return `<div class="card span2 advisor">${head}<div id="adv-progress" class="adv-progress muted">${advisorProgress()}</div></div>`;
  if (nR && stale) return `<div class="card span2 advisor">${head}
    <p class="muted">The advisor reads where the ${nR} round${nR === 1 ? "" : "s"} so far left off (the last round review, what was agreed, what is open, what needs outside input) and your goal, then suggests the next rounds: who takes part, what each round must produce, and the document to write at the end. Nothing changes until you apply it.</p>
    ${sug ? `<p class="muted">The saved suggestion was made ${sug.continues_after ? `after round ${sug.continues_after}` : "before round 1"}, so it doesn't plan from here. A new one replaces it; your earlier answers to the advisor are kept.</p>` : ""}${note}</div>`;
  if (!sug) return `<div class="card span2 advisor">${head}
    <p class="muted">After you write the topic and add files, a model reads them and proposes everything: questions for you, the questions the discussion should answer, chat instructions, participants (models, efforts, roles), helpers, rounds and their plan, file access and token savers — each with a reason. You review it and apply only the parts you want.</p>${note}</div>`;
  const why = (k) => sug.why?.[k] ? `<p class="adv-why">💡 ${esc(sug.why[k])}</p>` : "";
  const box = (part, body, whyKey) => `<div class="adv-sec">
      <label class="inline adv-part"><input type="checkbox" data-part="${part}" ${advTicked(sug, part) ? "checked" : ""} ${busy ? "disabled" : ""}><b>${PART_LABELS[part]}</b> <span data-state="${part}">${advState(sug, part)}</span></label>
      ${body}${whyKey ? why(whyKey) : ""}</div>`;
  const cur = (html) => `<p class="adv-cur"><span class="muted">Now:</span> ${html}</p>`;
  // one box per question, and a last one for anything else
  const asked = [...sug.questions_for_moderator, OTHER];
  const ans = S.advAnswers || (S.advAnswers = asked.map((q) => (sug.answers || []).find((a) => a.q === q)?.a || ""));
  const earlier = (sug.answers || []).filter((a) => a.a && !asked.includes(a.q));
  const ps = sug.participants || [];
  // the suggestion holds only what the advisor gave; the rest stays as it is now
  const HD = S.catalog.helper_defaults || {}, H = sug.helpers || {};
  const TH = { scout: { ...(HD.scout || {}), ...((t.helpers || {}).scout || {}) },
               review: { ...(HD.review || {}), ...((t.helpers || {}).review || {}) } };
  const sc = { ...(TH.scout || {}), ...(H.scout || {}) }, rv = { ...(TH.review || {}), ...(H.review || {}) };
  const u = sug.usage || {};
  const secs = [];
  const facts = sug.moderator_facts || [];
  secs.push(box("brief", `${editList("discussion_questions", sug.discussion_questions, "question")}
      ${facts.length || (sug.edited || []).includes("moderator_facts") ? `<p class="muted">From your answers:</p>${editList("moderator_facts", facts, "fact")}` : ""}
      <p class="muted">Added to the topic under “Questions to answer”, with ${facts.length ? "these facts and anything you type above before applying" : "your answers"}.</p>`));
  secs.push(box("instructions", `<textarea id="adv-instr" class="instr-input" data-fit rows="4" maxlength="50000" aria-label="Suggested chat instructions">${esc(sug.instructions)}</textarea>
      ${(t.instructions || "").trim() ? `<details class="adv-cur"><summary class="muted">Now: your current instructions (replaced if ticked)</summary><pre class="adv-pre">${esc(t.instructions)}</pre></details>` : cur("none")}`));
  if (ps.length) secs.push(box("participants", `<div class="participants">${ps.map((p, i) => advPCard(p, i, ps.length)).join("")}</div>
      <button class="link" id="adv-padd" ${ps.length >= MAXP ? "disabled" : ""}>+ Add participant</button>
      ${cur(t.participants.map((p) => `${esc(p.name)} <span class="muted">(${esc(modelLabel(p.backend, p.model))} · ${esc(p.effort)})</span>`).join(", ") || "none")}
      <p class="muted">Replaces the current participants.</p>`, "panel"));
  if (ps.length) secs.push(box("rounds", `${(sug.rounds || []).map((r, i) => advRound(r, i, ps, sug.rounds.length)).join("")}
      <button class="link" id="adv-radd" ${(sug.rounds || []).length >= 20 ? "disabled" : ""}>+ Add round</button>
      <label class="inline adv-pause">Pause for your decision after <input type="number" id="adv-pause" min="1" max="10" value="${sug.pause_after || 1}"> round(s)</label>
      <p class="warn-note" id="adv-round-warn" ${roundNameWarn(sug, t, false) ? "" : "hidden"}>⚠ ${esc(roundNameWarn(sug, t, false))}</p>
      <p class="muted">The number of rounds is an estimate: after each round the Round reviewer (if on) says whether another one would help. ‖ = in parallel, → = in turn. Prefills the bottom bar for each round (plan and goal as the note); you can still change it. Needs the suggested participants (or ones with the same names).</p>`, "rounds"));
  const helperText = (sc, rv) => `<ul class="adv-list">
      <li>Scout: ${sc.enabled ? `on · ${esc(modelLabel(sc.backend, sc.model))} · ${esc(sc.effort)} · ${sc.max_words} words${sc.brief_only ? " · participants use only the brief" : ""}` : "off"}</li>
      <li>Round reviewer: ${rv.facilitator || rv.judge ? `${[rv.facilitator && "facilitator", rv.judge && `judge${rv.stop_on_converge ? " (stops early)" : ""}`].filter(Boolean).join(" + ")} · ${esc(modelLabel(rv.backend, rv.model))} · ${esc(rv.effort)}` : "off"}</li></ul>`;
  if (Object.keys(H).length) secs.push(box("helpers", helperText(sc, rv) +
      `<div class="adv-cur"><span class="muted">Now:</span>${helperText(TH.scout, TH.review)}</div>`, "helpers"));
  if (sug.access) secs.push(box("access", `<p>${esc(ACCESS[sug.access]?.[0] || sug.access)}${sug.access === "full" ? ` <span class="warnline">· models can write files and run commands</span>` : ""}</p>${cur(esc(ACCESS[t.access]?.[0] || t.access))}`, "access"));
  if (typeof sug.web_search === "boolean") secs.push(box("web_search", `<p>${sug.web_search ? `On <span class="warnline">· search terms go to outside services</span>` : "Off"}</p>${cur(t.web_search ? "on" : "off")}`));
  const pinList = (l) => l.length ? l.map((p) => `<span class="mono">${esc(p)}</span>`).join(", ") : "none";
  if (sug.pinned) secs.push(box("pinned", `<p>${pinList(sug.pinned)}</p>${cur(pinList(t.pinned || []))}`));
  const saverText = (ts) => `lean system prompt ${ts.lean_system ? "on" : "off"} · paste files up to ${ts.auto_paste_kb} KB · auto digest ${ts.auto_digest ? `on above ${ts.digest_threshold} tokens, keep last ${ts.keep_rounds} rounds` : "off"}`;
  const TS = { ...(S.catalog.token_saver_defaults || {}), ...(t.token_savers || {}) };
  if (Object.keys(sug.token_savers || {}).length) secs.push(box("token_savers",
      `<p class="muted">${saverText({ ...TS, ...sug.token_savers })}</p>${cur(saverText(TS))}`));
  return `<div class="card span2 advisor">${head}
    <p class="muted">By ${esc((([b, m]) => m ? modelLabel(b, m) : b)(String(sug.by || "").split("/")))}${sug.fallback ? " (via agy)" : ""} · ${kt(u.input_tokens)} in · ${kt(u.output_tokens)} out${sug.revised ?? sug.answers?.length ? " · revised with your answers" : sug.answers?.some((a) => a.a) ? " · knows your earlier answers" : ""}</p>
    ${sug.summary ? `<p class="adv-summary">${esc(sug.summary)}</p>` : ""}
    ${[...(sug.warnings || []), ...(sug.apply_notes || [])].length ? `<p class="warn-note">⚠ ${[...(sug.warnings || []), ...(sug.apply_notes || [])].map(esc).join("<br>")}</p>` : ""}
    ${note}
    <div class="adv-sec adv-qs"><b>${sug.questions_for_moderator.length ? "Questions for you" : "Anything to add?"}</b> <span class="muted">· optional: ${sug.questions_for_moderator.length ? "answer any, then update the suggestion" : "the advisor has no questions"}</span>
      ${asked.map((q, i) => `<label>${q === OTHER ? "Other" : `${i + 1}. ${esc(q)}`}<textarea data-ans="${i}" rows="1" placeholder="${q === OTHER ? "Anything else the advisor should know or do differently, e.g. “All I know is in the pinned document, don't ask for more”" : "Your answer"}">${esc(ans[i] || "")}</textarea></label>`).join("")}
      ${earlier.length ? `<details class="adv-cur"><summary class="muted">The advisor also remembers ${earlier.length} earlier answer${earlier.length === 1 ? "" : "s"}</summary><ul class="adv-list">${earlier.map((a) => `<li>${esc(a.q)} <b>${esc(a.a)}</b></li>`).join("")}</ul></details>` : ""}
      <button id="adv-update" ${busy ? "disabled" : ""}>Update suggestion</button></div>
    <div class="adv-grid">${secs.join("")}</div>
    ${why("cost")}
    ${sug.synthesis?.by ? `<p class="muted">At the end: ${esc(S.catalog.templates[sug.synthesis.template]?.label || sug.synthesis.template)} by <span id="adv-synth-by">${esc(sug.synthesis.by)}</span>.${sug.synthesis.instruction ? ` Instruction for it: “${esc(sug.synthesis.instruction)}” (put into the Finish panel when you apply).` : ""}</p>` : ""}
    <div class="row" style="gap:8px;margin-top:12px">
      <button id="adv-apply" class="primary" ${busy ? "disabled" : ""}>Apply selected</button>
      <button class="link" id="adv-all">select all</button><button class="link" id="adv-none">none</button>
      <span class="grow"></span>
      <button id="adv-drop" class="danger">Discard suggestion</button>
    </div>
  </div>`;
}
function wireAdvisor() {
  const m = $("#adv-model"); if (!m) return;
  const store = (sp) => { try { localStorage.setItem("ld.advisor", JSON.stringify(sp)); } catch {} };
  m.onchange = () => { const [backend, model] = m.value.split(":"); store({ ...advisorSpec(), backend, model }); renderSetup(); };
  $("#adv-effort").onchange = (e) => { store({ ...advisorSpec(), effort: e.target.value }); };
  const go = async (answers, fresh = false) => {
    await flushSave();
    await api("POST", `/api/themes/${encodeURIComponent(S.slug)}/suggest`, { ...advisorSpec(), answers, fresh });
    await refresh(); renderSetup(); renderDecision();
  };
  const answers = () => S.sug ? [...(S.sug.questions_for_moderator || []), OTHER].map((q, i) => ({ q, a: S.advAnswers?.[i] || "" })) : null;
  $("#adv-run").onclick = () => {
    if (!advStale() && S.sug?.edited?.length && !confirm("Start over with a new suggestion? It replaces this one, with your edits.")) return;
    go(advStale() ? null : answers(), true);
  };
  document.querySelectorAll("[data-ans]").forEach((el) => {
    const fit = () => { el.style.height = "auto"; el.style.height = `${el.scrollHeight + 2}px`; };
    fit(); el.oninput = () => { S.advAnswers[+el.dataset.ans] = el.value; fit(); };
  });
  if ($("#adv-update")) $("#adv-update").onclick = () => go(answers());
  $("#adv-note")?.addEventListener("input", (e) => debounceSave({ advisor_note: e.target.value }));
  $("#adv-goal")?.addEventListener("input", (e) => debounceSave({ next_goal: e.target.value }));
  if ($("#adv-apply")) wireAdvisorEdit();
  document.querySelectorAll(".advisor [data-fit]").forEach((el) => {
    const fit = () => { el.style.height = "auto"; el.style.height = `${el.scrollHeight + 2}px`; };
    fit(); el.addEventListener("input", fit);
  });
  if (!$("#adv-apply")) return;
  const boxes = () => [...document.querySelectorAll("[data-part]")];
  const warnRounds = () => {
    const w = $("#adv-round-warn"); if (!w) return;
    const msg = roundNameWarn(S.sug, S.d.theme, !!document.querySelector('[data-part="participants"]')?.checked);
    w.hidden = !msg; w.textContent = msg ? `⚠ ${msg}` : "";
  };
  const keep = () => { boxes().forEach((b) => { advTicks()[b.dataset.part] = b.checked; }); warnRounds(); };
  boxes().forEach((b) => b.addEventListener("change", keep)); warnRounds();
  $("#adv-all").onclick = () => { boxes().forEach((b) => { b.checked = true; }); keep(); };
  $("#adv-none").onclick = () => { boxes().forEach((b) => { b.checked = false; }); keep(); };
  $("#adv-apply").onclick = async () => {
    const parts = boxes().filter((b) => b.checked).map((b) => b.dataset.part);
    if (!parts.length) return;
    if (parts.includes("participants") && S.d.rounds.length && !confirm("Replace the participants? Earlier rounds keep their answers.")) return;
    if (parts.includes("access") && S.sug.access === "full" && S.d.theme.access !== "full"
      && !confirm("Switch to Full agent? Models can then write files in work/ and run commands (agy also with internet).")) return;
    await flushSave();
    S.d.theme = await api("POST", `/api/themes/${encodeURIComponent(S.slug)}/suggestion/apply`, { parts, answers: answers() });
    parts.forEach((p) => delete advTicks()[p]);  // applied now, so no longer ticked
    if (parts.includes("participants") || parts.includes("rounds")) {
      S.plan = null; delete S.dec.sugFor;
      // the prefilled note belongs to the plan before this one; a note the moderator typed stays
      if (!S.dec.noteTouched || !S.dec.note.trim()) { S.dec.note = ""; S.dec.noteTouched = false; delete S.dec.prefilledFor; }
    }
    await refresh(); renderSetup(); renderDecision();
  };
  $("#adv-drop").onclick = async () => {
    const lost = [S.sug?.edited?.length && "Your edits to it are lost.", (S.sug?.answers || []).some((a) => a.a) && "The advisor then forgets your answers too."].filter(Boolean);
    if (lost.length && !confirm(`Discard the suggestion? ${lost.join(" ")}`)) return;
    clearTimeout(S.sugT); S.sugPending = null; await sugQueue;
    await api("DELETE", `/api/themes/${encodeURIComponent(S.slug)}/suggestion`);
    S.advAnswers = null; await refresh(); renderSetup();
  };
}

function helpersCard(t) {
  const H = S.catalog.helper_defaults, cur = t.helpers || {};
  const sc = { ...H.scout, ...(cur.scout || {}) }, rv = { ...H.review, ...(cur.review || {}) };
  const mOpts = [...models("claude").map((m) => ({ older: m.older, id: `claude:${m.id}`, label: `${m.label} (claude CLI)${m.info ? ` · tokens: ${m.info.tokens_label}` : ""}` })),
    ...models("agy").filter((m) => !m.id.includes("orchestrator")).map((m) => ({ id: `agy:${m.id}`, label: `${m.label} (agy)${m.info ? ` · tokens: ${m.info.tokens_label}` : ""}` }))];
  const briefExists = S.d.files.some((f) => f.path === "context/brief.md");
  const slog = (t.scout_log || []).slice(-1)[0];
  const status = !sc.enabled ? "" : !briefExists ? (S.d.brief_stale ? "No brief yet: it is written before the next round." : "Not needed: the files are small enough to paste in full.")
    : S.d.brief_stale ? "Brief is out of date (files changed): it is rewritten before the next round." : "Brief is up to date.";
  return `<div class="card span2">
    <h2>Helpers <span class="muted" style="font-weight:400">· cheap models that work around the discussion</span></h2>
    <div class="helpers">
      <div>
        <label class="inline saver"><input type="checkbox" data-helper="scout.enabled" ${sc.enabled ? "checked" : ""}>
          <b>Scout</b> <span class="muted">(code / context reader)</span></label>
        <p class="muted">Before round 1, reads large context once with its tools and writes <span class="mono">context/brief.md</span> (pinned). The other participants read the brief instead of exploring the files every turn. Skipped when the files are small enough to paste.</p>
        <div class="row">
          <select data-helper="scout.model" style="max-width:300px">${mopts(mOpts, `${sc.backend}:${sc.model}`)}</select>
          <select data-helper="scout.effort">${opts(efforts(sc.backend, sc.model), sc.effort)}</select>
          <label class="inline">max <input type="number" class="num" data-helper="scout.max_words" min="200" step="100" value="${sc.max_words}"> words</label>
        </div>
        <label class="inline saver" style="margin-top:6px"><input type="checkbox" data-helper="scout.brief_only" ${sc.brief_only ? "checked" : ""}>
          Participants use only the brief (no file tools) <span class="muted">· cheapest; nobody, a Fact-checker included, can then check claims against the files</span></label>
        ${status ? `<p class="muted">${esc(status)}${slog ? ` Last brief: ${esc(slog.by)}, ${kt(slog.usage?.input_tokens)} in · ${kt(slog.usage?.output_tokens)} out.` : ""}</p>` : ""}
        <button id="scout-run" ${S.d.busy ? "disabled" : ""}>${briefExists ? "Rewrite brief now" : "Run scout now"}</button>
      </div>
      <div>
        <b>Round reviewer</b> <span class="muted">(one cheap call after each round)</span>
        <label class="inline saver" style="margin-top:6px"><input type="checkbox" data-helper="review.facilitator" ${rv.facilitator ? "checked" : ""}>
          Facilitator: keeps the list of agreements, open points and points that need outside input; asks up to 3 questions, which become the next round's note together with the open points. Can suggest a change to the panel, which you apply or ignore</label>
        <label class="inline saver"><input type="checkbox" data-helper="review.judge" ${rv.judge ? "checked" : ""}>
          Convergence judge: says whether another round would add anything</label>
        <label class="inline saver" style="padding-left:22px"><input type="checkbox" data-helper="review.stop_on_converge" ${rv.stop_on_converge ? "checked" : ""} ${rv.judge ? "" : "disabled"}>
          Stop a multi-round run early when converged</label>
        <div class="row">
          <select data-helper="review.model" style="max-width:300px">${mopts(mOpts, `${rv.backend}:${rv.model}`)}</select>
          <select data-helper="review.effort">${opts(efforts(rv.backend, rv.model), rv.effort)}</select>
        </div>
      </div>
    </div>
  </div>`;
}

// The last round stopped part-way (a limit, Stop, or the app was closed): go on from there, keeping its answers.
function resumeButtons(cls = "") {
  const c = S.d.resume; if (!c || S.d.busy) return "";
  const left = c.rounds_left, r = S.d.rounds.find((x) => x.n === c.n), names = c.steps.flat().map((id) => pname(r, id)).join(", ");
  return `<button class="primary ${cls}" data-resume="1" title="Runs only what is missing: ${esc(names)}. The answers already there are kept.">▶ Continue round ${c.n}${left ? ` + ${left} more` : ""}</button>
    ${left ? `<button data-resume="" title="Finish round ${c.n}, then pause">Only round ${c.n}</button>` : ""}`;
}
function resumeBox(r) {
  const c = S.d.resume; if (!c || S.d.busy || c.n !== r.n) return "";
  const todo = c.steps.map((step) => step.map((id) => esc(pname(r, id))).join(" ‖ ")).join(" → ");
  return `<div class="review resume-box"><div><b>This round isn't finished.</b> ${r.stopped_limit ? `${esc(r.stopped_limit)}. ` : ""}Still to answer: ${todo}.</div>
    <div class="muted">Continue asks only them and keeps the answers above. To go on before a limit resets, first give them another model in Setup.</div>
    <div class="row">${resumeButtons()}</div></div>`;
}
function wireResume(el) {
  el.querySelectorAll("[data-resume]").forEach((b) => b.onclick = async () => {
    el.querySelectorAll("[data-resume]").forEach((x) => { x.disabled = true; });
    try {
      await flushSave();
      await api("POST", `/api/themes/${encodeURIComponent(S.slug)}/resume`, { more: !!b.dataset.resume });
      S.tab = "discussion";
    } finally { await refresh(); renderAll(); }
    scrollToEnd();
  });
}

function reviewBox(r) {
  const v = r.review;
  if (!v && !r.stopped_early) return "";
  return `<div class="review">
    ${v && v.converged != null ? `<div><span class="badge ${v.converged ? "conv-yes" : "conv-no"}">${v.converged ? "converged" : "not converged"}</span> ${esc(v.reason || "")}</div>` : ""}
    ${v?.agreed ? `<div class="rv-sec"><b>Agreed</b>${md(v.agreed)}</div>` : ""}
    ${v?.open ? `<div class="rv-sec"><b>Open: the participants can still settle these</b>${md(v.open)}</div>` : ""}
    ${v?.minor ? `<div class="rv-sec"><b>Minor: would not change a conclusion</b>${md(v.minor)}</div>` : ""}
    ${v?.outside ? `<div class="rv-sec"><b>Needs input from outside: more rounds won't settle these</b>${md(v.outside)}</div>` : ""}
    ${v?.questions ? `<div class="rv-sec"><b>Questions for the next round</b>${md(v.questions)}</div>` : ""}
    ${r.stopped_early ? `<div class="warnline" style="padding:0">Stopped early: the judge found the discussion converged (${r.stopped_early} planned round${r.stopped_early > 1 ? "s" : ""} skipped).</div>` : ""}
    ${v ? `<div class="muted">Review by ${esc(v.by || "")} · ${tokText(v.usage || {})}</div>` : ""}
  </div>`;
}

// ----- discussion -----
function renderInstrPanel() {
  const el = $("#instr-panel"); if (!el) return;
  if (document.activeElement?.id === "instr-live") return;  // don't clobber while typing
  const v = S.d.theme.instructions || "";
  const open = el.querySelector("details")?.open ?? !S.d.rounds.length;
  el.innerHTML = `<details class="instr" ${open ? "open" : ""}>
    <summary><b>Chat instructions</b> <span class="muted">${v.trim() ? esc(v.trim().split("\n")[0].slice(0, 90)) + (v.length > 90 ? "…" : "") : "none: rules that apply to every turn"}</span></summary>
    <textarea id="instr-live" class="instr-input" rows="4" placeholder="Standing rules for every model, every turn.">${esc(v)}</textarea>
    <div class="muted">Saved automatically; used from the next turn on.</div></details>`;
  $("#instr-live").addEventListener("input", (e) => debounceSave({ instructions: e.target.value }));
}

const pname = (r, pid) => r.turns.find((t) => t.participant.id === pid)?.participant.name
  || S.d.theme.participants.find((p) => p.id === pid)?.name || "?";
function roundLabel(r) {
  if (!r.plan) return r.order;
  return r.plan.map((step) => step.map((pid) => pname(r, pid)).join(" ‖ ")).join(" → ");
}
function stagesOf(r, liveHere) {
  // [{k, items:[{turn}|{live}]}] in step order; old rounds have no stage numbers
  const m = new Map();
  r.turns.forEach((t, i) => {
    const k = t.stage || (r.order === "parallel" ? 1 : i + 1);
    if (!m.has(k)) m.set(k, []); m.get(k).push({ turn: t });
  });
  liveHere.forEach((l) => { const k = l.stage || 99; if (!m.has(k)) m.set(k, []); m.get(k).push({ live: l }); });
  return [...m.entries()].sort((a, b) => a[0] - b[0]).map(([k, items]) => ({ k, items }));
}

function renderDiscussion() {
  const tab = $("#tab-discussion");
  if (!$("#rounds-wrap")) tab.innerHTML = `<div id="instr-panel"></div><div id="rounds-wrap"></div>`;
  const el = $("#rounds-wrap"), keepBottom = isNearBottom();
  renderInstrPanel();
  const rounds = S.d.rounds, liveList = Object.values(S.live);
  if (!rounds.length && !liveList.length) {
    el.innerHTML = `<div class="empty"><h1>No rounds yet</h1><p>Check the setup, plan the round in the bar below, then press <b>Run</b>.</p></div>`;
    return;
  }
  const digestUpto = S.d.theme.digest_upto || 0;
  for (const l of liveList) {  // scrolled up in a live card: keep the place when the cards are drawn again
    const b = document.querySelector(`#live-${CSS.escape(l.turn_id)} .body`);
    if (b && b.scrollHeight - b.scrollTop - b.clientHeight >= 40) l.readAt = b.scrollTop;
  }
  el.innerHTML = `<div class="rounds">${rounds.map((r) => {
    const liveHere = liveList.filter((l) => l.round === r.n);
    const saved = new Set(r.turns.map((t) => t.id));
    for (const [id, t] of Object.entries(S.finished)) if (saved.has(id)) delete S.finished[id];
    const pending = Object.values(S.finished).filter((t) => t._round === r.n);
    // a continued round: the new answer takes the place of the failed one
    const again = new Set([...liveHere, ...pending].map((t) => t.participant.id));
    const stages = stagesOf({ ...r, turns: [...r.turns.filter((t) => !again.has(t.participant.id)), ...pending] }, liveHere);
    const showSteps = stages.length > 1 && stages.some((s) => s.items.length > 1);
    return `
    <section>
      <div class="round-head"><h3>Round ${r.n}</h3><span class="badge" title="Steps run in order; ‖ = in parallel">${esc(roundLabel(r))}</span>
        ${roundTotals(r)}
        ${r.n <= digestUpto ? `<span class="badge" title="Later prompts use the digest instead of this round">in digest</span>` : ""}
        ${r.files === "none" ? `<span class="badge" title="This round got only the topic and the discussion, no files">files left out</span>` : ""}
        <span class="sp"></span>
        ${r.n === rounds[rounds.length - 1].n && !S.d.busy ? `<button class="link" data-delround="${r.n}" title="Delete this round so you can re-run it">delete round</button>` : ""}
      </div>
      ${r.note ? `<div class="modnote"><b>${r.note_source === "facilitator" ? "Facilitator" : "Moderator"}:</b> ${r.note_source === "facilitator" ? md(r.note) : esc(r.note)}</div>` : ""}
      ${stages.map((s, i) => `
        ${showSteps ? `<div class="step-label">Step ${i + 1}${s.items.length > 1 ? " · in parallel" : ""}</div>` : ""}
        <div class="turns ${s.items.length > 1 ? "parallel" : ""}">${s.items.map((it) => it.turn ? turnCard(r, it.turn) : liveCard(it.live)).join("")}</div>`).join("")}
      ${resumeBox(r)}${reviewBox(r)}
    </section>`;
  }).join("")}
  ${liveList.filter((l) => l.round === 0).map((l) => `<section><div class="round-head"><h3>${esc(l.participant.name)}</h3></div><div class="turns">${liveCard(l)}</div></section>`).join("")}
  </div>`;
  liveList.forEach((l) => paintLive(l.turn_id));
  wireResume(el);
  el.querySelectorAll("[data-edit]").forEach((b) => b.onclick = () => editTurn(+b.dataset.r, b.dataset.edit));
  el.querySelectorAll("[data-drop]").forEach((b) => b.onclick = async () => {
    await api("PUT", `/api/themes/${encodeURIComponent(S.slug)}/rounds/${b.dataset.r}/turns/${b.dataset.drop}`, { dropped: b.dataset.v === "1" });
    await refresh(); renderDiscussion(); renderDecision();  // a dropped answer no longer needs to be continued
  });
  el.querySelectorAll("[data-more]").forEach((b) => b.onclick = () => { const body = b.closest(".turn").querySelector(".body"); body.classList.toggle("collapsed"); b.textContent = body.classList.contains("collapsed") ? "expand" : "collapse"; });
  el.querySelectorAll("[data-delround]").forEach((b) => b.onclick = async () => {
    if (!confirm(`Delete round ${b.dataset.delround}? Its transcript files are removed.`)) return;
    await api("DELETE", `/api/themes/${encodeURIComponent(S.slug)}/rounds/${b.dataset.delround}`);
    await refresh(); renderAll(); loadThemes();
  });
  if (keepBottom) scrollToEnd();
}

function head(p) {
  return `<span class="who">${esc(p.name)}</span><span class="badge">${esc(p.role_label || p.role)}</span>
    <span class="badge">${esc(modelLabel(p.backend, p.model))} · ${esc(p.effort)}</span>`;
}

function turnCard(r, t) {
  const p = t.participant, u = t.usage || {}, long = (t.text || "").length > 2500;
  const toks = tokText(u);
  const shared = t.file_changes_shared ?? r.order === "parallel";
  const fcLabel = (t.file_changes_reverted === false || S.d.theme.access === "full") ? (shared ? "Files changed in this step" : "Changed files") : "Reverted file changes";
  const fc = t.file_changes?.length ? `<div class="warnline">${fcLabel}: ${esc(t.file_changes.join(", "))}</div>` : "";
  const fcx = t.file_conflicts?.length ? `<div class="warnline">Another model changed the same file in this step; this answer's version was saved beside it: ${esc(t.file_conflicts.join(", "))}</div>` : "";
  return `
  <article class="turn ${p.backend} ${t.dropped ? "dropped" : ""}">
    <div class="turn-head">${head(p)}<span class="sp"></span>
      ${t.fallback ? `<span class="badge fallback" title="${esc(t.fallback.reason || "")}">via agy · ${esc(t.fallback.model)}</span>` : ""}
      ${t.prompt_via_file ? `<span class="badge" title="The prompt was over agy's 120 KB command-line limit, so agy read it from a file in parts: several times the input tokens. Pin fewer files for Gemini.">prompt via file</span>` : ""}
      ${t.text && t.error && !t.edited ? `<span class="badge cutoff" title="The answer stopped part-way: ${esc(t.error)}. Later prompts mark it as cut off.">cut off</span>` : ""}
      ${t.edited ? `<span class="badge" title="Edited by you">edited</span>` : ""}
      ${t.dropped ? `<span class="badge">dropped</span>` : ""}
    </div>
    ${t.tools?.length ? `<div class="tools" title="${esc(t.tools.join("\n"))}">⚙ ${t.tools.length} tool call${t.tools.length > 1 ? "s" : ""}</div>` : ""}
    ${t.error ? `<div class="err">⚠ ${t.text && !t.edited ? "Cut off: " : ""}${esc(t.error)}</div>` : ""}
    ${fc}${fcx}${t.work_not_merged ? `<div class="warnline">This turn failed, so its changes to work/ were not kept.</div>` : ""}${t.files_too_big?.length ? `<div class="warnline">Not copied back (over 50 MB): ${esc(t.files_too_big.join(", "))}</div>` : ""}${t.files_refused?.length ? `<div class="warnline">Refused (a .git folder in work/): ${esc(t.files_refused.join(", "))}</div>` : ""}
    <div class="body ${long ? "collapsed" : ""}">${md(t.text)}</div>
    <div class="turn-foot">
      <span>${toks}</span>${u.wall_s ? `<span>${u.wall_s}s</span>` : ""}
      ${t.prompt?.file ? `<a class="link" target="_blank" rel="noopener" href="/api/themes/${encodeURIComponent(S.slug)}/raw?path=${encodeURIComponent(t.prompt.file)}"
        title="The exact prompt this model got (~${t.prompt.approx_tokens} tokens):\n${esc(Object.entries(t.prompt.sections || {}).map(([k, v]) => `${k}: ~${v}`).join("\n"))}">prompt</a>` : ""}
      <span class="sp"></span>
      ${long ? `<button class="link" data-more>expand</button>` : ""}
      ${S.d.busy ? "" : `
        <button class="link" data-edit="${t.id}" data-r="${r.n}">edit</button>
        <button class="link" data-drop="${t.id}" data-r="${r.n}" data-v="${t.dropped ? 0 : 1}">${t.dropped ? "restore" : "drop"}</button>`}
    </div>
  </article>`;
}

function liveCard(l) {
  return `
  <article class="turn live ${l.participant.backend}" id="live-${l.turn_id}">
    <div class="turn-head">${head(l.participant)}<span class="sp"></span><span class="dot running"></span></div>
    <div class="tools"></div>
    <div class="body"><div class="waiting">thinking… ${sinceHtml(l)}</div></div>
  </article>`;
}

function editTurn(n, tid) {
  const t = S.d.rounds.find((r) => r.n === n).turns.find((x) => x.id === tid);
  const dlg = $("#edit-dialog");
  $("#edit-title").textContent = `Edit ${t.participant.name}, round ${n}`;
  dlg.querySelector("textarea").value = t.text;
  dlg.onclose = async () => {
    if (dlg.returnValue !== "ok") return;
    await api("PUT", `/api/themes/${encodeURIComponent(S.slug)}/rounds/${n}/turns/${tid}`, { text: dlg.querySelector("textarea").value });
    await refresh(); renderDiscussion(); renderDecision();
  };
  openDialog("#edit-dialog");
}

// ----- decision bar -----
// Where the discussion stands: the suggested plan, and what the Round reviewer found after the last round.
function standing(t, nR) {
  const v = S.d.rounds[nR - 1]?.review, planned = t.suggested_rounds?.length || 0, done = nR - (t.suggested_from || 0);
  const count = (s) => (s || "").split("\n").filter((l) => /^([-*•]|\d+[.)])\s/.test(l)).length;
  const pts = (n) => `${n} point${n === 1 ? "" : "s"}`;
  const out = [];
  if (planned && done >= 0) out.push(done < planned ? `Suggested plan: round ${done + 1} of ${planned} is next.`
    : `The suggested plan (${planned} round${planned === 1 ? "" : "s"}) is done${done > planned ? `, plus ${done - planned} more` : ""}.`);
  if (v) {
    const open = count(v.open), outside = count(v.outside);
    if (v.converged === true) out.push("The judge finds the discussion converged: another round will probably repeat it. You can write the result now.");
    else if (v.converged === false) out.push(`Not converged yet${open ? `: ${pts(open)} the participants can still settle` : ""}.`);
    else if (open) out.push(`${pts(open)} still open.`);
    if (outside) out.push(`${pts(outside)} need${outside === 1 ? "s" : ""} your input or data from outside: answer in the note if you can.`);
  }
  return out.length ? `<div class="dec-row muted" id="standing">${esc(out.join(" "))}</div>` : "";
}
// The Round reviewer's suggested change to the panel: shown until the next round, applied only on a click.
function changeBox(t, nR) {
  const c = S.d.rounds[nR - 1]?.review?.change; if (!c) return "";
  const seat = c.add || c.role, speaks = new Set(c.steps.flat());
  const out = t.participants.map((p) => p.name).filter((n) => !speaks.has(n));
  const what = [c.add && `Add <b>${esc(c.add.name)}</b> <span class="muted">(${esc(modelLabel(c.add.backend, c.add.model))} · ${esc(c.add.effort)})</span>`,
    c.role && `New role for <b>${esc(c.role.name)}</b>`].filter(Boolean).join("");
  return `<div class="dec-row change-box" id="change-box">
      <div class="row" style="gap:8px"><b class="grow">${c.applied ? "✓ Change applied" : "Suggested change for the next round"}</b>
        ${c.applied ? "" : `<button id="change-apply" title="Changes the participants and the round plan below; you can still edit both">Apply</button>`}</div>
      ${c.why ? `<div>${esc(c.why)}</div>` : ""}
      ${what ? `<div>${what}</div>` : ""}
      <div class="plan-preview">${roundPreview(c)}${out.length ? ` <span class="muted">· sits out: ${out.map(esc).join(", ")}</span>` : ""}</div>
      ${seat ? `<details><summary class="muted">Role prompt</summary><div class="muted">${esc(seat.role_prompt)}</div></details>` : ""}
    </div>`;
}
// What is typed or chosen in the Finish panel, per chat, until the document is made or the page is reloaded.
// Applying another setup suggestion brings its own template, writer and instruction (the file name stays).
const synthDrafts = {};
function synthDraft(t) {
  const d = synthDrafts[S.slug] ||= {}, hint = JSON.stringify(t.synth_hint || {});
  if (d.hint !== undefined && d.hint !== hint) { delete d.tpl; delete d.by; delete d.extra; }
  d.hint = hint;
  return d;
}
// Drawn again while you type: the cursor goes back where it was.
function renderDecision() {
  const a = document.activeElement, id = a && $("#decision").contains(a) && a.matches("textarea, input:not([type])") ? a.id : "";
  const at = id ? [a.selectionStart, a.selectionEnd, a.scrollTop] : null, slug = renderDecision.slug;
  renderDecision.slug = S.slug;
  drawDecision();
  const now = id && slug === S.slug && $(`#decision #${id}`);
  if (now) { now.focus({ preventScroll: true }); now.setSelectionRange(at[0], at[1]); now.scrollTop = at[2]; }
}
function drawDecision() {
  const el = $("#decision"), t = S.d.theme;
  if (S.d.busy) {
    el.innerHTML = `<div class="running-bar"><span class="dot running"></span><span class="grow" id="running-text">${esc(S.d.activity || "Running…")}</span>
      <button class="danger" id="stop">■ Stop</button></div>`;
    $("#stop").onclick = () => api("POST", `/api/themes/${encodeURIComponent(S.slug)}/cancel`);
    return;
  }
  const nR = S.d.rounds.length;
  ensurePlan();
  const ps = t.participants, nStepsMax = ps.length;
  // the applied setup suggestion has a plan for this round (its rounds count from when it was applied)
  const sAt = nR - (t.suggested_from || 0), sr = t.suggested_rounds?.[sAt];
  if (sr && S.dec.sugFor !== nR) {
    S.plan = {}; ps.forEach((p) => { S.plan[p.id] = 0; });
    sr.plan.forEach((step, k) => step.forEach((pid) => { if (pid in S.plan) S.plan[pid] = k + 1; }));
    if (!Object.values(S.plan).some((v) => v > 0)) { S.plan = null; ensurePlan(); }
    // rounds run together share one plan and note: stop before the first one that differs
    const same = (r) => !r || (JSON.stringify(r.plan) === JSON.stringify(sr.plan) && (r.note || "") === (sr.note || ""));
    if (sAt === 0 && t.suggested_pause) {
      let k = 1;
      while (k < t.suggested_pause && same(t.suggested_rounds[k])) k++;
      S.dec.rounds = k;
    }
  }
  const chg = S.d.rounds[nR - 1]?.review?.change;
  if (chg?.applied && S.dec.chgFor !== nR) {  // an applied change goes before the suggested plan, also after a reload
    S.dec.chgFor = nR;
    S.plan = Object.fromEntries(ps.map((p) => [p.id, chg.plan.findIndex((st) => st.includes(p.id)) + 1]));
  }
  const steps = planSteps();
  const newFiles = Object.entries(t.file_added || {}).filter(([, n]) => n === nR + 1).map(([p]) => p);
  const lastV = S.d.rounds[nR - 1]?.review;
  // once the judge says "converged" its questions stay in the review box: prefilling them would only prolong the discussion
  const lastQ = lastV && lastV.converged !== true && (lastV.next_note || (lastV.questions && "Facilitator's questions for this round:\n" + lastV.questions));
  // a plan applied after some rounds starts a new goal: the advisor had the last review, so its questions don't carry over
  const newGoal = sr && sAt === 0 && nR > 0;
  if (lastQ && !newGoal && !S.dec.noteTouched && !S.dec.note && S.dec.prefilledFor !== nR) {
    S.dec.note = lastQ;  // editable suggestion
    S.dec.prefilledFor = nR;
  }
  if (sr && S.dec.sugFor !== nR) {
    S.dec.sugFor = nR;
    if (sr.note && !S.dec.noteTouched) S.dec.note = `Goal of round ${nR + 1}: ${sr.note}` + (S.dec.note ? `\n\n${S.dec.note}` : "");
  }
  const synthOpts = [
    ...t.participants.map((p) => ({ id: `p:${p.id}`, label: `${p.name} (${modelLabel(p.backend, p.model)} · ${p.effort})` })),
    ...models("claude").map((m) => ({ older: m.older, id: `m:claude:${m.id}`, label: `${m.label} · high${m.info ? ` · tokens: ${m.info.tokens_label}` : ""}` })),
    ...models("agy").filter((m) => m.id.startsWith("gemini") && !m.id.includes("orchestrator")).map((m) => ({ id: `m:agy:${m.id}`, label: `${m.label} · high${m.info ? ` · tokens: ${m.info.tokens_label}` : ""}` })),
  ];
  const sel = (k) => { try { return localStorage.getItem(k) || ""; } catch { return ""; } };
  const hint = t.synth_hint || {}, hintP = hint.by && t.participants.find((p) => p.name.toLowerCase() === hint.by.toLowerCase());
  const hintBy = hintP ? `p:${hintP.id}` : "";
  const draft = synthDraft(t), byOk = synthOpts.some((o) => o.id === draft.by);
  const preview = steps.length ? steps.map((s, i) => `<span class="step"><b>${i + 1}</b> ${s.map((pid) => esc(ps.find((p) => p.id === pid).name)).join(" <span class=par>‖</span> ")}</span>`).join(`<span class="arrow">→</span>`) : `<span class="err">Nobody is in the plan.</span>`;
  if (S.decMin) {
    // minimized: one line with the plan, the estimate and Run
    el.classList.add("min");
    el.innerHTML = `
    <div class="dec-min">
      <b>${S.d.resume ? `Round ${nR} isn't finished` : nR ? `Next step after round ${nR}` : "Start the discussion"}</b>
      ${resumeButtons()}
      <div class="plan-preview">${preview}</div>
      ${chg && !chg.applied ? `<span class="badge conv-no" title="Show the bar to see it">change suggested</span>` : ""}
      <div id="estimate" class="estimate grow">${S.est?.html || ""}</div>
      <button class="${S.d.resume ? "" : "primary"}" id="run" ${steps.length ? "" : "disabled"} title="${S.d.resume ? `Leaves round ${nR} as it is and starts round ${nR + 1}. ` : ""}Run ${S.dec.rounds} round(s) with this plan${S.dec.note ? " and your note" : ""}">▶ Run ${S.dec.rounds > 1 ? `${S.dec.rounds} rounds` : S.d.resume ? `round ${nR + 1}` : ""}</button>
      <button class="link dec-toggle" id="dec-toggle" title="Show the full bar">▴ Show</button>
    </div>`;
    $("#dec-toggle").onclick = () => setDecMin(false);
    $("#run").onclick = runNow; wireResume(el);
    loadEstimate();
    return;
  }
  el.classList.remove("min");
  el.innerHTML = `
  <div class="dec">
    <div>
      <h4>${nR ? `Next step after round ${nR}` : "Start the discussion"}</h4>
      ${S.d.resume ? `<div class="dec-row row">${resumeButtons("big")}<span class="muted">Round ${nR} stopped part-way: finish it first, or plan round ${nR + 1} below.</span></div>` : ""}
      ${nR ? standing(t, nR) + changeBox(t, nR) : ""}
      <div class="dec-row">
        <div class="dec-label">Round plan</div>
        <div class="plan">
          ${ps.map((p) => `<label class="pchip ${p.backend}" title="Same step number = answer in parallel. Steps run in order; later steps see earlier answers.">
            ${esc(p.name)} <select data-stage="${p.id}">${opts([{ id: "0", label: "skip" }, ...Array.from({ length: nStepsMax }, (_, i) => ({ id: String(i + 1), label: `step ${i + 1}` }))], String(S.plan[p.id] ?? 0))}</select></label>`).join("")}
          <button class="link" id="plan-seq" title="Everyone in turn, in participant order">all in turn</button>
          <button class="link" id="plan-par" title="Everyone at the same time">all parallel</button>
        </div>
        <div class="plan-preview">${preview}</div>
      </div>
      <div class="dec-row"><div id="estimate" class="estimate">${S.est?.html || ""}</div></div>
      ${newFiles.length ? `<div class="dec-row muted">New for round ${nR + 1}: ${newFiles.map((p) => `<span class="mono">${esc(p)}</span>${t.pinned.includes(p) ? " (pinned)" : ""}`).join(", ")}</div>` : ""}
      <div class="dec-row">
        <div class="dec-label">Moderator note <span style="font-weight:400">(optional)</span></div>
        <textarea id="note" rows="3" placeholder="e.g. 'Focus on cost; Gemini, answer Claude's point 3 directly.'">${esc(S.dec.note)}</textarea>
      </div>
      <div class="dec-row row">
        <button class="${S.d.resume ? "" : "primary"} big" id="run" ${steps.length ? "" : "disabled"}>▶ Run</button>
        <input type="number" class="num" id="nrounds" min="1" max="20" value="${S.dec.rounds}" title="Rounds to run before pausing again">
        <span class="muted">round(s)</span>
        <select id="dec-files" title="Leaving the files out sends only the topic and the discussion so far: much cheaper for rounds that debate what was already said">
          <option value="all" ${S.dec.files !== "none" ? "selected" : ""}>with the files</option>
          <option value="none" ${S.dec.files === "none" ? "selected" : ""}>files left out</option></select>
        <span class="grow"></span>
        <button id="attach" title="Add files to context/ for the next round">📎 Add files</button>
        <label class="inline" title="Pinned files are pasted into every prompt"><input type="checkbox" id="attach-pin" ${S.dec.pin ? "checked" : ""}> pin</label>
        <input type="file" id="attach-in" multiple hidden>
        <button id="to-setup" title="Change models, roles or effort">Edit participants</button>
      </div>
    </div>
    <div>
      <h4>Finish or compress</h4>
      <div class="dec-label">Result and who writes it</div>
      <div class="row">
        <select id="tpl">${opts(Object.entries(S.catalog.templates).map(([k, v]) => ({ id: k, label: `${v.label} → ${v.file}` })), draft.tpl || hint.template || sel("ld.tpl"))}</select>
        <select id="synth-by" style="max-width:220px">${mopts(synthOpts, (byOk && draft.by) || hintBy || sel("ld.synth"), false)}</select>
      </div>
      <input id="synth-name" value="${esc(draft.name || "")}" style="margin-top:8px" maxlength="80" placeholder="File name (optional), e.g. report-after-round-${nR || 1}" title="Save under this name, so earlier documents are kept. Empty: the name shown above (replaced each time)">
      <textarea id="synth-extra" rows="5" style="margin-top:8px; resize: vertical; min-height: 96px" placeholder="Extra instruction for the synthesis (optional), e.g. 'Only the technical part, no cost estimates.'">${esc(draft.extra ?? hint.instruction ?? "")}</textarea>
      <div class="row" style="margin-top:12px">
        <button id="synth" ${nR ? "" : "disabled"}>✓ Synthesize &amp; finish</button>
        <button id="digest" ${nR >= 2 ? "" : "disabled"} title="Replace rounds 1..N in future prompts with a compressed digest, written by the model selected above">Compress rounds 1–</button>
        <input type="number" class="num" id="digest-upto" min="1" max="${nR}" value="${Math.max(1, nR - 1)}" title="Last round to include in the digest" ${nR >= 2 ? "" : "disabled"}>
        ${t.digest_upto ? `<button class="link" id="undigest">digest covers 1–${t.digest_upto} · remove</button>` : ""}
        ${t.status === "finished" ? `<span class="muted">Finished. Run again to continue.</span>` : ""}
      </div>
      ${nR ? `<h4 style="margin-top:18px">Continue with a new goal</h4>
      <textarea id="next-goal" rows="3" style="resize: vertical" maxlength="10000" placeholder="e.g. “Write the questions we must ask the client before we can quote, grouped by topic.”">${esc(t.next_goal || "")}</textarea>
      <div class="row" style="margin-top:8px"><button id="next-suggest" title="The setup advisor reads where the discussion is and suggests the next rounds for this goal. One call; nothing changes until you apply it on the Setup tab">✨ Suggest next rounds</button>
        ${!advStale() ? `<button class="link" id="next-open">open the suggestion</button>` : ""}</div>` : ""}
    </div>
    <button class="link dec-toggle corner" id="dec-toggle" title="Minimize this bar to one line">▾ Minimize</button>
  </div>`;
  // as tall as its text, up to the max-height in style.css; it only grows, so a size you dragged stays
  const note = $("#note"), fitNote = () => { if (note.scrollHeight > note.clientHeight) note.style.height = `${note.scrollHeight + 2}px`; };
  fitNote();
  note.oninput = () => { S.dec.note = note.value; S.dec.noteTouched = true; fitNote(); };
  $("#nrounds").oninput = (e) => { S.dec.rounds = Math.max(1, +e.target.value || 1); loadEstimate(); };
  $("#dec-files").onchange = (e) => { S.dec.files = e.target.value; loadEstimate(); };
  loadEstimate();
  $("#attach-pin").onchange = (e) => { S.dec.pin = e.target.checked; };
  $("#attach").onclick = () => $("#attach-in").click();
  $("#attach-in").onchange = (e) => upload(e.target.files, S.dec.pin);
  el.querySelectorAll("[data-stage]").forEach((s) => s.onchange = () => { S.plan[s.dataset.stage] = +s.value; renderDecision(); });
  $("#plan-seq").onclick = () => { ps.forEach((p, i) => S.plan[p.id] = i + 1); renderDecision(); };
  $("#plan-par").onclick = () => { ps.forEach((p) => S.plan[p.id] = 1); renderDecision(); };
  $("#run").onclick = runNow; wireResume(el);
  if ($("#change-apply")) $("#change-apply").onclick = async () => {
    const slug = S.slug;
    await flushSave();
    await api("POST", `/api/themes/${encodeURIComponent(slug)}/rounds/${S.d.rounds[nR - 1].n}/change`);
    if (S.slug !== slug) return;
    await refresh(); renderAll();
  };
  $("#dec-toggle").onclick = () => setDecMin(true);
  $("#to-setup").onclick = () => { S.tab = "setup"; renderAll(); };
  if ($("#next-goal")) {
    $("#next-goal").oninput = (e) => debounceSave({ next_goal: e.target.value });
    $("#next-suggest").onclick = async () => {
      if (!$("#next-goal").value.trim() && !confirm("No goal written. Ask the advisor to plan rounds that close what is still open?")) return;
      await flushSave();
      await api("POST", `/api/themes/${encodeURIComponent(S.slug)}/suggest`, { ...advisorSpec(), answers: null, fresh: true });
      S.tab = "setup"; await refresh(); renderAll();
    };
    if ($("#next-open")) $("#next-open").onclick = () => { S.tab = "setup"; renderAll(); };
  }
  $("#tpl").onchange = (e) => { draft.tpl = e.target.value; };
  $("#synth-by").onchange = (e) => { draft.by = e.target.value; };
  $("#synth-name").oninput = (e) => { draft.name = e.target.value; };
  $("#synth-extra").oninput = (e) => { draft.extra = e.target.value; };
  const spec = () => {
    const v = $("#synth-by").value;
    try { localStorage.setItem("ld.synth", v); localStorage.setItem("ld.tpl", $("#tpl").value); } catch {}
    if (v.startsWith("p:")) return { participant_id: v.slice(2) };
    const [, backend, model] = v.split(":"); const ef = efforts(backend, model);
    return { backend, model, effort: ef.includes("high") ? "high" : ef[ef.length - 1] };
  };
  $("#synth").onclick = async () => {
    const extra = $("#synth-extra").value, name = $("#synth-name").value.trim();
    const file = docName(name, S.catalog.templates[$("#tpl").value].file);
    const same = (S.d.outputs || []).find((o) => o.toLowerCase() === file.toLowerCase());
    if (same && !confirm(`${same} already exists. Replace it?\n\nTo keep it, Cancel and type another file name.`)) return;
    await api("POST", `/api/themes/${encodeURIComponent(S.slug)}/synthesize`, { template: $("#tpl").value, extra, name, ...spec() });
    delete draft.name; delete draft.extra;
    S.tab = "discussion"; await refresh(); renderAll(); scrollToEnd();
  };
  $("#digest").onclick = async () => {
    const upto = +$("#digest-upto").value;
    if (!upto || upto < 1 || upto > nR) return;
    await api("POST", `/api/themes/${encodeURIComponent(S.slug)}/digest`, { upto, ...spec() });
    await refresh(); renderAll();
  };
  if ($("#undigest")) $("#undigest").onclick = async () => { await api("DELETE", `/api/themes/${encodeURIComponent(S.slug)}/digest`); await refresh(); renderAll(); };
}

// Ask before a big run (more than RUN_CONFIRM_CALLS model calls).
const RUN_CONFIRM_CALLS = 20;
async function runNow() {
  const e = S.est?.data;
  if (!e && !confirm("The estimate for this run isn't ready yet, so its size is unknown. Run anyway?")) return;
  if (e && e.calls > RUN_CONFIRM_CALLS) {  // the warnings are already shown above the Run button
    const cl = claudeCallsText(e);
    const lines = [`This run makes ${e.calls} model calls (~${Math.round(e.input_tokens / 1000)}k input tokens).`];
    if (cl) lines.push(`Claude: ${cl}.`);
    const msg = [...lines, "", "Run it?"].join("\n");
    if (!confirm(msg)) return;
  }
  await flushSave();
  await api("POST", `/api/themes/${encodeURIComponent(S.slug)}/run`, { rounds: S.dec.rounds, plan: planSteps(), note: S.dec.note, files: S.dec.files || "all" });
  S.dec.note = ""; S.dec.noteTouched = false; S.dec.files = "all";  // files are left out per run, on purpose
  S.tab = "discussion"; await refresh(); renderAll(); scrollToEnd();
}

// The bottom bar can be minimized to one line; the choice is remembered.
function setDecMin(v) {
  S.decMin = v;
  try { localStorage.setItem("ld.decMin", v ? "1" : ""); } catch {}
  renderDecision();
}

// "6 × Opus 5.5 high, 2 × Haiku 5.5 medium": the Claude calls a run makes, by model and effort.
const claudeCallsText = (e) => (e.claude_calls || []).map((c) => `${c.calls} × ${modelLabel("claude", c.model).replace(/^Claude /, "")} ${c.effort}`).join(", ");

// Pre-run estimate under the round plan: calls, rough input tokens, Antigravity quota warnings.
function loadEstimate() {
  const t = S.d.theme, steps = planSteps();
  const body = { rounds: S.dec.rounds, plan: steps, files: S.dec.files || "all" };
  // everything the server-side estimate depends on: a stale number is worse than none
  const key = JSON.stringify([S.slug, body, S.d.rounds.length, t.participants, t.access, t.token_savers, t.helpers,
    t.claude_fallback, t.fallback_max_used, t.web_search, t.pinned, t.brief, t.instructions, t.digest_upto,
    S.d.files.map((f) => [f.path, f.size]), S.d.project?.pinned, S.d.project?.instructions,
    S.d.rounds.map((r) => r.turns.map((x) => [x.dropped ? 1 : 0, (x.text || "").length]))]);
  if (S.est?.key === key) return;
  S.est = { key, html: S.est?.html || "" };
  clearTimeout(S.estT);
  if (!steps.length) { S.est.html = ""; const el = $("#estimate"); if (el) el.innerHTML = ""; return; }
  const slug = S.slug;
  S.estT = setTimeout(async () => {
    if (S.slug !== slug) return;  // the chat was left meanwhile
    let e;
    const fail = () => { if (S.est.key !== key) return; S.est.html = `<span class="muted">Estimate unavailable</span>`; const el = $("#estimate"); if (el) el.innerHTML = S.est.html; };
    try {
      const r = await fetch(`/api/themes/${encodeURIComponent(S.slug)}/estimate`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      if (!r.ok) return fail(); e = await r.json();
    } catch { return fail(); }
    if (S.est.key !== key) return;  // plan changed meanwhile
    S.est.data = e;
    const k = (n) => n >= 1000 ? `${Math.round(n / 1000)}k` : String(n);
    const parts = Object.entries(e.by_backend).filter(([, v]) => v).map(([b, v]) => `${b === "agy" ? "agy" : "Claude"} ~${k(v)}`);
    const tip = e.per_participant.map((p) => `${p.name}: ~${k(p.tokens)}`).join("\n") + `\nAverage answer so far: ~${e.avg_answer_tokens} tokens`;
    const extra = [e.helpers.length ? `incl. ${e.helpers.join(", ")}` : "",
      e.read_tokens ? `~${k(e.read_tokens)} of it reading files with tools (rough)` : "",
      !e.quota_ok && (e.by_backend.agy || S.d.theme.claude_fallback !== false) ? "Antigravity quota unknown" : ""].filter(Boolean).join(" · ");
    const cl = claudeCallsText(e);
    S.est.html = `<span title="${esc(tip)}">Estimate: ${e.calls} call${e.calls === 1 ? "" : "s"}${cl ? ` (Claude: ${esc(cl)})` : ""} · ~${k(e.input_tokens)} input tokens (${parts.join(", ")})${extra ? ` · ${esc(extra)}` : ""}</span>` +
      e.warnings.map((w) => `<div class="warnline">⚠ ${esc(w)}</div>`).join("") +
      (e.notes || []).map((w) => `<div class="muted">${esc(w)}</div>`).join("");
    const el = $("#estimate"); if (el) el.innerHTML = S.est.html;
  }, 300);
}

// Round plan: S.plan maps participant id -> step number (0 = skip this round).
function ensurePlan() {
  const ps = S.d.theme.participants;
  if (!S.plan) {
    const saved = S.d.theme.round_plan || [];
    S.plan = {};
    ps.forEach((p, i) => {
      const k = saved.findIndex((step) => step.includes(p.id));
      if (k >= 0) S.plan[p.id] = k + 1;
      else if (!saved.length) S.plan[p.id] = i + 1;  // no saved plan: everyone in turn
    });
  }
  for (const id of Object.keys(S.plan)) if (!ps.some((p) => p.id === id)) delete S.plan[id];
  // participants new to the plan (added, or from a preset) speak after everyone else
  ps.forEach((p) => { if (!(p.id in S.plan)) S.plan[p.id] = Math.max(0, ...Object.values(S.plan)) + 1; });
}
function planSteps() {
  const ps = S.d.theme.participants, by = new Map();
  ps.forEach((p) => { const k = S.plan[p.id]; if (k > 0) { if (!by.has(k)) by.set(k, []); by.get(k).push(p.id); } });
  return [...by.entries()].sort((a, b) => a[0] - b[0]).map(([, ids]) => ids);
}

async function flushSave() {
  const sent = await Promise.allSettled([flushChatSave(), flushSugSave()]);  // one failing doesn't stop the other
  const bad = sent.find((r) => r.status === "rejected"); if (bad) throw bad.reason;
}
async function flushChatSave() {
  const p = S.pending; if (!p) return onItsWay.chat;  // nothing waiting; one may still be on its way
  S.pending = null; clearTimeout(S.saveT);
  try { await save(p.patch, p.slug); }
  catch (e) {  // keep the edit: the next change, or leaving the page, sends it again
    if (!S.pending || S.pending.slug === p.slug) S.pending = { slug: p.slug, patch: { ...p.patch, ...S.pending?.patch } };
    throw e;
  }
}
// Before leaving a chat or project page: send pending edits. Returns false to stay on the page,
// when an edit couldn't be saved and the user doesn't want to lose it.
async function flushAll() {
  const sent = await Promise.allSettled([flushSave(), flushProjectSave()]);  // one failing doesn't stop the other
  if (sent.every((r) => r.status === "fulfilled")) return true;
  if (!document.getElementById("signin") && !confirm("Your last edit couldn't be saved. Leave this page and lose it?")) return false;
  clearTimeout(S.saveT); S.pending = null;
  clearTimeout(S.sugT); S.sugPending = null;
  if (pendingSave) { clearTimeout(pendingSave.timer); pendingSave = null; }
  return true;
}

// ----- outputs -----
// the same file name the server makes of a typed name (themes.py:output_name), to warn before replacing
function docName(wanted, dflt) {
  const stem = wanted.trim().replace(/\.md$/i, "").replace(/[^\p{L}\p{N}_.-]+/gu, "-").replace(/^[-._]+|[-._]+$/g, "").slice(0, 80).replace(/[-._]+$/, "");
  return stem ? `${stem}.md` : dflt;
}
const HISTORY = "rounds/discussion.md", roundDoc = (n) => `rounds/round-${String(n).padStart(2, "0")}.md`;
const DELETED = "__deleted__";  // the "Deleted (n)" entry of the document list: no file name starts with "_"
// the list on the left: groups (click a group to see only its cards) and their documents
const GROUPS = { "@reports": "Reports", "@history": "History", "@other": "Other" };
// collapsed cards, per chat, kept in this browser
const foldKey = () => `ld.fold.${S.slug}`;
const folded = () => { try { return new Set(JSON.parse(localStorage.getItem(foldKey()) || "[]")); } catch { return new Set(); } };
function setFolded(names, on) {
  const f = folded(); names.forEach((n) => on ? f.add(n) : f.delete(n));
  try { localStorage.setItem(foldKey(), JSON.stringify([...f])); } catch {}
}
// Download a zip that the server builds while it reports each finished PDF (main.py:_zip_response). The progress
// is kept in S.zipJob and painted on the buttons that are on the page now: the tab may be drawn again meanwhile.
const ZIP_BTNS = ["#zip-go", "#docs-pdf"];
async function saveZip(url, body, filename) {
  if (S.zipJob) return;
  const show = (text) => { S.zipJob = text; ZIP_BTNS.forEach((s) => { const b = $(s); if (b) { b.disabled = true; b.textContent = text; } }); };
  show("packing…");
  try {
    const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...body, progress: true }) });
    if (!r.ok) { const j = await r.json().catch(() => ({})); throw new Error(typeof j.detail === "string" ? j.detail : r.statusText); }
    const reader = r.body.getReader(), dec = new TextDecoder();
    let buf = new Uint8Array(0), size = null, parts = [], got = 0;
    for (;;) {
      const { value, done: end } = await reader.read();
      if (end) break;
      if (size !== null) { parts.push(value); got += value.length; continue; }
      const both = new Uint8Array(buf.length + value.length); both.set(buf); both.set(value, buf.length); buf = both;
      for (let i; size === null && (i = buf.indexOf(10)) >= 0;) {  // one JSON line at a time, then the zip
        const m = JSON.parse(dec.decode(buf.subarray(0, i))); buf = buf.slice(i + 1);
        if (m.error) throw new Error(m.error);
        if (m.size !== undefined) { size = m.size; parts = [buf]; got = buf.length; }
        else show(m.done < m.total ? `rendering PDFs: ${m.done} of ${m.total} done…` : "packing…");
      }
    }
    if (size === null || got !== size) throw new Error("the download was cut off");
    const u = URL.createObjectURL(new Blob(parts, { type: "application/zip" })), a = document.createElement("a");
    a.href = u; a.download = filename; a.click();
    setTimeout(() => URL.revokeObjectURL(u), 5000);
  } catch (e) { alert(`Saving the zip failed: ${e.message}`); }
  finally { S.zipJob = null; S.zipSync?.(); }
}
async function renderOutputs() {
  const el = $("#tab-outputs"), slug = S.slug, by = S.d.theme.outputs_by || {};
  const gone = S.d.deleted_outputs || [];
  const off = S.d.busy ? "disabled" : "";
  const reports = [...(S.d.outputs || [])];  // newest first, from the folder
  const history = S.d.rounds.length ? [HISTORY, ...[...S.d.rounds].reverse().map((r) => roundDoc(r.n))] : [];
  const other = S.d.has_digest ? ["rounds/digest.md"] : [];
  const all = [...reports, ...history, ...other];
  if (!all.length && !gone.length) {
    el.innerHTML = `<div class="empty"><h1>No outputs yet</h1><p>Use <b>Synthesize &amp; finish</b> to write summary.md, decision.md or action-items.md into the chat folder.</p>
      <p class="mono">${esc(S.d.path)}</p></div>`;
    return;
  }
  const members = { "@reports": reports, "@history": history, "@other": other };
  let sel = S.outSel;
  if (sel && !(sel in GROUPS) && sel !== DELETED && !all.includes(sel)) sel = null;
  if (sel === DELETED && !gone.length) sel = null;
  if (sel in GROUPS && !members[sel].length && !(sel === "@other" && gone.length)) sel = null;
  S.outSel = sel;
  const one = !!sel && !(sel in GROUPS) && sel !== DELETED;
  const want = sel === null ? all : sel in GROUPS ? members[sel] : one ? [sel] : [];
  const docs = (await Promise.all(want.map((n) => fetch(`/api/themes/${encodeURIComponent(slug)}/outputs/${n}`).then((r) => r.ok ? r.json() : null)))).filter(Boolean);
  if (slug !== S.slug) return;  // another chat was opened meanwhile
  const shown = docs;
  const isHist = (n) => history.includes(n), isReport = (n) => reports.includes(n);
  const title = (n) => n === HISTORY ? "Whole discussion" : isHist(n) ? n.replace(/^rounds\/round-0*(\d+)\.md$/, "Round $1") : n === "rounds/digest.md" ? "Digest" : n;
  const sub = (n) => {
    if (n === HISTORY) return `${S.d.rounds.length} round${S.d.rounds.length === 1 ? "" : "s"}`;
    if (isHist(n)) { const r = S.d.rounds.find((x) => roundDoc(x.n) === n); return r ? roundLabel(r) : ""; }
    if (n === "rounds/digest.md") return "older rounds, compressed";
    const w = by[n]; return w ? `${w.after_round ? `after round ${w.after_round} · ` : ""}${w.at.slice(0, 16)}` : "";
  };
  const meta = (n) => { const w = by[n]; return w ? `${w.after_round ? `after round ${w.after_round} · ` : ""}${esc(modelLabel(w.backend, w.model))} · ${esc(w.effort)} · ${esc(w.at.slice(0, 16))}` : esc(sub(n)); };
  const navItem = (id, label, s2, cls = "") => `<button class="out-item ${cls} ${sel === id ? "active" : ""}" data-outsel="${esc(id ?? "")}"><span class="${cls ? "" : "mono"}">${esc(label)}</span>${s2 ? `<span class="muted">${esc(s2)}</span>` : ""}</button>`;
  const group = (g, items) => items.length || (g === "@other" && gone.length)
    ? navItem(g, `${GROUPS[g]} (${items.length + (g === "@other" ? gone.length : 0)})`, "", "out-group-item") + items.map((n) => navItem(n, title(n), sub(n))).join("")
      + (g === "@other" && gone.length ? navItem(DELETED, `Deleted (${gone.length})`) : "")
    : "";
  const nav = `<nav class="out-nav" aria-label="Documents">
      ${navItem(null, `All documents (${all.length})`, "", "out-group-item")}
      ${group("@reports", reports)}${group("@history", history)}${group("@other", other)}
    </nav>`;
  const deleted = gone.length ? `<details class="card deleted-docs"><summary><b>Deleted documents</b> <span class="muted">(${gone.length})</span></summary>
      <div class="row deleted-bulk"><label class="inline"><input type="checkbox" id="del-all" ${off}> select all</label><span class="grow"></span>
        <button class="link" id="del-restore" disabled>↺ restore selected</button>
        <button class="link danger" id="del-purge" disabled>✕ delete selected forever</button></div>
      ${gone.map((x) => `<div class="row"><input type="checkbox" data-pick="${esc(x.file)}" data-name="${esc(x.name)}" aria-label="Select ${esc(x.name)}" ${off}><span class="mono grow">${esc(x.name)}</span><span class="muted">deleted ${esc(x.at)}</span>
        <button class="link" data-restore="${esc(x.file)}" ${off}>↺ restore</button>
        <button class="link danger" data-purge="${esc(x.file)}" data-name="${esc(x.name)}" ${off} title="Erase it for good: it can't be restored afterwards">✕ delete forever</button></div>`).join("")}</details>` : "";
  // a card of the same size for every document; the one chosen in the list is shown whole
  const fold = folded();
  const card = (d) => `<div class="card out-card ${isHist(d.name) ? "history" : ""} ${fold.has(d.name) ? "folded" : ""}" data-out="${esc(d.name)}">
      <div class="out-head"><button class="link icon fold" data-fold="${esc(d.name)}" aria-expanded="${!fold.has(d.name)}" title="${fold.has(d.name) ? "Expand" : "Collapse"}">${fold.has(d.name) ? "▸" : "▾"}</button><input type="checkbox" class="doc-pick" data-docpick="${esc(d.name)}" aria-label="Select ${esc(title(d.name))}">
        <button class="link out-open ${isReport(d.name) ? "mono" : ""}" data-outsel="${esc(d.name)}" title="Read it on its own">${esc(title(d.name))}</button><span class="grow"></span>
        <button class="link icon" data-mdsave="${esc(d.name)}" title="Save as Markdown (.md)">Ⓜ</button>
        <button class="link icon" data-pdf="${esc(d.name)}" title="Save as PDF">⤓</button>
        <button class="link icon" data-copy="${esc(d.name)}" title="Copy markdown">⧉</button>
        ${isReport(d.name) ? `<button class="link icon danger" data-deldoc="${esc(d.name)}" ${off} title="Delete this document and its PDF">🗑</button>` : ""}</div>
      <div class="muted out-meta">${meta(d.name)}</div>
      <div class="body">${md(d.text)}</div></div>`;
  const whole = (d) => `<div class="card ${isHist(d.name) ? "history" : ""}" data-out="${esc(d.name)}"><div class="row out-whole-head"><h2 class="grow ${isReport(d.name) ? "mono" : ""}">${esc(title(d.name))}</h2>
      <span class="muted">${meta(d.name)}</span>
      <button class="link" data-mdsave="${esc(d.name)}">⤓ save as Markdown</button>
      <button class="link" data-pdf="${esc(d.name)}">⤓ save as PDF</button>
      <button class="link" data-copy="${esc(d.name)}">copy markdown</button>
      ${isReport(d.name) ? `<button class="link danger" data-deldoc="${esc(d.name)}" ${off} title="Delete this document and its PDF">🗑 delete</button>` : ""}</div><div class="body">${md(d.text)}</div></div>`;
  const section = (g) => {
    const ds = docs.filter((d) => members[g].includes(d.name));
    const dl = g === "@other" ? deleted : "";
    if (!ds.length && !dl) return "";
    const bulk = g === "@reports" && ds.length > 1 ? `<div class="row docs-bulk"><label class="inline"><input type="checkbox" id="docs-all" ${off}> select all</label>
      <span class="grow"></span><button class="link" id="docs-pdf" disabled>⤓ save selected as PDF</button>
      <button class="link danger" id="docs-del" disabled>🗑 delete selected</button></div>` : "";
    const folds = ds.length > 1 ? `<span class="out-folds"><button class="link" data-foldall="${g}" data-v="1">collapse all</button><button class="link" data-foldall="${g}" data-v="0">expand all</button></span>` : "";
    return `<section class="out-section"><div class="out-group-row">${sel === g ? "" : `<h3 class="out-group"><button class="link" data-outsel="${g}">${GROUPS[g]}</button></h3>`}<span class="grow"></span>${folds}</div>${bulk}
      ${ds.length ? `<div class="out-grid">${ds.map(card).join("")}</div>` : ""}${dl}</section>`;
  };
  const zfmt = (() => { try { return localStorage.getItem("ld.zipfmt") || "md,pdf"; } catch { return "md,pdf"; } })();
  const zipBar = !one && sel !== DELETED && docs.length ? `<details class="zip-menu" id="zip-menu" ${S.zipOpen ? "open" : ""}>
      <summary title="Save documents as one zip, with folders reports/, history/ and other/">⤓ Save as zip</summary>
      <div class="zip-pop"><label class="inline"><input type="checkbox" id="zip-all"> select all</label>
        <select id="zip-fmt" aria-label="Files in the zip">${opts([{ id: "md,pdf", label: "Markdown + PDF" }, { id: "md", label: "Markdown" }, { id: "pdf", label: "PDF" }], zfmt)}</select>
        <button id="zip-go" class="primary">⤓ all (${docs.length})</button>
        <span class="muted">Tick cards to save only those.</span></div></details>` : "";
  const body = one ? docs.map(whole).join("") : sel === DELETED ? deleted
    : zipBar + (sel ? [sel] : Object.keys(GROUPS)).map(section).join("");
  el.innerHTML = `<div class="outputs-layout">${nav}<div class="outputs ${one ? "one" : ""}">
    <p class="muted">Folder: <span class="mono">${esc(S.d.path)}</span> · transcripts in <span class="mono">rounds/round-NN.md</span></p>
    ${sel in GROUPS ? `<h3 class="out-group">${GROUPS[sel]}</h3>` : ""}
    ${body}
  </div></div>`;
  el.querySelectorAll("[data-fold]").forEach((b) => b.onclick = () => {
    const c = b.closest(".out-card"), on = !c.classList.contains("folded");
    setFolded([b.dataset.fold], on); c.classList.toggle("folded", on);
    b.textContent = on ? "▸" : "▾"; b.title = on ? "Expand" : "Collapse"; b.setAttribute("aria-expanded", String(!on));
  });
  el.querySelectorAll("[data-foldall]").forEach((b) => b.onclick = () => {
    setFolded(members[b.dataset.foldall], b.dataset.v === "1"); renderOutputs();
  });
  el.querySelectorAll("[data-outsel]").forEach((b) => b.onclick = () => {
    S.outSel = b.dataset.outsel || null; renderOutputs();
    el.scrollTop = 0;
  });
  if (sel === DELETED || sel === "@other") { const det = el.querySelector(".deleted-docs"); if (det && sel === DELETED) det.open = true; }
  el.querySelectorAll("[data-restore]").forEach((b) => b.onclick = async () => {
    const slug = S.slug;
    const r = await api("POST", `/api/themes/${encodeURIComponent(slug)}/outputs-restore`, { file: b.dataset.restore });
    if (S.slug !== slug) return;
    S.outSel = r.name; await refresh(); await renderOutputs();
    if (!r.name.endsWith(b.dataset.restore.slice(16))) alert(`A document with that name exists, so it was restored as ${r.name}.`);
  });
  // the selection: select all, then restore or erase the ticked ones one after another
  const picks = () => [...el.querySelectorAll("[data-pick]")], picked = () => picks().filter((c) => c.checked);
  const syncPicks = () => {
    const n = picked().length, all = $("#del-all"); if (!all) return;
    all.checked = n > 0 && n === picks().length; all.indeterminate = n > 0 && n < picks().length;
    $("#del-restore").disabled = $("#del-purge").disabled = !n || S.d.busy;
    $("#del-restore").textContent = `↺ restore selected${n ? ` (${n})` : ""}`;
    $("#del-purge").textContent = `✕ delete selected forever${n ? ` (${n})` : ""}`;
  };
  picks().forEach((c) => c.onchange = syncPicks);
  if ($("#del-all")) $("#del-all").onchange = (e) => { picks().forEach((c) => { c.checked = e.target.checked; }); syncPicks(); };
  const bulk = async (what) => {
    const slug = S.slug, sel = picked(), renamed = [];
    if (what === "purge" && !confirm(`Delete ${sel.length === 1 ? sel[0].dataset.name : `these ${sel.length} documents`} for good?\n\n${sel.map((c) => c.dataset.name).join("\n")}\n\nThey and their PDFs are erased from the disk. This can't be undone.`)) return;
    try {
      for (const c of sel) {
        const r = await api("POST", `/api/themes/${encodeURIComponent(slug)}/outputs-${what}`, { file: c.dataset.pick });
        if (what === "restore" && r.name !== c.dataset.name) renamed.push(`${c.dataset.name} → ${r.name}`);
      }
    } finally {
      if (S.slug === slug) {
        await refresh(); await renderOutputs();
        const det = document.querySelector(".deleted-docs"); if (det) det.open = true;
        if (renamed.length) alert(`These names were taken, so they were restored as:\n${renamed.join("\n")}`);
      }
    }
  };
  if ($("#del-restore")) $("#del-restore").onclick = () => bulk("restore");
  if ($("#del-purge")) $("#del-purge").onclick = () => bulk("purge");
  el.querySelectorAll("[data-purge]").forEach((b) => b.onclick = async () => {
    const slug = S.slug;
    if (!confirm(`Delete ${b.dataset.name} for good?\n\nIt and its PDF are erased from the disk. This can't be undone.`)) return;
    await api("POST", `/api/themes/${encodeURIComponent(slug)}/outputs-purge`, { file: b.dataset.purge });
    if (S.slug !== slug) return;
    await refresh(); await renderOutputs();
    const det = document.querySelector(".deleted-docs"); if (det) det.open = true;  // keep the list open for the next one
  });
  el.querySelectorAll("[data-pdf]").forEach((b) => b.onclick = async () => {
    b.disabled = true; b.textContent = "rendering…";
    try {
      const r = await fetch(`/api/themes/${encodeURIComponent(S.slug)}/pdf?name=${encodeURIComponent(b.dataset.pdf)}`);
      if (!r.ok) { const j = await r.json().catch(() => ({})); alert(j.detail || r.statusText); return; }
      const url = URL.createObjectURL(await r.blob()), a = document.createElement("a");
      a.href = url; a.download = `${S.slug}-${b.dataset.pdf.replace(/\.md$/, "")}.pdf`; a.click();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
      b.textContent = `✓ saved (${b.dataset.pdf.replace(/\.md$/, ".pdf")} in chat folder)`;
    } finally { b.disabled = false; }
  });
  // reports: select all, then delete the ticked ones (they go to Deleted documents, so it can be undone)
  // every card has a tick box: the zip takes any of them; save as PDF and delete only the reports
  const anyPicks = () => [...el.querySelectorAll("[data-docpick]")], anyPicked = () => anyPicks().filter((c) => c.checked);
  const docPicks = () => anyPicks().filter((c) => isReport(c.dataset.docpick)), docPicked = () => docPicks().filter((c) => c.checked);
  const syncZip = () => {
    const za = $("#zip-all"); if (!za) return;
    const n = anyPicked().length, tot = anyPicks().length;
    za.checked = n > 0 && n === tot; za.indeterminate = n > 0 && n < tot;
    $("#zip-go").disabled = !!S.zipJob;
    $("#zip-go").textContent = S.zipJob || (n ? `⤓ selected (${n})` : `⤓ all (${tot})`);
  };
  const syncDocs = () => {
    syncZip();
    const n = docPicked().length, all = $("#docs-all"); if (!all) return;
    all.checked = n > 0 && n === docPicks().length; all.indeterminate = n > 0 && n < docPicks().length;
    $("#docs-del").disabled = !n || S.d.busy; $("#docs-del").textContent = `🗑 delete selected${n ? ` (${n})` : ""}`;
    $("#docs-pdf").disabled = !n || !!S.zipJob; $("#docs-pdf").textContent = S.zipJob || `⤓ save selected as PDF${n ? ` (${n})` : ""}`;
  };
  anyPicks().forEach((c) => c.onchange = syncDocs);
  if ($("#zip-menu")) $("#zip-menu").ontoggle = (e) => { S.zipOpen = e.target.open; };
  if ($("#zip-all")) $("#zip-all").onchange = (e) => { anyPicks().forEach((c) => { c.checked = e.target.checked; }); syncDocs(); };
  if ($("#zip-fmt")) $("#zip-fmt").onchange = (e) => { try { localStorage.setItem("ld.zipfmt", e.target.value); } catch {} };
  if ($("#zip-go")) $("#zip-go").onclick = async () => {
    const slug = S.slug, picked = anyPicked();
    const names = (picked.length ? picked : anyPicks()).map((c) => c.dataset.docpick);
    const formats = $("#zip-fmt").value.split(",");
    await saveZip(`/api/themes/${encodeURIComponent(slug)}/archive`, { names, formats }, `${slug}-documents.zip`);
  };
  S.zipSync = syncDocs;
  syncDocs();
  if ($("#docs-all")) $("#docs-all").onchange = (e) => { docPicks().forEach((c) => { c.checked = e.target.checked; }); syncDocs(); };
  if ($("#docs-pdf")) $("#docs-pdf").onclick = async () => {
    const b = $("#docs-pdf"), names = docPicked().map((c) => c.dataset.docpick), slug = S.slug;
    // several: one zip, since browsers block many downloads at once
    if (names.length > 1) return saveZip(`/api/themes/${encodeURIComponent(slug)}/pdfs`, { names }, `${slug}-pdfs.zip`);
    b.disabled = true; b.textContent = "rendering…";
    try {
      const r = await fetch(`/api/themes/${encodeURIComponent(slug)}/pdf?name=${encodeURIComponent(names[0])}`);
      if (!r.ok) { const j = await r.json().catch(() => ({})); alert(j.detail || r.statusText); return; }
      const url = URL.createObjectURL(await r.blob()), a = document.createElement("a");
      a.href = url; a.download = `${slug}-${names[0].replace(/\.md$/, "")}.pdf`; a.click();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
    } finally { if (S.slug === slug) syncDocs(); }
  };
  if ($("#docs-del")) $("#docs-del").onclick = async () => {
    const slug = S.slug, names = docPicked().map((c) => c.dataset.docpick);
    if (!confirm(`Delete ${names.length === 1 ? names[0] : `these ${names.length} documents`} (and their PDFs)?\n\n${names.join("\n")}\n\nYou can restore them from “Deleted documents” at the bottom of this tab.`)) return;
    try {
      for (const n of names) await api("DELETE", `/api/themes/${encodeURIComponent(slug)}/outputs/${encodeURIComponent(n)}`);
    } finally { if (S.slug === slug) { await refresh(); renderOutputs(); } }
  };
  el.querySelectorAll("[data-deldoc]").forEach((b) => b.onclick = async () => {
    const name = b.dataset.deldoc, slug = S.slug;
    if (!confirm(`Delete ${name} (and its PDF, if saved)?\n\nYou can restore it from “Deleted documents” at the bottom of this tab.`)) return;
    await api("DELETE", `/api/themes/${encodeURIComponent(slug)}/outputs/${encodeURIComponent(name)}`);
    if (S.slug !== slug) return;
    await refresh(); renderOutputs();
  });
  // the text as shown, saved by the browser (rounds/round-01.md -> <chat>-round-01.md)
  el.querySelectorAll("[data-mdsave]").forEach((b) => b.onclick = () => {
    const d = shown.find((x) => x && x.name === b.dataset.mdsave); if (!d) return;
    const url = URL.createObjectURL(new Blob([d.text], { type: "text/markdown;charset=utf-8" })), a = document.createElement("a");
    a.href = url; a.download = `${S.slug}-${d.name.split("/").pop()}`; a.click();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
  });
  el.querySelectorAll("[data-copy]").forEach((b) => b.onclick = () => {
    const d = shown.find((x) => x && x.name === b.dataset.copy); navigator.clipboard.writeText(d.text); b.textContent = "copied";
  });
}

// ----- delete chat -----
$("#delete-chat").onclick = () => {
  if (!S.d) return;
  const t = S.d.theme, n = S.d.rounds.length;
  $("#delete-text").innerHTML = `“<b>${esc(t.title)}</b>” with ${n} round${n === 1 ? "" : "s"}, its context files and outputs.` +
    (S.d.busy ? `<br><span class="err">A round is running: stop it first.</span>` : "");
  $("#delete-dialog").querySelector('button[value="ok"]').disabled = S.d.busy;
  openDialog("#delete-dialog");
};
$("#delete-dialog").addEventListener("close", async () => {
  if ($("#delete-dialog").returnValue !== "ok" || !S.slug) return;
  if (S.pending?.slug === S.slug) { clearTimeout(S.saveT); S.pending = null; }  // the chat is going away
  await api("DELETE", `/api/themes/${encodeURIComponent(S.slug)}`);
  if (S.es) { S.es.close(); S.es = null; }
  S.slug = null; S.d = null; S.nav++;
  history.replaceState(null, "", location.pathname);
  await loadThemes();
  if (S.themes[0]) openTheme(S.themes[0].slug); else renderAll();
});

boot();

// ----- agy quota (sidebar) -----
const QUOTA_SHORT = { "Gemini Models": "Gemini", "Claude and GPT models": "Claude / GPT via agy" };
function untilText(iso) {
  if (!iso) return "unused";
  const ms = new Date(iso) - Date.now();
  if (ms <= 0) return "refreshing";
  const h = Math.floor(ms / 3600000), m = Math.round((ms % 3600000) / 60000);
  return h >= 24 ? `resets in ${Math.floor(h / 24)}d ${h % 24}h` : h ? `resets in ${h}h ${m}m` : `resets in ${m}m`;
}
async function loadQuota(refresh = false) {
  const el = $("#quota-body"); if (!el) return;
  let q;
  try { q = await (await fetch(`/api/quota${refresh ? "?refresh=true" : ""}`)).json(); }
  catch { q = { ok: false, error: "server unreachable", groups: [] }; }
  if (!q.ok) {
    el.innerHTML = `<div class="muted quota-err">${esc(q.error || "unavailable")}</div>`;
  } else {
    el.innerHTML = q.groups.map((g) => `
      <div class="quota-group" title="${esc(g.models.join(", "))}">
        <div class="quota-name">${esc(QUOTA_SHORT[g.name] || g.name)}</div>
        ${g.buckets.map((b) => {
          const known = typeof b.remaining === "number";
          const pct = known ? Math.round((1 - b.remaining) * 100) : 0;  // used, not remaining
          const lvl = pct > 85 ? "low" : pct > 60 ? "mid" : "ok";
          const reset = b.reset_time ? new Date(b.reset_time).toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" }) : "";
          return `<div class="quota-row" title="${esc(b.description || "")}${reset ? ` · resets ${esc(reset)}` : ""}">
            <span class="quota-win">${esc({ "5h": "5 h", weekly: "week" }[b.window] || b.window || "?")}</span>
            <span class="quota-bar"><span class="${lvl}" style="width:${pct}%"></span></span>
            <span class="quota-pct" title="${known ? "used" : "agy didn't say how much is used"}">${known ? `${pct}%` : "?"}</span>
            <span class="quota-reset">${esc(untilText(b.reset_time))}</span></div>`;
        }).join("")}
      </div>`).join("");
  }
  el.insertAdjacentHTML("beforeend", `<div class="quota-note">Only Antigravity (agy) is shown. Claude run through the <b>claude CLI</b> uses your Claude subscription: check those limits in Claude (claude.ai → Settings → Usage, or <span class="mono">/usage</span> in Claude Code).</div>`);
}
// The panel's top edge can be dragged (down to its title line, which hides it); a click on the title hides or
// shows it. No height set = as tall as its content, which is also the most it can have.
function setQuota({ height, hidden }, keep = true) {
  const box = $("#quota"), root = document.documentElement, body = $("#quota-body");
  if (hidden != null) {
    box.classList.toggle("min", hidden);
    const b = $("#quota-toggle"); b.textContent = `${hidden ? "▸" : "▾"} Antigravity usage`;
    b.title = hidden ? "Show Antigravity usage" : "Hide Antigravity usage"; b.setAttribute("aria-expanded", String(!hidden));
  }
  if (height !== undefined) {  // null: back to the height of the content
    const full = box.offsetHeight - body.clientHeight + body.scrollHeight;
    if (height && !box.classList.contains("min") && body.childElementCount && height >= full) height = null;
    if (height) root.style.setProperty("--quota-h", `${Math.round(height)}px`); else root.style.removeProperty("--quota-h");
  }
  if (keep) try {
    if (hidden != null) localStorage.setItem("ld.quotaHidden", hidden ? "1" : "");
    if (height !== undefined) localStorage.setItem("ld.quotaH", height ? Math.round(height) : "");
  } catch {}
}
(() => {
  const MIN = 70;  // title line and the first bar; dragged below that, the panel is hidden
  let h = 0, hid = false; try { h = +localStorage.getItem("ld.quotaH"); hid = localStorage.getItem("ld.quotaHidden") === "1"; } catch {}
  setQuota({ hidden: hid, height: h || null }, false);
  const grip = $("#quota-grip"), box = $("#quota"), root = document.documentElement;
  const to = (height) => height < MIN ? setQuota({ hidden: true }) : (setQuota({ hidden: false }), setQuota({ height }));
  let off = 0, bottom = 0;
  $("#quota-refresh").onclick = () => loadQuota(true);
  $("#quota-toggle").onclick = () => setQuota({ hidden: !box.classList.contains("min") });
  grip.onpointerdown = (e) => {
    e.preventDefault(); grip.setPointerCapture(e.pointerId); root.classList.add("quota-drag");
    const r = box.getBoundingClientRect(); off = e.clientY - r.top; bottom = r.bottom;
  };
  grip.onpointermove = (e) => { if (grip.hasPointerCapture(e.pointerId)) to(bottom - e.clientY + off); };
  grip.onlostpointercapture = () => root.classList.remove("quota-drag");
  grip.ondblclick = () => setQuota({ hidden: false, height: null });
  grip.onkeydown = (e) => {
    const d = { ArrowUp: 20, ArrowDown: -20 }[e.key]; if (!d) return;
    e.preventDefault(); to(box.classList.contains("min") ? (d > 0 ? MIN : 0) : box.offsetHeight + d);
  };
})();
loadQuota();
setInterval(() => loadQuota(), 5 * 60 * 1000);
