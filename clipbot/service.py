"""השירות שרץ ברקע בתוך האפליקציה: עוקב אחרי סטרימרים, מקליט ומעבד, ושומר סטטוס לתצוגה."""
from __future__ import annotations

import collections
import json
import logging
import shutil
import threading
import time
from pathlib import Path

from . import compilation, highlights, kick, pipeline, progress, recorder, telegram


def kill_tree(pid: int, grace: float = 6.0) -> None:
    """עוצר תהליך וגם את כל התהליכים שהוא פתח (ב-Windows terminate לבד משאיר "יתומים" שממשיכים להקליט)."""
    try:
        import psutil
        root = psutil.Process(pid)
        procs = root.children(recursive=True) + [root]
        for p in procs:
            try:
                p.terminate()
            except psutil.Error:
                pass
        _, alive = psutil.wait_procs(procs, timeout=grace)
        for p in alive:
            try:
                p.kill()
            except psutil.Error:
                pass
    except Exception as e:  # noqa: BLE001
        log.debug("kill_tree %s: %s", pid, e)


def _out_folder(cmd: list[str]) -> Path | None:
    try:
        return Path(cmd[cmd.index("-o") + 1]).parent
    except (ValueError, IndexError):
        return None


def _is_rec(argv: list, rec: str) -> bool:
    """האם זו פקודת הקלטה של streamlink (streamlink.exe / python -m streamlink) לתיקיית ההקלטות שלנו."""
    head = [str(a).lower() for a in argv[:3]]
    is_sl = any(Path(a).stem == "streamlink" or a == "streamlink" for a in head)
    return is_sl and "-o" in argv and any(rec in str(a).lower() for a in argv)


def kill_orphan_recordings(cfg: dict, slug: str | None = None, keep: set | None = None) -> int:
    """הקלטות streamlink שנשארו רצות מהפעלה קודמת של ClipBot – עוצרים אותן (אחרת אותו לייב מוקלט פעמיים),
    ומסמנים שההקלטה נגמרה כדי שתעובד לקליפים."""
    try:
        import psutil
    except ImportError:
        return 0
    rec = str(Path(cfg["paths"]["recordings"]).resolve()).lower()
    n = 0
    for p in psutil.process_iter(["pid", "cmdline"]):
        try:
            cmd = p.info["cmdline"] or []
            line = " ".join(cmd).lower()
            if not _is_rec(cmd, rec) or p.pid in (keep or set()):
                continue
            if slug and f"kick.com/{slug.lower()}" not in line:
                continue
            if any(_is_rec(a.cmdline(), rec) for a in p.parents()):
                continue   # תהליך פנימי של הקלטה – נעצר יחד עם ההורה
            folder = _out_folder(cmd)
            kill_tree(p.pid)
            n += 1
            log.warning("🧹 עצרתי הקלטה כפולה שנשארה רצה מהפעלה קודמת: %s", folder.name if folder else p.pid)
            if folder and (folder / "meta.json").exists():
                try:
                    m = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
                    m.setdefault("ended_at", time.time())
                    (folder / "meta.json").write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
                except (OSError, ValueError):
                    pass
        except Exception:  # noqa: BLE001
            continue
    return n

log = logging.getLogger("clipbot.service")


class LogBuffer(logging.Handler):
    def __init__(self, size: int = 300):
        super().__init__()
        self.lines: collections.deque[str] = collections.deque(maxlen=size)
        self.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


class ClipService:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.running = False
        self.status: dict[str, dict] = {}   # slug -> {live, state, title, since}
        self.processing: set[str] = set()   # תיקיות שמעובדות עכשיו
        self.queued: set[str] = set()       # תיקיות שמחכות לעיבוד
        self.claude_problem: str | None = None  # למשל "נגמר הקרדיט בחשבון Claude"
        self._retry_wake = threading.Event()    # "נסה שוב עכשיו" (למשל אחרי שהוסיפו קרדיט)
        self.procs: dict = {}               # slug -> תהליך ההקלטה
        self.paused: dict[str, float] = self._load_paused()  # slug -> עד מתי מושהה (inf = עד שממשיכים ידנית)
        self.done_live: set[str] = self._load_done()   # ⏱️ הגיע לזמן ההקלטה שבחרו – לא מקליטים עד שהלייב נגמר
        self._pending: list[Path] = []       # תור עיבוד הוגן (ראה _next)
        self._urgent: list[Path] = []        # מה שהמשתמש ביקש ידנית – קודם
        self._last_done: dict[str, float] = {}
        self._cv = threading.Condition()
        self._stopping = False              # עצירה מכוונת (למשל לפני עדכון) – לא להמשיך להקליט
        self._lock = threading.Lock()
        # כמה הקלטות מעבדים במקביל (כרטיס מסך עם 12GB מחזיק 2 בנוחות)
        n = max(1, int(cfg.get("processing", {}).get("workers", 2)))
        for _ in range(n):
            threading.Thread(target=self._worker, daemon=True).start()
        log.info("⚙️ מעבד עד %d הקלטות במקביל", n)

    # ---------- מעקב ----------
    def start(self) -> None:
        if self.running:
            return
        self.running = True
        threading.Thread(target=self._loop, daemon=True).start()
        log.info("▶️ המעקב הופעל")

    def stop(self) -> None:
        self.running = False
        log.info("⏸ המעקב הופסק (הקלטות שכבר רצות ימשיכו – אפשר להשהות אותן מהכרטיס)")

    def _set(self, slug: str, **kw) -> None:
        with self._lock:
            self.status.setdefault(slug, {"live": False, "state": "idle"}).update(kw)

    def is_paused(self, slug: str) -> bool:
        until = self.paused.get(slug)
        if until is None:
            return False
        if time.time() >= until:
            self.paused.pop(slug, None)
            self._save_paused()
            log.info("▶️ ההשהיה של %s הסתיימה", slug)
            return False
        return True

    def check_all(self) -> None:
        for s in list(self.cfg["streamers"]):
            slug = s["slug"]
            if self.status.get(slug, {}).get("state") == "recording":
                continue
            live, info = kick.is_live(slug)
            title = ((info or {}).get("livestream") or {}).get("session_title", "") if info else ""
            self._set(slug, live=live, title=title, checked=time.time())
            if slug in self.done_live:
                if live:
                    continue           # כבר הקלטנו מהלייב הזה כמה שביקשו
                self.done_live.discard(slug)    # הלייב נגמר – בלייב הבא מקליטים שוב
                self._save_done()
            if live and self.running and not self.is_paused(slug):
                # אם נשארה הקלטה "יתומה" של אותו סטרימר מהפעלה קודמת – עוצרים אותה לפני שמתחילים חדשה
                kill_orphan_recordings(self.cfg, slug, keep={p.pid for p in self.procs.values() if p})
                self._set(slug, state="recording", since=time.time())
                threading.Thread(target=self._handle, args=(slug, info), daemon=True).start()

    def _loop(self) -> None:
        while self.running:
            try:
                self.check_all()
                self.cleanup_old()
            except Exception:  # noqa: BLE001
                log.exception("שגיאה בבדיקת הסטרימרים")
            for _ in range(int(self.cfg["watch"].get("poll_seconds", 60))):
                if not self.running:
                    break
                time.sleep(1)

    def _handle(self, slug: str, info: dict | None) -> None:
        started = time.time()
        self._live_since[slug] = started
        threading.Thread(target=self._limit_watch, args=(slug, started), daemon=True).start()
        try:
            recorder.record_stream(slug, info, self.cfg, self.procs, on_chunk=self._on_chunk,
                                   should_stop=lambda: self._stopping or self.is_paused(slug)
                                   or slug in self.done_live)
        except Exception:  # noqa: BLE001
            log.exception("שגיאה בהקלטה של %s", slug)
        finally:
            self._set(slug, state="idle", live=False)
        if not self._stopping and time.time() - started > 20 * 60:   # הלייב נגמר → סרטון "הרגעים הכי מטורפים"
            self._compile(slug, "end")

    def _on_chunk(self, folder: Path) -> None:
        self.enqueue(folder)
        slug = self._slug_of(folder)
        # סאבתון/לייב ארוך מאוד: סרטון רגעים כל 6 שעות, בלי לחכות שהלייב ייגמר
        ref = max(compilation.last_built(slug), self._comp_started.get(slug, 0), self._live_since.get(slug, 0))
        if time.time() - ref > 6 * 3600:
            self._compile(slug, "periodic")

    _comp_started: dict = {}
    _live_since: dict = {}

    def _compile(self, slug: str, reason: str) -> None:
        if not compilation.enabled(self.cfg) or self._comp_started.get(slug, 0) > time.time() - 3600:
            return
        self._comp_started[slug] = time.time()
        name = next((s.get("display_name", slug) for s in self.cfg["streamers"] if s["slug"] == slug), slug)
        threading.Thread(target=compilation.build_when_ready,
                         args=(self.cfg, slug, name, self._slug_busy, reason), daemon=True).start()

    def _slug_busy(self, slug: str) -> bool:
        with self._cv:
            names = set(self.queued) | set(self.processing) | {f.name for f in self._pending + self._urgent}
        return any(self._slug_of(Path(n)) == slug for n in names)

    # ---------- ⏱️ כמה זמן להקליט מכל לייב ----------
    def record_limit(self, slug: str) -> int:
        """דקות (0 = בלי הגבלה)."""
        s = next((x for x in self.cfg["streamers"] if x["slug"] == slug), {})
        return int(s.get("max_record_min") or 0)

    def _limit_watch(self, slug: str, started: float) -> None:
        while self.status.get(slug, {}).get("state") == "recording" and self._live_since.get(slug) == started:
            lim = self.record_limit(slug)
            if lim and time.time() - started >= lim * 60:
                self.done_live.add(slug)
                self._save_done()
                proc = self.procs.get(slug)
                if proc and proc.poll() is None:
                    kill_tree(proc.pid)
                log.info("⏱️ %s: הוקלטו %d דקות כמו שביקשת – עוצר ומתחיל לערוך קליפים", slug, lim)
                return
            time.sleep(10)

    _DONE_FILE = Path(__file__).resolve().parent.parent / "data" / "rec_done.json"

    def _load_done(self) -> set[str]:
        try:
            return set(json.loads(self._DONE_FILE.read_text()))
        except (OSError, ValueError):
            return set()

    def _save_done(self) -> None:
        try:
            self._DONE_FILE.parent.mkdir(exist_ok=True)
            self._DONE_FILE.write_text(json.dumps(sorted(self.done_live)))
        except OSError:
            pass

    # ---------- השהיה (נשמרת בקובץ – כדי שלא תישכח אחרי עדכון/הפעלה מחדש) ----------
    _PAUSED_FILE = Path(__file__).resolve().parent.parent / "data" / "paused.json"

    def _load_paused(self) -> dict[str, float]:
        try:
            raw = json.loads(self._PAUSED_FILE.read_text())
            return {k: (float("inf") if v is None else float(v)) for k, v in raw.items()}
        except (OSError, ValueError):
            return {}

    def _save_paused(self) -> None:
        try:
            self._PAUSED_FILE.parent.mkdir(exist_ok=True)
            self._PAUSED_FILE.write_text(json.dumps(
                {k: (None if v == float("inf") else v) for k, v in self.paused.items()}))
        except OSError:
            pass

    def pause(self, slug: str, hours: float) -> None:
        """עוצר את ההקלטה של הסטרימר ולא מקליט אותו עד שהזמן עובר (0 = עד שממשיכים ידנית)."""
        self.paused[slug] = time.time() + hours * 3600 if hours > 0 else float("inf")
        self._save_paused()
        proc = self.procs.get(slug)
        if proc and proc.poll() is None:
            kill_tree(proc.pid)
        log.info("⏸ %s מושהה %s. מה שכבר הוקלט יעובד לקליפים.", slug,
                 f"ל-{hours:g} שעות" if hours > 0 else "עד שתלחץ 'המשך'")

    def resume(self, slug: str) -> None:
        self.paused.pop(slug, None)
        self._save_paused()
        if slug in self.done_live:          # "הקלט שוב" אחרי שנגמר הזמן
            self.done_live.discard(slug)
            self._save_done()
        log.info("▶️ %s חזר למעקב", slug)
        threading.Thread(target=self.check_all, daemon=True).start()

    # ---------- עיבוד (תור אחד, כדי לא להעמיס על כרטיס המסך) ----------
    def enqueue(self, folder: Path, urgent: bool = False) -> None:
        if folder.name in self.queued or folder.name in self.processing:
            return
        try:  # קטעים של כמה שניות (מהפעלה מחדש/השהיה) – מסמנים מיד, בלי לחכות בתור
            if not urgent and self._too_short(Path(folder)):
                return
        except OSError:
            return
        with self._cv:
            self.queued.add(folder.name)
            (self._urgent if urgent else self._pending).append(Path(folder))
            self._cv.notify()

    def process_folder(self, folder: Path) -> None:
        self.enqueue(folder, urgent=True)

    @staticmethod
    def _slug_of(folder: Path) -> str:
        return folder.name.rsplit("_", 2)[0]

    def _next(self) -> Path:
        """בוחר מה לעבד: תור הוגן בין הסטרימרים (כל פעם מישהו אחר),
        ומכל סטרימר – הקטע הכי חדש (קליפים טריים שווים יותר)."""
        with self._cv:
            while not (self._urgent or self._pending):
                self._cv.wait()
            if self._urgent:
                folder = self._urgent.pop(0)
                self._last_done[self._slug_of(folder)] = time.time()
                return folder
            slugs = {self._slug_of(f) for f in self._pending}
            slug = min(slugs, key=lambda s: self._last_done.get(s, 0))
            folder = max((f for f in self._pending if self._slug_of(f) == slug), key=lambda f: f.name)
            self._pending.remove(folder)
            self._last_done[slug] = time.time()  # כך העובד השני יבחר סטרימר אחר
            return folder

    def _worker(self) -> None:
        while True:
            folder = self._next()
            self.queued.discard(folder.name)
            self.processing.add(folder.name)
            try:
                if self._too_short(folder):
                    continue
                pipeline.process_recording(folder, self.cfg, upload=True)
                self.claude_problem = None
            except highlights.ClaudeUnavailable as e:
                # התמלול נשמר. מחזירים לתור ומחכים – בלי Claude הקליפים יוצאים גרועים
                if self.claude_problem != str(e):
                    telegram.notify(f"⛔ {e} – בחירת הקליפים מחכה עד שזה יסודר.")
                    log.warning("⛔ %s – עוצר את בחירת הקליפים עד שזה יסודר. ההקלטות מחכות בתור "
                                "ולא הולכות לאיבוד (התמלול ממשיך). בודק שוב כל 10 דקות.", e)
                self.claude_problem = str(e)
                with self._cv:
                    if folder not in self._pending:
                        self._pending.append(folder)
                    self.queued.add(folder.name)
                    self._cv.notify()
                self._retry_wake.wait(600)
                self._retry_wake.clear()
            except highlights.RetryLater as e:
                n = self._retries.get(folder.name, 0) + 1
                self._retries[folder.name] = n
                if n <= 3:
                    log.warning("⏳ %s – מנסה שוב את %s בעוד 20 דקות (ניסיון %d מתוך 3)", e, folder.name, n)
                    threading.Timer(1200, self.enqueue, args=(folder,)).start()
                else:
                    log.warning("⛔ %s – ויתרתי על %s אחרי 3 ניסיונות (אפשר לעבד מחדש ידנית)", e, folder.name)
                    telegram.notify(f"⛔ לא הצלחתי לבחור קליפים מ-{folder.name}: {e}")
                    self._mark_failed(folder, str(e))
            except Exception as e:  # noqa: BLE001
                log.exception("עיבוד %s נכשל", folder.name)
                try:  # מסמנים כדי לא לנסות שוב אוטומטית בכל הפעלה
                    w = Path(self.cfg["paths"]["work"]) / folder.name
                    w.mkdir(parents=True, exist_ok=True)
                    (w / "failed.json").write_text(json.dumps({"error": str(e)}), encoding="utf-8")
                except OSError:
                    pass
            finally:
                progress.finish(folder.name)
                self.processing.discard(folder.name)

    _retries: dict = {}

    def _mark_failed(self, folder: Path, err: str) -> None:
        try:
            w = Path(self.cfg["paths"]["work"]) / folder.name
            w.mkdir(parents=True, exist_ok=True)
            (w / "failed.json").write_text(json.dumps({"error": err}), encoding="utf-8")
        except OSError:
            pass

    def _too_short(self, folder: Path) -> bool:
        """קטעים של כמה שניות/דקות (למשל כשההקלטה התחילה מחדש) – לא שווה לעבד."""
        size = sum(f.stat().st_size for f in folder.iterdir() if f.suffix in (".ts", ".mp4", ".mkv"))
        if size >= 60_000_000:  # ~4 דקות ב-720p
            return False
        w = Path(self.cfg["paths"]["work"]) / folder.name
        w.mkdir(parents=True, exist_ok=True)
        (w / "skipped.json").write_text(json.dumps({"reason": "short"}), encoding="utf-8")
        log.info("⏭️ %s קצר מדי – מדלג", folder.name)
        return True

    def retry_claude(self) -> None:
        self._retry_wake.set()

    def busy_processing(self) -> bool:
        return bool(self.processing or self.queued)

    def stop_recordings(self, wait: float = 20) -> None:
        """עוצר את כל ההקלטות (למשל לפני עדכון). מה שהוקלט נשמר ויעובד אחרי ההפעלה מחדש."""
        self._stopping = True
        for proc in list(self.procs.values()):
            if proc and proc.poll() is None:
                threading.Thread(target=kill_tree, args=(proc.pid,), daemon=True).start()
        end = time.time() + wait
        while time.time() < end and any(st.get("state") == "recording" for st in self.status.values()):
            time.sleep(0.5)

    def resume_unfinished(self) -> None:
        """אחרי הפעלה מחדש: מכניס לתור הקלטות גמורות שעוד לא עובדו (לא אלה שנכשלו/דולגו)."""
        rec = Path(self.cfg["paths"]["recordings"])
        out, work = Path(self.cfg["paths"]["output"]), Path(self.cfg["paths"]["work"])
        for d in sorted(p for p in rec.iterdir() if p.is_dir()):
            if ((out / d.name / "clips.json").exists() or (work / d.name / "skipped.json").exists()
                    or (work / d.name / "failed.json").exists()):
                continue
            meta = d / "meta.json"
            m = json.loads(meta.read_text(encoding="utf-8")) if meta.exists() else {}
            if "ended_at" not in m:
                newest = max((f.stat().st_mtime for f in d.iterdir()), default=0)
                if time.time() - newest < 180:
                    continue
            if any(f.suffix in (".ts", ".mp4", ".mkv") for f in d.iterdir()):
                log.info("🔁 ממשיך לעבד הקלטה שלא עובדה: %s", d.name)
                self.enqueue(d)

    def _has_strong_short(self, name: str) -> bool:
        """שורט עם ציון 8+ שעוד לא נעשה ממנו "סיפור מלא" – כדאי לשמור את ההקלטה עוד קצת."""
        try:
            clips = json.loads((Path(self.cfg["paths"]["output"]) / name / "clips.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return any(c.get("kind") == "short" and int(c.get("score") or 0) >= 8 and c.get("story_index") is None
                   for c in clips)

    def cleanup_old(self) -> None:
        week = time.time() - 7 * 86400           # סל המחזור של הקליפים – נמחק באמת אחרי שבוע
        for t in Path(self.cfg["paths"]["output"]).glob("*/_trash/*"):
            try:
                if t.stat().st_mtime < week:
                    t.unlink()
            except OSError:
                pass
        hours = float(self.cfg["watch"].get("delete_recording_after_days", 1)) * 24
        cutoff = time.time() - hours * 3600
        try:   # יש מקום בדיסק? אז שומרים יותר זמן הקלטות עם שורט חזק – בשביל "📺 הסיפור המלא"
            roomy = shutil.disk_usage(self.cfg["paths"]["recordings"]).free > 40e9
        except OSError:
            roomy = False
        from . import fullstory
        busy = {k.split("/")[0] for k, v in fullstory.jobs.items() if v in ("working", "waiting")}
        for d in Path(self.cfg["paths"]["recordings"]).iterdir():
            if (d.is_dir() and d.stat().st_mtime < cutoff
                    and d.name not in self.processing and d.name not in self.queued and d.name not in busy):
                if roomy and d.stat().st_mtime > time.time() - 72 * 3600 and self._has_strong_short(d.name):
                    continue
                log.info("🗑 מוחק הקלטה מלאה ישנה (הקליפים נשארים): %s", d.name)
                shutil.rmtree(d, ignore_errors=True)
