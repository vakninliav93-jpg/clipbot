"""חיתוך ועריכה עם ffmpeg: סרטון רגיל 16:9 ושורטס 9:16 עם כתוביות."""
from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

from .media import has_audio, seek_input

log = logging.getLogger("clipbot.editor")


def _srt_time(t: float) -> str:
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02d}:{ms % 3600000 // 60000:02d}:{ms % 60000 // 1000:02d},{ms % 1000:03d}"


SUB_SCHEMA = {
    "type": "object",
    "properties": {"lines": {"type": "array", "items": {"type": "string"}}},
    "required": ["lines"],
    "additionalProperties": False,
}


def _fix_lines(lines: list[str], cfg: dict) -> list[str]:
    """Claude מתקן שגיאות כתיב/תמלול בכתוביות (אותו מספר שורות, אותו סדר)."""
    import os
    if not lines or not os.environ.get("ANTHROPIC_API_KEY") \
            or not cfg.get("editing", {}).get("fix_subtitles", True):
        return lines
    try:
        import anthropic
        names = ", ".join(s.get("display_name", s["slug"]) for s in cfg.get("streamers", []))
        numbered = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(lines))
        prompt = (
            "אלה כתוביות של קליף קצר מלייב של סטרימר ישראלי, שנוצרו מתמלול אוטומטי ויש בהן שגיאות.\n"
            "תקן שגיאות כתיב ומילים שתומללו לא נכון, לפי ההקשר של המשפט.\n"
            f"- החזר בדיוק {len(lines)} שורות, באותו סדר. כל שורה מתאימה לשורה המקורית שלה.\n"
            "- אל תוסיף ואל תמחק תוכן, אל תעביר מילים בין שורות, אל תוסיף סימני פיסוק מיותרים.\n"
            "- סלנג ודיבור יומיומי משאירים כמו שהם (רק בכתיב נכון). קללות משאירים.\n"
            "- מילים באנגלית שנאמרו (למשל שמות משחקים) כתוב באנגלית.\n"
            f"- שמות של סטרימרים שעשויים להופיע: {names}.\n\n{numbered}"
        )
        client = anthropic.Anthropic()
        resp = client.beta.messages.create(
            model=cfg.get("highlights", {}).get("claude_model", "claude-opus-5-5"),
            max_tokens=4000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": SUB_SCHEMA}},
            messages=[{"role": "user", "content": prompt}],
        )
        if resp.stop_reason in ("refusal", "max_tokens"):
            return lines
        import json as _json
        fixed = _json.loads(next(b.text for b in resp.content if b.type == "text"))["lines"]
        if len(fixed) != len(lines):
            log.warning("תיקון הכתוביות החזיר מספר שורות שונה – משאיר את המקור")
            return lines
        return [f.strip() or o for f, o in zip(fixed, lines)]
    except Exception as e:  # noqa: BLE001
        log.warning("תיקון כתוביות נכשל (%s) – משאיר את המקור", e)
        return lines


def _group_words(words: list[dict], max_words: int = 3, max_chars: int = 18, gap: float = 0.45):
    """מחלק מילים לשורות קצרות: עד 3 מילים, ושובר בכל הפסקה בדיבור."""
    groups, cur = [], []
    for w in words:
        text = w["word"].strip()
        if not text:
            continue
        if cur and (len(cur) >= max_words
                    or w["start"] - cur[-1]["end"] > gap
                    or len(" ".join(x["word"].strip() for x in cur + [w])) > max_chars):
            groups.append(cur)
            cur = []
        cur.append(w)
        if text[-1] in ".?!,":
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)
    return groups


def write_srt(segments: list[dict], start: float, end: float, out: Path, cfg: dict | None = None) -> bool:
    """כתוביות קצרות (עד 3 מילים) שמופיעות ונעלמות בדיוק עם הדיבור."""
    words = [w for s in segments for w in s.get("words", []) if start <= w["start"] < end]
    if not words:
        return False
    groups = _group_words(words)
    lines = [" ".join(w["word"].strip() for w in g) for g in groups]
    lines = _fix_lines(lines, cfg or {})
    entries = []
    for i, (g, text) in enumerate(zip(groups, lines)):
        a = g[0]["start"] - start
        # Whisper לפעמים "מותח" את המילה האחרונה על כל השקט שאחריה – מגבילים
        spoken = sum(min(w["end"] - w["start"], 0.8) for w in g)
        b = min(g[-1]["end"], g[0]["start"] + spoken + 0.25 * len(g) + 0.2) - start
        if i + 1 < len(groups):
            b = min(b, groups[i + 1][0]["start"] - start)
        b = min(max(b, a + 0.35), end - start)
        entries.append(f"{len(entries) + 1}\n{_srt_time(a)} --> {_srt_time(b)}\n{text}\n")
    out.write_text("\n".join(entries), encoding="utf-8")
    return True


def cut_long(video: Path, start: float, end: float, out: Path) -> Path:
    inp, vtrim, atrim = seek_input(video, start, end - start)
    fc = (f"[0:v]{vtrim},scale=1920:1080:force_original_aspect_ratio=decrease,"
          "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,fps=30[v]")
    amap = ["-map", "0:a?"]
    if has_audio(video):
        fc += f";[0:a]{atrim}[a]"
        amap = ["-map", "[a]"]
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error", *inp, "-filter_complex", fc, "-map", "[v]", *amap,
        "-c:v", "libx264", "-preset", "medium", "-crf", "20",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out),
    ], check=True)
    return out


def cut_short(video: Path, start: float, end: float, out: Path, segments: list[dict],
              cfg: dict) -> Path:
    """9:16: הווידאו המקורי במרכז, מעליו ומתחתיו גרסה מטושטשת שלו, וכתוביות גדולות."""
    vf = (
        "[0:v]{vtrim},split=2[bg][fg];"
        "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:2[bgb];"
        "[fg]scale=1080:-2[fgs];"
        "[bgb][fgs]overlay=(W-w)/2:(H-h)/2,fps=30"
    )
    srt = out.with_suffix(".srt")
    ecfg = cfg.get("editing", {})
    if ecfg.get("burn_subtitles_on_shorts", True) and write_srt(segments, start, end, srt, cfg):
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
    inp, vtrim, atrim = seek_input(video.resolve(), start, end - start)
    vf = vf.replace("{vtrim}", vtrim)
    amap = ["-map", "0:a?"]
    if has_audio(video):
        vf += f";[0:a]{atrim}[a]"
        amap = ["-map", "[a]"]
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error", *inp, "-filter_complex", vf, "-map", "[v]", *amap,
        "-c:v", "libx264", "-preset", "medium", "-crf", "21",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out.name,
    ], check=True, cwd=out.parent)
    return out
