"""סטודיו טאמבניילים: עורך AI שמדברים איתו ("תגדיל את הטקסט", "פרצוף יותר מופתע", "רקע מהרגע שהוא צועק").

איך זה עובד:
- פעם אחת לכל קליף מכינים "חומרים": 5 תמונות גזורות של הסטרימר (הבעות שונות) + 10 פריימים מהקליף.
- הטאמבנייל מתואר כ"מתכון" (spec): איזו תמונה, איזה רקע, טקסט, צבעים, גדלים, צד, עיגול/חץ...
- Claude רואה את הטאמבנייל הנוכחי, איך הוא נראה בגודל של טלפון, את כל החומרים ואת מה שביקשת,
  ומחזיר מתכון חדש (ואם הבקשה פתוחה – עד 2 גרסאות נוספות). הציור עצמו נעשה כאן, מקומית, בחינם.
- כל גרסה נשמרת; "השתמש בזה" מחליף את הטאמבנייל של הקליף (וגם ביוטיוב אם כבר עלה).
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import math
import os
import threading
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

from . import thumbnail as T

log = logging.getLogger("clipbot.studio")
W, H = T.W, T.H
jobs: dict[str, str] = {}          # cid -> "working" / "error: ..."
_lock = threading.Lock()

SPEC_DEFAULT = {
    "layout": "face", "shot": 0, "bg_frame": 0, "bg_ai_prompt": "", "ai_design": "",
    "text_top": "", "text_main": "", "text_side": "right", "text_vpos": "bottom", "text_size": 1.0,
    "band": True, "band_color": "#E1121C", "main_color": "#FFD600", "top_color": "#FFFFFF",
    "accent": "#FFD600", "rim_color": "#FFFFFF", "face_side": "left", "face_size": 1.0,
    "bg_blur": 2.5, "bg_brightness": 1.0, "bg_saturation": 1.6, "badge": True, "logo": True,
    "circle": {"on": False, "x": 0.5, "y": 0.5, "r": 0.12}, "arrow": {"on": False, "x": 0.5, "y": 0.5},
}

_SPEC_SCHEMA = {
    "type": "object",
    "properties": {
        "layout": {"type": "string", "enum": ["face", "screen", "ai_full"]},
        "shot": {"type": "integer"}, "bg_frame": {"type": "integer"},
        "bg_ai_prompt": {"type": "string"}, "ai_design": {"type": "string"},
        "text_top": {"type": "string"}, "text_main": {"type": "string"},
        "text_side": {"type": "string", "enum": ["right", "left"]},
        "text_vpos": {"type": "string", "enum": ["bottom", "top"]},
        "text_size": {"type": "number"}, "band": {"type": "boolean"},
        "band_color": {"type": "string"}, "main_color": {"type": "string"}, "top_color": {"type": "string"},
        "accent": {"type": "string"}, "rim_color": {"type": "string"},
        "face_side": {"type": "string", "enum": ["left", "right"]}, "face_size": {"type": "number"},
        "bg_blur": {"type": "number"}, "bg_brightness": {"type": "number"}, "bg_saturation": {"type": "number"},
        "badge": {"type": "boolean"}, "logo": {"type": "boolean"},
        "circle": {"type": "object", "properties": {"on": {"type": "boolean"}, "x": {"type": "number"},
                                                     "y": {"type": "number"}, "r": {"type": "number"}},
                   "required": ["on", "x", "y", "r"], "additionalProperties": False},
        "arrow": {"type": "object", "properties": {"on": {"type": "boolean"}, "x": {"type": "number"},
                                                    "y": {"type": "number"}},
                  "required": ["on", "x", "y"], "additionalProperties": False},
    },
    "required": list(SPEC_DEFAULT),
    "additionalProperties": False,
}

SCHEMA = {
    "type": "object",
    "properties": {
        "reply": {"type": "string"},
        "versions": {"type": "array", "items": {
            "type": "object",
            "properties": {"label": {"type": "string"}, "spec": _SPEC_SCHEMA},
            "required": ["label", "spec"], "additionalProperties": False}},
    },
    "required": ["reply", "versions"],
    "additionalProperties": False,
}

PROMPT = """אתה מעצב טאמבניילים ליוטיוב ברמה של הערוצים הכי גדולים, ועובד בצ'אט עם בעל ערוץ קליפים ישראלי
(קליפים מסטרימרים ב-Kick). הוא מבקש שינויים בעברית פשוטה, ואתה מבצע אותם דרך "מתכון" (spec) שמנוע הציור מבין.

מה יש במתכון:
- layout: face = הסטרימר גזור וגדול + רקע מהלייב | screen = רק מה שהיה על המסך, בלי פרצוף |
  ai_full = ציור AI מלא של כל התמונה (רק אם יש מפתח תמונות: {img_key}; עולה ~6 סנט, איטי – רק כשמבקשים במפורש
  "תצייר"/"משהו יותר מטורף" ויש מפתח).
- shot: מספר תמונת הסטרימר (מהרשימה המצורפת "תמונות הסטרימר"). תבחר לפי ההבעה שהוא מבקש.
- bg_frame: מספר הפריים לרקע (מהרשימה "פריימים מהקליף", עם השנייה בקליף).
- bg_ai_prompt: באנגלית – רקע מצויר ב-AI (רק עם מפתח; אחרת ""). ai_design: באנגלית – עיצוב לציור המלא (ל-ai_full).
- text_top: שורה קטנה (0–2 מילים, יכול להיות ""). text_main: המילים הגדולות (1–3 מילים). סה"כ עד 4 מילים.
- text_side: right/left. text_vpos: bottom/top. text_size: 0.6–1.4 (1 = רגיל).
- band: פס צבעוני משופע מאחורי הטקסט הגדול. band_color/main_color/top_color: צבעי hex.
- accent: צבע ההילה מאחורי הסטרימר. rim_color: צבע קו האור מסביב לסטרימר.
- face_side: left/right (בדרך כלל בצד ההפוך לטקסט). face_size: 0.7–1.5.
- bg_blur: 0–12. bg_brightness: 0.4–1.4. bg_saturation: 0.5–2.2.
- badge: תג עם שם הסטרימר בפינה. logo: לוגו הערוץ הקטן בפינה.
- circle: עיגול אדום על משהו חשוב (x,y = מרכז, 0–1 מהשמאל/למעלה; r = רדיוס ביחס לגובה). arrow: חץ אדום שמצביע ל-x,y.

כללי זהב של טאמבניילים ביוטיוב (תפעל לפיהם גם כשלא ביקשו):
- נראה טוב קטן: רוב הצופים רואים אותו בגודל של בול דואר בטלפון. פנים גדולות, רגש חזק, מעט מילים, ניגודיות.
- 3 אלמנטים לכל היותר: פרצוף + טקסט קצר + דבר אחד מהסיפור. לא להעמיס.
- הטקסט משלים את הכותרת ולא חוזר עליה.
- הפינה הימנית-תחתונה מוסתרת ע"י משך הסרטון ביוטיוב – לא לשים שם משהו חשוב (המנוע כבר משאיר מרווח).
- צבעים חמים ורוויים (צהוב/אדום/כתום) קופצים בפיד הכהה והבהיר של יוטיוב. רקע עמוס → יותר טשטוש.
- נאמן לסרטון: לא להבטיח משהו שלא קורה בו.

איך לעבוד:
- תבצע בדיוק מה שביקש. אם הבקשה ברורה ("תגדיל את הטקסט") – גרסה אחת. אם היא פתוחה ("תעשה יותר טוב",
  "לא אוהב", "תן רעיונות") – 2–3 גרסאות שונות באמת (פרצוף/רקע/טקסט/צבע אחרים), כל אחת עם label קצר.
- מתחילים מהמתכון של הגרסה הנוכחית ומשנים רק מה שצריך (חוץ מגרסאות "רעיון חדש").
- reply: תשובה קצרה וחמה בעברית פשוטה (1–3 משפטים): מה שינית ולמה, ואם יש לך טיפ שישפר קליקים – תגיד.
  אם ביקש משהו שאי אפשר (למשל להוסיף אדם שלא בקליף) – תגיד בכנות ותציע חלופה."""


# ---------- חומרים (תמונות הסטרימר + פריימים) ----------

def studio_dir(cfg: dict, folder: str, i: int) -> Path:
    return Path(cfg["paths"]["output"]) / folder / f"studio_{i}"


def _src(c: dict) -> tuple[Path, float, float]:
    src, a, b = Path(c.get("source") or ""), float(c["start_sec"]), float(c["end_sec"])
    if not src.is_file():
        from .media import duration
        src = Path(c.get("file") or "")
        if not src.is_file():
            raise RuntimeError("קובץ הקליף לא נמצא במחשב")
        a, b = 0.0, duration(src)
    return src, a, b


def prepare(c: dict, folder: str, i: int, cfg: dict) -> dict:
    sd = studio_dir(cfg, folder, i)
    af = sd / "assets.json"
    if af.exists():
        return json.loads(af.read_text(encoding="utf-8"))
    sd.mkdir(parents=True, exist_ok=True)
    from . import faces
    video, a, b = _src(c)
    work = Path(cfg["paths"]["work"]) / folder
    import tempfile
    frames = []
    with tempfile.TemporaryDirectory() as td:
        n = 10
        for k in range(n):
            t = a + (b - a) * (k + 0.5) / n
            p = Path(td) / f"{k}.jpg"
            import subprocess
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", str(video),
                            "-frames:v", "1", "-q:v", "2", str(p)], check=False)
            if p.exists():
                out = sd / f"frame_{len(frames)}.jpg"
                Image.open(p).convert("RGB").save(out, quality=92)
                frames.append({"file": out.name, "sec": round(t - a, 1)})
        shots: list[tuple] = []
        try:
            ref = faces.reference(c.get("slug"), cfg) if c.get("slug") else None
            if ref is None:
                ref = faces.auto_reference(video, work)
            if ref is not None:
                shots = faces.shots_of(video, a, b, ref)[:5]
        except Exception as e:  # noqa: BLE001
            log.debug("studio shots: %s", e)
        if not shots:
            try:
                cam = faces.find_cam(video, work)
                if cam:
                    shots = [(s, None) for s in faces.streamer_shots(video, a, b, cam)[:5]]
            except Exception as e:  # noqa: BLE001
                log.debug("studio cam: %s", e)
        if not shots:
            try:
                shots = T._any_face_shots([sd / f["file"] for f in frames])[:5]
            except Exception as e:  # noqa: BLE001
                log.debug("studio any face: %s", e)
    people = []
    for k, (shot, fc) in enumerate(shots):
        try:
            big = T._enhance_small(shot)
            if fc is not None:
                s = big.height / shot.height
                pp = T._cutout_at(big, tuple(v * s for v in fc))
            else:
                pp = T._cutout(big)
            if pp is None:
                continue
            pp = T._frame_person(pp)
            name = f"shot_{len(people)}"
            pp.save(sd / f"{name}.png")
            shot.convert("RGB").save(sd / f"{name}_raw.jpg", quality=90)
            people.append({"file": f"{name}.png", "raw": f"{name}_raw.jpg", "face": pp.info.get("face")})
        except Exception as e:  # noqa: BLE001
            log.debug("studio cutout %d: %s", k, e)
    cam = None
    try:
        cam = (faces.find_cam(video, work) or {}).get("box")
    except Exception:  # noqa: BLE001
        pass
    assets = {"frames": frames, "shots": people, "cam": cam}
    af.write_text(json.dumps(assets, ensure_ascii=False), encoding="utf-8")
    log.info("🎨 סטודיו: הכנתי %d תמונות של הסטרימר ו-%d פריימים", len(people), len(frames))
    return assets


def _person(sd: Path, assets: dict, k: int, cfg: dict) -> Image.Image | None:
    if not assets["shots"]:
        return None
    s = assets["shots"][max(0, min(k, len(assets["shots"]) - 1))]
    clean = sd / s["file"].replace(".png", "_clean.png")
    if clean.exists():
        im = Image.open(clean)
    else:
        im = Image.open(sd / s["file"])
        im.info["face"] = tuple(s["face"]) if s.get("face") else None
        try:   # מנקה חפצים מול הסטרימר (מיקרופון וכו') – פעם אחת לכל תמונה
            im2 = T._ai_clean(im, cfg)
            im2.save(clean)
            im = Image.open(clean)
        except Exception as e:  # noqa: BLE001
            log.debug("studio clean: %s", e)
    im = im.convert("RGBA")
    im.info["face"] = tuple(s["face"]) if s.get("face") else None
    return im


# ---------- ציור לפי מתכון ----------

def _hx(c: str, default: str = "#FFFFFF") -> tuple:
    try:
        c = (c or default).lstrip("#")
        return tuple(int(c[k:k + 2], 16) for k in (0, 2, 4))
    except ValueError:
        return _hx(default)


def _clamp(v, lo, hi, d):
    try:
        return max(lo, min(hi, float(v)))
    except (TypeError, ValueError):
        return d


def norm(spec: dict) -> dict:
    s = {**SPEC_DEFAULT, **{k: v for k, v in (spec or {}).items() if k in SPEC_DEFAULT}}
    s["text_size"] = _clamp(s["text_size"], 0.5, 1.5, 1.0)
    s["face_size"] = _clamp(s["face_size"], 0.6, 1.6, 1.0)
    s["bg_blur"] = _clamp(s["bg_blur"], 0, 14, 2.5)
    s["bg_brightness"] = _clamp(s["bg_brightness"], 0.3, 1.5, 1.0)
    s["bg_saturation"] = _clamp(s["bg_saturation"], 0.3, 2.4, 1.6)
    return s


def _bg_ai(sd: Path, prompt: str, cfg: dict) -> Image.Image | None:
    if not prompt or not cfg.get("thumbnail", {}).get("image_api_key"):
        return None
    f = sd / f"aibg_{hashlib.md5(prompt.encode()).hexdigest()[:10]}.jpg"
    if f.exists():
        return Image.open(f).convert("RGB")
    im = T._generated_bg(prompt, cfg)
    if im is not None:
        im.save(f, quality=92)
    return im


def render(spec: dict, assets: dict, sd: Path, cfg: dict, badge: str | None) -> Image.Image:
    s = norm(spec)
    frames = assets["frames"]
    if not frames:
        raise RuntimeError("אין פריימים מהקליף")
    frame = Image.open(sd / frames[max(0, min(int(s["bg_frame"]), len(frames) - 1))]["file"]).convert("RGB")
    person = _person(sd, assets, int(s["shot"]), cfg) if s["layout"] != "screen" else None
    layout = s["layout"] if (person is not None or s["layout"] == "screen") else "screen"
    acc = _hx(s["accent"], "#FFD600")

    full = None
    if layout == "ai_full" and s["ai_design"] and assets["shots"]:
        key = f"aifull_{hashlib.md5((s['ai_design'] + str(s['shot'])).encode()).hexdigest()[:10]}.jpg"
        if (sd / key).exists():
            full = Image.open(sd / key).convert("RGB")
        else:
            raw = Image.open(sd / assets["shots"][max(0, min(int(s["shot"]), len(assets["shots"]) - 1))]["raw"])
            full = T._ai_full_bg(raw, frame, s["ai_design"], cfg)
            if full is not None:
                full.save(sd / key, quality=93)
    if full is not None:
        bg = full.convert("RGBA")
    else:
        if layout == "ai_full":
            layout = "face" if person is not None else "screen"
        base = _bg_ai(sd, s["bg_ai_prompt"], cfg)
        if base is None:
            base = T._cover(_without_cam(frame, assets.get("cam")) if layout == "face" else frame)
        else:
            base = T._cover(base)
        bg = ImageEnhance.Color(base).enhance(s["bg_saturation"])
        bg = ImageEnhance.Contrast(bg).enhance(1.15)
        bg = ImageEnhance.Brightness(bg).enhance(s["bg_brightness"])
        if s["bg_blur"] > 0.2:
            bg = bg.filter(ImageFilter.GaussianBlur(s["bg_blur"]))
        if layout == "face":
            cx = int(W * (0.33 if s["face_side"] == "left" else 0.67))
            glow = Image.new("L", (W, H), 0)
            ImageDraw.Draw(glow).ellipse([cx - 420, int(H * 0.4) - 380, cx + 420, int(H * 0.4) + 380], fill=150)
            bg = Image.composite(Image.new("RGB", (W, H), acc), bg, glow.filter(ImageFilter.GaussianBlur(120)))
        vign = Image.radial_gradient("L").resize((W, H)).point(lambda v: max(0, int((v - 110) * 1.3)))
        bg = Image.composite(Image.new("RGB", (W, H), (0, 0, 0)), bg, vign).convert("RGBA")
        if layout == "face" and person is not None:
            _place_person(bg, person, s)
    _extras(bg, s)
    out = _text(bg, s, cfg)
    if s["logo"]:
        try:
            from .intro import channel_logo
            lg = channel_logo(cfg)
            if lg is not None:
                lg = lg.convert("RGBA")
                lg.thumbnail((92, 92))
                m = Image.new("L", lg.size, 0)
                ImageDraw.Draw(m).ellipse([0, 0, lg.width - 1, lg.height - 1], fill=235)
                lx = 22 if s["text_side"] == "right" else W - lg.width - 22
                out.paste(lg, (lx, H - lg.height - 22), m)
        except Exception:  # noqa: BLE001
            pass
    if s["badge"] and badge:
        T._badge(out, badge, cfg, s["accent"], left=s["text_side"] == "left" and s["text_vpos"] == "bottom")
    return out


def _without_cam(frame: Image.Image, cam) -> Image.Image:
    """הרקע בלי חלון המצלמה – שהסטרימר לא יופיע פעמיים (הצד הגדול שבלי המצלמה)."""
    if not cam:
        return frame
    x0, y0, x1, y1 = (int(v * (frame.width if k % 2 == 0 else frame.height)) for k, v in enumerate(cam))
    cand = [(0, 0, x0, frame.height), (x1, 0, frame.width, frame.height),
            (0, 0, frame.width, y0), (0, y1, frame.width, frame.height)]
    best = max(cand, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]) if b[2] - b[0] > 200 and b[3] - b[1] > 150 else 0)
    if (best[2] - best[0]) * (best[3] - best[1]) > frame.width * frame.height * 0.3:
        return frame.crop(best)
    return frame


def _place_person(bg: Image.Image, person: Image.Image, s: dict) -> None:
    face = person.info.get("face")
    scale = H * 1.08 / person.height
    if face:
        scale = max(scale, H * 0.34 / face[3])
        scale = min(scale, H * 1.6 / person.height)
    scale *= s["face_size"]
    p = T._pop(person).resize((max(1, int(person.width * scale)), max(1, int(person.height * scale))), Image.LANCZOS)
    p = ImageEnhance.Brightness(p).enhance(1.08)
    side = 0.30 if s["face_side"] == "left" else 0.70
    if face:
        fx, fy = (face[0] + face[2] / 2) * scale, face[1] * scale
        px, py = int(W * side - fx), int(H * 0.30 - fy)
    else:
        px, py = int(W * side - p.width / 2), H - p.height
    py = max(py, H - p.height)
    if s["face_side"] == "left":
        px = max(min(px, W // 2 - p.width // 3), -p.width // 3)
    else:
        px = min(max(px, W // 2 - p.width * 2 // 3), W - p.width * 2 // 3)
    a = p.getchannel("A")
    rim = a.filter(ImageFilter.MaxFilter(9)).filter(ImageFilter.GaussianBlur(10))
    shadow = a.filter(ImageFilter.GaussianBlur(25))
    bg.paste(Image.new("RGBA", p.size, (0, 0, 0, 255)), (px + 20, py + 10), shadow.point(lambda v: v * 0.7))
    bg.paste(Image.new("RGBA", p.size, _hx(s["rim_color"]) + (255,)), (px, py), rim.point(lambda v: v * 0.6))
    bg.alpha_composite(p, (px, py))


def _extras(bg: Image.Image, s: dict) -> None:
    red, d = (235, 20, 30, 255), ImageDraw.Draw(bg)
    c = s.get("circle") or {}
    if c.get("on"):
        x, y, r = _clamp(c["x"], 0, 1, .5) * W, _clamp(c["y"], 0, 1, .5) * H, _clamp(c["r"], .03, .4, .12) * H
        d.ellipse([x - r - 4, y - r - 4, x + r + 4, y + r + 4], outline=(0, 0, 0, 255), width=22)
        d.ellipse([x - r, y - r, x + r, y + r], outline=red, width=14)
    a = s.get("arrow") or {}
    if a.get("on"):
        x, y = _clamp(a["x"], 0, 1, .5) * W, _clamp(a["y"], 0, 1, .5) * H
        dx = -1 if x > W / 2 else 1          # החץ מגיע מהצד הפנוי
        dy = -1 if y > H / 2 else 1
        L = 190
        sx, sy = x + dx * L * 0.8, y + dy * L * 0.6
        ang = math.atan2(y - sy, x - sx)
        tip = (x - math.cos(ang) * 10, y - math.sin(ang) * 10)
        hl, hw = 70, 52
        bx, by = tip[0] - math.cos(ang) * hl, tip[1] - math.sin(ang) * hl
        head = [tip, (bx + math.sin(ang) * hw, by - math.cos(ang) * hw), (bx - math.sin(ang) * hw, by + math.cos(ang) * hw)]
        d.line([(sx, sy), (bx, by)], fill=(0, 0, 0, 255), width=38)
        d.polygon(head, fill=(0, 0, 0, 255))
        d.line([(sx, sy), (bx, by)], fill=red, width=26)
        d.polygon([(tip[0] - math.cos(ang) * 6, tip[1] - math.sin(ang) * 6)] + head[1:], fill=red)


def _text(bg: Image.Image, s: dict, cfg: dict) -> Image.Image:
    """שורה קטנה + מילים גדולות על פס משופע. מרווח מהפינה הימנית-תחתונה (שם יוטיוב שם את משך הסרטון)."""
    bg = bg.convert("RGBA")
    top, main = (s["text_top"] or "").strip(), (s["text_main"] or "").strip()
    if not main and top:
        top, main = "", top
    if not main:
        return bg.convert("RGB")
    d = ImageDraw.Draw(bg)
    right_side = s["text_side"] == "right"
    edge = W - 34 if right_side else 34
    max_w = int(W * 0.56)
    mf = T._fit_font(d, main, cfg, max_w - 60, int(200 * s["text_size"]), 50)
    ms = mf.size
    sw = max(6, ms // 9)
    mb = d.textbbox((0, 0), T._rtl(main), font=mf, stroke_width=sw)
    mw, mh = mb[2] - mb[0], mb[3] - mb[1]
    if s["text_vpos"] == "bottom":
        by1 = H - (78 if right_side else 44)      # יוטיוב מכסה את הפינה הימנית-תחתונה
        by0 = by1 - mh - 34
    else:
        tf_h = int(ms * 0.72) + 20 if top else 0
        by0 = 40 + tf_h + (90 if s["badge"] else 0)
        by1 = by0 + mh + 34
    x1 = edge if right_side else edge + mw + 50
    x0 = x1 - mw - 50
    angle = -3 if right_side else 3
    cx = (x0 + x1) // 2
    if s["band"]:
        band = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(band).polygon([(x0 + 40, by0 + 4), (x1 + 14, by0 - 10), (x1 - 10, by1 + 8), (x0 - 6, by1)],
                                     fill=_hx(s["band_color"], "#E1121C") + (255,), outline=(0, 0, 0, 255))
        band = band.rotate(angle, resample=Image.BICUBIC, center=(cx, (by0 + by1) // 2))
        bsh = band.getchannel("A").filter(ImageFilter.GaussianBlur(12))
        bg.paste(Image.new("RGBA", (W, H), (0, 0, 0, 255)), (8, 12), bsh.point(lambda v: v * 0.6))
        bg.alpha_composite(band)
    tl = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    td = ImageDraw.Draw(tl)
    tx = x0 + 25 - mb[0]
    ty = by0 + (by1 - by0 - mh) // 2 - mb[1]
    td.text((tx, ty), T._rtl(main), font=mf, fill=_hx(s["main_color"], "#FFD600"), stroke_width=sw, stroke_fill="black")
    if top:
        tf = T._fit_font(d, top, cfg, max_w - 40, int(ms * 0.72), 44)
        tsw = max(5, tf.size // 9)
        tb = td.textbbox((0, 0), T._rtl(top), font=tf, stroke_width=tsw)
        tw = tb[2] - tb[0]
        tx2 = (x1 - 40 - tw - tb[0]) if right_side else (x0 + 40 - tb[0])
        td.text((tx2, by0 - (tb[3] - tb[1]) - 6 - tb[1]), T._rtl(top), font=tf,
                fill=_hx(s["top_color"]), stroke_width=tsw, stroke_fill="black")
    tl = tl.rotate(angle, resample=Image.BICUBIC, center=(cx, (by0 + by1) // 2))
    tsh = tl.getchannel("A").filter(ImageFilter.GaussianBlur(6))
    bg.paste(Image.new("RGBA", (W, H), (0, 0, 0, 255)), (6, 9), tsh.point(lambda v: v * 0.8))
    bg.alpha_composite(tl)
    return bg.convert("RGB")


# ---------- שיחה ----------

def _load(sd: Path) -> dict:
    try:
        return json.loads((sd / "session.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"messages": [], "versions": [], "current": None}


def _save(sd: Path, sess: dict) -> None:
    sd.mkdir(parents=True, exist_ok=True)
    tmp = sd / "session.tmp"
    tmp.write_text(json.dumps(sess, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(sd / "session.json")


def session(cfg: dict, folder: str, i: int) -> dict:
    return _load(studio_dir(cfg, folder, i))


def _initial_spec(c: dict, assets: dict) -> dict:
    top, main = T._two_lines(c.get("thumbnail_text") or c.get("title", ""))
    return norm({"layout": "face" if assets["shots"] else "screen", "text_top": top, "text_main": main})


def _b64(im: Image.Image, size=(640, 360), q=85) -> dict:
    im = im.copy()
    im.thumbnail(size)
    buf = io.BytesIO()
    im.convert("RGB").save(buf, "JPEG", quality=q)
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.b64encode(buf.getvalue()).decode()}}


def _sheet(paths: list[Path], labels: list[str], cell=(256, 144)) -> Image.Image:
    cols = min(5, max(1, len(paths)))
    rows = (len(paths) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * (cell[0] + 8) + 8, rows * (cell[1] + 34) + 8), (20, 20, 24))
    d = ImageDraw.Draw(sheet)
    for k, (p, lab) in enumerate(zip(paths, labels)):
        im = Image.open(p).convert("RGBA")
        bgc = Image.new("RGBA", im.size, (60, 60, 70, 255))
        bgc.alpha_composite(im)
        im = bgc.convert("RGB")
        im.thumbnail(cell)
        x, y = 8 + (k % cols) * (cell[0] + 8), 8 + (k // cols) * (cell[1] + 34)
        sheet.paste(im, (x + (cell[0] - im.width) // 2, y))
        d.text((x + 4, y + cell[1] + 6), lab, fill=(255, 255, 0))
    return sheet


def chat(c: dict, folder: str, i: int, message: str, cfg: dict) -> None:
    """מריץ צעד אחד בשיחה (ברקע). אם message ריק – פתיחה: ביקורת + הצעות."""
    cid = f"{folder}/{i}"
    sd = studio_dir(cfg, folder, i)
    try:
        with T._THUMB_LOCK:
            assets = prepare(c, folder, i, cfg)
        sess = _load(sd)
        if message:
            sess["messages"].append({"role": "user", "text": message, "t": time.time()})
            _save(sd, sess)
        cur = next((v for v in sess["versions"] if v["n"] == sess.get("current")), None)
        cur_spec = norm(cur["spec"]) if cur and cur.get("spec") else _initial_spec(c, assets)
        if cur:
            cur_img = Image.open(sd / cur["file"])
        else:
            tp = Path(c.get("thumbnail") or "")
            cur_img = Image.open(tp) if tp.is_file() else render(cur_spec, assets, sd, cfg, c.get("streamer"))
        content: list = [{"type": "text", "text": f"הסרטון: \"{c.get('title', '')}\" ({'שורט' if c.get('kind') == 'short' else 'סרטון ארוך'})\n"
                                                  f"מה קורה בו: {c.get('activity') or c.get('description', '')}"},
                         {"type": "text", "text": "הטאמבנייל הנוכחי:"}, _b64(cur_img)]
        phone = cur_img.copy().resize((168, 94), Image.LANCZOS)
        content += [{"type": "text", "text": "ככה הוא נראה בטלפון (בגודל אמיתי):"}, _b64(phone, (168, 94), 92)]
        if assets["shots"]:
            content += [{"type": "text", "text": "תמונות הסטרימר (shot):"},
                        _b64(_sheet([sd / x["file"] for x in assets["shots"]],
                                    [f"shot {k}" for k in range(len(assets['shots']))]), (1280, 720))]
        content += [{"type": "text", "text": "פריימים מהקליף (bg_frame):"},
                    _b64(_sheet([sd / x["file"] for x in assets["frames"]],
                                [f"frame {k} ({x['sec']}s)" for k, x in enumerate(assets["frames"])]), (1280, 900))]
        past = sess["messages"][:-1] if message else sess["messages"]   # הבקשה החדשה מופיעה בנפרד
        hist = "\n".join(f"{'הוא' if m['role'] == 'user' else 'אתה'}: {m['text']}" for m in past[-12:])
        content.append({"type": "text", "text":
                        f"המתכון של הגרסה הנוכחית:\n{json.dumps(cur_spec, ensure_ascii=False)}\n\n"
                        f"השיחה עד עכשיו:\n{hist or '(אין)'}\n\n" +
                        (f"הבקשה החדשה: {message}" if message else
                         "זו הפתיחה: הוא עוד לא ביקש כלום. תסתכל על הטאמבנייל הנוכחי, תגיד במשפט מה הכי היה משפר "
                         "אותו, ותציע 2 גרסאות משופרות שונות.")})
        from .highlights import _ask
        system = PROMPT.format(img_key="יש" if cfg.get("thumbnail", {}).get("image_api_key") else "אין")
        res = _ask(cfg, system, content, SCHEMA, effort="medium", max_tokens=12000)
        made = []
        for v in res["versions"][:3]:
            try:
                img = render(v["spec"], assets, sd, cfg, c.get("streamer"))
            except Exception as e:  # noqa: BLE001
                log.warning("סטודיו: ציור גרסה נכשל (%s)", e)
                continue
            n = max([x["n"] for x in sess["versions"]] + [0]) + 1
            f = f"v{n}.jpg"
            T.save_jpeg(img, sd / f)
            sess["versions"].append({"n": n, "file": f, "spec": norm(v["spec"]), "label": v["label"][:60],
                                     "t": time.time()})
            made.append(n)
        if made:
            sess["current"] = made[0]
        sess["messages"].append({"role": "ai", "text": res["reply"] if made else
                                 res["reply"] + "\n(לא הצלחתי לצייר – נסה לנסח אחרת)", "versions": made, "t": time.time()})
        _save(sd, sess)
        jobs.pop(cid, None)
    except Exception as e:  # noqa: BLE001
        log.exception("סטודיו טאמבניילים נכשל")
        jobs[cid] = f"error: {e}"


def start(c: dict, folder: str, i: int, message: str, cfg: dict) -> bool:
    cid = f"{folder}/{i}"
    with _lock:
        if jobs.get(cid) == "working":
            return False
        jobs[cid] = "working"
    threading.Thread(target=chat, args=(c, folder, i, message, cfg), daemon=True).start()
    return True


def select(cfg: dict, folder: str, i: int, n: int) -> None:
    sd = studio_dir(cfg, folder, i)
    sess = _load(sd)
    if any(v["n"] == n for v in sess["versions"]):
        sess["current"] = n
        _save(sd, sess)


def version_file(cfg: dict, folder: str, i: int, n: int) -> Path | None:
    sd = studio_dir(cfg, folder, i)
    v = next((v for v in _load(sd)["versions"] if v["n"] == n), None)
    return sd / v["file"] if v else None


def has_key() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))
