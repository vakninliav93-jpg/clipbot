"""סרטון ארוך שבנוי מרגעים קצרים: "הרגעים הכי מטורפים מהלייב" של סטרימר.

כמו סרטון השבוע (שהמשתמש אהב), אבל לכל לייב: לוקחים את הרגעים הכי טובים שנבחרו מהלייב
(אותם רגעים של השורטס, אבל לרוחב ובאיכות המלאה מההקלטה), מסדרים בספירה לאחור (#N עד #1),
עם פתיח וסיום של הלוגו, תווית על כל רגע ופרקים בתיאור.
נבנה כשהלייב נגמר, ובסאבתון ארוך – כל 6 שעות.
"""
from __future__ import annotations

import json
import logging
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw

log = logging.getLogger("clipbot.compilation")
STATE = Path(__file__).resolve().parent.parent / "data" / "compilations.json"
_lock = threading.Lock()
MIN_MOMENTS, MAX_MOMENTS = 4, 10


def enabled(cfg: dict) -> bool:
    return cfg.get("editing", {}).get("long_mode", "compilation") in ("compilation", "both")


def _state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def last_built(slug: str) -> float:
    return float(_state().get(slug, 0))


def _mark(slug: str, t: float) -> None:
    with _lock:
        st = _state()
        st[slug] = t
        STATE.parent.mkdir(exist_ok=True)
        STATE.write_text(json.dumps(st))


def _folder_time(name: str) -> float:
    try:
        return datetime.strptime("_".join(name.rsplit("_", 2)[-2:]), "%Y%m%d_%H%M%S").timestamp()
    except ValueError:
        return 0.0


def _folder_time_of(c: dict) -> float:
    return float(c.get("_folder_t", 0))


def _moments(cfg: dict, slug: str, since: float) -> list[dict]:
    out = []
    for m in Path(cfg["paths"]["output"]).glob(f"{slug}_*/clips.json"):
        if m.parent.name.rsplit("_", 2)[0] != slug or _folder_time(m.parent.name) < since - 60:
            continue
        try:
            clips = json.loads(m.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for c in clips:
            src = Path(c.get("source") or "")
            if (c.get("kind") in ("short", "moment") and not c.get("deleted") and c.get("approved") is not False
                    and src.is_file()):
                out.append({**c, "_t": _folder_time(m.parent.name) + float(c["start_sec"]),
                            "_folder_t": _folder_time(m.parent.name)})
    return out


def _label(n: int, text: str, cfg: dict, accent: tuple) -> Image.Image:
    from .thumbnail import _fit_font, _font, _rtl
    img = Image.new("RGBA", (900, 150), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 10, 170, 140], radius=26, fill=accent + (255,), outline=(0, 0, 0, 255), width=6)
    f = _font(cfg, 92)
    t = f"#{n}"
    w = d.textbbox((0, 0), t, font=f)[2]
    d.text(((170 - w) // 2, 18), t, font=f, fill="black")
    if text:
        f2 = _fit_font(d, text, cfg, 700, 60, 34)
        d.text((190, 75 - f2.size // 2 - 6), _rtl(text), font=f2, fill="white", stroke_width=6, stroke_fill="black")
    return img


def build(cfg: dict, slug: str, since: float, streamer: str = "") -> Path | None:
    """בונה את הסרטון מהרגעים של הסטרימר מאז since. מחזיר את clips.json החדש (או None)."""
    from . import intro, media
    from .media import seek_input, video_encoder
    moments = [c for c in _moments(cfg, slug, since) if media.has_audio(Path(c["source"]))]
    if len(moments) < MIN_MOMENTS:
        log.info("🎞️ סרטון רגעים ל-%s: יש רק %d רגעים טובים – צריך לפחות %d", slug, len(moments), MIN_MOMENTS)
        return None
    best = sorted(moments, key=lambda c: (int(c.get("score", 7)), c["_t"]), reverse=True)[:MAX_MOMENTS]
    picks = sorted(best, key=lambda c: (int(c.get("score", 7)), c["_t"]))   # ספירה לאחור: הכי טוב בסוף
    streamer = streamer or picks[-1].get("streamer") or slug
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(cfg["paths"]["output"]) / f"_comp_{slug}_{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)
    mp4 = out_dir / "01_long_moments.mp4"
    logo = intro.channel_logo(cfg)
    accent = intro._accent(logo)
    n = len(picks)
    log.info("🎞️ בונה סרטון \"הרגעים הכי מטורפים\" של %s (%d רגעים)", streamer, n)
    chapters: list[tuple[float, str]] = []
    pos = 0.0
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        ins, fc, parts, k = [], [], [], 0
        first_frame = intro._frame_at(Path(picks[-1]["source"]), picks[-1]["start_sec"] + 2, tmp)
        # תקציר בהתחלה: 3 השיאים של שלושת הרגעים הכי טובים (הכי חזק אחרון) – ה"הוק" שגורם להישאר
        from .highlights import hype_for_folder, punch_window
        for c in picks[-3:]:
            src = Path(c["source"])
            try:
                tr = Path(cfg["paths"]["work"]) / src.parent.name / "transcript.json"
                segs = json.loads(tr.read_text(encoding="utf-8")) if tr.exists() else []
                w = punch_window(float(c["start_sec"]), float(c["end_sec"]), hype_for_folder(cfg, src.parent.name),
                                 segs)
            except Exception as e:  # noqa: BLE001
                log.debug("teaser: %s", e)
                w = None
            ta, tb = w if w else (float(c["start_sec"]) + 1, min(float(c["end_sec"]), float(c["start_sec"]) + 4.5))
            tl = tb - ta
            if tl < 1.5:
                continue
            ia, vt, at = seek_input(src, ta, tl)
            ins += ia
            fc.append(f"[{k}:v]{vt},{intro.NORM},fade=t=in:st=0:d=0.18:color=white[v{k}]")
            fc.append(f"[{k}:a]{at},{intro.ANORM},afade=t=in:d=0.06,afade=t=out:st={max(0.0, tl - 0.12):.2f}:d=0.12[a{k}]")
            parts.append(f"[v{k}][a{k}]")
            k += 1
            pos += tl
        if logo is not None:
            iv = intro.render_logo_intro(first_frame or Image.new("RGB", (1920, 1080)), logo,
                                         f"{streamer} | הרגעים הכי מטורפים מהלייב", accent, tmp / "i.mp4", cfg)
            ins += ["-i", str(iv)]
            fc += [f"[{k}:v]setpts=PTS-STARTPTS,{intro.NORM}[v{k}]", f"[{k}:a]asetpts=PTS-STARTPTS,{intro.ANORM}[a{k}]"]
            parts.append(f"[v{k}][a{k}]")
            k += 1
            pos += media.duration(iv)
        for j, c in enumerate(picks):
            a, b = float(c["start_sec"]), float(c["end_sec"])
            ln = b - a
            lab = tmp / f"l{j}.png"
            _label(n - j, (c.get("thumbnail_text") or "").strip(), cfg, accent).save(lab)
            ia, vt, at = seek_input(Path(c["source"]), a, ln)
            ins += ia + ["-loop", "1", "-framerate", "30", "-t", "4", "-i", str(lab)]
            v, li = k, k + 1
            subs = ""
            try:   # כתוביות גדולות לכל רגע (מהתמלול של ההקלטה)
                from .editor import long_subs, subtitle_font, write_ass
                tr = Path(cfg["paths"]["work"]) / Path(c["source"]).parent.name / "transcript.json"
                if long_subs(cfg) and tr.exists():
                    fdir, fname = subtitle_font(cfg, tmp)
                    if write_ass(json.loads(tr.read_text(encoding="utf-8")), a, b, tmp / f"s{j}.ass", cfg, 960,
                                 fname, wide=True):
                        subs = f",subtitles='s{j}.ass'{fdir}"
            except Exception as e:  # noqa: BLE001
                log.debug("subs: %s", e)
            fc.append(f"[{v}:v]{vt},{intro.NORM}{subs},fade=t=in:st=0:d=0.25,"
                      f"fade=t=out:st={max(0.0, ln - 0.3):.2f}:d=0.3[s{j}];"
                      f"[{li}:v]format=rgba,fade=t=in:st=0.2:d=0.3:alpha=1,fade=t=out:st=3.3:d=0.6:alpha=1[lab{j}];"
                      f"[s{j}][lab{j}]overlay=40:40:eof_action=pass[v{k}]")
            fc.append(f"[{v}:a]{at},{intro.ANORM},afade=t=in:d=0.15,afade=t=out:st={max(0.0, ln - 0.3):.2f}:d=0.3[a{k}]")
            parts.append(f"[v{k}][a{k}]")
            chapters.append((pos, f"#{n - j} {c['title'].replace('#shorts', '').strip()}"))
            pos += ln
            k += 2
        if logo is not None:
            ov = intro.render_logo_intro(first_frame or Image.new("RGB", (1920, 1080)), logo,
                                         "תודה שצפיתם! הירשמו לעוד קליפים", accent, tmp / "o.mp4", cfg,
                                         dur=4.0, outro=True)
            ins += ["-i", str(ov)]
            fc += [f"[{k}:v]setpts=PTS-STARTPTS,{intro.NORM}[v{k}]", f"[{k}:a]asetpts=PTS-STARTPTS,{intro.ANORM}[a{k}]"]
            parts.append(f"[v{k}][a{k}]")
        fc.append("".join(parts) + f"concat=n={len(parts)}:v=1:a=1[v][a]")
        err = ""
        for cpu in (False, True):   # כרטיס המסך עסוק/נכשל → מנסים שוב במעבד
            media.cpu_only.on = cpu
            try:
                r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *ins, "-filter_complex", ";".join(fc),
                                    "-map", "[v]", "-map", "[a]", *video_encoder(20), "-c:a", "aac", "-b:a", "160k",
                                    "-movflags", "+faststart", str(mp4)], capture_output=True, text=True, cwd=tmp)
            finally:
                media.cpu_only.on = False
            if r.returncode == 0:
                break
            err = (r.stderr or "")[-300:]
        else:
            log.warning("🎞️ סרטון הרגעים נכשל: %s", err)
            return None
    try:
        from . import music
        music.protect(mp4, cfg)
    except Exception as e:  # noqa: BLE001
        log.debug("music: %s", e)

    top = picks[-1]
    jpg = mp4.with_suffix(".jpg")
    about = " | ".join(f"{c['title']}" for c in reversed(picks[-4:]))
    thumb_text = (top.get("thumbnail_text") or "הכי מטורף!").strip()
    try:
        from . import thumbnail
        res = thumbnail.make_thumbnail(Path(top["source"]), top["start_sec"], top["end_sec"], thumb_text, jpg, cfg,
                                       badge=streamer, title=top["title"], work=out_dir / "_work",
                                       slug=slug, about=about)
        thumb_text = res.get("thumbnail_text", thumb_text)
    except Exception as e:  # noqa: BLE001
        log.warning("טאמבנייל לסרטון הרגעים נכשל: %s", e)
        if Path(top.get("thumbnail") or "").is_file():
            Image.open(top["thumbnail"]).convert("RGB").save(jpg, quality=92)

    def ts(t: float) -> str:
        t = int(t)
        return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60:02d}:{t % 60:02d}"
    chap = ([(0.0, "פתיח")] if chapters and chapters[0][0] > 3 else []) + chapters
    if chap and chap[0][0] != 0:
        chap[0] = (0.0, chap[0][1])
    dur = media.duration(mp4)
    top_title = top["title"].replace("#shorts", "").strip()
    title = f"{top_title} + עוד {n - 1} רגעים מטורפים | {streamer}"
    if len(title) > 100:
        title = f"{n} הרגעים הכי מטורפים של {streamer} מהלייב 🔥"
    tags = list(dict.fromkeys([streamer, slug, "קליפים", "קיק", "kick", "הרגעים הכי מצחיקים", "best of",
                               *[t for c in picks for t in (c.get("tags") or [])[:3]]]))[:15]
    entry = {
        "kind": "long", "start_sec": 0, "end_sec": round(dur), "video_sec": round(dur),
        "title": title[:100],
        "description": f"{n} הרגעים הכי טובים של {streamer} מהלייב, בספירה לאחור – הכי מטורף בסוף 🔥",
        "chapters": "\n".join(f"{ts(t)} {name}" for t, name in chap) if len(chap) >= 3 else "",
        "tags": tags, "thumbnail_text": thumb_text, "why": "סרטון רגעים מהלייב (רגעים קצרים ברצף)",
        "activity": about, "score": max(int(c.get("score", 7)) for c in picks),
        "file": str(mp4), "thumbnail": str(jpg), "source": str(mp4),
        "streamer": streamer, "slug": slug, "compilation": True,
    }
    from .pipeline import save_manifest
    manifest = out_dir / "clips.json"
    save_manifest(manifest, [entry])
    log.info("🎞️ סרטון הרגעים מוכן (%.0f דקות): %s", dur / 60, entry["title"])
    try:
        from . import pipeline, telegram
        telegram.notify(f"🎞️ סרטון \"{entry['title']}\" מוכן ({dur / 60:.0f} דקות)")
        if pipeline.need_approval(cfg):
            telegram.ask_approval(out_dir.name, 0, entry)
    except Exception:  # noqa: BLE001
        pass
    return manifest


def build_when_ready(cfg: dict, slug: str, streamer: str, busy, reason: str) -> None:
    """מחכה שכל החלקים של הסטרימר יעובדו, ואז בונה. busy(slug) → True אם יש עוד מה לעבד."""
    if not enabled(cfg):
        return
    since = last_built(slug)
    deadline = time.time() + 6 * 3600
    while busy(slug) and time.time() < deadline:
        time.sleep(30)
    now = time.time()
    since = since or now - 24 * 3600
    try:
        used = _moments(cfg, slug, since)
        if build(cfg, slug, since, streamer):
            # מסמנים עד החלק האחרון שכבר עובד (לא "עכשיו") – כדי שחלק שעוד מוקלט ייכנס לסרטון הבא
            _mark(slug, max(_folder_time_of(c) for c in used) + 61)
        # מעט מדי רגעים – לא מסמנים, והם יצטרפו לסרטון הבא
    except Exception:  # noqa: BLE001
        log.exception("סרטון הרגעים של %s נכשל", slug)
