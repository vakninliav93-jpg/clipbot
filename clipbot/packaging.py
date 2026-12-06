"""שיווק ("אריזה") של כל סרטון: כותרת, טקסט לטאמבנייל, שורת פתיחה לתיאור, תגיות ותגובה מהערוץ.

איך זה עובד:
1. מעבדת כותרות – Claude כותב לכל קליף 6 כותרות בנוסחאות שונות (סקרנות, ציטוט, תוצאה, תגובה...),
   נותן לכל אחת ציון "כמה ילחצו" וציון "כמה זה נכון לסרטון", ובוחר. כותרת שמבטיחה משהו שלא קורה – נפסלת
   (צופים יוצאים מהר ויוטיוב מפסיק להמליץ).
2. לומדים מהערוץ – איזו נוסחה הביאה יותר צפיות אצלנו (learning.formula_report) נכנס לבחירה.
3. מבחן A/B אוטומטי – יום אחרי שסרטון עלה: אם הוא חלש בהרבה מהממוצע בערוץ, מחליפים לכותרת השנייה.
   יומיים אחרי – בודקים אם השתפר; אם לא, מחזירים ומנסים את הטאמבנייל החלופי. התוצאה נשמרת ללמידה.
4. תגובה מהערוץ – שאלה שמזמינה את הצופים להגיב (תגובות = יוטיוב מקדם יותר).
"""
from __future__ import annotations

import json
import logging
import statistics
import time
from pathlib import Path

log = logging.getLogger("clipbot.packaging")

FORMULAS = {
    "curiosity": "פער סקרנות – רומז מה קרה בלי לגלות את הסוף (\"לא תאמינו מה הצ'אט עשה לו\")",
    "quote": "ציטוט חזק/מצחיק שנאמר בקליף, במירכאות",
    "outcome": "התוצאה הקיצונית/המפתיעה – מספר, סכום, הישג, כישלון",
    "reaction": "התגובה של הסטרימר – צרח, התפוצץ, לא הפסיק לצחוק, נשבר",
    "conflict": "עימות/דרמה בין אנשים – מי נגד מי",
    "stakes": "סיכון/אתגר – האם הוא יצליח? מה עומד על הכף",
    "story": "סיפור בשורה אחת – מי, מה, והטוויסט",
}

SCHEMA = {
    "type": "object",
    "properties": {"clips": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "index": {"type": "integer"},
            "candidates": {"type": "array", "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "formula": {"type": "string", "enum": list(FORMULAS)},
                    "thumb_text": {"type": "string"},
                    "ctr": {"type": "integer"},
                    "truth": {"type": "integer"},
                },
                "required": ["title", "formula", "thumb_text", "ctr", "truth"],
                "additionalProperties": False}},
            "hook": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "comment": {"type": "string"},
        },
        "required": ["index", "candidates", "hook", "tags", "comment"],
        "additionalProperties": False}}},
    "required": ["clips"],
    "additionalProperties": False,
}

PROMPT = """אתה מומחה האריזה (כותרות + טאמבניילים) של ערוץ יוטיוב ישראלי גדול של קליפים מסטרימרים ב-Kick.
המטרה: כמה שיותר אנשים ילחצו – וישארו לצפות (כותרת שמשקרת = יוצאים אחרי 5 שניות ויוטיוב קובר את הסרטון).

לכל קליף כתוב 6 כותרות שונות באמת, כל אחת בנוסחה אחרת:
{formulas}

כללים לכותרת:
- עברית מדוברת וטבעית, כמו שצעירים בישראל כותבים. לא "תרגום" ולא שפה גבוהה.
- המילים החזקות בהתחלה – בטלפון רואים רק את ~40 התווים הראשונים. שורט: עד 50 תווים. ארוך: עד 65.
- שם הסטרימר בכותרת כשזה עוזר (קהל שמכיר אותו מחפש אותו). לא חובה בכל כותרת.
- מקסימום אימוג'י אחד, ורק אם הוא מוסיף. בלי CAPS, בלי "!!!", בלי האשטגים.
- ספציפי > כללי: "עודד הפסיד 50 אלף בקזינו" עדיף על "רגע מטורף בלייב".
- truth (1–10): כמה הכותרת נכונה למה שבאמת קורה בקליף. 10 = בדיוק מה שקורה. מתחת ל-8 = הבטחה שהקליף
  לא מקיים. תהיה קשוח ואמיתי.
- ctr (1–10): כמה ישראלי שגולל ביוטיוב בטלפון היה לוחץ. תחשוב כמו הצופה, לא כמו הכותב.
- thumb_text: 2–4 מילים לטאמבנייל שמשלימות את הכותרת ולא חוזרות עליה (הכותרת מספרת, הטאמבנייל
  מראה את הרגש/הרגע). למשל כותרת "עודד פתח 100 תיבות בבת אחת" → טאמבנייל "זה לא נגמר!".

בנוסף לכל קליף:
- hook: שורה ראשונה לתיאור (עד 120 תווים) – מה שמופיע בחיפוש מתחת לכותרת. מסקרנת, עם שם הסטרימר
  ומילת חיפוש (שם המשחק / הנושא). לא חוזרת על הכותרת מילה במילה.
- tags: 8–14 תגיות חיפוש: שם הסטרימר בעברית ובאנגלית (גם שם המשתמש ב-Kick), שם המשחק/הנושא בעברית
  ובאנגלית, ומה שאנשים באמת מחפשים ("עודד קליפים", "קיק ישראל", "gta rp ישראל"...).
- comment: תגובה שהערוץ יפרסם מתחת לסרטון – שאלה קצרה וכיפית שמזמינה את הצופים להגיב
  (דעה/ניחוש/"מה הייתם עושים"), עם אימוג'י אחד. לא "תעשו לייק ומנוי".
{learned}"""


def _excerpt(c: dict, segments: list[dict], limit: int = 1800) -> str:
    a, b = float(c["start_sec"]), float(c["end_sec"])
    rows = [s["text"].strip() for s in segments if s["end"] > a and s["start"] < b and s.get("text")]
    text = " ".join(rows)
    if len(text) > limit:   # תחילת הקליף + הסוף (שם בדרך כלל הפאנץ')
        text = text[: limit * 2 // 3] + " ... " + text[-limit // 3:]
    return text


def _learned(streamer: str) -> str:
    try:
        from . import learning
        parts = [x for x in (learning.formula_report(), learning.lessons(streamer)) if x]
    except Exception:  # noqa: BLE001
        parts = []
    return ("\n\nנתונים אמיתיים מהערוץ שלנו – תתאים את הכותרות למה שעובד אצלנו:\n" + "\n\n".join(parts)) \
        if parts else ""


def _choose(cands: list[dict], boost: dict[str, float]) -> list[dict]:
    """מסדר מהטובה לפחות טובה: קודם נכונות (8+), אחר כך כמה ילחצו – כפול מה שעבד בערוץ."""
    good = [c for c in cands if int(c.get("truth", 0)) >= 8 and c.get("title", "").strip()]
    pool = good or [c for c in cands if c.get("title", "").strip()]
    return sorted(pool, key=lambda c: (int(c.get("ctr", 5)) * boost.get(c.get("formula", ""), 1.0)
                                       + 0.3 * int(c.get("truth", 5))), reverse=True)


def _merge_tags(old: list, new: list, limit: int = 15) -> list[str]:
    out, seen = [], set()
    for t in list(new) + list(old):
        t = str(t).strip().lstrip("#")
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out[:limit]


def package_clips(clips: list[dict], segments: list[dict], streamer: str, cfg: dict,
                  slug: str = "") -> None:
    """ממלא לכל קליף (שורט/ארוך) כותרת מנצחת + חלופות לבדיקת A/B, טקסט לטאמבנייל, hook, תגיות ותגובה."""
    todo = [c for c in clips if c.get("kind") in ("short", "long")]
    if not todo or not cfg.get("highlights", {}).get("use_claude", True) \
            or not cfg.get("marketing", {}).get("title_lab", True):
        return
    from .highlights import _ask
    from . import learning
    content = []
    for i, c in enumerate(todo):
        content.append({"type": "text", "text":
                        f"\n=== קליף {i} ({'שורט' if c['kind'] == 'short' else 'סרטון ארוך'}, "
                        f"{int(c['end_sec'] - c['start_sec'])} שניות) ===\n"
                        f"כותרת נוכחית: {c.get('title', '')}\nמה קורה: {c.get('activity', '')}\n"
                        f"תיאור: {c.get('description', '')}\nלמה נבחר: {c.get('why', '')}\n"
                        f"מה נאמר: {_excerpt(c, segments) or '(אין דיבור)'}"})
    content.append({"type": "text", "text": f"הסטרימר: {streamer}" + (f" (ב-Kick: {slug})" if slug else "")
                    + f". תארוז את כל {len(todo)} הקליפים."})
    system = PROMPT.format(formulas="\n".join(f"- {k}: {v}" for k, v in FORMULAS.items()),
                           learned=_learned(streamer))
    try:
        res = {r["index"]: r for r in _ask(cfg, system, content, SCHEMA, effort="medium")["clips"]}
    except Exception as e:  # noqa: BLE001
        log.warning("מעבדת הכותרות נכשלה (%s) – נשארים עם הכותרות הקיימות", e)
        return
    boost = learning.formula_boost()
    for i, c in enumerate(todo):
        r = res.get(i)
        if not r:
            continue
        limit = 60 if c["kind"] == "short" else 80
        ranked = [x for x in _choose(r["candidates"], boost) if len(x["title"].strip()) <= limit + 15]
        if not ranked:
            continue
        best = ranked[0]
        old = c.get("title", "")
        c["title"] = best["title"].strip()[:100]
        c["title_formula"] = best["formula"]
        c["title_alts"] = [{"title": x["title"].strip()[:100], "formula": x["formula"],
                            "thumb_text": x.get("thumb_text", "").strip()} for x in ranked[1:4]]
        c["title_original"] = old
        if best.get("thumb_text", "").strip():
            c["thumbnail_text"] = best["thumb_text"].strip()
        if r.get("hook", "").strip():
            c["hook"] = r["hook"].strip()[:150]
        c["tags"] = _merge_tags(c.get("tags", []), r.get("tags", []) + ([slug] if slug else []) + [streamer])
        if r.get("comment", "").strip():
            c["engage_comment"] = r["comment"].strip()[:300]
        log.info("🏷️ כותרת: \"%s\" (%s, לחיצות %s/10, נכונות %s/10)%s", c["title"], best["formula"],
                 best.get("ctr"), best.get("truth"), f" ← \"{old}\"" if old and old != c["title"] else "")


# ---------- מבחן A/B אוטומטי + תגובה מהערוץ (רץ כל כמה שעות, אחרי שמושכים נתונים מיוטיוב) ----------

def _rate(views: int, hours: float) -> float:
    return views / max(hours, 1.0)


def _median_power(kind: str) -> float | None:
    from . import learning
    vals = [learning._power(v) for v in learning.load().values()
            if v.get("kind") == kind and v.get("public", True) and learning._age_days(v) >= 1.5]
    return statistics.median(vals) if len(vals) >= 6 else None


def run_tests(cfg: dict) -> None:
    """לכל סרטון שעלה בשבוע האחרון: מפרסם תגובה מהערוץ, ומריץ את מבחן הכותרות/טאמבנייל."""
    if not Path(cfg["youtube"].get("token_file", "")).exists():
        return
    from . import learning, youtube
    from .pipeline import _yt_title, manifest_lock, save_manifest, yt_description
    mk = cfg.get("marketing", {})
    stats = learning.load()
    since = time.time() - 10 * 86400
    for m in Path(cfg["paths"]["output"]).glob("*/clips.json"):
        try:
            if m.stat().st_mtime < since:
                continue
        except OSError:
            continue
        with manifest_lock:
            try:
                clips = json.loads(m.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            changed = False
            for c in clips:
                vid = c.get("youtube_id")
                v = stats.get(vid or "")
                if not vid or not v or not v.get("public"):
                    continue
                try:
                    changed |= _comment(cfg, c, vid, mk)
                    changed |= _ab_step(cfg, c, v, m, mk, youtube, _yt_title, yt_description)
                except Exception as e:  # noqa: BLE001
                    log.debug("A/B %s: %s", vid, e)
            if changed:
                save_manifest(m, clips)


def _comment(cfg: dict, c: dict, vid: str, mk: dict) -> bool:
    if not mk.get("engage_comment", True) or not c.get("engage_comment") or c.get("comment_done"):
        return False
    from .youtube import get_service
    try:
        get_service(cfg).commentThreads().insert(part="snippet", body={"snippet": {
            "videoId": vid, "topLevelComment": {"snippet": {"textOriginal": c["engage_comment"]}}}}).execute()
        log.info("💬 פרסמתי תגובה מהערוץ מתחת ל\"%s\": %s", c["title"], c["engage_comment"])
    except Exception as e:  # noqa: BLE001
        log.debug("תגובה מהערוץ: %s", e)   # תגובות כבויות / סרטון לילדים – לא מנסים שוב
    c["comment_done"] = True
    return True


def _ab_step(cfg, c, v, manifest, mk, youtube, _yt_title, yt_description) -> bool:
    if not mk.get("ab_test", True):
        return False
    from . import learning
    now = time.time()
    age_h = learning._age_days(v) * 24
    t = c.setdefault("ab", {})
    stage = t.get("stage", 0)
    if stage == 0:
        if not (22 <= age_h <= 96) or not c.get("title_alts"):
            return False
        med = _median_power(c.get("kind", "short"))
        if med is None:
            return False
        p = learning._power(v)
        if p >= 0.55 * med:   # הסרטון בסדר – לא נוגעים
            t.update(stage=9, result="ok")
            return True
        alt = c["title_alts"][0]
        t.update(stage=1, at=now, views_at=v["views"], rate_a=_rate(v["views"], age_h),
                 title_a=c["title"], formula_a=c.get("title_formula", ""),
                 title_b=alt["title"], formula_b=alt["formula"])
        c["title"], c["title_formula"] = alt["title"], alt["formula"]
        youtube.update_meta(cfg, c["youtube_id"], _yt_title(c), yt_description(c, cfg, manifest), c.get("tags", []))
        log.info("🔁 מבחן A/B: \"%s\" חלש מהממוצע – החלפתי כותרת ל-\"%s\"", t["title_a"], c["title"])
        return True
    if stage == 1:
        hours = (now - t["at"]) / 3600
        if hours < 44:
            return False
        rate_b = _rate(v["views"] - t["views_at"], hours)
        # הצפיות טבעית יורדות עם הזמן – אז B צריך רק להחזיק 70% מהקצב של A כדי לנצח
        won = rate_b >= 0.7 * t["rate_a"]
        t.update(stage=2, rate_b=rate_b, winner="b" if won else "a")
        if not won:
            c["title"], c["title_formula"] = t["title_a"], t["formula_a"]
            youtube.update_meta(cfg, c["youtube_id"], _yt_title(c), yt_description(c, cfg, manifest),
                                c.get("tags", []))
        log.info("🔁 מבחן A/B: %s ניצחה – \"%s\"", "הכותרת החדשה" if won else "הכותרת המקורית", c["title"])
        alt_thumb = Path(c.get("thumbnail_alt") or "")
        if c.get("kind") == "long" and alt_thumb.is_file():
            try:
                youtube.set_thumbnail(cfg, c["youtube_id"], alt_thumb)
                t.update(thumb_at=now, thumb_views_at=v["views"], thumb_rate_a=rate_b if won else t["rate_a"])
                log.info("🖼️ מבחן A/B: מנסה את הטאמבנייל החלופי ב\"%s\"", c["title"])
            except Exception as e:  # noqa: BLE001
                log.debug("alt thumb: %s", e)
        return True
    if stage == 2 and t.get("thumb_at"):
        hours = (now - t["thumb_at"]) / 3600
        if hours < 44:
            return False
        rate = _rate(v["views"] - t["thumb_views_at"], hours)
        won = rate >= 0.7 * t["thumb_rate_a"]
        t.update(stage=3, thumb_winner="b" if won else "a")
        if not won and Path(c.get("thumbnail") or "").is_file():
            youtube.set_thumbnail(cfg, c["youtube_id"], Path(c["thumbnail"]))
        elif won:
            c["thumbnail"], c["thumbnail_alt"] = c["thumbnail_alt"], c["thumbnail"]
        log.info("🖼️ מבחן A/B: %s נשאר ב\"%s\"", "הטאמבנייל החלופי" if won else "הטאמבנייל המקורי", c["title"])
        return True
    return False
