"""Tests for engine selection and the OhanASR/Whisper adapters.

The real models are not needed: the OhanASR loader and faster-whisper are
replaced by small stand-ins that record what they were asked to do.
Run with: python3 -m unittest discover -s tests
"""

import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import wave

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))

import stt  # noqa: E402

FAKE_OHANASR = '''
import soundfile

loaded_from = []
seen = []

def load_model(folder):
    loaded_from.append(folder)
    return "model"

class OfflineTranscriber:
    def __init__(self, model):
        self.model = model

    def transcribe(self, path):
        info = soundfile.info(path)
        seen.append((info.samplerate, info.channels))
        return "  բարեւ ձեզ  "
'''


def write_wav(path, seconds=1.5, rate=48000, channels=2):
    with wave.open(path, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * channels * int(rate * seconds))


class FakeWhisperModel:
    def __init__(self, name, device, compute_type, local_files_only):
        self.name = name
        self.placement = (device, compute_type, local_files_only)
        self.calls = []

    def transcribe(self, path, **options):
        self.calls.append((path, options))
        segs = [types.SimpleNamespace(start=0.0, end=1.004, text=" hello"),
                types.SimpleNamespace(start=1.2, end=2.04, text=" world "),
                types.SimpleNamespace(start=2.04, end=2.04, text=" ")]
        return iter(segs), types.SimpleNamespace(language=options["language"], duration=2.04)


class EngineTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = dict(os.environ)
        self.addCleanup(self._restore_env)
        os.environ.pop("OHANASR_DIR", None)
        self.saved_modules = {k: sys.modules.get(k) for k in ("ohanasr", "faster_whisper")}
        self.addCleanup(self._restore_modules)
        self.saved_path = list(sys.path)
        self.addCleanup(self._restore_path)

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self.env)

    def _restore_modules(self):
        for k, v in self.saved_modules.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v

    def _restore_path(self):
        sys.path[:] = self.saved_path

    def install_ohanasr(self):
        folder = os.path.join(self.tmp.name, "ohanasr-v0.1")
        os.makedirs(folder)
        with open(os.path.join(folder, "ohanasr.py"), "w", encoding="utf-8") as f:
            f.write(FAKE_OHANASR)
        sys.modules.pop("ohanasr", None)
        os.environ["OHANASR_DIR"] = folder
        return folder

    def install_whisper(self):
        sys.modules["faster_whisper"] = types.SimpleNamespace(WhisperModel=FakeWhisperModel)

    def hide_whisper(self):
        sys.modules["faster_whisper"] = None  # makes the import raise ImportError


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required")
class OhanASRTests(EngineTestCase):
    def test_auto_prefers_ohanasr_for_armenian(self):
        folder = self.install_ohanasr()
        self.install_whisper()
        engine = stt.load_engine("hy")
        self.assertEqual(engine.name, "ohanasr")
        self.assertEqual(sys.modules["ohanasr"].loaded_from, [folder])

    def test_transcribe_resamples_to_16k_mono(self):
        self.install_ohanasr()
        src = os.path.join(self.tmp.name, "voice.wav")
        write_wav(src, seconds=1.5)
        result = stt.load_engine("hy", "ohanasr").transcribe(src)
        self.assertEqual(result, stt.Transcript("բարեւ ձեզ", "hy", 1.5, "ohanasr"))
        self.assertEqual(sys.modules["ohanasr"].seen, [(16000, 1)])

    def test_transcribe_reads_mp3(self):
        self.install_ohanasr()
        src = os.path.join(self.tmp.name, "voice.wav")
        mp3 = os.path.join(self.tmp.name, "voice.mp3")
        write_wav(src, seconds=2.0)
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", src, mp3], check=True)
        result = stt.load_engine("hy", "ohanasr").transcribe(mp3)
        self.assertEqual(result.engine, "ohanasr")
        self.assertAlmostEqual(result.duration, 2.0, delta=0.1)

    def test_unreadable_audio_raises(self):
        self.install_ohanasr()
        bad = os.path.join(self.tmp.name, "broken.wav")
        with open(bad, "wb") as f:
            f.write(b"not audio")
        engine = stt.load_engine("hy", "ohanasr")
        with self.assertRaises(subprocess.CalledProcessError):
            engine.transcribe(bad)


class SelectionTests(EngineTestCase):
    def test_auto_falls_back_to_whisper_without_model(self):
        self.install_whisper()
        engine = stt.load_engine("hy", "auto", "budget")
        self.assertEqual(engine.name, "whisper")
        self.assertEqual(engine.model.name, "small")
        self.assertEqual(engine.model.placement, ("cpu", "int8", True))

    def test_ohanasr_dir_without_model_is_unavailable(self):
        os.environ["OHANASR_DIR"] = self.tmp.name
        self.hide_whisper()
        with self.assertRaises(stt.EngineUnavailable) as cm:
            stt.load_engine("hy")
        self.assertIn("ohanasr", str(cm.exception))
        self.assertIn("whisper", str(cm.exception))

    def test_ohanasr_refuses_other_languages(self):
        self.install_ohanasr()
        with self.assertRaises(stt.EngineUnavailable):
            stt.load_engine("ru", "ohanasr")

    def test_unlisted_language_uses_whisper(self):
        self.install_ohanasr()
        self.install_whisper()
        engine = stt.load_engine("ru")
        self.assertEqual(engine.name, "whisper")
        result = engine.transcribe("/tmp/x.wav")
        self.assertEqual(result, stt.Transcript("hello  world", "ru", 2.0, "whisper",
                                                ((0.0, 1.0, "hello"), (1.2, 2.04, "world"))))
        self.assertEqual(engine.model.calls, [("/tmp/x.wav", {
            "language": "ru", "beam_size": 5, "vad_filter": True,
            "temperature": 0.0, "condition_on_previous_text": False})])

    def test_performance_mode_picks_large_model(self):
        self.install_whisper()
        engine = stt.load_engine("hy", "whisper", "performance")
        self.assertEqual(engine.model.name, "large-v3")
        self.assertEqual(engine.model.placement, ("cuda", "float16", True))

    def test_unknown_engine(self):
        with self.assertRaises(stt.EngineUnavailable) as cm:
            stt.load_engine("hy", "vosk")
        self.assertIn("unknown engine", str(cm.exception))


class SettingsTests(EngineTestCase):
    def test_settings_validate_engine_and_language(self):
        os.environ["ROOT_DIR"] = self.tmp.name
        sys.modules.pop("server", None)
        import server
        self.addCleanup(sys.modules.pop, "server", None)
        server._load_settings()
        reloads = []
        server._reload_stt_engine = lambda: reloads.append(True)

        server.update_settings({"stt_engine": "ohanasr", "stt_language": "HY"})
        self.assertEqual(server.get_setting("stt_engine"), "ohanasr")
        self.assertEqual(server.get_setting("stt_language"), "hy")
        self.assertEqual(len(reloads), 1)

        server.update_settings({"stt_engine": "vosk", "stt_language": "../etc"})
        self.assertEqual(server.get_setting("stt_engine"), "ohanasr")
        self.assertEqual(server.get_setting("stt_language"), "hy")

        server.update_settings({"page_size": 20})
        self.assertEqual(len(reloads), 2)


if __name__ == "__main__":
    unittest.main()
