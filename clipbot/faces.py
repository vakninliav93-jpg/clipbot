"""מציאת הפרצוף של הסטרימר עצמו (המצלמה שלו) – ולא דמויות מהמשחק או אנשים אחרים על המסך.

הרעיון: המצלמה של הסטרימר נמצאת כמעט תמיד באותו מקום במסך לאורך כל הלייב,
בזמן שדמויות במשחק זזות. דוגמים הרבה פריימים מההקלטה, מוצאים פרצופים,
ולוקחים את המיקום שחוזר הכי הרבה פעמים – זו המצלמה.
"""
from __future__ import annotations

import json
import logging
import subprocess
import tempfile
from pathlib import Path

from PIL import Image

log = logging.getLogger("clipbot.faces")
MODEL = Path(__file__).parent / "models" / "yunet.onnx"


def _cv():
    import cv2
    import numpy as np
    return cv2, np


def detect(img: Image.Image) -> list[tuple[float, float, float, float, float]]:
    """פרצופים בתמונה: [(x, y, w, h, ביטחון)] בפיקסלים."""
    cv2, np = _cv()
    arr = cv2.cvtColor(np.array(img.convert("RGB")), cv2.COLOR_RGB2BGR)
    h, w = arr.shape[:2]
    if MODEL.exists():
        try:
            det = cv2.FaceDetectorYN.create(str(MODEL), "", (w, h), 0.75, 0.3, 50)
            _, faces = det.detect(arr)
            if faces is None:
                return []
            return [(float(f[0]), float(f[1]), float(f[2]), float(f[3]), float(f[14])) for f in faces]
        except Exception as e:  # noqa: BLE001
            log.debug("YuNet failed: %s", e)
    try:  # גיבוי
        cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        gray = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
        return [(float(x), float(y), float(fw), float(fh), 0.8)
                for (x, y, fw, fh) in cascade.detectMultiScale(gray, 1.15, 6, minSize=(28, 28))]
    except Exception:  # noqa: BLE001
        return []


def sharpness(img: Image.Image) -> float:
    cv2, np = _cv()
    gray = cv2.cvtColor(np.array(img.convert("RGB")), cv2.COLOR_RGB2GRAY)
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def _sample(video: Path, n: int, tmp: Path, start: float = 0, end: float | None = None) -> list[Image.Image]:
    from .media import duration
    if end is None:
        end = duration(video)
    out = []
    for i in range(n):
        t = start + (end - start) * (i + 0.5) / n
        p = tmp / f"s{i:03d}.jpg"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "fatal", "-ss", f"{t:.2f}", "-i", str(video),
                        "-frames:v", "1", "-q:v", "2", str(p)], check=False)
        if p.exists():
            im = Image.open(p).convert("RGB")
            im.load()
            out.append(im)
    return out


def find_cam(video: Path, work: Path) -> dict | None:
    """מחזיר {'box': [x0,y0,x1,y1] יחסי (0..1)} של אזור המצלמה של הסטרימר, או None. נשמר במטמון."""
    work.mkdir(parents=True, exist_ok=True)
    cache = work / "cam.json"
    if cache.exists():
        data = json.loads(cache.read_text())
        return data or None
    with tempfile.TemporaryDirectory() as td:
        frames = _sample(video, 40, Path(td))
    hits = []  # (cx, cy, w, h) יחסי
    for im in frames:
        W, H = im.size
        for x, y, w, h, _ in detect(im):
            if w * h < (W * H) * 0.0008:  # קטן מדי
                continue
            hits.append(((x + w / 2) / W, (y + h / 2) / H, w / W, h / H))
    result = None
    if hits:
        # מוצאים את המיקום שחוזר הכי הרבה (באותו מקום ±6% מהמסך)
        best, best_n = None, 0
        for c in hits:
            group = [h for h in hits if abs(h[0] - c[0]) < 0.06 and abs(h[1] - c[1]) < 0.06]
            if len(group) > best_n:
                best, best_n = group, len(group)
        if best_n >= max(4, len(frames) * 0.2):
            cx = sum(g[0] for g in best) / best_n
            cy = sum(g[1] for g in best) / best_n
            fw = max(g[2] for g in best)
            fh = max(g[3] for g in best)
            # ראש + כתפיים: רוחב ×3.2, מעל הפנים ×1.1, מתחת ×2.6
            x0, x1 = cx - fw * 1.6, cx + fw * 1.6
            y0, y1 = cy - fh * 2.0, cy + fh * 2.6
            result = {"box": [max(0, x0), max(0, y0), min(1, x1), min(1, y1)], "hits": best_n,
                      "frames": len(frames)}
            log.info("📷 נמצאה המצלמה של הסטרימר (%d/%d פריימים)", best_n, len(frames))
    if result is None:
        log.info("📷 לא נמצאה מצלמה קבועה של הסטרימר בהקלטה הזו")
    cache.write_text(json.dumps(result or {}))
    return result


def cam_crop(img: Image.Image, cam: dict) -> Image.Image:
    W, H = img.size
    x0, y0, x1, y1 = cam["box"]
    return img.crop((int(x0 * W), int(y0 * H), int(x1 * W), int(y1 * H)))


def streamer_shots(video: Path, start: float, end: float, cam: dict, n: int = 20) -> list[Image.Image]:
    """תמונות של הסטרימר בלבד (חיתוך המצלמה) מתוך הקליף, מסודרות מהטובה לגרועה."""
    with tempfile.TemporaryDirectory() as td:
        frames = _sample(video, n, Path(td), start, end)
    scored = []
    for im in frames:
        crop = cam_crop(im, cam)
        faces = detect(crop)
        if not faces:
            continue  # הסטרימר לא במצלמה ברגע הזה (זז/הסתובב)
        x, y, w, h, conf = max(faces, key=lambda f: f[2] * f[3])
        face = crop.crop((int(x), int(y), int(x + w), int(y + h)))
        scored.append((conf * 2 + min(sharpness(face), 400) / 400, crop))
    scored.sort(key=lambda s: -s[0])
    return [c for _, c in scored]


# ---------- זיהוי מי זה (רק הסטרימר עצמו, לא אורחים / אנשים בשיחה) ----------

SFACE = Path(__file__).parent / "models" / "sface.onnx"
SFACE_URL = ("https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/"
             "face_recognition_sface/face_recognition_sface_2021dec.onnx")
SAME_PERSON = 0.40  # סף דמיון (קוסינוס). 0.363 הוא הסף המומלץ – קצת יותר מחמיר כדי לא לטעות
_rec = None


def _recognizer():
    """מודל זיהוי פנים (SFace). יורד פעם אחת (~37MB)."""
    global _rec
    if _rec is not None:
        return _rec
    cv2, _ = _cv()
    if not SFACE.exists():
        import urllib.request
        log.info("מוריד מודל לזיהוי הסטרימר (פעם אחת, ~37MB)...")
        tmp = SFACE.with_suffix(".part")
        urllib.request.urlretrieve(SFACE_URL, tmp)
        tmp.replace(SFACE)
    _rec = cv2.FaceRecognizerSF.create(str(SFACE), "")
    return _rec


def faces_with_ids(img: Image.Image) -> list[tuple]:
    """[(x, y, w, h, conf, embedding)] לכל פרצוף בתמונה."""
    cv2, np = _cv()
    arr = cv2.cvtColor(np.array(img.convert("RGB")), cv2.COLOR_RGB2BGR)
    h, w = arr.shape[:2]
    det = cv2.FaceDetectorYN.create(str(MODEL), "", (w, h), 0.75, 0.3, 50)
    _, rows = det.detect(arr)
    if rows is None:
        return []
    rec = _recognizer()
    out = []
    for r in rows:
        if r[2] < 24 or r[3] < 24:
            continue
        emb = rec.feature(rec.alignCrop(arr, r))
        out.append((float(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[14]), emb))
    return out


def similar(a, b) -> float:
    cv2, _ = _cv()
    return float(_recognizer().match(a, b, cv2.FaceRecognizerSF_FR_COSINE))


def _custom_photo(slug: str, cfg: dict) -> Path | None:
    d = Path(cfg["paths"]["output"]) / "_branding" / "faces"
    for ext in ("png", "jpg", "jpeg", "webp"):
        if (d / f"{slug}.{ext}").exists():
            return d / f"{slug}.{ext}"
    return None


def reference(slug: str, cfg: dict):
    """הפרצוף של הסטרימר לזיהוי: מתמונה שהמשתמש העלה, או מתמונת הפרופיל שלו ב-Kick."""
    import io

    import numpy as np
    cache_dir = Path(cfg["paths"]["work"]) / "_faces"
    cache_dir.mkdir(parents=True, exist_ok=True)
    photo = _custom_photo(slug, cfg)
    cache = cache_dir / f"{slug}.npy"
    stamp = cache_dir / f"{slug}.src"
    src = f"custom:{photo.stat().st_mtime}" if photo else "kick"
    if cache.exists() and stamp.exists() and stamp.read_text() == src:
        return np.load(cache)
    img = None
    if photo:
        img = Image.open(photo).convert("RGB")
    else:
        try:
            from curl_cffi import requests as creq

            from .kick import get_channel_info
            url = ((get_channel_info(slug) or {}).get("user") or {}).get("profile_pic")
            if url:
                r = creq.get(url, impersonate="chrome", timeout=20)
                if r.status_code == 200:
                    img = Image.open(io.BytesIO(r.content)).convert("RGB")
        except Exception as e:  # noqa: BLE001
            log.debug("profile pic %s: %s", slug, e)
    if img is None:
        return None
    if img.width < 400:  # תמונת פרופיל קטנה – מגדילים כדי שהגלאי ימצא את הפנים
        img = img.resize((img.width * 2, img.height * 2), Image.LANCZOS)
    try:
        found = faces_with_ids(img)
    except Exception as e:  # noqa: BLE001
        log.debug("reference %s: %s", slug, e)
        return None
    if not found:
        log.info("בתמונה של %s לא נמצא פרצוף – אזהה אותו לפי מי שמופיע הכי הרבה בלייב", slug)
        stamp.write_text(src + ":none")
        return None
    emb = max(found, key=lambda f: f[2] * f[3])[5]
    np.save(cache, emb)
    stamp.write_text(src)
    log.info("🧑 נשמר הפרצוף של %s לזיהוי", slug)
    return emb


def auto_reference(video: Path, work: Path):
    """בלי תמונה: הפרצוף שמופיע הכי הרבה לאורך ההקלטה = הסטרימר."""
    import numpy as np
    work.mkdir(parents=True, exist_ok=True)
    cache = work / "identity.npy"
    if cache.exists():
        return np.load(cache)
    with tempfile.TemporaryDirectory() as td:
        frames = _sample(video, 36, Path(td))
    embs = [f[5] for im in frames for f in faces_with_ids(im)]
    if not embs:
        return None
    best, members = None, []
    for e in embs:
        m = [x for x in embs if similar(e, x) >= SAME_PERSON]
        if len(m) > len(members):
            best, members = e, m
    if len(members) < max(4, len(frames) * 0.2):
        return None
    np.save(cache, best)
    return best


def _matches(im: Image.Image, ref) -> list[tuple]:
    """פרצופים בתמונה שדומים ל-ref. אם המצלמה של הסטרימר קטנה (למשל בפינה של משחק),
    מגדילים את התמונה פי 2 ופי 3 ומנסים שוב – פרצוף קטן מדי לא מזוהה."""
    for k in (1, 2, 3):
        big = im if k == 1 else im.resize((im.width * k, im.height * k), Image.LANCZOS)
        found = []
        for x, y, w, h, conf, emb in faces_with_ids(big):
            sim = similar(ref, emb)
            if sim >= SAME_PERSON:  # אחרת – מישהו אחר (אורח, שיחה, דמות במשחק)
                found.append((x / k, y / k, w / k, h / k, conf, emb, sim))
        if found:
            return found
    return []


def shots_of(video: Path, start: float, end: float, ref, n: int = 20) -> list[tuple]:
    """[(חיתוך ראש-וכתפיים, (x, y, w, h) של הפנים בתוך החיתוך)] – רק של מי שדומה ל-ref."""
    with tempfile.TemporaryDirectory() as td:
        frames = _sample(video, n, Path(td), start, end)
    scored = []
    for im in frames:
        W, H = im.size
        for x, y, w, h, conf, emb, sim in _matches(im, ref):
            x0, x1 = max(0, x - w * 1.4), min(W, x + w * 2.4)
            y0, y1 = max(0, y - h * 0.9), min(H, y + h * 3.0)
            crop = im.crop((int(x0), int(y0), int(x1), int(y1)))
            face = im.crop((int(x), int(y), int(x + w), int(y + h)))
            score = sim * 2 + conf + min(sharpness(face), 400) / 400 + min(w / 200, 1)
            scored.append((score, crop, (x - int(x0), y - int(y0), w, h)))
    scored.sort(key=lambda s: -s[0])
    return [(c, f) for _, c, f in scored]
