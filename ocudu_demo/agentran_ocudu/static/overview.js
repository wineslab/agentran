// Overview page: scenario controls, status pills, story line, PRB charts, waterfalls, KPI trends and cards.
'use strict';
const WIN = 180; // seconds shown on every time axis (fixed, so nothing stretches or shrinks)
const IOT_THR = 12;

const ue0 = st => Object.values(st?.snapshot?.ues || {})[0] || null;
const prbOf = st => st?.snapshot?.prb_interference || {};

// blocklist over time, rebuilt from AgentRAN decisions in the event log
function blockTimeline() {
  const tl = [];
  APP.events.forEach(e => { if (e.type === 'agent_decision' && e.data.changed !== false) tl.push({ t: e.t, r: e.data.applied_ranges || [] }); });
  return tl;
}
function markers() {
  const m = [];
  APP.events.forEach(e => {
    const d = e.data || {};
    if (e.type === 'interferer') m.push({ t: e.t, c: '#fb7185', l: d.enabled ? 'jammer on' : 'jammer off' });
    else if (e.type === 'alarm_raised') m.push({ t: e.t, c: '#fbbf24', l: `alarm ${e.data.type || ''}` });
    else if (e.type === 'alarm_cleared') m.push({ t: e.t, c: '#4ade80', l: 'alarm clear' });
    else if (e.type === 'noc_start') m.push({ t: e.t, c: '#f59e0b', l: 'NOC' });
    else if (e.type === 'agent_decision' && d.changed) m.push({ t: e.t, c: '#c084fc', l: (d.applied_ranges || []).length ? 'block ' + rangesTxt(d.applied_ranges) : 'release' });
  });
  return m;
}

// ------------------------------------------------------------------ controls
function wireControls() {
  $('b-base').onclick = async () => { $('sd-1').textContent = 'Capturing 15 s of clean counters…'; const r = await post('/api/baseline/capture'); $('sd-1').textContent = r.error || `Baseline learned from ${r.reports} reports.`; };
  const preset = (a, b, inr) => ev => { ev.preventDefault(); $('i-start').value = a; $('i-stop').value = b; $('i-inr').value = inr; };
  $('pre-nb').onclick = preset(20, 35, 25);
  $('pre-wb').onclick = preset(0, 105, 8);
  $('b-jam').onclick = () => {
    const on = !APP.st?.interferer?.settings?.interference?.enabled;
    post('/api/interferer', on ? { enabled: true, prb_start: +$('i-start').value, prb_stop: +$('i-stop').value + 1, inr_db: +$('i-inr').value } : { enabled: false });
  };
  $('c-auto').onchange = e => post('/api/noc/auto', { enabled: e.target.checked });
  $('b-noc').onclick = () => post('/api/noc/run');
  $('b-nocstop').onclick = () => post('/api/noc/stop');
  $('b-loop').onclick = () => post('/api/agent/mode', { closed_loop: APP.st?.agent?.status !== 'running' });
  $('b-eval').onclick = () => post('/api/agent/evaluate');
  $('b-clear').onclick = () => post('/api/agent/clear');
  $('b-reset').onclick = () => post('/api/reset');
}

function setPill(id, cls, v) { const p = $(id); p.className = 'pill ' + (cls || ''); p.querySelector('.v').textContent = v; }

function renderTop(st) {
  const u = ue0(st), p = prbOf(st), blk = st.blocklist?.ul || [], elev = p.elevated_prb_ranges || [];
  const itf = st.interferer?.settings?.interference || {}, alarm = st.alarm;
  const onInt = p.ue_on_interfered_pct ?? 0, bler = u?.ul_bler_pct ?? 0;
  // pills
  let cell = ['ok', 'Healthy'];
  if (!u) cell = ['', 'No UE'];
  else if (elev.length && (((p.ul_prbs_used_avg || 0) * onInt / 100) >= 3 || bler > 10)) cell = ['bad', 'Degraded'];
  else if (elev.length && blk.length) cell = ['act', 'Protected'];
  else if (elev.length) cell = ['warn', 'Interference'];
  else if (alarm?.type === 'RAN-004' || (st.alarm_status?.matching || {})['RAN-004']) cell = ['warn', 'Noise rise'];
  setPill('pl-cell', ...cell);
  const pend = Object.keys(st.alarm_status?.pending || {});
  setPill('pl-alarm', alarm ? (alarm.severity === 'MAJOR' ? 'bad' : 'warn') : pend.length ? 'warn' : 'ok',
    alarm ? `${alarm.severity} · ${alarm.type || ''}` : pend.length ? `${pend[0]} pending` : 'none');
  const sess = nocSessions().slice(-1)[0];
  const nocTxt = st.noc_running ? `working (turn ${sess ? sess.items.filter(e => e.type === 'noc_turn_start').length : 0})` : sess?.end ? (sess.end.data.close_code || 'closed').split(':')[0] + ' closed' : 'idle';
  setPill('pl-noc', st.noc_running ? 'warn' : sess?.end ? 'ok' : '', nocTxt);
  setPill('pl-ar', st.agent?.busy ? 'act' : blk.length ? 'act' : '', (st.agent?.busy ? 'deciding…' : blk.length ? `blocks ${rangesTxt(blk)}` : st.agent?.status === 'running' ? 'supervising' : 'standby'));
  // controls state
  $('b-jam').textContent = itf.enabled ? 'Jammer OFF' : 'Jammer ON';
  $('b-jam').className = itf.enabled ? '' : 'danger';
  if (document.activeElement?.tagName !== 'INPUT' && itf.prb_start !== undefined && !itf.enabled) { /* keep the operator's inputs */ }
  $('c-auto').checked = !!st.auto_noc;
  $('b-noc').disabled = !!st.noc_running; $('b-nocstop').disabled = !st.noc_running;
  const loop = st.agent?.status === 'running';
  $('b-loop').textContent = `Closed loop: ${loop ? 'ON' : 'off'}`; $('b-loop').className = loop ? 'on' : '';
  $('st-1').className = 'step ' + (st.baseline_at ? 'done' : 'live');
  if (st.baseline_at && !$('sd-1').dataset.busy) $('sd-1').textContent = `Learned ${hhmmss(st.baseline_at)}. Recapture after changing gNB / UE settings.`;
  $('st-2').className = 'step ' + (itf.enabled ? 'live' : '');
  $('st-3').className = 'step ' + (st.noc_running ? 'live' : sess?.end ? 'done' : '');
  $('st-4').className = 'step ' + (blk.length ? 'live' : loop ? 'done' : '');
  // story
  const b = st.baseline_kpis || {}, s = $('story');
  let cls = '', txt;
  if (!u) txt = 'Waiting for the UE to attach and send uplink traffic…';
  else if (!st.baseline_at) { txt = 'Step 1: with the jammer off, capture the clean per-PRB baseline.'; }
  else if (elev.length && !blk.length) {
    cls = 'bad';
    txt = `<b>Interference on PRB ${rangesTxt(elev)}</b> (up to +${fmt(Math.max(...(p.elevated_ranges_detail || []).map(r => r.max_iot_db)), 0)} dB). ` +
      `The scheduler is not interference-aware: the UE's transport blocks span ~${fmt((p.ul_prbs_used_avg || 0) * onInt / 100, 0)} jammed PRBs ` +
      `(of ~${fmt(p.ul_prbs_used_avg, 0)}), so every block is decoded at a low SINR → ` +
      `MCS ${fmt(u.ul_mcs, 0)} (was ${fmt(b.ul_mcs, 0)}), BLER ${fmt(bler, 0)}%, UL ${fmt(u.ul_brate_mbps, 0)} Mbps (was ${fmt(b.ul_brate_mbps, 0)}).` +
      (alarm ? ` Alarm ${alarm.id} classified as <b>${esc(alarm.type || '')}</b> (${esc(alarm.severity)}) → SOP ${esc(alarm.sop || '')}.` : ' Alarm pending (persistence filter).') + (st.noc_running ? ' NOC agent is diagnosing.' : '');
  } else if (elev.length && blk.length) {
    cls = 'act';
    txt = `<b>AgentRAN keeps PUSCH off PRB ${rangesTxt(blk)}.</b> The jammer is still there, but ${fmt((p.ul_prbs_used_avg || 0) * (onInt || 0) / 100, 0)} of the UE's ~${fmt(p.ul_prbs_used_avg, 0)} PRBs touch it → ` +
      `MCS ${fmt(u.ul_mcs, 0)}, BLER ${fmt(bler, 0)}%, UL ${fmt(u.ul_brate_mbps, 0)} Mbps. PUSCH must be contiguous, so the UE uses the largest free segment.`;
  } else if (alarm?.type === 'RAN-004' || (st.alarm_status?.matching || {})['RAN-004']) {
    const f = st.alarm_status?.features || {};
    cls = 'bad';
    txt = `<b>Wideband noise rise</b> on ${fmt(100 * (f.elevated_3db_fraction || 0), 0)}% of the PRBs (carrier IoT ${fmt(f.carrier_iot_db)} dB), no PRB range above 12 dB → ` +
      `<b>RAN-004</b>, SOP <span class="mono">ran_high_rtwp_resolution</span>. Blocking PRBs cannot help. SINR ${fmt(u.ul_sinr_db)} dB (was ${fmt(b.ul_sinr_db)}), BLER ${fmt(bler, 0)}%.`;
  } else if (blk.length) {
    cls = 'act'; txt = `Interference is gone but PRB ${rangesTxt(blk)} are still blocked. ` + (loop ? 'AgentRAN (closed loop) will release them at its next evaluation.' : 'Turn the closed loop on or clear the blocks.');
  } else {
    cls = 'ok';
    txt = `<b>Clean cell.</b> The UE uses ~${fmt(p.ul_prbs_used_avg, 0)} PRBs per slot at MCS ${fmt(u.ul_mcs, 0)}, SINR ${fmt(u.ul_sinr_db)} dB, BLER ${fmt(bler, 0)}%, UL ${fmt(u.ul_brate_mbps, 0)} Mbps.` +
      (itf.enabled ? '' : ' Next: switch the jammer on (step 2).');
  }
  s.className = 'story ' + cls; s.innerHTML = txt;
}

// ------------------------------------------------------------------ PRB chart (IoT bars on top, PUSCH usage below)
function drawPRB(st) {
  const [g, W, H] = canvasCtx($('c-prb')); const p = prbOf(st);
  if (!p.iot_db) { g.fillStyle = '#8a96a8'; g.fillText('waiting for per-PRB counters (capture a baseline first)…', 10, 20); return; }
  const n = p.iot_db.length, L = 40, R = 6, T = 14, B = 16, gap = 10;
  const hTop = (H - T - B - gap) * 0.68, hBot = H - T - B - gap - hTop, yB0 = T + hTop + gap;
  const w = (W - L - R) / n, x = i => L + i * w;
  const lo = -5, hi = 35, y = v => T + hTop * (1 - (Math.max(lo, Math.min(hi, v)) - lo) / (hi - lo));
  // blocked shading (both strips)
  g.fillStyle = 'rgba(192,132,252,.20)';
  (st.blocklist?.ul || []).forEach(([a, b]) => { g.fillRect(x(a), T - 4, (b - a) * w, H - T - B + 4); });
  g.strokeStyle = '#c084fc'; g.lineWidth = 1;
  (st.blocklist?.ul || []).forEach(([a, b]) => { g.strokeRect(x(a) + .5, T - 4 + .5, (b - a) * w - 1, H - T - B + 3); g.fillStyle = '#d8b8ff'; g.fillText('blocked', x(a) + 3, T + 6); });
  // jammer ground truth marker
  const itf = st.interferer?.settings?.interference || {};
  if (itf.enabled) { g.fillStyle = '#fb7185'; g.fillRect(x(itf.prb_start), 2, (itf.prb_stop - itf.prb_start) * w, 3); g.fillText('jammer', x(itf.prb_stop) + 3, 9); }
  // grid + axis
  g.strokeStyle = '#1d2533'; g.fillStyle = '#8a96a8'; g.lineWidth = 1;
  for (let v = 0; v <= 30; v += 10) { g.beginPath(); g.moveTo(L, y(v)); g.lineTo(W - R, y(v)); g.stroke(); g.fillText(v + ' dB', 4, y(v) + 4); }
  g.setLineDash([4, 3]); g.strokeStyle = '#fb7185'; g.beginPath(); g.moveTo(L, y(IOT_THR)); g.lineTo(W - R, y(IOT_THR)); g.stroke(); g.setLineDash([]);
  // IoT bars
  for (let i = 0; i < n; i++) {
    const v = p.iot_db[i]; if (v === null) continue;
    g.fillStyle = v > IOT_THR ? '#fb7185' : '#22c3d6';
    const y0 = y(0), y1 = y(v); g.fillRect(x(i) + .5, Math.min(y0, y1), Math.max(1, w - 1), Math.max(1, Math.abs(y1 - y0)));
  }
  // PUSCH usage strip
  g.fillStyle = '#8a96a8'; g.fillText('UE', 4, yB0 + 10); g.fillText('PUSCH', 4, yB0 + 22);
  g.strokeStyle = '#1d2533'; g.strokeRect(L, yB0, W - L - R, hBot);
  const use = p.pusch_use || [];
  for (let i = 0; i < n; i++) {
    const u = use[i] || 0; if (u <= 0.005) continue;
    const onBad = (p.iot_db[i] ?? 0) > IOT_THR;
    g.fillStyle = onBad ? '#f97316' : '#4ade80';
    g.fillRect(x(i) + .5, yB0 + hBot * (1 - u), Math.max(1, w - 1), hBot * u);
  }
  g.fillStyle = '#8a96a8';
  for (let i = 0; i <= n; i += 10) g.fillText(i, x(i) - 4, H - 3);
  g.fillText('PRB', W - 28, H - 3);
}

// ------------------------------------------------------------------ waterfalls on a fixed 3-minute time axis
function heatIoT(v) {
  const t = Math.max(0, Math.min(1, (v + 2) / 30));
  const s = [[13, 17, 23], [25, 60, 110], [63, 176, 255], [240, 160, 32], [255, 90, 90]];
  const xx = t * (s.length - 1), i = Math.floor(xx), f = xx - i, a = s[i], b = s[Math.min(i + 1, s.length - 1)];
  return `rgb(${a.map((c, k) => Math.round(c + (b[k] - c) * f)).join(',')})`;
}
function drawWF(id, rows, key, color) {
  const [g, W, H] = canvasCtx($(id));
  const now = Date.now() / 1000, t0 = now - WIN, L = 30, R = 4;
  g.fillStyle = '#0b1018'; g.fillRect(L, 0, W - L - R, H);
  if (!rows.length) { g.fillStyle = '#8a96a8'; g.fillText('no data yet', L + 8, 16); return; }
  const n = (rows[rows.length - 1][key] || []).length || 106, w = (W - L - R) / n;
  const y = t => H * (t - t0) / WIN;
  for (let j = 0; j < rows.length; j++) {
    const r = rows[j], v = r[key]; if (!v || r.t < t0) continue;
    const ya = y(r.t - 0.5), yb = y(r.t), hh = Math.max(1, yb - ya + 0.6);
    for (let i = 0; i < n; i++) { if (v[i] === null || v[i] === undefined) continue; const c = color(v[i]); if (!c) continue; g.fillStyle = c; g.fillRect(L + i * w, ya, Math.ceil(w), hh); }
  }
  // blocked periods (violet outline)
  const tl = blockTimeline(); g.strokeStyle = '#c084fc'; g.lineWidth = 1.2;
  for (let k = 0; k < tl.length; k++) {
    const a = Math.max(tl[k].t, t0), b = k + 1 < tl.length ? tl[k + 1].t : now; if (b < t0) continue;
    tl[k].r.forEach(([s, e]) => g.strokeRect(L + s * w + .5, y(a), (e - s) * w - 1, Math.max(1, y(b) - y(a))));
  }
  g.fillStyle = '#8a96a8'; g.fillText('-3m', 2, 10); g.fillText('now', 2, H - 3);
}

// ------------------------------------------------------------------ KPI lanes (each KPI gets its own scale)
function drawKPI(st) {
  const [g, W, H] = canvasCtx($('c-kpi')); const k = (st.history?.kpm || []).filter(r => r.nof_ues > 0);
  const now = Date.now() / 1000, t0 = now - WIN, L = 92, R = 8, B = 14;
  const x = t => L + (W - L - R) * (t - t0) / WIN;
  const maxBr = Math.max(40, ...k.map(r => r.ul_brate_mbps || 0)) * 1.1;
  const lanes = [
    { key: 'ul_sinr_db', name: 'SINR', unit: 'dB', max: 35, c: '#22c3d6', base: st.baseline_kpis?.ul_sinr_db },
    { key: 'ul_mcs', name: 'MCS', unit: '', max: 28, c: '#fbbf24', base: st.baseline_kpis?.ul_mcs },
    { key: 'ul_bler_pct', name: 'BLER', unit: '%', max: 60, c: '#fb7185' },
    { key: 'ul_brate_mbps', name: 'UL', unit: 'Mbps', max: maxBr, c: '#4ade80', base: st.baseline_kpis?.ul_brate_mbps },
  ];
  const TOPM = 36, lh = (H - B - TOPM) / lanes.length;
  // event markers across all lanes
  let lastX = -1e9, row = 0;
  markers().filter(m => m.t >= t0).forEach(m => {
    g.strokeStyle = m.c; g.globalAlpha = .55; g.beginPath(); g.moveTo(x(m.t), 0); g.lineTo(x(m.t), H - B); g.stroke(); g.globalAlpha = 1;
    const px = Math.min(x(m.t) + 2, W - 70); row = px - lastX < 75 ? (row + 1) % 3 : 0; lastX = px;
    g.fillStyle = m.c; g.fillText(m.l, px, 11 + row * 11);
  });
  const last = k[k.length - 1] || {};
  lanes.forEach((ln, i) => {
    const top = TOPM + i * lh + 3, h = lh - 6, y = v => top + h * (1 - Math.max(0, Math.min(ln.max, v)) / ln.max);
    g.strokeStyle = '#1d2533'; g.strokeRect(L, top, W - L - R, h);
    if (ln.base !== undefined && ln.base !== null) { g.setLineDash([3, 3]); g.strokeStyle = '#3a4a66'; g.beginPath(); g.moveTo(L, y(ln.base)); g.lineTo(W - R, y(ln.base)); g.stroke(); g.setLineDash([]); }
    g.fillStyle = ln.c; g.font = '600 12px system-ui'; g.fillText(ln.name, 4, top + 13);
    g.font = '600 15px ' + css('--mono'); g.fillText(fmt(last[ln.key], ln.key === 'ul_bler_pct' || ln.key === 'ul_mcs' ? 0 : 1), 4, top + 31);
    g.font = '11px system-ui'; g.fillStyle = '#8a96a8'; g.fillText(ln.unit, 54, top + 31);
    g.strokeStyle = ln.c; g.lineWidth = 1.7; g.beginPath(); let on = false;
    k.forEach(r => { const v = r[ln.key]; if (v === null || v === undefined || r.t < t0) { on = false; return; } const px = x(r.t), py = y(v); on ? g.lineTo(px, py) : g.moveTo(px, py); on = true; });
    g.stroke(); g.lineWidth = 1;
  });
  g.fillStyle = '#8a96a8'; g.fillText('-3 min', L, H - 2); g.fillText('now', W - R - 20, H - 2);
}

// ------------------------------------------------------------------ KPI cards
const CARDS = [
  { id: 'sinr', k: 'UL SINR', unit: 'dB', get: (u) => u?.ul_sinr_db, base: 'ul_sinr_db', hist: 'ul_sinr_db', d: 1, cls: (v, b) => v === null ? '' : (b && v < b - 5 ? 'bad' : 'ok') },
  { id: 'mcs', k: 'UL MCS', unit: '', get: (u) => u?.ul_mcs, base: 'ul_mcs', hist: 'ul_mcs', d: 0, cls: (v) => v === null ? '' : (v < 20 ? 'bad' : 'ok') },
  { id: 'bler', k: 'UL BLER', unit: '%', get: (u) => u?.ul_bler_pct, base: 'ul_bler_pct', hist: 'ul_bler_pct', d: 0, cls: (v) => v === null ? '' : (v > 10 ? 'bad' : 'ok') },
  { id: 'br', k: 'UL throughput', unit: 'Mbps', get: (u) => u?.ul_brate_mbps, base: 'ul_brate_mbps', hist: 'ul_brate_mbps', d: 1, cls: (v, b) => v === null ? '' : (b && v < 0.6 * b ? 'bad' : 'ok') },
];
function renderCards(st) {
  const box = $('cards'), u = ue0(st), b = st.baseline_kpis || {}, p = prbOf(st), hist = st.history?.kpm || [];
  if (!box.dataset.init) {
    box.innerHTML = CARDS.map(c => `<div class="card" id="cd-${c.id}"><div class="ck">${c.k}<span></span></div><div class="cv"></div><div class="cb"></div><div class="spark"><canvas></canvas></div></div>`).join('') +
      ['onint', 'intf', 'blk'].map(id => `<div class="card" id="cd-${id}"><div class="ck"></div><div class="cv"></div><div class="cb"></div><div class="cb"></div></div>`).join('');
    box.dataset.init = 1;
  }
  CARDS.forEach(c => {
    const el = $('cd-' + c.id), v = c.get(u), bv = b[c.base];
    el.className = 'card ' + c.cls(v ?? null, bv);
    el.querySelector('.cv').innerHTML = `${fmt(v, c.d)}<small>${c.unit}</small>`;
    el.querySelector('.cb').textContent = `clean baseline ${fmt(bv, c.d)} ${c.unit}`;
    const [g, W, H] = canvasCtx(el.querySelector('canvas')); const now = Date.now() / 1000, t0 = now - WIN;
    const pts = hist.filter(r => r.t >= t0 && r[c.hist] !== null && r[c.hist] !== undefined); if (pts.length < 2) return;
    const mx = Math.max(...pts.map(r => r[c.hist]), bv || 0, 1);
    g.strokeStyle = { ok: '#4ade80', bad: '#fb7185' }[c.cls(v ?? null, bv)] || '#6c9bff'; g.lineWidth = 1.5; g.beginPath();
    pts.forEach((r, i) => { const px = W * (r.t - t0) / WIN, py = H - 2 - (H - 4) * r[c.hist] / mx; i ? g.lineTo(px, py) : g.moveTo(px, py); }); g.stroke();
  });
  const elev = p.elevated_prb_ranges || [], blk = st.blocklist?.ul || [], onInt = p.ue_on_interfered_pct;
  const set = (id, cls, k, v, l1, l2) => { const el = $('cd-' + id); el.className = 'card ' + cls; el.querySelector('.ck').textContent = k; el.querySelector('.cv').innerHTML = v; const cb = el.querySelectorAll('.cb'); cb[0].textContent = l1; cb[1].textContent = l2; };
  const used = p.ul_prbs_used_avg || 0, onN = used * (onInt || 0) / 100;
  set('onint', onN >= 3 ? 'bad' : 'ok', 'UE PRBs on interfered PRBs', `${fmt(onN, 0)}<small>of ${fmt(used, 0)}</small>`, `${fmt(onInt ?? 0, 0)}% of the UE's PUSCH PRBs per slot`, 'from the PHY tap usage map');
  const mx = Math.max(0, ...(p.elevated_ranges_detail || []).map(r => r.max_iot_db));
  set('intf', elev.length ? 'bad' : 'ok', 'Interfered PRBs (IoT > 12 dB)', elev.length ? `<span style="font-size:20px">${rangesTxt(elev)}</span>` : 'none', elev.length ? `max IoT +${fmt(mx, 0)} dB` : `carrier mean IoT ${fmt(p.mean_iot_db)} dB`, `RTWP ${fmt(p.rtwp_dbm)} dBm`);
  set('blk', blk.length ? 'act' : '', 'Blocked by AgentRAN', blk.length ? `<span style="font-size:20px">${rangesTxt(blk)}</span>` : 'none', blk.length ? `${blk.reduce((s, [a, c]) => s + c - a, 0)} of 106 PRBs` : 'full carrier schedulable', `closed loop ${st.agent?.status === 'running' ? 'on' : 'off'}`);
}

// ------------------------------------------------------------------ render loop
function renderOverview() {
  const st = APP.st; if (!st || !$('p-ov').classList.contains('on')) return;
  renderTop(st); drawPRB(st);
  const rows = st.history?.prb || [];
  drawWF('c-wf-iot', rows, 'iot_db', v => heatIoT(v));
  drawWF('c-wf-use', rows, 'pusch_use', v => v > 0.02 ? `rgba(74,222,128,${0.15 + 0.85 * Math.min(1, v)})` : null);
  drawKPI(st); renderCards(st);
}
onState(renderOverview);
window.addEventListener('resize', renderOverview);
window.addEventListener('pageopen', renderOverview);
window.addEventListener('DOMContentLoaded', wireControls);
