'use strict';
const $ = id => document.getElementById(id);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
// Text with `commands` in backticks.
const rich = v => esc(v).replace(/`([^`]+)`/g, '<code>$1</code>');
const clock = t => new Date(t * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit', second: '2-digit'});
const full = t => new Date(t * 1000).toLocaleString([], {dateStyle: 'medium', timeStyle: 'medium'});
const size = b => b < 1048576 ? 'under 1 MB' : b >= 1073741824 ? (b / 1073741824).toFixed(1) + ' GB' : Math.round(b / 1048576) + ' MB';
const SURE = {certain: 'Confirmed by what Docker recorded.', likely: 'Likely, judging from its exit code and log.',
  unsure: 'A best guess. The evidence does not settle it.'};
let view = 'cases', current = null, overview = null, shown = {}, timer;

function ago(t) {
  const s = Math.max(0, Date.now() / 1000 - t);
  return s < 60 ? 'just now' : s < 3600 ? `${Math.floor(s / 60)} min ago` : s < 86400 ? `${Math.floor(s / 3600)} h ago` : `${Math.floor(s / 86400)} d ago`;
}
// Replace a part of the page only when it changed, so scrolling and selection survive.
function put(id, html) {
  if (shown[id] === html) return false;
  const focused = $(id).contains(document.activeElement) && document.activeElement.dataset.case;
  shown[id] = html; $(id).innerHTML = html;
  if (focused) $(id).querySelector(`[data-case="${focused}"]`)?.focus({preventScroll: true});
  return true;
}
async function api(path, options) {
  const r = await fetch('/api/' + path, options);
  if (r.status === 401 && path !== 'login') { signedOut(); throw new Error('signed out'); }
  return r;
}
function signedOut() {
  clearTimeout(timer); overview = null; shown = {};
  $('app').hidden = true; $('login').hidden = false; $('password').focus();
}
function banner(text) { $('banner').textContent = text; $('banner').hidden = !text; }

async function refresh() {
  clearTimeout(timer);
  try {
    const r = await api('overview');
    if (!r.ok) throw new Error('http ' + r.status);
    overview = await r.json();
    $('login').hidden = true; $('app').hidden = false;
    banner(overview.connected ? '' : overview.problem);
    draw();
  } catch (e) {
    if (e.message === 'signed out') return;
    $('app').hidden = false; banner('Docker Detective is not answering. This page will keep trying.');
  }
  timer = setTimeout(refresh, 5000);
}

const mark = c => ['open', 'noted'].includes(c.status) ? c.severity : c.status;
function entry(c) {
  const times = c.loop ? `Restarting over and over, ${c.count} times` : c.count > 1 ? `Happened ${c.count} times` : '';
  return `<button class="entry ${esc(mark(c))}" data-case="${c.id}" aria-current="${c.id === current}">
    <b>${esc(c.name)}<time>${ago(c.last_at)}</time></b><span>${rich(c.title)}</span>
    ${times ? `<span class="times">${times}</span>` : ''}</button>`;
}
function draw() {
  const {cases, containers} = overview;
  const open = cases.filter(c => c.status === 'open'), noted = cases.filter(c => c.status === 'noted'),
    done = cases.filter(c => ['recovered', 'closed'].includes(c.status));
  const running = containers.filter(c => c.state === 'running').length;
  $('open-count').textContent = open.length; $('run-count').textContent = running;
  document.title = (open.length ? `(${open.length}) ` : '') + 'Docker Detective';
  for (const b of document.querySelectorAll('[data-view]')) b.setAttribute('aria-current', b.dataset.view === view);
  $('cases').hidden = view !== 'cases'; $('containers').hidden = view !== 'containers';
  put('list', `<h2>Open</h2>${open.map(entry).join('') || '<p class="none">Nothing is wrong right now.</p>'}`
    + (noted.length ? `<h2>Worth knowing</h2>${noted.map(entry).join('')}` : '')
    + (done.length ? `<h2>Finished</h2>${done.map(entry).join('')}` : ''));
  $('cases').classList.toggle('reading', current !== null);
  if (current === null) {
    put('detail', `<div class="empty"><h2>${open.length ? 'Pick a case' : 'All quiet'}</h2><p>${open.length
      ? 'Each one holds the log, the memory history and the likely cause.'
      : `Watching ${running} running container${running === 1 ? '' : 's'}. When one fails, its case appears here with the evidence saved.`}</p></div>`);
  } else {
    const row = cases.find(c => c.id === current);
    const stamp = row && `${row.status}|${row.count}|${row.last_at}`;
    if (stamp !== shown.stamp || !shown.detail) loadCase(current, stamp);
  }
  drawContainers(containers, open);
}
function drawContainers(all, open) {
  if (!all.length) return put('containers', '<div class="empty"><h2>No containers</h2><p>Start one and it will show up here within a few seconds.</p></div>');
  put('containers', `<table><thead><tr><th>Container</th><th>State</th><th class="n">CPU</th><th class="n">Memory</th><th class="wide">Image</th></tr></thead><tbody>${all.map(c => {
    const bad = open.find(o => o.identity === c.identity);
    return `<tr><td><b>${esc(c.name)}</b>${c.project ? `<small>${esc(c.project)}</small>` : ''}${bad ? `<a href="#case-${bad.id}">${rich(bad.title)}</a>` : ''}</td>
    <td class="${/unhealthy/.test(c.status) || bad ? 'bad' : ''}">${esc((c.status || c.state).replace(/ (About|Less)/, m => m.toLowerCase()))}</td>
    <td class="n">${c.cpu === undefined ? '' : c.cpu.toFixed(1) + '%'}</td><td class="n">${c.memory ? size(c.memory) : ''}</td>
    <td class="wide"><small>${esc(c.image)}</small></td></tr>`;}).join('')}</tbody></table>`);
}

function chart(e, at) {
  const s = e.samples;
  if (s.length < 2) return '';
  const W = 720, H = 170, L = 2, B = 24, end = Math.max(at, s.at(-1)[0]), start = s[0][0];
  const peak = Math.max(...s.map(p => p[2])), nearLimit = e.memory_limit && e.memory_limit < peak * 4;
  const top = (nearLimit ? Math.max(e.memory_limit, peak) : peak) * 1.12;
  const x = t => L + (t - start) / (end - start || 1) * (W - L - 12), y = v => 8 + (1 - v / top) * (H - B - 8);
  const line = s.map((p, i) => `${i ? 'L' : 'M'}${x(p[0]).toFixed(1)} ${y(p[2]).toFixed(1)}`).join('');
  return `<h3>Memory before it happened</h3><figure data-chart><svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="Memory went from ${size(s[0][2])} to ${size(s.at(-1)[2])}">
    <line x1="${L}" x2="${W}" y1="${y(0)}" y2="${y(0)}" stroke="var(--line)"/>
    ${nearLimit ? `<line x1="${L}" x2="${W}" y1="${y(e.memory_limit)}" y2="${y(e.memory_limit)}" stroke="var(--red)" stroke-dasharray="6 4" vector-effect="non-scaling-stroke"/>` : ''}
    <path d="${line}L${x(s.at(-1)[0])} ${y(0)}L${x(start)} ${y(0)}Z" fill="var(--link)" opacity=".14"/>
    <path d="${line}" fill="none" stroke="var(--link)" stroke-width="2.5" vector-effect="non-scaling-stroke"/>
    <line x1="${x(at)}" x2="${x(at)}" y1="4" y2="${y(0)}" stroke="var(--red)" stroke-width="2.5" vector-effect="non-scaling-stroke"/>
    <line class="cursor" y1="4" y2="${y(0)}" stroke="var(--ink)" visibility="hidden" vector-effect="non-scaling-stroke"/></svg>
    <figcaption></figcaption></figure>`;
}
function wireChart(c) {
  const f = document.querySelector('[data-chart]');
  if (!f) return;
  const s = c.evidence.samples, svg = f.querySelector('svg'), cap = f.querySelector('figcaption'), cur = f.querySelector('.cursor');
  const end = Math.max(c.first_at, s.at(-1)[0]), start = s[0][0], limit = c.evidence.memory_limit;
  const rest = `${size(s[0][2])} at ${clock(start)}, ${size(s.at(-1)[2])} at the last reading.` + (limit ? ` Limit: ${size(limit)}.` : ' No limit set.') + ' The red line marks the moment it happened.';
  cap.textContent = rest;
  svg.onpointermove = e => {
    const box = svg.getBoundingClientRect(), px = (e.clientX - box.left) / box.width * 720;
    const t = start + (px - 2) / 706 * (end - start);
    const p = s.reduce((a, b) => Math.abs(b[0] - t) < Math.abs(a[0] - t) ? b : a), X = 2 + (p[0] - start) / (end - start || 1) * 706;
    cur.setAttribute('x1', X); cur.setAttribute('x2', X); cur.setAttribute('visibility', 'visible');
    cap.textContent = `${clock(p[0])}: ${size(p[2])} of memory, ${p[1]}% CPU`;
  };
  svg.onpointerleave = () => { cur.setAttribute('visibility', 'hidden'); cap.textContent = rest; };
}

async function loadCase(id, stamp) {
  let r;
  try { r = await api('cases/' + id); } catch { return; }
  if (id !== current) return;
  if (!r.ok) { shown.stamp = stamp; return put('detail', '<div class="empty"><h2>This case is gone</h2><p>Finished cases are removed after a while.</p></div>'); }
  const c = await r.json(), e = c.evidence, v = e.verdict, live = ['open', 'noted'].includes(c.status);
  const quoted = v.because.join('\n');
  const log = e.logs.map(line => {
    const at = line.indexOf(' '), t = +line.slice(0, at), text = line.slice(at + 1), key = text.trim().slice(0, 200);
    return `<div class="${key.length > 5 && quoted.includes(key) ? 'hit' : ''}"><i>${t ? clock(t) : ''}</i>${esc(text)}</div>`;
  }).join('');
  const where = [c.project && `Part of ${c.project}.`, `Image ${c.image}.`].filter(Boolean).join(' ');
  const state = c.status === 'recovered' ? `Recovered ${full(c.closed_at)}.` : c.status === 'closed' ? `Closed ${full(c.closed_at)}.` : '';
  const changed = put('detail', `<div class="panel ${esc(mark(c))}"><h1>${esc(c.name)}</h1><p>${esc(where)}</p></div><div class="body">
    <h2>${rich(c.title)}</h2><p class="sure">${SURE[c.confidence]} ${esc(full(c.first_at))}. ${state}</p>
    ${c.loop ? `<p class="notice">It is stuck in a restart loop: ${c.count} failures, the latest at ${clock(c.last_at)}.</p>` : c.count > 1 ? `<p class="notice">This has happened ${c.count} times. The evidence below is from the first.</p>` : ''}
    <h3>What to try</h3><ol>${v.fix.map(f => `<li>${rich(f)}</li>`).join('')}</ol>
    <h3>Evidence</h3><ul>${v.because.map(b => `<li>${rich(b)}</li>`).join('')}</ul>
    ${e.changes ? `<h3>What changed first</h3><p class="sure">Its setup changed at ${esc(full(e.changes.at))}.</p><ul>${e.changes.items.map(i => `<li>${rich(i)}</li>`).join('')}</ul>` : ''}
    ${e.related.length ? `<h3>Others that failed just before</h3><ul>${e.related.map(o => `<li><a href="#case-${o.id}">${esc(o.name)}: ${rich(o.title)}</a></li>`).join('')}</ul>` : ''}
    <div class="actions"><button class="back" id="back">Back to cases</button><button class="main" id="copy">Copy report</button>
    ${live ? '<button id="close">Close case</button>' : ''}</div>
    ${chart(e, c.first_at)}
    <h3>Log</h3>${log ? `<div class="log" tabindex="0" role="region" aria-label="Log">${log}</div>` : `<p class="sure">${esc(e.log_note)}</p>`}</div>`);
  shown.stamp = stamp;
  if (!changed) return;
  wireChart(c);
  const box = document.querySelector('.log'); if (box) box.scrollTop = box.scrollHeight;
  $('back').onclick = () => { location.hash = ''; };
  $('copy').onclick = async () => {
    const text = await (await api(`cases/${id}/report`)).text();
    let ok = true;
    try { await navigator.clipboard.writeText(text); } catch {
      // Browsers block the clipboard on plain http addresses.
      const area = document.body.appendChild(Object.assign(document.createElement('textarea'), {value: text}));
      area.select(); ok = document.execCommand('copy'); area.remove();
    }
    $('copy').textContent = ok ? 'Report copied' : 'Could not copy'; setTimeout(() => { if ($('copy')) $('copy').textContent = 'Copy report'; }, 2500);
  };
  if (live) $('close').onclick = async () => { await api(`cases/${id}/close`, {method: 'POST'}); refresh(); };
}

function route() {
  const m = /^#case-(\d+)$/.exec(location.hash);
  const next = m ? +m[1] : null;
  if (next !== current) { current = next; delete shown.stamp; delete shown.detail; $('detail').scrollTop = 0; if (matchMedia('(max-width:760px)').matches) scrollTo(0, 0); }
  if (current !== null) view = 'cases';
  if (overview) draw();
}
document.addEventListener('click', e => {
  const c = e.target.closest('[data-case]'), v = e.target.closest('[data-view]');
  if (c) location.hash = 'case-' + c.dataset.case;
  if (v) { view = v.dataset.view; if (view === 'containers' && location.hash) history.pushState(null, '', '/'); if (view === 'containers') current = null, delete shown.stamp; draw(); }
});
addEventListener('hashchange', route); addEventListener('popstate', route);
$('logout').onclick = async () => { await api('logout', {method: 'POST'}); signedOut(); };
$('login-form').onsubmit = async e => {
  e.preventDefault(); $('login-error').textContent = '';
  try {
    const r = await api('login', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({password: $('password').value})});
    if (r.ok) { $('password').value = ''; return refresh(); }
    $('login-error').textContent = (await r.json()).detail;
  } catch { $('login-error').textContent = 'Docker Detective is not answering. Check that it is running.'; }
};
route(); refresh();
