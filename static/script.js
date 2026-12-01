'use strict';
const $ = s => document.querySelector(s);
const KEY = 'cityai.v1';
const SUGGESTIONS = [
  ['Weather', "What's the current weather in Ahmedabad?"],
  ['Latest news', 'Show me the latest news in Mumbai.'],
  ['City information', 'Tell me about Vadodara.'],
  ['General question', 'What are the major developments happening in India?']
];
const SERVED_BY_BACKEND = location.protocol.startsWith('http') && location.pathname.startsWith('/app');
const DEFAULT_API = SERVED_BY_BACKEND ? location.origin : 'http://127.0.0.1:8000';
let S = { chats: [], active: null, theme: 'dark', api: DEFAULT_API };
try { Object.assign(S, JSON.parse(localStorage.getItem(KEY) || '{}')); } catch { /* ignore corrupt storage */ }
// When the UI is served by the backend, use its own origin (avoids localhost vs 127.0.0.1 CORS mismatches).
if (SERVED_BY_BACKEND && S.api === 'http://127.0.0.1:8000') S.api = DEFAULT_API;
let busy = false, pending = null;

const save = () => { try { localStorage.setItem(KEY, JSON.stringify(S)); } catch { /* storage full */ } };
const uid = () => crypto.randomUUID();
const cur = () => S.chats.find(c => c.id === S.active);
const esc = s => String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const time = ts => new Date(ts).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

/* ---------- Safe rendering: escape first, then add a small set of tags ---------- */
function md(text) {
  let h = esc(text);
  h = h.replace(/```([\s\S]*?)```/g, (_, c) => `<pre><code>${c.trim()}</code></pre>`);
  h = h.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)|(https?:\/\/[^\s<)]+)/g,
    (_, label, u, bare) => `<a href="${u || bare}" target="_blank" rel="noopener noreferrer">${label || (u || bare)} ↗</a>`);
  h = h.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
    .replace(/`([^`\n]+)`/g, '<code>$1</code>')
    .replace(/^#{1,3} (.+)$/gm, '<strong>$1</strong>')
    .replace(/^[-*] (.+)$/gm, '<li>$1</li>');
  return h.replace(/(<li>.*<\/li>\n?)+/g, m => `<ul>${m.replace(/\n/g, '')}</ul>`);
}
const icon = d => /thunder|storm/i.test(d) ? '⛈' : /rain|drizzle/i.test(d) ? '🌧' : /snow/i.test(d) ? '❄' :
  /cloud|overcast/i.test(d) ? '☁' : /mist|fog|haze|smoke/i.test(d) ? '🌫' : /clear|sun/i.test(d) ? '☀' : '🌡';

function formatAI(text) {
  let html = '', rest = text;
  const w = text.match(/Weather in ([^:\n]+):\s*([^,\n]+),\s*(-?[\d.]+)\s*°C/i);
  if (w) {
    html += `<div class="wx"><span class="ic">${icon(w[2])}</span><div><div class="t">${esc(w[3])}°C</div>` +
      `<small>${esc(w[2])}</small><b>${esc(w[1])}</b></div></div>`;
    rest = rest.replace(w[0], '').trim();
  }
  const news = [...rest.matchAll(/^- (.+)\n\s*🔗 (https?:\/\/\S+)\n\s*📝 (.+)$/gm)];
  if (news.length) {
    html += news.map(n => `<a class="news" href="${esc(n[2])}" target="_blank" rel="noopener noreferrer">` +
      `<b>${esc(n[1])}</b><p>${esc(n[3])}</p><small>${esc(new URL(n[2]).hostname)} ↗</small></a>`).join('');
    rest = rest.replace(/^- .+\n\s*🔗 .+\n\s*📝 .+$/gm, '').trim();
  }
  return html + (rest ? md(rest) : '');
}

/* ---------- Rendering ---------- */
function render() {
  const c = cur();
  $('#chatList').innerHTML = S.chats.map(x => `<div class="chat-item ${x.id === S.active ? 'active' : ''}" data-id="${x.id}">` +
    `<span>${esc(x.title)}</span><button data-act="ren" title="Rename">✎</button><button data-act="del" title="Delete">🗑</button></div>`).join('');
  $('#sessInfo').textContent = c ? `${c.title} · session ${c.sid.slice(0, 8)}` : '';
  const box = $('#messages');
  if (!c.msgs.length && !busy) {
    box.innerHTML = `<div class="welcome"><h2>Your Intelligent City Assistant</h2>` +
      `<p>Ask me about weather, breaking news, and everything happening in your city.</p><div class="cards">` +
      SUGGESTIONS.map((s, i) => `<div class="sug" tabindex="0" role="button" data-i="${i}"><b>${s[0]}</b><span>${esc(s[1])}</span></div>`).join('') +
      `</div></div>`;
    return;
  }
  box.innerHTML = '<div class="inner">' + c.msgs.map((m, i) => {
    const user = m.role === 'user';
    return `<div class="msg ${user ? 'user' : 'ai'} ${m.error ? 'err' : ''}"><div class="bubble">${user ? esc(m.text) : formatAI(m.text)}</div>` +
      `<div class="meta"><span>${time(m.ts)}</span>${user ? '' : `<button data-copy="${i}">Copy</button>`}` +
      `${m.error ? `<button data-retry="${i}">Retry</button>` : ''}</div></div>`;
  }).join('') + (busy ? '<div class="msg ai"><div class="bubble typing"><i></i><i></i><i></i></div></div>' : '') + '</div>';
  box.scrollTop = box.scrollHeight;
}
function ui() {
  const v = $('#input').value;
  $('#count').textContent = `${v.length}/4000`;
  $('#sendBtn').disabled = busy || !v.trim();
}
const fit = () => { const t = $('#input'); t.style.height = 'auto'; t.style.height = Math.min(t.scrollHeight, 180) + 'px'; };

/* ---------- Chats ---------- */
function newChat() {
  const c = { id: uid(), sid: uid(), title: 'New chat', msgs: [] };
  S.chats.unshift(c); S.active = c.id; save(); render();
}

/* ---------- API ---------- */
async function post(path, body) {
  let r;
  try {
    r = await fetch(S.api + path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  } catch { throw new Error(`Cannot reach the backend at ${S.api}. Check that uvicorn is running and CORS allows this origin.`); }
  const d = await r.json().catch(() => null);
  if (!r.ok || !d || d.success === false) throw new Error(d?.error?.message || `Request failed (${r.status}).`);
  return d;
}
function handle(d, chat) {
  if (d.status === 'approval_required' && d.approval) {
    pending = { ...d.approval, sid: chat.sid, cid: chat.id };
    showApproval();
  } else {
    chat.msgs.push({ role: 'ai', text: d.response || 'No response received.', ts: Date.now() });
  }
}
async function send(text, retry = false) {
  text = text.trim();
  if (!text || busy) return;
  const c = cur();
  if (!retry) {
    c.msgs.push({ role: 'user', text, ts: Date.now() });
    if (c.title === 'New chat') c.title = text.slice(0, 32);
  }
  $('#input').value = ''; fit(); busy = true; save(); ui(); render();
  try { handle(await post('/chat', { message: text, session_id: c.sid }), c); }
  catch (e) { c.msgs.push({ role: 'ai', text: e.message, ts: Date.now(), error: text }); }
  busy = false; save(); ui(); render();
}
async function decide(ok) {
  const p = pending; closeApproval();
  const c = S.chats.find(x => x.id === p.cid);
  busy = true; ui(); render();
  const decisions = p.actions.map(() => ok ? { approve: true } : { approve: false, message: 'User rejected this action.' });
  try { handle(await post('/chat/approve', { approval_id: p.approval_id, session_id: p.sid, decisions }), c); }
  catch (e) { c.msgs.push({ role: 'ai', text: e.message, ts: Date.now() }); }
  busy = false; save(); ui(); render();
}

/* ---------- Approval modal ---------- */
function showApproval() {
  $('#actions').innerHTML = pending.actions.map(a => `<div class="act"><b><code>${esc(a.name)}</code></b>` +
    `<div class="muted small">${esc(a.description || 'No description provided.')}</div><pre>${esc(JSON.stringify(a.args || {}, null, 2))}</pre></div>`).join('');
  $('#expiry').textContent = `Expires at ${new Date(pending.expires_at).toLocaleTimeString()}`;
  $('#approvalModal').hidden = false; $('#approveBtn').focus();
}
function closeApproval() { $('#approvalModal').hidden = true; }

/* ---------- Backend health ---------- */
function setStatus(cls, label, detail) {
  for (const el of [$('#status'), $('#topStatus')]) { el.className = 'badge ' + cls; el.querySelector('span').textContent = label; }
  $('#hdetail').innerHTML = detail ? Object.entries({
    Status: detail.status, Agent: detail.agent_initialized ? 'initialized' : 'not initialized', 'Approval mode': detail.approval_mode,
    ...Object.fromEntries(Object.entries(detail.api_keys_configured || {}).map(([k, v]) => [k, v ? 'configured' : 'missing']))
  }).map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('') : '<dt>Backend</dt><dd>unreachable</dd>';
}
async function health() {
  try {
    if (!(await fetch(S.api + '/')).ok) throw new Error('down');
    const d = await (await fetch(S.api + '/health')).json();
    d.status === 'ok' ? setStatus('ok', 'Connected', d) : setStatus('warn', 'Degraded', d);
  } catch { setStatus('off', 'Offline'); }
}

/* ---------- Events ---------- */
function applyTheme() { document.documentElement.dataset.theme = S.theme; $('#themeSel').value = S.theme; }
const toggleTheme = () => { S.theme = S.theme === 'dark' ? 'light' : 'dark'; applyTheme(); save(); };

$('#newChat').onclick = () => { newChat(); $('#sidebar').classList.remove('open'); $('#input').focus(); };
$('#menuBtn').onclick = () => $('#sidebar').classList.toggle('open');
$('#themeBtn').onclick = toggleTheme;
$('#themeSel').onchange = e => { S.theme = e.target.value; applyTheme(); save(); };
$('#qWeather').onclick = () => { $('#input').value = 'What is the weather in '; $('#input').focus(); ui(); };
$('#qNews').onclick = () => { $('#input').value = 'Show me the latest news in '; $('#input').focus(); ui(); };
$('#clearBtn').onclick = () => { const c = cur(); c.msgs = []; c.sid = uid(); c.title = 'New chat'; save(); render(); };
$('#openSettings').onclick = () => { $('#apiUrl').value = S.api; $('#settingsModal').hidden = false; health(); };
$('#closeSettings').onclick = () => {
  S.api = ($('#apiUrl').value.trim() || DEFAULT_API).replace(/\/+$/, ''); save();
  $('#settingsModal').hidden = true; health();
};
$('#clearAll').onclick = () => {
  if (!confirm('Delete all local conversations?')) return;
  S.chats = []; newChat(); $('#settingsModal').hidden = true;
};
$('#approveBtn').onclick = () => decide(true);
$('#rejectBtn').onclick = () => decide(false);
$('#sendBtn').onclick = () => send($('#input').value);
$('#input').addEventListener('input', () => { fit(); ui(); });
$('#input').addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); send($('#input').value); }
});
$('#chatList').onclick = e => {
  const item = e.target.closest('.chat-item'); if (!item) return;
  const c = S.chats.find(x => x.id === item.dataset.id), act = e.target.dataset.act;
  if (act === 'ren') { const t = prompt('Rename conversation', c.title); if (t && t.trim()) c.title = t.trim().slice(0, 60); }
  else if (act === 'del') {
    if (!confirm('Delete this conversation?')) return;
    S.chats = S.chats.filter(x => x !== c);
    if (!S.chats.length) return newChat();
    if (S.active === c.id) S.active = S.chats[0].id;
  } else { S.active = c.id; $('#sidebar').classList.remove('open'); }
  save(); render();
};
$('#messages').onclick = e => {
  const sug = e.target.closest('.sug');
  if (sug) return send(SUGGESTIONS[sug.dataset.i][1]);
  const m = cur().msgs;
  if (e.target.dataset.copy) {
    navigator.clipboard?.writeText(m[e.target.dataset.copy].text); e.target.textContent = 'Copied';
  } else if (e.target.dataset.retry) {
    const i = +e.target.dataset.retry, text = m[i].error; m.splice(i, 1); send(text, true);
  }
};
$('#messages').addEventListener('keydown', e => { if (e.key === 'Enter' && e.target.classList.contains('sug')) e.target.click(); });

/* ---------- Init ---------- */
if (!S.chats.length || !cur()) { S.chats.length ? (S.active = S.chats[0].id) : newChat(); }
applyTheme(); render(); ui(); health(); setInterval(health, 15000);
