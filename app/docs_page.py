"""GET /docs: a browser page that replays test nights against this service and
shows every raw request and response. It only calls the public /decide endpoint,
with a fresh session id per run, so it cannot affect any other night."""
from __future__ import annotations

import json
from pathlib import Path

_TESTS = Path(__file__).resolve().parent.parent / "tests"
_ORDER = ("night0", "night1", "night2", "night3_strictest", "night3_last")
_LABELS = {
    "night0": "Night 0 — the published practice night (organisers' expected answers)",
    "night1": "Night 1 — card testing, fraud verdict, freeze, hold capacity, rules update",
    "night2": "Night 2 — rule-language traps, duplicates, dropped and invalid events",
    "night3_strictest": "Night 3 — several rules with different decisions on one event",
    "night3_last": "Night 3 (alternative policy) — expected to MISMATCH: answers for COMBINE_POLICY=last, not deployed",
}


def load_nights() -> dict:
    nights = {}
    for name in _ORDER:
        f = _TESTS / f"{name}.json"
        try:
            nights[name] = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - a missing fixture just is not offered
            continue
    return nights


NIGHTS = load_nights()


def night_list() -> list:
    return [{"name": n, "label": _LABELS.get(n, n), "deliveries": len(NIGHTS[n].get("deliveries", []))}
            for n in _ORDER if n in NIGHTS]


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Night Watch — live replay</title>
<style>
  :root { color-scheme: light dark; --ok:#1a7f37; --bad:#cf222e; --line:#8884; --soft:#8882; }
  body { font: 15px/1.5 system-ui, sans-serif; margin: 0 auto; max-width: 1000px; padding: 24px 16px 60px; }
  h1 { font-size: 22px; margin: 0 0 4px; }
  h2 { font-size: 16px; margin: 28px 0 8px; }
  p.sub { margin: 0 0 16px; opacity: .75; }
  .bar { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  select, button, textarea { font: inherit; }
  select { padding: 6px 8px; max-width: 100%; }
  button { padding: 6px 14px; cursor: pointer; }
  #summary { font-weight: 600; margin: 12px 0 4px; min-height: 1.5em; }
  table { border-collapse: collapse; width: 100%; }
  th, td { text-align: left; padding: 5px 8px; border-bottom: 1px solid var(--line); vertical-align: top; }
  th { font-size: 12px; text-transform: uppercase; letter-spacing: .04em; opacity: .7; }
  td.num { font-variant-numeric: tabular-nums; white-space: nowrap; }
  .ok { color: var(--ok); font-weight: 600; } .bad { color: var(--bad); font-weight: 600; }
  tr.row { cursor: pointer; } tr.row:hover { background: var(--soft); }
  tr.detail td { background: var(--soft); }
  tr.head td { font-weight: 600; padding-top: 14px; }
  #nights label { display: block; padding: 2px 0; cursor: pointer; }
  pre { margin: 4px 0 10px; padding: 8px; overflow: auto; background: #0000000f; border: 1px solid var(--line);
        border-radius: 4px; font: 12.5px/1.45 ui-monospace, Consolas, monospace; white-space: pre-wrap; word-break: break-word; }
  .cols { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; } @media (max-width: 760px) { .cols { grid-template-columns: 1fr; } }
  .lbl { font-size: 12px; text-transform: uppercase; letter-spacing: .04em; opacity: .7; }
  .diff { color: var(--bad); margin: 0 0 6px; }
  textarea { width: 100%; min-height: 150px; box-sizing: border-box; font: 12.5px/1.45 ui-monospace, Consolas, monospace; }
</style>
</head>
<body>
<h1>Night Watch — live replay</h1>
<p class="sub">Replays the ticked test nights against this deployment through <code>POST /decide</code> and shows every raw request and response.
Each run uses a fresh <code>session_id</code>. Click a row to see the JSON.</p>

<div class="bar">
  <button id="run">Run selected</button>
  <button id="all">Select all</button>
  <button id="none">Select none</button>
  <button id="health">GET /health</button>
</div>
<div id="nights" style="margin:10px 0"></div>
<div id="summary"></div>
<table>
  <thead><tr><th>#</th><th>seq</th><th>type</th><th>HTTP</th><th>time</th><th>result</th><th>decision / error</th></tr></thead>
  <tbody id="rows"></tbody>
</table>

<h2>Send one event</h2>
<p class="sub">Paste any JSON body and post it to <code>/decide</code> as it is.</p>
<textarea id="raw" spellcheck="false">{"session_id":"nope","seq":2,"type":"LOGIN","ts":"2026-12-10T23:00:00+06:00","received_at":"2026-12-10T23:00:00+06:00"}</textarea>
<div class="bar" style="margin-top:8px"><button id="send">POST /decide</button><span id="rawstatus"></span></div>
<pre id="rawout"></pre>

<script>
const GRADED = ["decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts"];
const $ = id => document.getElementById(id);
const canon = v => JSON.stringify(sortKeys(v));
function sortKeys(v) {
  if (Array.isArray(v)) return v.map(sortKeys);
  if (v && typeof v === "object") { const o = {}; for (const k of Object.keys(v).sort()) o[k] = sortKeys(v[k]); return o; }
  return v;
}
const pretty = v => JSON.stringify(v, null, 2);

async function post(body) {
  const t0 = performance.now();
  const r = await fetch("/decide", { method: "POST", headers: { "content-type": "application/json" }, body });
  const text = await r.text();
  let json = null; try { json = JSON.parse(text); } catch (e) {}
  return { status: r.status, text, json, ms: performance.now() - t0 };
}

function compare(got, want) {
  const out = [];
  if (got.status !== want.status) out.push("status: got " + got.status + ", want " + want.status);
  const g = got.json || {}, w = want.body || {};
  if (want.status !== 200) { if (canon(g) !== canon(w)) out.push("body: got " + got.text + ", want " + JSON.stringify(w)); return out; }
  for (const k of GRADED) {
    const a = g[k] === undefined ? null : g[k], b = w[k] === undefined ? null : w[k];
    if (canon(a) !== canon(b)) out.push(k + ": got " + JSON.stringify(a) + ", want " + JSON.stringify(b));
  }
  return out;
}

function addRow(i, d, res, problems) {
  const tb = $("rows"), tr = document.createElement("tr"), det = document.createElement("tr");
  tr.className = "row"; det.className = "detail"; det.hidden = problems.length === 0;
  const cell = (t, cls) => { const td = document.createElement("td"); td.textContent = t; if (cls) td.className = cls; tr.appendChild(td); };
  cell(i + 1, "num"); cell(d.event.seq, "num"); cell(d.event.type); cell(res.status, "num");
  cell((res.ms / 1000).toFixed(2) + " s", "num");
  cell(problems.length ? "MISMATCH" : "match", problems.length ? "bad" : "ok");
  cell(res.json ? (res.json.decision || res.json.error || "") : "(not JSON)");
  const td = document.createElement("td"); td.colSpan = 7;
  for (const p of problems) { const e = document.createElement("div"); e.className = "diff"; e.textContent = p; td.appendChild(e); }
  const cols = document.createElement("div"); cols.className = "cols";
  const block = (label, text) => { const w = document.createElement("div"), l = document.createElement("div"), pre = document.createElement("pre");
    l.className = "lbl"; l.textContent = label; pre.textContent = text; w.appendChild(l); w.appendChild(pre); return w; };
  cols.appendChild(block("request sent", pretty(res.sent)));
  cols.appendChild(block("raw response (HTTP " + res.status + ")", res.json ? pretty(res.json) : res.text));
  td.appendChild(cols);
  td.appendChild(block("expected (HTTP " + d.status + ")", pretty(d.body)));
  det.appendChild(td);
  tr.onclick = () => { det.hidden = !det.hidden; };
  tb.appendChild(tr); tb.appendChild(det);
}

const boxes = [];
async function runSelected() {
  const picked = boxes.filter(b => b.checked);
  $("rows").textContent = ""; $("summary").className = "";
  if (!picked.length) { $("summary").textContent = "Tick at least one night."; return; }
  $("run").disabled = true;
  let total = 0, wrong = 0; const parts = [];
  try {
    for (const b of picked) {
      const tr = document.createElement("tr"), td = document.createElement("td");
      tr.className = "head"; td.colSpan = 7; td.textContent = b.label; tr.appendChild(td); $("rows").appendChild(tr);
      const [n, bad] = await runNight(b.value);
      td.textContent = b.label + " — " + (n - bad) + " / " + n + " match";
      td.className = bad ? "bad" : "ok";
      total += n; wrong += bad; parts.push(b.value + " " + (n - bad) + "/" + n);
    }
    $("summary").textContent = (total - wrong) + " / " + total + " deliveries match   [" + parts.join(", ") + "]";
    $("summary").className = wrong ? "bad" : "ok";
  } catch (e) { $("summary").textContent = "Error: " + e; $("summary").className = "bad"; }
  $("run").disabled = false;
}

async function runNight(name) {
  {
    const night = await (await fetch("/docs/nights/" + encodeURIComponent(name))).json();
    const suffix = "-" + Math.random().toString(16).slice(2, 8);
    const ds = night.deliveries, groups = [];
    for (let i = 0; i < ds.length;) {
      if (ds[i].wave === "ooo") { let j = i; while (j < ds.length && ds[j].wave === "ooo" && ds[j].block === ds[i].block) j++; groups.push(ds.slice(i, j)); i = j; }
      else { groups.push([ds[i]]); i++; }
    }
    const wave = (night.waves || []).find(w => w.kind === "ooo");
    let n = 0, bad = 0;
    for (const g of groups) {
      let order = g;
      if (g.length > 1 && wave) { const by = {}; g.forEach(d => by[d.event.seq] = d); const o = wave.order.filter(s => by[s]).map(s => by[s]); if (o.length) order = o; }
      const results = await Promise.all(order.map((d, k) => new Promise(res => setTimeout(async () => {
        const sent = Object.assign({}, d.event, { session_id: d.event.session_id + suffix });
        const r = await post(JSON.stringify(sent)); r.sent = sent; res([d, r]);
      }, 50 * k))));
      for (const [d, r] of results) { const p = compare(r, d); if (p.length) bad++; addRow(n++, d, r, p); }
      $("summary").textContent = "Running " + name + "… " + n + " / " + ds.length;
    }
    return [n, bad];
  }
}

$("run").onclick = runSelected;
$("all").onclick = () => boxes.forEach(b => { b.checked = true; });
$("none").onclick = () => boxes.forEach(b => { b.checked = false; });
$("health").onclick = async () => {
  const t0 = performance.now(); const r = await fetch("/health"); const t = await r.text();
  $("summary").className = r.ok ? "ok" : "bad";
  $("summary").textContent = "GET /health → " + r.status + " " + t + " (" + ((performance.now() - t0) / 1000).toFixed(2) + " s)";
};
$("send").onclick = async () => {
  $("rawstatus").textContent = "…";
  try { const r = await post($("raw").value); $("rawstatus").textContent = "HTTP " + r.status + " in " + (r.ms / 1000).toFixed(2) + " s";
        $("rawout").textContent = r.json ? pretty(r.json) : r.text; }
  catch (e) { $("rawstatus").textContent = "Error: " + e; }
};
fetch("/docs/nights").then(r => r.json()).then(list => {
  for (const n of list) {
    const l = document.createElement("label"), c = document.createElement("input"), t = document.createElement("span");
    c.type = "checkbox"; c.value = n.name; c.checked = n.name !== "night3_last"; c.label = n.label;
    t.textContent = " " + n.label + " (" + n.deliveries + " deliveries)";
    l.appendChild(c); l.appendChild(t); $("nights").appendChild(l); boxes.push(c);
  }
});
</script>
</body>
</html>
"""
