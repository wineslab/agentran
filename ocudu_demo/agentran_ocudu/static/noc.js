// NOC reasoning agent page: incident, prompts (recipe system prompt + incident + SOP), each ReAct step, message flow.
'use strict';
let nocSel = null; // index of the selected session (null = latest)

function nocRender() {
  if (!$('p-noc').classList.contains('on')) return;
  const sessions = nocSessions(), info = APP.info?.noc;
  const idx = nocSel === null ? sessions.length - 1 : nocSel, s = sessions[idx];
  $('noc-sessions').innerHTML = sessions.map((x, i) => `<button class="${i === idx ? 'on' : ''}" data-i="${i}">${esc(x.start.data.incident?.incident_identifier)} · ${hhmmss(x.start.t)}${x.end ? ' · ' + esc((x.end.data.close_code || 'closed').split(':')[0]) : ' · running'}</button>`).join('');
  $('noc-sessions').querySelectorAll('button').forEach(b => b.onclick = () => { nocSel = +b.dataset.i; nocRender(); });
  const pl = $('noc-pl');
  pl.className = 'pill ' + (!s ? '' : s.end ? 'ok' : 'warn');
  pl.querySelector('.v').textContent = !s ? 'none yet' : s.end ? (s.end.data.close_code || 'closed').split(':')[0] : 'running';

  // ---------------- inputs: incident, prompts, SOP
  let inp = '';
  if (s) {
    const inc = s.start.data.incident || {};
    inp += `<div class="sec"><div class="st">Incident (built from the live alarm)</div><table class="kv">${Object.entries(inc).map(([k, v]) => `<tr><td>${esc(k)}</td><td>${esc(v)}</td></tr>`).join('')}</table></div>`;
    inp += `<div class="sec"><div class="st">Model</div><span class="chip">${esc(s.start.data.model)}</span> <span class="via">recipe ${esc(s.start.data.recipe)}</span></div>`;
    const caps = s.start.data.capabilities;
    if (caps) inp += `<div class="sec"><div class="st">RAN controller capabilities (discovered from ${esc(caps.controller)})</div>${caps.actions.map(x => `<span class="chip ar">${esc(x.config_type)}</span> `).join('')}${det('caps', 'Published descriptor (becomes the apply_configuration enum and description)', preBlock(JSON.stringify(caps, null, 1)))}</div>`;
    inp += `<div class="sec"><div class="st">Prompts sent to the LLM</div>` +
      det('sys', 'System prompt (recipe DEFAULT_SYSTEM + summary request)', preBlock(s.start.data.system)) +
      det('usr', 'User prompt (recipe prompt_incident.yaml: incident fields + SOP)', preBlock(s.start.data.user)) + `</div>`;
  } else {
    inp += `<div class="empty">No incident yet. Switch the jammer on; when the alarm is raised, press <b>Run NOC agent</b> (or tick auto-run).</div>`;
    if (info) inp += `<div class="sec"><div class="st">Prompt template</div>` + det('sys', 'System prompt', preBlock(info.system)) + det('usr', 'User prompt with SOP (example incident)', preBlock(info.user_template)) + `</div>`;
  }
  if (info) inp += `<div class="sec"><div class="st">SOP · ${esc(info.sop_key)}</div>${det('sop', 'Standard operating procedure from the recipe', preBlock(info.sop))}</div>`;
  keepOpen($('noc-in'), inp);

  // ---------------- reasoning steps
  let st = '';
  if (s) {
    const alarmEv = [...APP.events].reverse().find(e => e.type === 'alarm_raised' && e.t <= s.start.t + 1);
    if (alarmEv) {
      const a = alarmEv.data;
      st += `<div class="stepc alarm"><div class="sh">Alarm ${esc(a.id)} ${esc(a.severity)} · classified as <span class="chip bad">${esc(a.type || '?')}</span><span class="t">${hhmmss(alarmEv.t)}</span></div><div>${esc(a.text)}</div>`
        + (a.evidence ? `<div class="via" style="margin-top:4px">Detection rule matched on (<a href="#/catalogue">catalogue</a>):</div><ul class="evid">${a.evidence.map(x => `<li class="mono">${esc(x)}</li>`).join('')}</ul>` : '')
        + (a.probable_causes ? `<div class="via">Probable causes: ${esc(a.probable_causes.join('; '))}</div>` : '') + `</div>`;
    }
    st += `<div class="stepc"><div class="sh">Incident opened · SOP ${esc(s.start.data.sop_key)}<span class="t">${hhmmss(s.start.t)}</span></div><div class="via">The SOP comes from the alarm type${alarmEv?.data?.type ? ' ' + esc(alarmEv.data.type) : ''}. The recipe prompt, its 17 tool schemas and the SOP are sent to Nemotron; the agent then calls tools turn by turn. The counters each tool returns are chosen by the alarm type from the counter catalogue.</div></div>`;
    const turns = s.items.filter(e => e.type === 'noc_turn');
    const lastTurn = turns.length ? turns[turns.length - 1].data.turn : 0;
    s.items.forEach(e => {
      const d = e.data;
      if (e.type === 'noc_turn_start' && !turns.find(t => t.data.turn === d.turn)) st += `<div class="stepc llm"><div class="sh">Turn ${d.turn} · Nemotron is thinking <span class="spin"></span><span class="t">${hhmmss(e.t)}</span></div></div>`;
      if (e.type === 'noc_turn') {
        st += `<div class="stepc llm"><div class="sh">Turn ${d.turn} · LLM reasoning<span class="t">${hhmmss(e.t)} · ${d.seconds} s</span></div>` +
          det(`r${s.start.t}-${d.turn}`, `Reasoning (${(d.reasoning || '').length} chars)`, preBlock(d.reasoning || '(none)'), d.turn === lastTurn && !s.end) +
          (d.content && d.content.trim() && d.n_calls ? `<div style="margin-top:4px">${esc(d.content).slice(0, 1500).replace(/\n/g, '<br>')}</div>` : '') + `</div>`;
      }
      if (e.type === 'noc_tool_call') {
        const b = NOC_TOOL_BACKEND[d.name] || 'noc', res = s.items.find(r => r.type === 'noc_tool_result' && r.data.turn === d.turn && r.data.name === d.name && r.t >= e.t);
        const hand = d.name === 'apply_configuration';
        st += `<div class="stepc ${hand ? 'hand' : 'tool'}"><div class="sh"><span class="chip ${hand ? 'ar' : ''}">${esc(d.name)}</span><span class="via">answered by ${esc(NOC_TOOL_VIA[b])}</span><span class="t">${hhmmss(e.t)}</span></div>` +
          `<div class="mono" style="font-size:11.5px;color:#9fb0c6">${esc(JSON.stringify(d.arguments))}</div>` +
          (res ? det(`t${e.t}`, b === 'cat' ? 'Live answer · counters by role, deviations highlighted' : 'Live answer', b === 'cat' ? `<pre>${corrHtml(res.data.result)}</pre>` : preBlock(res.data.result), hand || b === 'cat') : '<div class="via">waiting for the answer…</div>');
        if (hand) {
          const dec = s.ar.find(a => a.t >= e.t) || APP.events.find(a => a.type === 'agent_decision' && a.data.trigger === 'noc' && a.t >= e.t);
          const th = APP.events.find(a => a.type === 'agent_thinking' && a.data.trigger === 'noc' && a.t >= e.t && a.t < e.t + 30);
          if (th?.data?.evidence) st += `<div class="via" style="margin-top:6px">Evidence handed over with the intent:</div><pre>${esc(JSON.stringify(th.data.evidence, null, 1))}</pre>`;
          if (th?.data?.findings?.length) st += `<div class="via" style="margin-top:6px">Investigation handed over: ${th.data.findings.map(f => `<span class="chip">${esc(f.step + ' ' + f.tool)}</span>`).join(' ')} (PRB positions withheld)</div>`;
          if (dec) st += `<div style="margin-top:6px">→ <a href="#/agentran">AgentRAN</a> decided <span class="chip ar">${esc(dec.data.decision?.action)} ${esc(rangesTxt(dec.data.applied_ranges))}</span> in ${dec.data.llm_seconds} s: ${esc(dec.data.decision?.reasoning || '')}</div>`;
        }
        st += `</div>`;
      }
      if (e.type === 'noc_end') st += `<div class="stepc end"><div class="sh">Resolved · <span class="chip ok">${esc(d.close_code || 'no close code')}</span><span class="t">${hhmmss(e.t)}</span></div><div style="margin-top:4px">${esc(d.final || '').replace(/\n/g, '<br>')}</div></div>`;
      if (e.type === 'noc_error') st += `<div class="stepc err"><div class="sh">Error<span class="t">${hhmmss(e.t)}</span></div>${esc(d.error)}</div>`;
    });
  }
  keepOpen($('noc-steps'), `<h2 style="margin-bottom:8px">Reasoning steps</h2>` + (st || '<div class="empty">The steps of the session appear here.</div>'), { stickBottom: true });

  // ---------------- side: message flow + tool catalogue
  const side = $('noc-side');
  if (!side.querySelector('#noc-seq')) side.innerHTML = `<h2>Message flow</h2><div class="note" style="margin:2px 0 6px">this session · click a message for its payload</div><div class="seq" id="noc-seq"></div><div id="noc-pay"></div><h2 style="margin-top:10px">Recipe tools</h2><div class="note" style="margin:2px 0 6px">17 schemas from prompt_incident.yaml · used in this session highlighted</div><div class="tools" id="noc-tools"></div>`;
  if (s) {
    const evs = [s.start, ...s.items, ...APP.events.filter(e => e.type === 'alarm_raised' && Math.abs(e.t - s.start.t) < 30)].sort((a, b) => a.t - b.t);
    seqDiagram($('noc-seq'), messageRows(evs), ['mon', 'noc', 'llm', 'cat', 'shim', 'ar', 'op'], { onPick: r => { $('noc-pay').innerHTML = payloadView(r.ev); } });
  } else $('noc-seq').innerHTML = '<div class="empty">No session yet.</div>';
  const used = {}; (s?.items || []).forEach(e => { if (e.type === 'noc_tool_call') used[e.data.name] = (used[e.data.name] || 0) + 1; });
  $('noc-tools').innerHTML = (info?.tools || []).map(t => { const f = t.function; return `<div class="tool ${used[f.name] ? 'used' : ''}" title="${esc(f.description)}"><span class="n">${esc(f.name)}</span><span class="d">${esc(NOC_TOOL_VIA[NOC_TOOL_BACKEND[f.name] || 'noc'])}</span><span class="c">${used[f.name] ? '×' + used[f.name] : ''}</span></div>`; }).join('');
}
onEvents(() => nocRender());
window.addEventListener('pageopen', async e => { if (e.detail === 'p-noc') { if (!APP.info) await loadInfo(); nocRender(); } });
