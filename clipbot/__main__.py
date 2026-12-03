"""שימוש:
  python -m clipbot watch                 # עוקב אחרי הסטרימרים, מקליט ומעלה אוטומטית
  python -m clipbot process <תיקייה>      # מעבד הקלטה קיימת (בלי להקליט)
  python -m clipbot process <תיקייה> --no-upload
  python -m clipbot upload <clips.json>   # מעלה קליפים שכבר נחתכו
  python -m clipbot youtube-login         # התחברות חד-פעמית לחשבון היוטיוב
"""
from __future__ import annotations

import argparse
import logging
import shutil
import threading
import time
from pathlib import Path

from . import kick, pipeline, recorder, youtube
from .config import load_config, setup_logging

log = logging.getLogger("clipbot")


def _handle_stream(slug: str, info: dict | None, cfg: dict, busy: set[str]) -> None:
    try:
        folder = recorder.record_stream(slug, info, cfg)
        if folder:
            pipeline.process_recording(folder, cfg, upload=True)
    except Exception:  # noqa: BLE001
        log.exception("שגיאה בטיפול בלייב של %s", slug)
    finally:
        busy.discard(slug)


def cleanup_old(cfg: dict) -> None:
    days = cfg["watch"].get("delete_recording_after_days", 7)
    cutoff = time.time() - days * 86400
    for d in Path(cfg["paths"]["recordings"]).iterdir():
        if d.is_dir() and d.stat().st_mtime < cutoff:
            log.info("מוחק הקלטה ישנה: %s", d.name)
            shutil.rmtree(d, ignore_errors=True)


def watch(cfg: dict) -> None:
    busy: set[str] = set()
    log.info("👀 עוקב אחרי: %s", ", ".join(s["slug"] for s in cfg["streamers"]))
    while True:
        for s in cfg["streamers"]:
            slug = s["slug"]
            if slug in busy:
                continue
            live, info = kick.is_live(slug)
            if live:
                busy.add(slug)
                threading.Thread(target=_handle_stream, args=(slug, info, cfg, busy),
                                 daemon=False).start()
        cleanup_old(cfg)
        time.sleep(cfg["watch"].get("poll_seconds", 60))


def main() -> None:
    ap = argparse.ArgumentParser(prog="clipbot")
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("watch")
    p = sub.add_parser("process")
    p.add_argument("folder")
    p.add_argument("--no-upload", action="store_true")
    u = sub.add_parser("upload")
    u.add_argument("manifest")
    sub.add_parser("youtube-login")
    args = ap.parse_args()

    setup_logging(args.verbose)
    cfg = load_config(args.config)
    if args.cmd == "watch":
        watch(cfg)
    elif args.cmd == "process":
        pipeline.process_recording(Path(args.folder), cfg, upload=not args.no_upload)
    elif args.cmd == "upload":
        m = Path(args.manifest)
        pipeline.upload_clips(m, cfg, m.parent.name.split("_")[0])
    elif args.cmd == "youtube-login":
        youtube.get_service(cfg)
        print("מחובר ליוטיוב ✅")


if __name__ == "__main__":
    main()
