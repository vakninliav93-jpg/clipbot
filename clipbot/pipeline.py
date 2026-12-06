"""מהקלטה גמורה -> קליפים + טאמבניילים -> יוטיוב."""
from __future__ import annotations

import json
import threading
import time
import logging
from pathlib import Path

from . import editor, highlights, intro, media, progress, telegram, thumbnail, transcribe, youtube

log = logging.getLogger("clipbot.pipeline")


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in name)[:60]


def process_recording(folder: Path, cfg: dict, upload: bool = True) -> list[dict]:
    folder = Path(folder)
    video = folder / "video.ts"
    if not video.exists():
        video = next((p for p in folder.iterdir() if p.suffix in (".ts", ".mp4", ".mkv")), video)
    meta_file = folder / "meta.json"
    meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.exists() else {}
    slug = meta.get("slug", folder.name.split("_")[0])
    streamer = next((s.get("display_name", slug) for s in cfg["streamers"] if s["slug"] == slug), slug)

    work = Path(cfg["paths"]["work"]) / folder.name
    out_dir = Path(cfg["paths"]["output"]) / folder.name
    work.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    total = media.duration(video)
    log.info("⚙️ מעבד את %s (%.0f דקות וידאו)", folder.name, total / 60)
    t_all = time.time()
    fresh = not (work / "transcript.json").exists()   # רק עיבוד מלא מלמד את המהירות
    progress.start(folder.name, total / 60)

    loud_cache = work / "loudness.json"
    if loud_cache.exists():
        loud = json.loads(loud_cache.read_text())
    else:
        t0 = time.time()
        loud = media.loudness_per_second(video)
        loud_cache.write_text(json.dumps(loud))
        log.info("🔊 ניתוח עוצמת קול: %.1f דקות", (time.time() - t0) / 60)

    segments: list[dict] = []
    try:
        progress.update(folder.name, "transcribe")
        segments = transcribe.transcribe(video, work, cfg,
                                         on_progress=lambda f: progress.update(folder.name, "transcribe", f))
    except Exception as e:  # noqa: BLE001
        # תמלול שנכשל ≠ "לא דיברו". בלי תמלול אי אפשר לבחור טוב – מנסים שוב עוד מעט (לא מוותרים על הקטע)
        progress.finish(folder.name)
        raise highlights.RetryLater(f"התמלול נכשל ({str(e)[:120]})") from e

    if segments and total > 600:
        words = sum(len(x["text"].split()) for x in segments)
        wpm = words / (total / 60)
        min_wpm = cfg["highlights"].get("min_words_per_minute", 6)
        if wpm < min_wpm:
            log.info("😴 בקטע %s כמעט לא מדברים (%.1f מילים לדקה) – נראה שהסטרימר ישן/AFK. מדלג.",
                     folder.name, wpm)
            (work / "skipped.json").write_text(json.dumps({"reason": "quiet", "wpm": wpm}))
            progress.finish(folder.name)
            return []
    (work / "skipped.json").unlink(missing_ok=True)

    progress.update(folder.name, "select")
    # אם העיבוד נקטע (עדכון/כיבוי) – ממשיכים מאיפה שעצרנו, בלי לבחור ולחתוך הכול מחדש
    sel_cache = work / "selection.json"
    if sel_cache.exists():
        clips = json.loads(sel_cache.read_text(encoding="utf-8"))
        log.info("↩️ ממשיך עיבוד שנקטע: %d קליפים כבר נבחרו", len(clips))
    else:
        t0 = time.time()
        clips = highlights.select_highlights(video, folder, segments, loud, meta, streamer, total, cfg)
        log.info("🧠 נבחרו %d קליפים (%.1f דקות)", len(clips), (time.time() - t0) / 60)
        sel_cache.write_text(json.dumps(clips, ensure_ascii=False), encoding="utf-8")
    if not clips:
        log.info("🥱 בקטע %s לא היה שום דבר מעניין מספיק לערוץ – לא יוצר קליפים ולא מעלה.", folder.name)
        telegram.notify(f"🥱 {streamer}: עברתי על {total / 60:.0f} דקות לייב ולא היה שם משהו שווה לערוץ.")
        (work / "skipped.json").write_text(json.dumps({"reason": "boring"}))
        clear_resume(work)
        progress.finish(folder.name)
        return []

    try:  # לתקציר בפתיח: איפה היו הרגעים הכי חמים
        hype = highlights.hype_curve(
            highlights.chat_rate(folder / "chat.jsonl", meta.get("started_at", 0), int(total) + 1), loud)
    except Exception:  # noqa: BLE001
        hype = loud

    for i, c in enumerate(clips, 1):
        progress.update(folder.name, "clips", (i - 1) / max(1, len(clips)))
        base = out_dir / f"{i:02d}_{c['kind']}_{_safe(c['title'])}"
        mp4 = base.with_suffix(".mp4")
        jpg = base.with_suffix(".jpg")
        done = work / f"done_{i:02d}.json"
        if done.exists() and mp4.exists():
            c.update(json.loads(done.read_text(encoding="utf-8")))
            continue
        if c["kind"] == "moment":   # נכנס רק לסרטון "הרגעים הכי מטורפים" – לא נחתך כשורט בנפרד
            c["source"], c["streamer"], c["slug"] = str(video), streamer, slug
            continue
        t0 = time.time()
        if c["kind"] == "short":
            cam = None
            try:
                from . import faces
                cam = faces.find_cam(video, work)
            except Exception as e:  # noqa: BLE001
                log.debug("find_cam: %s", e)
            a, b = int(c["start_sec"]), int(c["end_sec"])
            win = loud[a + 2:b - 1]
            punch = (win.index(max(win)) + 2 + a - c["start_sec"]) if len(win) > 3 else None
            try:
                editor.cut_short(video, c["start_sec"], c["end_sec"], mp4, segments, cfg, cam=cam, punch_at=punch)
            except Exception as e:  # noqa: BLE001
                log.warning("העריכה החדשה של השורט נכשלה (%s) – עורך בסגנון הפשוט", e)
                editor.cut_short(video, c["start_sec"], c["end_sec"], mp4, segments, cfg)
        else:
            ok = False
            try:
                ok = intro.cut_long_with_intro(video, c["start_sec"], c["end_sec"], mp4, cfg, hype,
                                               streamer, c["title"], work, teaser=c.get("teaser"),
                                               segments=segments)
            except Exception as e:  # noqa: BLE001
                log.warning("הפתיח נכשל (%s) – חותך בלי פתיח", e)
            if not ok:
                editor.cut_long(video, c["start_sec"], c["end_sec"], mp4)
        try:  # הגנה מזכויות יוצרים: מוזיקה ברקע → נשאר רק הקול של הסטרימר
            from . import music
            c["music_removed_sec"] = round(music.protect(mp4, cfg))
        except Exception as e:  # noqa: BLE001
            log.warning("בדיקת מוזיקה: %s", e)
        t_cut = time.time() - t0
        try:  # האורך האמיתי של הקובץ (כולל הפתיח)
            c["video_sec"] = round(media.duration(mp4))
        except Exception:  # noqa: BLE001
            pass
        if c["kind"] == "long" and not c.get("chapters"):
            try:  # פרקים בתיאור (00:00 פתיח, 01:30 ...)
                off = intro.pre_roll(c.get("video_sec", 0), c["start_sec"], c["end_sec"], cfg) \
                    if c.get("video_sec") else 0.0
                c["chapters"] = highlights.make_chapters(c, segments, cfg, off)
            except Exception as e:  # noqa: BLE001
                log.debug("פרקים: %s", e)
        t0 = time.time()
        try:
            c.update(thumbnail.make_thumbnail(video, c["start_sec"], c["end_sec"], c["thumbnail_text"],
                                              jpg, cfg, badge=streamer, title=c["title"],
                                              work=work, slug=slug, paid_ai=c["kind"] == "long",
                                              about=f"{c.get('activity', '')}. {c.get('description', '')}".strip(". ")))
        except Exception as e:  # noqa: BLE001
            log.warning("טאמבנייל נכשל: %s", e)
        c["file"], c["thumbnail"], c["source"] = str(mp4), str(jpg), str(video)
        c["streamer"], c["slug"] = streamer, slug
        done.write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
        log.info("  ✂️  %s (%s, %.0fs) – חיתוך %.0f שנ', טאמבנייל %.0f שנ'", c["title"], c["kind"],
                 c["end_sec"] - c["start_sec"], t_cut, time.time() - t0)

    manifest = out_dir / "clips.json"
    save_manifest(manifest, clips)
    clear_resume(work)
    log.info("🏁 סיימתי את %s תוך %.1f דקות", folder.name, (time.time() - t_all) / 60)
    progress.finish(folder.name, learn=fresh)
    n_s = sum(c["kind"] == "short" for c in clips)
    n_l = sum(c["kind"] == "long" for c in clips)
    telegram.notify(f"🎬 {streamer}: מוכנים {n_l} סרטונים ארוכים ו-{n_s} שורטס חדשים.")
    if need_approval(cfg) and telegram.enabled():
        for i, c in enumerate(clips):
            if c["kind"] != "moment":
                telegram.ask_approval(folder.name, i, c)

    if upload and cfg.get("youtube", {}).get("auto_upload"):
        try:
            upload_clips(manifest, cfg, slug)
        except Exception as e:  # noqa: BLE001
            log.warning("העלאה אוטומטית נכשלה: %s", e)
    return clips


def save_manifest(path: Path, clips: list) -> None:
    """שמירה "אטומית": כותבים לקובץ זמני ומחליפים בבת אחת – אף אחד לא יקרא קובץ חצי-כתוב."""
    tmp = path.with_name(path.name + f".{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(clips, ensure_ascii=False, indent=2), encoding="utf-8")
    for attempt in range(20):
        try:
            tmp.replace(path)
            return
        except PermissionError:   # ב-Windows: מישהו קורא את הקובץ בדיוק עכשיו
            time.sleep(0.05 * (attempt + 1))
    path.write_text(tmp.read_text(encoding="utf-8"), encoding="utf-8")
    tmp.unlink(missing_ok=True)


def need_approval(cfg: dict) -> bool:
    """"אישור לפני העלאה": קליף עולה אוטומטית רק אחרי 👍 בטלגרם."""
    return bool(cfg.get("youtube", {}).get("require_approval")) and telegram.enabled()


def set_decision(manifest: Path, index: int, ok: bool) -> dict:
    with manifest_lock:
        clips = json.loads(manifest.read_text(encoding="utf-8"))
        clips[index]["approved"] = ok
        save_manifest(manifest, clips)
    return clips[index]


def clear_resume(work: Path) -> None:
    """מוחק את סימוני "איפה עצרנו" (כשסיימנו, או כשמבקשים לעבד מחדש מאפס)."""
    for f in [work / "selection.json", *work.glob("done_*.json")]:
        f.unlink(missing_ok=True)


_upload_lock = threading.Lock()
_uploading: set[str] = set()
# נעילה אחת לכל קריאה+כתיבה של clips.json (גם מהממשק) – כדי שאף שמירה לא תדרוס אחרת
manifest_lock = threading.RLock()


def _yt_title(c: dict) -> str:
    """כותרת עד 100 תווים (המגבלה של יוטיוב), ובשורטס – #shorts תמיד נשאר בסוף."""
    if c["kind"] == "short":
        return c["title"][:100 - len(" #shorts")].rstrip() + " #shorts"
    return c["title"][:100]


def yt_description(c: dict, cfg: dict, manifest: Path) -> str:
    slug = c.get("slug") or manifest.parent.name.rsplit("_", 2)[0]
    credit = cfg["youtube"].get("credit_line", "").format(slug=slug)
    chapters = f"\n\n{c['chapters']}" if c.get("chapters") else ""
    hook = f"{c['hook']}\n\n" if c.get("hook") and c["hook"] not in c.get("description", "") else ""
    return f"{hook}{c['description']}{chapters}\n\n{credit}\n\n" + " ".join(
        "#" + t.replace(" ", "") for t in c.get("tags", [])[:5])


def sync_to_youtube(manifest: Path, index: int, cfg: dict) -> None:
    """אחרי עריכה בממשק: מעדכן גם ביוטיוב את הכותרת/התיאור/התגיות של סרטון שכבר עלה."""
    with manifest_lock:
        c = json.loads(manifest.read_text(encoding="utf-8"))[index]
    if not c.get("youtube_id"):
        return
    youtube.update_meta(cfg, c["youtube_id"], _yt_title(c), yt_description(c, cfg, manifest),
                        c.get("tags", []))
    log.info("✏️ עודכן גם ביוטיוב: %s", c["title"])


def upload_one(manifest: Path, index: int, cfg: dict, service=None) -> str:
    """מעלה קליפ אחד מתוך clips.json ושומר את מזהה היוטיוב שלו."""
    key = f"{manifest.parent.name}/{index}"
    with _upload_lock:  # לא להעלות את אותו קליף פעמיים (ידני + אוטומטי במקביל)
        if key in _uploading:
            raise RuntimeError("הקליף כבר בהעלאה")
        _uploading.add(key)
    try:
        c = json.loads(manifest.read_text(encoding="utf-8"))[index]
        if c.get("youtube_id"):
            return c["youtube_id"]
        if c.get("deleted") or not Path(c.get("file") or "").is_file():
            raise RuntimeError("קובץ הקליף לא קיים (נמחק?)")
        quota = youtube.DailyQuota(Path(cfg["paths"]["work"]) / "upload_quota.json",
                                   cfg["youtube"].get("max_uploads_per_day", 6))
        if quota.remaining() <= 0:
            raise RuntimeError("הגענו למכסת ההעלאות היומית של יוטיוב. נסה שוב מחר.")
        service = service or youtube.get_service(cfg)
        desc = yt_description(c, cfg, manifest)
        thumb = Path(c.get("thumbnail") or "")
        vid = youtube.upload(service, Path(c["file"]), _yt_title(c), desc, c.get("tags", []),
                             thumb if thumb.is_file() else None, cfg, kind=c["kind"])
        quota.add()
        with manifest_lock:
            clips = json.loads(manifest.read_text(encoding="utf-8"))  # קוראים מחדש – אולי ערכו בינתיים
            clips[index]["youtube_id"] = vid
            if vid in youtube.last_thumb_error and c["kind"] == "long":
                clips[index]["thumb_pending"] = youtube.last_thumb_error.pop(vid)
            save_manifest(manifest, clips)
        log.info("⬆️ הועלה ליוטיוב: %s", c["title"])
        telegram.notify(f"⬆️ עלה ליוטיוב: {c['title']}\nhttps://youtu.be/{vid}")
        return vid
    finally:
        with _upload_lock:
            _uploading.discard(key)


def pending_uploads(manifest: Path, cfg: dict | None = None) -> list[int]:
    """אינדקסים של קליפים שעוד לא הועלו – שורטס קודם (הם מביאים מנויים מהר).
    במצב "אישור לפני העלאה" – רק מה שאושר ב-👍."""
    approval = need_approval(cfg) if cfg else False
    try:
        clips = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    idx = [i for i, c in enumerate(clips)
           if not c.get("youtube_id") and not c.get("deleted") and Path(c.get("file") or "").is_file()
           and c.get("approved") is not False and (not approval or c.get("approved") is True)
           and c.get("kind") in ("short", "long")
           and (not c.get("heuristic") or c.get("approved") is True)]   # נבחר בלי AI → רק באישור ידני
    return sorted(idx, key=lambda i: clips[i]["kind"] != "short")


def upload_clips(manifest: Path, cfg: dict, slug: str = "") -> int:
    """מעלה את כל מה שעוד לא הועלה. קליף שנכשל לא עוצר את השאר. מחזיר כמה הועלו."""
    quota = youtube.DailyQuota(Path(cfg["paths"]["work"]) / "upload_quota.json",
                               cfg["youtube"].get("max_uploads_per_day", 6))
    service, n = None, 0
    for i in pending_uploads(manifest, cfg):
        if quota.remaining() <= 0:
            log.info("הגענו למכסת ההעלאות היומית – השאר יועלו אוטומטית מחר")
            break
        try:
            service = service or youtube.get_service(cfg)
            upload_one(manifest, i, cfg, service)
            n += 1
        except Exception as e:  # noqa: BLE001
            log.warning("העלאה של קליף %d נכשלה: %s", i + 1, e)
    return n


def find_source(c: dict, folder: str, cfg: dict) -> Path | None:
    """ההקלטה המלאה של קליף – גם אם הנתיב שנשמר השתנה (תיקייה הועברה / נתיב יחסי)."""
    src = Path(c.get("source") or "")
    if src.is_file():
        return src
    d = Path(cfg["paths"]["recordings"]) / folder
    if src.name and (d / src.name).is_file():
        return d / src.name
    if d.is_dir():
        return next((f for f in sorted(d.iterdir()) if f.suffix in (".ts", ".mp4", ".mkv")), None)
    return None


def restore_clip(folder: str, index: int, cfg: dict) -> None:
    """♻️ קליף שנמחק בטעות: חותכים אותו מחדש מההקלטה המלאה (אם היא עוד במחשב), כולל טאמבנייל."""
    manifest = Path(cfg["paths"]["output"]) / folder / "clips.json"
    with manifest_lock:
        c = json.loads(manifest.read_text(encoding="utf-8"))[index]
    video = find_source(c, folder, cfg)
    if video is None:
        raise RuntimeError("ההקלטה המלאה כבר נמחקה מהמחשב – אי אפשר לשחזר את הקליף")
    work = Path(cfg["paths"]["work"]) / folder
    try:
        segments = json.loads((work / "transcript.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        segments = []
    mp4 = Path(c.get("file") or (manifest.parent / f"{index + 1:02d}_{c['kind']}_{_safe(c['title'])}.mp4"))
    jpg = Path(c.get("thumbnail") or mp4.with_suffix(".jpg"))
    a, b = c["start_sec"], c["end_sec"]
    log.info("♻️ משחזר את \"%s\"...", c["title"])
    if c["kind"] == "short":
        cam = None
        try:
            from . import faces
            cam = faces.find_cam(video, work)
        except Exception as e:  # noqa: BLE001
            log.debug("find_cam: %s", e)
        try:
            editor.cut_short(video, a, b, mp4, segments, cfg, cam=cam)
        except Exception as e:  # noqa: BLE001
            log.warning("העריכה החדשה נכשלה (%s) – עורך בסגנון הפשוט", e)
            editor.cut_short(video, a, b, mp4, segments, cfg)
    else:
        ok = False
        try:
            ok = intro.cut_long_with_intro(video, a, b, mp4, cfg, highlights.hype_for_folder(cfg, folder),
                                           c.get("streamer", ""), c["title"], work, teaser=c.get("teaser"),
                                           segments=segments)
        except Exception as e:  # noqa: BLE001
            log.warning("הפתיח נכשל (%s) – חותך בלי פתיח", e)
        if not ok:
            editor.cut_long(video, a, b, mp4)
    try:
        from . import music
        music.protect(mp4, cfg)
    except Exception as e:  # noqa: BLE001
        log.warning("בדיקת מוזיקה: %s", e)
    res = {}
    try:
        res = thumbnail.make_thumbnail(video, a, b, c.get("thumbnail_text", ""), jpg, cfg,
                                       badge=c.get("streamer"), title=c["title"], work=work, slug=c.get("slug"),
                                       paid_ai=c["kind"] == "long",
                                       about=f"{c.get('activity', '')}. {c.get('description', '')}".strip(". "))
    except Exception as e:  # noqa: BLE001
        log.warning("טאמבנייל נכשל: %s", e)
    with manifest_lock:
        clips = json.loads(manifest.read_text(encoding="utf-8"))
        clips[index].update(res, file=str(mp4), thumbnail=str(jpg))
        clips[index].pop("deleted", None)
        save_manifest(manifest, clips)
    log.info("♻️✅ שוחזר: %s", c["title"])
