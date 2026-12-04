// Counters & alarms page: live classification (counters -> alarm type), live correlation (alarm type -> counters),
// and the counter catalogue itself (telemetry/catalogue.yaml).
'use strict';
let catSel = null, catCorr = null, catCorrT = 0, catBusy = false, catSearch = null;
const ROLE_NAMES = { confirm: 'Confirms the alarm', localise: 'Localises the problem', impact: 'Service impact', rule_out: 'Rules out other causes', mitigation: 'Mitigation state' };

function catTypes() { return Object.entries(APP.info?.catalogue?.alarm_types || {}); }

function catRender() {
  if (!$('p-cat').classList.contains('on') || !APP.info?.catalogue) return;
  const st = APP.st || {}, f = st.alarm_status?.features || {}, matching = st.alarm_status?.matching || {}, pending = st.alarm_status?.pending || {};
  const active = Object.fromEntries((st.alarms || []).map(a => [a.type, a]));
  if (!catSel) catSel = st.alarm?.type || 'RAN-003';
  const sub = st.kpm_subscription || {};
  const pl = $('cat-pl'); pl.className = 'pill ' + (sub.sub ? 'ok' : 'bad');
  pl.querySelector('.v').textContent = sub.sub ? `report #${sub.reports} · every ${sub.sub.report_period_s} s` : 'no subscription';

  // ---------------- left: live classification
  let l = `<h2>Classification</h2><div class="note" style="margin:2px 0 8px">Alarm monitor: every pushed KPM report (window ${sub.sub?.window_s ?? 8} s) is checked against each alarm type's detection rule. Live values from the latest report.</div>`;
  l += `<div class="sec"><div class="st">Features of the latest report</div><table class="kv">${['max_interfered_range_prbs', 'carrier_iot_db', 'elevated_3db_fraction', 'rtwp_rise_db', 'ul_bler_pct', 'ul_sinr_drop_db', 'service_impact', 'ul_blocked_prbs', 'baseline_learned']
    .map(k => `<tr><td class="mono">${k}</td><td class="mono">${typeof f[k] === 'number' ? +f[k].toFixed(2) : esc(String(f[k] ?? '—'))}</td></tr>`).join('')}</table></div>`;
  catTypes().forEach(([id, a]) => {
    const r = evalRule(a.detect, f), act = active[id];
    const skipped = (a.needs_baseline ?? true) && !f.baseline_learned;
    const state = act ? `<span class="chip bad">${esc(act.id)} ${esc(act.severity)}</span>` : pending[id] !== undefined ? `<span class="chip warn">matching ${pending[id]} s / ${a.raise_after_s} s</span>`
      : matching[id] ? `<span class="chip warn">matching</span>` : skipped ? '<span class="via">skipped: no baseline</span>' : '<span class="via">no match</span>';
    l += `<div class="stepc ${act ? 'alarm' : ''} ${id === catSel ? 'sel' : ''}" data-t="${id}" style="cursor:pointer"><div class="sh"><b>${esc(id)}</b>&nbsp;${esc(a.name)}<span class="t">${state}</span></div>`
      + `<div class="via">SOP <span class="mono">${esc(a.sop)}</span> · raise after ${a.raise_after_s} s · clear after ${a.clear_after_s} s</div>`
      + `<div class="rule">${r.leaves.map(leafHtml).join('')}</div></div>`;
  });
  $('cat-left').innerHTML = l;
  $('cat-left').querySelectorAll('[data-t]').forEach(d => d.onclick = () => { catSel = d.dataset.t; catCorr = null; catRender(); catFetch(true); });

  // ---------------- middle: live correlation for the selected type
  const a = APP.info.catalogue.alarm_types[catSel] || {}, C = APP.info.catalogue.counters;
  let m = `<h2>Correlation · ${esc(catSel)}</h2><div class="note" style="margin:2px 0 8px">What the NOC tools return for this alarm type: the catalogue's counters by role, fetched live and compared with the 35 s before the onset${active[catSel] ? '' : ' (no active alarm of this type, so there is no onset to compare with)'}.</div>`;
  m += `<div class="sec"><div class="st">Probable causes</div>${(a.probable_causes || []).map(c => `<div>• ${esc(c)}</div>`).join('')}</div>`;
  if (catCorr && catCorr.alarm_type === catSel) {
    const c = catCorr;
    m += `<div class="sec"><div class="st">Verdict · ${hhmmss(catCorrT)}${c.active_alarm ? ` · onset ${hhmmss(c.active_alarm.onset_t)}` : ''}</div><div>${esc(c.verdict || '')}</div></div>`;
    Object.entries(c.roles || {}).forEach(([role, d]) => {
      m += `<div class="sec"><div class="st">${esc(ROLE_NAMES[role] || role)} <span class="via">→ ${esc({ confirm: 'query_rf_status', localise: 'query_rf_status', impact: 'query_performance', rule_out: 'query_resource_health', mitigation: 'query_rf_status' }[role])}</span></div><table class="kv corr">`
        + Object.entries(d).map(([cid, v]) => `<tr class="${v.status === 'DEVIATES' ? 'dev' : ''}"><td title="${esc(C[cid]?.description || '')}">${esc(v.name)}</td><td class="mono">${esc(typeof v.value === 'object' ? JSON.stringify(v.value) : String(v.value ?? '—'))}${v.unit && typeof v.value !== 'object' && typeof v.value !== 'string' ? ' ' + esc(v.unit) : ''}</td>`
          + `<td class="mono">${v.before_onset !== null && v.before_onset !== undefined ? 'before ' + v.before_onset : ''}</td><td>${v.status === 'info' ? '' : `<span class="chip ${v.status === 'DEVIATES' ? 'bad' : 'ok'}">${esc(v.status.toLowerCase())}</span>`}</td></tr>`).join('') + '</table></div>';
    });
  } else m += '<div class="empty">Fetching live counters…</div>';
  $('cat-mid').innerHTML = m;

  // ---------------- right: the catalogue
  const roleOf = {}; Object.entries(a.counters || {}).forEach(([role, ids]) => ids.forEach(i => { roleOf[i] = role; }));
  const hits = catSearch ? new Set(catSearch.counters.map(c => c.id)) : null;
  let r = `<h2>Counter catalogue</h2><div class="note" style="margin:2px 0 6px">telemetry/catalogue.yaml · ${Object.keys(C).length} counters · role for ${esc(catSel)} shown</div>`
    + `<div class="row" style="margin-bottom:6px"><input id="cat-q" placeholder="symptom, e.g. uplink slow, noise floor high" style="flex:1" value="${esc(catSearch?.symptom || '')}"><button id="cat-go">Find</button></div>`;
  if (catSearch) r += `<div class="via" style="margin-bottom:6px">Best alarm types: ${catSearch.alarm_types.map(t => `<a href="#/catalogue" data-pick="${t}">${t}</a>`).join(', ') || 'none'} · matching counters highlighted (keyword match)</div>`;
  r += '<div class="tools">' + Object.entries(C).map(([cid, c]) => `<div class="tool ${roleOf[cid] ? 'used' : ''} ${hits && hits.has(cid) ? 'hit' : ''}" title="${esc(c.description || '')}"><span class="n">${esc(c.name)}</span><span class="d">${esc(c.unit || '')} · ${esc(c.scope || '')} · ${esc(c.source || '')}${c.related_3gpp ? ' · ' + esc(c.related_3gpp) : ''}</span><span class="c">${roleOf[cid] ? esc(roleOf[cid].replace('_', ' ')) : ''}</span></div>`).join('') + '</div>';
  const q = $('cat-q'), focused = document.activeElement === q, val = q?.value;
  $('cat-right').innerHTML = r;
  if (focused) { const nq = $('cat-q'); nq.value = val; nq.focus(); }
  const go = async () => { const v = $('cat-q').value.trim(); catSearch = v ? await (await fetch('/api/find_counters?symptom=' + encodeURIComponent(v))).json() : null; catRender(); };
  $('cat-go').onclick = go; $('cat-q').onkeydown = e => { if (e.key === 'Enter') go(); };
  $('cat-right').querySelectorAll('[data-pick]').forEach(x => x.onclick = ev => { ev.preventDefault(); catSel = x.dataset.pick; catCorr = null; catRender(); catFetch(true); });
}

async function catFetch(force) {
  if (!$('p-cat').classList.contains('on') || catBusy || (!force && Date.now() - catCorrT * 1000 < 3000)) return;
  catBusy = true;
  try { catCorr = await (await fetch('/api/correlate?alarm_type=' + encodeURIComponent(catSel || ''))).json(); catCorrT = Date.now() / 1000; } catch (e) { /* next poll */ }
  catBusy = false; catRender();
}
onState(() => { if ($('p-cat').classList.contains('on') && document.activeElement?.id !== 'cat-q') { catRender(); catFetch(false); } });
window.addEventListener('pageopen', async e => { if (e.detail === 'p-cat') { if (!APP.info?.catalogue) await loadInfo(); catRender(); catFetch(true); } });
