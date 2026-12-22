// Digital Radio Monitor web app: monitor, recordings, logs and settings views over the REST API and
// the server-sent event stream. Plain ES modules, no build step.
import { Player, describe, recordingSeconds } from './player.js';
import { formatTime, PALETTE, paletteIndex } from './dsp.js';
import { LiveStream, BandView, audioContext } from './live.js';

// ── Helpers ─────────────────────────────────────────────────────────────
const $ = (id) => document.getElementById(id);

const MODE_LABELS = { dmr: 'DMR', dmr_inverted: 'DMR INV', dmrplus: 'DMR+', legacy_auto: 'LEGACY AUTO', dpmr_inverted: 'DPMR INV' };
const BANDWIDTHS_KHZ = [8, 12, 16, 24];     // per-channel filter widths the server accepts

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k === 'class') node.className = v;
    else if (k === 'text') node.textContent = v;
    else if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
    else if (k in node && typeof v !== 'string') node[k] = v;
    else node.setAttribute(k, v);
  }
  for (const c of children.flat()) if (c != null) node.append(c);
  return node;
}

async function api(path, opts) {
  const res = await fetch(path, opts);
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) showLogin();
  if (!res.ok) throw Object.assign(new Error(data.error || `HTTP ${res.status}`), { data });
  return data;
}

// Optional password (ACCESS_PASSWORD on the server): a session cookie is set on sign-in and the
// page reloads, so every view starts again with access.
function showLogin() {
  const dialog = $('login-dialog');
  if (!dialog.open) { dialog.showModal(); $('login-password').focus(); }
}

$('login-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const res = await fetch('/api/login', { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ password: $('login-password').value }) });
  if (res.ok) { location.reload(); return; }
  const data = await res.json().catch(() => ({}));
  $('login-error').textContent = data.error || `HTTP ${res.status}`;
  $('login-error').hidden = false;
  $('login-password').select();
});

$('logout-btn').addEventListener('click', async () => {
  await fetch('/api/logout', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
  location.reload();
});

function postJSON(path, body) {
  return api(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
}

function toast(msg, kind = '') {
  const t = el('div', { class: `toast ${kind}`, text: msg });
  $('toasts').append(t);
  setTimeout(() => t.classList.add('out'), 4000);
  setTimeout(() => t.remove(), 4600);
}

function timeAgo(iso) {
  if (!iso) return '';
  const s = (Date.now() - new Date(iso)) / 1000;
  if (s < 60) return 'just now';
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return new Date(iso).toLocaleDateString();
}

function shortTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  const today = new Date().toDateString() === d.toDateString();
  return today ? d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
    : d.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}

// Same naming as the server: voice-<freq>-<mode>-<rate>-<start>-<end>.mp3
function fileFromUrl(url) {
  const filename = url.split('/').pop();
  const p = filename.replace(/\.(mp3|wav)$/i, '').split('-');
  const iso = (v) => (/^\d+$/.test(v || '') ? new Date(parseInt(v, 10) * 1000).toISOString() : '');
  return { url, filename, frequency: p[1] || '', modulation: p[2] || '', start: iso(p[4]), end: iso(p[5]) };
}

const isTyping = (e) => /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName) || e.target.isContentEditable;

// ── State ───────────────────────────────────────────────────────────────
const state = {
  view: 'monitor',
  settings: {},
  status: null,
  page: 1,
  pageCount: 1,
  files: [],
  search: '',
  freq: '',
  emergency: false,
  talkgroup: '',
  source: '',
  encrypted: false,
  callEmergency: false,
  lastByFreq: new Map(),
  alerts: [],
  taps: [],
};

const player = new Player($('player'), {
  onPrev: () => step(-1),
  onNext: () => step(1),
  onTranscribe: (f) => transcribe(f),
  onClose: () => markPlaying(),
  onState: () => markPlaying(),
  onEnded: () => scanner.on && scannerNext(),
});

// Clicking the selected recording pauses or resumes it; any other recording is loaded and played.
function playOrToggle(f) {
  if (player.file && player.file.url === f.url) player.toggle();
  else player.load(f);
}

// ── Router ──────────────────────────────────────────────────────────────
const VIEWS = ['monitor', 'recordings', 'talkgroups', 'stats', 'logs', 'settings'];

function route() {
  const v = (location.hash.match(/^#\/(\w+)/) || [])[1];
  state.view = VIEWS.includes(v) ? v : 'monitor';
  for (const name of VIEWS) $(`view-${name}`).hidden = name !== state.view;
  document.querySelectorAll('.rail a').forEach((a) => a.classList.toggle('active', a.dataset.view === state.view));
  if (state.view === 'recordings') loadRecordings();
  if (state.view === 'talkgroups') loadLists();
  if (state.view === 'stats') loadStats();
  if (state.view === 'logs') pollLogs();
  if (state.view === 'settings') loadSettings();
  syncBand();
}
window.addEventListener('hashchange', route);

// ── Live events ─────────────────────────────────────────────────────────
function connectEvents() {
  const conn = $('conn');
  const setConn = (cls, label) => { conn.className = `conn ${cls}`; conn.querySelector('.conn-label').textContent = label; };
  const es = new EventSource('/api/events');
  es.onopen = () => setConn('live', 'Live');
  es.onerror = () => setConn('down', 'Reconnecting');
  es.addEventListener('status', (e) => renderStatus(JSON.parse(e.data)));
  es.addEventListener('recording', (e) => onRecording(JSON.parse(e.data)));
  es.addEventListener('transcribing', (e) => onTranscribing(JSON.parse(e.data)));
  es.addEventListener('transcript', (e) => onTranscript(JSON.parse(e.data)));
  es.addEventListener('alert', (e) => onAlert(JSON.parse(e.data)));
  es.addEventListener('taps', (e) => onTaps(JSON.parse(e.data)));
  es.addEventListener('live_transcript', (e) => onLiveText(JSON.parse(e.data)));
}

function feed(kind, title, detail, file) {
  const list = $('activity-feed');
  list.querySelector('.feed-empty')?.remove();
  const item = el('li', { class: `feed-item feed-${kind}` },
    el('span', { class: 'feed-time', text: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) }),
    el('div', { class: 'feed-body' }, el('strong', { text: title }), detail ? el('span', { class: 'muted', text: detail }) : null));
  if (file) {
    item.classList.add('clickable');
    item.addEventListener('click', () => player.load(file));
  }
  list.prepend(item);
  while (list.children.length > 60) list.lastChild.remove();
}

function onRecording(f) {
  if (f.frequency) state.lastByFreq.set(f.frequency, f.end || f.start);
  scannerOnRecording(f);
  feed('rec', `New recording on ${f.frequency}`, describe(f), f);
  if (state.view === 'recordings' && state.page === 1 && !state.search && !state.emergency && !callFilterActive()
      && (!state.freq || state.freq === f.frequency)) {
    loadRecordings();
  }
  if (state.status) renderStatus(state.status);
}

function onTranscribing(d) {
  const row = document.querySelector(`.rec[data-url="${CSS.escape(d.url)}"]`);
  if (row) row.classList.add('transcribing');
  if (player.file && player.file.url === d.url) player.loadTranscript();
}

function onTranscript(d) {
  const row = document.querySelector(`.rec[data-url="${CSS.escape(d.url)}"]`);
  if (row) {
    row.classList.remove('transcribing');
    const snip = row.querySelector('.rec-text');
    if (snip && d.text != null) { snip.textContent = d.text || '(no speech recognised)'; snip.classList.remove('muted'); }
    row.classList.toggle('emergency', !!d.emergency);
  }
  if (player.file && player.file.url === d.url) player.loadTranscript();
  if (d.error) toast('Transcription failed: ' + d.error, 'bad');
  else if (d.text) feed('stt', 'Transcript ready', d.text.slice(0, 140), fileFromUrl(d.url));
}

function alertTitle(a) {
  if (!a.rule) return 'Emergency: ' + a.keywords.join(', ');
  return a.rule + (a.keywords.length ? ': ' + a.keywords.join(', ') : '');
}

function onAlert(a) {
  state.alerts.unshift(a);
  renderAlerts();
  feed('alert', alertTitle(a), a.text.slice(0, 140), fileFromUrl(a.file));
  toast(a.rule ? 'Alert: ' + alertTitle(a) : 'Emergency keywords: ' + a.keywords.join(', '), 'bad');
  if (alertPrefs.sound) playTone(a.tone);
  if (alertPrefs.notify && 'Notification' in window && Notification.permission === 'granted') {
    const n = new Notification(alertTitle(a), { body: a.text.slice(0, 200), tag: a.file });
    n.onclick = () => { window.focus(); player.load(fileFromUrl(a.file)); };
  }
}

// Alert tones: short sine patterns on the shared audio context. [frequency Hz, start s, length s]
const TONE_PATTERNS = {
  beep: [[880, 0, 0.15]],
  double: [[880, 0, 0.12], [880, 0.2, 0.12]],
  triple: [[988, 0, 0.1], [988, 0.16, 0.1], [988, 0.32, 0.1]],
  siren: [[650, 0, 0.25], [950, 0.25, 0.25], [650, 0.5, 0.25], [950, 0.75, 0.25]],
};

function playTone(name) {
  const pattern = TONE_PATTERNS[name];
  if (!pattern) return;
  const ctx = audioContext();
  const t0 = ctx.currentTime + 0.02;
  for (const [hz, at, len] of pattern) {
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.frequency.value = hz;
    gain.gain.setValueAtTime(0.0001, t0 + at);
    gain.gain.exponentialRampToValueAtTime(0.25, t0 + at + 0.01);
    gain.gain.exponentialRampToValueAtTime(0.0001, t0 + at + len);
    osc.connect(gain).connect(ctx.destination);
    osc.start(t0 + at);
    osc.stop(t0 + at + len + 0.02);
  }
}

// Alert sounds and desktop notifications, per browser.
const alertPrefs = { sound: false, notify: false };
try { Object.assign(alertPrefs, JSON.parse(localStorage.getItem('dsd-alert-prefs') || '{}')); } catch { /* defaults */ }
$('al-sound').checked = alertPrefs.sound;
$('al-notify').checked = alertPrefs.notify;
const saveAlertPrefs = () => localStorage.setItem('dsd-alert-prefs', JSON.stringify(alertPrefs));
$('al-sound').addEventListener('change', (e) => {
  alertPrefs.sound = e.target.checked;
  saveAlertPrefs();
  if (alertPrefs.sound) playTone('beep');              // also unlocks audio, which needs a click
});
$('al-notify').addEventListener('change', async (e) => {
  alertPrefs.notify = e.target.checked;
  if (alertPrefs.notify && !('Notification' in window)) {
    alertPrefs.notify = false; toast('This browser has no desktop notifications.', 'bad');
  } else if (alertPrefs.notify && Notification.permission !== 'granted') {
    if (await Notification.requestPermission() !== 'granted') { alertPrefs.notify = false; toast('The browser did not allow notifications.', 'bad'); }
  }
  e.target.checked = alertPrefs.notify;
  saveAlertPrefs();
});

// ── Scanner: plays new calls one after another, with hold, avoid and replay ──
const scanner = { on: false, queue: [], hold: null, avoid: [], channel: '', last: null };
try { Object.assign(scanner, JSON.parse(localStorage.getItem('dsd-scanner') || '{}'), { queue: [], last: null }); } catch { /* defaults */ }

function saveScanner() {
  const { on, hold, avoid, channel } = scanner;
  localStorage.setItem('dsd-scanner', JSON.stringify({ on, hold, avoid, channel }));
}

function scannerWants(f) {
  if (scanner.channel && f.frequency !== scanner.channel) return false;
  const tg = f.call && f.call.talkgroup != null ? String(f.call.talkgroup) : null;
  if (scanner.hold != null && tg !== scanner.hold) return false;
  return !(tg && scanner.avoid.includes(tg));
}

function scannerIdle() {
  return !player.file || player.audio.paused || player.audio.ended;
}

function scannerNext() {
  const f = scanner.queue.shift();
  if (f) {
    scanner.last = f;
    player.load(f);
  }
  renderScanner();
  return !!f;
}

function scannerOnRecording(f) {
  if (!scanner.on || !scannerWants(f)) return;
  scanner.queue.push(f);
  if (scanner.queue.length > 50) scanner.queue.shift();       // stay near live when calls come faster than they play
  if (scannerIdle()) scannerNext();
  else renderScanner();
}

function callLabel(f) {
  const c = f.call;
  if (!c || c.talkgroup == null) return f.frequency;
  const tg = c.talkgroup_alias || c.talkgroup_name;
  return `${f.frequency} · TG ${c.talkgroup}${tg ? ' ' + tg : ''} · ${c.source_alias || 'ID ' + c.source}`;
}

function currentTalkgroup() {
  const f = player.file || scanner.last;
  return f && f.call && f.call.talkgroup != null ? String(f.call.talkgroup) : null;
}

function renderScanner() {
  $('sc-on').checked = scanner.on;
  $('sc-now').textContent = scanner.last ? 'Last: ' + callLabel(scanner.last) : (scanner.on ? 'Waiting for calls.' : 'Off.');
  $('sc-queue').textContent = scanner.queue.length ? `${scanner.queue.length} waiting` : '';
  if ([...$('sc-channel').options].some((o) => o.value === scanner.channel)) $('sc-channel').value = scanner.channel;
  const chips = [];
  if (scanner.hold != null) chips.push(el('button', { type: 'button', class: 'chip active', text: `Holding TG ${scanner.hold} ×`,
    title: 'Release the hold', onclick: () => { scanner.hold = null; saveScanner(); renderScanner(); } }));
  for (const tg of scanner.avoid) chips.push(el('button', { type: 'button', class: 'chip', text: `Avoiding TG ${tg} ×`,
    title: 'Play this talkgroup again', onclick: () => { scanner.avoid = scanner.avoid.filter((x) => x !== tg); saveScanner(); renderScanner(); } }));
  $('sc-filters').replaceChildren(...chips);
}

function syncScannerChannels(list) {
  const sel = $('sc-channel');
  const want = ['', ...list.map((c) => c.frequency).filter(Boolean)];
  if ([...sel.options].map((o) => o.value).join() === want.join()) return;
  sel.replaceChildren(...want.map((v) => el('option', { value: v, text: v || 'All channels' })));
  renderScanner();
}

$('sc-on').addEventListener('change', (e) => {
  scanner.on = e.target.checked;
  if (!scanner.on) scanner.queue = [];
  saveScanner(); renderScanner();
});
$('sc-skip').addEventListener('click', () => { if (!scannerNext()) player.audio.pause(); });
$('sc-replay').addEventListener('click', () => { if (scanner.last) player.load(scanner.last); });
$('sc-hold').addEventListener('click', () => {
  const tg = currentTalkgroup();
  if (!tg) { toast('Play a call with a talkgroup first.', 'bad'); return; }
  scanner.hold = tg;
  scanner.queue = scanner.queue.filter(scannerWants);
  saveScanner(); renderScanner();
});
$('sc-avoid').addEventListener('click', () => {
  const tg = currentTalkgroup();
  if (!tg) { toast('Play a call with a talkgroup first.', 'bad'); return; }
  if (!scanner.avoid.includes(tg)) scanner.avoid.push(tg);
  if (scanner.hold === tg) scanner.hold = null;
  scanner.queue = scanner.queue.filter(scannerWants);
  saveScanner();
  if (player.file && player.file.call && String(player.file.call.talkgroup) === tg && !scannerNext()) player.audio.pause();
  renderScanner();
});
$('sc-channel').addEventListener('change', (e) => {
  scanner.channel = e.target.value;
  scanner.queue = scanner.queue.filter(scannerWants);
  saveScanner(); renderScanner();
});
renderScanner();

// Live transcript: one line per utterance heard on a recording channel. Clicking the channel listens to it.
const LIVE_TEXT_MAX = 100;

function liveTextItem(t) {
  const time = new Date(t.time).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  const chan = el('button', { class: 'chip chip-sm', type: 'button', text: t.channel, title: `Listen to ${t.channel}`,
    onclick: () => (liveNow(t.channel) ? listenVoice(t.channel) : toast(`${t.channel} is not recording right now`, 'bad')) });
  return el('li', { class: `feed-item ${t.emergency ? 'feed-alert' : 'feed-stt'}` },
    el('span', { class: 'feed-time', text: time }),
    el('div', { class: 'feed-body live-line' },
      el('div', { class: 'live-meta' }, chan, el('span', { class: 'muted small', text: `${t.duration} s` }),
        t.emergency ? el('span', { class: 'tag bad', text: t.keywords.join(', ') }) : null),
      el('p', { text: t.text })));
}

function onLiveText(t) {
  const list = $('live-text');
  list.querySelector('.feed-empty')?.remove();
  list.prepend(liveTextItem(t));
  while (list.children.length > LIVE_TEXT_MAX) list.lastChild.remove();
  if (t.emergency) {
    feed('alert', `Emergency heard on ${t.channel}: ${t.keywords.join(', ')}`, t.text.slice(0, 140));
    toast(`Emergency heard on ${t.channel}: ${t.keywords.join(', ')}`, 'bad');
  }
}

async function loadLiveText() {
  try {
    const d = await api('/api/live/transcripts');
    const list = $('live-text');
    if (d.items.length) list.replaceChildren(...d.items.map(liveTextItem));
  } catch { /* the event stream fills it later */ }
}

// The empty-state line says whether anything will show up at all.
function syncLiveTextHint(st) {
  const empty = $('live-text').querySelector('.feed-empty');
  if (empty) empty.textContent = st.live_stt ? 'Waiting for speech.' : 'Live transcript is off. It can be turned on in Settings, Speech Recognition.';
}

// ── Monitor ─────────────────────────────────────────────────────────────
const cards = new Map();

function channelList(st) {
  if (st.mode === 'off') return [];
  if (st.channels && st.channels.length) return st.channels;
  return [{ frequency: st.frequency, decoder_mode: st.decoder_mode || 'auto', enabled: true, state: 'single' }];
}

function renderTrunked(st) {
  const list = st.trunked || [];
  $('trunk-card').hidden = !list.length;
  $('trunk-list').replaceChildren(...list.map((t) => {
    const label = `trunk:${t.name}`;
    return el('div', { class: 'trunk-row' },
      el('strong', { class: 'grow', text: t.name }),
      el('span', { class: 'tag', text: `${t.protocol.toUpperCase()} ${t.mode}` }),
      el('span', { class: 'mono muted', text: `${t.frequency} · RTL-SDR ${t.device}` }),
      el('span', { class: `tag ${t.running ? '' : 'bad'}`, text: t.running ? 'running' : 'restarting' }),
      liveNow(label) ? el('button', { type: 'button', class: 'btn', text: 'Listen live', onclick: () => listenVoice(label) }) : null);
  }));
}

function renderStatus(st) {
  syncScannerChannels([...channelList(st), ...(st.trunked || [])]);
  state.status = st;
  const chans = channelList(st);
  const running = chans.filter((c) => c.state === 'running').length;
  const summary = st.mode === 'multi'
    ? `${running} of ${chans.length} channels recording, centre ${(st.center_hz / 1e6).toFixed(4)} MHz`
    : st.mode === 'idle' ? 'All channels are disabled: nothing is being recorded.'
    : st.mode === 'single' ? `Single-channel mode on ${st.frequency}`
    : st.mode === 'off' ? 'Conventional channels are switched off.'
    : `Capture is ${st.mode}`;
  const trunked = (st.trunked || []).length;
  $('mon-summary').textContent = summary + (trunked ? ` ${trunked} trunked system${trunked === 1 ? '' : 's'} or scan list${trunked === 1 ? '' : 's'}.` : '');

  const grid = $('channel-grid');
  const seen = new Set();
  for (const ch of chans) {
    seen.add(ch.frequency);
    let card = cards.get(ch.frequency);
    if (!card) {
      card = buildCard(ch.frequency);
      cards.set(ch.frequency, card);
      grid.append(card.root);
    }
    updateCard(card, ch);
  }
  for (const [freq, card] of cards) {
    if (!seen.has(freq)) { card.root.remove(); cards.delete(freq); }
  }
  $('band-card').hidden = !(st.mode === 'multi' && st.center_hz);
  renderTrunked(st);
  syncLiveTextHint(st);
  syncEmergencyFilter(st);
  syncBand();
  onTaps(st.taps || []);
}

// Emergency keywords are found in transcripts; without speech-to-text no recording can ever match.
function syncEmergencyFilter(st) {
  const box = $('flt-emergency');
  const off = st.ai_available === false;
  box.disabled = off;
  $('flt-emergency-label').classList.toggle('inactive', off);
  $('flt-emergency-label').title = off
    ? 'Not available: emergency keywords are found in transcripts, and speech-to-text is not available on this server (ARM).'
    : 'Show only recordings whose transcript contains one of the emergency keywords (Settings, Alerts)';
  if (off && box.checked) { box.checked = false; state.emergency = false; if (state.view === 'recordings') loadRecordings(); }
}

function buildCard(freq) {
  const c = {};
  c.state = el('span', { class: 'ch-state' });
  c.mode = el('span', { class: 'ch-mode' });
  c.stats = el('div', { class: 'ch-stats' });
  c.last = el('div', { class: 'ch-last muted small' });
  c.listen = el('button', { class: 'btn listen-btn', type: 'button', text: 'Listen live', title: 'Hear this channel while it records',
    onclick: () => listenVoice(freq) });
  c.actions = el('div', { class: 'ch-actions' }, c.listen,
    el('button', { class: 'btn', type: 'button', text: 'Recordings', onclick: () => { state.freq = freq; location.hash = '#/recordings'; } }));
  c.root = el('article', { class: 'ch-card' },
    el('header', {}, el('div', {}, el('h3', { class: 'mono', text: freq }), c.mode), c.state),
    c.stats, c.last, c.actions);
  return c;
}

function updateCard(c, ch) {
  const labels = { running: 'Recording', stopped: 'Stopped', starting: 'Starting', disabled: 'Disabled', single: 'Single channel' };
  c.root.dataset.state = ch.state;
  c.state.textContent = labels[ch.state] || ch.state;
  c.mode.textContent = MODE_LABELS[ch.decoder_mode] || (ch.decoder_mode || '').toUpperCase();
  c.stats.replaceChildren();
  if (ch.realtime != null) {
    const pct = Math.round(ch.realtime * 100);
    c.stats.append(stat('Stream', `${pct}%`, pct < 95 ? 'warn' : ''), stat('Dropped', ch.dropped, ch.dropped ? 'warn' : ''),
      stat('Decoder', ch.decoder_connected ? 'Connected' : 'Waiting', ch.decoder_connected ? '' : 'warn'));
  }
  if (ch.level_db != null) {
    c.stats.append(stat('Level', `${ch.level_db.toFixed(1)} dB`),
      stat('Noise floor', ch.noise_db != null ? `${ch.noise_db.toFixed(1)} dB` : '...'),
      stat('Squelch', ch.squelch_db == null ? 'Off' : `${ch.squelch_db} dB, ${ch.gate_open ? 'open' : 'closed'}`, ch.squelch_db != null && ch.gate_open ? 'good' : ''));
  }
  const lvl = document.querySelector(`.ch-row[data-freq="${ch.frequency}"] .ch-level`);
  if (lvl) lvl.textContent = ch.level_db == null ? '' : `Level ${ch.level_db.toFixed(1)} dB, noise floor ${ch.noise_db == null ? '...' : ch.noise_db.toFixed(1) + ' dB'}`
    + (ch.squelch_db == null ? '' : `, squelch ${ch.gate_open ? 'open' : 'closed'}`) + (ch.bandwidth_khz ? `, filter ${ch.bandwidth_khz} kHz` : '');
  c.listen.hidden = !(state.status.live || []).includes(ch.frequency);
  c.listen.classList.toggle('on', streams.has(`voice:${ch.frequency}`));
  const last = state.lastByFreq.get(ch.frequency);
  c.last.textContent = last ? `Last recording ${timeAgo(last)}` : 'No recording yet';
}

function stat(label, value, cls) {
  return el('div', { class: `stat ${cls || ''}` }, el('span', { class: 'muted', text: label }), el('strong', { text: String(value) }));
}

// ── Live listening ──────────────────────────────────────────────────────
// One row per open stream: the decoded voice of a recording channel, or an FM tap on any frequency
// inside the captured band. Audio plays through Web Audio; each row has a level meter and a scrolling spectrogram.
const streams = new Map();     // 'voice:<label>' or 'tap:<id>' -> entry
const STATE_TEXT = { connecting: 'Connecting', live: 'Live', quiet: 'Quiet', error: 'Error', ended: 'Ended' };
const SQUELCH_OFF = -100;
const SPEC_TOP_HZ = 4000;      // both voice and FM audio are 8 kHz sample rate

function liveNow(label) {
  return ((state.status && state.status.live) || []).includes(label);
}

function listenVoice(label) {
  const key = `voice:${label}`;
  if (streams.has(key)) { streams.get(key).root.scrollIntoView({ block: 'nearest' }); return; }
  openStream(key, { kind: 'voice', label, title: label, sub: 'Decoded voice', volume: 1,
    url: `/api/live/voice?channel=${encodeURIComponent(label)}` });
}

async function listenTap(freq) {
  let t;
  try {
    t = await postJSON('/api/live/taps', { frequency: canonicalFreq(freq) });
  } catch (e) {
    toast(e.message, 'bad');
    return;
  }
  const key = `tap:${t.id}`;
  if (streams.has(key)) { streams.get(key).root.scrollIntoView({ block: 'nearest' }); return; }
  // Narrowband FM peaks well below full scale, so taps start louder.
  openStream(key, { kind: 'tap', id: t.id, hz: t.frequency_hz, title: t.frequency, sub: 'Analog FM', volume: 2.5,
    url: `/api/live/tap?id=${t.id}` });
}

function openStream(key, entry) {
  entry.key = key;
  entry.muted = false;
  entry.stateEl = el('span', { class: 'ls-state' });
  entry.meter = el('span');
  entry.spec = el('canvas', { class: 'ls-spec', 'aria-hidden': 'true' });
  entry.volLabel = el('span', { class: 'mono small ls-vol' });
  const vol = el('input', { type: 'range', min: '0', max: '400', step: '10', value: String(entry.volume * 100), 'aria-label': `Volume for ${entry.title}`,
    oninput: () => { entry.volume = vol.value / 100; applyVolume(entry); } });
  entry.muteBtn = el('button', { class: 'btn btn-sm', type: 'button', text: 'Mute',
    onclick: () => { entry.muted = !entry.muted; applyVolume(entry); } });
  entry.againBtn = el('button', { class: 'btn btn-sm', type: 'button', text: 'Listen again', hidden: true, onclick: () => listenAgain(entry) });
  const controls = el('div', { class: 'ls-controls' }, entry.muteBtn,
    el('label', { class: 'ls-range' }, el('span', { class: 'muted small', text: 'Volume' }), vol, entry.volLabel));
  if (entry.kind === 'tap') {
    entry.sqLabel = el('span', { class: 'mono small ls-vol' });
    entry.smeter = el('span', { class: 'mono small muted ls-smeter' });
    entry.squelch = el('input', { type: 'range', min: String(SQUELCH_OFF), max: '-10', step: '1', value: String(SQUELCH_OFF),
      'aria-label': `Squelch for ${entry.title}`,
      oninput: () => showSquelch(entry),
      onchange: () => setSquelch(entry) });
    controls.append(el('label', { class: 'ls-range' }, el('span', { class: 'muted small', text: 'Squelch' }), entry.squelch, entry.sqLabel),
      entry.smeter);
    showSquelch(entry);
  }
  controls.append(entry.againBtn, el('button', { class: 'btn btn-sm', type: 'button', text: 'Stop', onclick: () => closeStream(entry) }));
  entry.root = el('div', { class: 'ls' },
    el('div', { class: 'ls-head' },
      el('div', { class: 'ls-title' }, el('strong', { class: 'mono', text: entry.title }), el('span', { class: 'muted small', text: entry.sub })),
      entry.stateEl),
    el('div', { class: 'ls-visual' }, entry.spec, el('div', { class: 'ls-meter' }, entry.meter)),
    controls);
  streams.set(key, entry);
  $('listen-list').append(entry.root);
  connectStream(entry);
  syncListening();
}

function connectStream(entry) {
  entry.ended = false;
  entry.againBtn.hidden = true;
  entry.stream = new LiveStream(audioContext(), entry.url, {
    onState: (s) => showState(entry, s),
    onEnd: (reason) => streamEnded(entry, reason),
  });
  showState(entry, 'connecting');
  applyVolume(entry);
}

// A voice stream ends when the decoder rotates to a new file and nothing follows within the server's
// grace period, or when recording stops. Follow the channel while it still records; otherwise show the end.
function streamEnded(entry, reason) {
  entry.stream.stop();
  if (entry.kind === 'voice' && reason === 'ended' && liveNow(entry.label) && streams.get(entry.key) === entry) {
    setTimeout(() => { if (streams.get(entry.key) === entry && !entry.ended) connectStream(entry); }, 1000);
    return;
  }
  entry.ended = true;
  showState(entry, 'ended');
  entry.stateEl.title = reason === 'ended' ? (entry.kind === 'tap' ? 'The capture this tap listened to stopped' : 'Recording stopped') : reason;
  entry.againBtn.hidden = false;
  syncListening();
}

function listenAgain(entry) {
  if (entry.kind === 'voice') {
    if (!liveNow(entry.label)) { toast(`${entry.label} is not recording right now`, 'bad'); return; }
    connectStream(entry);
    syncListening();
    return;
  }
  closeStream(entry);
  listenTap(`${(entry.hz / 1e6).toFixed(5)}M`);
}

function closeStream(entry) {
  if (!entry.ended) entry.stream.stop();
  entry.ended = true;
  streams.delete(entry.key);
  entry.root.remove();
  // Another browser may share the same tap; the server closes unused taps by itself, so only
  // close it here when this page is its only listener.
  if (entry.kind === 'tap') {
    const info = state.taps.find((t) => t.id === entry.id);
    if (info && info.listeners <= 1) api(`/api/live/taps?id=${entry.id}`, { method: 'DELETE' }).catch(() => {});
  }
  syncListening();
}

function showState(entry, s) {
  entry.root.dataset.state = s;
  entry.stateEl.textContent = STATE_TEXT[s] || s;
  if (s !== 'ended') entry.stateEl.title = '';
}

function applyVolume(entry) {
  entry.volLabel.textContent = `${Math.round(entry.volume * 100)}%`;
  entry.muteBtn.textContent = entry.muted ? 'Unmute' : 'Mute';
  entry.muteBtn.classList.toggle('on', entry.muted);
  if (!entry.ended) entry.stream.setVolume(entry.muted ? 0 : entry.volume);
}

function showSquelch(entry) {
  const v = Number(entry.squelch.value);
  entry.sqLabel.textContent = v <= SQUELCH_OFF ? 'Open' : `${v} dB`;
}

async function setSquelch(entry) {
  const v = Number(entry.squelch.value);
  try {
    await postJSON('/api/live/taps', { id: entry.id, squelch_db: v <= SQUELCH_OFF ? null : v });
  } catch (e) {
    toast(e.message, 'bad');
  }
}

// Server tap list (every 0.5 s while taps exist): signal level next to the squelch slider.
function onTaps(list) {
  state.taps = list;
  for (const entry of streams.values()) {
    if (entry.kind !== 'tap' || entry.ended) continue;
    const info = list.find((t) => t.id === entry.id);
    if (!info) continue;
    entry.smeter.textContent = info.level_db == null ? '' : `Signal ${Math.round(info.level_db)} dB`;
    const open = info.squelch_db == null || info.level_db == null || info.level_db >= info.squelch_db;
    entry.smeter.classList.toggle('closed', !open);
  }
}

// Topbar pill and the Listening card follow the open streams; voice buttons on cards show which are on.
function syncListening() {
  const playing = [...streams.values()].filter((e) => !e.ended).length;
  $('listen-card').hidden = streams.size === 0;
  const pill = $('live-pill');
  pill.hidden = playing === 0;
  pill.querySelector('span:last-child').textContent = playing === 1 ? 'Listening' : `Listening to ${playing}`;
  for (const [freq, card] of cards) card.listen.classList.toggle('on', streams.has(`voice:${freq}`));
  if (playing && !meterFrame) meterFrame = requestAnimationFrame(drawMeters);
}

let meterFrame = 0;
function drawMeters() {
  meterFrame = 0;
  let active = false;
  for (const entry of streams.values()) {
    if (entry.ended) continue;
    active = true;
    entry.stream.tick();
    const db = entry.stream.level();
    entry.meter.style.width = `${Math.max(0, Math.min(100, (db + 60) / 60 * 100))}%`;
    drawColumn(entry);
  }
  if (active) meterFrame = requestAnimationFrame(drawMeters);
}

// Scroll the row's spectrogram one pixel left and paint the newest analyser frame (0-4 kHz) on the right.
function drawColumn(entry) {
  const c = entry.spec;
  const W = c.clientWidth, H = c.clientHeight;
  if (!W || !H) return;
  if (c.width !== W || c.height !== H) { c.width = W; c.height = H; }
  const g = c.getContext('2d');
  g.drawImage(c, -1, 0);
  const spec = entry.stream.spectrum();
  const top = Math.max(2, Math.round(spec.length * SPEC_TOP_HZ / (entry.stream.ctx.sampleRate / 2)));
  const col = g.createImageData(1, H);
  for (let y = 0; y < H; y++) {
    const bin = Math.floor((1 - (y + 0.5) / H) * top);
    const p = paletteIndex(spec[bin], -110, -30) * 3;
    col.data[y * 4] = PALETTE[p]; col.data[y * 4 + 1] = PALETTE[p + 1]; col.data[y * 4 + 2] = PALETTE[p + 2]; col.data[y * 4 + 3] = 255;
  }
  g.putImageData(col, W - 1, 0);
}

// ── Band view ───────────────────────────────────────────────────────────
const band = new BandView($('band-canvas'), $('band-hover'), {
  markers: bandMarkers,
  onPick: (hz) => {
    const m = bandMarkers().find((x) => x.hz === hz);
    if (m && m.kind === 'channel') {
      if (liveNow(m.label)) listenVoice(m.label);
      else toast(`${m.label} is not recording right now`, 'bad');
    } else {
      listenTap(`${(hz / 1e6).toFixed(5)}M`);
    }
  },
  onInfo: (text) => { $('band-info').textContent = text; },
});

function bandMarkers() {
  const out = [];
  for (const ch of (state.status && state.status.channels) || []) {
    if (!ch.enabled) continue;
    out.push({ hz: freqHz(ch.frequency), label: ch.frequency, kind: 'channel', listening: streams.has(`voice:${ch.frequency}`) });
  }
  for (const t of state.taps) out.push({ hz: t.frequency_hz, label: `${t.frequency} FM`, kind: 'tap' });
  return out;
}

// The spectrum stream runs only while the band card is on screen.
function syncBand() {
  if (!$('band-card').hidden && state.view === 'monitor' && !document.hidden) band.start();
  else band.stop();
}
document.addEventListener('visibilitychange', syncBand);

$('tap-form').addEventListener('submit', (e) => {
  e.preventDefault();
  const v = $('tap-freq').value.trim();
  if (!FREQ_RE.test(v)) { toast('Enter a frequency such as 446.2625', 'bad'); return; }
  listenTap(v);
  $('tap-freq').value = '';
});

$('live-pill').addEventListener('click', () => {
  location.hash = '#/monitor';
  requestAnimationFrame(() => $('listen-card').scrollIntoView({ block: 'nearest', behavior: 'smooth' }));
});

// ── Recordings ──────────────────────────────────────────────────────────
async function loadFrequencies() {
  try {
    const d = await api('/api/frequencies');
    const box = $('freq-chips');
    box.replaceChildren();
    const chip = (value, label) => el('button', {
      type: 'button', class: `chip ${state.freq === value ? 'active' : ''}`, text: label,
      onclick: () => { state.freq = value; state.page = 1; loadFrequenciesView(); loadRecordings(); },
    });
    box.append(chip('', 'All'));
    for (const f of d.frequencies) box.append(chip(f, f));
  } catch { /* keep the old chips */ }
}

function loadFrequenciesView() {
  document.querySelectorAll('#freq-chips .chip').forEach((c) => c.classList.toggle('active', (c.textContent === 'All' ? '' : c.textContent) === state.freq));
}

async function loadRecordings() {
  const q = new URLSearchParams({ page: state.page });
  if (state.search) q.set('search', state.search);
  if (state.freq) q.set('frequency', state.freq);
  if (state.emergency) q.set('emergency', '1');
  if (state.talkgroup) q.set('talkgroup', state.talkgroup);
  if (state.source) q.set('source', state.source);
  if (state.encrypted) q.set('encrypted', '1');
  if (state.callEmergency) q.set('call_emergency', '1');
  loadFrequenciesView();
  try {
    const d = await api('/api/audio_files?' + q);
    state.files = d.files;
    state.page = d.page;
    state.pageCount = d.page_count;
    for (const f of d.files) {
      const prev = state.lastByFreq.get(f.frequency);
      if (f.frequency && (!prev || (f.end || f.start) > prev)) state.lastByFreq.set(f.frequency, f.end || f.start);
    }
    renderRecordings(d);
  } catch (e) {
    $('rec-list').replaceChildren(el('p', { class: 'empty', text: 'Could not load recordings: ' + e.message }));
  }
}

function renderRecordings(d) {
  const filters = [state.freq, state.search && `"${state.search}"`, state.emergency && 'emergency keywords',
    state.talkgroup && `TG ${state.talkgroup}`, state.source && `radio ${state.source}`,
    state.encrypted && 'encrypted', state.callEmergency && 'radio emergency'].filter(Boolean);
  $('rec-count').textContent = `${d.total} recording${d.total === 1 ? '' : 's'}` + (filters.length ? ` matching ${filters.join(', ')}` : '');
  const list = $('rec-list');
  list.replaceChildren();
  if (!d.files.length) {
    list.append(el('p', { class: 'empty', text: d.total ? 'No recordings on this page.' : 'No recordings yet.' }));
  }
  for (const f of d.files) list.append(recordingRow(f));
  markPlaying();
  renderPager();
}

function recordingRow(f) {
  const dur = recordingSeconds(f);
  const text = f.transcript != null ? (f.transcript || '(no speech recognised)') : (f.is_transcribing ? 'Transcribing...' : 'Not transcribed');
  const row = el('div', {
    role: 'listitem', tabindex: '0',
    class: `rec ${f.emergency ? 'emergency' : ''} ${f.is_transcribing ? 'transcribing' : ''}`,
    'data-url': f.url,
    'aria-current': 'false',
    onclick: () => playOrToggle(f),
    onkeydown: (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); e.stopPropagation(); playOrToggle(f); } },
  },
  el('span', { class: 'rec-play', title: 'Play' }, svg('i-play'), svg('i-pause')),
  el('div', { class: 'rec-main' },
    el('div', { class: 'rec-top' },
      el('strong', { class: 'mono', text: f.frequency || f.filename }),
      el('span', { class: 'tag', text: (f.modulation || '').toUpperCase() }),
      f.emergency ? el('span', { class: 'tag bad', text: 'Emergency' }) : null,
      ...callTags(f.call),
      el('span', { class: 'rec-now' }),
      el('span', { class: 'rec-when muted', text: shortTime(f.start) })),
    el('p', { class: `rec-text ${f.transcript ? '' : 'muted'}`, text })),
  el('div', { class: 'rec-side muted' }, el('span', { class: 'mono', text: dur ? formatTime(dur) : '' }),
    el('span', { text: f.size_kb >= 1024 ? (f.size_kb / 1024).toFixed(1) + ' MB' : Math.round(f.size_kb || 0) + ' KB' })));
  return row;
}

// Talkgroup, radio ID, slot and flags of a per-call recording; the talkgroup and radio ID filter the list.
function callTags(c) {
  if (!c) return [];
  const pick = (key, value) => (e) => {
    e.stopPropagation();
    state[key] = String(value);
    $(key === 'talkgroup' ? 'flt-talkgroup' : 'flt-source').value = state[key];
    state.page = 1;
    loadRecordings();
  };
  const tgName = c.talkgroup_alias || c.talkgroup_name;
  const tg = tgName ? `TG ${c.talkgroup} ${tgName}` : `TG ${c.talkgroup}`;
  return [
    c.talkgroup != null ? el('button', { type: 'button', class: 'tag', text: tg, title: 'Show this talkgroup only', onclick: pick('talkgroup', c.talkgroup) }) : null,
    c.source != null ? el('button', { type: 'button', class: 'tag', text: c.source_alias ? `ID ${c.source} ${c.source_alias}` : `ID ${c.source}`,
      title: c.talker_alias || 'Show this radio only', onclick: pick('source', c.source) }) : null,
    c.slot ? el('span', { class: 'tag', text: `TS${c.slot}` }) : null,
    c.call_type === 'private' ? el('span', { class: 'tag', text: 'Private' }) : null,
    c.encrypted ? el('span', { class: 'tag warn', text: 'Encrypted', title: c.algorithm ? `Algorithm ${c.algorithm}, key ${c.key_id}` : '' }) : null,
    c.emergency ? el('span', { class: 'tag bad', text: 'Radio emergency' }) : null,
    c.parts ? el('span', { class: 'tag', text: `Part ${c.part}/${c.parts}` }) : null,
  ];
}

function callFilterActive() {
  return !!(state.talkgroup || state.source || state.encrypted || state.callEmergency);
}

function svg(id) {
  const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  const u = document.createElementNS('http://www.w3.org/2000/svg', 'use');
  u.setAttribute('href', '#' + id);
  s.append(u);
  return s;
}

function renderPager() {
  const p = $('rec-pager');
  p.replaceChildren();
  if (state.pageCount <= 1) return;
  const go = (n) => { state.page = n; loadRecordings(); $('main').scrollTo({ top: 0 }); };
  p.append(el('button', { class: 'btn', type: 'button', text: 'Newer', disabled: state.page <= 1, onclick: () => go(state.page - 1) }),
    el('span', { class: 'muted', text: `Page ${state.page} of ${state.pageCount}` }),
    el('button', { class: 'btn', type: 'button', text: 'Older', disabled: state.page >= state.pageCount, onclick: () => go(state.page + 1) }));
}

// The recording loaded in the player is marked "selected"; while its audio runs it is also "playing"
// (its round button then shows pause).
function markPlaying() {
  const url = player.file && player.file.url;
  const running = !!url && !player.audio.paused;
  document.querySelectorAll('.rec').forEach((r) => {
    const sel = r.dataset.url === url;
    r.classList.toggle('selected', sel);
    r.classList.toggle('playing', sel && running);
    r.setAttribute('aria-current', sel ? 'true' : 'false');
    r.querySelector('.rec-play').title = sel && running ? 'Pause' : 'Play';
    r.querySelector('.rec-now').textContent = sel ? (running ? 'Playing' : 'Paused') : '';
  });
}

// Previous/next recording in list order, crossing page boundaries.
async function step(dir) {
  if (!player.file) return;
  let i = state.files.findIndex((f) => f.url === player.file.url);
  if (i < 0) { if (state.files.length) player.load(state.files[0]); return; }
  i += dir;
  if (i >= 0 && i < state.files.length) { player.load(state.files[i]); markPlaying(); return; }
  const page = state.page + (i < 0 ? -1 : 1);
  if (page < 1 || page > state.pageCount) return;
  state.page = page;
  await loadRecordings();
  if (state.files.length) player.load(i < 0 ? state.files[state.files.length - 1] : state.files[0]);
  markPlaying();
}

async function transcribe(f) {
  try {
    const d = await postJSON('/api/transcribe', { file: f.url });
    if (d.status === 'already_transcribing') toast('Already being transcribed.');
    player.loadTranscript();
  } catch (e) {
    toast('Could not start transcription: ' + e.message, 'bad');
  }
}

let searchTimer = 0;
$('search-input').addEventListener('input', (e) => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    state.search = e.target.value.trim();
    state.page = 1;
    if (state.view !== 'recordings') location.hash = '#/recordings';
    else loadRecordings();
  }, 300);
});
$('flt-emergency').addEventListener('change', (e) => { state.emergency = e.target.checked; state.page = 1; loadRecordings(); });
$('flt-encrypted').addEventListener('change', (e) => { state.encrypted = e.target.checked; state.page = 1; loadRecordings(); });
$('flt-call-emergency').addEventListener('change', (e) => { state.callEmergency = e.target.checked; state.page = 1; loadRecordings(); });
for (const [id, key] of [['flt-talkgroup', 'talkgroup'], ['flt-source', 'source']]) {
  let timer = null;
  $(id).addEventListener('input', (e) => {
    clearTimeout(timer);
    timer = setTimeout(() => { state[key] = e.target.value.trim(); state.page = 1; loadRecordings(); }, 300);
  });
}

// ── Talkgroups and radio IDs ────────────────────────────────────────────
const lists = { kind: 'talkgroups', q: '' };

async function loadLists() {
  const tg = lists.kind === 'talkgroups';
  document.querySelectorAll('[data-tg-only]').forEach((n) => { n.hidden = !tg; });
  $('tg-title').textContent = tg ? 'Talkgroups' : 'Radio IDs';
  $('tg-export').href = '/api/talkgroups/export?kind=' + lists.kind;
  const q = new URLSearchParams({ kind: lists.kind, limit: '500' });
  if (lists.q) q.set('q', lists.q);
  try {
    const d = await api('/api/talkgroups?' + q);
    $('tg-count').textContent = `${d.total} ${tg ? 'talkgroup' : 'radio ID'}${d.total === 1 ? '' : 's'}` + (lists.q ? ` matching "${lists.q}"` : '');
    $('tg-record-unknown').checked = d.record_unknown !== false;
    $('tg-rows').replaceChildren(...d.items.map(listRow));
    $('tg-more').hidden = d.total <= d.items.length;
    $('tg-more').textContent = `Showing the first ${d.items.length}; search to find the others.`;
  } catch (e) {
    $('tg-rows').replaceChildren(el('tr', {}, el('td', { colspan: '6', class: 'muted', text: 'Could not load the list: ' + e.message })));
  }
}

function listRow(item) {
  const tg = lists.kind === 'talkgroups';
  const save = (field, value) => saveListItem({ id: item.id, [field]: value });
  const cell = (field) => el('td', {}, el('input', { class: 'input', value: item[field] || '', 'aria-label': field,
    onchange: (e) => save(field, e.target.value.trim()) }));
  const row = el('tr', { class: tg && !item.record ? 'off' : '' },
    el('td', { class: 'mono', text: String(item.id) }),
    cell('name'), cell('tag'),
    tg ? cell('category') : null,
    tg ? el('td', {}, el('input', { type: 'checkbox', checked: item.record, 'aria-label': 'Record calls',
      onchange: (e) => { row.classList.toggle('off', !e.target.checked); save('record', e.target.checked); } })) : null,
    el('td', {}, el('button', { type: 'button', class: 'btn', text: 'Delete', onclick: async () => {
      try { await postJSON('/api/talkgroups', { kind: lists.kind, delete: [item.id] }); row.remove(); } catch (e) { toast('Not deleted: ' + e.message, 'bad'); }
    } })));
  return row;
}

async function saveListItem(item) {
  try {
    await postJSON('/api/talkgroups', { kind: lists.kind, upsert: [item] });
  } catch (e) {
    toast('Not saved: ' + e.message, 'bad');
  }
}

$('tg-kind').addEventListener('change', (e) => { lists.kind = e.target.value; loadLists(); });
let listSearchTimer = null;
$('tg-search').addEventListener('input', (e) => {
  clearTimeout(listSearchTimer);
  listSearchTimer = setTimeout(() => { lists.q = e.target.value.trim(); loadLists(); }, 250);
});
$('tg-add').addEventListener('submit', async (e) => {
  e.preventDefault();
  const item = { id: $('tg-new-id').value.trim(), name: $('tg-new-name').value.trim(), tag: $('tg-new-tag').value.trim() };
  if (lists.kind === 'talkgroups') item.category = $('tg-new-category').value.trim();
  try {
    await postJSON('/api/talkgroups', { kind: lists.kind, upsert: [item] });
    $('tg-add').reset();
    loadLists();
  } catch (err) {
    toast('Not added: ' + err.message, 'bad');
  }
});
$('tg-import').addEventListener('click', async () => {
  const file = $('tg-file').files[0];
  if (!file) { $('tg-msg').textContent = 'Choose a CSV file first.'; return; }
  $('tg-msg').textContent = 'Importing...';
  try {
    const d = await postJSON('/api/talkgroups/import', { kind: lists.kind, csv: await file.text(), replace: $('tg-replace').checked });
    $('tg-msg').textContent = `Imported ${d.imported}; ${d.total} in the list.`;
    loadLists();
  } catch (e) {
    $('tg-msg').textContent = 'Not imported: ' + e.message;
  }
});
$('tg-record-unknown').addEventListener('change', async (e) => {
  try { await postJSON('/api/settings', { record_unknown_talkgroups: e.target.checked }); } catch (err) { toast('Not saved: ' + err.message, 'bad'); }
});

// ── Statistics ──────────────────────────────────────────────────────────
function hours(seconds) {
  return seconds >= 3600 ? `${(seconds / 3600).toFixed(1)} h` : seconds >= 60 ? `${Math.round(seconds / 60)} min` : `${Math.round(seconds)} s`;
}

function bars(rows, label, value, text, onclick) {
  const max = Math.max(1, ...rows.map(value));
  if (!rows.length) return [el('p', { class: 'muted small', text: 'Nothing in this period.' })];
  return rows.map((r) => el('div', { class: `st-bar ${onclick ? 'clickable' : ''}`, title: label(r), onclick: onclick ? () => onclick(r) : null },
    el('span', { class: 'st-name', text: label(r) }),
    el('span', { class: 'st-track' }, el('span', { class: 'st-fill', style: `width: ${(100 * value(r) / max).toFixed(1)}%` })),
    el('span', { class: 'muted mono', text: text(r) })));
}

async function loadStats() {
  try {
    // tz: the hour and day charts follow this browser's clock, not the server's TZ
    const d = await api(`/api/stats?days=${$('st-days').value}&tz=${-new Date().getTimezoneOffset()}`);
    const t = d.totals;
    const tile = (n, label) => el('div', { class: 'st-tile' }, el('strong', { text: String(n) }), el('span', { class: 'muted small', text: label }));
    $('st-tiles').replaceChildren(tile(t.recordings || 0, 'recordings'), tile(t.calls || 0, 'calls with a talkgroup'),
      tile(hours(t.seconds || 0), 'of audio'), tile(t.encrypted || 0, 'encrypted calls'),
      tile(t.radio_emergencies || 0, 'radio emergencies'), tile(t.keyword_alerts || 0, 'emergency keyword matches'));
    const named = (id, alias) => (alias ? `${id} ${alias}` : String(id));
    $('st-tgs').replaceChildren(...bars(d.talkgroups, (r) => 'TG ' + named(r.talkgroup, r.alias), (r) => r.calls,
      (r) => `${r.calls} · ${hours(r.seconds)}`, (r) => {
        state.talkgroup = String(r.talkgroup); $('flt-talkgroup').value = state.talkgroup; state.page = 1; location.hash = '#/recordings';
      }));
    $('st-srcs').replaceChildren(...bars(d.sources, (r) => 'ID ' + named(r.source, r.alias), (r) => r.calls, (r) => `${r.calls} · ${hours(r.seconds)}`));
    $('st-chans').replaceChildren(...bars(d.channels, (r) => r.channel, (r) => r.seconds, (r) => `${r.occupancy}% · ${r.recordings}`));
    const maxH = Math.max(1, ...d.by_hour);
    $('st-hours').replaceChildren(...d.by_hour.map((n, h) => el('div', { class: 'st-col', title: `${h}:00 · ${n}`, style: `height: ${(100 * n / maxH).toFixed(1)}%` })));
    if (!$('st-hours').nextElementSibling) {
      $('st-hours').after(el('div', { class: 'st-axis' }, ...Array.from({ length: 24 }, (_, h) => el('span', { text: h % 3 ? '' : String(h) }))));
    }
    $('st-days-bars').replaceChildren(...bars(d.by_day, (r) => r.day, (r) => r.recordings, (r) => String(r.recordings)));
  } catch (e) {
    $('st-tiles').replaceChildren(el('p', { class: 'empty', text: 'Could not load statistics: ' + e.message }));
  }
}
$('st-days').addEventListener('change', loadStats);

// ── Alerts ──────────────────────────────────────────────────────────────
function renderAlerts() {
  const seen = localStorage.getItem('dsd-alerts-seen') || '';
  const unseen = state.alerts.filter((a) => a.timestamp > seen).length;
  const badge = $('alert-count');
  badge.textContent = unseen > 99 ? '99+' : unseen;
  badge.hidden = !unseen;
  const list = $('alerts-list');
  list.replaceChildren();
  if (!state.alerts.length) list.append(el('li', { class: 'feed-empty muted', text: 'No alerts since the server started.' }));
  for (const a of state.alerts) {
    const f = fileFromUrl(a.file);
    list.append(el('li', { class: 'feed-item feed-alert clickable', onclick: () => player.load(f) },
      el('span', { class: 'feed-time', text: shortTime(a.timestamp) }),
      el('div', { class: 'feed-body' }, el('strong', { text: `${f.frequency}: ${alertTitle(a)}` }), el('span', { class: 'muted', text: a.text }))));
  }
}

async function loadAlerts() {
  try {
    state.alerts = (await api('/api/alert_status')).alerts;
    renderAlerts();
  } catch { /* keep */ }
}

$('alerts-btn').addEventListener('click', () => {
  const d = $('alerts-drawer');
  d.hidden = !d.hidden;
  if (!d.hidden && state.alerts.length) {
    localStorage.setItem('dsd-alerts-seen', state.alerts[0].timestamp);
    renderAlerts();
  }
});
$('alerts-close').addEventListener('click', () => { $('alerts-drawer').hidden = true; });

// ── Logs ────────────────────────────────────────────────────────────────
let logTimer = 0;
// dsd-fme colours its terminal output; the codes are noise in a web page.
const ANSI_CODES = /\x1b\[[0-9;?]*[A-Za-z]/g;

async function pollLogs() {
  clearTimeout(logTimer);
  if (state.view !== 'logs') return;
  if (!$('log-pause').checked && !document.hidden) {
    try {
      const src = $('log-source').value;
      const lines = await api('/api/logs?limit=600&channel=' + encodeURIComponent(src));
      renderLogs(lines);
      const sources = (await api('/api/log_sources')).sources;
      syncLogSources(sources);
    } catch { /* retry next tick */ }
  }
  logTimer = setTimeout(pollLogs, 2000);
}

function renderLogs(lines) {
  const out = $('log-output');
  const filter = $('log-filter').value.trim().toLowerCase();
  const atBottom = out.scrollHeight - out.scrollTop - out.clientHeight < 40;
  const frag = document.createDocumentFragment();
  for (const raw of lines) {
    const line = raw.replace(ANSI_CODES, '');
    if (filter && !line.toLowerCase().includes(filter)) continue;
    const cls = /error|crash|fail/i.test(line) ? 'bad' : /warn/i.test(line) ? 'warn' : /^\[system\]|^>/.test(line) ? 'sys' : '';
    frag.append(el('span', { class: `ln ${cls}`, text: line + '\n' }));
  }
  out.replaceChildren(frag);
  if (atBottom) out.scrollTop = out.scrollHeight;
}

function syncLogSources(sources) {
  const sel = $('log-source');
  const have = [...sel.options].map((o) => o.value);
  for (const s of sources) if (!have.includes(s)) sel.append(el('option', { value: s, text: s === 'system' ? 'System' : s }));
}

$('log-source').addEventListener('change', pollLogs);
$('log-filter').addEventListener('input', pollLogs);
$('log-pause').addEventListener('change', pollLogs);

// ── Settings ────────────────────────────────────────────────────────────
const GAINS = [0, 0.9, 1.4, 2.7, 3.7, 7.7, 8.7, 12.5, 14.4, 15.7, 16.6, 19.7, 20.7, 22.9, 25.4, 28.0, 29.7,
  32.8, 33.8, 36.4, 37.2, 38.6, 40.2, 42.1, 43.4, 43.9, 44.5, 48.0, 49.6];
const MAX_SPAN_HZ = 700000;
const FREQ_RE = /^\d+(\.\d+)?[kMG]?$/;

function initGainSelect() {
  const sel = $('s-gain');
  for (const g of GAINS) sel.append(el('option', { value: String(g), text: g === 0 ? 'Auto' : g.toFixed(1) }));
  sel.append(el('option', { value: 'custom', text: 'Custom' }));
  sel.addEventListener('change', () => { $('s-gain-custom').hidden = sel.value !== 'custom'; });
}

function freqHz(f) {
  const m = /^(\d+(?:\.\d+)?)([kMG]?)$/.exec(f);
  return m ? Math.round(parseFloat(m[1]) * { '': 1, k: 1e3, M: 1e6, G: 1e9 }[m[2]]) : NaN;
}

// Same spelling rule as the server: MHz with at least 4 decimals ("446.3" -> "446.3000M").
function canonicalFreq(v) {
  const s = String(v).trim();
  const m = /^(\d+)(?:\.(\d*))?([kKmMgG]?)$/.exec(s);
  if (!m) return s;
  if (m[3] === '' || m[3].toLowerCase() === 'm') return `${m[1]}.${(m[2] || '').padEnd(4, '0')}M`;
  return s;
}

function addChannelRow(ch = {}) {
  const modes = [...$('s-decoder-mode').options].map((o) => el('option', { value: o.value, text: o.textContent }));
  const row = el('div', { class: 'ch-row' },
    el('label', { class: 'toggle', title: 'When off, the channel is not captured or decoded' },
      el('input', { type: 'checkbox', class: 'ch-on', checked: ch.enabled !== false, 'aria-label': 'Channel enabled' })),
    el('input', { class: 'input mono ch-freq', placeholder: '446.0000M', value: ch.frequency || '', 'aria-label': 'Frequency' }),
    el('select', { class: 'input ch-modesel', 'aria-label': 'Decoder mode' }, modes),
    el('input', { class: 'input ch-trim', type: 'number', step: '100', placeholder: 'Fine tune Hz', value: ch.trim_hz || '', 'aria-label': 'Fine tune in Hz' }),
    el('select', { class: 'input ch-bw', 'aria-label': 'Channel filter bandwidth', title: 'Channel filter bandwidth' },
      BANDWIDTHS_KHZ.map((b) => el('option', { value: String(b), text: `${b} kHz` }))),
    el('input', { class: 'input ch-sq', type: 'number', step: '1', min: '-150', max: '-1', placeholder: 'Squelch dB',
      value: ch.squelch_db ?? '', 'aria-label': 'Squelch in dB, empty is off', title: 'Squelch in dB (empty = off), applied live' }),
    el('button', { class: 'icon-btn', type: 'button', 'aria-label': 'Remove channel', onclick: () => { row.remove(); channelsSummary(); } }, svg('i-close')),
    el('small', { class: 'ch-level muted mono' }));
  row.querySelector('.ch-modesel').value = ch.decoder_mode || 'dmr';
  row.querySelector('.ch-bw').value = String(ch.bandwidth_khz || 12);
  if (ch.frequency) row.dataset.freq = canonicalFreq(ch.frequency);
  row.addEventListener('input', channelsSummary);
  row.addEventListener('change', () => { row.classList.toggle('off', !row.querySelector('.ch-on').checked); channelsSummary(); });
  row.classList.toggle('off', ch.enabled === false);
  $('channel-rows').append(row);
  channelsSummary();
  return row;
}

// Alert rules editor (Settings, Alerts). Lists are typed comma separated.
const TONES = [['beep', 'Beep'], ['double', 'Two beeps'], ['triple', 'Three beeps'], ['siren', 'Siren'], ['none', 'No sound']];

function addRuleRow(r = {}) {
  const list = (v) => (v || []).join(', ');
  const field = (cls, label, value, placeholder) => el('label', { class: 'field' }, el('span', { text: label }),
    el('input', { class: `input ${cls}`, value: value || '', placeholder }));
  const row = el('div', { class: 'rule-row' },
    field('r-name', 'Name', r.name, 'Fire dispatch'),
    field('r-tgs', 'Talkgroups', list(r.talkgroups), '9, 1449'),
    field('r-srcs', 'Radio IDs', list(r.sources), '2501234'),
    field('r-tags', 'Talkgroup tags or categories', list(r.tags), 'Fire'),
    field('r-words', 'Words in the transcript', list(r.keywords), 'help, fire'),
    el('label', { class: 'field' }, el('span', { text: 'Sound' }),
      el('select', { class: 'input r-tone' }, TONES.map(([v, t]) => el('option', { value: v, text: t })))),
    el('div', { class: 'rule-flags' },
      el('label', { class: 'toggle' }, el('input', { type: 'checkbox', class: 'r-on', checked: r.enabled !== false }), el('span', { text: 'On' })),
      el('label', { class: 'toggle' }, el('input', { type: 'checkbox', class: 'r-emerg', checked: !!r.emergency }), el('span', { text: 'Radio emergency' })),
      el('label', { class: 'toggle' }, el('input', { type: 'checkbox', class: 'r-enc', checked: !!r.encrypted }), el('span', { text: 'Encrypted' })),
      el('label', { class: 'toggle' }, el('input', { type: 'checkbox', class: 'r-hook', checked: r.webhook !== false }), el('span', { text: 'Send to webhook' })),
      el('button', { type: 'button', class: 'btn', text: 'Remove', onclick: () => row.remove() })));
  row.querySelector('.r-tone').value = r.tone || 'beep';
  row.addEventListener('change', () => row.classList.toggle('off', !row.querySelector('.r-on').checked));
  row.classList.toggle('off', r.enabled === false);
  $('rule-rows').append(row);
  return row;
}

function readRules() {
  const split = (row, cls) => row.querySelector(cls).value.split(',').map((x) => x.trim()).filter(Boolean);
  return [...$('rule-rows').children].map((row) => ({
    name: row.querySelector('.r-name').value.trim(),
    talkgroups: split(row, '.r-tgs'),
    sources: split(row, '.r-srcs'),
    tags: split(row, '.r-tags'),
    keywords: split(row, '.r-words'),
    tone: row.querySelector('.r-tone').value,
    enabled: row.querySelector('.r-on').checked,
    emergency: row.querySelector('.r-emerg').checked,
    encrypted: row.querySelector('.r-enc').checked,
    webhook: row.querySelector('.r-hook').checked,
  }));
}

// Upload targets and MQTT (Settings, Uploads and MQTT).
const UPLOAD_TYPES = [['rdioscanner', 'Rdio Scanner'], ['openmhz', 'OpenMHz'], ['broadcastify', 'Broadcastify Calls']];

function addUploadRow(t = {}) {
  const list = (v) => (v || []).join(', ');
  const field = (cls, label, value, props = {}) => el('label', { class: 'field' }, el('span', { text: label }),
    el('input', { class: `input ${cls}`, value: value || '', ...props }));
  const row = el('div', { class: 'rule-row' },
    el('label', { class: 'field' }, el('span', { text: 'Service' }),
      el('select', { class: 'input u-type' }, UPLOAD_TYPES.map(([v, label]) => el('option', { value: v, text: label })))),
    field('u-url', 'Server URL', t.url, { placeholder: 'empty = the service default' }),
    field('u-system', 'System ID (OpenMHz: short name)', t.system),
    field('u-key', 'API key', t.api_key, { type: 'password', autocomplete: 'new-password' }),
    field('u-allow', 'Allow talkgroups', list(t.allow), { placeholder: 'all' }),
    field('u-deny', 'Deny talkgroups', list(t.deny)),
    el('div', { class: 'rule-flags' },
      el('label', { class: 'toggle' }, el('input', { type: 'checkbox', class: 'u-on', checked: t.enabled !== false }), el('span', { text: 'On' })),
      el('button', { type: 'button', class: 'btn', text: 'Remove', onclick: () => row.remove() })));
  row.querySelector('.u-type').value = t.type || 'rdioscanner';
  if (t.id) row.dataset.id = t.id;
  row.addEventListener('change', () => row.classList.toggle('off', !row.querySelector('.u-on').checked));
  row.classList.toggle('off', t.enabled === false);
  $('upload-rows').append(row);
  return row;
}

function readUploads() {
  const split = (row, cls) => row.querySelector(cls).value.split(',').map((x) => x.trim()).filter(Boolean);
  return [...$('upload-rows').children].map((row) => ({
    id: row.dataset.id || undefined,
    type: row.querySelector('.u-type').value,
    url: row.querySelector('.u-url').value.trim(),
    system: row.querySelector('.u-system').value.trim(),
    api_key: row.querySelector('.u-key').value.trim(),
    allow: split(row, '.u-allow'),
    deny: split(row, '.u-deny'),
    enabled: row.querySelector('.u-on').checked,
  }));
}

function fillMqtt(m = {}) {
  $('mq-on').checked = !!m.enabled;
  $('mq-host').value = m.host || '';
  $('mq-port').value = m.port || 1883;
  $('mq-topic').value = m.topic || '';
  $('mq-user').value = m.username || '';
  $('mq-pass').value = m.password || '';
}

function readMqtt() {
  return { enabled: $('mq-on').checked, host: $('mq-host').value.trim(), port: parseInt($('mq-port').value, 10) || 1883,
    topic: $('mq-topic').value.trim(), username: $('mq-user').value.trim(), password: $('mq-pass').value };
}

async function loadUploadLog() {
  try {
    const d = await api('/api/uploads');
    const items = d.recent.map((r) => el('li', { class: `feed-item ${r.ok ? 'feed-stt' : 'feed-alert'}` },
      el('span', { class: 'feed-time', text: shortTime(r.time) }),
      el('div', { class: 'feed-body' }, el('strong', { text: `${r.ok ? 'Sent' : 'Failed'}: TG ${r.talkgroup} to ${r.target}` }),
        el('span', { class: 'muted', text: r.ok ? r.file : r.message }))));
    if (d.queued) items.unshift(el('li', { class: 'feed-empty muted', text: `${d.queued} waiting to be sent.` }));
    $('upload-log').replaceChildren(...(items.length ? items : [el('li', { class: 'feed-empty muted', text: 'Nothing uploaded since the server started.' })]));
  } catch { /* keep */ }
}

// Trunked systems and scan lists (Settings).
const TRUNK_PROTOCOLS = [['dmr', 'DMR Tier III / Cap+ / Con+ / XPT'], ['p25', 'P25 Phase 1 and 2'], ['nxdn48', 'NXDN48'],
  ['nxdn96', 'NXDN96'], ['edacs', 'EDACS / ProVoice'], ['edacs_ea', 'EDACS extended addressing']];

function addTrunkRow(t = {}) {
  const field = (cls, label, value, props = {}) => el('label', { class: 'field' }, el('span', { text: label }),
    el('input', { class: `input ${cls}`, value: value ?? '', ...props }));
  const select = (cls, label, options) => el('label', { class: 'field' }, el('span', { text: label }),
    el('select', { class: `input ${cls}` }, options.map(([v, text]) => el('option', { value: v, text }))));
  const toggle = (cls, text, checked) => el('label', { class: 'toggle' }, el('input', { type: 'checkbox', class: cls, checked }), el('span', { text }));
  const row = el('div', { class: 'rule-row' },
    field('t-name', 'Name', t.name, { placeholder: 'Yerevan T3' }),
    select('t-mode', 'Mode', [['trunk', 'Trunk (follow the control channel)'], ['scan', 'Scan the channel map']]),
    select('t-proto', 'Protocol', TRUNK_PROTOCOLS),
    field('t-device', 'RTL-SDR (index or serial)', t.device ?? '1'),
    field('t-freq', 'Control channel / first frequency', t.frequency, { placeholder: '456.31875M' }),
    field('t-gain', 'Gain dB (0 = auto)', t.gain ?? 0, { type: 'number', step: '0.1', min: '0' }),
    field('t-ppm', 'PPM', t.ppm ?? 0, { type: 'number', step: '1' }),
    select('t-bw', 'Bandwidth', [4, 6, 8, 12, 16, 24].map((b) => [String(b), `${b} kHz`])),
    field('t-hang', 'Hang time (s)', t.hangtime ?? 1, { type: 'number', step: '0.5', min: '0' }),
    el('label', { class: 'field' }, el('span', { text: 'Channel map (channel,frequency per line)' }),
      el('textarea', { class: 'input t-map', rows: '3', placeholder: '999,456.31875M\n36,455.75625M' })),
    el('div', { class: 'rule-flags' },
      toggle('t-on', 'On', t.enabled !== false), toggle('t-private', 'Follow private calls', t.private_calls !== false),
      toggle('t-data', 'Follow data calls', !!t.data_calls),
      el('button', { type: 'button', class: 'btn', text: 'Remove', onclick: () => row.remove() })));
  row.querySelector('.t-mode').value = t.mode || 'trunk';
  row.querySelector('.t-proto').value = t.protocol || 'dmr';
  row.querySelector('.t-bw').value = String(t.bandwidth || 12);
  row.querySelector('.t-map').value = (t.channel_map || []).map((c) => `${c.channel},${c.frequency}`).join('\n');
  row.addEventListener('change', () => row.classList.toggle('off', !row.querySelector('.t-on').checked));
  row.classList.toggle('off', t.enabled === false);
  $('trunk-rows').append(row);
  return row;
}

function readTrunked() {
  const val = (row, cls) => row.querySelector(cls).value.trim();
  return [...$('trunk-rows').children].map((row) => ({
    name: val(row, '.t-name'), mode: val(row, '.t-mode'), protocol: val(row, '.t-proto'), device: val(row, '.t-device'),
    frequency: val(row, '.t-freq'), gain: parseFloat(val(row, '.t-gain')) || 0, ppm: parseInt(val(row, '.t-ppm'), 10) || 0,
    bandwidth: parseInt(val(row, '.t-bw'), 10), hangtime: parseFloat(val(row, '.t-hang')) || 0,
    enabled: row.querySelector('.t-on').checked, private_calls: row.querySelector('.t-private').checked,
    data_calls: row.querySelector('.t-data').checked,
    channel_map: val(row, '.t-map').split('\n').map((l) => l.split(',').map((x) => x.trim())).filter((p) => p[0])
      .map(([channel, frequency]) => ({ channel, frequency })),
  }));
}

function readChannels() {
  const out = [], errs = [], seen = new Set(), hzs = [];
  for (const row of document.querySelectorAll('.ch-row')) {
    row.classList.remove('invalid');
    const f = canonicalFreq(row.querySelector('.ch-freq').value);
    const trimRaw = row.querySelector('.ch-trim').value.trim();
    const trim = trimRaw === '' ? 0 : Number(trimRaw);
    const hz = FREQ_RE.test(f) ? freqHz(f) : NaN;
    const sqRaw = row.querySelector('.ch-sq').value.trim();
    const sq = sqRaw === '' ? null : Number(sqRaw);
    let why = null;
    if (!(hz >= 1e6 && hz <= 2e9)) why = `invalid frequency "${f || '(empty)'}"`;
    else if (!Number.isInteger(trim) || Math.abs(trim) > 20000) why = 'fine tune must be a whole number within 20000 Hz';
    else if (seen.has(hz)) why = 'duplicate frequency ' + f;
    else if (sq != null && !(sq >= -150 && sq < 0)) why = `squelch for ${f} must be between -150 and 0 dB (empty = off)`;
    if (why) { row.classList.add('invalid'); errs.push(why); continue; }
    seen.add(hz);
    const enabled = row.querySelector('.ch-on').checked;
    if (enabled) hzs.push(hz);
    const item = { frequency: f, decoder_mode: row.querySelector('.ch-modesel').value };
    if (trim) item.trim_hz = trim;
    if (!enabled) item.enabled = false;
    const bw = parseInt(row.querySelector('.ch-bw').value, 10);
    if (bw !== 12) item.bandwidth_khz = bw;
    if (sq != null) item.squelch_db = sq;
    out.push(item);
  }
  if (!errs.length && hzs.length > 1) {
    const span = Math.max(...hzs) - Math.min(...hzs);
    if (span > MAX_SPAN_HZ) errs.push(`channels span ${Math.round(span / 1000)} kHz; one dongle covers at most ${MAX_SPAN_HZ / 1000} kHz`);
  }
  return { channels: out, error: errs.join('; ') || null };
}

function channelsSummary() {
  const rows = [...document.querySelectorAll('.ch-row')];
  const hzs = rows.filter((r) => r.querySelector('.ch-on').checked)
    .map((r) => freqHz(canonicalFreq(r.querySelector('.ch-freq').value))).filter((h) => h >= 1e6);
  $('channels-summary').textContent = !rows.length ? 'Single-frequency mode'
    : !hzs.length ? 'All channels disabled: capture is idle'
    : `${hzs.length} of ${rows.length} enabled, span ${Math.round((Math.max(...hzs) - Math.min(...hzs)) / 1000)} kHz`;
  applyReceiverMode(rows.length > 0, hzs.length);
}

// Gain, PPM and the device apply in both modes. Frequency, decoder mode, bandwidth and squelch of the Radio card apply
// only when the channel list is empty: each channel has its own, so they are greyed out in multi-channel mode.
const SINGLE_ONLY_IDS = ['s-frequency', 's-frequency-unit', 's-decoder-mode', 's-bandwidth', 's-squelch'];

function applyReceiverMode(multi, enabled) {
  for (const id of SINGLE_ONLY_IDS) {
    $(id).disabled = multi;
    $(id).closest('.field').classList.toggle('inactive', multi);
  }
  const note = $('rtl-mode-note');
  note.classList.toggle('multi', multi);
  note.textContent = !multi
    ? 'Single-frequency mode: one frequency, set below. Add channels above to record several frequencies with this dongle.'
    : !enabled ? 'Multi-channel mode with every channel disabled: nothing is captured and no SDR process runs.'
    : 'Multi-channel mode: gain, PPM and the SDR device apply to all channels. Frequency, decoder mode, bandwidth and squelch below are ignored (each channel has its own) and apply again when the channel list is empty.';
}

function setMsg(text, kind = '') {
  const m = $('settings-msg');
  m.textContent = text;
  m.className = `settings-msg ${kind}`;
}

async function loadSettings() {
  try {
    const s = await api('/api/settings');
    state.settings = s;
    const fm = /^([\d.]+)([a-zA-Z]*)$/.exec(s.frequency || '');
    $('s-frequency').value = fm ? fm[1] : (s.frequency || '');
    $('s-frequency-unit').value = fm && fm[2] ? fm[2] : 'M';
    const gain = Number(s.gain ?? 0);
    const preset = GAINS.find((g) => Math.abs(g - gain) < 0.01);
    $('s-gain').value = preset != null ? String(preset) : 'custom';
    $('s-gain-custom').hidden = preset != null;
    $('s-gain-custom').value = preset != null ? '' : gain;
    $('s-ppm').value = s.ppm ?? 0;
    $('s-squelch').value = s.squelch ?? 0;
    $('s-bandwidth').value = String(s.bandwidth || 12);
    $('s-decoder-mode').value = s.decoder_mode || 'auto';
    $('s-archive-dir').value = s.archive_dir || '';
    $('s-file-size').value = s.file_size_limit_mb ?? 5;
    $('s-file-age').value = s.file_max_age_minutes ?? 15;
    $('s-min-kb').value = s.min_recording_kb ?? 0;
    $('s-ret-days').value = s.retention_days ?? 0;
    $('s-ret-gb').value = s.retention_max_gb ?? 0;
    $('s-recording-mode').value = s.recording_mode === 'calls' ? 'calls' : 'slices';
    $('s-min-call').value = s.min_call_seconds ?? 1;
    $('s-max-call').value = s.max_call_seconds ?? 0;
    $('s-keep-encrypted').checked = s.keep_encrypted_calls !== false;
    recordingModeFields();
    $('s-page-size').value = s.page_size || 10;
    $('s-stt-language').value = s.stt_language || 'hy';
    if (!$('s-stt-language').value) $('s-stt-language').append(el('option', { value: s.stt_language, text: s.stt_language, selected: true }));
    $('s-stt-engine').value = s.stt_engine || 'auto';
    $('s-stt-mode').value = s.stt_mode || 'budget';
    $('s-auto-transcribe').checked = !!s.auto_transcribe;
    $('s-auto-transcribe').disabled = s.ai_available === false;
    $('s-live-transcribe').checked = !!s.live_transcribe;
    $('s-live-transcribe').disabled = s.ai_available === false;
    $('stt-note').textContent = s.ai_available === false ? 'Speech to text is not available on 32-bit ARM builds.' : '';
    $('s-keywords').value = (s.emergency_keywords || []).join('\n');
    $('s-webhook').value = s.alert_webhook_url || '';
    $('trunk-rows').replaceChildren();
    (s.trunked_systems || []).forEach((t) => addTrunkRow(t));
    $('s-conventional').checked = s.conventional_enabled !== false;
    $('upload-rows').replaceChildren();
    (s.uploads || []).forEach((t) => addUploadRow(t));
    fillMqtt(s.mqtt);
    loadUploadLog();
    $('rule-rows').replaceChildren();
    (s.alert_rules || []).forEach((r) => addRuleRow(r));
    $('channel-rows').replaceChildren();
    (s.channels || []).forEach((c) => addChannelRow(c));
    channelsSummary();
    $('channels-error').hidden = true;
    setMsg('');
    loadDevices(s.device_index ?? 0);
  } catch (e) {
    setMsg('Could not load settings: ' + e.message, 'bad');
  }
}

// Show only the file options of the selected recording mode.
function recordingModeFields() {
  const calls = $('s-recording-mode').value === 'calls';
  document.querySelectorAll('[data-calls-only]').forEach((n) => { n.hidden = !calls; });
  document.querySelectorAll('[data-slices-only]').forEach((n) => { n.hidden = calls; });
}

async function loadDevices(current) {
  const sel = $('s-device-index');
  sel.replaceChildren(el('option', { value: String(current), text: `Device ${current} (scanning...)` }));
  try {
    const devs = await api('/api/sdr/devices');
    sel.replaceChildren();
    // An index or a serial is stored as chosen; a serial keeps pointing at the same dongle when USB order changes.
    for (const d of devs) {
      sel.append(el('option', { value: String(d.index), text: `${d.index}: ${d.name}${d.serial ? ` (SN ${d.serial})` : ''}` }));
      if (d.serial) sel.append(el('option', { value: d.serial, text: `SN ${d.serial}: ${d.name}` }));
    }
    if (!devs.some((d) => String(d.index) === String(current) || d.serial === String(current))) {
      sel.append(el('option', { value: String(current), text: `Device ${current} (not found)` }));
    }
    sel.value = String(current);
    $('sdr-warning').hidden = devs.length > 0;
  } catch {
    sel.replaceChildren(el('option', { value: String(current), text: `Device ${current}` }));
  }
}

async function saveSettings(e) {
  e.preventDefault();
  const ch = readChannels();
  $('channels-error').textContent = ch.error || '';
  $('channels-error').hidden = !ch.error;
  if (ch.error) { setMsg('Not saved: fix the channel list first.', 'bad'); return; }
  const num = (id, d) => { const v = parseFloat($(id).value); return isNaN(v) ? d : v; };
  const freq = $('s-frequency').value.trim();
  const payload = {
    frequency: freq ? freq + ($('s-frequency-unit').value === 'Hz' ? '' : $('s-frequency-unit').value) : '',
    gain: $('s-gain').value === 'custom' ? num('s-gain-custom', 0) : parseFloat($('s-gain').value),
    ppm: Math.round(num('s-ppm', 0)),
    squelch: Math.round(num('s-squelch', 0)),
    bandwidth: parseInt($('s-bandwidth').value, 10),
    decoder_mode: $('s-decoder-mode').value,
    device_index: /^\d+$/.test($('s-device-index').value) ? parseInt($('s-device-index').value, 10) : $('s-device-index').value,
    archive_dir: $('s-archive-dir').value.trim(),
    file_size_limit_mb: num('s-file-size', 5),
    file_max_age_minutes: Math.max(0, num('s-file-age', 15)),
    min_recording_kb: Math.max(0, num('s-min-kb', 0)),
    retention_days: Math.max(0, num('s-ret-days', 0)),
    retention_max_gb: Math.max(0, num('s-ret-gb', 0)),
    recording_mode: $('s-recording-mode').value,
    min_call_seconds: Math.max(0, num('s-min-call', 1)),
    max_call_seconds: Math.max(0, num('s-max-call', 0)),
    keep_encrypted_calls: $('s-keep-encrypted').checked,
    page_size: Math.round(num('s-page-size', 10)),
    stt_language: $('s-stt-language').value,
    stt_engine: $('s-stt-engine').value,
    stt_mode: $('s-stt-mode').value,
    auto_transcribe: $('s-auto-transcribe').checked,
    live_transcribe: $('s-live-transcribe').checked,
    emergency_keywords: $('s-keywords').value.split('\n').map((s) => s.trim()).filter(Boolean),
    alert_webhook_url: $('s-webhook').value.trim(),
    alert_rules: readRules(),
    trunked_systems: readTrunked(),
    conventional_enabled: $('s-conventional').checked,
    uploads: readUploads(),
    mqtt: readMqtt(),
    channels: ch.channels,
  };
  try {
    const d = await postJSON('/api/settings', payload);
    state.settings = d.settings;
    setMsg('Saved.', 'good');
    loadFrequencies();
  } catch (err) {
    setMsg('Not saved: ' + err.message, 'bad');
  }
}

$('settings-form').addEventListener('submit', saveSettings);
$('s-recording-mode').addEventListener('change', recordingModeFields);
$('add-trunk-btn').addEventListener('click', () => addTrunkRow().querySelector('.t-name').focus());
$('add-upload-btn').addEventListener('click', () => addUploadRow().querySelector('.u-system').focus());
$('add-rule-btn').addEventListener('click', () => addRuleRow().querySelector('.r-name').focus());
$('reload-settings-btn').addEventListener('click', loadSettings);
$('webhook-test-btn').addEventListener('click', async () => {
  const out = $('webhook-result');
  out.className = 'muted';
  out.textContent = 'Sending...';
  try {
    const r = await postJSON('/api/alerts/test', { url: $('s-webhook').value.trim() });
    out.className = r.ok ? 'form-ok' : 'form-error';
    out.textContent = r.ok ? `Delivered: the receiver answered HTTP ${r.status}.` : `Not delivered: ${r.error}.`;
  } catch (e) {
    out.className = 'form-error';
    out.textContent = 'Not delivered: ' + e.message;
  }
});
$('add-channel-btn').addEventListener('click', () => addChannelRow().querySelector('.ch-freq').focus());

// Archive folder picker (browsing is limited to the server's root folder).
async function browse(path) {
  try {
    const d = await api('/api/fs' + (path ? '?path=' + encodeURIComponent(path) : ''));
    $('dir-current').textContent = d.current_dir;
    $('dir-dialog').dataset.path = d.current_dir;
    const list = $('dir-list');
    list.replaceChildren();
    if (d.parent_dir) list.append(el('li', {}, el('button', { type: 'button', class: 'dir up', text: '.. (up)', onclick: () => browse(d.parent_dir) })));
    for (const dir of d.directories) list.append(el('li', {}, el('button', { type: 'button', class: 'dir', text: dir.name, onclick: () => browse(dir.path) })));
    if (!d.directories.length) list.append(el('li', { class: 'muted small', text: 'No sub-folders.' }));
  } catch (e) {
    $('dir-current').textContent = e.message;
  }
}
$('browse-dir-btn').addEventListener('click', () => { browse($('s-archive-dir').value.trim()); $('dir-dialog').showModal(); });
$('dir-dialog').addEventListener('close', () => {
  if ($('dir-dialog').returnValue === 'select' && $('dir-dialog').dataset.path) $('s-archive-dir').value = $('dir-dialog').dataset.path;
});

// ── Global keys, theme, offline ─────────────────────────────────────────
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') { $('alerts-drawer').hidden = true; return; }
  if (isTyping(e) || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.key === '/') { e.preventDefault(); $('search-input').focus(); return; }
  if (!player.file) return;
  if (e.key === ' ') { e.preventDefault(); player.toggle(); }
  else if (e.key === 'ArrowLeft') player.skip(-5);
  else if (e.key === 'ArrowRight') player.skip(5);
  else if (e.key === 'j') step(1);
  else if (e.key === 'k') step(-1);
  else if (e.key === '+' || e.key === '=') player.zoom(0.5);
  else if (e.key === '-') player.zoom(2);
});

$('theme-btn').addEventListener('click', () => {
  const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
  document.documentElement.dataset.theme = next;
  localStorage.setItem('dsd-theme', next);
  if (player.file) player.setView(...player.view);
});

const syncOnline = () => { $('offline-bar').hidden = navigator.onLine; };
window.addEventListener('online', syncOnline);
window.addEventListener('offline', syncOnline);

// Relative "last recording" times age while the page stays open.
setInterval(() => { if (state.status && !document.hidden) renderStatus(state.status); }, 30000);

// ── Boot ────────────────────────────────────────────────────────────────
initGainSelect();
syncOnline();
route();
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
fetch('/api/auth').then((r) => r.json()).catch(() => ({})).then((auth) => {
  $('logout-btn').hidden = !(auth.required && auth.authenticated);
  if (auth.required && !auth.authenticated) { showLogin(); return; }
  connectEvents();
  loadFrequencies();
  loadAlerts();
  loadLiveText();
  if (state.view !== 'recordings') loadRecordings();
});
