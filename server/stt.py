"""
Digital Radio Monitor – speech-to-text engines.

Each engine wraps one model family behind transcribe(path) -> Transcript.
LANGUAGE_ENGINES lists, per language code, the engines tried in order when
the engine setting is "auto".  To support a new language, add an entry there
(and an engine class if none of the existing ones covers it).
"""

import logging
import os
import subprocess
import sys
import tempfile
from typing import NamedTuple

log = logging.getLogger("dsd-server")

ENGINE_NAMES = ("ohanasr", "whisper")

# Preferred engines per language, best first.  Whisper is multilingual, so it
# is the last resort for every language and the only choice for unlisted ones.
LANGUAGE_ENGINES = {
    "hy": ("ohanasr", "whisper"),
}
FALLBACK_ENGINES = ("whisper",)

OHANASR_SAMPLE_RATE = 16000


class Transcript(NamedTuple):
    text: str
    language: str
    duration: float
    engine: str
    segments: tuple = ()        # ((start_s, end_s, text), ...) when the engine reports timing


class EngineUnavailable(Exception):
    """The engine's packages or model files are missing, or it cannot run this language."""


class WhisperEngine:
    """faster-whisper; model size and device chosen by the stt_mode setting."""

    name = "whisper"
    MODES = {
        "budget":      ("small",    "cpu",  "int8"),
        "performance": ("large-v3", "cuda", "float16"),
    }

    def __init__(self, language: str, mode: str):
        try:
            from faster_whisper import WhisperModel
        except ImportError as e:
            raise EngineUnavailable("faster-whisper is not installed") from e
        self.language = language
        model_name, device, ctype = self.MODES.get(mode, self.MODES["budget"])
        attempts = [(model_name, device, ctype), (model_name, "cpu", "int8"), ("small", "cpu", "int8")]
        errors = []
        for m_name, m_dev, m_ctype in dict.fromkeys(attempts):
            log.info(f"Loading Whisper model: {m_name} on {m_dev} ({m_ctype})")
            try:
                try:
                    self.model = WhisperModel(m_name, device=m_dev, compute_type=m_ctype, local_files_only=True)
                except Exception:
                    log.info(f"Local Whisper model {m_name} not found or outdated, checking HuggingFace...")
                    self.model = WhisperModel(m_name, device=m_dev, compute_type=m_ctype, local_files_only=False)
                return
            except Exception as e:
                log.warning(f"Failed to load Whisper {m_name} on {m_dev} ({m_ctype}): {e}")
                errors.append(str(e))
        raise EngineUnavailable("no Whisper model could be loaded: " + "; ".join(errors))

    def transcribe(self, path: str) -> Transcript:
        # One pass at temperature 0: when the first try comes out repetitive, faster-whisper's default re-decodes the
        # audio at five more temperatures, which turned a 6 s Armenian call into 7 minutes on a Raspberry Pi 5.
        # Not feeding the previous segment's text back in keeps one bad segment from repeating into the next.
        segs, info = self.model.transcribe(path, language=self.language, beam_size=5, vad_filter=True,
                                           temperature=0.0, condition_on_previous_text=False)
        segs = list(segs)
        text = " ".join(s.text for s in segs).strip()
        timed = tuple((round(s.start, 2), round(s.end, 2), s.text.strip()) for s in segs if s.text.strip())
        return Transcript(text, info.language, round(info.duration, 1), self.name, timed)


class OhanASREngine:
    """Metric-AI OhanASR (Armenian), loaded from the folder in OHANASR_DIR.

    The model repository ships its own loader (ohanasr.py); scripts/fetch-stt-model.sh
    downloads it together with the weights.
    """

    name = "ohanasr"
    LANGUAGES = {"hy"}

    def __init__(self, language: str):
        if language not in self.LANGUAGES:
            raise EngineUnavailable(f"OhanASR does not support language {language!r}")
        folder = os.environ.get("OHANASR_DIR", "")
        if not folder or not os.path.isfile(os.path.join(folder, "ohanasr.py")):
            raise EngineUnavailable("OHANASR_DIR is not set or holds no model; run scripts/fetch-stt-model.sh hy")
        if folder not in sys.path:
            sys.path.insert(0, folder)
        try:
            import soundfile
            from ohanasr import OfflineTranscriber, load_model
        except ImportError as e:
            raise EngineUnavailable(f"OhanASR dependencies are missing: {e}") from e
        log.info(f"Loading OhanASR model from {folder}")
        self._soundfile = soundfile
        self._transcriber = OfflineTranscriber(load_model(folder))
        self.language = language

    def transcribe(self, path: str) -> Transcript:
        # Recordings are 48 kHz WAV or MP3; hand the model 16 kHz mono WAV so it
        # never depends on the MP3 support of the local libsndfile build.
        with tempfile.TemporaryDirectory(prefix="dsd-stt-") as tmp:
            wav = os.path.join(tmp, "input.wav")
            subprocess.run(
                ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", path,
                 "-ac", "1", "-ar", str(OHANASR_SAMPLE_RATE), wav],
                check=True, capture_output=True,
            )
            duration = self._soundfile.info(wav).duration
            text = self._transcriber.transcribe(wav)
        return Transcript(str(text).strip(), self.language, round(duration, 1), self.name)


def load_engine(language: str, engine: str = "auto", whisper_mode: str = "budget"):
    """Return the first engine that loads for this language.

    engine="auto" walks LANGUAGE_ENGINES; a specific engine name is tried alone.
    Raises EngineUnavailable listing why each candidate failed.
    """
    if engine == "auto":
        candidates = LANGUAGE_ENGINES.get(language, FALLBACK_ENGINES)
    else:
        candidates = (engine,)
    errors = []
    for name in candidates:
        try:
            if name == "ohanasr":
                return OhanASREngine(language)
            if name == "whisper":
                return WhisperEngine(language, whisper_mode)
            errors.append(f"{name}: unknown engine")
        except EngineUnavailable as e:
            log.warning(f"STT engine {name} unavailable for {language!r}: {e}")
            errors.append(f"{name}: {e}")
    raise EngineUnavailable("; ".join(errors))
