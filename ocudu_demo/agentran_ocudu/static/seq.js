// Sequence diagram (UML-style) of messages between components, plus helpers shared by the detail pages.
'use strict';

/** Build [{ev, m}] rows from events: every message an event stands for, in time order. */
function messageRows(events, { lanes = null, tools = true, reads = true } = {}) {
  const rows = [];
  events.forEach((ev, i) => {
    if (!tools && (ev.type === 'noc_tool_result' || ev.type === 'agent_tool_result')) return;
    // routine reads of the closed loop (get_kpm_snapshot / get_prb_blocklist) every cycle
    if (!reads && (ev.type === 'agent_tool_call' || ev.type === 'agent_tool_result') && ev.data.name.startsWith('get_')) return;
    if (!reads && ev.type === 'agent_thinking' && ev.data.trigger === 'periodic') {
      const dec = events.slice(i + 1).find(e => e.type === 'agent_decision');
      if (dec && !dec.data.changed) return;
    }
    if (!reads && ev.type === 'agent_decision' && ev.data.trigger === 'periodic' && !ev.data.changed) return;
    eventMessages(ev, events[i - 1]).forEach(m => {
      if (lanes && (!lanes.includes(m.src) || !lanes.includes(m.dst))) return;
      rows.push({ ev, m });
    });
  });
  return rows;
}

/** SVG sequence diagram. lanes: ordered lane ids. onPick(row) is called when a message is clicked. */
function seqDiagram(container, rows, lanes, { width = null, onPick = null, rowH = 22, maxRows = 400 } = {}) {
  rows = rows.slice(-maxRows);
  const W = width || Math.max(480, container.clientWidth - 8), TW = 58, lw = (W - TW) / lanes.length;
  const lx = id => TW + lw * (lanes.indexOf(id) + 0.5), H = 16 + rows.length * rowH + 10;
  // lane headers in their own sticky strip so they stay visible while scrolling
  let h = `<div class="seqhead"><svg width="${W}" height="26" xmlns="http://www.w3.org/2000/svg" font-family="system-ui">`;
  lanes.forEach(id => {
    const x = lx(id), c = LANES[id]?.color || '#888';
    h += `<rect x="${x - lw / 2 + 3}" y="3" width="${lw - 6}" height="20" rx="5" fill="#151c29" stroke="${c}"/>`;
    h += `<text x="${x}" y="17" text-anchor="middle" fill="${c}" font-weight="700" font-size="11">${esc(LANES[id]?.short || LANES[id]?.name || id)}</text>`;
  });
  h += '</svg></div>';
  let s = `<svg width="${W}" height="${H}" xmlns="http://www.w3.org/2000/svg" font-family="system-ui" font-size="11">`;
  lanes.forEach(id => { const x = lx(id); s += `<line x1="${x}" y1="0" x2="${x}" y2="${H}" stroke="#263247" stroke-dasharray="3 4"/>`; });
  rows.forEach((r, i) => {
    const y = 18 + i * rowH, x1 = lx(r.m.src), x2 = lx(r.m.dst), c = KIND_COLOR[r.m.kind] || '#ccc';
    s += `<g class="msg" data-i="${i}"><rect class="hl" x="0" y="${y - 12}" width="${W}" height="${rowH}" fill="transparent"/>`;
    s += `<text x="2" y="${y + 3}" fill="#6b778a" font-family="monospace" font-size="10">${hhmmss(r.ev.t)}</text>`;
    if (r.m.src === r.m.dst) {
      s += `<path d="M${x1} ${y - 4} h18 v8 h-18" fill="none" stroke="${c}" stroke-width="1.4"/>`;
      s += `<text x="${x1 + 22}" y="${y + 3}" fill="#c9d4df">${esc(short(r.m.label, 70))}</text>`;
    } else {
      const dir = x2 > x1 ? 1 : -1;
      s += `<line x1="${x1}" y1="${y}" x2="${x2 - dir * 6}" y2="${y}" stroke="${c}" stroke-width="1.6"/>`;
      s += `<path d="M${x2} ${y} l${-dir * 7} -4 v8 z" fill="${c}"/>`;
      const span = Math.abs(x2 - x1), maxc = Math.max(14, Math.floor((span + lw * 1.4) / 5.6));
      const label = short(r.m.label, maxc), tw = label.length * 5.7;
      const tx = Math.max(TW, Math.min(Math.min(x1, x2) + 6, W - tw - 4)); // keep the label inside the frame
      s += `<text x="${tx}" y="${y - 4}" fill="#c9d4df">${esc(label)}</text>`;
    }
    s += `</g>`;
  });
  s += '</svg>';
  container.innerHTML = h + s;
  if (onPick) container.querySelectorAll('.msg').forEach(g => g.addEventListener('click', () => onPick(rows[+g.dataset.i])));
}

/** Re-render helper that keeps <details data-k> open/closed state and the scroll position. */
function keepOpen(el, html, { stickBottom = false } = {}) {
  const open = new Set([...el.querySelectorAll('details[data-k]')].filter(d => d.open).map(d => d.dataset.k));
  const closed = new Set([...el.querySelectorAll('details[data-k]')].filter(d => !d.open).map(d => d.dataset.k));
  const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 40, top = el.scrollTop;
  el.innerHTML = html;
  el.querySelectorAll('details[data-k]').forEach(d => { if (open.has(d.dataset.k)) d.open = true; else if (closed.has(d.dataset.k)) d.open = false; });
  el.scrollTop = stickBottom && atBottom ? el.scrollHeight : top;
}
const det = (k, summary, body, open = false) => `<details data-k="${esc(k)}"${open ? ' open' : ''}><summary>${summary}</summary>${body}</details>`;
const preBlock = t => `<pre>${esc(t)}</pre>`;
function payloadView(ev) {
  return `<div class="sec"><div class="st">${esc(ev.type)} · ${hhmmss(ev.t)}</div>${preBlock(JSON.stringify(ev.data, null, 2))}</div>`;
}
