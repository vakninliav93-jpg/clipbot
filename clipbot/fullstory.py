"""📺 "הסיפור המלא": משורט שעבד טוב → סרטון ארוך של כל הסיפור/הדרמה.

Claude קורא את התמלול סביב השורט (גם מהחלק הקודם/הבא של ההקלטה, אם הסיפור חוצה ביניהם),
מוצא איפה הסיפור באמת מתחיל ואיפה הוא נגמר, ואז חותכים סרטון ארוך רגיל:
פתיח + תקציר, סיום, פרקים, כותרת מהמעבדה, טאמבנייל.
"""
from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from pathlib import Path

from . import highlights, media

log = logging.getLogger("clipbot.fullstory")

jobs: dict[str, str] = {}          # "folder/i" -> working / done:<index> / error: ...
_LOCK = threading.Lock()            # סרטון אחד בכל פעם (חיתוך כבד)

WINDOW = 25 * 60                    # כמה דקות לפני ואחרי השורט Claude קורא
MIN_SEC, MAX_SEC = 150, 40 * 60

SCHEMA = {
    "type": "object",
    "properties": {
        "found": {"type": "boolean"},
        "start_sec": {"type": "number"},
        "end_sec": {"type": "number"},
        "title": {"type": "string"},
        "description": {"type": "string"},
        "thumbnail_text": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "activity": {"type": "string"},
        "why": {"type": "string"},
        "score": {"type": "integer"},
        "teaser": {"type": "array", "items": {
            "type": "object",
            "properties": {"start_sec": {"type": "number"}, "end_sec": {"type": "number"}},
            "required": ["start_sec", "end_sec"], "additionalProperties": False}},
    },
    "required": ["found", "start_sec", "end_sec", "title", "description", "thumbnail_text", "tags",
                 "activity", "why", "score", "teaser"],
    "additionalProperties": False,
}

PROMPT = """אתה עורך וידאו של ערוץ יוטיוב ישראלי של קליפים מסטרימרים ב-Kick.
מתוך לייב כבר נחתך שורט קצר של רגע אחד. המשימה שלך: למצוא את **הסיפור המלא** שהרגע הזה הוא חלק ממנו,
כדי להפוך אותו לסרטון ארוך שעומד בפני עצמו.

- start_sec: איפה הסיפור באמת מתחיל – הרקע/הטריגר (למשל: הצ'אטר כותב את ההודעה הראשונה, הוויכוח מתחיל,
  הוא פותח את המשחק/הסרטון). כמה שניות לפני, שהצופה יבין מה קורה. לא מתחילים באמצע משפט.
- end_sec: רק כשהסיפור נגמר לגמרי – הוויכוח נסגר, הוא סיים להגיב, עבר לנושא אחר. עדיף קצת מאוחר מדי מאשר מוקדם.
- בלי זבל באמצע הדרך: אם לפני/אחרי יש דקות ארוכות של נושא אחר – לא להכניס אותן.
- האורך הטבעי של הסיפור – בדרך כלל 4–20 דקות (מינימום 2.5, מקסימום 40).
- השורט חייב להיות בתוך הסרטון.
- אם אין שום סיפור גדול יותר (הרגע עומד לבד ומה שמסביב משעמם) – found=false.
- כותרת (עד 70 תווים), thumbnail_text (2–4 מילים), description (2–3 משפטים) – על הסיפור המלא.
- score 1–10: כמה הסרטון הארוך הזה יחזיק צופים. תהיה כן.
- teaser: 3–4 רגעים (3–6 שניות כל אחד) מתוך הסרטון – הפאנצ'ים הכי חזקים לתקציר בפתיח.
הזמנים בתמלול ובתמונות הם בשניות מתחילת הציר – תחזיר את start_sec/end_sec/teaser באותו ציר."""


def _meta(cfg: dict, name: str) -> dict:
    try:
        return json.loads((Path(cfg["paths"]["recordings"]) / name / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _video(cfg: dict, name: str) -> Path | None:
    d = Path(cfg["paths"]["recordings"]) / name
    if (d / "video.ts").is_file():
        return d / "video.ts"
    return next((p for p in d.glob("*") if p.suffix in (".ts", ".mp4", ".mkv")), None) if d.is_dir() else None


def _transcript(cfg: dict, name: str) -> list[dict] | None:
    try:
        return json.loads((Path(cfg["paths"]["work"]) / name / "transcript.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _neighbors(cfg: dict, name: str) -> list[str]:
    """החלק הקודם והבא של אותו לייב (אם הוקלטו ברצף, גמורים ומתומללים)."""
    rec = Path(cfg["paths"]["recordings"])
    slug = _meta(cfg, name).get("slug") or name.rsplit("_", 2)[0]
    names = sorted(p.name for p in rec.glob(f"{slug}_*") if p.is_dir())
    if name not in names:
        return [name]
    k = names.index(name)

    def ok(n):
        return _video(cfg, n) is not None and _meta(cfg, n).get("ended_at") and _transcript(cfg, n) is not None

    def gap(a, b):   # כמה שניות בין סוף a לתחילת b
        ma, mb = _meta(cfg, a), _meta(cfg, b)
        end_a = ma.get("ended_at") or (ma.get("started_at", 0) + media.duration(_video(cfg, a)))
        return abs(mb.get("started_at", 0) - end_a)

    out = [name]
    if k > 0 and ok(names[k - 1]) and gap(names[k - 1], name) < 240:
        out.insert(0, names[k - 1])
    if k + 1 < len(names) and ok(names[k + 1]) and gap(name, names[k + 1]) < 240:
        out.append(names[k + 1])
    return out


def _timeline(cfg: dict, names: list[str]) -> list[dict]:
    """[{name, video, off, dur, segs, hype}] – כל החלקים על ציר זמן אחד."""
    parts, off = [], 0.0
    for n in names:
        v = _video(cfg, n)
        dur = media.duration(v)
        segs = _transcript(cfg, n) or []
        hype = highlights.hype_for_folder(cfg, n) or [0.0] * int(dur + 1)
        hype = (hype + [0.0] * int(dur + 2))[:int(dur) + 1]
        parts.append({"name": n, "video": v, "off": off, "dur": dur, "segs": segs, "hype": hype})
        off += dur
    return parts


def _shift(segs: list[dict], d: float) -> list[dict]:
    out = []
    for s in segs:
        s2 = dict(s, start=s["start"] + d, end=s["end"] + d)
        if s.get("words"):
            s2["words"] = [dict(w, start=w["start"] + d, end=w["end"] + d) for w in s["words"]]
        out.append(s2)
    return out


def _at(parts: list[dict], t: float) -> tuple[Path, float]:
    for p in parts:
        if t < p["off"] + p["dur"]:
            return p["video"], max(0.0, t - p["off"])
    return parts[-1]["video"], parts[-1]["dur"] - 1


def find(cfg: dict, folder: str, short: dict) -> tuple[dict, list[dict]]:
    """מחזיר (הקטע בציר המשותף, החלקים). זורק RuntimeError עם הסבר בעברית אם אין סיפור."""
    names = _neighbors(cfg, folder)
    if _video(cfg, folder) is None:
        raise RuntimeError("ההקלטה המלאה כבר נמחקה מהמחשב – אי אפשר למצוא את הסיפור המלא")
    if _transcript(cfg, folder) is None:
        raise RuntimeError("אין תמלול להקלטה הזו")
    parts = _timeline(cfg, names)
    base = next(p["off"] for p in parts if p["name"] == folder)
    a0, b0 = base + float(short["start_sec"]), base + float(short["end_sec"])
    total = parts[-1]["off"] + parts[-1]["dur"]
    lo, hi = max(0.0, a0 - WINDOW), min(total, b0 + WINDOW)
    segs = [s for p in parts for s in _shift(p["segs"], p["off"])]
    hype = [h for p in parts for h in p["hype"][:int(p["dur"])]]
    win = [s for s in segs if lo <= s["start"] <= hi]
    text = highlights.condensed_transcript(win, hype, chunk_sec=20)
    times = [lo + (hi - lo) * (k + 0.5) / 8 for k in range(8)]
    frames = []
    for t in times:
        v, lt = _at(parts, t)
        frames += [(t, b) for _, b in highlights.grab_frames(v, [lt], max_side=448)]
    content = highlights._images(frames) + [{"type": "text", "text":
        f"הסטרימר: {short.get('streamer', '')}\n"
        f"השורט שנחתך: {int(a0)}s–{int(b0)}s – \"{short.get('title', '')}\"\n"
        f"מה היה בו: {short.get('description', '')}\n\n"
        f"התמלול מ-{int(lo)}s עד {int(hi)}s:\n{text}"}]
    r = highlights._ask(cfg, PROMPT, content, SCHEMA, effort="high", max_tokens=12000)
    if not r["found"]:
        raise RuntimeError(f"Claude לא מצא סיפור גדול יותר סביב השורט הזה ({r.get('why', '')[:160]})")
    c = {"kind": "long", **{k: r[k] for k in ("start_sec", "end_sec", "title", "description",
                                               "thumbnail_text", "tags", "activity", "why", "score")}}
    c["start_sec"] = min(max(lo, float(c["start_sec"])), a0)       # השורט תמיד בפנים
    c["end_sec"] = max(min(hi, float(c["end_sec"])), b0)
    a, b = highlights._snap(c, segs, total, MIN_SEC, MAX_SEC, MAX_SEC)
    if b - a < MIN_SEC * 0.8:
        raise RuntimeError("הסיפור שנמצא קצר מדי לסרטון ארוך – השורט כבר מכסה אותו")
    c["start_sec"], c["end_sec"] = round(a, 2), round(b, 2)
    c["_teaser"], c["_segs"], c["_hype"] = r["teaser"], segs, hype
    return c, parts


def _source(parts: list[dict], a: float, b: float, work: Path) -> tuple[Path, float, Path | None]:
    """הקובץ לחיתוך + איפה הוא מתחיל בציר. אם הסיפור חוצה חלקים – מחברים אותם (בלי קידוד מחדש)."""
    used = [p for p in parts if p["off"] < b and p["off"] + p["dur"] > a]
    if len(used) == 1:
        return used[0]["video"], used[0]["off"], None
    joined = work / f"story_{int(time.time())}.ts"
    if all(p["video"].suffix == ".ts" for p in used):
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", "concat:" + "|".join(str(p["video"]) for p in used),
               "-map", "0", "-c", "copy", str(joined)]
    else:
        lst = work / "story_list.txt"
        lst.write_text("".join(f"file '{p['video'].as_posix()}'\n" for p in used), encoding="utf-8")
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
               "-c", "copy", str(joined)]
    subprocess.run(cmd, check=True)
    log.info("📺 הסיפור חוצה %d חלקים של ההקלטה – חיברתי אותם", len(used))
    return joined, used[0]["off"], joined


def make(cfg: dict, folder: str, index: int) -> int:
    """יוצר את הסרטון הארוך, מוסיף אותו לרשימת הקליפים של ההקלטה ומחזיר את המספר שלו."""
    from . import intro, music, packaging, pipeline, telegram, thumbnail
    manifest = Path(cfg["paths"]["output"]) / folder / "clips.json"
    short = json.loads(manifest.read_text(encoding="utf-8"))[index]
    streamer, slug = short.get("streamer", ""), short.get("slug", "")
    work = Path(cfg["paths"]["work"]) / folder
    work.mkdir(parents=True, exist_ok=True)
    log.info("📺 מחפש את הסיפור המלא של \"%s\"...", short.get("title", ""))
    c, parts = find(cfg, folder, short)
    segs_all, hype_all, teaser = c.pop("_segs"), c.pop("_hype"), c.pop("_teaser")
    src, off, tmp = _source(parts, c["start_sec"], c["end_sec"], work)
    try:
        c["start_sec"], c["end_sec"] = round(c["start_sec"] - off, 2), round(c["end_sec"] - off, 2)
        end_src = off + media.duration(src)
        segs = _shift([s for s in segs_all if off <= s["start"] < end_src], -off)
        hype = hype_all[int(off):int(end_src) + 1]
        teaser = [{"start_sec": t["start_sec"] - off, "end_sec": t["end_sec"] - off} for t in teaser]
        c["teaser"] = highlights.pick_teaser(c, segs, hype, teaser)
        log.info("📺 נמצא: \"%s\" – %.1f דקות (השורט היה %.0f שניות)", c["title"],
                 (c["end_sec"] - c["start_sec"]) / 60, short["end_sec"] - short["start_sec"])
        packaging.package_clips([c], segs, streamer, cfg, slug)
        with pipeline.manifest_lock:
            n = len(json.loads(manifest.read_text(encoding="utf-8"))) + 1
        base = manifest.parent / f"{n:02d}_long_{pipeline._safe(c['title'])}"
        mp4, jpg = base.with_suffix(".mp4"), base.with_suffix(".jpg")
        ok = False
        try:
            ok = intro.cut_long_with_intro(src, c["start_sec"], c["end_sec"], mp4, cfg, hype, streamer,
                                           c["title"], work, teaser=c.get("teaser"), segments=segs)
        except Exception as e:  # noqa: BLE001
            log.warning("הפתיח נכשל (%s) – חותך בלי פתיח", e)
        if not ok:
            from . import editor
            editor.cut_long(src, c["start_sec"], c["end_sec"], mp4)
        try:
            c["music_removed_sec"] = round(music.protect(mp4, cfg))
        except Exception as e:  # noqa: BLE001
            log.warning("בדיקת מוזיקה: %s", e)
        try:
            c["video_sec"] = round(media.duration(mp4))
            pre = intro.pre_roll(c["video_sec"], c["start_sec"], c["end_sec"], cfg)
            c["chapters"] = highlights.make_chapters(c, segs, cfg, pre)
        except Exception as e:  # noqa: BLE001
            log.debug("פרקים: %s", e)
        try:
            c.update(thumbnail.make_thumbnail(src, c["start_sec"], c["end_sec"], c["thumbnail_text"], jpg, cfg,
                                              badge=streamer, title=c["title"], work=work, slug=slug,
                                              paid_ai=True, about=f"{c.get('activity', '')}. {c['description']}"))
        except Exception as e:  # noqa: BLE001
            log.warning("טאמבנייל נכשל: %s", e)
        c.update(file=str(mp4), thumbnail=str(jpg), streamer=streamer, slug=slug, full_story=True,
                 from_short=index, source=str(src) if tmp is None else "")   # מחובר = זמני → מהקליף עצמו
        with pipeline.manifest_lock:
            clips = json.loads(manifest.read_text(encoding="utf-8"))
            clips.append(c)
            clips[index]["story_index"] = len(clips) - 1
            pipeline.save_manifest(manifest, clips)
            new = len(clips) - 1
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    log.info("📺✅ הסרטון הארוך של הסיפור המלא מוכן: %s", c["title"])
    telegram.notify(f"📺 {streamer}: הסיפור המלא מוכן כסרטון ארוך – {c['title']}")
    if pipeline.need_approval(cfg) and telegram.enabled():
        telegram.ask_approval(folder, new, c)
    if cfg.get("youtube", {}).get("auto_upload"):
        try:
            pipeline.upload_clips(manifest, cfg, slug)
        except Exception as e:  # noqa: BLE001
            log.warning("העלאה אוטומטית נכשלה: %s", e)
    return new


def start(cfg: dict, folder: str, index: int) -> bool:
    key = f"{folder}/{index}"
    if jobs.get(key) in ("waiting", "working"):
        return False
    jobs[key] = "waiting" if _LOCK.locked() else "working"

    def run():
        with _LOCK:
            jobs[key] = "working"
            try:
                jobs[key] = f"done:{make(cfg, folder, index)}"
            except Exception as e:  # noqa: BLE001
                log.warning("📺 הסיפור המלא נכשל: %s", e)
                jobs[key] = f"error: {e}"
    threading.Thread(target=run, daemon=True).start()
    return True
