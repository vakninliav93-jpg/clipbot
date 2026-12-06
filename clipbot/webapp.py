"""האפליקציה: שרת מקומי + ממשק בדפדפן.  הפעלה: python -m clipbot.webapp"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime
from pathlib import Path

import yaml
from flask import Flask, abort, jsonify, request, send_file

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)

from . import branding, fullstory, intro, learning, progress, telegram, thumbnail, updater, weekly, youtube
from . import media as media_mod  # noqa: E402
from .config import load_config, setup_logging  # noqa: E402
from .pipeline import clear_resume, pending_uploads, save_manifest, set_decision, upload_clips, upload_one  # noqa: E402
from .service import ClipService, LogBuffer  # noqa: E402

CONFIG_PATH = ROOT / "config.yaml"
if not CONFIG_PATH.exists():
    shutil.copy(ROOT / "config.example.yaml", CONFIG_PATH)

setup_logging()
logbuf = LogBuffer()
logging.getLogger().addHandler(logbuf)
log = logging.getLogger("clipbot.app")

cfg = load_config(CONFIG_PATH)
cfg.setdefault("youtube", {}).setdefault("auto_upload", False)
if cfg.get("anthropic_api_key"):
    os.environ["ANTHROPIC_API_KEY"] = cfg["anthropic_api_key"]
cfg.setdefault("updates", {}).setdefault("repo", "")
cfg["updates"].setdefault("auto", True)
cfg.setdefault("thumbnail", {}).setdefault("use_ai", True)
service = ClipService(cfg)
update_info: dict = {"current": updater.local_version(), "available": False, "configured": False}
uploads: dict[str, str] = {}  # clip id -> "uploading" / "error: ..."
thumb_jobs: dict[str, str] = {}  # clip id -> "waiting" / "working" / "error: ..."
from .pipeline import manifest_lock as _manifest_lock  # noqa: E402  אותה נעילה כמו בהעלאה

app = Flask(__name__, static_folder=str(Path(__file__).parent / "static"), static_url_path="/static")
app.json.ensure_ascii = False


_cfg_lock = threading.Lock()


def save_config() -> None:
    """שמירה בטוחה: כותבים לקובץ זמני ורק אז מחליפים – כך הקובץ אף פעם לא נשאר חצי כתוב
    (למשל אם התוכנה נסגרת באמצע עדכון), ושומרים גיבוי של הגרסה הקודמת."""
    text = yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False)
    with _cfg_lock:
        tmp = CONFIG_PATH.with_suffix(".yaml.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)
        try:
            shutil.copy2(CONFIG_PATH, CONFIG_PATH.with_suffix(".yaml.bak"))
        except OSError:
            pass


def data_dirs() -> list[Path]:
    return [Path(cfg["paths"][k]).resolve() for k in ("recordings", "output", "work")]


def media_url(p: str | None) -> str | None:
    if not p or not Path(p).exists():
        return None
    return f"/media?p={urllib.parse.quote(str(Path(p).resolve()))}&v={int(Path(p).stat().st_mtime)}"


def manifests() -> list[Path]:
    return sorted(Path(cfg["paths"]["output"]).glob("*/clips.json"), reverse=True)


def read_manifest(folder: str) -> tuple[Path, list[dict]]:
    m = Path(cfg["paths"]["output"]) / folder / "clips.json"
    if not m.exists() or "/" in folder or "\\" in folder or ".." in folder:
        abort(404)
    return m, json.loads(m.read_text(encoding="utf-8"))


# ---------------- דפים ----------------

@app.get("/")
def index():
    r = send_file(Path(__file__).parent / "static" / "index.html", max_age=0)
    r.headers["Cache-Control"] = "no-store"   # אחרי עדכון – תמיד הדף החדש, לא עותק ישן מהדפדפן
    return r


@app.get("/media")
def media():
    p = Path(request.args.get("p", "")).resolve()
    if not p.is_file() or not any(d in p.parents for d in data_dirs()):
        abort(404)
    return send_file(p, conditional=True)


# ---------------- סטטוס ----------------

@app.post("/api/claude/retry")
def claude_retry():
    service.retry_claude()
    return jsonify(ok=True)


def _skip_reason(name: str) -> str | None:
    f = Path(cfg["paths"]["work"]) / name / "skipped.json"
    if not f.exists():
        return None
    try:
        return json.loads(f.read_text()).get("reason") or "quiet"
    except (OSError, ValueError):
        return "quiet"


@app.get("/api/state")
def state():
    streamers = []
    for s in cfg["streamers"]:
        st = service.status.get(s["slug"], {})
        streamers.append({**s, "live": st.get("live", False), "state": st.get("state", "idle"),
                          "title": st.get("title", ""), "since": st.get("since"),
                          "checked": st.get("checked"),
                          "paused": service.is_paused(s["slug"]),
                          "record_limit": service.record_limit(s["slug"]),
                          "done_live": s["slug"] in service.done_live,
                          "paused_until": (None if service.paused.get(s["slug"]) in (None, float("inf"))
                                           else service.paused[s["slug"]])})
    recs = []
    rec_dir = Path(cfg["paths"]["recordings"])
    for d in sorted((p for p in rec_dir.iterdir() if p.is_dir()), reverse=True)[:30]:
        try:  # תיקייה יכולה להימחק בדיוק עכשיו (ניקוי אוטומטי) – לא מפילים את המסך בגלל זה
            size = sum(f.stat().st_size for f in d.iterdir() if f.is_file())
            meta = d / "meta.json"
            m = json.loads(meta.read_text(encoding="utf-8")) if meta.exists() else {}
            newest = max((f.stat().st_mtime for f in d.iterdir()), default=0)
        except (OSError, ValueError):
            continue
        recs.append({"name": d.name, "size_mb": round(size / 1e6), "title": m.get("stream_title", ""),
                     "finished": "ended_at" in m or time.time() - newest > 180,
                     "has_clips": (Path(cfg["paths"]["output"]) / d.name / "clips.json").exists(),
                     "processing": d.name in service.processing,
                     "queued": d.name in service.queued,
                     "progress": progress.info(d.name) if d.name in service.processing else None,
                     "skipped": _skip_reason(d.name)})
    total, used, free = shutil.disk_usage(ROOT)
    eta = queue_eta()
    quota = youtube.DailyQuota(Path(cfg["paths"]["work"]) / "upload_quota.json",
                               cfg["youtube"].get("max_uploads_per_day", 6))
    return jsonify({
        "running": service.running,
        "streamers": streamers,
        "recordings": recs,
        "eta": eta,
        "claude_problem": service.claude_problem,
        "logs": list(logbuf.lines)[-120:],
        "disk_free_gb": round(free / 1e9, 1),
        "youtube": {"has_secret": Path(cfg["youtube"]["client_secrets_file"]).exists(),
                    "connected": Path(cfg["youtube"]["token_file"]).exists(),
                    "uploads_left_today": quota.remaining()},
        "settings": {
            "stream_quality": cfg["watch"].get("stream_quality", "best"),
            "max_long_clips": cfg["highlights"]["max_long_clips"],
            "max_shorts": cfg["highlights"]["max_shorts"],
            "min_score": cfg["highlights"].get("min_score", 7),
            "use_claude": cfg["highlights"].get("use_claude", True),
            "has_claude_key": bool(os.environ.get("ANTHROPIC_API_KEY")),
            "auto_upload": cfg["youtube"].get("auto_upload", False),
            "privacy": cfg["youtube"].get("privacy", "private"),
            "transcription_model": cfg["transcription"]["model"],
            "delete_after_days": cfg["watch"].get("delete_recording_after_days", 1),
            "chunk_minutes": cfg["watch"].get("chunk_minutes", 120),
            "thumb_ai": cfg["thumbnail"].get("use_ai", True),
            "long_intro": all(intro.settings(cfg).values()),
            "has_logo": bool(list((Path(cfg["paths"]["output"]) / "_branding").glob("channel_logo.*"))),
            "update_repo": cfg["updates"].get("repo", ""),
            "telegram": bool(cfg.get("telegram", {}).get("chat_id")),
            "telegram_token": bool(cfg.get("telegram", {}).get("token")),
            "require_approval": bool(cfg["youtube"].get("require_approval")),
            "schedule": cfg["youtube"].get("schedule", True),
            "remove_music": cfg.get("editing", {}).get("remove_music", True),
            "long_mode": cfg.get("editing", {}).get("long_mode", "compilation"),
            "has_image_key": bool(cfg["thumbnail"].get("image_api_key")),
            "auto_update": cfg["updates"].get("auto", True),
        },
        "update": update_info,
    })


_dur_cache: dict[str, float] = {}


def _video_min(name: str) -> float:
    if name not in _dur_cache:
        d = Path(cfg["paths"]["recordings"]) / name
        vid = next((f for f in d.iterdir() if f.suffix in (".ts", ".mp4", ".mkv")), None) if d.exists() else None
        try:
            _dur_cache[name] = media_mod.duration(vid) / 60 if vid else 0.0
        except Exception:  # noqa: BLE001
            _dur_cache[name] = 0.0
    return _dur_cache[name]


def queue_eta() -> dict | None:
    """כמה זמן עד שכל מה שבתור מעובד (בהתחשב בכמה מעבדים במקביל)."""
    if not (service.processing or service.queued):
        return None
    left = sum((progress.info(n) or {}).get("left_min", progress.estimate_min(_video_min(n)))
               for n in list(service.processing))
    left += sum(progress.estimate_min(_video_min(n)) for n in list(service.queued))
    workers = max(1, int(cfg.get("processing", {}).get("workers", 2)))
    par = min(workers, len(service.processing) + len(service.queued))
    minutes = left / max(1, par)
    return {"minutes": round(minutes, 1), "done_at": time.time() + minutes * 60,
            "count": len(service.processing) + len(service.queued)}


@app.post("/api/watch")
def watch():
    on = bool(request.json.get("on"))
    service.start() if on else service.stop()
    cfg["watch"]["enabled"] = on  # נזכר גם אחרי הפעלה מחדש / עדכון
    save_config()
    return jsonify(ok=True)


@app.post("/api/check")
def check():
    threading.Thread(target=service.check_all, daemon=True).start()
    return jsonify(ok=True)


# ---------------- סטרימרים ----------------

@app.post("/api/streamers")
def add_streamer():
    url = (request.json.get("url") or "").strip()
    m = re.search(r"(?:kick\.com/)?([A-Za-z0-9_\-]+)/?$", url)
    if not m:
        return jsonify(error="קישור לא תקין. דוגמה: https://kick.com/odedsvr"), 400
    slug = m.group(1).lower()
    if any(s["slug"] == slug for s in cfg["streamers"]):
        return jsonify(error="הסטרימר כבר ברשימה"), 400
    cfg["streamers"].append({"slug": slug, "display_name": request.json.get("name") or slug})
    save_config()
    log.info("➕ נוסף סטרימר: %s", slug)
    threading.Thread(target=service.check_all, daemon=True).start()
    return jsonify(ok=True)


@app.delete("/api/streamers/<slug>")
def remove_streamer(slug):
    cfg["streamers"] = [s for s in cfg["streamers"] if s["slug"] != slug]
    service.status.pop(slug, None)
    save_config()
    log.info("➖ הוסר סטרימר: %s", slug)
    return jsonify(ok=True)


@app.post("/api/streamers/<slug>/pause")
def pause_streamer(slug):
    service.pause(slug, float(request.json.get("hours", 0)))
    return jsonify(ok=True)


@app.post("/api/streamers/<slug>/limit")
def streamer_limit(slug):
    """⏱️ כמה דקות להקליט מכל לייב (0 = עד שהלייב נגמר)."""
    s = next((x for x in cfg["streamers"] if x["slug"] == slug), None)
    if not s:
        abort(404)
    s["max_record_min"] = max(0, min(24 * 60, int(float((request.json or {}).get("minutes") or 0))))
    save_config()
    log.info("⏱️ %s: %s", slug, f"מקליט {s['max_record_min']} דקות מכל לייב" if s["max_record_min"] else "מקליט עד סוף הלייב")
    return jsonify(ok=True)


@app.post("/api/streamers/<slug>/resume")
def resume_streamer(slug):
    service.resume(slug)
    return jsonify(ok=True)


# ---------------- הקלטות ----------------

@app.post("/api/recordings/<name>/process")
def process_recording(name):
    folder = Path(cfg["paths"]["recordings"]) / name
    if not folder.is_dir() or ".." in name:
        abort(404)
    if (Path(cfg["paths"]["output"]) / name / "clips.json").exists():
        clear_resume(Path(cfg["paths"]["work"]) / name)  # "עבד מחדש" = לבחור קליפים חדשים
    service.process_folder(folder)
    return jsonify(ok=True)


@app.delete("/api/recordings/<name>")
def delete_recording(name):
    folder = Path(cfg["paths"]["recordings"]) / name
    if not folder.is_dir() or ".." in name:
        abort(404)
    shutil.rmtree(folder, ignore_errors=True)
    return jsonify(ok=True)


# ---------------- קליפים ----------------

@app.get("/api/clips")
def clips():
    out = []
    stats = learning.load()
    for m in manifests():
        for i, c in enumerate(json.loads(m.read_text(encoding="utf-8"))):
            if c.get("kind") == "moment":   # רגע שנכנס רק לסרטון הרגעים
                continue
            if c.get("deleted"):
                cid = f"{m.parent.name}/{i}"
                out.append({**c, "id": cid, "folder": m.parent.name, "index": i, "deleted": True,
                            "can_restore": Path(c.get("trash_file") or "").is_file()
                            or pipeline_find_source(c, m.parent.name) is not None,
                            "src_info": _src_info(c, m.parent.name),
                            "restore_status": restore_jobs.get(cid), "story_status": fullstory.jobs.get(cid),
                            "duration": round(c["end_sec"] - c["start_sec"])})
                continue
            cid = f"{m.parent.name}/{i}"
            out.append({**c, "id": cid, "folder": m.parent.name, "index": i,
                        "video_url": media_url(c.get("file")),
                        "thumb_url": media_url(c.get("thumbnail")),
                        "duration": c.get("video_sec") or round(c["end_sec"] - c["start_sec"]),
                        "upload_status": uploads.get(cid), "thumb_status": thumb_jobs.get(cid),
                        "story_status": fullstory.jobs.get(cid),
                        "views": stats.get(c.get("youtube_id") or "", {}).get("views"),
                        "likes": stats.get(c.get("youtube_id") or "", {}).get("likes"),
                        "comments": stats.get(c.get("youtube_id") or "", {}).get("comments"),
                        "published": stats.get(c.get("youtube_id") or "", {}).get("published"),
                        "public": stats.get(c.get("youtube_id") or "", {}).get("public")})
    return jsonify(out)


@app.get("/api/chat/<slug>")
def chat_feed(slug):
    """הצ'אט של הלייב האחרון של הסטרימר (מההקלטה) – ההודעות האחרונות + כמה הודעות בדקה."""
    after = float(request.args.get("after", 0) or 0)
    rec = Path(cfg["paths"]["recordings"])
    dirs = sorted((d for d in rec.glob(f"{slug}_*") if (d / "chat.jsonl").exists()), reverse=True)
    if not dirs:
        return jsonify(messages=[], rate=0, folder=None)
    f = dirs[0] / "chat.jsonl"
    try:
        with f.open("rb") as fh:
            start = max(0, f.stat().st_size - 200_000)
            fh.seek(start)
            lines = fh.read().decode("utf-8", "ignore").splitlines()[1 if start else 0:]   # שורה חתוכה בהתחלה
    except OSError:
        return jsonify(messages=[], rate=0, folder=dirs[0].name)
    msgs = []
    for ln in lines:
        try:
            msgs.append(json.loads(ln))
        except ValueError:
            continue
    now = time.time()
    rate = sum(1 for m in msgs if now - m.get("t", 0) <= 60)
    return jsonify(messages=[m for m in msgs if m.get("t", 0) > after][-200:], rate=rate,
                   folder=dirs[0].name, live=now - os.path.getmtime(f) < 120)


@app.get("/api/stats")
def stats_page():
    """סטטיסטיקות מהערוץ: סיכום, לפי סטרימר, הכי נצפים, סוגי כותרות ומבחני A/B."""
    data = learning.load()
    clips_by_id = {}
    for m in manifests():
        try:
            for i, c in enumerate(json.loads(m.read_text(encoding="utf-8"))):
                if c.get("youtube_id"):
                    clips_by_id[c["youtube_id"]] = (m.parent.name, i, c)
        except (OSError, ValueError):
            continue
    vids = []
    for vid, v in data.items():
        folder, i, c = clips_by_id.get(vid, (None, None, {}))
        vids.append({"id": vid, "title": c.get("title") or v.get("title", ""), "kind": v.get("kind", ""),
                     "streamer": v.get("streamer", ""), "views": v.get("views", 0), "likes": v.get("likes", 0),
                     "comments": v.get("comments", 0), "published": v.get("published", ""),
                     "formula": v.get("formula", ""), "thumb_url": media_url(c.get("thumbnail")),
                     "ab": c.get("ab") or {}, "public": v.get("public", True)})
    tot = {k: sum(x[k] for x in vids) for k in ("views", "likes", "comments")}
    tot["videos"] = len(vids)
    week = time.time() - 7 * 86400

    def ts(x):
        try:
            return datetime.fromisoformat(x["published"].replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError):
            return 0
    by = {}
    for x in vids:
        b = by.setdefault(x["streamer"] or "?", {"name": x["streamer"] or "?", "videos": 0, "views": 0, "likes": 0})
        b["videos"] += 1
        b["views"] += x["views"]
        b["likes"] += x["likes"]
    kinds = {k: {"videos": sum(1 for x in vids if x["kind"] == k),
                 "views": sum(x["views"] for x in vids if x["kind"] == k)} for k in ("short", "long")}
    tests = [x for x in vids if x["ab"].get("stage", 0) in (1, 2, 3)]
    return jsonify(
        totals=tot, week_videos=sum(1 for x in vids if ts(x) >= week),
        week_views=sum(x["views"] for x in vids if ts(x) >= week),
        streamers=sorted(by.values(), key=lambda b: -b["views"]), kinds=kinds,
        top=sorted(vids, key=lambda x: -x["views"])[:12],
        formulas=learning.formula_report(), tests=tests[:30],
        checked=max((v.get("checked", 0) for v in data.values()), default=0))


@app.post("/api/clips/<folder>/<int:i>/story")
def full_story(folder, i):
    """📺 משורט → סרטון ארוך של כל הסיפור."""
    _, data = read_manifest(folder)
    if not 0 <= i < len(data) or data[i].get("kind") != "short":
        abort(404)
    if not cfg["highlights"].get("use_claude", True) or not os.environ.get("ANTHROPIC_API_KEY"):
        return jsonify(error="צריך מפתח של Claude בשביל זה"), 400
    fullstory.start(cfg, folder, i)
    return jsonify(ok=True, status=fullstory.jobs.get(f"{folder}/{i}"))


@app.get("/api/clips/<folder>/<int:i>/story")
def full_story_status(folder, i):
    return jsonify(status=fullstory.jobs.get(f"{folder}/{i}"))


@app.get("/api/clips/<folder>/<int:i>/thumb")
def clip_thumb(folder, i):
    _, data = read_manifest(folder)
    if not 0 <= i < len(data):
        abort(404)
    return jsonify(status=thumb_jobs.get(f"{folder}/{i}"), thumb_url=media_url(data[i].get("thumbnail")),
                   text=data[i].get("thumbnail_text", ""))


@app.post("/api/clips/<folder>/<int:i>")
def edit_clip(folder, i):
    body = request.json or {}
    with _manifest_lock:  # לא לדרוס טאמבנייל שנוצר ברקע באותו רגע
        m, data = read_manifest(folder)
        if not 0 <= i < len(data):
            abort(404)
        c = data[i]
        before = (c.get("title"), c.get("description"), c.get("tags"))
        for k in ("title", "description", "thumbnail_text"):
            if k in body:
                c[k] = body[k].strip()
        if "tags" in body:
            c["tags"] = [t.strip() for t in body["tags"].split(",") if t.strip()]
        save_manifest(m, data)
    if c.get("youtube_id") and before != (c.get("title"), c.get("description"), c.get("tags")):
        def sync():
            try:
                from . import pipeline
                pipeline.sync_to_youtube(m, i, cfg)
            except Exception as e:  # noqa: BLE001
                log.warning("✏️ העדכון ביוטיוב נכשל (%s) – השינוי נשמר רק בתוכנה", e)
        threading.Thread(target=sync, daemon=True).start()
    want_thumb = body.get("regenerate_thumbnail") or body.get("ai_thumbnail")
    if not want_thumb:
        return jsonify(ok=True, thumb_url=media_url(c.get("thumbnail")))
    cid = f"{folder}/{i}"
    if thumb_jobs.get(cid) in ("waiting", "working"):
        return jsonify(ok=True, started=True)  # כבר יוצר – לא מתחילים פעמיים
    src, a, b = Path(c.get("source") or ""), c["start_sec"], c["end_sec"]
    if not src.is_file():
        if not Path(c.get("file") or "").is_file():
            return jsonify(error="קובץ הקליף לא נמצא במחשב – אי אפשר ליצור לו טאמבנייל"), 400
        # ההקלטה המלאה כבר נמחקה (אחרי יום) – לוקחים תמונות מהקליף עצמו
        src = Path(c["file"])
        a, b = 0.0, media_mod.duration(src)
    ai = bool(body.get("ai_thumbnail"))
    thumb_jobs[cid] = "waiting" if thumbnail._THUMB_LOCK.locked() else "working"

    def run():
        try:
            with thumbnail._THUMB_LOCK:  # מחכים לתור (אם עכשיו מעבדים הקלטה)
                thumb_jobs[cid] = "working"
                out = Path(c.get("thumbnail") or Path(c["file"]).with_suffix(".jpg"))
                res = thumbnail._make_thumbnail(
                    src, a, b, c["thumbnail_text"], out, cfg, badge=c.get("streamer"),
                    title=c.get("title", ""), use_ai=ai, work=Path(cfg["paths"]["work"]) / folder,
                    slug=c.get("slug"), redo=(c["thumbnail_text"] or "-") if ai else "",
                    about=f"{c.get('activity', '')}. {c.get('description', '')}".strip(". "))
            with _manifest_lock:  # קוראים מחדש – אולי ערכו/העלו בינתיים
                cur = json.loads(m.read_text(encoding="utf-8"))
                cur[i].update(res, thumbnail=str(out))
                save_manifest(m, cur)
            log.info("🎨 טאמבנייל חדש מוכן: %s", c.get("title", ""))
            if cur[i].get("youtube_id"):  # הסרטון כבר ביוטיוב – מעדכנים שם את התמונה
                try:
                    youtube.set_thumbnail(cfg, cur[i]["youtube_id"], out)
                except Exception as e:  # noqa: BLE001
                    why = youtube.thumb_problem(e)
                    log.warning("עדכון הטאמבנייל ביוטיוב נכשל: %s (ננסה שוב אוטומטית)", why)
                    with _manifest_lock:
                        cur = json.loads(m.read_text(encoding="utf-8"))
                        cur[i]["thumb_pending"] = why
                        save_manifest(m, cur)
            thumb_jobs.pop(cid, None)
        except Exception as e:  # noqa: BLE001
            log.exception("יצירת טאמבנייל נכשלה")
            thumb_jobs[cid] = f"error: {e}"

    threading.Thread(target=run, daemon=True).start()
    return jsonify(ok=True, started=True)


# ---------- סטודיו טאמבניילים (עורך AI שמדברים איתו) ----------

def _studio_clip(folder: str, i: int) -> dict:
    _, data = read_manifest(folder)
    if not 0 <= i < len(data):
        abort(404)
    return data[i]


@app.get("/api/studio/<folder>/<int:i>")
def studio_get(folder, i):
    from . import thumbstudio
    c = _studio_clip(folder, i)
    sess = thumbstudio.session(cfg, folder, i)
    sd = thumbstudio.studio_dir(cfg, folder, i)
    return jsonify(status=thumbstudio.jobs.get(f"{folder}/{i}"), messages=sess["messages"],
                   current=sess.get("current"),
                   versions=[{"n": v["n"], "label": v.get("label", ""), "url": media_url(str(sd / v["file"]))}
                             for v in sess["versions"]],
                   original=media_url(c.get("thumbnail")), title=c.get("title", ""), streamer=c.get("streamer", ""),
                   kind=c.get("kind"), duration=c.get("video_sec") or round(c["end_sec"] - c["start_sec"]),
                   youtube_id=c.get("youtube_id"), has_key=thumbstudio.has_key())


@app.post("/api/studio/<folder>/<int:i>")
def studio_say(folder, i):
    from . import thumbstudio
    if not thumbstudio.has_key():
        return jsonify(error="צריך מפתח Claude (בהגדרות) כדי להשתמש בסטודיו"), 400
    c = _studio_clip(folder, i)
    msg = str((request.json or {}).get("message", "")).strip()[:600]
    if not thumbstudio.start(c, folder, i, msg, cfg):
        return jsonify(error="הסטודיו עדיין עובד על הבקשה הקודמת"), 409
    return jsonify(ok=True)


@app.post("/api/studio/<folder>/<int:i>/select")
def studio_select(folder, i):
    from . import thumbstudio
    thumbstudio.select(cfg, folder, i, int((request.json or {}).get("n", 0)))
    return jsonify(ok=True)


@app.post("/api/studio/<folder>/<int:i>/apply")
def studio_apply(folder, i):
    """הגרסה שנבחרה הופכת לטאמבנייל של הקליף (וגם ביוטיוב אם כבר עלה). הקודם נשמר כחלופי."""
    from . import thumbstudio
    n = int((request.json or {}).get("n", 0))
    src = thumbstudio.version_file(cfg, folder, i, n)
    if not src or not src.is_file():
        abort(404)
    sess = thumbstudio.session(cfg, folder, i)
    spec = next((v["spec"] for v in sess["versions"] if v["n"] == n), {})
    with _manifest_lock:
        m, data = read_manifest(folder)
        c = data[i]
        out = Path(c.get("thumbnail") or Path(c["file"]).with_suffix(".jpg"))
        if out.is_file():   # הקודם הופך לטאמבנייל החלופי (למבחן A/B)
            alt = out.with_name(out.stem.replace("_alt", "") + "_alt.jpg")
            shutil.copy2(out, alt)
            c["thumbnail_alt"] = str(alt)
        shutil.copy2(src, out)
        c["thumbnail"] = str(out)
        c["thumbnail_text"] = " ".join(x for x in (spec.get("text_top", ""), spec.get("text_main", "")) if x).strip() \
            or c.get("thumbnail_text", "")
        c["thumb_style"] = "studio"
        save_manifest(m, data)
        vid = c.get("youtube_id")
    if vid:
        def push():
            try:
                youtube.set_thumbnail(cfg, vid, out)
            except Exception as e:  # noqa: BLE001
                why = youtube.thumb_problem(e)
                log.warning("עדכון הטאמבנייל ביוטיוב נכשל: %s (ננסה שוב אוטומטית)", why)
                with _manifest_lock:
                    m2, d2 = read_manifest(folder)
                    d2[i]["thumb_pending"] = why
                    save_manifest(m2, d2)
        threading.Thread(target=push, daemon=True).start()
    log.info("🎨 סטודיו: טאמבנייל חדש נבחר ל\"%s\"", c.get("title", ""))
    return jsonify(ok=True, thumb_url=media_url(str(out)), youtube=bool(vid))


@app.delete("/api/clips/<folder>/<int:i>")
def delete_clip(folder, i):
    with _manifest_lock:
        m, data = read_manifest(folder)
        if not 0 <= i < len(data):
            abort(404)
        c = data[i]
        if f"{folder}/{i}" in pipeline_uploading():
            abort(409, "הקליף באמצע העלאה ליוטיוב – אפשר למחוק אחרי שזה נגמר")
        # 🗑️ סל מחזור: הקבצים עוברים ל-_trash ונמחקים באמת רק אחרי 7 ימים – שחזור מיידי אם מחקו בטעות
        trash = m.parent / "_trash"
        trash.mkdir(exist_ok=True)
        for k in ("file", "thumbnail"):
            p = Path(c.get(k) or "")
            if p.is_file():
                try:
                    p.replace(trash / p.name)
                    c[f"trash_{k}"] = str(trash / p.name)
                except OSError:
                    p.unlink(missing_ok=True)
        c["deleted"] = True
        c["deleted_at"] = time.time()
        save_manifest(m, data)
    return jsonify(ok=True)


restore_jobs: dict[str, str] = {}
_restore_lock = threading.Lock()


@app.post("/api/clips/<folder>/<int:i>/restore")
def restore_clip(folder, i):
    """♻️ שחזור קליף שנמחק בטעות – חותכים מחדש מההקלטה המלאה."""
    with _manifest_lock:
        m, data = read_manifest(folder)
        if not 0 <= i < len(data) or not data[i].get("deleted"):
            abort(404)
        c = data[i]
        if Path(c.get("trash_file") or "").is_file():      # עדיין בסל המחזור – מחזירים מיד
            for k in ("file", "thumbnail"):
                t = Path(c.pop(f"trash_{k}", "") or "")
                if t.is_file() and c.get(k):
                    t.replace(c[k])
            c.pop("deleted", None)
            c.pop("deleted_at", None)
            save_manifest(m, data)
            log.info("♻️ שוחזר מסל המחזור: %s", c.get("title", ""))
            return jsonify(ok=True, instant=True)
    if pipeline_find_source(data[i], folder) is None:
        return jsonify(error="ההקלטה המלאה כבר נמחקה מהמחשב – אי אפשר לשחזר"), 400
    cid = f"{folder}/{i}"
    if restore_jobs.get(cid) == "working":
        return jsonify(ok=True)
    restore_jobs[cid] = "working"

    def run():
        from . import pipeline
        try:
            with _restore_lock:
                pipeline.restore_clip(folder, i, cfg)
            restore_jobs.pop(cid, None)
        except Exception as e:  # noqa: BLE001
            log.warning("♻️ השחזור נכשל: %s", e)
            restore_jobs[cid] = f"error: {e}"
    threading.Thread(target=run, daemon=True).start()
    return jsonify(ok=True)


@app.post("/api/clips/<folder>/<int:i>/file")
def restore_from_file(folder, i):
    """📂 שחזור מקובץ שהמשתמש הוריד (למשל מהמחשב / מיוטיוב) – כשההקלטה המלאה כבר לא קיימת."""
    with _manifest_lock:
        m, data = read_manifest(folder)
        if not 0 <= i < len(data) or not data[i].get("deleted"):
            abort(404)
        c = dict(data[i])
    f = request.files.get("file")
    if not f or Path(f.filename or "").suffix.lower() not in (".mp4", ".mov", ".mkv", ".webm", ".ts"):
        return jsonify(error="צריך לבחור קובץ וידאו (mp4)"), 400
    dst = Path(c.get("file") or (m.parent / f"{i + 1:02d}_{c['kind']}_restored.mp4"))
    tmp = dst.with_name(dst.stem + "_upload" + Path(f.filename).suffix.lower())
    f.save(tmp)
    try:
        if tmp.suffix == ".mp4":
            tmp.replace(dst)
        else:
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(tmp), "-c:v", "libx264", "-preset", "fast",
                            "-crf", "20", "-c:a", "aac", "-movflags", "+faststart", str(dst)], check=True)
            tmp.unlink(missing_ok=True)
        dur = media_mod.duration(dst)
    except Exception as e:  # noqa: BLE001
        tmp.unlink(missing_ok=True)
        return jsonify(error=f"הקובץ לא נקרא כווידאו ({str(e)[:100]})"), 400
    jpg = Path(c.get("thumbnail") or dst.with_suffix(".jpg"))
    res = {}
    try:
        res = thumbnail.make_thumbnail(dst, 0.0, dur, c.get("thumbnail_text", ""), jpg, cfg, badge=c.get("streamer"),
                                       title=c.get("title", ""), work=Path(cfg["paths"]["work"]) / folder,
                                       slug=c.get("slug"))
    except Exception as e:  # noqa: BLE001
        log.warning("טאמבנייל: %s", e)
    with _manifest_lock:
        m, data = read_manifest(folder)
        data[i].update(res, file=str(dst), thumbnail=str(jpg), video_sec=round(dur))
        data[i].pop("deleted", None)
        if not Path(data[i].get("source") or "").is_file():
            data[i]["source"] = ""
        save_manifest(m, data)
    log.info("📂 שוחזר מקובץ: %s", c.get("title", ""))
    return jsonify(ok=True)


@app.get("/api/clips/<folder>/<int:i>/restore")
def restore_status(folder, i):
    return jsonify(status=restore_jobs.get(f"{folder}/{i}"))


def _src_info(c: dict, folder: str) -> str:
    """אבחון: למה אין הקלטה לשחזור (מוצג בקטן בכרטיס)."""
    rec = Path(cfg["paths"]["recordings"])
    d = rec / folder
    try:
        files = [f"{f.name}:{f.stat().st_size // 1_000_000}MB" for f in d.iterdir()] if d.is_dir() else []
        n = sum(1 for x in rec.iterdir() if x.is_dir()) if rec.is_dir() else -1
    except OSError as e:
        return f"err {e}"
    return (f"src={c.get('source') or '-'} | dir={'yes' if d.is_dir() else 'no'} {files[:6]} | "
            f"recs={n} | rec_root={rec.resolve()}")


def pipeline_find_source(c: dict, folder: str):
    from .pipeline import find_source
    return find_source(c, folder, cfg)


def pipeline_uploading() -> set:
    from . import pipeline
    with pipeline._upload_lock:
        return set(pipeline._uploading)


@app.post("/api/clips/<folder>/<int:i>/upload")
def upload_clip(folder, i):
    m, _ = read_manifest(folder)
    cid = f"{folder}/{i}"
    if uploads.get(cid) == "uploading":
        return jsonify(ok=True)
    if not Path(cfg["youtube"]["token_file"]).exists():
        return jsonify(error="קודם צריך לחבר את חשבון היוטיוב (בלשונית הגדרות)"), 400
    uploads[cid] = "uploading"

    def run():
        try:
            upload_one(m, i, cfg)
            uploads.pop(cid, None)
        except Exception as e:  # noqa: BLE001
            log.exception("העלאה נכשלה")
            uploads[cid] = f"error: {e}"

    threading.Thread(target=run, daemon=True).start()
    return jsonify(ok=True)


# ---------------- הגדרות ----------------

@app.post("/api/settings")
def settings():
    b = request.json
    if "stream_quality" in b:
        cfg["watch"]["stream_quality"] = b["stream_quality"]
    if "delete_after_days" in b:
        cfg["watch"]["delete_recording_after_days"] = max(1, int(b["delete_after_days"]))
    if b.get("chunk_minutes"):
        cfg["watch"]["chunk_minutes"] = max(20, min(360, int(b["chunk_minutes"])))
    for k in ("max_long_clips", "max_shorts"):
        if k in b:
            cfg["highlights"][k] = int(b[k])
    if "min_score" in b:
        cfg["highlights"]["min_score"] = max(4, min(9, int(b["min_score"])))
    if "use_claude" in b:
        cfg["highlights"]["use_claude"] = bool(b["use_claude"])
    if "transcription_model" in b:
        cfg["transcription"]["model"] = b["transcription_model"]
    if "auto_upload" in b:
        cfg["youtube"]["auto_upload"] = bool(b["auto_upload"])
    if "privacy" in b:
        cfg["youtube"]["privacy"] = b["privacy"]
    if "require_approval" in b:
        cfg["youtube"]["require_approval"] = bool(b["require_approval"])
    if "schedule" in b:
        cfg["youtube"]["schedule"] = bool(b["schedule"])
    if "image_key" in b and b["image_key"].strip():
        cfg["thumbnail"]["image_api_key"] = b["image_key"].strip()
    if b.get("image_key_clear"):
        cfg["thumbnail"].pop("image_api_key", None)
    if b.get("long_mode") in ("compilation", "both", "segments"):
        cfg.setdefault("editing", {})["long_mode"] = b["long_mode"]
    if "remove_music" in b:
        cfg.setdefault("editing", {})["remove_music"] = bool(b["remove_music"])
    if "thumb_ai" in b:
        cfg["thumbnail"]["use_ai"] = bool(b["thumb_ai"])
    if "long_intro" in b:
        on = bool(b["long_intro"])
        cfg.setdefault("editing", {})["long_intro"] = {"teaser": on, "logo": on, "like_sub": on, "outro": on}
    if "auto_update" in b:
        cfg["updates"]["auto"] = bool(b["auto_update"])
    if "update_repo" in b:
        m = re.search(r"([\w.-]+/[\w.-]+?)(?:\.git)?/?$",
                      b["update_repo"].strip().replace("https://github.com/", ""))
        cfg["updates"]["repo"] = m.group(1) if m else ""
        threading.Thread(target=refresh_update_info, daemon=True).start()
    if b.get("claude_key"):
        cfg["anthropic_api_key"] = b["claude_key"].strip()
        os.environ["ANTHROPIC_API_KEY"] = cfg["anthropic_api_key"]
        service.retry_claude()  # מפתח חדש – מנסים מיד
    save_config()
    log.info("⚙️ ההגדרות נשמרו")
    return jsonify(ok=True)


# ---------- תמונות לערוץ ----------
branding_state: dict = {"status": "idle"}


@app.post("/api/branding")
def make_branding():
    theme = (request.json or {}).get("theme", "blue")
    if branding_state.get("status") == "working":
        return jsonify(ok=False, error="כבר יוצר תמונות, רגע...")

    def run():
        branding_state.update(status="working", error=None)
        try:
            r = branding.generate(cfg, theme)
            branding_state.update(status="done", **r)
            log.info("🎨 התמונות לערוץ מוכנות (%s)", ", ".join(r["faces"]))
        except Exception as e:  # noqa: BLE001
            branding_state.update(status="error", error=str(e))
            log.error("יצירת תמונות לערוץ נכשלה: %s", e)
    threading.Thread(target=run, daemon=True).start()
    return jsonify(ok=True)


@app.get("/api/branding")
def get_branding():
    b = dict(branding_state)
    b["banner_url"] = media_url(b.get("banner"))
    b["profile_url"] = media_url(b.get("profile"))
    return jsonify(b)


@app.post("/api/branding/face/<slug>")
def upload_face(slug):
    f = request.files.get("file")
    if not f or not re.fullmatch(r"[\w-]+", slug):
        return jsonify(ok=False, error="קובץ לא תקין"), 400
    ext = (f.filename.rsplit(".", 1)[-1] or "jpg").lower()
    if ext not in ("png", "jpg", "jpeg", "webp"):
        return jsonify(ok=False, error="צריך תמונה (jpg/png)"), 400
    d = Path(cfg["paths"]["output"]) / "_branding" / "faces"
    d.mkdir(parents=True, exist_ok=True)
    for old in d.glob(f"{slug}.*"):
        old.unlink()
    f.save(d / f"{slug}.{ext}")
    return jsonify(ok=True)


@app.post("/api/branding/logo")
def upload_logo():
    """הלוגו של הערוץ – מופיע בפתיח של הסרטונים הארוכים ובחלונית 'תנו לייק'."""
    f = request.files.get("file")
    ext = ((f.filename if f else "").rsplit(".", 1)[-1] or "").lower()
    if not f or ext not in ("png", "jpg", "jpeg", "webp"):
        return jsonify(ok=False, error="צריך תמונה (jpg/png)"), 400
    d = Path(cfg["paths"]["output"]) / "_branding"
    d.mkdir(parents=True, exist_ok=True)
    for old in d.glob("channel_logo.*"):
        old.unlink()
    f.save(d / f"channel_logo.{ext}")
    log.info("🖼️ לוגו הערוץ נשמר – יופיע בפתיח של הסרטונים הארוכים")
    return jsonify(ok=True)


# ---------- עדכונים ----------

def refresh_update_info() -> dict:
    update_info.clear()
    update_info.update(updater.check(cfg))
    if update_info.get("available"):
        log.info("🆕 יש גרסה חדשה: %s (אצלך %s)", update_info["latest"], update_info["current"])
    return update_info


def do_update_and_restart() -> None:
    update_info["installing"] = True
    try:
        updater.apply(cfg)
    except Exception as e:  # noqa: BLE001
        update_info["installing"] = False
        update_info["error"] = str(e)
        log.error("העדכון נכשל: %s", e)
        return
    service.running = False
    service.stop_recordings()
    time.sleep(1)
    os._exit(updater.RESTART_CODE)  # ClipBot.bat מפעיל מחדש אוטומטית


def auto_update_loop() -> None:
    time.sleep(20)
    while True:
        try:
            refresh_update_info()
            if update_info.get("available") and cfg["updates"].get("auto", True):
                # מחכים שלא יהיה עיבוד באמצע (הקלטה נעצרת לכמה שניות וממשיכה אחרי ההפעלה מחדש)
                waited = 0
                while service.busy_processing() or (waited < 6 * 3600 and any(
                        st.get("state") == "recording" for st in service.status.values())):
                    time.sleep(60)
                    waited += 60
                    refresh_update_info()
                log.info("🔄 מתקין עדכון אוטומטי...")
                do_update_and_restart()
        except Exception:  # noqa: BLE001
            log.exception("בדיקת עדכונים נכשלה")
        time.sleep(8 * 3600)  # לא יותר מדי פעמים – כל עדכון עוצר את ההקלטות לכמה שניות


@app.post("/api/update/check")
def update_check():
    return jsonify(refresh_update_info())


@app.post("/api/update/apply")
def update_apply():
    if not refresh_update_info().get("available"):
        return jsonify(ok=False, error="אין עדכון חדש")
    threading.Thread(target=do_update_and_restart, daemon=True).start()
    return jsonify(ok=True)


@app.post("/api/youtube/secret")
def youtube_secret():
    f = request.files.get("file")
    if not f:
        return jsonify(error="לא נבחר קובץ"), 400
    raw = f.read()
    try:
        j = json.loads(raw)
        assert "installed" in j or "web" in j
    except Exception:  # noqa: BLE001
        return jsonify(error="זה לא קובץ client_secret תקין של גוגל"), 400
    Path(cfg["youtube"]["client_secrets_file"]).write_bytes(raw)
    log.info("🔑 קובץ החיבור של גוגל נשמר")
    return jsonify(ok=True)


@app.post("/api/youtube/connect")
def youtube_connect():
    if not Path(cfg["youtube"]["client_secrets_file"]).exists():
        return jsonify(error="קודם צריך להעלות את קובץ client_secret.json"), 400

    def run():
        try:
            yt = youtube.get_service(cfg)
            ch = yt.channels().list(part="snippet", mine=True).execute()
            name = ch["items"][0]["snippet"]["title"] if ch.get("items") else "?"
            log.info("✅ מחובר לערוץ היוטיוב: %s", name)
        except Exception:  # noqa: BLE001
            log.exception("החיבור ליוטיוב נכשל")

    threading.Thread(target=run, daemon=True).start()
    return jsonify(ok=True)


@app.post("/api/youtube/disconnect")
def youtube_disconnect():
    Path(cfg["youtube"]["token_file"]).unlink(missing_ok=True)
    return jsonify(ok=True)


def on_telegram_decision(folder: str, i: int, ok: bool) -> None:
    """👍 / 👎 מהטלפון."""
    m = Path(cfg["paths"]["output"]) / folder / "clips.json"
    if not m.exists():
        return
    c = set_decision(m, i, ok)
    log.info("📲 %s בטלגרם: %s", "אושר" if ok else "נדחה", c.get("title", ""))
    if ok and not c.get("youtube_id") and Path(cfg["youtube"]["token_file"]).exists():
        cid = f"{folder}/{i}"
        uploads[cid] = "uploading"

        def run():
            try:
                upload_one(m, i, cfg)
                uploads.pop(cid, None)
            except Exception as e:  # noqa: BLE001
                uploads[cid] = f"error: {e}"
                telegram.notify(f"⚠️ ההעלאה של \"{c.get('title', '')}\" נכשלה: {e}")
        threading.Thread(target=run, daemon=True).start()


@app.post("/api/telegram")
def telegram_setup():
    b = request.json or {}
    t = cfg.setdefault("telegram", {})
    if b.get("disconnect"):
        cfg["telegram"] = {}
        save_config()
        return jsonify(ok=True)
    if b.get("token"):
        t["token"] = b["token"].strip()
        t.pop("chat_id", None)
    if not t.get("token"):
        return jsonify(error="קודם צריך להדביק את הטוקן של הבוט"), 400
    try:
        chat = telegram.find_chat()
    except Exception as e:  # noqa: BLE001
        save_config()
        return jsonify(error=f"הטוקן לא עובד ({e}). תבדוק שהעתקת אותו נכון מ-BotFather"), 400
    if not chat:
        save_config()
        return jsonify(error="הטוקן נשמר ✓ עכשיו פתח את הבוט שלך בטלגרם, שלח לו הודעה כלשהי (למשל 'היי'), ולחץ שוב 'חבר'"), 400
    t["chat_id"], t["enabled"] = chat, True
    save_config()
    telegram.notify("✅ ClipBot מחובר! מעכשיו תקבל כאן התראות על קליפים חדשים.")
    return jsonify(ok=True)


_thumb_warned = [0.0]


def resync_old_thumbnails() -> None:
    """פעם אחת: מסמן את כל הסרטונים הארוכים שכבר עלו (30 יום) לשליחה מחדש של הטאמבנייל.
    לפני התיקון, טאמבנייל שיוטיוב דחה (ערוץ לא מאומת / קובץ גדול) פשוט נשכח."""
    flag = ROOT / "data" / "thumbs_resync_v1"
    if flag.exists():
        return
    n = 0
    for m in manifests():
        if m.stat().st_mtime < time.time() - 30 * 86400:
            continue
        with _manifest_lock:
            data = json.loads(m.read_text(encoding="utf-8"))
            for c in data:
                if c.get("youtube_id") and c.get("kind") == "long" and Path(c.get("thumbnail") or "").is_file():
                    c["thumb_pending"] = "שליחה מחדש"
                    n += 1
            save_manifest(m, data)
    flag.parent.mkdir(exist_ok=True)
    flag.write_text("1")
    if n:
        log.info("🖼️ שולח מחדש ליוטיוב את הטאמבניילים של %d סרטונים שכבר עלו", n)


def retry_thumbnails() -> None:
    if not Path(cfg["youtube"]["token_file"]).exists():
        return
    resync_old_thumbnails()
    svc = None
    fails = 0
    for m in manifests():
        if fails >= 3:   # יוטיוב דוחה הכול כרגע – ננסה שוב בעוד שעה
            break
        if m.stat().st_mtime < time.time() - 30 * 86400:
            continue
        data = json.loads(m.read_text(encoding="utf-8"))
        changed = False
        for c in data:
            if not (c.get("thumb_pending") and c.get("youtube_id") and Path(c.get("thumbnail") or "").is_file()):
                continue
            try:
                svc = svc or youtube.get_service(cfg)
                th = Path(c["thumbnail"])
                if th.stat().st_size > 1_900_000:   # טאמבנייל ישן מלפני שמירת הגודל
                    from PIL import Image as _I
                    thumbnail.save_jpeg(_I.open(th).convert("RGB"), th)
                youtube.push_thumbnail(svc, c["youtube_id"], th)
                c.pop("thumb_pending")
                changed = True
                fails = 0
                log.info("🖼️ הטאמבנייל עלה עכשיו ליוטיוב: %s", c.get("title", ""))
            except Exception as e:  # noqa: BLE001
                c["thumb_pending"] = youtube.thumb_problem(e)
                changed = True
                if time.time() - _thumb_warned[0] > 12 * 3600:  # לא להציף – פעם בחצי יום
                    _thumb_warned[0] = time.time()
                    log.warning("🖼️ %s", c["thumb_pending"])
                    telegram.notify("🖼️ " + c["thumb_pending"])
                fails += 1
                if fails >= 3:
                    break
        if changed:
            with _manifest_lock:
                cur = json.loads(m.read_text(encoding="utf-8"))
                for old, new in zip(cur, data):
                    if new.get("youtube_id") == old.get("youtube_id"):
                        if "thumb_pending" in new:
                            old["thumb_pending"] = new["thumb_pending"]
                        else:
                            old.pop("thumb_pending", None)
                save_manifest(m, cur)


def auto_upload_loop() -> None:
    """כל שעה: אם ההעלאה האוטומטית פועלת ויש מכסה – מעלה קליפים שנשארו (למשל כי נגמרה המכסה אתמול)."""
    time.sleep(120)
    while True:
        try:
            if cfg["youtube"].get("auto_upload") and Path(cfg["youtube"]["token_file"]).exists():
                week = time.time() - 7 * 86400
                for m in manifests():  # הכי חדשים קודם
                    if m.stat().st_mtime < week:
                        continue
                    if m.parent.name in service.processing or not pending_uploads(m, cfg):
                        continue
                    quota = youtube.DailyQuota(Path(cfg["paths"]["work"]) / "upload_quota.json",
                                               cfg["youtube"].get("max_uploads_per_day", 6))
                    if quota.remaining() <= 0:
                        break
                    upload_clips(m, cfg)
        except Exception as e:  # noqa: BLE001
            log.warning("העלאה אוטומטית: %s", e)
        try:  # טאמבניילים שלא עלו ליוטיוב (למשל לפני שאימתו את הערוץ) – מנסים שוב
            retry_thumbnails()
        except Exception as e:  # noqa: BLE001
            log.debug("retry thumbnails: %s", e)
        try:  # מוצאי שבת – סרטון "הרגעים הכי טובים של השבוע"
            if cfg.get("editing", {}).get("weekly_best_of", True) and weekly.due() and not service.processing:
                weekly.build(cfg)
        except Exception as e:  # noqa: BLE001
            log.warning("סרטון השבוע: %s", e)
        try:  # כל 6 שעות – לומדים מהצפיות בערוץ
            if Path(cfg["youtube"]["token_file"]).exists() and \
                    time.time() - max((v.get("checked", 0) for v in learning.load().values()), default=0) > 3 * 3600:
                learning.refresh(cfg)
        except Exception as e:  # noqa: BLE001
            log.debug("עדכון נתוני צפיות נכשל: %s", e)
        try:  # מבחני A/B לכותרות/טאמבניילים + תגובה מהערוץ מתחת לסרטונים חדשים
            from . import packaging
            packaging.run_tests(cfg)
        except Exception as e:  # noqa: BLE001
            log.debug("מבחני A/B: %s", e)
        time.sleep(3600)


def _port_busy(port: int) -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def main() -> None:
    port = int(os.environ.get("CLIPBOT_PORT", "8765"))
    url = f"http://127.0.0.1:{port}"
    for _ in range(10):  # אחרי עדכון – נותנים לגרסה הקודמת כמה שניות להיסגר
        if not _port_busy(port):
            break
        time.sleep(1)
    else:
        # ClipBot כבר פתוח בחלון אחר – לא מפעילים עוד עותק (זה היה מקליט ומעבד הכול פעמיים)
        log.warning("ClipBot כבר פתוח בחלון אחר. פותח את הדף ויוצא – אפשר לסגור את החלון הזה.")
        if os.environ.get("CLIPBOT_NO_BROWSER") != "1":
            webbrowser.open(url)
        return
    log.info("🚀 ClipBot פועל: %s", url)
    try:
        from .service import kill_orphan_recordings
        kill_orphan_recordings(cfg)
    except Exception as e:  # noqa: BLE001
        log.debug("orphans: %s", e)
    service.resume_unfinished()
    if cfg["watch"].get("enabled", True):
        service.start()  # המעקב נדלק לבד (אפשר לכבות מהמתג – וזה ייזכר)
    else:
        threading.Thread(target=service.check_all, daemon=True).start()
    threading.Thread(target=auto_update_loop, daemon=True).start()
    threading.Thread(target=auto_upload_loop, daemon=True).start()
    telegram.start(cfg, on_telegram_decision)
    if os.environ.get("CLIPBOT_NO_BROWSER") != "1":
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    app.run(host="127.0.0.1", port=port, threaded=True)


if __name__ == "__main__":
    main()
