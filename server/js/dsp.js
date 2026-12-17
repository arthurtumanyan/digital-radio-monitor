// Small DSP helpers shared by the recording player and the live views.

// In-place radix-2 FFT. re/im are Float32Arrays of the same power-of-two length.
function fft(re, im) {
  const n = re.length;
  for (let i = 1, j = 0; i < n; i++) {
    let bit = n >> 1;
    for (; j & bit; bit >>= 1) j ^= bit;
    j ^= bit;
    if (i < j) {
      let t = re[i]; re[i] = re[j]; re[j] = t;
      t = im[i]; im[i] = im[j]; im[j] = t;
    }
  }
  for (let len = 2; len <= n; len <<= 1) {
    const ang = -2 * Math.PI / len;
    const wr = Math.cos(ang), wi = Math.sin(ang);
    for (let i = 0; i < n; i += len) {
      let cr = 1, ci = 0;
      for (let k = 0; k < len / 2; k++) {
        const a = i + k, b = a + len / 2;
        const xr = re[b] * cr - im[b] * ci;
        const xi = re[b] * ci + im[b] * cr;
        re[b] = re[a] - xr; im[b] = im[a] - xi;
        re[a] += xr; im[a] += xi;
        const t = cr * wr - ci * wi;
        ci = cr * wi + ci * wr;
        cr = t;
      }
    }
  }
}

const windows = new Map();
function hann(n) {
  if (!windows.has(n)) {
    const w = new Float32Array(n);
    for (let i = 0; i < n; i++) w[i] = 0.5 - 0.5 * Math.cos(2 * Math.PI * i / (n - 1));
    windows.set(n, w);
  }
  return windows.get(n);
}

// Power spectrum in dB of samples[offset .. offset+n), zero padded past the end.
// Returns Float32Array(n/2).
export function powerSpectrum(samples, offset, n) {
  const re = new Float32Array(n), im = new Float32Array(n), w = hann(n);
  for (let i = 0; i < n; i++) {
    const k = offset + i;
    re[i] = k >= 0 && k < samples.length ? samples[k] * w[i] : 0;
  }
  fft(re, im);
  const out = new Float32Array(n / 2);
  for (let i = 0; i < n / 2; i++) {
    out[i] = 10 * Math.log10(re[i] * re[i] + im[i] * im[i] + 1e-12);
  }
  return out;
}

// Perceptual dark-to-bright palette (256 RGB entries) used by every spectrogram and waterfall.
export const PALETTE = (() => {
  const stops = [
    [0, 8, 10, 22], [0.25, 40, 24, 98], [0.5, 150, 40, 120],
    [0.75, 245, 120, 40], [1, 252, 245, 160],
  ];
  const p = new Uint8ClampedArray(256 * 3);
  for (let i = 0; i < 256; i++) {
    const x = i / 255;
    let s = 0;
    while (s < stops.length - 2 && x > stops[s + 1][0]) s++;
    const [x0, r0, g0, b0] = stops[s], [x1, r1, g1, b1] = stops[s + 1];
    const t = (x - x0) / (x1 - x0);
    p[i * 3] = r0 + (r1 - r0) * t;
    p[i * 3 + 1] = g0 + (g1 - g0) * t;
    p[i * 3 + 2] = b0 + (b1 - b0) * t;
  }
  return p;
})();

// Map a dB value into a palette index for the given floor/ceiling.
export function paletteIndex(db, floor, ceil) {
  const v = (db - floor) / (ceil - floor);
  return v <= 0 ? 0 : v >= 1 ? 255 : (v * 255) | 0;
}

export function formatTime(sec) {
  if (!isFinite(sec) || sec < 0) sec = 0;
  const h = Math.floor(sec / 3600), m = Math.floor(sec / 60) % 60, s = Math.floor(sec % 60);
  const mm = String(m).padStart(h ? 2 : 1, '0'), ss = String(s).padStart(2, '0');
  return h ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
}
