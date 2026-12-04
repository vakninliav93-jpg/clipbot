"""עדכונים אוטומטיים: בודק אם יש גרסה חדשה ב-GitHub, מוריד, מחליף את קבצי הקוד ומפעיל מחדש.

הקבצים האישיים (config.yaml, client_secret.json, youtube_token.json, data/) אף פעם לא נדרסים.
"""
from __future__ import annotations

import io
import json
import logging
import shutil
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

log = logging.getLogger("clipbot.updater")
ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = ROOT / "VERSION"
RESTART_CODE = 42
# לא נוגעים בזה אף פעם: הגדרות, מפתחות, הקלטות, והקובץ שמריץ את התוכנה (אסור לדרוס bat בזמן ריצה)
PROTECTED = {"config.yaml", "client_secret.json", "youtube_token.json", "data", "ClipBot.bat",
             ".git", "venv", ".venv"}


def local_version() -> str:
    try:
        return VERSION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return "0"


def _parse(v: str) -> tuple:
    return tuple(int(x) if x.isdigit() else 0 for x in v.strip().split("."))


def _get(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "ClipBot-updater",
                                               "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _repo(cfg: dict) -> str:
    return (cfg.get("updates", {}).get("repo") or "").strip().strip("/")


def _branch(cfg: dict) -> str:
    return cfg.get("updates", {}).get("branch") or "main"


def check(cfg: dict) -> dict:
    """{'current', 'latest', 'available', 'configured', 'error'}"""
    cur = local_version()
    res = {"current": cur, "latest": None, "available": False, "configured": bool(_repo(cfg)),
           "error": None, "checked": time.time()}
    if not res["configured"]:
        return res
    try:
        url = f"https://raw.githubusercontent.com/{_repo(cfg)}/{_branch(cfg)}/VERSION?t={int(time.time())}"
        latest = _get(url).decode().strip()
        try:   # raw.githubusercontent לפעמים מחזיר עותק ישן מהמטמון עד 5 דקות – בודקים גם דרך ה-API
            api = f"https://api.github.com/repos/{_repo(cfg)}/contents/VERSION?ref={_branch(cfg)}"
            req = urllib.request.Request(api, headers={"Accept": "application/vnd.github.raw",
                                                       "User-Agent": "ClipBot"})
            with urllib.request.urlopen(req, timeout=15) as r:
                other = r.read().decode().strip()
            if _parse(other) > _parse(latest):
                latest = other
        except Exception:  # noqa: BLE001
            pass
        res["latest"] = latest
        res["available"] = _parse(latest) > _parse(cur)
    except Exception as e:  # noqa: BLE001
        res["error"] = str(e)
    return res


def apply(cfg: dict) -> str:
    """מוריד את הגרסה האחרונה ומחליף את קבצי הקוד. מחזיר את הגרסה החדשה."""
    url = f"https://codeload.github.com/{_repo(cfg)}/zip/refs/heads/{_branch(cfg)}"
    log.info("⬇️ מוריד עדכון...")
    data = _get(url, timeout=120)
    with tempfile.TemporaryDirectory() as td:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            z.extractall(td)
        tops = [p for p in Path(td).iterdir() if p.is_dir()]
        src = tops[0] if len(tops) == 1 else Path(td)
        if not (src / "clipbot" / "webapp.py").exists():
            raise RuntimeError("קובץ העדכון לא נראה כמו ClipBot – מדלג")
        n = 0
        for f in src.rglob("*"):
            rel = f.relative_to(src)
            if rel.parts[0] in PROTECTED or "__pycache__" in rel.parts or f.is_dir():
                continue
            dest = ROOT / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dest)
            n += 1
    new = local_version()
    log.info("✅ עודכן לגרסה %s (%d קבצים). מפעיל מחדש...", new, n)
    (ROOT / "data").mkdir(exist_ok=True)
    (ROOT / "data" / "last_update.json").write_text(
        json.dumps({"version": new, "at": time.time()}), encoding="utf-8")
    return new
