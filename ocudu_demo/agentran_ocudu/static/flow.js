// Message flow page: one sequence diagram across all components, payload of the clicked message on the right.
'use strict';
const FLOW_LANES = ['op', 'itf', 'gnb', 'shim', 'cat', 'mon', 'noc', 'llm', 'ar', 'mcp'];

function flowRender() {
  if (!$('p-flow').classList.contains('on')) return;
  const box = $('flow-seq'), atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
  const rows = messageRows(APP.events, { tools: $('flow-tools').checked, reads: $('flow-reads').checked });
  if (!rows.length) { box.innerHTML = '<div class="empty">No messages yet.</div>'; return; }
  seqDiagram(box, rows, FLOW_LANES, { maxRows: 500, onPick: r => {
    const m = r.m;
    $('flow-detail').innerHTML = `<div class="sec"><div class="st">Message</div><div><b style="color:${LANES[m.src]?.color}">${esc(LANES[m.src]?.name)}</b> → <b style="color:${LANES[m.dst]?.color}">${esc(LANES[m.dst]?.name)}</b></div><div style="margin-top:4px">${esc(m.label)}</div></div>` + payloadView(r.ev);
  } });
  if (atBottom) box.scrollTop = box.scrollHeight;
}
onEvents(() => flowRender());
window.addEventListener('pageopen', e => { if (e.detail === 'p-flow') { flowRender(); const b = $('flow-seq'); b.scrollTop = b.scrollHeight; } });
window.addEventListener('DOMContentLoaded', () => { $('flow-tools').onchange = flowRender; $('flow-reads').onchange = flowRender; });
