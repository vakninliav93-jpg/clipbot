"""סרטון "הרגעים הכי טובים של השבוע": כל מוצאי שבת, 10 השורטס שהכי הצליחו בשבוע – בסרטון ארוך אחד.

סרטון ארוך מביא זמן צפייה (מה שיוטיוב הכי אוהב) בלי לעבד שום דבר חדש.
הסדר הוא ספירה לאחור (#10 עד #1), עם פתיח וסיום של הלוגו.
"""
from __future__ import annotations

import json
import logging
import subprocess
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image, ImageDraw

log = logging.getLogger("clipbot.weekly")


def _week_id(now: datetime) -> str:
    y, w, _ = now.isocalendar()
    return f"_weekly_{y}W{w:02d}"


def _candidates(cfg: dict, days: int = 7) -> list[dict]:
    from . import learning
    stats = learning.load()
    since = time.time() - days * 86400
    out = []
    for m in Path(cfg["paths"]["output"]).glob("*/clips.json"):
        if m.parent.name.startswith("_weekly") or m.stat().st_mtime < since:
            continue
        try:
            clips = json.loads(m.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for c in clips:
            f = Path(c.get("file") or "")
            if c.get("kind") != "short" or c.get("deleted") or c.get("approved") is False or not f.is_file():
                continue
            v = stats.get(c.get("youtube_id") or "", {})
            c["_rank"] = v.get("views", 0) + 20 * v.get("likes", 0) if v else int(c.get("score", 5)) * 10
            out.append(c)
    return sorted(out, key=lambda c: c["_rank"], reverse=True)


def _label(n: int, name: str, cfg: dict, accent: tuple) -> Image.Image:
    from .thumbnail import _font, _rtl
    img = Image.new("RGBA", (520, 150), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 10, 170, 140], radius=26, fill=accent + (255,), outline=(0, 0, 0, 255), width=6)
    f = _font(cfg, 92)
    t = f"#{n}"
    w = d.textbbox((0, 0), t, font=f)[2]
    d.text(((170 - w) // 2, 18), t, font=f, fill="black")
    f2 = _font(cfg, 56)
    d.text((190, 42), _rtl(name), font=f2, fill="white", stroke_width=6, stroke_fill="black")
    return img


def build(cfg: dict, now: datetime | None = None, force: bool = False) -> Path | None:
    """יוצר את סרטון השבוע (אם עוד לא נוצר השבוע ויש לפחות 5 שורטס). מחזיר את clips.json."""
    from . import intro, media
    from .media import video_encoder
    now = now or datetime.now()
    out_dir = Path(cfg["paths"]["output"]) / _week_id(now)
    manifest = out_dir / "clips.json"
    if manifest.exists() and not force:
        return None
    picks = _candidates(cfg)[:10]
    if len(picks) < 5:
        log.info("📅 סרטון השבוע: יש רק %d שורטס השבוע – צריך לפחות 5", len(picks))
        return None
    picks = list(reversed(picks))          # ספירה לאחור: הכי טוב בסוף
    out_dir.mkdir(parents=True, exist_ok=True)
    mp4 = out_dir / "01_long_best_of_week.mp4"
    logo = intro.channel_logo(cfg)
    accent = intro._accent(logo)
    log.info("📅 בונה את סרטון \"הרגעים הכי טובים של השבוע\" (%d קליפים)", len(picks))
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        ins, fc, parts, k = [], [], [], 0
        if logo is not None:
            first = Image.open(picks[-1]["thumbnail"]).convert("RGB") if Path(picks[-1].get("thumbnail") or "").is_file() \
                else Image.new("RGB", (1920, 1080))
            iv = intro.render_logo_intro(first, logo, "הרגעים הכי טובים של השבוע", accent, tmp / "i.mp4", cfg)
            ins += ["-i", str(iv)]
            fc += [f"[{k}:v]setpts=PTS-STARTPTS,{intro.NORM}[v{k}]", f"[{k}:a]asetpts=PTS-STARTPTS,{intro.ANORM}[a{k}]"]
            parts.append(f"[v{k}][a{k}]")
            k += 1
        n = len(picks)
        for j, c in enumerate(picks):
            lab = tmp / f"l{j}.png"
            _label(n - j, c.get("streamer") or c.get("slug", ""), cfg, accent).save(lab)
            ins += ["-i", c["file"], "-loop", "1", "-framerate", "30", "-t", "4", "-i", str(lab)]
            v, li = k, k + 1
            has_a = media.has_audio(Path(c["file"]))
            fc.append(f"[{v}:v]split=2[b{j}][f{j}];"
                      f"[b{j}]scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,boxblur=24:2,"
                      f"eq=brightness=-0.08[bb{j}];[f{j}]scale=-2:1080[ff{j}];"
                      f"[bb{j}][ff{j}]overlay=(W-w)/2:0[s{j}];"
                      f"[{li}:v]format=rgba,fade=t=out:st=3.2:d=0.6:alpha=1[lab{j}];"
                      f"[s{j}][lab{j}]overlay=40:40:eof_action=pass,{intro.NORM}[v{k}]")
            if has_a:
                fc.append(f"[{v}:a]{intro.ANORM}[a{k}]")
            else:
                fc.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={media.duration(Path(c['file'])):.2f}[a{k}]")
            parts.append(f"[v{k}][a{k}]")
            k += 2
        if logo is not None:
            bg = Image.open(picks[-1]["thumbnail"]).convert("RGB") if Path(picks[-1].get("thumbnail") or "").is_file() \
                else Image.new("RGB", (1920, 1080))
            ov = intro.render_logo_intro(bg, logo, "תודה שצפיתם! הירשמו לעוד קליפים", accent, tmp / "o.mp4", cfg,
                                         dur=4.0, outro=True)
            ins += ["-i", str(ov)]
            fc += [f"[{k}:v]setpts=PTS-STARTPTS,{intro.NORM}[v{k}]", f"[{k}:a]asetpts=PTS-STARTPTS,{intro.ANORM}[a{k}]"]
            parts.append(f"[v{k}][a{k}]")
        fc.append("".join(parts) + f"concat=n={len(parts)}:v=1:a=1[v][a]")
        r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *ins, "-filter_complex", ";".join(fc),
                            "-map", "[v]", "-map", "[a]", *video_encoder(20), "-c:a", "aac", "-b:a", "160k",
                            "-movflags", "+faststart", str(mp4)], capture_output=True, text=True)
        if r.returncode != 0:
            log.warning("סרטון השבוע נכשל: %s", r.stderr[-400:])
            return None
    best = picks[-1]
    jpg = mp4.with_suffix(".jpg")
    try:
        from . import thumbnail
        thumbnail.make_thumbnail(Path(best["file"]), 0, media.duration(Path(best["file"])), "הכי טובים | של השבוע!",
                                 jpg, cfg, badge=None, title="הרגעים הכי טובים של השבוע", use_ai=False,
                                 work=out_dir / "_work", slug=best.get("slug"))
    except Exception as e:  # noqa: BLE001
        log.warning("טאמבנייל לסרטון השבוע נכשל: %s", e)
        if Path(best.get("thumbnail") or "").is_file():
            Image.open(best["thumbnail"]).convert("RGB").save(jpg, quality=95)
    streamers = list(dict.fromkeys(c.get("streamer") or c.get("slug", "") for c in picks))
    week = (now - timedelta(days=6)).strftime("%d/%m") + "–" + now.strftime("%d/%m")
    lines = [f"#{n - j} {c.get('streamer', '')} – {c['title'].replace('#shorts', '').strip()}" for j, c in enumerate(picks)]
    dur = media.duration(mp4)
    entry = {
        "kind": "long", "start_sec": 0, "end_sec": round(dur), "video_sec": round(dur),
        "title": f"הרגעים הכי מטורפים של השבוע 🔥 | {' , '.join(streamers[:3])} ({week})"[:100],
        "description": f"{n} הרגעים הכי טובים מהלייבים של השבוע, בספירה לאחור:\n" + "\n".join(lines),
        "tags": streamers + ["קליפים", "קיק", "kick", "הרגעים הכי מצחיקים", "best of", "סטרימרים"],
        "thumbnail_text": "הכי טובים | של השבוע!", "why": "סיכום שבועי של השורטס שהכי הצליחו",
        "file": str(mp4), "thumbnail": str(jpg), "source": str(mp4),
        "streamer": streamers[0] if streamers else "", "slug": best.get("slug", ""),
    }
    manifest.write_text(json.dumps([entry], ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("📅 סרטון השבוע מוכן (%.0f דקות): %s", dur / 60, entry["title"])
    try:
        from . import pipeline, telegram
        telegram.notify(f"📅 סרטון \"הרגעים הכי טובים של השבוע\" מוכן ({dur / 60:.0f} דקות)")
        if pipeline.need_approval(cfg):
            telegram.ask_approval(out_dir.name, 0, entry)
    except Exception:  # noqa: BLE001
        pass
    return manifest


def due(now: datetime | None = None) -> bool:
    """מוצאי שבת (שבת אחרי 19:00, או ראשון) – זמן טוב לסרטון סיכום."""
    now = now or datetime.now()
    return (now.weekday() == 5 and now.hour >= 19) or now.weekday() == 6
