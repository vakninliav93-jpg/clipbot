"""לומדים מהערוץ: כמה צפיות קיבל כל קליף שעלה, ומה זה מלמד על מה שכדאי לבחור.

משתמשים רק בחיבור הקיים ליוטיוב (בלי הרשאות חדשות): צפיות, לייקים ותגובות של כל סרטון.
Claude מקבל "שיעורים" – הקליפים שהכי הצליחו ושהכי לא – ומסיק לבד מה עובד בערוץ.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("clipbot.learning")
STATS_FILE = Path(__file__).resolve().parent.parent / "data" / "stats.json"
_lock = threading.Lock()


def load() -> dict:
    try:
        return json.loads(STATS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _uploaded_clips(cfg: dict, days: int = 90) -> dict[str, dict]:
    """youtube_id -> פרטי הקליף (מכל קבצי clips.json של 90 הימים האחרונים)."""
    out: dict[str, dict] = {}
    since = time.time() - days * 86400
    for m in Path(cfg["paths"]["output"]).glob("*/clips.json"):
        try:
            if m.stat().st_mtime < since:
                continue
            for c in json.loads(m.read_text(encoding="utf-8")):
                if c.get("youtube_id"):
                    out[c["youtube_id"]] = c
        except (OSError, ValueError):
            continue
    return out


def refresh(cfg: dict, service=None) -> int:
    """מושך מיוטיוב את המספרים העדכניים. עולה כמעט כלום מהמכסה (יחידה אחת לכל 50 סרטונים)."""
    clips = _uploaded_clips(cfg)
    if not clips:
        return 0
    from . import youtube
    service = service or youtube.get_service(cfg)
    with _lock:
        data = load()
        ids = list(clips)
        for i in range(0, len(ids), 50):
            resp = service.videos().list(part="statistics,snippet,status",
                                         id=",".join(ids[i:i + 50])).execute()
            for v in resp.get("items", []):
                c, st = clips[v["id"]], v.get("statistics", {})
                data[v["id"]] = {
                    "views": int(st.get("viewCount", 0)), "likes": int(st.get("likeCount", 0)),
                    "comments": int(st.get("commentCount", 0)),
                    "published": v["snippet"].get("publishedAt", ""),
                    "public": v.get("status", {}).get("privacyStatus") == "public",
                    "title": c.get("title", ""), "kind": c.get("kind", ""),
                    "streamer": c.get("streamer") or c.get("slug", ""),
                    "activity": c.get("activity", ""), "why": c.get("why", ""),
                    "seconds": round(c.get("end_sec", 0) - c.get("start_sec", 0)),
                    "formula": c.get("title_formula", ""), "ab": c.get("ab", {}),
                    "thumb_style": c.get("thumb_style", ""), "thumb_text": c.get("thumbnail_text", ""),
                    "checked": time.time(),
                }
        STATS_FILE.parent.mkdir(exist_ok=True)
        tmp = STATS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(STATS_FILE)
    log.info("📊 עדכנתי נתוני צפיות של %d סרטונים מהערוץ", len(clips))
    return len(clips)


def _age_days(v: dict) -> float:
    try:
        t = datetime.fromisoformat(v["published"].replace("Z", "+00:00"))
        return max(0.1, (datetime.now(timezone.utc) - t).total_seconds() / 86400)
    except (KeyError, ValueError):
        return 1.0


def _power(v: dict) -> float:
    """כמה חזק הסרטון: צפיות (מנורמל לגיל – סרטון בן יום לא מושווה לבן חודש) + מעורבות."""
    age = min(_age_days(v), 14)  # אחרי שבועיים רוב הצפיות כבר הגיעו
    return (v["views"] + 20 * v["likes"] + 40 * v["comments"]) / (age ** 0.5)


def lessons(streamer: str = "", min_videos: int = 6) -> str:
    """טקסט קצר ל-Claude: מה הכי הצליח בערוץ ומה הכי לא. ריק אם עוד אין מספיק נתונים."""
    data = [v for v in load().values() if v.get("public", True) and _age_days(v) >= 1.5]
    if len(data) < min_videos:
        return ""
    parts = []
    for kind, name in (("short", "שורטס"), ("long", "סרטונים ארוכים")):
        vs = sorted((v for v in data if v["kind"] == kind), key=_power, reverse=True)
        if len(vs) < 4:
            continue
        k = min(5, len(vs) // 2)

        def row(v):
            mine = " (של הסטרימר הזה)" if streamer and v["streamer"] == streamer else ""
            return (f"- \"{v['title']}\"{mine} – {v['views']:,} צפיות, {v['likes']} לייקים"
                    f"{' | ' + v['activity'] if v['activity'] else ''}")
        parts.append(f"{name} – הכי הצליחו:\n" + "\n".join(row(v) for v in vs[:k]))
        parts.append(f"{name} – הכי פחות הצליחו:\n" + "\n".join(row(v) for v in vs[-k:]))
    if not parts:
        return ""
    return ("מה למדנו מהערוץ עד עכשיו (נתונים אמיתיים מיוטיוב). תסיק מזה מה הקהל אוהב –"
            " סוג תוכן, משחקים, סגנון כותרת, אורך – ותעדיף קטעים דומים למה שהצליח:\n" + "\n\n".join(parts))


def views_of(video_id: str) -> int | None:
    v = load().get(video_id)
    return v["views"] if v else None


FORMULA_NAMES = {"curiosity": "סקרנות", "quote": "ציטוט", "outcome": "תוצאה מפתיעה", "reaction": "תגובה",
                 "conflict": "עימות/דרמה", "stakes": "אתגר/סיכון", "story": "סיפור בשורה"}


def _formula_stats() -> dict[str, tuple[float, int, int]]:
    """לכל נוסחת כותרת: (כמה חזקה ביחס לממוצע בערוץ, כמה סרטונים, ניצחונות במבחני A/B)."""
    import statistics
    data = [v for v in load().values() if v.get("public", True) and _age_days(v) >= 1.5]
    out: dict[str, list] = {}
    for kind in ("short", "long"):
        vs = [v for v in data if v.get("kind") == kind]
        if len(vs) < 6:
            continue
        med = statistics.median(_power(v) for v in vs) or 1.0
        for v in vs:
            if v.get("formula"):
                out.setdefault(v["formula"], [[], 0])[0].append(_power(v) / med)
    for v in data:   # מי ניצח במבחני A/B – הכי אמין, כי זה אותו סרטון בדיוק
        ab = v.get("ab") or {}
        if ab.get("winner") in ("a", "b"):
            win = ab.get("formula_" + ab["winner"])
            if win:
                out.setdefault(win, [[], 0])[1] += 1
    return {f: (statistics.median(r) if r else 1.0, len(r), w) for f, (r, w) in out.items()}


def formula_boost() -> dict[str, float]:
    """מכפיל לבחירת הכותרת: נוסחה שעובדת אצלנו מקבלת עדיפות (בעדינות – עד ±25%)."""
    boost = {}
    for f, (rel, n, wins) in _formula_stats().items():
        if n >= 3 or wins:
            score = (rel if n >= 3 else 1.0) * (1 + 0.05 * min(wins, 4))
            boost[f] = max(0.75, min(1.25, score ** 0.5))
    return boost


def formula_report() -> str:
    rows = []
    for f, (rel, n, wins) in sorted(_formula_stats().items(), key=lambda x: -x[1][0]):
        if n >= 3:
            rows.append(f"- {FORMULA_NAMES.get(f, f)} ({f}): פי {rel:.1f} מהממוצע בערוץ ({n} סרטונים)"
                        + (f", ניצחה {wins} מבחני A/B" if wins else ""))
        elif wins:
            rows.append(f"- {FORMULA_NAMES.get(f, f)} ({f}): ניצחה {wins} מבחני A/B")
    return ("איך כל סוג כותרת עבד אצלנו:\n" + "\n".join(rows)) if rows else ""

