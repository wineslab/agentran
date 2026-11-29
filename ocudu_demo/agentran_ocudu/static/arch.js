// Architecture view (overview, right corner): live components, animated messages, click-through to agent pages.
'use strict';
const SVGNS = 'http://www.w3.org/2000/svg';
const NODES = {
  ue:   { x: 78,  y: 72,  w: 120, h: 62, name: 'srsUE', tag: 'UE', tc: '#334155', role: ['UL iperf 30 Mbps'], go: '#/flow' },
  itf:  { x: 236, y: 72,  w: 140, h: 62, name: 'Interferer', tag: 'channel', tc: '#4a1d2a', role: ['UL noise + jammer'], go: '#/flow' },
  gnb:  { x: 448, y: 72,  w: 248, h: 62, name: 'oCUDU gNB', tag: 'RAN', tc: '#1e3a8a', role: ['scheduler PRB blocklist · PHY tap per-PRB N+I'], go: '#/flow' },
  mon:  { x: 92,  y: 186, w: 150, h: 58, name: 'Alarm monitor', tag: 'FM', tc: '#4b3a12', role: ['counters → alarm type'], go: '#/catalogue' },
  shim: { x: 300, y: 186, w: 150, h: 58, name: 'E2 shim', tag: 'KPM', tc: '#12303a', role: ['KPM push · IoT · control'], go: '#/flow' },
  mcp:  { x: 506, y: 186, w: 150, h: 58, name: 'MCP server', tag: 'tools', tc: '#2a1f45', role: ['oCUDU control tools'], go: '#/agentran' },
  cat:  { x: 196, y: 262, w: 168, h: 44, name: 'Counter catalogue', tag: 'rules', tc: '#134e4a', role: [], go: '#/catalogue' },
  noc:  { x: 112, y: 372, w: 196, h: 76, name: 'NOC reasoning agent', tag: 'LLM agent', tc: '#7c2d12', role: ['recipe prompt · 17 tools', 'SOP from the alarm type'], go: '#/noc' },
  ar:   { x: 488, y: 372, w: 196, h: 76, name: 'AgentRAN PRB agent', tag: 'LLM agent', tc: '#5b21b6', role: ['BaseAgent · MCP tools', 'guardrails · verify'], go: '#/agentran' },
  llm:  { x: 300, y: 460, w: 190, h: 52, name: 'Nemotron-3-Nano', tag: 'vLLM', tc: '#831843', role: ['30B-A3B FP8 · local :8000'], go: '#/flow' },
  op:   { x: 300, y: 336, w: 118, h: 26, name: 'Operator / GUI', tag: '', tc: '#334155', role: [], go: '#/' },
};
const NCOLOR = { cat: '#5eead4', ue: '#94a3b8', itf: '#fb7185', gnb: '#6c9bff', mon: '#fbbf24', shim: '#22c3d6', mcp: '#a78bfa', noc: '#f59e0b', ar: '#c084fc', llm: '#f472b6', op: '#94a3b8' };
const EDGES = [['ue', 'itf', ''], ['itf', 'gnb', ''], ['gnb', 'shim', 'metrics ws · tap udp · control'], ['shim', 'mon', 'push'], ['cat', 'mon', 'rules'], ['mon', 'noc', 'incident'],
  ['noc', 'cat', 'counters by role'], ['cat', 'shim', ''], ['noc', 'ar', ''], ['ar', 'mcp', 'MCP'], ['mcp', 'shim', ''], ['noc', 'llm', ''], ['ar', 'llm', ''],
  ['op', 'mon', ''], ['op', 'ar', ''], ['op', 'itf', '']];
const FLIGHT_MS = 800;
let flights = [], glow = {};

function edgeEnds(a, b) {
  const dx = b.x - a.x, dy = b.y - a.y, k = n => Math.min(Math.abs(n.w / 2 / (dx || 1e-9)), Math.abs(n.h / 2 / (dy || 1e-9)));
  const ka = k(a), kb = k(b); return { x1: a.x + dx * ka, y1: a.y + dy * ka, x2: b.x - dx * kb, y2: b.y - dy * kb };
}
function el(tag, attrs, parent, text) { const e = document.createElementNS(SVGNS, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); if (text !== undefined) e.textContent = text; if (parent) parent.appendChild(e); return e; }

function buildArch() {
  const s = $('arch'); s.innerHTML = '';
  [[4, 6, 128, 'RAN · 5G SA over ZMQ · oCUDU + srsUE + Open5GS'], [4, 140, 158, 'Counters, alarms & control · E2-like'], [4, 304, 190, 'Agents · reasoning on a local LLM']]
    .forEach(([x, y, h, t]) => { el('rect', { x, y, width: 592, height: h, rx: 10, class: 'band' }, s); el('text', { x: x + 10, y: y + 14, class: 'band-t' }, s, t); });
  const eg = el('g', {}, s);
  EDGES.forEach(([a, b, lab]) => {
    const e = edgeEnds(NODES[a], NODES[b]);
    el('line', { ...e, class: 'edge', id: `e-${a}-${b}`, 'stroke-dasharray': a === 'op' ? '3 4' : '' }, eg);
    if (lab) el('text', { x: (e.x1 + e.x2) / 2 + 4, y: (e.y1 + e.y2) / 2 - 3, class: 'elabel' }, eg, lab);
  });
  el('text', { x: 300, y: 388, 'text-anchor': 'middle', class: 'elabel' }, eg, 'intent + evidence');
  el('g', { id: 'flights' }, s);
  Object.entries(NODES).forEach(([id, n]) => {
    const g = el('g', { class: 'node', transform: `translate(${n.x},${n.y})`, id: `n-${id}` }, s);
    g.addEventListener('click', () => { location.hash = n.go; });
    const t = -n.h / 2, l = -n.w / 2;
    el('rect', { x: l - 5, y: t - 5, width: n.w + 10, height: n.h + 10, rx: 12, fill: 'none', stroke: NCOLOR[id], 'stroke-width': 2, opacity: 0, class: 'glow' }, g);
    el('rect', { x: l, y: t, width: n.w, height: n.h, rx: 8, class: 'box', stroke: NCOLOR[id], 'stroke-dasharray': id === 'op' ? '4 3' : '' }, g);
    el('text', { x: l + 8, y: t + 16, class: 'nname', fill: NCOLOR[id] }, g, n.name);
    if (n.tag) { const tw = n.tag.length * 5.6 + 10; el('rect', { x: n.w / 2 - tw - 6, y: t - 7, width: tw, height: 14, rx: 3, fill: n.tc }, g); el('text', { x: n.w / 2 - 6 - tw / 2, y: t + 3.5, 'text-anchor': 'middle', class: 'tag', fill: '#fff' }, g, n.tag); }
    n.role.forEach((r, i) => el('text', { x: l + 8, y: t + 30 + i * 12, class: 'nrole' }, g, r));
    el('text', { x: l + 8, y: t + 30 + n.role.length * 12 + 2, class: 'nlive', id: `nl-${id}` }, g, '');
  });
}

function liveText(st) {
  const u = Object.values(st.snapshot?.ues || {})[0], p = st.snapshot?.prb_interference || {}, itf = st.interferer?.settings?.interference || {};
  const blk = st.blocklist?.ul || [], sess = nocSessions().slice(-1)[0];
  const lastTool = sess && !sess.end ? [...sess.items].reverse().find(e => e.type === 'noc_tool_call') : null;
  return {
    ue: u ? `SINR ${fmt(u.ul_sinr_db, 0)} dB · MCS ${fmt(u.ul_mcs, 0)}` : 'not attached',
    itf: itf.enabled ? `ON PRB ${itf.prb_start}-${itf.prb_stop - 1} +${itf.inr_db} dB` : 'jammer off',
    gnb: blk.length ? `UL blocklist ${rangesTxt(blk)}` : 'full carrier schedulable',
    mon: st.alarm ? `${st.alarm.id} ${st.alarm.type || ''} ${st.alarm.severity}` : Object.keys(st.alarm_status?.pending || {}).length ? `${Object.keys(st.alarm_status.pending)[0]} pending` : 'no alarm',
    cat: Object.keys(st.alarm_status?.matching || {}).length ? `rule match: ${Object.keys(st.alarm_status.matching).join(', ')}` : `${Object.keys(APP.info?.catalogue?.alarm_types || {}).length || 4} alarm types · ${Object.keys(APP.info?.catalogue?.counters || {}).length || 23} counters`,
    shim: (p.elevated_prb_ranges || []).length ? `IoT high on ${rangesTxt(p.elevated_prb_ranges)}` : `mean IoT ${fmt(p.mean_iot_db)} dB`,
    mcp: `${APP.info?.agentran?.mcp_tools?.length || 4} tools`,
    noc: st.noc_running ? (lastTool ? `→ ${lastTool.data.name}` : 'reasoning…') : sess?.end ? `closed ${(sess.end.data.close_code || '').split(':')[0]}` : (st.auto_noc ? 'idle · auto on alarm' : 'idle'),
    ar: st.agent?.busy ? 'deciding…' : `${st.agent?.status === 'running' ? 'closed loop' : 'standby'}${blk.length ? ' · blocks ' + rangesTxt(blk) : ''}`,
    llm: st.llm_ready ? 'ready' : 'loading / down',
    op: '',
  };
}

function launch(msgs) {
  const now = performance.now();
  msgs.forEach((m, i) => {
    if (!NODES[m.src] || !NODES[m.dst] || m.src === m.dst) return;
    flights.push({ src: m.src, dst: m.dst, c: KIND_COLOR[m.kind] || '#fff', start: now + i * 140, small: m.kind === 'tel' });
    if (m.kind !== 'tel') glow[m.src] = now + i * 140;
  });
  if (flights.length > 200) flights = flights.slice(-200);
}
function tick() {
  const fg = $('flights'); if (fg && $('p-ov').classList.contains('on')) {
    const now = performance.now(); flights = flights.filter(f => now - f.start < FLIGHT_MS);
    fg.innerHTML = '';
    const hot = new Set();
    flights.forEach(f => {
      if (now < f.start) return; const p = (now - f.start) / FLIGHT_MS, e = p < .5 ? 2 * p * p : 1 - (-2 * p + 2) ** 2 / 2;
      const a = NODES[f.src], b = NODES[f.dst];
      el('circle', { cx: a.x + (b.x - a.x) * e, cy: a.y + (b.y - a.y) * e, r: f.small ? 2.4 : 5, fill: f.c, opacity: f.small ? .5 : 1 }, fg);
      if (!f.small) { hot.add(`e-${f.src}-${f.dst}`); hot.add(`e-${f.dst}-${f.src}`); }
    });
    document.querySelectorAll('#arch .edge').forEach(l => l.classList.toggle('hot', hot.has(l.id)));
    Object.keys(NODES).forEach(id => { const gl = document.querySelector(`#n-${id} .glow`); if (gl) { const age = now - (glow[id] || -1e9); gl.setAttribute('opacity', age >= 0 && age < 1500 ? String(1 - age / 1500) : '0'); } });
  }
  requestAnimationFrame(tick);
}
// steady telemetry: UE uplink through the channel to the gNB, KPMs to the shim and the monitor
setInterval(() => { if (APP.st && Object.keys(APP.st.snapshot?.ues || {}).length) launch([{ src: 'ue', dst: 'itf', kind: 'tel' }, { src: 'itf', dst: 'gnb', kind: 'tel' }, { src: 'gnb', dst: 'shim', kind: 'tel' }, { src: 'shim', dst: 'mon', kind: 'tel' }]); }, 1600);

// ------------------------------------------------------------------ activity list
const QUIET = new Set(['agent_tool_result', 'noc_tool_result', 'noc_turn_start', 'alarm_update']);
function activityRows() {
  const rows = [];
  for (let i = APP.events.length - 1; i >= 0 && rows.length < 80; i--) {
    const ev = APP.events[i]; if (QUIET.has(ev.type)) continue;
    if (ev.type === 'agent_tool_call' && ev.data.name.startsWith('get_')) continue;
    const ms = eventMessages(ev, APP.events[i - 1]); if (!ms.length) continue;
    const m = ms[ms.length - 1];
    const go = ev.type.startsWith('alarm_') ? '#/catalogue' : ev.type.startsWith('noc_') ? '#/noc' : ev.type.startsWith('agent_') ? '#/agentran' : '#/flow';
    rows.push(`<div class="arow" data-go="${go}"><span class="t">${hhmmss(ev.t)}</span><span class="who" style="color:${LANES[ms[0].src]?.color}">${LANES[ms[0].src]?.name || ms[0].src}</span><span class="what" title="${esc(m.label)}">${esc(ms.map(x => x.label).join(' · '))}</span></div>`);
  }
  return rows.join('') || '<div class="empty">Nothing yet. Start with the scenario steps on the left.</div>';
}
function renderActs() { const a = $('acts'); if (!a) return; a.innerHTML = activityRows(); }

onEvents(batch => {
  if (!$('p-ov').classList.contains('on')) return;
  const msgs = []; batch.forEach(ev => { const i = APP.events.indexOf(ev); msgs.push(...eventMessages(ev, APP.events[i - 1])); });
  launch(msgs); renderActs();
});
onState(st => { if (!$('p-ov').classList.contains('on')) return; const lt = liveText(st); Object.entries(lt).forEach(([id, t]) => { const e = $('nl-' + id); if (e) e.textContent = t; }); });
window.addEventListener('pageopen', () => renderActs());
window.addEventListener('DOMContentLoaded', () => {
  buildArch(); requestAnimationFrame(tick);
  $('acts').addEventListener('click', e => { const r = e.target.closest('.arow'); if (r) location.hash = r.dataset.go; });
});
