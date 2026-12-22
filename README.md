# Digital Radio Monitor

Turns an RTL-SDR dongle into a headless, web-controlled digital voice recorder and monitor: `dsd-fme` decodes DMR,
P25, NXDN and other modes, recordings are rotated to WAV/MP3, indexed in MongoDB and transcribed to text.

Full documentation: [DOCUMENTATION.md](DOCUMENTATION.md).

![Monitor: four channels from one dongle, band spectrum and waterfall](docs/screenshots/monitor.png)

![Recordings: transcripts, emergency keyword match, waveform and spectrogram player](docs/screenshots/recordings.png)

The screenshots come from a demo instance with example frequencies and sample traffic.

## Quick start

```bash
cp settings.example.json settings.json   # local settings: frequencies, keywords (not tracked by git)
docker compose up -d --build             # web UI on http://<host>:8080
```

or, without Docker:

```bash
./run-local-server.sh             # web UI on http://127.0.0.1:8080
```

## Web UI

A single page with no build step and no external assets (works offline on the local network):

- **Monitor**: one card per channel with its capture state, stream health and last recording, plus a live activity
  feed of new recordings, transcripts and emergency alerts. Updates arrive over server-sent events (`/api/events`).
- **Recordings**: frequency chips, full-text search (`/` focuses it), talkgroup and radio ID filters, encrypted and
  radio-emergency filters (one file per call; clicking a call's talkgroup or radio ID tag filters on it), a filter for recordings
  whose transcript contains an emergency keyword (disabled where no speech-to-text is available) and paging. Clicking
  a recording plays it; the selected one is highlighted and its button pauses and resumes it.
- **Player**: docked at the bottom; waveform and spectrogram drawn from the recording, click to seek, scroll to zoom,
  drag to pan, overview strip, speed and volume, auto-advance, download and transcribe. Whisper transcripts carry
  segment times: the current line is highlighted and clicking a line seeks to it. Keys: Space play/pause,
  Left/Right 5 s, J/K next/previous, +/- zoom.
- **Live listening** while recording goes on: **Listen live** on a channel card plays its decoded voice as
  dsd-fme writes it. In multi-channel mode the **Band** card shows the spectrum and waterfall of the whole capture;
  click a channel to hear it, or any other frequency (or type one) to hear it as analog FM with an adjustable
  squelch and a signal meter. Each stream has volume, mute, a level meter and a scrolling spectrogram. The recorder
  is never paused or reconfigured for this.
- **Live transcript**: with *Live transcript* on (Settings, Speech Recognition), what the recording channels hear is
  cut into utterances and transcribed as it is said; lines with emergency keywords are marked at once. It uses the
  same engine as the recordings and goes before recordings waiting to be transcribed. Off by default because it
  keeps the CPU busy; not available on 32-bit ARM.
- **Talkgroups**: names, tags and categories for talkgroups and radio IDs, which talkgroups are recorded, CSV
  import (dsd-fme `group.csv`, trunk-recorder, RadioReference, unit tags) and export.
- **Scanner** (Monitor): plays new recordings one after another as they arrive, like a scanner: hold one
  talkgroup, avoid talkgroups, limit to one channel, skip and replay the last call. Settings are kept per browser.
- **Alerts**: emergency keywords plus alert rules by talkgroup, radio ID, talkgroup tag or category, the radio's
  emergency flag, encryption and words in the transcript, each with its own tone; alerts go to the Alerts panel,
  the webhook, and (switched on per browser) sounds and desktop notifications.
- **Trunked systems and scan lists**: further RTL-SDRs, each following a DMR Tier III / Capacity Plus / Connect
  Plus / XPT, P25, NXDN or EDACS system through dsd-fme's own trunking, or scanning a list of conventional channels;
  configured in Settings and shown on the Monitor page.
- **Uploads**: finished calls go to Rdio Scanner, OpenMHz and Broadcastify Calls (per-talkgroup allow and deny),
  to an MQTT broker together with alerts and status, and to a script of your own (`CALL_SCRIPT`).
- **Statistics**: totals, busiest talkgroups and radios, channel occupancy, recordings by hour and by day, over
  the last 24 hours to 90 days.
- **Logs** with a per-source filter, and **Settings** for every option in `settings.json`.
- Dark and light themes; installable as a PWA.

## Multi-channel capture

Several channels can be recorded at once from **one RTL-SDR**: `rtl_sdr` runs at 960 kS/s, centered between the
channels, a fan-out feeds one `csdr` chain per channel (shift, decimate, FM demod), and each chain serves 48 kHz audio
on local TCP port 7355+n to its own `dsd-fme -i tcp:...`. File naming, rotation, MP3, MongoDB and transcription are
the same as in single-channel mode.

- **Configure** in the web UI under Settings, Channels: frequency, decoder mode, optional fine tune (Hz) and an On
  switch per channel. The same list is the `channels` setting in `settings.json` / `POST /api/settings`. An empty list
  is classic single-frequency mode (`frequency`). Channels must span at most 700 kHz, and none may sit within 20 kHz
  of the capture centre (the centre is moved automatically).
- **Disabled channels** (`"enabled": false`) run nothing and do not widen the capture span. With every channel
  disabled the SDR is not started.
- **Failover**: an invalid list, or missing `csdr`/`rtl_sdr`, falls back to single-channel recording on the first
  channel.
- **Watchdog**: a channel that keeps dropping IQ (over 1000 chunks a minute for two minutes, after the first two
  minutes) restarts the capture; the log names the channel.
- **Per channel**: decoder mode, fine tune (Hz), **bandwidth** (8/12/16/24 kHz channel filter, default 12) and **squelch** (dB, empty = off). Squelch gates what is
  sent to the decoder (0.5 s pre-roll, 1.5 s hang), saves CPU on quiet channels, and changes apply without a restart. The
  live level, noise floor and gate state are shown on each channel card and under each channel row in Settings.
- **One file per call**: with *Recording* set to *One file per call* (Settings, Recording files), every call is a
  recording of its own with its talkgroup, radio ID, slot, encryption and emergency flags in `<file>.call.json`
  (see [Per-call recording](DOCUMENTATION.md#per-call-recording)). Short calls can be dropped, long ones split, and
  encrypted ones deleted.
- **Retention**: recordings older than N days, or the oldest beyond a size limit, are deleted (Settings,
  Recording files).
- **Small recordings**: `min_recording_kb` (Settings, Recording files) deletes encoded recordings smaller than N KB before
  they are indexed (0 = keep everything). Idle repeaters otherwise leave a 0.1-2 s file at every rotation.
- **Mobile / PWA**: `manifest.webmanifest` and `sw.js` make the UI installable on HTTPS or localhost; the service
  worker caches only the app shell, never `/api/*` or audio. Icons: `python3 tools/make_icons.py`.

## Host names (ALLOWED_HOSTS)

The server answers only requests addressed to an IP address, `localhost` or a name listed in `ALLOWED_HOSTS`
(comma-separated, e.g. `ALLOWED_HOSTS=pi.lan,radio.example` in a `.env` file next to the compose file); other names get
HTTP 421. This stops DNS rebinding: a web page pointing its own name at this server's address could otherwise read and
change everything here through a visitor's browser. POST requests must also be JSON, and requests from another site's
page (foreign `Origin`) are refused.

## Password and API tokens

Without `ACCESS_PASSWORD` there is no login: anyone who can reach the server can use it. Set it (in the `.env` file
next to the compose file) to make the web UI ask for that password; a session cookie then keeps the browser signed in
for 30 days. Five wrong passwords from one address lock that address out for five minutes. `API_TOKENS` is a
comma-separated list of tokens for scripts and Prometheus (`Authorization: Bearer <token>`); set alone, it
leaves no way to sign in from a browser. With either set, `/api/*`,
`/metrics` and the audio files need a session or a token; the page itself, its scripts and `/health` stay open.
Prometheus can scrape `/metrics` (channel health, calls, alerts, uploads; see
[Prometheus metrics](DOCUMENTATION.md#prometheus-metrics)).
Serve it over HTTPS (a reverse proxy) when it is reachable from outside your network, since the password and cookie
otherwise travel in clear text.

## Pipe buffers (fs.pipe-user-pages-soft)

Every channel needs 1 MB input pipes, and csdr enlarges its own pipes as well: four channels hold about 40 MB of
pipe buffers. Linux limits the pipe buffers of one uid to `fs.pipe-user-pages-soft` (16384 pages, 64 MB), shared by
every root process on the host, other containers included. Past it, pipes cannot be enlarged and a channel with a
4 KB input pipe loses most of its IQ (the log then says `pipe buffer is 4 KB`; `pipe_kb` in `/api/status`). The
server retries while the channel drops data; on the host, raise the limit once:

```bash
echo "fs.pipe-user-pages-soft = 131072" | sudo tee /etc/sysctl.d/90-digital-radio-monitor-pipes.conf
sudo sysctl -p /etc/sysctl.d/90-digital-radio-monitor-pipes.conf
```

## DMR+ (repeater + direct mode) and the pinned dsd-fme

The image builds dsd-fme pinned in `Dockerfile` (`DSDFME_REPO` / `DSDFME_REV`, with `MBELIB_REV`): the upstream
`audio_work` branch plus three fixes sent upstream (link control with a bad CRC no longer sets the talkgroup or radio
ID, the event log gives each call's frequency when scanning or trunking, no ppm warning at 0), with
`patches/dsd-fme-dm-timeslot.patch` applied. The decoder mode `dmrplus`
("DMR+") runs this build with `-fs`: repeater (BS) and simplex / direct-mode (MS/DM) DMR, with direct-mode calls marked
`| DM TS1/TS2` in the channel log. Recordings use the `dmrplus` token (`voice-446.3000M-dmrplus-48K-...`). Use it for
single-frequency (non-repeater) radios.

## Capture centre and mirror images

An RTL-SDR rejects the mirror image of a signal (`2 x centre - f`) by only ~25-40 dB. If the centre sits exactly halfway
between two channels, each channel receives the other's image, and strong traffic on one is also recorded on the other.
The planner therefore picks the centre nearest the channels' midpoint that keeps every channel at least 20 kHz from DC and
every channel's image at least 25 kHz away from every other channel (`pick_center` in `server/channelizer.py`). If no
such centre fits, only the DC rule is applied.

## Speech-to-text

Transcription is per language. Armenian (`hy`) uses the OhanASR model when it is installed and Whisper otherwise;
other languages use Whisper. To install OhanASR:

1. Accept the model's conditions at <https://huggingface.co/Metric-AI/OhanASR-v0.1> and create a read token.
2. `python3 -m pip install huggingface_hub`
3. `HF_TOKEN=<token> scripts/fetch-stt-model.sh hy` (downloads about 9 GB into `models/`)
4. Rebuild the image: `docker compose up -d --build`

On 64-bit ARM (aarch64, a Raspberry Pi 4 or 5 with a 64-bit OS) the image installs Whisper; OhanASR is left out
there, since its float32 weights need about 9 GB of memory, so Armenian is transcribed with Whisper. On 32-bit ARM
speech-to-text is disabled: faster-whisper needs CTranslate2 and onnxruntime, which publish no 32-bit ARM (armv7l /
armhf) builds.

The language and engine can be changed in the web UI under Settings, Speech Recognition. OhanASR is licensed
CC BY-NC 4.0. See [Speech-to-Text](DOCUMENTATION.md#speech-to-text) for details.

## Tests

```bash
python3 -m pip install soundfile
python3 -m unittest discover -s tests
(cd server && python3 -m unittest test_channelizer test_logbuffer test_events test_live test_live_stt test_calls test_talkgroups test_alerts test_uploads test_trunking test_retention test_stats test_access test_metrics test_rtl)
```

`tests/replay_test.py` runs the whole multi-channel pipeline on a captured IQ file inside the image (see its header).

## License

Copyright (C) 2026 Arthur Tumanyan

This program is free software: it can be redistributed and/or modified under the terms of the GNU General Public
License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later
version. It is distributed WITHOUT ANY WARRANTY; see [LICENSE](LICENSE) for details.

`patches/dsd-fme-dm-timeslot.patch` modifies files of [dsd-fme](https://github.com/lwvmobile/dsd-fme) that are under the
ISC license and keeps that license. dsd-fme, mbelib, csdr and the speech-to-text models are not part of this repository;
they are downloaded at build or run time under their own licenses (the OhanASR model is CC BY-NC 4.0).

