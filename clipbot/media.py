"""עזרי ffmpeg: אורך וידאו ועוצמת קול לכל שנייה."""
from __future__ import annotations

import json
import re
import subprocess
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
