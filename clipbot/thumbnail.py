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
import random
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

def _frames(video: Path, start: float, end: float, n: int, tmp: Path,
            jitter: bool = False) -> list[Path]:
    paths = []
    for i in range(n):
        # ביצירה מחדש – רגעים קצת אחרים, כדי שלא ייצא בדיוק אותו טאמבנייל
        t = start + (end - start) * (i + (random.uniform(0.1, 0.9) if jitter else 0.5)) / n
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
        "text_top": {"type": "string"},
        "text_main": {"type": "string"},
        "color": {"type": "string", "enum": list(PALETTES)},
        "scene": {"type": "string"},
        "design": {"type": "string"},
        "alt_text_top": {"type": "string"},
        "alt_text_main": {"type": "string"},
    },
    "required": ["best_frame", "text_top", "text_main", "color", "scene", "design", "alt_text_top", "alt_text_main"],
    "additionalProperties": False,
}

AI_PROMPT = """אתה מעצב טאמבניילים ליוטיוב לערוץ קליפים של סטרימרים ישראלים מ-Kick.
מצורפות {n} תמונות ממוספרות (0 עד {last}) מתוך הקליף "{title}" – {kind}.
1. בחר את התמונה הכי טובה לטאמבנייל: הפרצוף של הסטרימר גדול, חד וברור, עם הבעה חזקה
   (צחוק, הלם, צעקה, התרגשות), עיניים פתוחות, מסתכל בערך למצלמה. לא תמונה מטושטשת או מתנועעת.
2. כתוב טקסט לטאמבנייל בעברית בשני חלקים, כמו בערוצי הקליפים הגדולים:
   text_top – שורה עליונה קצרה (1–2 מילים, למשל "הצ'אט", "זה היה", "פותח"),
   text_main – המילה/שתיים החזקות שיופיעו ענקיות בפס צבעוני, בדרך כלל עם "!" (למשל "השתגע!", "משוגע!", "תיבות!").
   ביחד זה משפט קצר ומסקרן. בלי אימוג'י. הטקסט **משלים** את הכותרת ולא חוזר עליה – הכותרת מספרת מה קרה,
   הטאמבנייל מראה את הרגש/הרגע (צופה רואה את שניהם ביחד, אז מילים כפולות = מקום מבוזבז).
   מקסימום 4 מילים בסך הכול – בטלפון טקסט ארוך לא נקרא. הצעה ראשונית: "{text}" – אפשר לשפר.
4. scene – באנגלית: תיאור של תמונת רקע דרמטית וצבעונית שמסמלת את מה שקורה בקליף, כמו בטאמבניילים
   של ערוצים גדולים (למשל "a glowing treasure chest overflowing with gold coins, cinematic lighting",
   "a GTA-style sports car escaping police cars at night, neon city"). בלי אנשים ובלי טקסט.
5. design – באנגלית: הוראות לאמן AI שיצייר את כל הטאמבנייל מחדש, כמו מעצב של יוטיובר גדול.
   הוא יקבל את התמונה של הסטרימר שבחרת (ואת המסך מהלייב). תאר: איזו הבעה מוגזמת (הלם/צחוק/צעקה) –
   נאמנה למה שבאמת קורה, מה מופיע מסביב שמספר את הסיפור של הקליף (חפצים, מכונית, כסף, דמות מהמשחק,
   חץ/עיגול אדום על משהו חשוב), רקע ותאורה. 2–4 משפטים, ממוקד וחזק. בלי טקסט ובלי אותיות בתמונה.
6. alt_text_top / alt_text_main – טקסט חלופי שונה לגמרי (זווית אחרת, באותו סגנון) – ננסה את שניהם ונבחר.
3. בחר צבע שמתאים לאווירה: green (כללי/Kick), red (דרמה/כעס/הלם), yellow (מצחיק),
   blue (רגוע/מידע), purple (מסתורי/משחק), orange (התרגשות)."""


def _ai_pick(frames: list, title: str, text: str, cfg: dict,
             kind: str = "פריימים מהמסך", avoid: str = "", about: str = "") -> dict | None:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        log.warning("🎨 אין מפתח Claude – הטאמבנייל נוצר בלי AI")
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
                                                                 title=title, text=text, kind=kind)
                        + (f"\n\nמה באמת קורה בקליף (בדקנו את כולו): {about}\n"
                           "הטקסט על הטאמבנייל והתמונה חייבים להתאים לזה – לא להמציא משהו שלא קורה בקליף."
                           if about else "")
                        + (f'\n\nזו יצירה מחדש: הטאמבנייל הקודם היה עם הטקסט "{avoid}" והמשתמש רצה משהו אחר. '
                           "כתוב טקסט אחר וחזק יותר, ואם יש תמונה טובה אחרת – בחר אותה." if avoid else "")})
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
        data["text"] = " ".join(x for x in (data["text_top"].strip(), data["text_main"].strip()) if x) or text
        log.info("🎨 AI בחר פריים %d, טקסט: %s, צבע: %s", data["best_frame"], data["text"], data["color"])
        return data
    except Exception as e:  # noqa: BLE001
        log.warning("AI לטאמבנייל נכשל (%s) – ממשיך בלי", e)
        return None


CLEAN_SCHEMA = {
    "type": "object",
    "properties": {
        "remove": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "what": {"type": "string"},
                    "in_front": {"type": "boolean"},
                    "x0": {"type": "integer"}, "y0": {"type": "integer"},
                    "x1": {"type": "integer"}, "y1": {"type": "integer"},
                },
                "required": ["what", "in_front", "x0", "y0", "x1", "y1"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["remove"],
    "additionalProperties": False,
}

CLEAN_PROMPT = """זו גזירה אוטומטית של סטרימר על רקע ירוק, בשביל טאמבנייל ליוטיוב.
לפעמים הגזירה תופסת בטעות דברים שהם לא האדם: מיקרופון, זרוע של מיקרופון, כיסא גיימינג (משענת/כנפיים
מאחורי הראש או הכתפיים), בובה, מנורה, טקסט/צ'אט/גרפיקה מהשידור, או חלק מאדם אחר.
סמן מלבן לכל דבר כזה שצריך למחוק. קואורדינטות 0–1000 יחסית לרוחב ולגובה של התמונה (0,0 = שמאל למעלה).
in_front=true אם החפץ נמצא לפני הגוף ומסתיר חלק ממנו (למשל מיקרופון מול הכתף/החזה),
in_front=false אם הוא מאחורי האדם או לידו (משענת כיסא, דברים ברקע).
אל תסמן: את הגוף, הפנים, השיער, הידיים, הבגדים, האוזניות או משקפיים – הם חלק מהאדם.
אם אין מה למחוק – החזר רשימה ריקה."""


def _erase_objects(person: Image.Image, boxes: list[tuple], face: tuple | None = None) -> Image.Image:
    """מוחק מהגזירה חפצים (מיקרופון, כיסא...) לפי מלבנים יחסיים (0..1),
    ומשלים את הגוף שהיה מאחוריהם (למשל הכתף מתחת למיקרופון) כדי שלא יישאר חור."""
    import cv2
    import numpy as np
    W, H = person.size
    rgb = np.array(person.convert("RGB"))
    a0 = np.array(person.getchannel("A")) > 128
    a = a0.copy()
    for b in boxes:
        x0, y0, x1, y1 = b[:4]
        in_front = b[4] if len(b) > 4 else True
        bx0, by0 = int(max(0, x0 - 0.02) * W), int(max(0, y0 - 0.02) * H)
        bx1, by1 = int(min(1, x1 + 0.02) * W), int(min(1, y1 + 0.02) * H)
        if bx1 - bx0 < 4 or by1 - by0 < 4:
            continue
        box = np.zeros_like(a)
        box[by0:by1, bx0:bx1] = True
        if face:  # אף פעם לא מוחקים את הפנים (גם אם המלבן קצת גדול מדי)
            fx, fy, fw, fh = face
            box[max(0, int(fy - fh * 0.2)):int(fy + fh * 1.15), max(0, int(fx - fw * 0.2)):int(fx + fw * 1.2)] = False
        kept = a & ~box
        # ממלאים רק איפה שיש גוף משני הצדדים ומתחת (כמו כתף מתחת למיקרופון),
        # ולא מעל קו הכתף – שם זה באמת רקע
        def top_at(cols):  # השורה העליונה של הגוף בתוך גובה המלבן, בעמודות שליד המלבן
            if cols.stop <= 0 or cols.start >= W:
                return None
            hit = np.where(kept[by0:by1, max(0, cols.start):min(W, cols.stop)].any(axis=1))[0]
            return by0 + int(hit[0]) if len(hit) else None
        tl = top_at(range(bx0 - 4, bx0))
        tr = top_at(range(bx1, bx1 + 4))
        if not in_front or (tl is None and tr is None):   # חפץ מאחורה – רק מוחקים
            fill = np.zeros_like(a)
        else:
            tl = tr if tl is None else tl
            tr = tl if tr is None else tr
            yy, xx = np.mgrid[0:H, 0:W]
            line = tl + (tr - tl) * (xx - bx0) / max(1, bx1 - bx0)   # קו הכתף מתחת לחפץ
            below = np.zeros_like(a)          # יש גוף איפשהו מתחת, באותה עמודה
            below[:, bx0:bx1] = np.flipud(np.logical_or.accumulate(np.flipud(kept[:, bx0:bx1]), axis=0))
            fill = box & (yy >= line) & below
        a = kept | fill
        if fill.any():                     # צובעים את המקום מחדש מהגוף שמסביב
            rgb = cv2.inpaint(rgb, ((box & ~kept) * 255).astype("uint8"), 15, cv2.INPAINT_TELEA)
    n, lab, st, _ = cv2.connectedComponentsWithStats(a.astype("uint8"))
    if n > 1:
        a = lab == 1 + int(np.argmax(st[1:, cv2.CC_STAT_AREA]))
    out = Image.fromarray(rgb).convert("RGBA")
    out.putalpha(Image.fromarray((a * 255).astype("uint8")).filter(ImageFilter.GaussianBlur(1.2)))
    bb = out.getchannel("A").getbbox()
    return out.crop(bb) if bb else person


def _ai_clean(person: Image.Image, cfg: dict) -> Image.Image:
    """Claude מסתכל על הגזירה ומסמן חפצים שנתפסו בטעות (מיקרופון, כיסא...) – והם נמחקים."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return person
    try:
        import anthropic
        prev = Image.new("RGB", person.size, (0, 200, 0))
        prev.paste(person, (0, 0), person)
        prev.thumbnail((900, 900))
        buf = io.BytesIO()
        prev.save(buf, "JPEG", quality=85)
        resp = anthropic.Anthropic().beta.messages.create(
            model=cfg.get("highlights", {}).get("claude_model", "claude-opus-5-5"),
            max_tokens=3000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": CLEAN_SCHEMA}},
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": base64.b64encode(buf.getvalue()).decode()}},
                {"type": "text", "text": CLEAN_PROMPT}]}],
        )
        if resp.stop_reason in ("refusal", "max_tokens"):
            return person
        items = json.loads(next(b.text for b in resp.content if b.type == "text"))["remove"]
        boxes = [(i["x0"] / 1000, i["y0"] / 1000, i["x1"] / 1000, i["y1"] / 1000, i["in_front"]) for i in items
                 if 0 <= i["x0"] < i["x1"] <= 1000 and 0 <= i["y0"] < i["y1"] <= 1000]
        # הגנה: לא מוחקים מלבן שמכסה את רוב התמונה (כנראה טעות)
        boxes = [b for b in boxes if (b[2] - b[0]) * (b[3] - b[1]) < 0.35]
        if boxes:
            log.info("🧽 מוחק מהטאמבנייל: %s", ", ".join(i["what"] for i in items)[:120])
            out = _erase_objects(person, boxes, person.info.get("face"))
            return out
    except Exception as e:  # noqa: BLE001
        log.warning("ניקוי הגזירה עם AI נכשל (%s)", e)
    return person


# ---------- הסרת רקע ----------

_rembg_session = None


BIREFNET = "birefnet-portrait"


def _strong_model_ok() -> str | None:
    """מודל הגזירה החזק (BiRefNet) מדויק בהרבה (מוריד כיסאות, שיער חד) אבל כבד:
    על כרטיס מסך – מהיר; על המעבד – צריך ~9GB זיכרון פנוי. מחזיר 'gpu' / 'cpu' / None."""
    try:
        import onnxruntime as ort
        if "CUDAExecutionProvider" in ort.get_available_providers():
            return "gpu"
    except Exception:  # noqa: BLE001
        return None
    try:
        import psutil
        if psutil.virtual_memory().available > 11 * 1024 ** 3:
            return "cpu"
    except Exception:  # noqa: BLE001
        pass
    return None


def _remove_bg(img: Image.Image) -> Image.Image | None:
    global _rembg_session
    try:
        from rembg import new_session, remove
    except Exception as e:  # noqa: BLE001
        log.warning("הסרת רקע לא זמינה (%s)", e)
        return None
    mode = _strong_model_ok()
    if mode:
        try:
            log.info("✂️ גוזר עם המודל המדויק (BiRefNet על ה%s; בפעם הראשונה מוריד ~1GB)",
                     "כרטיס מסך" if mode == "gpu" else "מעבד")
            providers = (["CUDAExecutionProvider", "CPUExecutionProvider"] if mode == "gpu"
                         else ["CPUExecutionProvider"])
            import onnxruntime as ort
            so = ort.SessionOptions()
            so.enable_cpu_mem_arena = False      # פחות זיכרון בשיא
            so.enable_mem_pattern = False
            sess = new_session(BIREFNET, providers=providers, sess_opts=so)
            try:
                return remove(img, session=sess)
            finally:
                del sess          # משחררים את הזיכרון מיד – לא להעמיס על ההקלטות והתמלול
                import gc
                gc.collect()
        except Exception as e:  # noqa: BLE001
            log.warning("המודל המדויק נכשל (%s) – עובר למודל הרגיל", str(e)[:150])
    try:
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
    d.ellipse([cx - fw * 1.3, fy - fh * 0.85, cx + fw * 1.3, fy + fh * 1.35], fill=255)
    # צוואר, כתפיים וגוף – מתרחב כלפי מטה (הגבולות האמיתיים נקבעים לפי הגזירה ומסגרת המצלמה)
    chin = fy + fh * 0.9
    d.polygon([(cx - fw * 0.9, chin), (cx + fw * 0.9, chin),
               (cx + fw * 2.5, chin + fh * 0.9), (cx + fw * 2.6, H), (cx - fw * 2.6, H),
               (cx - fw * 2.5, chin + fh * 0.9)], fill=255)
    return m.filter(ImageFilter.GaussianBlur(fw * 0.25))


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


def _frame_person(person: Image.Image) -> Image.Image:
    """מסגור "ראש וכתפיים": חותכים את הגוף מתחת לחזה, כדי שבטאמבנייל הפנים וההבעה יהיו גדולים.
    (אם הגוף נמשך עד הרצפה, הפנים יוצאים קטנים ולא רואים את ההבעה.)"""
    f = person.info.get("face")
    if not f:
        return person
    fx, fy, fw, fh = f
    bottom = int(fy + fh * 4.2)
    if bottom >= person.height * 0.95:
        return person
    cut = person.crop((0, 0, person.width, bottom))
    bb = cut.getchannel("A").getbbox()
    if not bb:
        return person
    out = cut.crop(bb)
    out.info["face"] = (fx - bb[0], fy - bb[1], fw, fh)
    return out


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
    bb = a.getbbox()
    res = out.crop(bb)
    res.info["face"] = (face[0] - bb[0], face[1] - bb[1], face[2], face[3])
    return res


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


def _two_lines(text: str) -> tuple[str, str]:
    """שורה עליונה קטנה + המילים החזקות (בדרך כלל האחרונות) לפס הצבעוני."""
    if "|" in text:
        a, b = text.split("|", 1)
        return a.strip(), b.strip()
    w = text.split()
    if len(w) <= 1:
        return "", text.strip()
    k = 1 if len(w) <= 3 else 2
    return " ".join(w[:-k]), " ".join(w[-k:])


def _fit_font(draw, text: str, cfg: dict, max_w: int, max_size: int, min_size: int = 40):
    for size in range(max_size, min_size, -4):
        f = _font(cfg, size)
        if draw.textbbox((0, 0), _rtl(text), font=f, stroke_width=size // 9)[2] <= max_w:
            return f
    return _font(cfg, min_size)


def _any_face_shots(frames: list) -> list[tuple]:
    """כשלא מזהים את הסטרימר לפי תמונה/מצלמה: הפרצוף הכי גדול וחד בפריימים של הקליף."""
    from . import faces
    out = []
    for p in frames:
        im = Image.open(p).convert("RGB")
        Wf, Hf = im.size
        for x, y, w, h, conf in faces.detect(im):
            if conf < 0.8 or w < Wf * 0.035:
                continue
            x0, y0 = max(0, x - w * 1.4), max(0, y - h * 0.9)
            x1, y1 = min(Wf, x + w * 2.4), min(Hf, y + h * 3.0)
            crop = im.crop((int(x0), int(y0), int(x1), int(y1)))
            out.append((w * conf, crop, (x - int(x0), y - int(y0), w, h)))
    out.sort(key=lambda t: -t[0])
    return [(c, f) for _, c, f in out[:6]]


def _generated_bg(scene: str, cfg: dict) -> Image.Image | None:
    """רקע שנוצר ב-AI ליצירת תמונות (OpenAI gpt-image-1) – רק אם הוגדר מפתח. בערך 4–6 סנט לתמונה."""
    key = cfg.get("thumbnail", {}).get("image_api_key")
    if not key or not scene:
        return None
    try:
        import urllib.request
        prompt = (f"YouTube thumbnail background, {scene}. Vivid saturated colors, high contrast, dramatic "
                  "cinematic lighting, sharp details, wide 16:9 composition with the main object on the right "
                  "side and empty space on the left. No people, no faces, no text, no letters, no logos.")
        req = urllib.request.Request(
            "https://api.openai.com/v1/images/generations",
            json.dumps({"model": "gpt-image-1", "prompt": prompt, "size": "1536x1024",
                        "quality": cfg["thumbnail"].get("image_quality", "medium"), "n": 1}).encode(),
            {"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=180) as r:
            data = json.loads(r.read())
        img = Image.open(io.BytesIO(base64.b64decode(data["data"][0]["b64_json"]))).convert("RGB")
        log.info("🖼️ נוצר רקע AI לטאמבנייל: %s", scene[:80])
        return img
    except Exception as e:  # noqa: BLE001
        log.warning("יצירת רקע AI נכשלה (%s) – משתמש בתמונה מהלייב", e)
        return None


JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "best": {"type": "integer"},
        "second": {"type": "integer"},
        "match": {"type": "integer"},
        "reason": {"type": "string"},
    },
    "required": ["best", "second", "match", "reason"],
    "additionalProperties": False,
}

JUDGE_PROMPT = """אתה עורך ראשי של ערוץ קליפים גדול ביוטיוב. מצורפות {n} אפשרויות טאמבנייל (0 עד {last})
לסרטון "{title}".
מה באמת קורה בסרטון: {about}

בחר את האפשרות הכי טובה, לפי הסדר הזה:
1. מתאים לסרטון – הטקסט וההבעה מתארים את מה שבאמת קורה, לא מבטיח משהו שלא יהיה (קליקבייט שקרי = אנשים
   יוצאים מהר ויוטיוב מפסיק להמליץ).
2. בולט בגודל קטן (כמו בטלפון): פנים גדולות עם רגש חזק, טקסט קריא, ניגודיות, לא עמוס.
3. מסקרן – גורם לרצות ללחוץ ולגלות מה קרה.
תפסול אפשרות עם פנים חתוכות לא טוב, מטושטשת, עיניים עצומות, או טקסט שלא מתאים.
בתמונה האחרונה כל האפשרויות מוקטנות לגודל האמיתי בטלפון (כמו ברשימת ההמלצות) – תבדוק שם מה עדיין קריא ובולט.
second – האפשרות השנייה הכי טובה, ששונה מהראשונה (טקסט או תמונה אחרים) – ננסה אותה אם הסרטון לא יתפוס.
אם יש רק שתיים – second היא השנייה.
match – כמה הנבחרת מתאימה לסרטון (1–10). reason – משפט קצר בעברית למה בחרת."""


def _judge(cands: list, title: str, about: str, cfg: dict) -> tuple[int, int | None]:
    """Claude בוחר את הטאמבנייל הכי טוב מבין האפשרויות – גם לפי כמה הוא מושך וגם כמה הוא מתאים לסרטון."""
    if len(cands) < 2 or not os.environ.get("ANTHROPIC_API_KEY"):
        return 0, (1 if len(cands) > 1 else None)
    try:
        import anthropic
        content = []
        for i, c in enumerate(cands):
            im = c["img"].copy()
            im.thumbnail((640, 360))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=85)
            content.append({"type": "text", "text": f"אפשרות {i} ({c['what']}):"})
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                        "data": base64.b64encode(buf.getvalue()).decode()}})
        strip = Image.new("RGB", (len(cands) * 178 + 10, 112), (15, 15, 15))   # גודל טלפון: 168x94
        for i, c in enumerate(cands):
            strip.paste(c["img"].resize((168, 94), Image.LANCZOS), (10 + i * 178, 9))
        buf = io.BytesIO()
        strip.save(buf, "JPEG", quality=90)
        content.append({"type": "text", "text": "כל האפשרויות בגודל של טלפון (משמאל לימין: 0, 1, 2...):"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                    "data": base64.b64encode(buf.getvalue()).decode()}})
        content.append({"type": "text", "text": JUDGE_PROMPT.format(n=len(cands), last=len(cands) - 1,
                                                                    title=title, about=about or title)})
        resp = anthropic.Anthropic().beta.messages.create(
            model=cfg.get("highlights", {}).get("claude_model", "claude-opus-5-5"),
            max_tokens=3000, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            thinking={"type": "adaptive"},
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": JUDGE_SCHEMA}},
            messages=[{"role": "user", "content": content}])
        if resp.stop_reason in ("refusal", "max_tokens"):
            return 0
        d = json.loads(next(b.text for b in resp.content if b.type == "text"))
        best = d["best"] if 0 <= d["best"] < len(cands) else 0
        second = d.get("second", -1)
        if not 0 <= second < len(cands) or second == best:
            second = next(i for i in range(len(cands)) if i != best)
        log.info("🏆 בחרתי טאמבנייל %d מתוך %d (התאמה לסרטון %s/10): %s", best + 1, len(cands), d["match"], d["reason"])
        return best, second
    except Exception as e:  # noqa: BLE001
        log.warning("בחירת הטאמבנייל הכי טוב נכשלה (%s) – לוקח את הראשון", e)
        return 0, 1


def _ai_full_bg(person_shot: Image.Image, screen: Image.Image | None, design: str, cfg: dict) -> Image.Image | None:
    """כמו OpusClip וכלי הטאמבניילים של היוטיוברים: מודל תמונות מצייר את כל הטאמבנייל מחדש
    עם הפנים האמיתיות של הסטרימר (לפי התמונה שלו) לפי עיצוב ש-Claude כתב. הטקסט העברי מתווסף אחר כך."""
    tcfg = cfg.get("thumbnail", {})
    key = tcfg.get("image_api_key")
    if not key or not design or not tcfg.get("full_ai", True):
        return None
    try:
        import urllib.request
        import uuid

        def jpg(im: Image.Image) -> bytes:
            im = im.convert("RGB")
            im.thumbnail((1024, 1024))
            b = io.BytesIO()
            im.save(b, "JPEG", quality=90)
            return b.getvalue()
        prompt = ("Create a professional, viral YouTube thumbnail (16:9 landscape) in the style of top gaming/"
                  "streamer clip channels. The person from the FIRST image is the star: keep the face, hair, facial hair "
                  "and identity exactly the same (it must clearly be the same real person), photorealistic, "
                  "large on the LEFT half of the frame, head and shoulders, very expressive. "
                  + ("The second image shows what was on the stream screen – use it as context for the scene. "
                     if screen is not None else "")
                  + f"Design: {design} "
                  "Ultra vivid saturated colors, high contrast, strong rim light around the person, depth, sharp "
                  "focus, clean composition. Keep the BOTTOM-RIGHT area simple and uncluttered (text will be "
                  "added there later). Absolutely NO text, letters, numbers, words, logos or watermarks.")
        boundary = uuid.uuid4().hex
        fields = {"model": tcfg.get("image_model", "gpt-image-1"), "prompt": prompt, "size": "1536x1024",
                  "quality": tcfg.get("image_quality", "medium"), "input_fidelity": "high", "n": "1"}
        body = b"".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                        for k, v in fields.items())
        for i, im in enumerate([person_shot] + ([screen] if screen is not None else [])):
            body += (f'--{boundary}\r\nContent-Disposition: form-data; name="image[]"; filename="i{i}.jpg"\r\n'
                     "Content-Type: image/jpeg\r\n\r\n").encode() + jpg(im) + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        req = urllib.request.Request("https://api.openai.com/v1/images/edits", body,
                                     {"Content-Type": f"multipart/form-data; boundary={boundary}",
                                      "Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=240) as r:
            data = json.loads(r.read())
        img = Image.open(io.BytesIO(base64.b64decode(data["data"][0]["b64_json"]))).convert("RGB")
        log.info("🎨 טאמבנייל AI מלא (כמו OpusClip): %s", design[:90])
        return _cover(img)
    except Exception as e:  # noqa: BLE001
        msg = e.read().decode(errors="ignore")[:300] if hasattr(e, "read") else str(e)
        log.warning("🎨 טאמבנייל AI מלא נכשל (%s) – עושה טאמבנייל רגיל", msg)
        return None


def _scene_bg(frame: Image.Image, cam: tuple | None) -> Image.Image:
    """רקע חי מהלייב (המשחק/מה שעל המסך), בלי חלון המצלמה – כדי שהסטרימר לא יופיע פעמיים."""
    img = frame
    if cam:
        x0, y0, x1, y1 = (int(v * (frame.width if i % 2 == 0 else frame.height)) for i, v in enumerate(cam))
        # לוקחים את הצד הגדול יותר שבלי המצלמה
        cand = [(0, 0, x0, frame.height), (x1, 0, frame.width, frame.height),
                (0, 0, frame.width, y0), (0, y1, frame.width, frame.height)]
        best = max(cand, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]) if (b[2] - b[0]) > 200 and (b[3] - b[1]) > 150 else 0)
        if (best[2] - best[0]) * (best[3] - best[1]) > frame.width * frame.height * 0.3:
            img = frame.crop(best)
    bg = _cover(img)
    bg = ImageEnhance.Color(bg).enhance(1.6)
    bg = ImageEnhance.Contrast(bg).enhance(1.25)
    return bg.filter(ImageFilter.GaussianBlur(2.5))


def _style_pro(frame: Image.Image, person: Image.Image, text: str, cfg: dict, palette: tuple,
               badge: str | None, cam: tuple | None = None, logo: Image.Image | None = None) -> Image.Image:
    """בסגנון ערוצי הקליפים הגדולים: פרצוף ענק בצד, רקע צבעוני מהלייב,
    שורה לבנה קטנה + מילה ענקית צהובה על פס אדום משופע בפינה."""
    acc = _hex(palette[0])
    bg = _scene_bg(frame, cam)
    # הארה בצבע מאחורי הראש + כהות בשוליים
    cx, cy = int(W * 0.33), int(H * 0.4)
    glow = Image.new("L", (W, H), 0)
    ImageDraw.Draw(glow).ellipse([cx - 420, cy - 380, cx + 420, cy + 380], fill=150)
    bg = Image.composite(Image.new("RGB", (W, H), acc), bg, glow.filter(ImageFilter.GaussianBlur(120)))
    vign = Image.radial_gradient("L").resize((W, H)).point(lambda v: max(0, int((v - 110) * 1.3)))
    bg = Image.composite(Image.new("RGB", (W, H), (0, 0, 0)), bg, vign).convert("RGBA")

    # הסטרימר: ענק, משמאל, חתוך בתחתית (ראש בערך ב-8% מלמעלה)
    face = person.info.get("face")
    scale = H * 1.08 / person.height
    if face:  # הפנים בגובה ~40% מהטאמבנייל – כמו בערוצים הגדולים
        scale = max(scale, H * 0.34 / face[3])
        scale = min(scale, H * 1.6 / person.height)
    p = _pop(person.convert("RGBA")).resize((int(person.width * scale), int(person.height * scale)), Image.LANCZOS)
    p = ImageEnhance.Brightness(p).enhance(1.08)
    if face:
        fx = (face[0] + face[2] / 2) * scale
        fy = face[1] * scale
        px, py = int(W * 0.30 - fx), int(H * 0.30 - fy)   # פנים בשליש העליון, ראש לא נחתך
    else:
        px, py = int(W * 0.30 - p.width / 2), H - p.height
    py = max(py, H - p.height)          # שלא יישאר רווח מתחת לגוף
    px = max(min(px, W // 2 - p.width // 3), -p.width // 3)
    a = p.getchannel("A")
    # אור מסביב (rim light) בצבע + צל רך מאחור
    rim = a.filter(ImageFilter.MaxFilter(9)).filter(ImageFilter.GaussianBlur(10))
    shadow = a.filter(ImageFilter.GaussianBlur(25))
    bg.paste(Image.new("RGBA", p.size, (0, 0, 0, 255)), (px + 20, py + 10), shadow.point(lambda v: v * 0.7))
    bg.paste(Image.new("RGBA", p.size, (255, 255, 255, 255)), (px, py), rim.point(lambda v: v * 0.55))
    bg.alpha_composite(p, (px, py))

    return _pro_finish(bg, text, cfg, palette, badge, logo)


def _pro_finish(bg: Image.Image, text: str, cfg: dict, palette: tuple, badge: str | None,
                logo: Image.Image | None, max_w_frac: float = 0.56) -> Image.Image:
    """הטקסט בסגנון ערוצי הקליפים (שורה לבנה + מילה צהובה על פס אדום) + לוגו + תג הסטרימר."""
    bg = bg.convert("RGBA")
    # טקסט: למטה מימין
    top, main = _two_lines(text)
    d = ImageDraw.Draw(bg)
    right, max_w = W - 34, int(W * max_w_frac)
    mf = _fit_font(d, main, cfg, max_w - 60, 200, 60)
    ms = mf.size
    sw = max(6, ms // 9)
    mb = d.textbbox((0, 0), _rtl(main), font=mf, stroke_width=sw)
    mw, mh = mb[2] - mb[0], mb[3] - mb[1]
    by1 = H - 40
    by0 = by1 - mh - 34
    # פס משופע אדום (או בצבע) מאחורי המילה הראשית
    band_col = (225, 18, 28)
    band = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    bd = ImageDraw.Draw(band)
    bx0 = right - mw - 50
    bd.polygon([(bx0 + 40, by0 + 4), (right + 14, by0 - 10), (right - 10, by1 + 8), (bx0 - 6, by1)],
               fill=band_col + (255,), outline=(0, 0, 0, 255))
    band = band.rotate(-3, resample=Image.BICUBIC, center=(right - mw // 2, (by0 + by1) // 2))
    bsh = band.getchannel("A").filter(ImageFilter.GaussianBlur(12))
    bg.paste(Image.new("RGBA", (W, H), (0, 0, 0, 255)), (8, 12), bsh.point(lambda v: v * 0.6))
    bg.alpha_composite(band)
    main_col = (255, 214, 0)
    tl = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    td = ImageDraw.Draw(tl)
    tx = right - 25 - mw - mb[0]
    ty = by0 + (by1 - by0 - mh) // 2 - mb[1]
    td.text((tx, ty), _rtl(main), font=mf, fill=main_col, stroke_width=sw, stroke_fill="black")
    if top:
        tf = _fit_font(d, top, cfg, max_w - 40, int(ms * 0.72), 50)
        tsw = max(5, tf.size // 9)
        tb = td.textbbox((0, 0), _rtl(top), font=tf, stroke_width=tsw)
        td.text((right - 40 - (tb[2] - tb[0]) - tb[0], by0 - (tb[3] - tb[1]) - 6 - tb[1]), _rtl(top), font=tf,
                fill="white", stroke_width=tsw, stroke_fill="black")
    tl = tl.rotate(-3, resample=Image.BICUBIC, center=(right - mw // 2, (by0 + by1) // 2))
    tsh = tl.getchannel("A").filter(ImageFilter.GaussianBlur(6))
    bg.paste(Image.new("RGBA", (W, H), (0, 0, 0, 255)), (6, 9), tsh.point(lambda v: v * 0.8))
    bg.alpha_composite(tl)

    # לוגו הערוץ קטן בפינה (כמו סימן מים)
    if logo is not None:
        lg = logo.convert("RGBA")
        lg.thumbnail((96, 96))
        m = Image.new("L", lg.size, 0)
        ImageDraw.Draw(m).ellipse([0, 0, lg.width - 1, lg.height - 1], fill=235)
        bg.paste(lg, (22, H - lg.height - 22), m)
    bg = bg.convert("RGB")
    if badge:
        _badge(bg, badge, cfg, palette[0], left=False)
    return bg


def _style_scene(frame: Image.Image, text: str, cfg: dict, palette: tuple, badge: str | None,
                 logo: Image.Image | None = None) -> Image.Image:
    """אין פרצוף ברור: מה שקרה על המסך, מוגדל וחי, עם אותו טקסט מקצועי (לא סתם תמונה עם כיתוב)."""
    img = _cover(frame)
    w, h = img.size
    img = img.crop((int(w * 0.06), int(h * 0.06), int(w * 0.94), int(h * 0.94))).resize((W, H), Image.LANCZOS)
    img = ImageEnhance.Color(img).enhance(1.55)
    img = ImageEnhance.Contrast(img).enhance(1.2).filter(ImageFilter.UnsharpMask(radius=2, percent=90))
    vign = Image.radial_gradient("L").resize((W, H)).point(lambda v: max(0, int((v - 120) * 1.4)))
    img = Image.composite(Image.new("RGB", (W, H), (0, 0, 0)), img, vign)
    # כהות מאחורי הטקסט כדי שיקפוץ
    shade = Image.linear_gradient("L").resize((W, H)).point(lambda v: max(0, (v - 110) * 255 // 300))
    img = Image.composite(Image.new("RGB", (W, H), (0, 0, 0)), img, shade)
    return _pro_finish(img, text, cfg, palette, badge, logo, max_w_frac=0.8)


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
                   work: Path | None = None, slug: str | None = None, redo: str = "", about: str = "",
                   paid_ai: bool = True) -> dict:
    """יוצר טאמבנייל. מחזיר את מה שה-AI בחר (טקסט/צבע/סגנון) כדי לשמור בקליף.

    חשוב: על הטאמבנייל מופיע רק הסטרימר עצמו. המערכת מזהה את הפנים שלו
    (לפי תמונה שלו, או מי שמופיע הכי הרבה בלייב) ומדלגת על אורחים, אנשים בשיחה ודמויות במשחק.
    """
    from . import faces

    tcfg = cfg.get("thumbnail", {})
    want_cut = tcfg.get("cutout", True)
    use_ai = use_ai and (tcfg.get("use_ai", True) or bool(redo))  # "טאמבנייל חדש עם AI" – תמיד עם AI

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
        frames = _frames(video, start, end, 12, Path(td), jitter=bool(redo))
        if not frames:
            raise RuntimeError("לא הצלחתי לחלץ פריימים מהווידאו")
        ranked_frames = sorted(frames, key=_score, reverse=True)[:6]
        bg_frame = Image.open(ranked_frames[0]).convert("RGB")
        bg_frame.load()
        screens = [Image.open(p).convert("RGB") for p in ranked_frames[:3]]

        shots: list[tuple] = []  # (תמונה, מרכז הפנים או None)
        if ref is not None:
            shots = faces.shots_of(video, start, end, ref)
            if redo:  # מערבבים בין 10 הטובות – כדי לקבל אפשרות אחרת, אבל עדיין איכותית
                shots = random.sample(shots[:10], len(shots[:10]))
            shots = shots[:6]
            if not shots:  # בקליף הזה לא רואים אותו – לוקחים מכל ההקלטה
                from .media import duration
                shots = faces.shots_of(video, 0, duration(video), ref, n=30)[:6]
            if not shots:
                log.info("לא מצאתי תמונה טובה של הסטרימר – טאמבנייל בלי פרצוף")
        elif want_cut and work:
            cam = faces.find_cam(video, work)
            if cam:
                shots = [(c, None) for c in faces.streamer_shots(video, start, end, cam)[:6]]
        if not shots and ref is None and want_cut:
            try:  # אין תמונת הסטרימר ואין מצלמה קבועה – לוקחים את הפרצוף הכי גדול וחד בקליף
                shots = _any_face_shots(ranked_frames)
            except Exception as e:  # noqa: BLE001
                log.debug("any face: %s", e)

        if shots:
            ai = _ai_pick([s[0] for s in shots], title or text, text, cfg,
                          kind="תמונות של הסטרימר", avoid=redo, about=about) if use_ai else None
            shot, focus = shots[ai["best_frame"]] if ai else shots[0]
        else:
            ai = _ai_pick(ranked_frames, title or text, text, cfg, avoid=redo, about=about) if use_ai else None
            if ai:
                bg_frame = Image.open(ranked_frames[ai["best_frame"]]).convert("RGB")
                bg_frame.load()
            shot, focus = None, None

    final_text = ai["text"] if ai else text
    alt_text = ""
    if ai:
        alt_text = " ".join(x for x in (ai.get("alt_text_top", "").strip(), ai.get("alt_text_main", "").strip()) if x)
        palette = PALETTES[ai["color"]]
    else:
        palette = (tcfg.get("accent_color", "#53FC18"),) + PALETTES["green"][1:]
    pro = tcfg.get("style", "pro") == "pro"
    if pro and not ai:
        palette = PALETTES["yellow"]
    logo = None
    try:
        from .intro import channel_logo
        logo = channel_logo(cfg)
    except Exception:  # noqa: BLE001
        pass
    cam = None
    try:
        cam = (faces.find_cam(video, work) or {}).get("box") if work else None
    except Exception:  # noqa: BLE001
        pass

    def person_of(sh, fc):
        try:  # שום תקלה בגזירה לא משאירה קליף בלי טאמבנייל
            big = _enhance_small(sh)
            if fc is not None:
                k = big.height / sh.height
                pp = _cutout_at(big, tuple(v * k for v in fc))
            else:
                pp = _cutout(big)
            if pp is None:
                return None
            pp = _frame_person(pp)
            return _ai_clean(pp, cfg) if use_ai else pp
        except Exception as e:  # noqa: BLE001
            log.warning("גזירת הסטרימר נכשלה (%s) – טאמבנייל בלי גזירה", e)
            return None

    person = person_of(shot, focus) if shot is not None else None

    cands: list[dict] = []   # כל האפשרויות – בחינם (חוץ מהציור ב-AI אם יש מפתח)

    def add(img, style, txt, what):
        cands.append({"img": img, "style": style, "text": txt, "what": what})

    if pro and ai and shot is not None and paid_ai:
        full = _ai_full_bg(shot, bg_frame if person is not None else None, ai.get("design", ""), cfg)
        if full is not None:
            add(_pro_finish(full, final_text, cfg, palette, badge, logo), "full_ai", final_text, "מצויר ב-AI")
    gen = _generated_bg(ai.get("scene", "") if ai and paid_ai else "", cfg) if pro else None
    if person is not None and pro:
        bgs = (gen, None) if gen is not None else (bg_frame, cam)
        add(_style_pro(bgs[0], person, final_text, cfg, palette, badge, cam=bgs[1], logo=logo),
            "pro", final_text, "פרצוף + מה שהיה על המסך")
        many = tcfg.get("candidates", True) and use_ai and paid_ai
        if many and alt_text and alt_text != final_text:   # אותה תמונה, טקסט אחר
            add(_style_pro(bgs[0], person, alt_text, cfg, palette, badge, cam=bgs[1], logo=logo),
                "pro", alt_text, "פרצוף + טקסט חלופי")
        if many and len(shots) > 1:    # תמונה אחרת של הסטרימר (הבעה אחרת)
            j = next((k for k in range(len(shots)) if shots[k][0] is not shot), None)
            p2 = person_of(*shots[j]) if j is not None else None
            if p2 is not None:
                bg2 = screens[1] if len(screens) > 1 else bg_frame
                add(_style_pro(bg2, p2, final_text, cfg, PALETTES.get("yellow", palette), badge, cam=cam, logo=logo),
                    "pro", final_text, "הבעה אחרת של הסטרימר")
        if many:    # בלי פרצוף – רק מה שקרה על המסך (טוב כשהמסך הוא הסיפור: כתבה, משחק)
            add(_style_scene(bg_frame, alt_text or final_text, cfg, palette, badge, logo),
                "scene", alt_text or final_text, "רק המסך מהלייב")
    elif person is not None:
        add(_style_ai(bg_frame, person, final_text, cfg, palette, badge), "ai", final_text, "פרצוף")
    elif pro:
        add(_style_scene(gen if gen is not None else bg_frame, final_text, cfg, palette, badge, logo),
            "scene", final_text, "המסך מהלייב")
        if use_ai and paid_ai and alt_text and alt_text != final_text and len(screens) > 1:
            add(_style_scene(screens[1], alt_text, cfg, palette, badge, logo), "scene", alt_text, "רגע אחר + טקסט חלופי")
    else:
        add(_style_classic(bg_frame, final_text, cfg, palette[0], badge), "classic", final_text, "רגיל")

    bi, si = _judge(cands, title or text, about, cfg) if len(cands) > 1 else (0, None)
    best = cands[bi]
    img, style, final_text = best["img"], best["style"], best["text"]
    save_jpeg(img, out)
    res = {"thumbnail_text": final_text, "thumb_style": style, "thumb_ai": bool(ai)}
    if si is not None:   # השנייה הכי טובה נשמרת – מבחן A/B ינסה אותה אם הסרטון לא יתפוס
        alt = out.with_name(out.stem + "_alt.jpg")
        try:
            save_jpeg(cands[si]["img"], alt)
            res["thumbnail_alt"] = str(alt)
        except OSError:
            pass
    return res


def save_jpeg(img: Image.Image, out: Path) -> None:
    """איכות מקסימלית – אבל יוטיוב לא מקבל טאמבנייל מעל 2MB, אז מורידים איכות רק אם צריך.
    בונים בזיכרון וכותבים בסוף – כדי שלעולם לא יישאר קובץ ריק/שבור."""
    import io
    img = img.convert("RGB")
    data = b""
    for im in (img, img.resize((1280, 720), Image.LANCZOS)):
        for q, sub in ((95, 0), (92, 0), (90, 2), (85, 2), (78, 2)):
            buf = io.BytesIO()
            try:
                im.save(buf, "JPEG", quality=q, subsampling=sub, optimize=True)
            except OSError:   # Pillow נכשל ב-optimize על תמונות כבדות
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=q, subsampling=sub)
            data = buf.getvalue()
            if len(data) < 1_900_000:
                break
        if len(data) < 1_900_000:
            break
    tmp = Path(out).with_suffix(".tmp.jpg")
    tmp.write_bytes(data)
    tmp.replace(out)


_THUMB_LOCK = __import__("threading").Lock()


def make_thumbnail(*args, **kwargs) -> dict:
    """עוטף: כשמעבדים כמה הקלטות במקביל – טאמבנייל אחד בכל פעם (מודלי הפנים משותפים)."""
    with _THUMB_LOCK:
        try:
            return _make_thumbnail(*args, **kwargs)
        except Exception as e:  # noqa: BLE001
            # רשת ביטחון: לפחות טאמבנייל פשוט ויפה מפריים של הקליף – אף פעם לא קליף בלי תמונה
            log.warning("הטאמבנייל המלא נכשל (%s) – יוצר טאמבנייל פשוט", e)
            video, start, end, text, out, cfg = args[:6]
            with tempfile.TemporaryDirectory() as td:
                frames = _frames(Path(video), start, end, 6, Path(td))
                if not frames:
                    raise
                frame = Image.open(sorted(frames, key=_score, reverse=True)[0]).convert("RGB")
                frame.load()
            save_jpeg(_style_scene(frame, text, cfg, PALETTES["yellow"], kwargs.get("badge")), Path(out))
            return {"thumbnail_text": text, "thumb_style": "scene", "thumb_ai": False}
