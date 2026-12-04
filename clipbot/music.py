"""הגנה מזכויות יוצרים: מוצאים קטעים עם מוזיקה ברקע ומשאירים בהם רק את הקול של הסטרימר.

יוטיוב מזהה שירים (Content ID) וחוסם/מוריד סרטונים. מודל AI חינמי (UVR MDX-Net Voc_FT, ‏66MB)
מפריד את הקול של מי שמדבר מכל השאר. בקטעים שבהם "השאר" נשמע כמו מוזיקה (צלילים יציבים
לאורך זמן) – מורידים אותו לגמרי. בשאר הקליף (צעקות, פיצוצים במשחק) – הקול המקורי נשאר.
"""
from __future__ import annotations

import logging
import subprocess
import threading
import urllib.request
from pathlib import Path

log = logging.getLogger("clipbot.music")

MODEL = Path(__file__).parent / "models" / "UVR-MDX-NET-Voc_FT.onnx"
MODEL_URL = ("https://github.com/TRvlvr/model_repo/releases/download/"
             "all_public_uvr_models/UVR-MDX-NET-Voc_FT.onnx")
SR = 44100
N_FFT, HOP, DIM_F, DIM_T = 7680, 1024, 3072, 256
COMPENSATE = 1.021
_sess = None
_lock = threading.Lock()


def _session():
    global _sess
    if _sess is None:
        import onnxruntime as ort
        if not MODEL.exists():
            log.info("🎵 מוריד את מודל הפרדת המוזיקה (66MB, פעם אחת בלבד)...")
            MODEL.parent.mkdir(exist_ok=True)
            tmp = MODEL.with_suffix(".part")
            urllib.request.urlretrieve(MODEL_URL, tmp)
            tmp.replace(MODEL)
        prov = [p for p in ("CUDAExecutionProvider", "CPUExecutionProvider")
                if p in ort.get_available_providers()]
        _sess = ort.InferenceSession(str(MODEL), providers=prov)
    return _sess


def _stft(x, win):
    import numpy as np
    pad = N_FFT // 2
    x = np.pad(x, ((0, 0), (pad, pad)), mode="reflect")
    n = 1 + (x.shape[1] - N_FFT) // HOP
    idx = np.arange(N_FFT)[None, :] + HOP * np.arange(n)[:, None]
    frames = x[:, idx] * win                       # [ch, T, N_FFT]
    return np.fft.rfft(frames, axis=-1).transpose(0, 2, 1)   # [ch, F, T]


def _istft(spec, win, length):
    import numpy as np
    frames = np.fft.irfft(spec.transpose(0, 2, 1), n=N_FFT, axis=-1) * win   # [ch, T, N_FFT]
    T = frames.shape[1]
    out = np.zeros((spec.shape[0], N_FFT + HOP * (T - 1)), dtype=np.float32)
    norm = np.zeros(out.shape[1], dtype=np.float32)
    for t in range(T):
        out[:, t * HOP:t * HOP + N_FFT] += frames[:, t]
        norm[t * HOP:t * HOP + N_FFT] += win ** 2
    out /= np.maximum(norm, 1e-8)
    pad = N_FFT // 2
    return out[:, pad:pad + length]


def separate_vocals(mix):
    """mix: מערך [2, n] ב-44.1kHz → הקול בלבד (אותו גודל)."""
    import numpy as np
    sess = _session()
    win = np.hanning(N_FFT + 1)[:-1].astype(np.float32)   # periodic hann
    chunk = HOP * (DIM_T - 1)
    trim = N_FFT // 2
    gen = chunk - 2 * trim
    n = mix.shape[1]
    pad = gen - n % gen
    mp = np.concatenate([np.zeros((2, trim), np.float32), mix.astype(np.float32),
                         np.zeros((2, pad + trim), np.float32)], axis=1)
    outs = []
    for i in range(0, n + pad, gen):
        w = mp[:, i:i + chunk]
        spec = _stft(w, win)[:, :DIM_F, :DIM_T]                       # [2, F, T] complex
        x = np.stack([spec.real, spec.imag], axis=1).reshape(1, 4, DIM_F, DIM_T).astype(np.float32)
        y = sess.run(None, {"input": x})[0].reshape(2, 2, DIM_F, DIM_T)
        full = np.zeros((2, N_FFT // 2 + 1, DIM_T), dtype=np.complex64)
        full[:, :DIM_F] = y[:, 0] + 1j * y[:, 1]
        outs.append(_istft(full, win, chunk)[:, trim:-trim])
    return (np.concatenate(outs, axis=1)[:, :n] * COMPENSATE).astype(np.float32)


def _read(audio: Path):
    import numpy as np
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(audio), "-f", "f32le", "-ac", "2",
                          "-ar", str(SR), "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32).reshape(-1, 2).T.copy()


def _tonal(x, sec: float = 1.0):
    """לכל שנייה: עוצמה + כמה הצליל "מוזיקלי" (ספקטרום עם שיאים ברורים ויציבים, לא רעש)."""
    import numpy as np
    mono = x.mean(axis=0)
    step = int(SR * sec)
    rms, ton = [], []
    prev = None
    for i in range(0, len(mono) - step + 1, step):
        seg = mono[i:i + step]
        rms.append(float(np.sqrt(np.mean(seg ** 2)) + 1e-9))
        sp = np.abs(np.fft.rfft(seg * np.hanning(len(seg))))[: step // 4] + 1e-9
        flat = float(np.exp(np.mean(np.log(sp))) / np.mean(sp))      # 0 = צלילים, 1 = רעש
        stab = 0.0
        if prev is not None:   # מוזיקה = אותם תדרים ממשיכים משנייה לשנייה
            a, b = np.log(sp), np.log(prev)
            stab = float(np.corrcoef(a, b)[0, 1])
        prev = sp
        ton.append((1 - flat) * max(0.0, stab))
    return np.array(rms), np.array(ton)


def music_mask(mix, voc, min_run: int = 6):
    """אילו שניות הן "מוזיקה ברקע" (רצף של לפחות 6 שניות)."""
    import numpy as np
    inst = mix - voc
    r_inst, ton = _tonal(inst)
    r_mix, _ = _tonal(mix)
    loud = 20 * np.log10(r_inst) > -45                 # יש משהו חוץ מהדיבור
    share = r_inst / np.maximum(r_mix, 1e-9) > 0.3      # ולא רק שארית קטנה של הדיבור
    is_music = loud & share & (ton > 0.6)
    # רק רצפים ארוכים (מוזיקה מתנגנת ברקע, לא צליל רגעי במשחק); סוגרים חורים קטנים
    m = is_music.copy()
    for i in range(1, len(m) - 1):
        if not m[i] and m[i - 1] and m[i + 1]:
            m[i] = True
    out = np.zeros_like(m)
    i = 0
    while i < len(m):
        if m[i]:
            j = i
            while j < len(m) and m[j]:
                j += 1
            if j - i >= min_run:
                out[i:j] = True
            i = j
        else:
            i += 1
    return out


def _has_music_sample(mix, every: float = 40, win: float = 10) -> bool:
    """בודק 10 שניות מכל 40 (רבע מהזמן) – אם יש מוזיקה באחת מהן, מפרידים את כל הקליף."""
    step, w = int(SR * every), int(SR * win)
    for i in range(0, mix.shape[1] - w, step):
        part = mix[:, i:i + w]
        if music_mask(part, separate_vocals(part), min_run=5).any():
            return True
    return False


def clean_audio(video: Path, out_wav: Path) -> float:
    """יוצר קובץ קול שבו קטעי המוזיקה הוחלפו בקול של הסטרימר בלבד.
    מחזיר כמה שניות מוזיקה הוסרו (0 = לא היה צורך – ואז לא נוצר קובץ)."""
    import numpy as np
    with _lock:   # המודל כבד – אחד בכל פעם
        mix = _read(video)
        if mix.shape[1] < SR * 3:
            return 0.0
        if mix.shape[1] > SR * 90 and not _has_music_sample(mix):
            return 0.0   # סרטון ארוך: בדיקה מהירה על דגימות – אין מוזיקה, לא צריך להפריד את הכול
        voc = separate_vocals(mix)
    mask = music_mask(mix, voc)
    removed = float(mask.sum())
    if removed < 6:
        return 0.0
    # עקומת מעבר רכה (0.4 שנ') בין המקורי לקול בלבד
    env = np.repeat(mask.astype(np.float32), SR)
    env = np.pad(env, (0, max(0, mix.shape[1] - len(env))), mode="edge")[: mix.shape[1]]
    k = int(SR * 0.4)
    ker = np.ones(k, np.float32) / k
    env = np.convolve(env, ker, mode="same")
    out = mix * (1 - env) + voc * env
    out = np.clip(out, -1, 1)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "f32le", "-ac", "2", "-ar", str(SR), "-i", "-",
                    "-c:a", "pcm_s16le", str(out_wav)], input=out.T.astype(np.float32).tobytes(), check=True)
    return removed


def protect(video: Path, cfg: dict) -> float:
    """מחליף את הקול בקובץ הקליף אם נמצאה בו מוזיקה. מחזיר כמה שניות טופלו."""
    if not cfg.get("editing", {}).get("remove_music", True):
        return 0.0
    wav = video.with_suffix(".clean.wav")
    tmp = video.with_suffix(".clean.mp4")
    try:
        sec = clean_audio(video, wav)
        if sec <= 0:
            return 0.0
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(video), "-i", str(wav), "-map", "0:v",
                        "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-shortest",
                        "-movflags", "+faststart", str(tmp)], check=True)
        tmp.replace(video)
        log.info("🎵 הוסרה מוזיקה ברקע (%.0f שניות) – הגנה מזכויות יוצרים ביוטיוב", sec)
        return sec
    except Exception as e:  # noqa: BLE001
        log.warning("בדיקת מוזיקה נכשלה (%s) – הקליף נשאר כמו שהוא", e)
        return 0.0
    finally:
        wav.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)
