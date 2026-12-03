"""הקלטת לייב מ-Kick באמצעות streamlink.

לייבים ארוכים (סאבתון 24/7) מוקלטים בחלקים (ברירת מחדל: שעתיים כל חלק).
כל חלק שנגמר נשלח מיד לעיבוד, וההקלטה ממשיכה לחלק הבא.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from .kick import ChatLogger, get_channel_info, is_live

log = logging.getLogger("clipbot.recorder")


def _hms(sec: int) -> str:
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def _record_chunk(slug: str, channel_info: dict | None, cfg: dict, chunk_sec: int,
                  procs: dict | None) -> tuple[Path | None, float]:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    folder = Path(cfg["paths"]["recordings"]) / f"{slug}_{stamp}"
    folder.mkdir(parents=True, exist_ok=True)
    video = folder / "video.ts"

    title, chat = "", None
    if channel_info:
        title = (channel_info.get("livestream") or {}).get("session_title", "") or ""
        chatroom_id = (channel_info.get("chatroom") or {}).get("id")
        if chatroom_id:
            chat = ChatLogger(chatroom_id, folder / "chat.jsonl",
                              cfg["kick"]["pusher_key"], cfg["kick"]["pusher_cluster"])

    start = time.time()
    (folder / "meta.json").write_text(json.dumps(
        {"slug": slug, "stream_title": title, "started_at": start}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    if chat:
        chat.start()
    cmd = [sys.executable, "-m", "streamlink", "--retry-streams", "30", "--retry-max", "5",
           "--stream-segmented-duration", _hms(chunk_sec),
           "-o", str(video), f"https://kick.com/{slug}", cfg["watch"].get("stream_quality", "best")]
    try:
        proc = subprocess.Popen(cmd)
        if procs is not None:
            procs[slug] = proc
        proc.wait()
    finally:
        if procs is not None:
            procs.pop(slug, None)
        if chat:
            chat.stop()
    elapsed = time.time() - start
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    meta["ended_at"] = time.time()
    (folder / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    if not video.exists() or video.stat().st_size < 1_000_000:
        shutil.rmtree(folder, ignore_errors=True)
        return None, elapsed
    return folder, elapsed


def record_stream(slug: str, channel_info: dict | None, cfg: dict, procs: dict | None = None,
                  on_chunk: Callable[[Path], None] | None = None,
                  should_stop: Callable[[], bool] | None = None) -> Path | None:
    """מקליט בחלקים עד שהלייב נגמר או שביקשו לעצור. כל חלק גמור עובר ל-on_chunk."""
    chunk_sec = int(float(cfg["watch"].get("chunk_minutes", 120)) * 60)
    last = None
    n = 0
    quick_fails = 0
    while True:
        n += 1
        log.info("🔴 מקליט את %s (חלק %d, עד %d דקות)", slug, n, chunk_sec // 60)
        folder, elapsed = _record_chunk(slug, channel_info, cfg, chunk_sec, procs)
        if folder:
            last = folder
            log.info("💾 חלק %d של %s נשמר (%.0f דקות)", n, slug, elapsed / 60)
            if on_chunk:
                on_chunk(folder)
        if should_stop and should_stop():
            return last
        if elapsed >= chunk_sec - 60:
            # חלק מלא – ממשיכים לחלק הבא עם כותרת מעודכנת (בסאבתון הכותרת משתנה)
            channel_info = get_channel_info(slug) or channel_info
            quick_fails = 0
            continue
        # ההקלטה נעצרה לפני הזמן: אולי הלייב נגמר, ואולי רק נפל החיבור לרגע
        live, info = is_live(slug)
        quick_fails = quick_fails + 1 if elapsed < 60 else 0
        if live and quick_fails < 3:
            log.info("🔁 ההקלטה של %s נקטעה אבל הלייב ממשיך – ממשיך להקליט מיד", slug)
            channel_info = info or channel_info
            continue
        log.info("⏹ הלייב של %s נגמר", slug)
        return last
