"""מהקלטה גמורה -> קליפים + טאמבניילים -> יוטיוב."""
from __future__ import annotations

import json
import time
import logging
from pathlib import Path

from . import editor, highlights, intro, media, progress, thumbnail, transcribe, youtube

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
        log.warning("תמלול נכשל (%s) – ממשיך בלי תמלול", e)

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
    t0 = time.time()
    clips = highlights.select_highlights(video, folder, segments, loud, meta, streamer, total, cfg)
    log.info("🧠 נבחרו %d קליפים (%.1f דקות)", len(clips), (time.time() - t0) / 60)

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
        t0 = time.time()
        if c["kind"] == "short":
            editor.cut_short(video, c["start_sec"], c["end_sec"], mp4, segments, cfg)
        else:
            ok = False
            try:
                ok = intro.cut_long_with_intro(video, c["start_sec"], c["end_sec"], mp4, cfg, hype,
                                               streamer, c["title"], work)
            except Exception as e:  # noqa: BLE001
                log.warning("הפתיח נכשל (%s) – חותך בלי פתיח", e)
            if not ok:
                editor.cut_long(video, c["start_sec"], c["end_sec"], mp4)
        t_cut = time.time() - t0
        t0 = time.time()
        try:
            c.update(thumbnail.make_thumbnail(video, c["start_sec"], c["end_sec"], c["thumbnail_text"],
                                              jpg, cfg, badge=streamer, title=c["title"],
                                              work=work, slug=slug))
        except Exception as e:  # noqa: BLE001
            log.warning("טאמבנייל נכשל: %s", e)
        c["file"], c["thumbnail"], c["source"] = str(mp4), str(jpg), str(video)
        c["streamer"], c["slug"] = streamer, slug
        log.info("  ✂️  %s (%s, %.0fs) – חיתוך %.0f שנ', טאמבנייל %.0f שנ'", c["title"], c["kind"],
                 c["end_sec"] - c["start_sec"], t_cut, time.time() - t0)

    manifest = out_dir / "clips.json"
    manifest.write_text(json.dumps(clips, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("🏁 סיימתי את %s תוך %.1f דקות", folder.name, (time.time() - t_all) / 60)
    progress.finish(folder.name, learn=fresh)

    if upload and cfg.get("youtube", {}).get("auto_upload"):
        upload_clips(manifest, cfg, slug)
    return clips


def upload_one(manifest: Path, index: int, cfg: dict, service=None) -> str:
    """מעלה קליפ אחד מתוך clips.json ושומר את מזהה היוטיוב שלו."""
    clips = json.loads(manifest.read_text(encoding="utf-8"))
    c = clips[index]
    if c.get("youtube_id"):
        return c["youtube_id"]
    quota = youtube.DailyQuota(Path(cfg["paths"]["work"]) / "upload_quota.json",
                               cfg["youtube"].get("max_uploads_per_day", 6))
    if quota.remaining() <= 0:
        raise RuntimeError("הגענו למכסת ההעלאות היומית של יוטיוב. נסה שוב מחר.")
    service = service or youtube.get_service(cfg)
    slug = c.get("slug") or manifest.parent.name.split("_")[0]
    credit = cfg["youtube"].get("credit_line", "").format(slug=slug)
    title = c["title"] + (" #shorts" if c["kind"] == "short" else "")
    desc = f"{c['description']}\n\n{credit}\n\n" + " ".join(
        "#" + t.replace(" ", "") for t in c["tags"][:5])
    c["youtube_id"] = youtube.upload(service, Path(c["file"]), title, desc, c["tags"],
                                     Path(c["thumbnail"]), cfg)
    quota.add()
    clips = json.loads(manifest.read_text(encoding="utf-8"))
    clips[index]["youtube_id"] = c["youtube_id"]
    manifest.write_text(json.dumps(clips, ensure_ascii=False, indent=2), encoding="utf-8")
    return c["youtube_id"]


def upload_clips(manifest: Path, cfg: dict, slug: str) -> None:
    clips = json.loads(manifest.read_text(encoding="utf-8"))
    quota = youtube.DailyQuota(Path(cfg["paths"]["work"]) / "upload_quota.json",
                               cfg["youtube"].get("max_uploads_per_day", 6))
    service = youtube.get_service(cfg)
    credit = cfg["youtube"].get("credit_line", "").format(slug=slug)
    # שורטס קודם – הם מביאים מנויים מהר
    for c in sorted(clips, key=lambda c: c["kind"] != "short"):
        if c.get("youtube_id"):
            continue
        if quota.remaining() <= 0:
            log.warning("הגענו למכסת ההעלאות היומית – השאר יועלו מחר (python -m clipbot upload %s)",
                        manifest)
            break
        title = c["title"] + (" #shorts" if c["kind"] == "short" else "")
        desc = f"{c['description']}\n\n{credit}\n\n" + " ".join(
            "#" + t.replace(" ", "") for t in c["tags"][:5])
        c["youtube_id"] = youtube.upload(service, Path(c["file"]), title, desc, c["tags"],
                                         Path(c["thumbnail"]), cfg)
        quota.add()
        manifest.write_text(json.dumps(clips, ensure_ascii=False, indent=2), encoding="utf-8")
