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
