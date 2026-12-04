// AgentRAN PRB interference agent page: intent, guardrails, MCP tools, every sense -> decide -> act -> verify cycle.
'use strict';

function kpiDelta(o) {
  if (!o) return '';
  const row = (k, l, d = 1) => `<tr><td>${l}</td><td class="mono">${fmt(o.before?.[k], d)}</td><td class="mono">→ ${fmt(o.after?.[k], d)}</td></tr>`;
  return `<table class="kv" style="width:auto">${row('ul_sinr_db', 'UL SINR dB')}${row('ul_mcs', 'UL MCS', 1)}${row('ul_bler_pct', 'UL BLER %')}${row('ul_brate_mbps', 'UL Mbps')}</table>`;
}
function prbBar(blk, use, elev) {
  // 106 PRBs as a strip: blocked (violet), interfered (red tick), UE usage (green height)
  let s = `<svg viewBox="0 0 530 60" width="100%" style="display:block">`;
  for (let i = 0; i < 106; i++) {
    const x = i * 5, b = blk.some(([a, c]) => i >= a && i < c), e = elev.some(([a, c]) => i >= a && i < c), u = use?.[i] || 0;
    s += `<rect x="${x}" y="6" width="4.4" height="34" fill="${b ? '#3b2a63' : '#141b28'}"/>`;
    if (u > 0.01) s += `<rect x="${x}" y="${40 - 34 * u}" width="4.4" height="${34 * u}" fill="${e ? '#f97316' : '#4ade80'}" opacity=".85"/>`;
    if (e) s += `<rect x="${x}" y="1" width="4.4" height="4" fill="#fb7185"/>`;
  }
  for (let i = 0; i <= 100; i += 20) s += `<text x="${i * 5}" y="54" fill="#8a96a8" font-size="9">${i}</text>`;
  return s + '</svg>';
}

function arRender() {
  if (!$('p-ar').classList.contains('on')) return;
  const info = APP.info?.agentran, st = APP.st || {}, cycles = arCycles();
  const loop = st.agent?.status === 'running', blk = st.blocklist?.ul || [];
  const pl = $('ar-pl'); pl.className = 'pill ' + (st.agent?.busy ? 'act' : loop ? 'ok' : '');
  pl.querySelector('.v').textContent = st.agent?.busy ? 'deciding…' : loop ? 'closed loop' : 'on demand';

  // ---------------- inputs
  let inp = `<div class="sec"><div class="st">Intent (SharedState)</div><div class="story act" style="margin:0">${esc(st.agent?.intent || info?.intent || '')}</div></div>`;
  inp += `<div class="sec"><div class="st">How it runs</div><div class="via">• <b>On demand</b>: the NOC agent's <span class="chip">apply_configuration</span> hands over the mitigation.<br>• <b>Closed loop</b>: every ${info?.config?.decision_interval_s ?? 20} s while its status is <i>running</i> (it also releases PRBs once the interference is gone).</div></div>`;
  if (info) {
    const c = info.config;
    inp += `<div class="sec"><div class="st">Guardrails (code, not LLM)</div><table class="kv">
      <tr><td>max blocked</td><td>${Math.round(c.max_block_fraction * 100)}% of ${c.nof_prb} PRBs (larger plans are rejected)</td></tr>
      <tr><td>ranges</td><td>clamped to 0-${c.nof_prb}, merged, malformed dropped</td></tr>
      <tr><td>interfered PRB</td><td>IoT &gt; ${c.iot_threshold_db} dB over the clean baseline</td></tr>
      <tr><td>verify</td><td>KPIs re-read ${c.settle_s} s after every change</td></tr></table></div>`;
    inp += `<div class="sec"><div class="st">MCP tools (mcp_ocudu.py)</div><div class="tools">${(info.mcp_tools || []).map(t => `<div class="tool" title="${esc(t.description)}"><span class="n">${esc(t.name)}</span></div>`).join('')}</div></div>`;
    inp += `<div class="sec"><div class="st">Prompt</div>${det('arsys', 'System prompt', preBlock(info.system))}</div>`;
  }
  keepOpen($('ar-in'), inp);

  // ---------------- cycles (newest first)
  let out = `<h2 style="margin-bottom:8px">Decision cycles <span class="note">sense → decide → guardrails → act → verify</span></h2>`;
  if (!cycles.length) out += '<div class="empty">No decision yet. It runs when the NOC agent hands over, when you press <b>Evaluate now</b>, or in closed loop.</div>';
  [...cycles].reverse().slice(0, 25).forEach((c, idx) => {
    const th = c.thinking?.data || {}, dc = c.decision?.data, k = `c${c.t}`;
    const trig = dc?.trigger || th.trigger || '?';
    if (!c.thinking) { // operator clear
      out += `<div class="stepc"><div class="sh">Operator cleared all blocks<span class="t">${hhmmss(c.t)}</span></div></div>`; return;
    }
    if (dc && !dc.changed && trig === 'periodic') { // routine check, nothing changed: one line
      out += `<div class="stepc"><div class="sh">Closed-loop check <span class="chip ar">${esc(dc.decision?.action)}</span> <span class="via">no change · ${esc(rangesTxt(dc.applied_ranges))}</span><span class="t">${hhmmss(c.t)} · LLM ${dc.llm_seconds} s</span></div>` +
        `<div class="via">“${esc(dc.decision?.reasoning || '')}”</div>${det(k + 'p', 'Prompt', preBlock(th.user || ''))}${det(k + 'r', 'LLM reasoning', preBlock(dc.reasoning || ''))}</div>`;
      return;
    }
    const head = dc ? `<span class="chip ar">${esc(dc.decision?.action)} → ${esc(rangesTxt(dc.applied_ranges))}</span> ${dc.changed ? '' : '<span class="via">(no change)</span>'}` : '<span class="via">Nemotron is deciding…</span>';
    out += `<div class="stepc ${dc ? (dc.changed ? 'hand' : 'llm') : 'llm'}"><div class="sh">${trig === 'noc' ? 'NOC hand-over' : trig === 'periodic' ? 'Closed-loop check' : 'Operator request'} ${head}<span class="t">${hhmmss(c.t)}${dc ? ' · LLM ' + dc.llm_seconds + ' s' : ''}</span></div>`;
    if (th.request) out += `<div class="via">request: ${esc(th.request)}</div>`;
    if (th.evidence) out += `<div class="sec"><div class="st">Evidence from the NOC counter correlation</div><table class="kv">${Object.entries(th.evidence).map(([k, v]) => `<tr><td>${esc(k)}</td><td class="mono">${esc(typeof v === 'object' ? JSON.stringify(v) : String(v ?? '—'))}</td></tr>`).join('')}</table><div class="via">PRB positions are withheld: AgentRAN localises the interference from its own live counters.</div></div>`;
    if (th.findings?.length) out += det(k + 'f', `NOC investigation handed over (${th.findings.length} steps, PRB positions withheld)`, preBlock(th.findings.map(f => `Step ${f.step} · ${f.tool}\n${f.result}`).join('\n\n')));
    out += `<div class="sec"><div class="st">1 · Sense (MCP)</div>${c.calls.filter(x => x.type === 'agent_tool_call' && x.t <= (c.thinking?.t || 0) + .01).map(x => `<span class="chip">${esc(x.data.name)}</span> `).join('') || '<span class="via">snapshot</span>'}</div>`;
    out += `<div class="sec"><div class="st">2 · Decide (Nemotron)</div>${det(k + 'p', 'Prompt with live counters', preBlock(th.user || ''))}`;
    if (dc) out += det(k + 'r', `LLM reasoning (${(dc.reasoning || '').length} chars)`, preBlock(dc.reasoning || '')) + `<div style="margin-top:4px">“${esc(dc.decision?.reasoning || '')}”</div>`;
    out += `</div>`;
    if (dc) {
      out += `<div class="sec"><div class="st">3 · Guardrails</div><div class="via">${(dc.guardrail_notes || []).length ? esc(dc.guardrail_notes.join('; ')) : 'passed'} · applied ${esc(rangesTxt(dc.applied_ranges))}</div></div>`;
      const acts = c.calls.filter(x => x.type === 'agent_tool_call' && x.data.name.match(/^(set|clear)_/));
      out += `<div class="sec"><div class="st">4 · Act (MCP → shim → oCUDU remote command)</div>${acts.length ? acts.map(x => `<span class="chip ar">${esc(x.data.name)}(${esc(JSON.stringify(x.data.arguments.ranges ?? []))})</span> → <span class="chip">prb_blocklist_set</span>`).join('<br>') : '<span class="via">nothing to change</span>'}</div>`;
    }
    if (c.verify) out += `<div class="sec"><div class="st">5 · Verify after settle</div><div class="via">${esc(c.verify.data.outcome?.summary || '')}</div>${kpiDelta({ before: dc?.before, after: c.verify.data.after })}</div>`;
    out += `</div>`;
  });
  keepOpen($('ar-steps'), out);

  // ---------------- side: live scheduler state + message flow
  const side = $('ar-side');
  if (!side.querySelector('#ar-seq')) side.innerHTML = `<h2>Scheduler now</h2><div class="note" style="margin:2px 0 4px">violet = blocked · green = UE PUSCH usage · red tick = IoT &gt; 12 dB</div><div id="ar-bar"></div><div id="ar-now" class="via"></div><h2 style="margin-top:10px">Message flow</h2><div class="note" style="margin:2px 0 6px">AgentRAN cycles · click a message for its payload</div><div class="seq" id="ar-seq"></div><div id="ar-pay"></div>`;
  const p = st.snapshot?.prb_interference || {};
  $('ar-bar').innerHTML = prbBar(blk, p.pusch_use, p.elevated_prb_ranges || []);
  $('ar-now').innerHTML = `UL blocklist <b>${esc(rangesTxt(blk))}</b> · UE PUSCH on interfered PRBs ${fmt(p.ue_on_interfered_pct ?? 0, 0)}% · ~${fmt(p.ul_prbs_used_avg, 0)} PRBs/slot`;
  const evs = APP.events.filter(e => e.type.startsWith('agent_') || e.type === 'noc_handover');
  seqDiagram($('ar-seq'), messageRows(evs, { tools: true, reads: false }).slice(-60), ['noc', 'op', 'ar', 'llm', 'mcp', 'shim', 'gnb'], { onPick: r => { $('ar-pay').innerHTML = payloadView(r.ev); } });
}
onEvents(() => arRender());
onState(() => { if ($('p-ar').classList.contains('on')) { const p = APP.st?.snapshot?.prb_interference || {}; const b = $('ar-bar'); if (b) b.innerHTML = prbBar(APP.st.blocklist?.ul || [], p.pusch_use, p.elevated_prb_ranges || []); } });
window.addEventListener('pageopen', async e => { if (e.detail === 'p-ar') { await loadInfo(); arRender(); } });
