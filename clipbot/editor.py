"""חיתוך ועריכה עם ffmpeg: סרטון רגיל 16:9 ושורטס 9:16 עם כתוביות."""
from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

log = logging.getLogger("clipbot.editor")


def _srt_time(t: float) -> str:
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02d}:{ms % 3600000 // 60000:02d}:{ms % 60000 // 1000:02d},{ms % 1000:03d}"


def write_srt(segments: list[dict], start: float, end: float, out: Path, words_per_line: int = 4) -> bool:
    """כתוביות קצרות (כמה מילים בכל פעם) – הסגנון שעובד בשורטס."""
    words = [w for s in segments for w in s.get("words", []) if start <= w["start"] < end]
    if not words:
        return False
    entries = []
    for i in range(0, len(words), words_per_line):
        group = words[i:i + words_per_line]
        a = group[0]["start"] - start
        b = min(group[-1]["end"], end) - start
        text = "".join(w["word"] for w in group).strip()
        entries.append(f"{len(entries) + 1}\n{_srt_time(a)} --> {_srt_time(b)}\n{text}\n")
    out.write_text("\n".join(entries), encoding="utf-8")
    return True


def cut_long(video: Path, start: float, end: float, out: Path) -> Path:
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error", "-ss", f"{start:.2f}", "-i", str(video),
        "-t", f"{end - start:.2f}",
        "-vf", "scale=1920:1080:force_original_aspect_ratio=decrease,"
               "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,fps=30",
        "-c:v", "libx264", "-preset", "medium", "-crf", "20",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out),
    ], check=True)
    return out


def cut_short(video: Path, start: float, end: float, out: Path, segments: list[dict],
              cfg: dict) -> Path:
    """9:16: הווידאו המקורי במרכז, מעליו ומתחתיו גרסה מטושטשת שלו, וכתוביות גדולות."""
    vf = (
        "[0:v]split=2[bg][fg];"
        "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:2[bgb];"
        "[fg]scale=1080:-2[fgs];"
        "[bgb][fgs]overlay=(W-w)/2:(H-h)/2,fps=30"
    )
    srt = out.with_suffix(".srt")
    ecfg = cfg.get("editing", {})
    if ecfg.get("burn_subtitles_on_shorts", True) and write_srt(segments, start, end, srt):
        # מעתיקים את הפונט לתיקייה יחסית (נתיב עם C: שובר את הפילטר של ffmpeg בווינדוס)
        font = Path(ecfg.get("font_file") or Path(__file__).parent / "fonts" / "Rubik.ttf")
        fonts_dir, font_name = "", "DejaVu Sans"
        if font.exists():
            local = out.parent / "_fonts"
            local.mkdir(exist_ok=True)
            if not (local / font.name).exists():
                shutil.copy(font, local / font.name)
            fonts_dir, font_name = ":fontsdir='_fonts'", font.stem.split("-")[0].split("[")[0]
        style = (f"FontName={font_name},FontSize=16,Bold=1,PrimaryColour=&H00FFFFFF,"
                 "OutlineColour=&H00000000,BorderStyle=1,Outline=3,Shadow=0,"
                 "Alignment=2,MarginV=60")
        vf += f"[v0];[v0]subtitles='{srt.name}'{fonts_dir}:force_style='{style}'"
    vf += "[v]"
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error", "-ss", f"{start:.2f}", "-i", str(video.resolve()),
        "-t", f"{end - start:.2f}", "-filter_complex", vf, "-map", "[v]", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "medium", "-crf", "21",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out.name,
    ], check=True, cwd=out.parent)
    return out
