"""תמלול עברית עם faster-whisper (מודלים של ivrit.ai).

עם כרטיס NVIDIA התמלול רץ על כרטיס המסך (מהיר פי 10+). אם משהו בכרטיס לא עובד,
המערכת עוברת אוטומטית למעבד (CPU) כדי שהעיבוד לא ייכשל.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path

from .media import extract_audio

log = logging.getLogger("clipbot.transcribe")


def _add_nvidia_dll_dirs() -> None:
    """ב-Windows: ספריות CUDA שהותקנו דרך pip (nvidia-cublas / nvidia-cudnn) לא נמצאות ב-PATH."""
    if sys.platform != "win32":
        return
    try:
        import nvidia  # type: ignore
    except ImportError:
        return
    for base in getattr(nvidia, "__path__", []):
        for sub in Path(base).glob("*/bin"):
            try:
                os.add_dll_directory(str(sub))
                os.environ["PATH"] = str(sub) + os.pathsep + os.environ.get("PATH", "")
            except OSError:
                pass


def _has_cuda() -> bool:
    try:
        import ctranslate2
        return ctranslate2.get_cuda_device_count() > 0
    except Exception:  # noqa: BLE001
        return False


def _load_wav(audio: Path):
    """קורא את קובץ ה-wav ישירות (בלי PyAV – גרסאות חדשות שלו שוברות את faster-whisper)."""
    import wave

    import numpy as np
    with wave.open(str(audio), "rb") as w:
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    return data.astype(np.float32) / 32768.0


def _run(model_name: str, device: str, compute_type: str, audio: Path, language: str,
         on_progress=None) -> list[dict]:
    from faster_whisper import WhisperModel

    model = WhisperModel(model_name, device=device, compute_type=compute_type)
    wav = _load_wav(audio)
    if len(wav) < 16000:          # פחות משנייה של סאונד (הקלטה שנקטעה) – אין מה לתמלל
        return []
    length = max(1.0, len(wav) / 16000)
    try:
        result = _segments(model, wav, language, length, True, on_progress)
    except (ValueError, IndexError) as e:
        # באג ידוע ב-faster-whisper כשסינון השקט לא מוצא קטעים ("boolean index did not match...") –
        # מנסים שוב בלי הסינון
        log.warning("🎙️ התמלול נתקע על סינון השקט (%s) – מנסה שוב בלי", str(e)[:80])
        result = _segments(model, wav, language, length, False, on_progress)
    return result


def _segments(model, wav, language: str, length: float, vad: bool, on_progress) -> list[dict]:
    segments, _ = model.transcribe(wav, language=language, word_timestamps=True, vad_filter=vad)
    result = []
    for s in segments:  # התמלול קורה בפועל בזמן הלולאה הזאת
        if on_progress:
            on_progress(s.end / length)
        result.append({
            "start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip(),
            "words": [{"start": round(w.start, 2), "end": round(w.end, 2), "word": w.word}
                      for w in (s.words or [])],
        })
    return result


def transcribe(video: Path, work_dir: Path, cfg: dict, on_progress=None) -> list[dict]:
    """מחזיר רשימת קטעים: {start, end, text, words:[{start,end,word}]}. נשמר במטמון."""
    cache = work_dir / "transcript.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))

    _add_nvidia_dll_dirs()
    tcfg = cfg["transcription"]
    lang = tcfg.get("language", "he")
    audio = extract_audio(video, work_dir / "audio.wav")
    device = tcfg.get("device", "auto")
    t0 = time.time()
    used = "cpu" if device == "cpu" else ("cuda" if _has_cuda() else "cpu")
    log.info("🎙️ מתמלל על %s...", "כרטיס המסך 🚀" if used == "cuda" else "המעבד (איטי) 🐢")
    try:
        result = _run(tcfg["model"], used,
                      tcfg.get("compute_type", "auto") if used == "cuda" else "int8", audio, lang, on_progress)
    except Exception as e:  # noqa: BLE001
        if used == "cpu":
            raise
        log.warning("🐢 התמלול על כרטיס המסך נכשל (%s) – עובר למעבד (הרבה יותר איטי)", str(e)[:150])
        used = "cpu"
        result = _run(tcfg["model"], "cpu", "int8", audio, lang, on_progress)
    cache.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    audio.unlink(missing_ok=True)
    log.info("✅ תמלול הסתיים תוך %.1f דקות (על %s)", (time.time() - t0) / 60,
             "כרטיס המסך" if used == "cuda" else "המעבד")
    return result
