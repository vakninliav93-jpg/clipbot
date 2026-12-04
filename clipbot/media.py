"""עזרי ffmpeg: אורך וידאו ועוצמת קול לכל שנייה."""
from __future__ import annotations

import json
import re
import subprocess
import threading
from pathlib import Path


def duration(video: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(video)],
        capture_output=True, text=True, check=True,
    ).stdout
    return float(json.loads(out)["format"]["duration"])


def loudness_per_second(video: Path) -> list[float]:
    """עוצמת קול (RMS ב-dB) לכל שנייה. צעקות/צחוק/פיצוצים = ערכים גבוהים."""
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(video), "-vn", "-ac", "1", "-ar", "16000",
         "-af", "asetnsamples=n=16000,astats=metadata=1:reset=1,"
                "ametadata=print:key=lavfi.astats.Overall.RMS_level",
         "-f", "null", "-"],
        capture_output=True, text=True,
    )
    vals = []
    for m in re.finditer(r"RMS_level=(-?[\d.]+|-inf)", proc.stderr):
        v = m.group(1)
        vals.append(-90.0 if v == "-inf" else float(v))
    return vals


def extract_audio(video: Path, out: Path) -> Path:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(video), "-vn", "-ac", "1",
                    "-ar", "16000", "-c:a", "pcm_s16le", str(out)], check=True)
    return out


PREROLL = 10.0  # שניות


def seek_input(video: Path, start: float, length: float) -> tuple[list[str], str, str]:
    """חיתוך מדויק בלי "תקיעה" בהתחלה.

    בהקלטה של לייב (.ts) יש תמונה מלאה רק כל כמה שניות. אם קופצים ישר לנקודה,
    התמונה נתקעת עד התמונה המלאה הבאה (והקול ממשיך). לכן קופצים 10 שניות לפני,
    ומדלגים בדיוק עד ההתחלה בתוך הפילטר.
    מחזיר: (ארגומנטים לקלט, פילטר וידאו לתחילת השרשרת, פילטר אודיו לתחילת השרשרת).
    """
    pre = min(max(start, 0.0), PREROLL)
    args = ["-ss", f"{start - pre:.3f}", "-t", f"{pre + length:.3f}", "-i", str(video)]
    return (args, f"trim=start={pre:.3f}:duration={length:.3f},setpts=PTS-STARTPTS",
            f"atrim=start={pre:.3f}:duration={length:.3f},asetpts=PTS-STARTPTS")


def has_audio(video: Path) -> bool:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
                        "stream=index", "-of", "csv=p=0", str(video)], capture_output=True, text=True)
    return bool(r.stdout.strip())


_NVENC: bool | None = None
_NVENC_ARGS = ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-b:v", "0", "-pix_fmt", "yuv420p"]


def _nvenc_ok() -> bool:
    """בודק פעם אחת אם אפשר לקודד וידאו בכרטיס המסך (NVENC של NVIDIA – מהיר פי כמה מהמעבד)."""
    global _NVENC
    if _NVENC is None:
        try:
            r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                                "testsrc2=s=1280x720:r=30:d=1", *_NVENC_ARGS, "-cq", "21",
                                "-f", "null", "-"], capture_output=True, timeout=60)
            _NVENC = r.returncode == 0
        except Exception:  # noqa: BLE001
            _NVENC = False
        import logging
        logging.getLogger("clipbot.media").info(
            "🎞️ קידוד וידאו: %s", "בכרטיס המסך (NVENC) 🚀" if _NVENC else "במעבד (איטי יותר)")
    return _NVENC


cpu_only = threading.local()   # cpu_only.on = True → לקודד במעבד (כשכרטיס המסך עסוק/נכשל)


def video_encoder(quality: int = 20, fast: bool = False) -> list[str]:
    """ארגומנטים לקידוד: כרטיס המסך אם אפשר, אחרת המעבד. quality: נמוך = איכות גבוהה."""
    if _nvenc_ok() and not getattr(cpu_only, "on", False):
        return [*_NVENC_ARGS, "-cq", str(quality + 1)]
    return ["-c:v", "libx264", "-preset", "veryfast" if fast else "fast", "-crf", str(quality),
            "-pix_fmt", "yuv420p"]
