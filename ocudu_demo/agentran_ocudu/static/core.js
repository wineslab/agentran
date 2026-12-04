// Shared state, event stream, routing and the event -> message mapping used by every page.
'use strict';
const $ = id => document.getElementById(id);
const css = v => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const fmt = (v, d = 1) => (v === null || v === undefined || Number.isNaN(+v)) ? '—' : (+v).toFixed(d);
const hhmmss = t => new Date(t * 1000).toTimeString().slice(0, 8);
const post = (u, b) => fetch(u, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(b || {}) }).then(r => r.json());
const rangesTxt = rs => (rs && rs.length) ? rs.map(([a, b]) => `${a}-${b - 1}`).join(', ') : 'none';

const APP = { st: null, events: [], info: null, listeners: [], evListeners: [], connected: false };
const onState = f => APP.listeners.push(f);
const onEvents = f => APP.evListeners.push(f);

// ------------------------------------------------------------------ components (lanes) of the system
const LANES = {
  op:   { name: 'Operator / GUI', short: 'Operator', color: '#94a3b8' },
  itf:  { name: 'Interferer', short: 'Interferer', color: '#fb7185' },
  gnb:  { name: 'oCUDU gNB', short: 'gNB', color: '#6c9bff' },
  shim: { name: 'E2 shim', short: 'E2 shim', color: '#22c3d6' },
  cat:  { name: 'Counter catalogue', short: 'Catalogue', color: '#5eead4' },
  mon:  { name: 'Alarm monitor', short: 'Monitor', color: '#fbbf24' },
  noc:  { name: 'NOC agent', short: 'NOC agent', color: '#f59e0b' },
  llm:  { name: 'Nemotron LLM', short: 'LLM', color: '#f472b6' },
  ar:   { name: 'AgentRAN', short: 'AgentRAN', color: '#c084fc' },
  mcp:  { name: 'MCP server', short: 'MCP', color: '#a78bfa' },
};
// which component answers each NOC recipe tool on the live network
const NOC_TOOL_BACKEND = {
  query_alarm: 'mon', query_rf_status: 'cat', query_performance: 'cat', query_resource_health: 'cat',
  verify_recovery: 'cat', inspect_logs: 'shim', run_diagnostics: 'shim', apply_configuration: 'ar',
  create_trouble_ticket: 'mon',
};
const NOC_TOOL_VIA = {
  mon: 'alarm monitor (classified alarm)', cat: 'counter catalogue (by alarm type) → live KPMs',
  shim: 'live E2 shim counters / gNB logs', ar: 'AgentRAN → oCUDU scheduler',
  noc: 'static site facts',
};
const short = (o, n = 90) => { const s = typeof o === 'string' ? o : JSON.stringify(o); return s.length > n ? s.slice(0, n) + '…' : s; };

/** One event -> the messages it stands for: [{src, dst, label, kind}]. kind colours the flight / arrow. */
function eventMessages(ev, prev) {
  const d = ev.data || {};
  switch (ev.type) {
    case 'interferer': return [{ src: 'op', dst: 'itf', kind: 'ctl', label: d.enabled ? `jammer ON PRB ${d.prb_start}-${d.prb_stop - 1}, +${d.inr_db} dB` : 'jammer OFF' }];
    case 'noc_auto': return [{ src: 'op', dst: 'mon', kind: 'ctl', label: `auto-NOC ${d.enabled ? 'on' : 'off'}` }];
    case 'agent_mode': return [{ src: d.source === 'noc' ? 'noc' : 'op', dst: 'ar', kind: 'ctl', label: `closed loop ${d.closed_loop ? 'ON' : 'off'}` }];
    case 'reset': return [{ src: 'op', dst: 'ar', kind: 'ctl', label: 'reset demo' }];
    case 'alarm_raised': return [{ src: 'shim', dst: 'mon', kind: 'kpm', label: `KPM report matches the ${d.type || ''} rule` }, { src: 'mon', dst: 'op', kind: 'alarm', label: `${d.id} ${d.type || ''} ${d.severity} raised` }];
    case 'alarm_update': return [{ src: 'mon', dst: 'op', kind: 'alarm', label: `${d.id} ${d.type || ''} now ${d.severity}` }];
    case 'alarm_cleared': return [{ src: 'mon', dst: 'op', kind: 'ok', label: `${d.id || 'alarm'} cleared` }];
    case 'noc_start': return [{ src: 'mon', dst: 'noc', kind: 'alarm', label: `incident ${d.incident?.incident_identifier} · SOP ${d.sop_key} (from alarm type)` }];
    case 'noc_turn_start': return [{ src: 'noc', dst: 'llm', kind: 'llm', label: `prompt · turn ${d.turn}` }];
    case 'noc_turn': return [{ src: 'llm', dst: 'noc', kind: 'llm', label: d.n_calls ? `reasoning → ${d.n_calls} tool call${d.n_calls > 1 ? 's' : ''} (${d.seconds} s)` : `final answer (${d.seconds} s)` }];
    case 'noc_tool_call': {
      const b = NOC_TOOL_BACKEND[d.name] || 'noc', m = [{ src: 'noc', dst: b, kind: b === 'ar' ? 'act' : 'tool', label: `${d.name}(${short(d.arguments, 60)})` }];
      if (b === 'cat') m.push({ src: 'cat', dst: 'shim', kind: 'kpm', label: 'correlate: counters for the alarm type, before vs after onset' });
      return m;
    }
    case 'noc_tool_result': { const b = NOC_TOOL_BACKEND[d.name] || 'noc'; return [{ src: b, dst: 'noc', kind: 'tool', label: `${d.name} → ${short(d.result, 70)}` }]; }
    case 'noc_handover': return [{ src: 'noc', dst: 'ar', kind: 'act', label: `intent + evidence + findings: ${short(d.parameters || d.config_type || 'mitigate interference', 60)}` }];
    case 'noc_end': return [{ src: 'noc', dst: 'op', kind: 'ok', label: `${d.incident} closed · ${d.close_code || 'no close code'}` }];
    case 'noc_error': return [{ src: 'noc', dst: 'op', kind: 'alarm', label: `error ${short(d.error, 60)}` }];
    case 'agent_thinking': return [{ src: 'ar', dst: 'llm', kind: 'llm', label: `prompt · trigger ${d.trigger}` }];
    case 'agent_decision': {
      const a = d.decision?.action, r = rangesTxt(d.applied_ranges);
      if (d.trigger === 'operator') return [{ src: 'op', dst: 'ar', kind: 'ctl', label: 'clear all blocks' }];
      return [{ src: 'llm', dst: 'ar', kind: 'llm', label: `decision ${a} → UL block ${r} (${d.llm_seconds} s)` }];
    }
    case 'agent_tool_call': {
      const m = [{ src: 'ar', dst: 'mcp', kind: 'act', label: `${d.name}(${short(d.arguments, 50)})` }];
      if (d.name === 'get_kpm_snapshot') m.push({ src: 'mcp', dst: 'shim', kind: 'kpm', label: 'GET /kpm/snapshot' });
      if (d.name === 'get_prb_blocklist') m.push({ src: 'mcp', dst: 'shim', kind: 'kpm', label: 'GET /control/blocklist' });
      if (d.name === 'set_ul_prb_blocklist' || d.name === 'clear_ul_prb_blocklist') {
        m.push({ src: 'mcp', dst: 'shim', kind: 'act', label: 'POST /control/prb_blocklist' });
        m.push({ src: 'shim', dst: 'gnb', kind: 'act', label: `prb_blocklist_set ${d.name.startsWith('clear') ? '[]' : JSON.stringify(d.arguments?.ranges)} (remote control)` });
      }
      return m;
    }
    case 'agent_tool_result': return [{ src: 'mcp', dst: 'ar', kind: 'tool', label: `${d.name} → ${short(d.result, 60)}` }];
    case 'agent_verify': return [{ src: 'shim', dst: 'ar', kind: 'ok', label: `verify: ${d.outcome?.summary || ''}` }];
    case 'agent_error': return [{ src: 'ar', dst: 'op', kind: 'alarm', label: short(d.error, 70) }];
    default: return [];
  }
}
const KIND_COLOR = { ctl: '#94a3b8', kpm: '#22c3d6', alarm: '#fb7185', llm: '#f472b6', tool: '#7dd3fc', act: '#c084fc', ok: '#4ade80', tel: '#3b4a63' };

// ------------------------------------------------------------------ grouping for the agent pages
function nocSessions() {
  const out = []; let cur = null;
  APP.events.forEach(ev => {
    if (ev.type === 'noc_start') { cur = { start: ev, items: [], end: null, ar: [] }; out.push(cur); return; }
    if (!cur) return;
    if (ev.type.startsWith('noc_') || ev.type === 'ticket') { if (ev.type === 'noc_end' || ev.type === 'noc_error') cur.end = ev; cur.items.push(ev); }
    else if (ev.type === 'agent_decision' && ev.data.trigger === 'noc' && !cur.end) cur.ar.push(ev);
  });
  return out;
}
function arCycles() {
  const out = []; let cur = null, pending = [];
  APP.events.forEach(ev => {
    const d = ev.data || {};
    if (ev.type === 'agent_tool_call' || ev.type === 'agent_tool_result') {
      if (cur && !cur.closed) cur.calls.push(ev); else pending.push(ev);
      pending = pending.slice(-6); return;
    }
    if (ev.type === 'agent_thinking') { cur = { thinking: ev, calls: pending, decision: null, verify: null, closed: false, t: ev.t }; pending = []; out.push(cur); return; }
    if (ev.type === 'agent_decision') {
      if (d.trigger === 'operator') { out.push({ thinking: null, calls: pending, decision: ev, verify: null, closed: true, t: ev.t }); pending = []; return; }
      if (cur) { cur.decision = ev; if (!d.changed) cur.closed = true; }
      return;
    }
    if (ev.type === 'agent_verify' && cur) { cur.verify = ev; cur.closed = true; }
  });
  return out;
}

// ------------------------------------------------------------------ canvas helper (size from the CSS box, never from content)
function canvasCtx(c) {
  const r = c.parentElement.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
  const W = Math.max(10, Math.floor(r.width)), H = Math.max(10, Math.floor(r.height));
  if (c.width !== W * dpr || c.height !== H * dpr) { c.width = W * dpr; c.height = H * dpr; }
  const g = c.getContext('2d'); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, W, H);
  g.font = '11px system-ui'; return [g, W, H];
}

// ------------------------------------------------------------------ data plumbing
async function poll() {
  try { APP.st = await (await fetch('/api/state')).json(); APP.connected = true; APP.listeners.forEach(f => { try { f(APP.st); } catch (e) { console.error(e); } }); }
  catch (e) { APP.connected = false; }
  document.querySelectorAll('.clock').forEach(c => { c.classList.toggle('off', !APP.connected); c.querySelector('span').textContent = new Date().toTimeString().slice(0, 8); });
  setTimeout(poll, 1000);
}
function connect() {
  const es = new EventSource('/api/events');
  let batch = [], timer = null;
  es.onmessage = m => {
    const ev = JSON.parse(m.data); APP.events.push(ev); batch.push(ev);
    if (APP.events.length > 4000) APP.events.splice(0, APP.events.length - 4000);
    if (!timer) timer = setTimeout(() => { const b = batch; batch = []; timer = null; APP.evListeners.forEach(f => { try { f(b); } catch (e) { console.error(e); } }); }, 120);
  };
  es.onerror = () => { es.close(); APP.events = []; setTimeout(connect, 2000); };
}
async function loadInfo() { try { APP.info = await (await fetch('/api/agents/info')).json(); } catch (e) { /* retry on next page open */ } return APP.info; }

// ------------------------------------------------------------------ routing
const PAGES = { '': 'p-ov', '#/': 'p-ov', '#/noc': 'p-noc', '#/agentran': 'p-ar', '#/flow': 'p-flow', '#/catalogue': 'p-cat' };

// ------------------------------------------------------------------ catalogue rules (port of telemetry/catalogue.eval_rule)
const RULE_OPS = { '>': (a, b) => a > b, '>=': (a, b) => a >= b, '<': (a, b) => a < b, '<=': (a, b) => a <= b, '==': (a, b) => a === b, '!=': (a, b) => a !== b };
/** Evaluate a detection rule on features; returns {ok, leaves:[{feature, op, value, actual, ok}]} for display. */
function evalRule(rule, f) {
  if (rule.all) { const r = rule.all.map(x => evalRule(x, f)); return { ok: r.every(x => x.ok), leaves: r.flatMap(x => x.leaves), kind: 'all' }; }
  if (rule.any) { const r = rule.any.map(x => evalRule(x, f)); return { ok: r.some(x => x.ok), leaves: [{ any: r.flatMap(x => x.leaves), ok: r.some(x => x.ok) }] }; }
  const v = f?.[rule.feature], ok = v !== undefined && v !== null && RULE_OPS[rule.op](v, rule.value);
  return { ok, leaves: [{ feature: rule.feature, op: rule.op, value: rule.value, actual: v, ok }] };
}
const leafHtml = l => l.any ? `<div class="leaf ${l.ok ? 'ok' : ''}">any of:<div style="padding-left:12px">${l.any.map(leafHtml).join('')}</div></div>`
  : `<div class="leaf ${l.ok ? 'ok' : ''}"><span class="mono">${esc(l.feature)}</span> = <b class="mono">${typeof l.actual === 'number' ? +l.actual.toFixed(2) : esc(String(l.actual))}</b> ${esc(l.op)} ${esc(String(l.value))} ${l.ok ? '✓' : '✗'}</div>`;
/** Correlation text from the NOC tools / API with deviating counters highlighted. */
const corrHtml = t => esc(t).split('\n').map(l => /^\[.*\]$/.test(l.trim()) ? `<b class="role">${l}</b>` : l.includes('DEVIATES') ? `<span class="dev">${l}</span>` : l).join('\n');
function route() {
  const id = PAGES[location.hash] || 'p-ov';
  document.querySelectorAll('.page').forEach(p => p.classList.toggle('on', p.id === id));
  window.dispatchEvent(new CustomEvent('pageopen', { detail: id }));
}
window.addEventListener('hashchange', route);
window.addEventListener('DOMContentLoaded', () => { route(); poll(); connect(); loadInfo(); });
