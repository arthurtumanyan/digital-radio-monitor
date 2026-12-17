// Live listening and the band view. Audio arrives as raw s16 mono over a long HTTP response and is
// scheduled into Web Audio with a small jitter buffer; the band view draws the spectrum stream as a waterfall.
import { PALETTE } from './dsp.js';

const LATENCY = 0.3;       // seconds of audio kept queued ahead of the play position
const MAX_AHEAD = 1.5;     // beyond this the stream has fallen behind: drop audio to catch up
const QUIET_AFTER = 1.2;   // no audio for this long reads as "quiet" (no call / squelch closed)

export class LiveStream {
  constructor(ctx, url, hooks) {
    this.ctx = ctx;
    this.url = url;
    this.hooks = hooks;              // onState(state), onEnd(reason)
    this.state = 'connecting';
    this.lastData = 0;
    this.nextTime = 0;
    this.carry = null;
    this.stopped = false;
    this.gain = ctx.createGain();
    this.analyser = ctx.createAnalyser();
    this.analyser.fftSize = 1024;
    this.analyser.smoothingTimeConstant = 0.2;
    this.gain.connect(this.analyser);
    this.analyser.connect(ctx.destination);
    this.time = new Float32Array(this.analyser.fftSize);
    this.freq = new Float32Array(this.analyser.frequencyBinCount);
    this._run();
  }

  setVolume(v) { this.gain.gain.value = v; }

  stop() {
    this.stopped = true;
    if (this.abort) this.abort.abort();
    this.gain.disconnect();
    this.analyser.disconnect();
  }

  // Level in dBFS of what is playing now, and the spectrum (dB per bin, 0 Hz up to half the context rate).
  level() {
    this.analyser.getFloatTimeDomainData(this.time);
    let sum = 0;
    for (const v of this.time) sum += v * v;
    return 10 * Math.log10(sum / this.time.length + 1e-12);
  }

  spectrum() {
    this.analyser.getFloatFrequencyData(this.freq);
    return this.freq;
  }

  _setState(s) {
    if (s !== this.state) { this.state = s; this.hooks.onState(s); }
  }

  tick() {
    if (this.state === 'live' && performance.now() - this.lastData > QUIET_AFTER * 1000) this._setState('quiet');
  }

  async _run() {
    this.abort = new AbortController();
    let reason = 'ended';
    try {
      const r = await fetch(this.url, { signal: this.abort.signal, cache: 'no-store' });
      if (!r.ok) {
        const body = await r.json().catch(() => ({}));
        throw new Error(body.error || `HTTP ${r.status}`);
      }
      this.rate = parseInt(r.headers.get('X-Sample-Rate'), 10) || 8000;
      this._setState('quiet');
      const reader = r.body.getReader();
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        this._play(value);
      }
    } catch (e) {
      if (this.stopped) return;
      reason = e.message || String(e);
      this._setState('error');
    }
    if (!this.stopped) this.hooks.onEnd(reason);
  }

  _play(bytes) {
    let buf = bytes;
    if (this.carry) {
      buf = new Uint8Array(this.carry.length + bytes.length);
      buf.set(this.carry);
      buf.set(bytes, this.carry.length);
      this.carry = null;
    }
    const n = buf.length >> 1;
    if (buf.length & 1) this.carry = buf.slice(buf.length - 1);
    if (!n) return;
    const pcm = new Int16Array(buf.buffer.slice(buf.byteOffset, buf.byteOffset + n * 2));
    const now = this.ctx.currentTime;
    if (this.nextTime < now) this.nextTime = now + LATENCY;
    if (this.nextTime > now + MAX_AHEAD) return;
    const ab = this.ctx.createBuffer(1, n, this.rate);
    const ch = ab.getChannelData(0);
    for (let i = 0; i < n; i++) ch[i] = pcm[i] / 32768;
    const src = this.ctx.createBufferSource();
    src.buffer = ab;
    src.connect(this.gain);
    src.start(this.nextTime);
    this.nextTime += n / this.rate;
    this.lastData = performance.now();
    this._setState('live');
  }
}

// One AudioContext for every stream; it can only start after a click, which is when listening starts.
let audioCtx = null;
export function audioContext() {
  if (!audioCtx) audioCtx = new AudioContext();
  if (audioCtx.state === 'suspended') audioCtx.resume();
  return audioCtx;
}

// ── Band view ───────────────────────────────────────────────────────────
const HISTORY = 240;         // waterfall rows kept (about 24 s at 10 frames a second)
const SPEC_FRACTION = 0.34;  // top part of the canvas is the spectrum trace

export class BandView {
  constructor(canvas, hover, hooks) {
    this.canvas = canvas;
    this.hover = hover;
    this.hooks = hooks;          // onPick(hz), markers() -> [{hz, label, kind}], onInfo(text)
    this.active = false;
    this.bins = 0;
    this.history = document.createElement('canvas');
    this.floor = null;
    canvas.addEventListener('click', (e) => {
      if (this.bins) this.hooks.onPick(this._hzAt(e.offsetX));
    });
    canvas.addEventListener('mousemove', (e) => {
      if (!this.bins) return;
      const hz = this._hzAt(e.offsetX);
      const m = this._markerNear(hz);
      this.hover.hidden = false;
      this.hover.textContent = m ? `${m.label} · listen` : `${(hz / 1e6).toFixed(4)} MHz · listen as FM`;
      this.hover.style.left = `${Math.min(e.offsetX + 12, canvas.clientWidth - this.hover.offsetWidth - 4)}px`;
    });
    canvas.addEventListener('mouseleave', () => { this.hover.hidden = true; });
    new ResizeObserver(() => requestAnimationFrame(() => this.draw())).observe(canvas);
  }

  start() {
    if (this.active) return;
    this.active = true;
    this._run();
  }

  stop() {
    this.active = false;
    if (this.abort) this.abort.abort();
  }

  // Snap a click to the nearest 6.25 kHz step; on a marker, use the marker's own frequency.
  _hzAt(x) {
    const raw = this.center - this.span / 2 + (x / this.canvas.clientWidth) * this.span;
    const m = this._markerNear(raw);
    return m ? m.hz : Math.round(raw / 6250) * 6250;
  }

  _markerNear(hz) {
    const tol = Math.max(6250, this.span / this.canvas.clientWidth * 6);
    return this.hooks.markers().find((m) => Math.abs(m.hz - hz) <= tol);
  }

  async _run() {
    while (this.active) {
      this.abort = new AbortController();
      try {
        const r = await fetch('/api/live/spectrum', { signal: this.abort.signal, cache: 'no-store' });
        if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || `HTTP ${r.status}`);
        this.center = parseInt(r.headers.get('X-Center-Hz'), 10);
        this.span = parseInt(r.headers.get('X-Span-Hz'), 10);
        const bins = parseInt(r.headers.get('X-Bins'), 10);
        if (bins !== this.bins) {
          this.bins = bins;
          this.history.width = bins;
          this.history.height = HISTORY;
          this.rows = this.history.getContext('2d');
          this.rows.fillStyle = `rgb(${PALETTE[0]},${PALETTE[1]},${PALETTE[2]})`;
          this.rows.fillRect(0, 0, bins, HISTORY);
          this.row = this.rows.createImageData(bins, 1);
        }
        this.hooks.onInfo(`${((this.center - this.span / 2) / 1e6).toFixed(4)} - ${((this.center + this.span / 2) / 1e6).toFixed(4)} MHz`);
        const reader = r.body.getReader();
        let pending = new Uint8Array(0);
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          const buf = new Uint8Array(pending.length + value.length);
          buf.set(pending);
          buf.set(value, pending.length);
          let off = 0;
          for (; off + bins <= buf.length; off += bins) this._frame(buf.subarray(off, off + bins));
          pending = buf.slice(off);
          this.draw();
        }
      } catch (e) {
        if (!this.active) return;
        this.hooks.onInfo(e.message || String(e));
      }
      if (this.active) await new Promise((res) => setTimeout(res, 2000));
    }
  }

  // Bytes are dB * 2 + 240. The colour scale follows the noise floor so a weak band still shows detail.
  _frame(f) {
    const sorted = Array.from(f).sort((a, b) => a - b);
    const noise = sorted[Math.floor(sorted.length * 0.2)];
    this.floor = this.floor == null ? noise : this.floor * 0.95 + noise * 0.05;
    this.last = f.slice();
    this.rows.drawImage(this.history, 0, 1);
    const lo = this.floor - 6, range = 100;       // 50 dB of colour above the floor
    const px = this.row.data;
    for (let i = 0; i < f.length; i++) {
      const p = Math.max(0, Math.min(255, ((f[i] - lo) / range) * 255)) | 0;
      px[i * 4] = PALETTE[p * 3];
      px[i * 4 + 1] = PALETTE[p * 3 + 1];
      px[i * 4 + 2] = PALETTE[p * 3 + 2];
      px[i * 4 + 3] = 255;
    }
    this.rows.putImageData(this.row, 0, 0);
  }

  draw() {
    const c = this.canvas;
    const dpr = window.devicePixelRatio || 1;
    const W = Math.max(1, Math.round(c.clientWidth * dpr)), H = Math.max(1, Math.round(c.clientHeight * dpr));
    if (c.width !== W || c.height !== H) { c.width = W; c.height = H; }
    const g = c.getContext('2d');
    const specH = Math.round(H * SPEC_FRACTION);
    g.fillStyle = '#070b16';
    g.fillRect(0, 0, W, H);
    if (!this.bins) return;
    g.imageSmoothingEnabled = true;
    g.drawImage(this.history, 0, 0, this.bins, HISTORY, 0, specH, W, H - specH);
    if (this.last) {
      const lo = this.floor - 10, range = 120;
      g.beginPath();
      g.moveTo(0, specH);
      for (let x = 0; x < W; x++) {
        const a = Math.floor((x / W) * this.bins), b = Math.max(a + 1, Math.floor(((x + 1) / W) * this.bins));
        let v = 0;
        for (let i = a; i < b; i++) if (this.last[i] > v) v = this.last[i];
        g.lineTo(x, specH - Math.max(0, Math.min(1, (v - lo) / range)) * (specH - 4));
      }
      g.lineTo(W, specH);
      g.closePath();
      g.fillStyle = 'rgba(56, 189, 248, 0.25)';
      g.fill();
      g.strokeStyle = '#7dd3fc';
      g.lineWidth = dpr;
      g.stroke();
    }
    g.font = `${11 * dpr}px ui-monospace, monospace`;
    g.textBaseline = 'top';
    // Labels of close frequencies go on lower rows so they stay readable.
    const rowEnds = [];
    const placed = this.hooks.markers()
      .map((m) => ({ m, x: ((m.hz - (this.center - this.span / 2)) / this.span) * W }))
      .filter((p) => p.x >= 0 && p.x <= W)
      .sort((a, b) => a.x - b.x);
    for (const { m, x } of placed) {
      g.fillStyle = m.kind === 'tap' ? 'rgba(251, 191, 36, 0.9)' : m.listening ? 'rgba(52, 211, 153, 0.95)' : 'rgba(165, 180, 252, 0.85)';
      g.fillRect(Math.round(x) - dpr, 0, 2 * dpr, specH);
      g.globalAlpha = 0.4;                       // thin over the waterfall so the signal under it stays visible
      g.fillRect(Math.round(x), specH, dpr, H - specH);
      g.globalAlpha = 1;
      const tw = g.measureText(m.label).width + 8 * dpr;
      const lx = Math.min(Math.max(0, x - tw / 2), W - tw);
      let row = rowEnds.findIndex((end) => lx > end + 3 * dpr);
      if (row < 0) row = rowEnds.length;
      rowEnds[row] = lx + tw;
      const ly = (4 + row * 19) * dpr;
      g.fillRect(lx, ly, tw, 16 * dpr);
      g.fillStyle = '#0b1020';
      g.fillText(m.label, lx + 4 * dpr, ly + 2 * dpr);
    }
  }
}
