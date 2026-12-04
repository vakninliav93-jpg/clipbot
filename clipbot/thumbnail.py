"""יצירת טאמבנייל עם AI.

1. מחלצים 12 פריימים מהקליפ ומדרגים אותם (חדות + פנים).
2. Claude (AI) מסתכל על 6 הטובים ובוחר את הפריים עם ההבעה הכי חזקה, מציע טקסט קצר וצבע.
3. AI להסרת רקע (rembg) גוזר את הסטרימר מהתמונה.
4. מרכיבים טאמבנייל בסגנון יוטיוב: רקע צבעוני, הסטרימר גדול עם מסגרת לבנה, טקסט ענק.
אם משהו מהשלבים לא זמין (אין מפתח / אין אינטרנט / לא נמצא אדם) – חוזרים לגרסה הפשוטה.
"""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont, features

log = logging.getLogger("clipbot.thumbnail")
W, H = 1280, 720
BUNDLED_FONT = Path(__file__).parent / "fonts" / "Rubik.ttf"
FALLBACK_FONTS = [r"C:\Windows\Fonts\arialbd.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]

PALETTES = {  # צבע מודגש + שני צבעי רקע לגרדיאנט
    "green": ("#53FC18", "#062b00", "#1f7a00"),
    "red": ("#FF3B3B", "#2b0000", "#8a0a0a"),
    "yellow": ("#FFD400", "#2b2100", "#8a6500"),
    "blue": ("#3BA7FF", "#001a33", "#0a4a8a"),
    "purple": ("#C25BFF", "#1a0033", "#5a0a8a"),
    "orange": ("#FF8A00", "#2b1200", "#8a3d00"),
}


# ---------- פריימים ----------

def _frames(video: Path, start: float, end: float, n: int, tmp: Path) -> list[Path]:
    paths = []
    for i in range(n):
        t = start + (end - start) * (i + 0.5) / n
        p = tmp / f"f{i:02d}.jpg"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "fatal", "-ss", f"{t:.2f}", "-i", str(video),
                        "-frames:v", "1", "-q:v", "2", str(p)], check=False)
        if p.exists():
            paths.append(p)
    return paths


def _score(path: Path) -> float:
    """ציון לפריים: חדות + גודל הפנים הגדולות ביותר."""
    try:
        import cv2
    except ImportError:
        return 0.0
    img = cv2.imread(str(path))
    if img is None:
        return 0.0
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    sharp = cv2.Laplacian(gray, cv2.CV_64F).var()
    try:
        cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        faces = cascade.detectMultiScale(gray, 1.2, 5, minSize=(40, 40))
    except AttributeError:  # OpenCV 5 הוציא את Haar מהחבילה הבסיסית
        faces = []
    face_area = max((w * h for (_, _, w, h) in faces), default=0) / (gray.shape[0] * gray.shape[1])
    return min(sharp, 1500) / 1500 + face_area * 20


# ---------- Claude בוחר פריים וטקסט ----------

AI_SCHEMA = {
    "type": "object",
    "properties": {
        "best_frame": {"type": "integer"},
        "text": {"type": "string"},
        "color": {"type": "string", "enum": list(PALETTES)},
    },
    "required": ["best_frame", "text", "color"],
    "additionalProperties": False,
}

AI_PROMPT = """אתה מעצב טאמבניילים ליוטיוב לערוץ קליפים של סטרימרים ישראלים מ-Kick.
מצורפות {n} תמונות ממוספרות (0 עד {last}) מתוך הקליף "{title}" – {kind}.
1. בחר את התמונה הכי טובה לטאמבנייל: הפרצוף של הסטרימר גדול, חד וברור, עם הבעה חזקה
   (צחוק, הלם, צעקה, התרגשות), עיניים פתוחות, מסתכל בערך למצלמה. לא תמונה מטושטשת או מתנועעת.
2. כתוב טקסט לטאמבנייל בעברית: 2–3 מילים (לכל היותר 4), חזק ומסקרן, בלי אימוג'י, בלי לחזור על כל הכותרת.
   הצעה ראשונית: "{text}" – אפשר לשפר.
3. בחר צבע שמתאים לאווירה: green (כללי/Kick), red (דרמה/כעס/הלם), yellow (מצחיק),
   blue (רגוע/מידע), purple (מסתורי/משחק), orange (התרגשות)."""


def _ai_pick(frames: list, title: str, text: str, cfg: dict,
             kind: str = "פריימים מהמסך") -> dict | None:
    tcfg = cfg.get("thumbnail", {})
    if not tcfg.get("use_ai", True) or not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    try:
        import anthropic
        content = []
        for i, p in enumerate(frames):
            im = (p if isinstance(p, Image.Image) else Image.open(p)).convert("RGB")
            im.thumbnail((768, 768))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=80)
            content.append({"type": "text", "text": f"פריים {i}:"})
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                        "data": base64.b64encode(buf.getvalue()).decode()}})
        content.append({"type": "text", "text": AI_PROMPT.format(n=len(frames), last=len(frames) - 1,
                                                                 title=title, text=text, kind=kind)})
        client = anthropic.Anthropic()
        resp = client.beta.messages.create(
            model=cfg.get("highlights", {}).get("claude_model", "claude-opus-5-5"),
            max_tokens=4000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": AI_SCHEMA}},
            messages=[{"role": "user", "content": content}],
        )
        if resp.stop_reason in ("refusal", "max_tokens"):
            return None
        data = json.loads(next(b.text for b in resp.content if b.type == "text"))
        if not 0 <= data["best_frame"] < len(frames):
            data["best_frame"] = 0
        data["text"] = data["text"].strip() or text
        log.info("🎨 AI בחר פריים %d, טקסט: %s, צבע: %s", data["best_frame"], data["text"], data["color"])
        return data
    except Exception as e:  # noqa: BLE001
        log.warning("AI לטאמבנייל נכשל (%s) – ממשיך בלי", e)
        return None


# ---------- הסרת רקע ----------

_rembg_session = None


def _remove_bg(img: Image.Image) -> Image.Image | None:
    global _rembg_session
    try:
        from rembg import new_session, remove
        if _rembg_session is None:
            log.info("טוען מודל AI להסרת רקע (בפעם הראשונה מוריד ~170MB)...")
            _rembg_session = new_session("u2net_human_seg")
        return remove(img, session=_rembg_session)
    except Exception as e:  # noqa: BLE001
        log.warning("הסרת רקע לא זמינה (%s)", e)
        return None


def _cutout(img: Image.Image) -> Image.Image | None:
    """מחזיר את האדם בלבד (RGBA), או None אם אין rembg / לא נמצא אדם.
    שני מעברים: קודם מוצאים איפה האדם (גם אם המצלמה קטנה בפינה), ואז גוזרים מקרוב בדיוק גבוה."""
    first = _remove_bg(img)
    if first is None:
        return None
    alpha = first.getchannel("A").point(lambda v: 255 if v > 128 else 0)
    box = alpha.getbbox()
    if box is None:
        return None
    coverage = sum(alpha.histogram()[255:]) / (alpha.width * alpha.height)
    if coverage < 0.008:  # כמעט אין אדם בתמונה
        return None
    x0, y0, x1, y1 = box
    mx, my = int((x1 - x0) * 0.15) + 10, int((y1 - y0) * 0.15) + 10
    crop = img.crop((max(0, x0 - mx), max(0, y0 - my), min(img.width, x1 + mx), min(img.height, y1 + my)))
    if crop.height < 500:  # מצלמה קטנה – מגדילים לפני הגזירה השנייה
        k = 500 / crop.height
        crop = crop.resize((int(crop.width * k), 500), Image.LANCZOS)
    out = _remove_bg(crop) or first
    a = out.getchannel("A").point(lambda v: 255 if v > 128 else 0)
    if a.getbbox() is None:
        return None
    try:  # משאירים רק את הגוש הכי גדול (בלי חתיכות קטנות שנשארו מסביב)
        import cv2
        import numpy as np
        arr = np.array(a)
        n, labels, stats, _ = cv2.connectedComponentsWithStats((arr > 0).astype("uint8"))
        if n > 2:
            keep = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
            a = Image.fromarray(np.where(labels == keep, 255, 0).astype("uint8"))
    except Exception:  # noqa: BLE001
        pass
    out.putalpha(a.filter(ImageFilter.GaussianBlur(1)))
    return out.crop(a.getbbox())


def _person_prior(size: tuple[int, int], face: tuple[float, float, float, float]) -> Image.Image:
    """אזור שבו "מותר" לאדם להיות: ראש סביב הפנים + גוף מתחת. מה שמחוץ לזה (כיסא, לוגו,
    צ'אט, חלונות של אנשים אחרים) נמחק גם אם ה-AI חשב שזה חלק מהאדם."""
    W, H = size
    fx, fy, fw, fh = face
    cx = fx + fw / 2
    m = Image.new("L", (W, H), 0)
    d = ImageDraw.Draw(m)
    # ראש (כולל שיער/אוזניות)
    d.ellipse([cx - fw * 1.05, fy - fh * 0.75, cx + fw * 1.05, fy + fh * 1.25], fill=255)
    # צוואר וגוף – מתרחב כלפי מטה
    chin = fy + fh * 0.95
    d.polygon([(cx - fw * 0.55, chin), (cx + fw * 0.55, chin),
               (cx + fw * 2.0, chin + fh * 1.1), (cx + fw * 2.0, H), (cx - fw * 2.0, H),
               (cx - fw * 2.0, chin + fh * 1.1)], fill=255)
    return m.filter(ImageFilter.GaussianBlur(fw * 0.08))


def _cam_frame(img: Image.Image, face: tuple) -> tuple[int, int, int]:
    """מוצא את גבולות חלון המצלמה (קווים ישרים ארוכים משמאל/מימין/מתחת לסטרימר).
    מה שמחוץ להם – צ'אט, טקסט, משחק – לא שייך לסטרימר. מחזיר (שמאל, ימין, תחתית)."""
    import cv2
    import numpy as np
    W, H = img.size
    fx, fy, fw, fh = face
    cx = fx + fw / 2
    g = cv2.cvtColor(np.array(img.convert("RGB")), cv2.COLOR_RGB2GRAY).astype("float32")
    left, right, bottom = 0, W, H
    y0, y1 = int(fy), H
    if y1 - y0 > 40:
        gx = np.abs(cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3))[y0:y1] > 60
        frac = gx.mean(axis=0)
        frac = np.maximum(frac, np.roll(frac, 1))   # קו יכול להיות ברוחב 2 פיקסלים
        cols = np.where(frac > 0.55)[0]
        lc = [c for c in cols if 3 < c < cx - fw * 1.0]
        rc = [c for c in cols if cx + fw * 1.0 < c < W - 3]
        left = int(max(lc)) if lc else 0
        right = int(min(rc)) if rc else W
    x0, x1 = left, right
    ys = int(fy + fh * 2.2)
    if x1 - x0 > 40 and ys < H - 3:
        gy = np.abs(cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3))[:, x0:x1] > 60
        frac = gy.mean(axis=1)
        frac = np.maximum(frac, np.roll(frac, 1))
        rows = [r for r in np.where(frac > 0.6)[0] if ys < r < H - 3]
        bottom = int(min(rows)) if rows else H
    return left, right, bottom


def _cutout_at(img: Image.Image, face: tuple[float, float, float, float]) -> Image.Image | None:
    """גוזר רק את האדם שהפנים שלו בתיבה face (אם יש עוד מישהו ליד – הוא לא נכנס)."""
    out = _remove_bg(img)
    if out is None:
        return None
    a = out.getchannel("A").point(lambda v: 255 if v > 128 else 0)
    a = ImageChops.multiply(a, _person_prior(img.size, face)).point(lambda v: 255 if v > 128 else 0)
    if a.getbbox() is None:
        return None
    try:
        import cv2
        import numpy as np
        arr = (np.array(a) > 0).astype("uint8")
        try:  # חותכים כל מה שמחוץ לחלון המצלמה
            l, r, b = _cam_frame(img, face)
            arr[:, :max(0, l + 4)] = 0
            arr[:, min(img.width, r - 3):] = 0
            arr[max(0, b - 3):, :] = 0
        except Exception:  # noqa: BLE001
            pass
        arr = cv2.morphologyEx(arr, cv2.MORPH_CLOSE, np.ones((15, 15), np.uint8))  # סוגר חורים
        full = arr.copy()
        k = max(9, int(face[2] * 0.22)) | 1   # "פותחים" גשרים דקים (טקסט שנוגע בגוף)
        arr = cv2.morphologyEx(arr, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
        n, labels, stats, cents = cv2.connectedComponentsWithStats(arr)
        fx = int(min(max(face[0] + face[2] / 2, 0), img.width - 1))
        fy = int(min(max(face[1] + face[3] / 2, 0), img.height - 1))
        keep = int(labels[fy, fx])
        if keep == 0 and n > 1:
            keep = min(((cents[i][0] - fx) ** 2 + (cents[i][1] - fy) ** 2, i) for i in range(1, n))[1]
        if keep == 0:
            return None
        body = (labels == keep).astype("uint8")
        # מחזירים את הקצוות העדינים (שיער, אצבעות) – אבל רק צמוד לגוף שנשאר
        body = cv2.dilate(body, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k + 4, k + 4))) & full
        a = Image.fromarray((body * 255).astype("uint8"))
    except Exception:  # noqa: BLE001
        pass
    out.putalpha(a.filter(ImageFilter.GaussianBlur(1.2)))
    return out.crop(a.getbbox())


# ---------- טקסט ----------

def _font(cfg: dict, size: int) -> ImageFont.FreeTypeFont:
    path = cfg.get("thumbnail", {}).get("font_file")
    if path and Path(path).exists():
        return ImageFont.truetype(path, size)
    if BUNDLED_FONT.exists():
        f = ImageFont.truetype(str(BUNDLED_FONT), size)
        try:
            f.set_variation_by_name("Black")
        except Exception:  # noqa: BLE001
            pass
        return f
    for p in FALLBACK_FONTS:
        if Path(p).exists():
            return ImageFont.truetype(p, size)
    return ImageFont.load_default(size)


def _rtl(text: str) -> str:
    # עם libraqm, Pillow מסדר עברית לבד. בלי – הופכים ידנית עם python-bidi.
    if features.check("raqm"):
        return text
    from bidi.algorithm import get_display
    return get_display(text)


def _split(words: list[str], n: int) -> list[str]:
    per = -(-len(words) // n)
    return [" ".join(words[i:i + per]) for i in range(0, len(words), per)]


def _fit_lines(draw: ImageDraw.ImageDraw, text: str, cfg: dict, max_w: int, max_h: int,
               max_lines: int = 2):
    """מוצא את הגודל הכי גדול שנכנס; מעדיף פחות שורות אלא אם יותר שורות נותנות טקסט הרבה יותר גדול."""
    words = text.split() or [" "]
    best = None
    for n in range(1, min(max_lines, len(words)) + 1):
        lines = _split(words, n)
        for size in range(220, 40, -6):
            font = _font(cfg, size)
            widths = [draw.textbbox((0, 0), _rtl(ln), font=font, stroke_width=size // 10)[2] for ln in lines]
            if max(widths) <= max_w and len(lines) * size * 1.1 <= max_h:
                score = size * (1 - 0.2 * (n - 1))
                if best is None or score > best[0]:
                    best = (score, font, lines)
                break
    if best:
        return best[1], best[2]
    return _font(cfg, 40), [text]


def _draw_text_block(img: Image.Image, text: str, cfg: dict, box: tuple[int, int, int, int],
                     accent: str, max_lines: int = 2, align: str = "center") -> None:
    x0, y0, x1, y1 = box
    draw = ImageDraw.Draw(img)
    font, lines = _fit_lines(draw, text, cfg, x1 - x0, y1 - y0, max_lines)
    size = font.size
    sw = max(4, size // 10)
    line_h = int(size * 1.1)
    y = y0 + ((y1 - y0) - len(lines) * line_h) // 2
    tcfg = cfg.get("thumbnail", {})
    for i, line in enumerate(lines):
        color = accent if (i == len(lines) - 1 and len(lines) > 1) else tcfg.get("text_color", "#FFFFFF")
        shown = _rtl(line)
        w = draw.textbbox((0, 0), shown, font=font, stroke_width=sw)[2]
        x = x0 + ((x1 - x0) - w) // 2 if align == "center" else x1 - w
        # צל
        draw.text((x + 8, y + 10), shown, font=font, fill="black", stroke_width=sw, stroke_fill="black")
        draw.text((x, y), shown, font=font, fill=color, stroke_width=sw,
                  stroke_fill=tcfg.get("stroke_color", "#000000"))
        y += line_h


def _badge(img: Image.Image, text: str, cfg: dict, accent: str, left: bool) -> None:
    draw = ImageDraw.Draw(img)
    bfont = _font(cfg, 46)
    shown = _rtl(text)
    bw = draw.textbbox((0, 0), shown, font=bfont)[2]
    x0 = 24 if left else W - bw - 60
    draw.rounded_rectangle([x0, 24, x0 + bw + 36, 98], radius=18, fill=accent, outline="black", width=4)
    draw.text((x0 + 18, 30), shown, font=bfont, fill="black")


def _cover(img: Image.Image) -> Image.Image:
    scale = max(W / img.width, H / img.height)
    img = img.resize((int(img.width * scale) + 1, int(img.height * scale) + 1), Image.LANCZOS)
    left, top = (img.width - W) // 2, (img.height - H) // 2
    return img.crop((left, top, left + W, top + H))


def _pop(img: Image.Image) -> Image.Image:
    img = ImageEnhance.Color(img).enhance(1.35)
    img = ImageEnhance.Contrast(img).enhance(1.15)
    return img.filter(ImageFilter.UnsharpMask(radius=2, percent=80))


# ---------- שני סגנונות ----------

def _hex(c) -> tuple:
    if isinstance(c, tuple):
        return c
    c = c.lstrip("#")
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))


def _style_ai(frame: Image.Image, person: Image.Image, text: str, cfg: dict, palette: tuple,
              badge: str | None) -> Image.Image:
    accent, dark, mid = palette
    acc = _hex(accent)
    # רקע: מה שקרה בלייב (מטושטש קצת כדי שלא יתחרה בפרצוף) + צבע + הארה מאחורי הסטרימר
    bg = _pop(_cover(frame)).filter(ImageFilter.GaussianBlur(7))
    bg = ImageEnhance.Brightness(bg).enhance(0.7)
    grad = Image.composite(Image.new("RGB", (W, H), _hex(mid)), Image.new("RGB", (W, H), _hex(dark)),
                           Image.linear_gradient("L").rotate(90).resize((W, H)))
    bg = Image.blend(bg, grad, 0.45)
    cx, cy = int(W * 0.72), int(H * 0.42)
    rays = Image.new("L", (W, H), 0)
    rd = ImageDraw.Draw(rays)
    for k in range(0, 360, 18):
        rd.pieslice([cx - 1500, cy - 1500, cx + 1500, cy + 1500], k, k + 7, fill=34)
    bg = Image.composite(Image.new("RGB", (W, H), acc), bg, rays.filter(ImageFilter.GaussianBlur(5)))
    spot = Image.radial_gradient("L").resize((900, 900)).point(lambda v: max(0, 150 - v))
    glow_l = Image.new("L", (W, H), 0)
    glow_l.paste(spot, (cx - 450, cy - 450))
    bg = Image.composite(Image.new("RGB", (W, H), (255, 255, 255)), bg, glow_l.filter(ImageFilter.GaussianBlur(40)))
    vign = Image.radial_gradient("L").resize((W, H)).point(lambda v: max(0, v - 120))
    bg = Image.composite(Image.new("RGB", (W, H), (0, 0, 0)), bg, vign)
    bg = bg.convert("RGBA")

    # הסטרימר: גדול, צמוד לתחתית בצד ימין, מסגרת לבנה + זוהר בצבע
    scale = H * 1.0 / person.height
    if person.width * scale > W * 0.6:
        scale = W * 0.6 / person.width
    p = _pop(person.convert("RGBA")).resize((int(person.width * scale), int(person.height * scale)),
                                           Image.LANCZOS)
    p = ImageEnhance.Brightness(p).enhance(1.06)
    alpha = p.getchannel("A")
    pad = 40
    big = Image.new("L", (p.width + 2 * pad, p.height + 2 * pad), 0)
    big.paste(alpha, (pad, pad))
    outline = big.filter(ImageFilter.MaxFilter(15)).filter(ImageFilter.GaussianBlur(1.2))
    halo = big.filter(ImageFilter.MaxFilter(31)).filter(ImageFilter.GaussianBlur(22))
    shadow = big.filter(ImageFilter.MaxFilter(9)).filter(ImageFilter.GaussianBlur(20))
    px = W - p.width - 10 - pad
    py = H - p.height - pad + 4
    bg.paste(Image.new("RGBA", big.size, acc + (255,)), (px, py), halo)
    bg.paste(Image.new("RGBA", big.size, (0, 0, 0, 255)), (px + 12, py + 16), shadow)
    bg.paste(Image.new("RGBA", big.size, (255, 255, 255, 255)), (px, py), outline)
    bg.alpha_composite(p, (px + pad, py + pad))

    # טקסט בצד שמאל, מוטה קצת (נראה יותר "חי")
    text_right = int(min(max(W * 0.5, px + pad - 10), W * 0.62))
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    _draw_text_block(layer, text, cfg, (30, 110, text_right, H - 50), accent, max_lines=3)
    layer = layer.rotate(4, resample=Image.BICUBIC, center=(text_right // 2, H // 2))
    bg.alpha_composite(layer)
    bg = bg.convert("RGB")
    if badge:
        _badge(bg, badge, cfg, accent, left=True)
    return bg


def _style_classic(frame: Image.Image, text: str, cfg: dict, accent: str, badge: str | None) -> Image.Image:
    img = _pop(_cover(frame))
    shade = Image.linear_gradient("L").resize((W, H)).point(lambda v: max(0, (v - 128) * 400 // 255))
    img = Image.composite(Image.new("RGB", img.size, "black"), img, shade)
    _draw_text_block(img, text, cfg, (50, 380, W - 50, H - 30), accent, max_lines=2)
    if badge:
        _badge(img, badge, cfg, accent, left=False)
    return img


_sr_session = None
SR_MODEL = Path(__file__).parent / "models" / "esrgan_x4.onnx"


def _ai_upscale(img: Image.Image) -> Image.Image | None:
    """הגדלה פי 4 עם AI (Real-ESRGAN) – פרטים חדים במקום מריחה."""
    global _sr_session
    if not SR_MODEL.exists():
        return None
    try:
        import numpy as np
        import onnxruntime as ort
        if _sr_session is None:
            _sr_session = ort.InferenceSession(str(SR_MODEL), providers=ort.get_available_providers())
        x = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
        y = _sr_session.run(None, {"input": x.transpose(2, 0, 1)[None]})[0][0]
        y = (np.clip(y, 0, 1).transpose(1, 2, 0) * 255).round().astype("uint8")
        return Image.fromarray(y)
    except Exception as e:  # noqa: BLE001
        log.debug("AI upscale failed: %s", e)
        return None


def _enhance_small(img: Image.Image, min_h: int = 900) -> Image.Image:
    """מצלמה קטנה בפינה → הגדלה חכמה עם AI כדי שהפרצוף ייראה חד."""
    if img.height >= min_h:
        return img
    src = img
    if src.height > 450:  # מספיק פי 2–3; מקטינים קצת לפני כדי שזה יהיה מהיר
        src = src.resize((int(src.width * 450 / src.height), 450), Image.LANCZOS)
    up = _ai_upscale(src)
    if up is None:
        up = img.resize((int(img.width * min_h / img.height), min_h), Image.LANCZOS)
        return up.filter(ImageFilter.UnsharpMask(radius=2, percent=120, threshold=2))
    return up.resize((int(up.width * min_h / up.height), min_h), Image.LANCZOS)


def _make_thumbnail(video: Path, start: float, end: float, text: str, out: Path, cfg: dict,
                   badge: str | None = None, title: str = "", use_ai: bool = True,
                   work: Path | None = None, slug: str | None = None) -> dict:
    """יוצר טאמבנייל. מחזיר את מה שה-AI בחר (טקסט/צבע/סגנון) כדי לשמור בקליף.

    חשוב: על הטאמבנייל מופיע רק הסטרימר עצמו. המערכת מזהה את הפנים שלו
    (לפי תמונה שלו, או מי שמופיע הכי הרבה בלייב) ומדלגת על אורחים, אנשים בשיחה ודמויות במשחק.
    """
    from . import faces

    tcfg = cfg.get("thumbnail", {})
    want_cut = tcfg.get("cutout", True)

    ref = None
    if want_cut and work:
        try:
            ref = faces.reference(slug, cfg) if slug else None
            if ref is None:
                ref = faces.auto_reference(video, work)
        except Exception as e:  # noqa: BLE001
            log.warning("זיהוי הסטרימר לא זמין (%s)", e)
            ref = None

    with tempfile.TemporaryDirectory() as td:
        frames = _frames(video, start, end, 12, Path(td))
        if not frames:
            raise RuntimeError("לא הצלחתי לחלץ פריימים מהווידאו")
        ranked_frames = sorted(frames, key=_score, reverse=True)[:6]
        bg_frame = Image.open(ranked_frames[0]).convert("RGB")
        bg_frame.load()

        shots: list[tuple] = []  # (תמונה, מרכז הפנים או None)
        if ref is not None:
            shots = faces.shots_of(video, start, end, ref)[:6]
            if not shots:  # בקליף הזה לא רואים אותו – לוקחים מכל ההקלטה
                from .media import duration
                shots = faces.shots_of(video, 0, duration(video), ref, n=30)[:6]
            if not shots:
                log.info("לא מצאתי תמונה טובה של הסטרימר – טאמבנייל בלי פרצוף")
        elif want_cut and work:
            cam = faces.find_cam(video, work)
            if cam:
                shots = [(c, None) for c in faces.streamer_shots(video, start, end, cam)[:6]]

        if shots:
            ai = _ai_pick([s[0] for s in shots], title or text, text, cfg,
                          kind="תמונות של הסטרימר") if use_ai else None
            shot, focus = shots[ai["best_frame"]] if ai else shots[0]
        else:
            ai = _ai_pick(ranked_frames, title or text, text, cfg) if use_ai else None
            if ai:
                bg_frame = Image.open(ranked_frames[ai["best_frame"]]).convert("RGB")
                bg_frame.load()
            shot, focus = None, None

    final_text = ai["text"] if ai else text
    if ai:
        palette = PALETTES[ai["color"]]
    else:
        palette = (tcfg.get("accent_color", "#53FC18"),) + PALETTES["green"][1:]

    person = None
    if shot is not None:
        big = _enhance_small(shot)
        if focus is not None:
            k = big.height / shot.height
            person = _cutout_at(big, tuple(v * k for v in focus))
        else:
            person = _cutout(big)
    if person is not None:
        img = _style_ai(bg_frame, person, final_text, cfg, palette, badge)
        style = "ai"
    else:
        img = _style_classic(bg_frame, final_text, cfg, palette[0], badge)
        style = "classic"
    img.save(out, "JPEG", quality=92)
    return {"thumbnail_text": final_text, "thumb_style": style, "thumb_ai": bool(ai)}


_THUMB_LOCK = __import__("threading").Lock()


def make_thumbnail(*args, **kwargs) -> dict:
    """עוטף: כשמעבדים כמה הקלטות במקביל – טאמבנייל אחד בכל פעם (מודלי הפנים משותפים)."""
    with _THUMB_LOCK:
        return _make_thumbnail(*args, **kwargs)
