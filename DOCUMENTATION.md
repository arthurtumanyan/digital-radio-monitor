# Digital Radio Monitor
Documentation for the Web Server, SDR orchestration, and automated pipeline.

## Overview
Digital Radio Monitor is an integrated hardware/software solution that transforms a standard RTL-SDR USB dongle into a headless, web-controlled digital radio scanner and transcription service. It intercepts radio traffic using `dsd-fme`, losslessly records transmissions, creates visual web dashboards, and allows on-the-fly hardware reconfiguration—all from a browser.

## Verified DMR Receiver Setup
The currently verified decoder path is `dsd-fme` with direct RTL-SDR input. The old classic `rtl_fm | dsd` pipeline was re-tested and removed from the runtime because it did not decode this DMR signal reliably.

Tested working command shape:

```bash
dsd-fme -fs -i rtl:0:445.7500M:0:0:12:0 -w /mnt/voices/voice-445.7500M-dmr-48K-<timestamp>.wav.tmp -N -o null
```

Example settings:

```json
{
  "frequency": "446.2250M",
  "gain": 0,
  "ppm": 0,
  "bandwidth": 12,
  "squelch": 0,
  "device_index": 0,
  "decoder_mode": "dmr"
}
```

Important tuning notes:
- Use gain `0` for RTL automatic gain with `dsd-fme`.
- Gain values are stored as real dB floats (e.g. `29.7`, not `297`).

Classic `dsd` removal:
- Classic `dsd` requires `-fr` for DMR; it does not auto-detect DMR reliably. Every classic test produced only a 44-byte WAV header for this signal.
- Classic `dsd` was removed from the Docker build and UI/runtime configuration.

## Components & Architecture
The system is built on a containerized, decoupled architecture:
1. **Docker entrypoint**: Starts PulseAudio for headless `dsd-fme` compatibility, then launches the Python web server.
2. **`dsd-fme` (The Decoder)**: A C++ binary that interfaces directly with the RTL-SDR hardware, demodulates incoming RF energy, decodes digital voice protocols such as DMR, P25, and NXDN, and outputs `.wav` audio chunks.
3. **`server/runner.py` (The Orchestrator)**: Runs `dsd-fme`, watches `settings.json`, restarts the decoder when radio settings change, rotates completed WAV files, and starts background MP3 conversion.
4. **`server.py` (The API & Web Host)**: A native Python 3 HTTP server handling frontend static file delivery, directory browsing APIs (`/api/fs`), environment variable scraping (`/api/env`), settings APIs, and asynchronous speech-to-text transcriptions (`/api/transcribe`) through the engines in `server/stt.py`.
5. **Frontend UI (`html/index.html`, `js/app.js`, `js/player.js`, `js/live.js`, `js/dsp.js`)**: Plain ES modules with no build step and no external assets. Views: Monitor (channel cards and live activity), Recordings (filters, search, paging), Logs and Settings, plus a docked player that draws the waveform and spectrogram of a recording on a canvas and follows the transcript while playing.

### Live events
`GET /api/events` is a server-sent event stream (one long-lived request per open tab; the server is threaded so
streams never block other requests). Events, each with a JSON body:

| Event | When | Body |
|-------|------|------|
| `status` | on connect and every 2 s | same as `GET /api/status` |
| `recording` | a finished recording is in the archive | same fields as an item of `/api/audio_files` |
| `transcribing` | a transcription starts | `{url}` |
| `transcript` | a transcription ends | `{url, text, alerts, emergency}` or `{url, error}` |
| `alert` | emergency keywords were found, or an alert rule matched | `{file, text, keywords, timestamp, rule, tone, call}` (`rule` is `null` for emergency keywords) |
| `taps` | every 0.5 s while a listening tap is open | same list as `taps` in `/api/status` |
| `live_transcript` | an utterance heard on a recording channel was transcribed | `{channel, time, duration, text, keywords, emergency}` (`time` is UTC) |

A slow client loses events rather than slowing the server; the browser reconnects by itself and reloads lists
from the REST API.

`GET /api/audio_files` also accepts `emergency=1` (only recordings whose transcript matched a keyword). Each item
carries `call`, the content of its `.call.json` in call mode (`null` for slices), and the list can be filtered on
it: `talkgroup=<id>`, `source=<id>`, `encrypted=1` and `call_emergency=1` (the radio's emergency flag, not a
keyword). Filters combine with each other, with `frequency` and with `search`.
`GET /api/transcribe/status` returns `segments` (`[{start, end, text}]`, seconds) when the engine reports timing
(Whisper does; OhanASR returns plain text).

## Configuration & `settings.json`
The application is entirely dynamic and avoids hardcoded values.
Initial boot states are derived from Environment Variables, which are then saved to `settings.json` in the configured `ROOT_DIR` (e.g. `/mnt` in Docker, or `.` natively).

### Core Settings
- **`frequency`**: The active listening frequency (e.g., `439.925M`, `144.150k`).
- **`gain`**: RTL-SDR hardware amplification (e.g., `42.1`, `12.5`). Valid RTL-SDR steps are mathematically enforced by the UI.
- **`ppm`**: Crystal error correction for the USB dongle.
- **`bandwidth`**: Tuner bandwidth in kHz (default `12`).
- **`decoder_mode`**: Digital voice decoder mode passed to `dsd-fme` (default `auto`). Supported UI choices include `auto`, `legacy_auto`, `dmr`, `dmr_inverted`, `dmrplus`, `nxdn48`, `nxdn96`, `p25p1`, `p25p2`, `ysf`, `dpmr`, `dpmr_inverted`, and `provoice`.
- **`archive_dir`**: The physical storage location for recordings.
- **`file_size_limit_mb`**: Maximum WAV chunk size before the decoder is restarted and the file is rotated (default `5.0` MB).
- **`file_max_age_minutes`**: Maximum age of a WAV chunk before it is rotated even if it is smaller than the size limit (default `15`, `0` disables).
- **`retention_days`**, **`retention_max_gb`**: Every 10 minutes recordings older than `retention_days` are deleted,
  then the oldest ones until the archive (with transcripts and call metadata) is under `retention_max_gb`. `0`
  switches a limit off (default: keep everything). Deletions are logged and removed from MongoDB.
- **`recording_mode`**: `slices` (default) cuts each channel into files by size and age; `calls` writes one file
  per call with its talkgroup, radio ID and flags. See [Per-call recording](#per-call-recording).
- **`min_call_seconds`**: Call mode only. Calls shorter than this are deleted (default `1`).
- **`max_call_seconds`**: Call mode only. Longer calls are split into parts of this length (default `0`, never).
- **`keep_encrypted_calls`**: Call mode only. `false` deletes calls the decoder marks encrypted and only logs them
  (default `true`).
- **`record_unknown_talkgroups`**: Call mode only. `false` records only talkgroups in the talkgroup list
  (default `true`). See [Talkgroups and radio IDs](#talkgroups-and-radio-ids).
- **`alert_rules`**: List of alert rules, see [Alert rules](#alert-rules).
- **`trunked_systems`**, **`conventional_enabled`**: Trunked systems and scan lists on their own RTL-SDRs, and whether
  the conventional channels run; see [Trunked systems and scan lists](#trunked-systems-and-scan-lists).
- **`uploads`**, **`mqtt`**: Where finished calls go, see [Uploads, MQTT and the call script](#uploads-mqtt-and-the-call-script).
- **`stt_language`**: Language code of the recorded speech (default `hy`, Armenian).
- **`stt_engine`**: `auto` (default), `ohanasr` or `whisper`. See *Speech-to-Text* below.
- **`stt_mode`**: Whisper model tier — `budget` (small/CPU) or `performance` (large-v3/CUDA). Only used by the Whisper engine.
- **`auto_transcribe`**: Boolean. When `true`, new recordings are transcribed automatically in the background.
- **`live_transcribe`**: Boolean, default `false`. Transcribes what the recording channels hear while they record (see [Live transcript](#live-transcript)). Always `false` on 32-bit ARM.
- **`emergency_keywords`**: List of strings. Transcriptions containing any keyword are flagged as emergencies.
- **`alert_webhook_url`**: Optional HTTP(S) endpoint. When a recording's transcript contains an emergency keyword, a
  JSON object is POSTed to it in the background: `{"event": "recording", "file", "text", "keywords", "timestamp"}`.
  Delivery and failures are logged. **Send test** in Settings (`POST /api/alerts/test`, optional `{"url": ...}` to try
  an unsaved URL) posts `{"event": "test", ...}` and returns `{ok, status, error}`. Alerts come from transcripts, so
  without speech-to-text (32-bit ARM) no alert is ever sent.

### The Live Restart Engine
To provide a smooth user experience, changing SDR settings via the UI *does not* require restarting the Docker container or the Web Server.
- When you click "Save" in the UI, `server.py` writes the new parameters to `settings.json`.
- `server/runner.py` runs a background tracking loop that monitors the `mtime` (last modified time) of `settings.json`.
- If a modification is detected, `runner.py` parses the JSON. If radio parameters or `decoder_mode` changed, it cleanly kills the active `dsd-fme` binary and restarts it with the new arguments.
- New recordings include the selected decoder token in the filename, for example `voice-436.3250M-dmr_inv-48K-...mp3`.

### Per-call recording
With `recording_mode` set to `calls`, each channel's dsd-fme runs with `-P` (a WAV per call and slot, 8 kHz) and
`-J` (an event log line per finished call) into `runtime/calls/<channel>/` under `ROOT_DIR`, and keeps running;
there is no size or age rotation. When dsd-fme closes a call it names the file after the call's system, talkgroup
and source; the runner then reads the matching event log line (encryption, algorithm and key ID, emergency, group or
private, slot, colour code / NAC / RAN, talker alias, GPS) and archives the call as
`voice-<freq>-<mode>-8K-<start>-<end>-<talkgroup>_<source>.mp3` with its metadata next to it in
`<file>.call.json`:

```json
{"frequency": "446.2250M", "decoder_mode": "dmr", "protocol": "DMR", "system_id": "DMR_CC_1",
 "talkgroup": 9, "source": 2501234, "call_type": "group", "slot": 2, "encrypted": false, "algorithm": null,
 "key_id": null, "emergency": false, "color_code": 1, "nac": null, "ran": null, "talkgroup_name": null,
 "talker_alias": null, "gps": null, "start": 1797851175, "end": 1797851177, "duration": 1.5,
 "event_matched": true}
```

- A call ends when the radio stops transmitting: dsd-fme loses sync and closes the file. With a channel squelch,
  the gate's 1.5 s hang time gives the decoder the noise it needs to notice.
- `start`/`end` are Unix times; `end` is when dsd-fme last saw the call, `start` is `end` minus the audio length.
  Parts of a split call carry `part` and `parts`.
- `event_matched` is `false` when no event line matched the file (for example a call still open when the decoder
  was stopped); talkgroup and source are then what the file name holds, `0` when dsd-fme had none.
- The `slot` is only known when dsd-fme wrote it: calls that end by loss of signal have none.
- Live listening and the live transcript follow the call file being written. On a TDMA channel the two slots have
  their own files; the one written last is heard.
- Changing `recording_mode` restarts the decoders.

### Talkgroups and radio IDs
`talkgroups.json` in `ROOT_DIR` holds two lists: talkgroups (`id`, `name`, `description`, `tag`, `category`,
`mode`, `priority`, `record`) and radio IDs (`id`, `name`, `tag`). They name calls in the web UI and API (each
recording's `call` gains `talkgroup_alias`, `talkgroup_tag`, `talkgroup_category`, `source_alias`, `source_tag`
from the current lists, so renaming a talkgroup also renames its old calls) and decide what is recorded: a call to a
talkgroup with `record: false` is deleted as soon as it ends, and with `record_unknown_talkgroups` off so is a call
to any talkgroup not in the list. Edit them on the Talkgroups page or through the API:

| Request | Answer |
|---------|--------|
| `GET /api/talkgroups?kind=talkgroups\|radio_ids&q=&offset=&limit=` | `{kind, total, items, record_unknown}`; `q` matches ID, name, tag, category; `limit` at most 500 |
| `POST /api/talkgroups` `{"kind", "upsert": [items], "delete": [ids]}` | adds rows, updates the given fields of existing rows, deletes IDs |
| `POST /api/talkgroups/import` `{"kind", "csv": "<file text>", "replace": false}` | `{imported, total}`; merges by ID, or replaces the list |
| `GET /api/talkgroups/export?kind=` | CSV: trunk-recorder's talkgroup format, or `id,name` unit tags for radio IDs |

Import reads dsd-fme `group.csv` (`DEC,Mode,Name,Tag`; mode `B` = not recorded), trunk-recorder and RadioReference
talkgroup CSVs (by their header names; priority `-1` = not recorded) and header-less `id,name[,tag]` files such as
trunk-recorder unit tags. Numeric IDs are stored as numbers, matching the call metadata.

### Alert rules
Besides the emergency keywords, `alert_rules` raises alerts for chosen calls. A rule is
`{"name", "talkgroups": [ids], "sources": [ids], "tags": [talkgroup tags or categories], "emergency": bool,
"encrypted": bool, "keywords": [words], "tone": "beep|double|triple|siren|none", "webhook": bool, "enabled": bool}`;
it fires when a call meets every condition it sets (any listed talkgroup, any listed radio ID, any listed tag; the
radio's emergency flag; encryption; any listed word in the transcript). A rule without words fires as soon as the
call is archived; a rule with words fires when the call is transcribed, so it needs speech-to-text. Talkgroup, radio,
tag and flag conditions need call metadata (`recording_mode` `calls`); a words-only rule works on every recording. A
rule with no condition is refused (HTTP 400). Each alert goes to the alert list and the `alert` event with `rule`,
`tone` and the recording's `call`, and, unless `webhook` is `false`, to the webhook as
`{"event": "rule", "rule", "file", "text", "keywords", "timestamp", "tone", "call"}` (`text` is the transcript for
rules with words, a one-line call summary otherwise). In the browser, alert sounds and desktop notifications are
switched on per browser in the Alerts panel; the rule's tone is played.

### Trunked systems and scan lists
Each entry of `trunked_systems` runs its own dsd-fme on its own RTL-SDR, reading the dongle directly so that dsd-fme
can retune it:

```json
{"name": "Yerevan T3", "enabled": true, "mode": "trunk", "protocol": "dmr", "device": "1",
 "frequency": "456.31875M", "gain": 0, "ppm": 0, "bandwidth": 12, "squelch": 0, "hangtime": 1,
 "private_calls": true, "data_calls": false,
 "channel_map": [{"channel": 999, "frequency": "456.31875M"}, {"channel": 36, "frequency": "455.75625M"}]}
```

- `mode` `trunk` (`-T`): dsd-fme decodes the control channel at `frequency` and follows each voice grant. `scan`
  (`-Y`): it steps through the channel map's frequencies and stops on a frame sync, for conventional channels that
  do not fit in one capture.
- `protocol`: `dmr` (Tier III, Capacity Plus, Connect Plus, Hytera XPT; `-fs`), `p25` (Phase 1 and 2, `-ft`, no map
  needed), `nxdn48` (`-fi`), `nxdn96` (`-fn`), `edacs` (`-fh`), `edacs_ea` (`-fH`). NXDN and EDACS need a channel map;
  for DMR it is recommended (Tier III: logical channel numbers from the log, control channel first as `999`;
  Capacity Plus and XPT: LSN).
- `device`: RTL-SDR index or its serial (text serials such as a KerberosSDR's `KRB3LPDA` are looked up among the
  connected dongles; `device_index` takes a serial the same way). Use the same form everywhere for one dongle, since
  the checks compare them as written. No two enabled systems may share one, nor share the conventional
  channels' `device_index` while `conventional_enabled` is on (HTTP 400). Set `conventional_enabled` to `false` to give
  every dongle to systems.
- The talkgroup list is passed as `-G` (`B` for talkgroups not recorded, which dsd-fme also does not follow); with
  `record_unknown_talkgroups` off, `-W` makes it an allow list. Changing a system or the talkgroup list restarts the
  systems.
- Calls are always one file per call (the `recording_mode` setting is for the conventional channels); their
  metadata carries `system`. `frequency` (and the file name) is the channel the call was on, which the pinned dsd-fme
  build writes to the event log (`Freq: ... MHz;`); with another dsd-fme build, the system's `frequency`.
  `/api/status` lists running systems in `trunked`; live listening uses the label `trunk:<name>`.
- Every switch was checked against the pinned dsd-fme build, but following a real system has to be tried on air.

### Statistics
`GET /api/stats?days=1..90` (default 7, cached for 60 s) summarises the recordings whose files are from the period:
`totals` (`recordings`, `calls` with a talkgroup, `seconds` of audio, `encrypted`, `radio_emergencies`,
`keyword_alerts`), the 20 busiest `talkgroups` and `sources` (calls, seconds, current names), `channels` (recordings,
seconds and `occupancy`, the share of the period with recorded audio, per frequency or trunked system), `by_hour`
(24 counts by hour of the start) and `by_day`, in the time zone `tz` gives (minutes east of UTC; the Statistics page sends the browser's, otherwise the server's `TZ`). The Statistics page shows them; clicking a talkgroup lists its
calls.

### Prometheus metrics
`GET /metrics` returns Prometheus text. Gauges: `drm_start_time_seconds`, `drm_capture_mode{mode}`, per channel
(`frequency`, `decoder_mode` labels) `drm_channel_up`, `drm_channel_level_db`, `drm_channel_noise_db`,
`drm_channel_squelch_open`, `drm_channel_realtime_ratio`, `drm_channel_dropped_chunks_total`, per trunked system
`drm_trunk_up{system,protocol}`, and `drm_upload_queue`. Counters since the server started: `drm_recordings_total`,
`drm_calls_total{system}` and `drm_call_seconds_total{system}` (`conventional` for channels), `drm_alerts_total{rule}`
(`keyword` for emergency words in transcripts) and `drm_uploads_total{target,result}`. With login on, scrape it with
one of the `API_TOKENS` (`authorization: {credentials: <token>}` in the Prometheus job).

### Uploads, MQTT and the call script
Each finished call (call mode; time slices are never sent) goes to every enabled entry of `uploads` whose
talkgroup filter it passes: `{"type": "rdioscanner|openmhz|broadcastify", "enabled", "url", "system", "api_key",
"allow": [patterns], "deny": [patterns]}`. Patterns are talkgroups or shell-style globs (`9*`); an empty `allow`
means every talkgroup. One background worker sends them with up to 3 tries (10 s, then 20 s apart); results are at
`GET /api/uploads` (`{recent, queued}`) and in the log.

| Service | Request | Fields |
|---------|---------|--------|
| Rdio Scanner | `POST <url>/api/call-upload` | `key, system, talkgroup, dateTime (RFC 3339), frequency (Hz), source, sources, talkgroupLabel, talkgroupTag, talkgroupGroup, audio, audioName, audioType` (the archived MP3) |
| OpenMHz | `POST <url>/<system>/upload` (default url `https://api.openmhz.com`) | `api_key, talkgroup_num, freq, start_time, stop_time, call_length, emergency, error_count, spike_count, source_list, patch_list, call` (M4A) |
| Broadcastify Calls | `POST <url>` (default `https://api.broadcastify.com/call-upload`), then `PUT` the audio to the URL it answers | `apiKey, systemId, tg, src, srcId_alias, freq (MHz), ts, callDuration, enc=m4a` |

`mqtt` (`{"enabled", "host", "port", "topic", "username", "password"}`) publishes JSON with QoS 0: `<topic>/call` for
every call (its metadata, `file` and `frequency`), `<topic>/alert` for every alert and `<topic>/status` (retained)
every 30 s. API keys and the MQTT password are stored in `settings.json` but `GET /api/settings` shows them as
`********`; sending that value back keeps the stored one.

`CALL_SCRIPT` (environment variable only, never settable from the web UI) names a program run after each finished
call with two arguments: the recording and its `.call.json`. A non-zero exit is logged.

### Settings API Security
Only explicitly allowed settings keys are accepted by `POST /api/settings`. Unknown keys are rejected with a server-side warning and not persisted. The allowlist is defined in `_ALLOWED_SETTINGS_KEYS` in `server.py`.

### Decoder Mode Mapping
The web UI maps `decoder_mode` to `dsd-fme` switches as follows:
- `auto`: no explicit `-f*` switch; lets `dsd-fme` auto-detect DMR BS/MS and P25.
- `legacy_auto`: `-fa`.
- `dmr`: `-fs`.
- `dmrplus`: `-fs` with the pinned, patched dsd-fme build (repeater and direct mode; recordings use the `dmrplus` token).
- `dmr_inverted`: `-fs -xr`.
- `nxdn48`: `-fi`.
- `nxdn96`: `-fn`.
- `p25p1`: `-f1`.
- `p25p2`: `-f2`.
- `ysf`: `-fy`.
- `dpmr`: `-fm`.
- `dpmr_inverted`: `-fm -xd`.
- `provoice`: `-fp`.

## Speech-to-Text
Transcription runs through one engine at a time, chosen per language. `server/stt.py` holds the engines and the
`LANGUAGE_ENGINES` table that lists, for each language code, the engines to try in order when `stt_engine` is `auto`:

| Language | Engines tried (`auto`) |
|----------|------------------------|
| `hy` Armenian | `ohanasr`, then `whisper` |
| any other | `whisper` |

To add a language, add a `LANGUAGE_ENGINES` entry; a language with a dedicated model also needs an engine class
and a case in `scripts/fetch-stt-model.sh`. Setting `stt_engine` to a specific engine tries only that engine.
If no engine loads, transcription requests return HTTP 501 and the reason is logged.

### OhanASR (Armenian)
[Metric-AI/OhanASR-v0.1](https://huggingface.co/Metric-AI/OhanASR-v0.1) is an Armenian offline recognizer.
- **Access**: the model is gated. Accept its conditions on Hugging Face with your account, create a read token,
  then run `HF_TOKEN=<token> scripts/fetch-stt-model.sh hy`. The weights (about 9 GB) go to `models/ohanasr-v0.1/`,
  and the model's Python requirements are copied to `requirements-ohanasr.txt`. Both are git-ignored.
- **Python**: its loader (`omnilingual-asr` 0.2.0) needs Python 3.10 or 3.11. The Docker image (Ubuntu 22.04)
  ships Python 3.10.
- **Docker**: rebuild the image after the download so it installs `requirements-ohanasr.txt`. Compose mounts
  `./models` read-only at `/models` and sets `OHANASR_DIR=/models/ohanasr-v0.1`.
- **Local run**: `run-local-server.sh` installs the requirements file and sets `OHANASR_DIR` when the folder exists.
- **Hardware**: float32 weights, about 9 GB; expect slow CPU decoding. On CUDA the loader uses bfloat16.
- **Audio**: every recording (WAV or MP3) is converted with `ffmpeg` to 16 kHz mono WAV before decoding.
  Recordings up to 35 s decode in one pass; longer ones are split at quiet points by the model's own loader.
- **License**: CC BY-NC 4.0 (non-commercial use, with attribution).

### Whisper
`faster-whisper`, multilingual, used for every language without a dedicated model and as the fallback for Armenian.
- **`budget` mode**: Uses the `small` int8 CPU model.
- **`performance` mode**: Uses the `large-v3` float16 CUDA model on high-end hardware, falling back to CPU int8
  and then to `small` if loading fails.
- Each recording is decoded in one pass at temperature 0, without feeding the previous segment's text back in, so a
  noisy call does not trigger Whisper's re-decoding at higher temperatures.

On 64-bit ARM (Raspberry Pi with a 64-bit OS) Whisper is installed and OhanASR is not, so every language, Armenian
included, uses Whisper. Speech-to-text is disabled on 32-bit ARM; the system then runs in audio-archive-only mode.

The engine is loaded under a double-checked lock (`_stt_lock`) so only one thread loads model weights. Changing
`stt_language`, `stt_engine` or `stt_mode` drops the loaded engine; the next transcription loads the new one.
The auto-transcription worker dispatches each file as an independent background thread; manual
`/api/transcribe` requests compete fairly on the same `_transcribe_lock` queue. Each transcript
(`<recording>.transcript.json`) records the `engine` that produced it.

### Live listening
Live audio never touches the recorder: decoded voice is read back from the file dsd-fme is writing, and analog FM
taps and the band spectrum are extra `csdr` chains fed from the same `rtl_sdr` fan-out as the channels.

| Request | Answer |
|---------|--------|
| `GET /api/live/voice?channel=<freq>` | raw 16-bit mono PCM at 8 kHz (`X-Sample-Rate`), the decoded voice of a recording channel; both TDMA slots are mixed. It follows file rotation and ends when the channel stops recording. 404 when the channel is not recording. Works in single-channel mode too. |
| `POST /api/live/taps` `{"frequency": "446.2625M", "squelch_db": -35}` | opens an FM tap inside the captured band (at most 2 at a time; the same frequency is shared). Returns `{id, frequency, frequency_hz, squelch_db, level_db, listeners}`. 409 outside multi-channel mode or over the limit, 400 outside the band. |
| `POST /api/live/taps` `{"id": 1, "squelch_db": null}` | changes the squelch of an open tap (`null` opens it) |
| `GET /api/live/tap?id=<id>` | raw 16-bit mono PCM at 8 kHz: NFM demodulated, de-emphasised, squelched |
| `DELETE /api/live/taps?id=<id>` | closes a tap; taps nobody listens to close by themselves after 15 s |
| `GET /api/live/spectrum` | 10 frames a second of 1024 bytes, one per bin from the lowest frequency up, value = dB × 2 + 240. Headers `X-Center-Hz`, `X-Span-Hz`, `X-Bins`. 409 outside multi-channel mode. |

`GET /api/status` also carries `live` (channels whose voice can be heard now), `span_hz`, `taps` and `live_stt`
(live transcript on). A stream
ends when the capture it hangs on stops or restarts (for example after a settings change).

### Live transcript
With `live_transcribe` on (default off, forced off on 32-bit ARM), every recording channel's voice is followed as above
and cut into utterances: speech ends after 0.8 s of quiet or of no audio (dsd-fme writes nothing between calls),
is cut at 25 s during long calls, and is skipped when it holds less than 0.6 s of speech. Each utterance is
transcribed with the configured engine; live utterances take the engine before recordings that are waiting, but a
transcription already running is not interrupted. When the engine falls behind, the oldest waiting utterances are
dropped (logged) so the text stays current. Results go out as `live_transcript` events, and the last 50 are at
`GET /api/live/transcripts` (`{items, enabled}`, newest first). Emergency keywords in a live line are shown in the
page and logged; the alert store and the webhook stay driven by the finished recording's transcript, so one call
does not send two webhooks.

## Audio Streaming
Audio files are served with full HTTP Range header support (RFC 7233 / `206 Partial Content`). This allows the player to seek within recordings without downloading the entire file. Files are streamed in 64 KB chunks rather than being loaded into memory, which prevents RAM spikes for large WAV archives.

## Security Notes
- **`/api/fs` path traversal protection**: The directory browser endpoint only allows browsing paths inside `ROOT_DIR`. Requests for paths outside this root return HTTP 403.
- **`/api/env` allowlist**: Only the following project-relevant environment variables are returned to the browser: `FREQ`, `GAIN`, `PPM`, `BANDWIDTH`, `SQUELCH_RMS`, `INDEX`, `DECODER_MODE`, `STT_MODE`, `STT_LANGUAGE`, `STT_ENGINE`, `PORT`, `PAGE_SIZE`, `EMERGENCY_KEYWORDS`, `TERM`, `TZ`. Connection strings, tokens, and system variables are never exposed.
- **MongoDB**: Port 27017 is **not** exposed to the host. The `dsd-server` container reaches MongoDB via the `mongo` service name on the internal Docker network.
- **Login**: with `ACCESS_PASSWORD` or `API_TOKENS` set, every `/api/*` route except `/api/auth` and `/api/login`, `/metrics` and audio files need a session cookie (`drm_session`, HttpOnly, SameSite=Strict, 30 days) or a bearer token. Five failed sign-ins from one address in five minutes return HTTP 429 until the five minutes pass. Sessions live in memory, so a restart signs everyone out.
- **No `GIT_SSL_NO_VERIFY`**: TLS certificate verification is not disabled in the runtime image.

## Environment Variables Reference
If running via Docker, provide these in your `docker run --env` arguments:
* `ROOT_DIR`: Base mapping for settings. defaults to `/mnt` inside docker, `.` outside.
* `PORT`: Web server listen port (default `80`).
* `PAGE_SIZE`: Number of recordings to show per page in the UI (default `10`).
* `EMERGENCY_KEYWORDS`: Comma-separated strings that flag a transcription row red in the UI (e.g. `fire,help,sos`).
* `STT_MODE`: `budget` or `performance` (Whisper only).
* `STT_LANGUAGE`: Boot default for `stt_language` (default `hy`).
* `STT_ENGINE`: Boot default for `stt_engine` (default `auto`).
* `OHANASR_DIR`: Folder holding the downloaded OhanASR model (`ohanasr.py`, weights, tokenizer).
* `HF_TOKEN`: Hugging Face read token, used only by `scripts/fetch-stt-model.sh`.
* `DECODER_MODE`: Boot fallback for the digital voice decoder mode if `settings.json` is missing.
* `FREQ`, `GAIN`, `INDEX`, `PPM`: Boot fallback defaults for the RTL-SDR if `settings.json` is missing.
* `ACCESS_PASSWORD`: Password the web UI asks for; unset means no login. See the README section "Password and API tokens".
* `API_TOKENS`: Comma-separated bearer tokens for scripts and Prometheus (`Authorization: Bearer <token>`).
* `CALL_SCRIPT`: Program run after each finished call (call mode) with the recording and its `.call.json`.
* `TZ`: Container timezone (default `UTC`). It also names the dated archive folders; with Docker Compose set it in a `.env` file next to the compose file.

## Dependency Versions
Python dependencies are pinned in `requirements.txt`:
- `pymongo>=4.6,<5`
- `python-magic>=0.4.27`
- `faster-whisper>=1.0.1`

OhanASR's dependencies come from the model repository itself (`requirements-ohanasr.txt`, written by
`scripts/fetch-stt-model.sh`).

## Tests
```bash
python3 -m pip install soundfile
python3 -m unittest discover -s tests
```
The unit tests use stand-ins for the OhanASR loader and `faster-whisper`, so no model download is needed; they
need `ffmpeg` on the `PATH`. `test_runner.sh` builds the Docker image and checks the running server on host port 18081 (`TEST_PORT=...` to change it).

The Dockerfile also installs these via `pip3` directly during the image build.

## Crash Loop Protection
`runner.py` uses a combined criterion to detect `dsd-fme` crash loops: the process must have exited with a **non-zero return code** *and* within **3 seconds**. A legitimately short transmission (< 3 s silence period) that exits cleanly (return code 0) is retained and processed normally. Crashed recordings are discarded and the loop sleeps 10 seconds before retrying.
