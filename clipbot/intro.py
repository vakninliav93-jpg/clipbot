"""פתיח לסרטונים ארוכים: תקציר של הרגעים הכי טובים → הלוגו של הערוץ קופץ ונעלם → הסרטון,
ובתחילת הסרטון חלונית "תנו לייק והירשמו" שנכנסת, "נלחצת" ונעלמת אחרי כמה שניות.

הכול נבנה כאן (Pillow + ffmpeg) – בלי קבצים של אחרים, אין בעיית זכויות יוצרים.
"""
from __future__ import annotations

import logging
import math
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

from .media import seek_input, video_encoder
from .thumbnail import _fit_lines, _font, _rtl

log = logging.getLogger("clipbot.intro")
W, H, FPS = 1920, 1080, 30
NORM = ("scale=1920:1080:force_original_aspect_ratio=decrease,"
        "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,fps=30,setsar=1,format=yuv420p")
ANORM = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"


def settings(cfg: dict) -> dict:
    s = {"teaser": True, "logo": True, "like_sub": True, "outro": True}
    s.update(cfg.get("editing", {}).get("long_intro") or {})
    return s


# ---------- לוגו ----------

def channel_logo(cfg: dict) -> Image.Image | None:
    """הלוגו שהמשתמש העלה, ואם אין – תמונת הפרופיל האחרונה שהמערכת יצרה."""
    d = Path(cfg["paths"]["output"]) / "_branding"
    files = sorted(d.glob("channel_logo.*")) or sorted(d.glob("profile_*.png"),
                                                       key=lambda p: p.stat().st_mtime)[-1:]
    for f in files:
        try:
            return Image.open(f).convert("RGB")
        except OSError:
            pass
    return _auto_logo(cfg, d)


_yt_logo_tried = 0.0


def _auto_logo(cfg: dict, d: Path) -> Image.Image | None:
    """אין לוגו? לוקחים את תמונת הערוץ מיוטיוב (פעם אחת, נשמרת), ואם אין חיבור – לוגו מהשם של הערוץ.
    ככה לסרטון ארוך תמיד יש פתיח וסיום."""
    f = d / "auto_logo.png"
    if f.exists():
        try:
            return Image.open(f).convert("RGB")
        except OSError:
            pass
    import time
    global _yt_logo_tried
    img, name = None, ""
    try:
        if time.time() - _yt_logo_tried > 3600 and Path(cfg["youtube"]["token_file"]).exists():
            _yt_logo_tried = time.time()
            import io
            import urllib.request
            from .youtube import get_service
            items = get_service(cfg).channels().list(part="snippet", mine=True).execute().get("items") or []
            if items:
                sn = items[0]["snippet"]
                name = sn.get("title", "")
                th = sn.get("thumbnails") or {}
                url = (th.get("high") or th.get("medium") or th.get("default") or {}).get("url")
                if url:
                    with urllib.request.urlopen(url, timeout=15) as r:
                        img = Image.open(io.BytesIO(r.read())).convert("RGB")
    except Exception as e:  # noqa: BLE001
        log.debug("auto logo: %s", e)
    if img is None:
        name = name or cfg.get("youtube", {}).get("channel_name") or "SwiftClips IL"
        img = Image.new("RGB", (512, 512), (18, 18, 24))
        dr = ImageDraw.Draw(img)
        dr.ellipse((16, 16, 496, 496), fill=(255, 196, 0))
        dr.ellipse((40, 40, 472, 472), fill=(18, 18, 24))
        caps = [ch for ch in (name.split() or ["C"])[0] if ch.isupper()]
        letters = ("".join(caps[:2]) if len(caps) >= 2 else "".join(w[0] for w in name.split()[:2]).upper()) or "C"
        font = _font(cfg, 220)
        bb = dr.textbbox((0, 0), letters, font=font)
        dr.text(((512 - bb[2] - bb[0]) / 2, (512 - bb[3] - bb[1]) / 2), letters, font=font, fill=(255, 196, 0))
        save = False  # לוגו טקסט – לא שומרים, כדי שבפעם הבאה ננסה שוב את התמונה מיוטיוב
    else:
        save = True
    if save:
        try:
            d.mkdir(parents=True, exist_ok=True)
            img.save(f)
            log.info("🎬 לא היה לוגו – לקחתי את תמונת הערוץ מיוטיוב")
        except OSError:
            pass
    return img


def _accent(logo: Image.Image | None) -> tuple:
    """הצבע הבולט בלוגו (כדי שהפתיח יתאים לערוץ)."""
    if logo is None:
        return (255, 212, 0)
    hsv = logo.resize((64, 64)).convert("HSV")
    best, score = (255, 212, 0), 0.0
    counts: dict[int, list] = {}
    for (h, s, v), (r, g, b) in zip(hsv.getdata(), logo.resize((64, 64)).getdata()):
        if s > 120 and v > 140:
            counts.setdefault(h // 16, []).append((r, g, b))
    for px in counts.values():
        if len(px) > score:
            score = len(px)
            best = tuple(sum(c[i] for c in px) // len(px) for i in range(3))
    return best


def _circle(logo: Image.Image, size: int, ring: tuple) -> Image.Image:
    sq = ImageOps.fit(logo, (size, size), Image.LANCZOS)
    out = Image.new("RGBA", (size + 40, size + 40), (0, 0, 0, 0))
    d = ImageDraw.Draw(out)
    d.ellipse((0, 0, size + 39, size + 39), fill=ring + (255,))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    out.paste(sq, (20, 20), mask)
    return out


def _ease_back(x: float) -> float:
    x = max(0.0, min(1.0, x))
    c1 = 1.70158
    return 1 + (c1 + 1) * (x - 1) ** 3 + c1 * (x - 1) ** 2


def _ease(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return 1 - (1 - x) ** 3


def _rays(size: int, color: tuple, n: int = 14) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    c = size / 2
    for i in range(n):
        a0 = 2 * math.pi * i / n
        a1 = a0 + math.pi / n * 0.55
        d.polygon([(c, c), (c + c * 1.5 * math.cos(a0), c + c * 1.5 * math.sin(a0)),
                   (c + c * 1.5 * math.cos(a1), c + c * 1.5 * math.sin(a1))], fill=color + (70,))
    return img.filter(ImageFilter.GaussianBlur(14))


def _glow(size: int, color: tuple) -> Image.Image:
    g = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(g).ellipse((size * 0.2, size * 0.2, size * 0.8, size * 0.8), fill=color + (170,))
    return g.filter(ImageFilter.GaussianBlur(size // 9))


def _title_bar(text: str, accent: tuple, cfg: dict) -> Image.Image:
    bw, bh = 1320, 120
    bar = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    d = ImageDraw.Draw(bar)
    d.rounded_rectangle((0, 0, bw - 1, bh - 1), radius=26, fill=(12, 12, 16, 235),
                        outline=accent + (255,), width=6)
    font, lines = _fit_lines(d, text, cfg, bw - 90, 78, max_lines=1)
    font = _font(cfg, min(font.size, 68))
    shown = _rtl(" ".join(lines))
    tw = d.textbbox((0, 0), shown, font=font)[2]
    d.text(((bw - tw) // 2, bh // 2), shown, font=font, fill="white", anchor="lm",
           stroke_width=2, stroke_fill="black")
    return bar


def _whoosh_audio(dur: float) -> list[str]:
    """צלילים שנוצרים במחשב (בלי קבצים): וווש בכניסה, בום כשהלוגו נוחת, וווש ביציאה."""
    return [
        "-f", "lavfi", "-i", "anoisesrc=d=0.7:c=pink:a=0.5",
        "-f", "lavfi", "-i", "aevalsrc='0.9*sin(2*PI*(45+90*exp(-14*t))*t)*exp(-4.5*t)':d=1.4:s=48000",
        "-f", "lavfi", "-i", "anoisesrc=d=0.7:c=pink:a=0.4",
        "-filter_complex",
        "[1:a]highpass=f=500,lowpass=f=4000,afade=t=in:d=0.3,afade=t=out:st=0.3:d=0.4[w1];"
        "[2:a]adelay=380:all=1[b];"
        f"[3:a]highpass=f=900,lowpass=f=6000,afade=t=in:d=0.35,afade=t=out:st=0.35:d=0.35,"
        f"adelay={int((dur - 0.75) * 1000)}:all=1[w2];"
        f"[w1][b][w2]amix=inputs=3:duration=longest,volume=2.5,apad,atrim=0:{dur:.2f},{ANORM}[a]",
        "-map", "0:v", "-map", "[a]",
    ]


def render_logo_intro(bg: Image.Image, logo: Image.Image, title: str, accent: tuple, out: Path,
                      cfg: dict, dur: float = 2.8, outro: bool = False) -> Path:
    """פתיח: הבזק לבן → הלוגו קופץ → גדל ונעלם לתוך הסרטון.
    סיום (outro=True): נכנס מהשחור → הלוגו קופץ עם "תודה שצפיתם" → נשאר ונבלע בשחור."""
    base = ImageOps.fit(bg.convert("RGB"), (W, H), Image.LANCZOS).filter(ImageFilter.GaussianBlur(22))
    base = ImageEnhance.Brightness(base).enhance(0.35).convert("RGBA")
    rays = _rays(2300, accent)
    glow = _glow(1100, accent)
    circ = _circle(logo, 520, accent)
    bar = _title_bar(title, accent, cfg) if title else None
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-", *_whoosh_audio(dur),
           *video_encoder(18, fast=True),
           "-c:a", "aac", "-b:a", "160k", "-t", f"{dur:.2f}", str(out)]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    try:
        n = int(dur * FPS)
        for i in range(n):
            t = i / FPS
            out_k = 0.0 if outro else _ease((t - (dur - 0.5)) / 0.5)   # 0→1 ביציאה
            frame = base.copy()
            r = rays.rotate(t * 25, resample=Image.BILINEAR)
            frame.alpha_composite(r, ((W - r.width) // 2, (H - r.height) // 2 - 60))
            g_a = _ease(t / 0.4) * (1 - out_k)
            if g_a > 0:
                g = glow.copy()
                g.putalpha(g.getchannel("A").point(lambda v, k=g_a: int(v * k)))
                frame.alpha_composite(g, ((W - g.width) // 2, (H - g.height) // 2 - 60))
            # הלוגו: קופץ פנימה, "נושם", ובסוף גדל ונעלם
            s = _ease_back(t / 0.45) * (1 + 0.025 * math.sin(t * 6)) * (1 + 0.7 * out_k)
            if s > 0.02:
                c = circ.resize((max(2, int(circ.width * s)),) * 2, Image.LANCZOS)
                if out_k > 0:
                    c.putalpha(c.getchannel("A").point(lambda v, k=out_k: int(v * (1 - k))))
                frame.alpha_composite(c, ((W - c.width) // 2, (H - c.height) // 2 - 60))
            if bar is not None:
                k = _ease_back((t - 0.45) / 0.4)
                if k > 0:
                    y = int(H + 10 - (H + 10 - (H - 230)) * k + 300 * out_k)
                    frame.alpha_composite(bar, ((W - bar.width) // 2, y))
            flash = 0.0 if outro else max(0.0, 1 - t / 0.22)   # הבזק לבן בכניסה
            rgb = frame.convert("RGB")
            if outro:  # נכנס מהשחור ונגמר בשחור
                dark = max(1 - t / 0.4, (t - (dur - 0.8)) / 0.8, 0.0)
                if dark > 0:
                    rgb = Image.blend(rgb, Image.new("RGB", (W, H), "black"), min(1.0, dark))
            if flash > 0:
                rgb = Image.blend(rgb, Image.new("RGB", (W, H), "white"), flash * 0.85)
            if out_k > 0.6:                                     # מעבר כהה לתוך הסרטון
                rgb = Image.blend(rgb, Image.new("RGB", (W, H), "black"), (out_k - 0.6) / 0.4 * 0.7)
            p.stdin.write(rgb.tobytes())
    finally:
        p.stdin.close()
        p.wait()
    if p.returncode != 0:
        raise RuntimeError("יצירת הפתיח נכשלה")
    return out


# ---------- תנו לייק והירשמו ----------

def _thumb_icon(d: ImageDraw.ImageDraw, x: int, y: int, s: int, color) -> None:
    d.rounded_rectangle((x, y + s * 0.42, x + s * 0.22, y + s), radius=3, fill=color)
    d.rounded_rectangle((x + s * 0.3, y + s * 0.4, x + s, y + s), radius=s // 8, fill=color)
    d.polygon([(x + s * 0.3, y + s * 0.45), (x + s * 0.5, y), (x + s * 0.68, y + s * 0.06),
               (x + s * 0.6, y + s * 0.42)], fill=color)


def _bell_icon(d: ImageDraw.ImageDraw, cx: int, cy: int, s: int, color) -> None:
    d.pieslice((cx - s * 0.36, cy - s * 0.45, cx + s * 0.36, cy + s * 0.25), 180, 360, fill=color)
    d.polygon([(cx - s * 0.36, cy - s * 0.1), (cx + s * 0.36, cy - s * 0.1),
               (cx + s * 0.46, cy + s * 0.25), (cx - s * 0.46, cy + s * 0.25)], fill=color)
    d.ellipse((cx - s * 0.1, cy + s * 0.25, cx + s * 0.1, cy + s * 0.42), fill=color)


def render_like_sub(logo: Image.Image | None, accent: tuple, cfg: dict, subscribed: bool) -> Image.Image:
    cw, ch = 820, 250
    img = Image.new("RGBA", (cw + 20, ch + 20), (0, 0, 0, 0))
    shadow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle((10, 14, cw + 10, ch + 14), radius=40, fill=(0, 0, 0, 150))
    img.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(8)))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((4, 4, cw, ch), radius=40, fill=(18, 18, 24, 240), outline=accent + (255,), width=5)
    # אווטאר בצד ימין
    if logo is not None:
        av = _circle(logo, 170, accent).resize((190, 190), Image.LANCZOS)
        img.alpha_composite(av, (cw - 210, (ch - 190) // 2 + 4))
    right = cw - 230
    f = _font(cfg, 46)
    head = _rtl("נהניתם? תנו לייק והירשמו!")
    tw = d.textbbox((0, 0), head, font=f)[2]
    d.text((right - tw, 30), head, font=f, fill="white")
    # כפתורים (מימין לשמאל): הירשם, לייק, פעמון
    bf = _font(cfg, 40)
    y0, y1 = 120, 205
    sub_txt = _rtl("נרשמת!" if subscribed else "הירשם")
    sw = d.textbbox((0, 0), sub_txt, font=bf)[2] + 70
    sx1 = right
    d.rounded_rectangle((sx1 - sw, y0, sx1, y1), radius=42,
                        fill=(70, 70, 78) if subscribed else (255, 0, 51))
    d.text((sx1 - sw / 2, (y0 + y1) / 2), sub_txt, font=bf, fill="white", anchor="mm")
    lk = _rtl("לייק")
    lw = d.textbbox((0, 0), lk, font=bf)[2] + 130
    lx1 = sx1 - sw - 22
    d.rounded_rectangle((lx1 - lw, y0, lx1, y1), radius=42,
                        fill=accent if subscribed else (245, 245, 245))
    d.text(((lx1 - lw + 84 + lx1 - 24) / 2, (y0 + y1) / 2), lk, font=bf, fill=(15, 15, 15), anchor="mm")
    _thumb_icon(d, int(lx1 - lw + 26), y0 + 20, 44, (15, 15, 15))
    bx = lx1 - lw - 22 - 42
    d.ellipse((bx - 42, y0, bx + 42, y1 - 1), fill=accent if subscribed else (245, 245, 245))
    _bell_icon(d, bx, (y0 + y1) // 2, 50, (15, 15, 15))
    return img


# ---------- תקציר ----------

def teaser_moments(hype: list[float], start: float, end: float, n: int = 4,
                   length: float = 2.6, gap: float = 15) -> list[float]:
    """הרגעים הכי "חמים" בתוך הקליפ (צ'אט + צעקות), מסודרים לפי הזמן."""
    if end - start < 90 or not hype:
        return []
    cands = []
    L = int(math.ceil(length))
    for s in range(int(start) + 5, int(end - length - 2)):
        win = hype[s:s + L]
        if len(win) == L:
            cands.append((sum(win) / L, s))
    cands.sort(reverse=True)
    picked: list[float] = []
    for _, s in cands:
        if all(abs(s - p) >= gap for p in picked):
            picked.append(float(s))
        if len(picked) >= n:
            break
    return sorted(picked)


def _frame_at(video: Path, t: float, tmp: Path) -> Image.Image | None:
    f = tmp / f"bg_{int(t)}.jpg"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", str(video),
                    "-frames:v", "1", "-q:v", "3", str(f)], check=False)
    return Image.open(f).convert("RGB") if f.exists() else None


def _cam_side(work: Path | None) -> str:
    """בוחר פינה שלא מסתירה את המצלמה של הסטרימר."""
    try:
        import json
        cam = json.loads((work / "cam.json").read_text()) if work else None
        if cam and cam.get("box"):
            x0, y0, x1, y1 = cam["box"]
            if (x0 + x1) / 2 > 0.5 and (y0 + y1) / 2 > 0.45:
                return "left"
    except Exception:  # noqa: BLE001
        pass
    return "right"


def pre_roll(video_sec: float, start: float, end: float, cfg: dict) -> float:
    """כמה שניות לפני תחילת הקליף עצמו (תקציר + לוגו) – בשביל הפרקים בתיאור."""
    outro = 4.0 if settings(cfg)["outro"] and channel_logo(cfg) is not None else 0.0
    return max(0.0, video_sec - (end - start) - outro)


def cut_long_with_intro(video: Path, start: float, end: float, out: Path, cfg: dict,
                        hype: list[float] | None, streamer: str, title: str,
                        work: Path | None = None, teaser: list | None = None,
                        segments: list | None = None) -> bool:
    """מחזיר True אם הצליח. אם משהו נכשל – מנסה שוב בדרכים בטוחות יותר (במעבד, בלי רגע בעייתי),
    כדי שסרטון ארוך לעולם לא ייצא בלי פתיח וסיום רק בגלל תקלה אחת."""
    st = settings(cfg)
    from .media import cpu_only, duration, has_audio
    if not has_audio(video):  # בלי סאונד הפתיח לא מתחבר – חותכים רגיל
        log.warning("🎬 אין סאונד בהקלטה – הסרטון יוצא בלי פתיח/סיום")
        return False
    try:
        vlen = duration(video)
    except Exception:  # noqa: BLE001
        vlen = end
    end = min(end, vlen)
    # התקציר: הרגעים ש-Claude בחר (משפטים שלמים, 2.5–6 שנ'), ואם אין – הכי רועשים לפי הצ'אט/קול
    moments: list[tuple[float, float]] = []
    if st["teaser"]:
        moments = [(float(a), min(float(b), end) - float(a)) for a, b in (teaser or [])
                   if start - 1 <= float(a) and min(float(b), end) - float(a) >= 2]
        moments = [(max(a, 0.0), min(ln, 7.0)) for a, ln in moments]
        if not moments:
            moments = [(m, 3.5) for m in teaser_moments(hype or [], start, end, length=3.5, gap=25)
                       if m + 3.5 <= end]
    tries = [(moments, False), (moments, True), ([], True)] if moments else [([], False), ([], True)]
    for i, (mm, cpu) in enumerate(tries):
        cpu_only.on = cpu
        try:
            if _render_long(video, start, end, out, cfg, st, mm, streamer, title, work, segments):
                if i:
                    log.info("🎬 הפתיח הצליח בניסיון %d (%s)", i + 1, "במעבד" + ("" if mm else ", בלי תקציר"))
                return True
        except Exception as e:  # noqa: BLE001
            log.warning("🎬 בניית הפתיח נכשלה (%s)%s", e, " – מנסה שוב" if i + 1 < len(tries) else "")
        finally:
            cpu_only.on = False
    log.warning("🎬 לא הצלחתי להוסיף פתיח/סיום – הסרטון יוצא רגיל")
    return False


def _render_long(video: Path, start: float, end: float, out: Path, cfg: dict, st: dict,
                 moments: list, streamer: str, title: str, work: Path | None,
                 segments: list | None = None) -> bool:
    logo = channel_logo(cfg)
    accent = _accent(logo)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        intro_mp4 = None
        if st["logo"] and logo is not None:
            bg = _frame_at(video, moments[0][0] if moments else start + 5, tmp) or Image.new("RGB", (W, H))
            intro_mp4 = render_logo_intro(bg, logo, f"{streamer} | {title}", accent, tmp / "intro.mp4", cfg)
        ins: list[str] = []
        fc: list[str] = []
        parts: list[str] = []
        k = 0
        for m, teaser_len in moments:
            a, vt, at = seek_input(video, m, teaser_len)
            ins += a
            fc.append(f"[{k}:v]{vt},{NORM},fade=t=in:st=0:d=0.18:color=white[v{k}]")
            fc.append(f"[{k}:a]{at},{ANORM},afade=t=in:d=0.06,"
                      f"afade=t=out:st={teaser_len - 0.12}:d=0.12[a{k}]")
            parts.append(f"[v{k}][a{k}]")
            k += 1
        if intro_mp4:
            ins += ["-i", str(intro_mp4)]
            fc.append(f"[{k}:v]setpts=PTS-STARTPTS,{NORM}[v{k}]")
            fc.append(f"[{k}:a]asetpts=PTS-STARTPTS,{ANORM}[a{k}]")
            parts.append(f"[v{k}][a{k}]")
            k += 1
        main = k
        outro_mp4 = None
        if st["outro"] and logo is not None:
            bg2 = _frame_at(video, max(start, end - 3), tmp) or Image.new("RGB", (W, H))
            outro_mp4 = render_logo_intro(bg2, logo, "תודה שצפיתם! הירשמו לעוד קליפים", accent,
                                          tmp / "outro.mp4", cfg, dur=4.0, outro=True)
        a, vt, at = seek_input(video, start, end - start)
        ins += a
        k += 1
        subs = ""
        if segments:
            from .editor import long_subs, subtitle_font, write_ass
            if long_subs(cfg):
                fdir, fname = subtitle_font(cfg, tmp)
                if write_ass(segments, start, end, tmp / "subs.ass", cfg, 960, fname, wide=True):
                    subs = f",subtitles='subs.ass'{fdir}"
        fc.append(f"[{main}:v]{vt},{NORM}{subs}[mv0]")
        fc.append(f"[{main}:a]{at},{ANORM}[am]")
        vlabel = "mv0"
        if st["like_sub"] and end - start > 30:
            S = 2.5 if intro_mp4 or moments else 6.0
            a_png, b_png = tmp / "ls_a.png", tmp / "ls_b.png"
            render_like_sub(logo, accent, cfg, subscribed=False).save(a_png)
            render_like_sub(logo, accent, cfg, subscribed=True).save(b_png)
            ia, ib = k, k + 1
            ins += ["-loop", "1", "-framerate", "30", "-t", f"{S + 4.2:.2f}", "-i", str(a_png),
                    "-loop", "1", "-framerate", "30", "-t", f"{S + 4.2:.2f}", "-i", str(b_png)]
            k += 2
            side = _cam_side(work)
            slide = f"(w+80)*pow(max(0\\,1-(t-{S})/0.35)\\,2)"
            xa = f"W-w-40+{slide}" if side == "right" else f"40-{slide}"
            xb = "W-w-40" if side == "right" else "40"
            fc.append(f"[{ia}:v]format=rgba,fade=t=in:st={S}:d=0.3:alpha=1[ova]")
            fc.append(f"[{ib}:v]format=rgba,fade=t=out:st={S + 3.3}:d=0.45:alpha=1[ovb]")
            fc.append(f"[mv0][ova]overlay=x='{xa}':y=H-h-50:eof_action=pass:"
                      f"enable='between(t,{S},{S + 1.6})'[mv1]")
            fc.append(f"[mv1][ovb]overlay=x={xb}:y=H-h-50:eof_action=pass:"
                      f"enable='between(t,{S + 1.6},{S + 3.8})'[mv2]")
            vlabel = "mv2"
        if not parts and vlabel == "mv0" and not outro_mp4:
            return False
        dur = end - start
        if outro_mp4:  # הסרטון נגמר בעדינות (דעיכה) ואז מגיע הסיום עם הלוגו
            fc.append(f"[{vlabel}]fade=t=out:st={max(0.0, dur - 0.6):.2f}:d=0.6[mvf]")
            fc.append(f"[am]afade=t=out:st={max(0.0, dur - 0.9):.2f}:d=0.9[amf]")
            parts.append("[mvf][amf]")
            ins += ["-i", str(outro_mp4)]
            fc.append(f"[{k}:v]setpts=PTS-STARTPTS,{NORM}[vo]")
            fc.append(f"[{k}:a]asetpts=PTS-STARTPTS,{ANORM}[ao]")
            parts.append("[vo][ao]")
            k += 1
        else:
            parts.append(f"[{vlabel}][am]")
        fc.append("".join(parts) + f"concat=n={len(parts)}:v=1:a=1[v][a]")
        cmd = ["ffmpeg", "-y", "-loglevel", "error", *ins, "-filter_complex", ";".join(fc),
               "-map", "[v]", "-map", "[a]", *video_encoder(20),
               "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out)]
        r = subprocess.run(cmd, capture_output=True, text=True, cwd=tmp)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or "ffmpeg").strip()[-300:])
    log.info("🎬 נוסף פתיח: תקציר של %d רגעים%s%s%s", len(moments),
             ", לוגו" if intro_mp4 else "", ", תנו לייק" if vlabel != "mv0" else "",
             ", סיום עם לוגו" if outro_mp4 else "")
    return True
