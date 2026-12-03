"""תמונות לערוץ (באנר + תמונת פרופיל) עם הפרצופים של הסטרימרים.

הפרצופים נלקחים מההקלטות (או מתמונת הפרופיל ב-Kick), ה-AI גוזר אותם מהרקע,
ומרכיבים עיצוב מקורי בסגנון ערוצי קליפים ישראליים.
"""
from __future__ import annotations

import io
import logging
import random
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

from . import media, thumbnail
from .thumbnail import _font, _rtl

log = logging.getLogger("clipbot.branding")

THEMES = {
    "blue": {"bg1": (0, 22, 90), "bg2": (0, 110, 255), "accent": (255, 210, 0), "ray": (120, 190, 255)},
    "purple": {"bg1": (40, 0, 90), "bg2": (220, 20, 150), "accent": (255, 210, 0), "ray": (255, 140, 220)},
    "red": {"bg1": (20, 0, 5), "bg2": (200, 15, 30), "accent": (255, 210, 0), "ray": (255, 120, 90)},
}
DARK = (5, 12, 35)


# ---------- איסוף פרצופים ----------

def _face_area(img: Image.Image) -> float:
    try:
        import cv2
        import numpy as np
        gray = cv2.cvtColor(np.array(img.convert("RGB")), cv2.COLOR_RGB2GRAY)
        cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        faces = cascade.detectMultiScale(gray, 1.15, 5, minSize=(30, 30))
        return max((w * h for (_, _, w, h) in faces), default=0)
    except Exception:  # noqa: BLE001
        return 0


def _from_recordings(slug: str, cfg: dict) -> list[Image.Image]:
    rec = Path(cfg["paths"]["recordings"])
    folders = sorted((d for d in rec.glob(f"{slug}_*") if d.is_dir()), reverse=True)[:3]
    frames = []
    for d in folders:
        video = next((p for p in d.iterdir() if p.suffix in (".ts", ".mp4", ".mkv")), None)
        if not video:
            continue
        try:
            total = media.duration(video)
        except Exception:  # noqa: BLE001
            continue
        from . import faces
        cam = faces.find_cam(video, Path(cfg["paths"]["work"]) / d.name)
        if cam:  # רק המצלמה של הסטרימר – לא דמויות מהמשחק
            frames += faces.streamer_shots(video, 5, max(10, total - 5), cam, n=24)[:4]
            continue
        with tempfile.TemporaryDirectory() as td:
            for p in thumbnail._frames(video, 5, max(10, total - 5), 14, Path(td)):
                im = Image.open(p).convert("RGB")
                im.load()
                frames.append(im)
    return frames


def _from_kick(slug: str) -> list[Image.Image]:
    try:
        from curl_cffi import requests as creq

        from .kick import get_channel_info
        info = get_channel_info(slug) or {}
        url = (info.get("user") or {}).get("profile_pic")
        if not url:
            return []
        r = creq.get(url, impersonate="chrome", timeout=20)
        if r.status_code == 200:
            return [Image.open(io.BytesIO(r.content)).convert("RGB")]
    except Exception as e:  # noqa: BLE001
        log.debug("profile pic %s: %s", slug, e)
    return []


def _head(person: Image.Image) -> Image.Image:
    """משאיר ראש וכתפיים (בלי ידיים/שולחן)."""
    h = min(person.height, int(person.width * 1.25))
    return person.crop((0, 0, person.width, h))


def collect_faces(cfg: dict, custom_dir: Path | None = None) -> list[tuple[str, Image.Image]]:
    """[(שם, תמונת RGBA גזורה)] לכל סטרימר שנמצא לו פרצוף."""
    out = []
    for s in cfg["streamers"]:
        slug, name = s["slug"], s.get("display_name", s["slug"])
        cands: list[Image.Image] = []
        if custom_dir:  # תמונה שהמשתמש העלה בעצמו – עדיפות ראשונה
            for ext in ("png", "jpg", "jpeg", "webp"):
                p = custom_dir / f"{slug}.{ext}"
                if p.exists():
                    cands.append(Image.open(p).convert("RGB"))
        if not cands:
            cands = _from_recordings(slug, cfg) + _from_kick(slug)
        ranked = sorted(cands, key=_face_area, reverse=True)
        for im in ranked[:4]:
            if _face_area(im) == 0 and len(ranked) > 1:
                continue
            person = thumbnail._cutout(im)
            if person is not None and person.height > 80:
                out.append((name, _head(person)))
                log.info("🧑 נמצא פרצוף של %s", name)
                break
        else:
            log.warning("לא מצאתי פרצוף טוב של %s (אין עדיין הקלטה שרואים בה אותו)", name)
    return out


# ---------- עיצוב ----------

def _bg(W: int, H: int, th: dict, cx: float, cy: float) -> Image.Image:
    m = Image.radial_gradient("L").resize((W, H))
    img = Image.composite(Image.new("RGB", (W, H), th["bg1"]), Image.new("RGB", (W, H), th["bg2"]), m)
    img = img.convert("RGBA")
    rays = Image.new("L", (W, H), 0)
    rd = ImageDraw.Draw(rays)
    R = max(W, H) * 2
    for k in range(0, 360, 15):
        rd.pieslice([cx - R, cy - R, cx + R, cy + R], k, k + 6, fill=45)
    img.paste(Image.new("RGBA", (W, H), th["ray"] + (255,)), (0, 0), rays.filter(ImageFilter.GaussianBlur(5)))
    # חלקיקים/פסי מהירות
    random.seed(11)
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    for _ in range(int(W * H / 90000)):
        x, y = random.randint(0, W), random.randint(0, H)
        r = random.randint(2, 7)
        d.ellipse([x - r, y - r, x + r, y + r], fill=(255, 255, 255, random.randint(40, 120)))
    img.alpha_composite(layer)
    return img


def _sticker(person: Image.Image, height: int, accent: tuple, outline: int = 14) -> Image.Image:
    """פרצוף גזור עם מסגרת לבנה עבה ופס צבע – סגנון מדבקה."""
    k = height / person.height
    p = person.resize((max(1, int(person.width * k)), height), Image.LANCZOS)
    p = ImageEnhance.Color(p).enhance(1.25)
    p = ImageEnhance.Contrast(p).enhance(1.1)
    pad = outline * 3
    a = Image.new("L", (p.width + 2 * pad, p.height + 2 * pad), 0)
    a.paste(p.getchannel("A"), (pad, pad))
    col = a.filter(ImageFilter.MaxFilter(outline * 2 + 1 if outline * 2 + 1 <= 41 else 41))
    white = a.filter(ImageFilter.MaxFilter(outline + (1 - outline % 2)))
    out = Image.new("RGBA", a.size, (0, 0, 0, 0))
    shadow = col.filter(ImageFilter.GaussianBlur(14))
    out.paste(Image.new("RGBA", a.size, (0, 0, 0, 170)), (8, 12), shadow)
    out.paste(Image.new("RGBA", a.size, accent + (255,)), (0, 0), col)
    out.paste(Image.new("RGBA", a.size, (255, 255, 255, 255)), (0, 0), white)
    out.paste(p, (pad, pad), p)
    return out


def _wordmark(img: Image.Image, cx: int, cy: int, size: int, th: dict, sub: str | None) -> None:
    d = ImageDraw.Draw(img)
    f = _font({}, size)
    sw = max(6, size // 12)
    t = "SWIFT"
    d.text((cx + 10, cy + 14), t, font=f, fill=(0, 0, 0, 160), stroke_width=sw, stroke_fill=(0, 0, 0, 160), anchor="ms")
    d.text((cx, cy), t, font=f, fill="white", stroke_width=sw, stroke_fill=DARK, anchor="ms")
    f2 = _font({}, int(size * 0.62))
    t2 = _rtl("קליפים")
    y2 = cy + int(size * 0.62)
    d.text((cx + 8, y2 + 10), t2, font=f2, fill=(0, 0, 0, 160), stroke_width=sw, stroke_fill=(0, 0, 0, 160), anchor="ms")
    d.text((cx, y2), t2, font=f2, fill=th["accent"], stroke_width=sw, stroke_fill=DARK, anchor="ms")
    if sub:
        f3 = _font({}, int(size * 0.22))
        t3 = _rtl(sub)
        w = d.textbbox((0, 0), t3, font=f3)[2] + 70
        y3 = y2 + int(size * 0.22)
        d.rounded_rectangle([cx - w // 2, y3, cx + w // 2, y3 + int(size * 0.36)], radius=int(size * 0.18),
                            fill="white", outline=DARK, width=5)
        d.text((cx, y3 + int(size * 0.18)), t3, font=f3, fill=th["bg1"], anchor="mm")


def make_banner(faces: list[tuple[str, Image.Image]], out: Path, theme: str = "blue") -> Path:
    th = THEMES.get(theme, THEMES["blue"])
    W, H = 2560, 1440
    cx, cy = W // 2, H // 2
    img = _bg(W, H, th, cx, cy)
    # פרצופים: חצי משמאל וחצי מימין לשם, בתוך הפס האמצעי שמוצג במחשב (גובה 423)
    n = len(faces)
    left, right = faces[: (n + 1) // 2], faces[(n + 1) // 2:]
    fh = 430 if n <= 4 else 380
    for side, group in ((-1, left), (1, right)):
        for i, (_, person) in enumerate(group):
            st = _sticker(person, fh - i * 30, th["accent"])
            x = cx + side * (470 + i * 290) - st.width // 2
            y = cy + 211 - st.height + 40  # נוגע בתחתית הפס
            img.alpha_composite(st, (int(x), int(y)))
    _wordmark(img, cx, cy + 20, 200, th, "קליפים חדשים כל יום")
    img.convert("RGB").save(out, quality=95)
    return out


def make_profile(faces: list[tuple[str, Image.Image]], out: Path, theme: str = "blue") -> Path:
    th = THEMES.get(theme, THEMES["blue"])
    S = 800
    img = _bg(S, S, th, S / 2, S / 2)
    ring = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(ring).ellipse([28, 28, S - 28, S - 28], outline=th["accent"] + (255,), width=26)
    # עד 4 פרצופים בחצי העליון, בקשת
    sel = faces[:4]
    k = len(sel)
    items = []
    for i, (_, person) in enumerate(sel):
        t = 0.5 if k == 1 else i / (k - 1)          # 0..1 משמאל לימין
        edge = abs(t - 0.5) * 2                      # 0 במרכז, 1 בקצוות
        st = _sticker(person, int(360 - 90 * edge) if k > 1 else 380, th["accent"], outline=10)
        x = S / 2 + (t - 0.5) * (440 if k > 2 else 300) - st.width / 2
        y = 470 - st.height + 30 * edge
        items.append((edge, st, x, y))
    for _, st, x, y in sorted(items, key=lambda it: -it[0]):  # הקצוות קודם, המרכז מעל
        img.alpha_composite(st, (int(x), int(y)))
    shade = Image.linear_gradient("L").resize((S, S)).point(lambda v: max(0, (v - 110) * 2))
    img.paste(Image.new("RGBA", (S, S), th["bg1"] + (255,)), (0, 0), shade)
    _wordmark(img, S // 2, 610, 150, th, None)
    img.alpha_composite(ring)
    # עיגול (יוטיוב חותך לעיגול ממילא)
    img.convert("RGB").save(out, quality=95)
    return out


def generate(cfg: dict, theme: str = "blue") -> dict:
    out_dir = Path(cfg["paths"]["output"]) / "_branding"
    out_dir.mkdir(parents=True, exist_ok=True)
    faces = collect_faces(cfg, out_dir / "faces")
    if not faces:
        raise RuntimeError("לא מצאתי פרצופים. צריך שתהיה לפחות הקלטה אחת שרואים בה את הסטרימר במצלמה.")
    banner = make_banner(faces, out_dir / f"banner_{theme}.png", theme)
    profile = make_profile(faces, out_dir / f"profile_{theme}.png", theme)
    return {"banner": str(banner), "profile": str(profile), "faces": [n for n, _ in faces]}
