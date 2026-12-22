// Recording player: <audio> playback, canvas waveform + spectrogram with zoom/pan,
// overview strip and a transcript that follows playback.
import { powerSpectrum, PALETTE, paletteIndex, formatTime } from './dsp.js';

const VIS_RATE = 8000;      // recordings carry 8 kHz decoded voice; analyse at that rate
const PEAK_BUCKET = 64;     // samples per precomputed min/max pair
const FFT_SIZE = 256;
const MIN_VIEW = 0.5;       // seconds visible at maximum zoom

export class Player {
  constructor(root, hooks) {
    this.root = root;
    this.hooks = hooks;
    this.audio = root.querySelector('audio');
    this.canvas = root.querySelector('.pl-canvas');
    this.overview = root.querySelector('.pl-overview');
    this.file = null;
    this.samples = null;
    this.peaks = null;
    this.duration = 0;
    this.view = [0, 0];
    this.segments = [];
    this.base = document.createElement('canvas');   // waveform + spectrogram for the current view
    this.loadToken = 0;
    this.drag = null;
    this.dbRange = [-90, -20];
    this._bind();
    // Resize on the next frame so changing the canvas size never feeds back into the same observer pass.
    new ResizeObserver(() => requestAnimationFrame(() => this._layout())).observe(this.canvas);
  }

  $(sel) { return this.root.querySelector(sel); }

  _bind() {
    const a = this.audio;
    this.$('.pl-play').addEventListener('click', () => this.toggle());
    this.$('.pl-prev').addEventListener('click', () => this.hooks.onPrev());
    this.$('.pl-next').addEventListener('click', () => this.hooks.onNext());
    this.$('.pl-close').addEventListener('click', () => this.close());
    this.$('.pl-transcribe').addEventListener('click', () => this.file && this.hooks.onTranscribe(this.file));
    this.$('.pl-zoom-in').addEventListener('click', () => this.zoom(0.5));
    this.$('.pl-zoom-out').addEventListener('click', () => this.zoom(2));
    this.$('.pl-zoom-fit').addEventListener('click', () => this.setView(0, this.duration));
    this.$('.pl-speed').addEventListener('change', (e) => { a.playbackRate = parseFloat(e.target.value); });
    this.$('.pl-volume').addEventListener('input', (e) => { a.volume = parseFloat(e.target.value); });
    a.addEventListener('play', () => this._syncPlay());
    a.addEventListener('pause', () => this._syncPlay());
    a.addEventListener('ended', () => {
      this._syncPlay();
      if (this.hooks.onEnded?.()) return;            // the scanner plays its next call
      if (this.$('.pl-autonext').checked) this.hooks.onNext();
    });
    a.addEventListener('loadedmetadata', () => {
      if (!this.samples && isFinite(a.duration)) { this.duration = a.duration; this.setView(0, a.duration); }
      this._time();
    });
    a.addEventListener('error', () => this._status('This recording could not be played.'));

    const c = this.canvas;
    c.addEventListener('pointerdown', (e) => {
      c.setPointerCapture(e.pointerId);
      this.drag = { x: e.offsetX, view: this.view.slice(), moved: false };
    });
    c.addEventListener('pointermove', (e) => {
      if (!this.drag) return;
      const dx = e.offsetX - this.drag.x;
      if (Math.abs(dx) > 3) this.drag.moved = true;
      if (this.drag.moved) {
        const [s, en] = this.drag.view;
        const dt = -dx / c.clientWidth * (en - s);
        this.setView(s + dt, en + dt);
      }
    });
    c.addEventListener('pointerup', (e) => {
      if (this.drag && !this.drag.moved) this.seek(this._xToTime(e.offsetX));
      this.drag = null;
    });
    c.addEventListener('wheel', (e) => {
      if (!this.duration) return;
      e.preventDefault();
      if (e.shiftKey || Math.abs(e.deltaX) > Math.abs(e.deltaY)) {
        const d = (e.deltaX || e.deltaY) / c.clientWidth * (this.view[1] - this.view[0]);
        this.setView(this.view[0] + d, this.view[1] + d);
      } else {
        this.zoom(e.deltaY > 0 ? 1.25 : 0.8, this._xToTime(e.offsetX));
      }
    }, { passive: false });
    this.overview.addEventListener('click', (e) => {
      const t = e.offsetX / this.overview.clientWidth * this.duration;
      const half = (this.view[1] - this.view[0]) / 2;
      this.setView(t - half, t + half);
    });
  }

  // ── Loading ───────────────────────────────────────────────────────────
  async load(file, autoplay = true) {
    const token = ++this.loadToken;
    this.file = file;
    this.root.hidden = false;
    document.body.classList.add('player-open');
    this.samples = this.peaks = null;
    this.segments = [];
    this.duration = 0;
    this.$('.pl-title').textContent = file.frequency || file.filename;
    this.$('.pl-meta').textContent = describe(file);
    this.$('.pl-download').href = file.url;
    this.$('.pl-download').setAttribute('download', file.filename);
    this.audio.src = file.url;
    this.audio.playbackRate = parseFloat(this.$('.pl-speed').value);
    if (autoplay) this.audio.play().catch(() => {});
    this.hooks.onState?.();
    this._status('Loading waveform...');
    this.loadTranscript();
    try {
      const res = await fetch(file.url);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.arrayBuffer();
      const ctx = new OfflineAudioContext(1, 1, VIS_RATE);
      const buf = await ctx.decodeAudioData(data);
      if (token !== this.loadToken) return;
      this.samples = mixdown(buf);
      this.peaks = computePeaks(this.samples);
      this.duration = buf.duration;
      this.dbRange = estimateRange(this.samples);
      this._status('');
      this.setView(0, this.duration);
    } catch (e) {
      if (token === this.loadToken) this._status('Waveform unavailable: ' + e.message);
    }
  }

  async loadTranscript() {
    const file = this.file;
    const box = this.$('.pl-transcript');
    const btn = this.$('.pl-transcribe');
    if (!file) return;
    try {
      const r = await fetch('/api/transcribe/status?file=' + encodeURIComponent(file.url));
      const d = await r.json();
      if (file !== this.file) return;
      btn.disabled = d.status === 'pending';
      btn.textContent = d.status === 'pending' ? 'Transcribing...' : d.status === 'done' ? 'Transcribe again' : 'Transcribe';
      this.segments = d.status === 'done' ? (d.segments || []) : [];
      box.replaceChildren();
      box.classList.toggle('emergency', d.status === 'done' && !!d.emergency);
      if (d.status === 'done') {
        if (this.segments.length) {
          for (const s of this.segments) {
            const row = document.createElement('button');
            row.type = 'button';
            row.className = 'seg';
            row.dataset.start = s.start;
            row.innerHTML = `<span class="seg-t">${formatTime(s.start)}</span>`;
            row.append(document.createTextNode(s.text));
            row.addEventListener('click', () => { this.seek(s.start); this.audio.play().catch(() => {}); });
            box.append(row);
          }
        } else {
          const p = document.createElement('p');
          p.textContent = d.text || '(no speech recognised)';
          box.append(p);
        }
        if (d.alerts && d.alerts.length) {
          const p = document.createElement('p');
          p.className = 'seg-alert';
          p.textContent = 'Emergency keywords: ' + d.alerts.join(', ');
          box.append(p);
        }
      } else {
        const p = document.createElement('p');
        p.className = 'muted';
        p.textContent = d.status === 'pending' ? 'Transcription in progress...' : 'Not transcribed yet.';
        box.append(p);
      }
      this._drawBase();
    } catch (e) {
      box.textContent = 'Transcript unavailable.';
    }
  }

  close() {
    this.audio.pause();
    this.audio.removeAttribute('src');
    this.audio.load();
    this.file = null;
    this.root.hidden = true;
    document.body.classList.remove('player-open');
    this.hooks.onClose();
  }

  // ── Transport ─────────────────────────────────────────────────────────
  toggle() {
    if (!this.file) return;
    if (this.audio.paused) this.audio.play().catch(() => {});
    else this.audio.pause();
  }

  seek(t) {
    if (!this.duration) return;
    this.audio.currentTime = Math.max(0, Math.min(this.duration, t));
    this._frame();
  }

  skip(dt) { this.seek(this.audio.currentTime + dt); }

  zoom(factor, center) {
    if (!this.duration) return;
    const [s, e] = this.view;
    const c = center != null ? center : (this.audio.currentTime >= s && this.audio.currentTime <= e ? this.audio.currentTime : (s + e) / 2);
    const span = Math.min(this.duration, Math.max(MIN_VIEW, (e - s) * factor));
    const ratio = (c - s) / (e - s || 1);
    this.setView(c - span * ratio, c - span * ratio + span);
  }

  setView(s, e) {
    const span = Math.min(this.duration, Math.max(MIN_VIEW, e - s));
    s = Math.max(0, Math.min(s, this.duration - span));
    this.view = [s, s + span];
    this._drawBase();
  }

  // ── Drawing ───────────────────────────────────────────────────────────
  _layout() {
    const dpr = window.devicePixelRatio || 1;
    let changed = false;
    for (const c of [this.canvas, this.overview]) {
      const w = Math.max(1, Math.round(c.clientWidth * dpr));
      const h = Math.max(1, Math.round(c.clientHeight * dpr));
      if (c.width !== w || c.height !== h) { c.width = w; c.height = h; changed = true; }
    }
    if (changed) this._drawBase();
  }

  _xToTime(x) {
    const [s, e] = this.view;
    return s + x / this.canvas.clientWidth * (e - s);
  }

  _drawBase() {
    const W = this.canvas.width, H = this.canvas.height;
    if (!W || !H) return;
    this.base.width = W; this.base.height = H;
    const g = this.base.getContext('2d');
    const css = getComputedStyle(this.root);
    g.fillStyle = css.getPropertyValue('--pl-bg') || '#0b1020';
    g.fillRect(0, 0, W, H);
    const waveH = Math.round(H * 0.38);
    if (this.samples) {
      this._drawSegments(g, W, waveH);
      this._drawWave(g, W, waveH, css.getPropertyValue('--pl-wave') || '#7dd3fc');
      this._drawSpectrogram(g, W, waveH, H - waveH);
    }
    this._drawOverview(css);
    this._frame();
  }

  _drawSegments(g, W, h) {
    const [s, e] = this.view;
    g.fillStyle = 'rgba(129, 140, 248, 0.16)';
    for (const seg of this.segments) {
      const x0 = (seg.start - s) / (e - s) * W, x1 = (seg.end - s) / (e - s) * W;
      if (x1 < 0 || x0 > W) continue;
      g.fillRect(x0, 0, Math.max(1, x1 - x0), h);
    }
  }

  _drawWave(g, W, h, color) {
    const [s, e] = this.view;
    const mid = h / 2;
    g.fillStyle = color.trim();
    const n = this.samples.length;
    for (let x = 0; x < W; x++) {
      const a = Math.floor((s + (e - s) * x / W) * VIS_RATE);
      const b = Math.max(a + 1, Math.floor((s + (e - s) * (x + 1) / W) * VIS_RATE));
      let lo = 0, hi = 0;
      if (b - a > PEAK_BUCKET * 2) {
        for (let k = Math.floor(a / PEAK_BUCKET), kEnd = Math.ceil(b / PEAK_BUCKET); k < kEnd && k * 2 < this.peaks.length; k++) {
          if (this.peaks[k * 2] < lo) lo = this.peaks[k * 2];
          if (this.peaks[k * 2 + 1] > hi) hi = this.peaks[k * 2 + 1];
        }
      } else {
        for (let k = a; k < b && k < n; k++) {
          const v = this.samples[k];
          if (v < lo) lo = v;
          if (v > hi) hi = v;
        }
      }
      g.fillRect(x, mid - hi * mid * 0.95, 1, Math.max(1, (hi - lo) * mid * 0.95));
    }
  }

  _drawSpectrogram(g, W, top, h) {
    const [s, e] = this.view;
    const bins = FFT_SIZE / 2;
    const img = g.createImageData(W, h);
    const [floor, ceil] = this.dbRange;
    for (let x = 0; x < W; x++) {
      const center = Math.floor((s + (e - s) * (x + 0.5) / W) * VIS_RATE);
      const spec = powerSpectrum(this.samples, center - FFT_SIZE / 2, FFT_SIZE);
      for (let y = 0; y < h; y++) {
        const bin = Math.min(bins - 1, Math.floor((1 - y / h) * bins));
        const p = paletteIndex(spec[bin], floor, ceil) * 3;
        const o = (y * W + x) * 4;
        img.data[o] = PALETTE[p]; img.data[o + 1] = PALETTE[p + 1]; img.data[o + 2] = PALETTE[p + 2]; img.data[o + 3] = 255;
      }
    }
    g.putImageData(img, 0, top);
  }

  _drawOverview(css) {
    const c = this.overview, g = c.getContext('2d');
    const W = c.width, H = c.height;
    g.clearRect(0, 0, W, H);
    if (!this.peaks || !this.duration) return;
    g.fillStyle = (css.getPropertyValue('--pl-wave-dim') || '#334155').trim();
    const pairs = this.peaks.length / 2;
    for (let x = 0; x < W; x++) {
      let lo = 0, hi = 0;
      for (let k = Math.floor(x / W * pairs), kEnd = Math.floor((x + 1) / W * pairs); k < kEnd; k++) {
        if (this.peaks[k * 2] < lo) lo = this.peaks[k * 2];
        if (this.peaks[k * 2 + 1] > hi) hi = this.peaks[k * 2 + 1];
      }
      g.fillRect(x, H / 2 - hi * H / 2, 1, Math.max(1, (hi - lo) * H / 2));
    }
    const [s, e] = this.view;
    if (e - s < this.duration - 0.01) {
      g.strokeStyle = (css.getPropertyValue('--accent') || '#818cf8').trim();
      g.lineWidth = Math.max(1, window.devicePixelRatio || 1);
      g.strokeRect(s / this.duration * W, 1, Math.max(2, (e - s) / this.duration * W), H - 2);
    }
  }

  _frame() {
    const g = this.canvas.getContext('2d');
    const W = this.canvas.width, H = this.canvas.height;
    if (!W) return;
    g.drawImage(this.base, 0, 0);
    const [s, e] = this.view;
    const t = this.audio.currentTime || 0;
    if (t >= s && t <= e && this.duration) {
      const x = (t - s) / (e - s) * W;
      g.fillStyle = '#f8fafc';
      g.fillRect(x - 1, 0, Math.max(2, window.devicePixelRatio || 1), H);
    }
    this._time();
    this._highlightSegment(t);
  }

  _highlightSegment(t) {
    const rows = this.root.querySelectorAll('.seg');
    let active = null;
    rows.forEach((r) => { if (parseFloat(r.dataset.start) <= t + 0.05) active = r; });
    rows.forEach((r) => r.classList.toggle('active', r === active && !this.audio.paused));
  }

  _time() {
    const d = this.duration || this.audio.duration;
    this.$('.pl-time').textContent = `${formatTime(this.audio.currentTime)} / ${formatTime(d)}`;
  }

  _syncPlay() {
    const playing = !this.audio.paused;
    this.$('.pl-play').classList.toggle('playing', playing);
    this.$('.pl-play').setAttribute('aria-label', playing ? 'Pause' : 'Play');
    this.hooks.onState?.();
    cancelAnimationFrame(this.raf);
    const loop = () => {
      this._frame();
      const [s, e] = this.view;
      const t = this.audio.currentTime;
      if (this.duration && (t > e || t < s) && !this.drag) {
        const span = e - s;
        this.setView(t - span * 0.1, t + span * 0.9);
      }
      if (!this.audio.paused) this.raf = requestAnimationFrame(loop);
    };
    if (playing) this.raf = requestAnimationFrame(loop);
    else this._frame();
  }

  _status(msg) {
    const el = this.$('.pl-status');
    el.textContent = msg;
    el.hidden = !msg;
  }
}

function mixdown(buf) {
  if (buf.numberOfChannels === 1) return buf.getChannelData(0);
  const out = new Float32Array(buf.length);
  for (let c = 0; c < buf.numberOfChannels; c++) {
    const d = buf.getChannelData(c);
    for (let i = 0; i < d.length; i++) out[i] += d[i] / buf.numberOfChannels;
  }
  return out;
}

function computePeaks(samples) {
  const n = Math.ceil(samples.length / PEAK_BUCKET);
  const peaks = new Float32Array(n * 2);
  for (let k = 0; k < n; k++) {
    let lo = 0, hi = 0;
    for (let i = k * PEAK_BUCKET, end = Math.min(samples.length, i + PEAK_BUCKET); i < end; i++) {
      const v = samples[i];
      if (v < lo) lo = v;
      if (v > hi) hi = v;
    }
    peaks[k * 2] = lo; peaks[k * 2 + 1] = hi;
  }
  return peaks;
}

// Colour scale from the loudest spectra in a sample of the recording.
function estimateRange(samples) {
  let top = -200;
  const step = Math.max(FFT_SIZE, Math.floor(samples.length / 300));
  for (let i = 0; i + FFT_SIZE < samples.length; i += step) {
    const spec = powerSpectrum(samples, i, FFT_SIZE);
    for (const v of spec) if (v > top) top = v;
  }
  // Digital silence sits near -120 dB: keep a fixed range so it draws dark instead of saturated.
  if (top < -100) return [-90, -20];
  return [top - 65, top - 5];
}

export function describe(f) {
  const parts = [];
  if (f.modulation) parts.push(f.modulation.toUpperCase());
  if (f.call && f.call.talkgroup != null) {
    const c = f.call;
    parts.push(`TG ${c.talkgroup}${c.talkgroup_alias ? ' ' + c.talkgroup_alias : ''} from ${c.source_alias || c.source}`);
  }
  if (f.start) parts.push(new Date(f.start).toLocaleString());
  const d = recordingSeconds(f);
  if (d) parts.push(formatTime(d));
  if (f.size_kb) parts.push(f.size_kb >= 1024 ? (f.size_kb / 1024).toFixed(1) + ' MB' : Math.round(f.size_kb) + ' KB');
  return parts.join(' · ');
}

export function recordingSeconds(f) {
  if (!f.start || !f.end) return 0;
  return Math.max(0, (new Date(f.end) - new Date(f.start)) / 1000);
}
