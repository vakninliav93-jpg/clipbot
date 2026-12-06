"""חיתוך ועריכה עם ffmpeg: סרטון רגיל 16:9 ושורטס 9:16 עם כתוביות."""
from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

from .media import has_audio, seek_input, video_encoder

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
    """Claude מתקן שגיאות כתיב/תמלול בכתוביות. סרטון ארוך – במנות של 120 שורות (עם הקשר)."""
    if len(lines) <= 140:
        return _fix_batch(lines, cfg)
    out: list[str] = []
    for i in range(0, len(lines), 120):
        out += _fix_batch(lines[i:i + 120], cfg)
    return out


def _fix_batch(lines: list[str], cfg: dict) -> list[str]:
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
            "אלה כתוביות של קליף מלייב של סטרימר ישראלי, שנוצרו מתמלול אוטומטי ויש בהן שגיאות.\n"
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
            max_tokens=16000,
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
        *video_encoder(20),
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out),
    ], check=True)
    return out


def _ass_time(t: float) -> str:
    cs = int(round(max(0.0, t) * 100))
    return f"{cs // 360000:d}:{cs % 360000 // 6000:02d}:{cs % 6000 // 100:02d}.{cs % 100:02d}"


def write_ass(segments: list[dict], start: float, end: float, out: Path, cfg: dict,
              y: int, font_name: str, wide: bool = False) -> bool:
    """כתוביות "קריוקי" כמו בטיקטוק: 2–3 מילים גדולות, המילה שנאמרת עכשיו צהובה וקצת גדלה.
    wide=True – לסרטון ארוך לרוחב (1920x1080): עד 4 מילים בשורה, למטה במרכז."""
    words = [w for s in segments for w in s.get("words", []) if start <= w["start"] < end]
    if not words:
        return False
    groups = _group_words(words, max_words=4, max_chars=28) if wide else _group_words(words)
    lines = _fix_lines([" ".join(w["word"].strip() for w in g) for g in groups], cfg)
    ev = []
    for gi, (g, line) in enumerate(zip(groups, lines)):
        shown = line.split()
        per_word = len(shown) == len(g)          # אחרי תיקון כתיב – אם מספר המילים נשאר, מדגישים מילה-מילה
        g_end = min(g[-1]["end"] + 0.15, end) - start
        if gi + 1 < len(groups):
            g_end = min(g_end, groups[gi + 1][0]["start"] - start)
        if not per_word:
            ev.append((g[0]["start"] - start, max(g_end, g[0]["start"] - start + 0.4), line))
            continue
        for k, w in enumerate(g):
            a = w["start"] - start
            b = (g[k + 1]["start"] - start) if k + 1 < len(g) else g_end
            b = max(b, a + 0.12)
            txt = " ".join(r"{\c&H00D7FF&\fscx118\fscy118}" + x + r"{\r}" if j == k else x
                           for j, x in enumerate(shown))
            ev.append((a, b, txt))
    # Encoding -1 בסגנון: libass מזהה לבד ימין-לשמאל (עם 1 המילים בעברית יוצאות בסדר הפוך)
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {1920 if wide else 1080}
PlayResY: {1080 if wide else 1920}
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: K,{font_name},{80 if wide else 86},&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,1,0,0,0,100,100,0,0,1,{6 if wide else 7},4,5,40,40,0,-1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    cx = 960 if wide else 540
    rows = [f"Dialogue: 0,{_ass_time(a)},{_ass_time(b)},K,,0,0,0,,{{\\pos({cx},{y})}}{t}" for a, b, t in ev]
    out.write_text(head + "\n".join(rows) + "\n", encoding="utf-8-sig")
    return True


def subtitle_font(cfg: dict, folder: Path) -> tuple[str, str]:
    """מעתיק את הפונט לתיקייה יחסית _fonts (נתיב עם C: שובר את הפילטר של ffmpeg בווינדוס).
    מחזיר (תוספת לפילטר, שם הפונט)."""
    font = Path(cfg.get("editing", {}).get("font_file") or Path(__file__).parent / "fonts" / "Rubik.ttf")
    if not font.exists():
        return "", "DejaVu Sans"
    local = folder / "_fonts"
    local.mkdir(exist_ok=True)
    if not (local / font.name).exists():
        shutil.copy(font, local / font.name)
    return ":fontsdir='_fonts'", font.stem.split("-")[0].split("[")[0]


def long_subs(cfg: dict) -> bool:
    return bool(cfg.get("editing", {}).get("subtitles_on_long", True))


def _video_size(video: Path) -> tuple[int, int]:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height", "-of", "csv=p=0", str(video)], capture_output=True, text=True)
    try:
        w, h = (int(x) for x in r.stdout.strip().split(",")[:2])
        return w, h
    except ValueError:
        return 1920, 1080


def _even(x: float) -> int:
    return max(2, int(x) // 2 * 2)


def _fit_box(cx: float, cy: float, w: float, h: float, W: int, H: int) -> tuple[int, int, int, int]:
    """מלבן בגודל w×h סביב (cx,cy), שלא יוצא מהמסך."""
    w, h = min(w, W), min(h, H)
    x = min(max(cx - w / 2, 0), W - w)
    y = min(max(cy - h / 2, 0), H - h)
    return _even(w), _even(h), _even(x), _even(y)


def _punch(t: float) -> str:
    """זום קטן ומהיר ברגע הכי חזק (נכנס ב-0.2 שנ', נשאר שנייה, יוצא לאט)."""
    T = f"{t:.2f}"
    return (f"if(between(t,{T},{T}+0.2),(t-{T})/0.2,if(between(t,{T}+0.2,{T}+1.3),1,"
            f"if(between(t,{T}+1.3,{T}+1.8),1-(t-{T}-1.3)/0.5,0)))")


def cut_short(video: Path, start: float, end: float, out: Path, segments: list[dict],
              cfg: dict, cam: dict | None = None, punch_at: float | None = None) -> Path:
    """9:16 בסגנון ערוצי הקליפים הגדולים.

    - יש מצלמה קטנה של הסטרימר: המצלמה למעלה, המשחק/המסך למטה, הכתוביות על התפר.
    - המצלמה תופסת את רוב המסך (Just Chatting): חיתוך לאורך סביב הפרצוף.
    - לא נמצאה מצלמה: הווידאו במרכז עם רקע מטושטש.
    בכל המצבים: זום קטן ברגע הכי רועש, וכתוביות שקופצות מילה-מילה.
    """
    W, H = _video_size(video)
    Z = "1"
    if punch_at is not None and 1.5 < punch_at < end - start - 1:
        Z = f"(1+0.14*{_punch(punch_at)})"
    box = (cam or {}).get("box")
    sub_y = 1180
    if box:
        x0, y0, x1, y1 = box[0] * W, box[1] * H, box[2] * W, box[3] * H
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        cam_area = (x1 - x0) * (y1 - y0) / (W * H)
    if box and cam_area < 0.30:
        TOP, BOT = 760, 1160
        ch_ = (y1 - y0) * 1.05                     # ראש וכתפיים
        cw, ch, cxo, cyo = _fit_box(cx, cy, ch_ * 1080 / TOP, ch_, W, H)
        # המשחק: החלק הכי גדול של המסך, בלי המצלמה
        gh = H
        gw = min(W, gh * 1080 / BOT)
        gcx = W / 2 if not (cx < W * 0.3 or cx > W * 0.7) else (W - gw / 2 if cx < W / 2 else gw / 2)
        gw_, gh_, gx, gy = _fit_box(gcx, H / 2, gw, gh, W, H)
        vf = ("[0:v]{vtrim},split=2[c][g];"
              f"[c]crop={cw}:{ch}:{cxo}:{cyo},scale=w='1080*{Z}':h='{TOP}*{Z}':eval=frame,"
              f"crop=1080:{TOP},setsar=1[top];"
              f"[g]crop={gw_}:{gh_}:{gx}:{gy},scale=1080:{BOT},setsar=1[bot];"
              "[top][bot]vstack=inputs=2,drawbox=x=0:y=" + str(TOP - 4) + ":w=1080:h=8:color=black@0.9:t=fill,fps=30")
        sub_y = TOP + 120
        layout = "מצלמה למעלה + משחק למטה"
    elif box:
        cw, ch, cxo, cyo = _fit_box(cx, cy + (y1 - y0) * 0.15, H * 9 / 16, H, W, H)
        vf = ("[0:v]{vtrim},"
              f"crop={cw}:{ch}:{cxo}:{cyo},scale=w='1080*{Z}':h='1920*{Z}':eval=frame,"
              "crop=1080:1920,setsar=1,fps=30")
        sub_y = 1350
        layout = "חיתוך לאורך סביב הסטרימר"
    else:
        vf = (
            "[0:v]{vtrim},split=2[bg][fg];"
            "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:2[bgb];"
            f"[fg]scale=w='1080*1.2*{Z}':h=-2:eval=frame,crop=1080:ih[fgs];"
            "[bgb][fgs]overlay=(W-w)/2:(H-h)/2,fps=30"
        )
        sub_y = 1450
        layout = "רקע מטושטש"
    ecfg = cfg.get("editing", {})
    if ecfg.get("burn_subtitles_on_shorts", True):
        # מעתיקים את הפונט לתיקייה יחסית (נתיב עם C: שובר את הפילטר של ffmpeg בווינדוס)
        font = Path(ecfg.get("font_file") or Path(__file__).parent / "fonts" / "Rubik.ttf")
        fonts_dir, font_name = "", "DejaVu Sans"
        if font.exists():
            local = out.parent / "_fonts"
            local.mkdir(exist_ok=True)
            if not (local / font.name).exists():
                shutil.copy(font, local / font.name)
            fonts_dir, font_name = ":fontsdir='_fonts'", font.stem.split("-")[0].split("[")[0]
        ass = out.with_suffix(".ass")
        if write_ass(segments, start, end, ass, cfg, sub_y, font_name):
            vf += f"[v0];[v0]subtitles='{ass.name}'{fonts_dir}"
    vf += "[v]"
    inp, vtrim, atrim = seek_input(video.resolve(), start, end - start)
    vf = vf.replace("{vtrim}", vtrim)
    amap = ["-map", "0:a?"]
    if has_audio(video):
        vf += f";[0:a]{atrim}[a]"
        amap = ["-map", "[a]"]
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error", *inp, "-filter_complex", vf, "-map", "[v]", *amap,
        *video_encoder(21),
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out.name,
    ], check=True, cwd=out.parent)
    log.info("📱 שורט: %s%s", layout, ", זום ברגע השיא" if Z != "1" else "")
    return out
