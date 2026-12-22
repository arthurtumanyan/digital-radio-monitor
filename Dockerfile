FROM ubuntu:22.04
ENV DEBIAN_FRONTEND=noninteractive
ENV EDITOR=/usr/bin/vim
# TZ set via ENV so it works even when tzdata is not yet installed; override at run time (compose: TZ in .env)
ENV TZ=UTC

# ── System dependencies ────────────────────────────────────────────────────────
RUN apt-get -qy update && apt-get -qy full-upgrade && \
    apt-get -qy install \
    git make cmake build-essential gcc g++ pkg-config \
    tzdata libsndfile-dev fftw-dev liblapack-dev \
    portaudio19-dev ffmpeg curl wget \
    libitpp-dev libusb-1.0-0-dev libfftw3-dev libsamplerate0-dev \
    rtl-sdr librtlsdr-dev \
    mpg123 sox socat tmux dos2unix patch \
    python3 python3-pip ntp inotify-tools \
    libncurses5 libncurses5-dev libncursesw5-dev \
    libcodec2-dev libpulse-dev pulseaudio pulsemixer \
    libavformat-dev libavcodec-dev libavdevice-dev \
    libavutil-dev libavfilter-dev libswscale-dev libswresample-dev && \
    rm -rf /var/lib/apt/lists/*

# ── dsd-fme (Digital Speech Decoder – Florida Man Edition) ────────────────────
# Provides P25 Ph2, YSF, M17, EDACS, C4FM, NXDN, DMR stereo + direct mode, trunking, LRRP/GPS.
# dsd-fme from arthurtumanyan/dsd-fme branch lc-crc-call-freq-ppm-fixes: upstream audio_work 58b6334 plus the
# fixes sent upstream as lwvmobile/dsd-fme#388 (no TG or radio ID from link control with a bad CRC), #389 (call
# frequency in the event log when scanning or trunking) and #390 (no ppm warning at 0), with patches/*.patch
# (direct-mode timeslot). mbelib is linked in statically, so the image's own mbelib is not used.
ARG MBELIB_REV=30dc79074ca022366a27d705b8023011d9600339
ARG DSDFME_REPO=arthurtumanyan/dsd-fme
ARG DSDFME_REV=c93e36f36c0f2625fe1b0bc8e0b6d1c0d513f4fb
COPY patches /tmp/patches
RUN cd /tmp && \
    curl -sfL https://codeload.github.com/lwvmobile/mbelib/tar.gz/$MBELIB_REV | tar xz && \
    curl -sfL https://codeload.github.com/$DSDFME_REPO/tar.gz/$DSDFME_REV | tar xz && \
    for p in /tmp/patches/*.patch; do patch -d dsd-fme-$DSDFME_REV -p1 < "$p"; done && \
    cmake -S mbelib-$MBELIB_REV -B mbe -DCMAKE_BUILD_TYPE=Release && make -C mbe -j$(nproc) mbe-static && \
    cmake -S dsd-fme-$DSDFME_REV -B dsd -DCMAKE_BUILD_TYPE=Release \
        -DMBE_INCLUDE_DIR=/tmp/mbelib-$MBELIB_REV -DMBE_LIBRARY=/tmp/mbe/libmbe.a && \
    make -C dsd -j$(nproc) dsd-fme && install -m 755 dsd/dsd-fme /usr/local/bin/dsd-fme && \
    cd /tmp && rm -rf mbe dsd mbelib-* dsd-fme-* patches

# ── csdr (ha7ilm) — wideband channelizer for multi-channel capture ────────────
# csdr's Makefile picks 32-bit ARM NEON flags (-mfpu=neon, -march=armv7-a) on any non-x86 CPU; 64-bit ARM
# (Raspberry Pi 4/5 on a 64-bit OS) needs them replaced with the portable part.
RUN cd /tmp && git clone https://github.com/ha7ilm/csdr && cd csdr && \
    if [ "$(uname -m)" = aarch64 ]; then make -j$(nproc) PARAMS_NEON="-funsafe-math-optimizations -Wformat=0"; \
    else make -j$(nproc); fi && \
    make install && ldconfig && cd /tmp && rm -rf csdr

# ── Python server dependencies ─────────────────────────────────────────────────
RUN pip3 install python-magic pymongo

# ── STT engine: faster-whisper ────────────────────────────────────────────────
# Mode controlled at runtime via STT_MODE env var:
#   budget      → small model, CPU int8      (x86_64, aarch64)
#   performance → large-v3-turbo-armenian, CUDA float16 (NVIDIA GPU)
# On aarch64 (Raspberry Pi with a 64-bit OS) PyAV < 12 has no wheel, so faster-whisper takes the newer PyAV wheel,
# which brings its own FFmpeg. Disabled on 32-bit ARM (armv7l): CTranslate2 and onnxruntime have no builds for it.
RUN ARCH=$(uname -m); \
    if echo "$ARCH" | grep -qE '^arm'; then \
        echo "32-bit ARM detected ($ARCH) - skipping faster-whisper installation"; \
    elif [ "$ARCH" = aarch64 ]; then \
        pip3 install faster-whisper && \
        python3 -c "from faster_whisper import WhisperModel; WhisperModel('small', device='cpu', compute_type='int8')"; \
    else \
        pip3 install "Cython<3" "av<12" && \
        pip3 install faster-whisper && \
        python3 -c "from faster_whisper import WhisperModel; WhisperModel('small', device='cpu', compute_type='int8')"; \
    fi

# ── STT engine: OhanASR (Armenian) ────────────────────────────────────────────
# Its Python dependencies are installed only when scripts/fetch-stt-model.sh hy
# has written requirements-ohanasr.txt; requirements.txt is listed so the COPY
# still has a source when that file is absent. The model is mounted at runtime
# (see docker-compose.yml), not baked into the image. Skipped on ARM: its float32 weights need about 9 GB.
COPY requirements.txt requirements-ohanasr.tx[t] /tmp/stt/
RUN ARCH=$(uname -m); \
    if [ -f /tmp/stt/requirements-ohanasr.txt ] && ! echo "$ARCH" | grep -qE '^(arm|aarch64)'; then \
        pip3 install -r /tmp/stt/requirements-ohanasr.txt; \
    fi; \
    rm -rf /tmp/stt

# ── Setup ──────────────────────────────────────────────────────────────────────
RUN mkdir -p /mnt

COPY server /server
WORKDIR /mnt

EXPOSE 80
HEALTHCHECK --interval=5s --timeout=3s CMD curl --fail http://localhost:80/health || exit 1
# Setup a dummy pulseaudio daemon because DSD-FME strictly refuses to run without a valid sound server
# even when -o null is passed. Clean up stale PID files first so restarts don't fail.
ENTRYPOINT ["/bin/sh", "-c", "rm -f /tmp/pulse-* /run/pulse/pid 2>/dev/null; pulseaudio -D --system --disallow-exit --disable-shm --exit-idle-time=-1 && exec python3 -u /server/server.py"]
