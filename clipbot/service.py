"""השירות שרץ ברקע בתוך האפליקציה: עוקב אחרי סטרימרים, מקליט ומעבד, ושומר סטטוס לתצוגה."""
from __future__ import annotations

import collections
import json
import logging
import queue
import shutil
import threading
import time
from pathlib import Path

from . import kick, pipeline, recorder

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
        self.procs: dict = {}               # slug -> תהליך ההקלטה
        self.paused: dict[str, float] = {}  # slug -> עד מתי מושהה (inf = עד שממשיכים ידנית)
        self._q: queue.Queue[Path] = queue.Queue()
        self._lock = threading.Lock()
        threading.Thread(target=self._worker, daemon=True).start()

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
            if live and self.running and not self.is_paused(slug):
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
        try:
            recorder.record_stream(slug, info, self.cfg, self.procs, on_chunk=self.enqueue,
                                   should_stop=lambda: self.is_paused(slug))
        except Exception:  # noqa: BLE001
            log.exception("שגיאה בהקלטה של %s", slug)
        finally:
            self._set(slug, state="idle", live=False)

    # ---------- השהיה ----------
    def pause(self, slug: str, hours: float) -> None:
        """עוצר את ההקלטה של הסטרימר ולא מקליט אותו עד שהזמן עובר (0 = עד שממשיכים ידנית)."""
        self.paused[slug] = time.time() + hours * 3600 if hours > 0 else float("inf")
        proc = self.procs.get(slug)
        if proc and proc.poll() is None:
            proc.terminate()
        log.info("⏸ %s מושהה %s. מה שכבר הוקלט יעובד לקליפים.", slug,
                 f"ל-{hours:g} שעות" if hours > 0 else "עד שתלחץ 'המשך'")

    def resume(self, slug: str) -> None:
        self.paused.pop(slug, None)
        log.info("▶️ %s חזר למעקב", slug)
        threading.Thread(target=self.check_all, daemon=True).start()

    # ---------- עיבוד (תור אחד, כדי לא להעמיס על כרטיס המסך) ----------
    def enqueue(self, folder: Path) -> None:
        if folder.name in self.queued or folder.name in self.processing:
            return
        self.queued.add(folder.name)
        self._q.put(folder)

    process_folder = enqueue

    def _worker(self) -> None:
        while True:
            folder = self._q.get()
            self.queued.discard(folder.name)
            self.processing.add(folder.name)
            try:
                pipeline.process_recording(folder, self.cfg, upload=True)
            except Exception as e:  # noqa: BLE001
                log.exception("עיבוד %s נכשל", folder.name)
                try:  # מסמנים כדי לא לנסות שוב אוטומטית בכל הפעלה
                    w = Path(self.cfg["paths"]["work"]) / folder.name
                    w.mkdir(parents=True, exist_ok=True)
                    (w / "failed.json").write_text(json.dumps({"error": str(e)}), encoding="utf-8")
                except OSError:
                    pass
            finally:
                self.processing.discard(folder.name)

    def busy_processing(self) -> bool:
        return bool(self.processing or self.queued)

    def stop_recordings(self, wait: float = 20) -> None:
        """עוצר את כל ההקלטות (למשל לפני עדכון). מה שהוקלט נשמר ויעובד אחרי ההפעלה מחדש."""
        for proc in list(self.procs.values()):
            if proc and proc.poll() is None:
                proc.terminate()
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

    def cleanup_old(self) -> None:
        hours = float(self.cfg["watch"].get("delete_recording_after_days", 1)) * 24
        cutoff = time.time() - hours * 3600
        for d in Path(self.cfg["paths"]["recordings"]).iterdir():
            if (d.is_dir() and d.stat().st_mtime < cutoff
                    and d.name not in self.processing and d.name not in self.queued):
                log.info("🗑 מוחק הקלטה מלאה ישנה (הקליפים נשארים): %s", d.name)
                shutil.rmtree(d, ignore_errors=True)
