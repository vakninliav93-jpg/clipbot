"""זיהוי הרגעים הטובים בלייב.

שלב 1 – אותות: קצב הודעות בצ'אט + עוצמת קול לכל שנייה => "ציון הייפ".
שלב 2 – Claude קורא את התמלול (עם ציוני ההייפ) ובוחר קטעים: נושאים מעניינים,
          משחק חדש, רגעים מצחיקים. מחזיר גם כותרת, תיאור, תגיות וטקסט לטאמבנייל.
אם אין Claude (או use_claude=false) – בחירה לפי שיאי הייפ בלבד.
"""
from __future__ import annotations

import json
import logging
import re
import statistics
from pathlib import Path

log = logging.getLogger("clipbot.highlights")

CHAT_DELAY_SEC = 6  # הצ'אט מגיב כמה שניות אחרי הרגע עצמו
HYPE_WORDS = re.compile(r"(חחח|KEKW|LUL|OMEGALUL|😂|🤣|💀|W{2,}|GG|POG|וואו|מטורף)", re.I)


# ---------- אותות ----------

def chat_rate(chat_file: Path, started_at: float, length: int) -> list[float]:
    rate = [0.0] * length
    if not chat_file.exists():
        return rate
    for line in chat_file.read_text(encoding="utf-8").splitlines():
        try:
            m = json.loads(line)
        except json.JSONDecodeError:
            continue
        sec = int(m["t"] - started_at) - CHAT_DELAY_SEC
        if 0 <= sec < length:
            rate[sec] += 1.0 + (1.0 if HYPE_WORDS.search(m.get("text", "")) else 0.0)
    return rate


def _smooth(xs: list[float], w: int) -> list[float]:
    out, acc, q = [], 0.0, []
    for x in xs:
        q.append(x)
        acc += x
        if len(q) > w:
            acc -= q.pop(0)
        out.append(acc / len(q))
    # מרכוז החלון
    shift = w // 2
    return out[shift:] + [out[-1]] * shift if out else out


def _z(xs: list[float]) -> list[float]:
    if len(xs) < 2:
        return [0.0] * len(xs)
    mu, sd = statistics.fmean(xs), statistics.pstdev(xs) or 1.0
    return [(x - mu) / sd for x in xs]


def hype_curve(chat: list[float], loud: list[float]) -> list[float]:
    n = max(len(chat), len(loud))
    chat = (chat + [0.0] * n)[:n]
    loud = (loud + [-90.0] * n)[:n]
    has_chat = sum(chat) > 0
    zc = _z(_smooth(chat, 10)) if has_chat else [0.0] * n
    zl = _z(_smooth(loud, 5))
    wc, wl = (1.0, 0.7) if has_chat else (0.0, 1.0)
    return [wc * a + wl * b for a, b in zip(zc, zl)]


def find_peaks(hype: list[float], count: int, min_gap: int) -> list[int]:
    order = sorted(range(len(hype)), key=lambda i: hype[i], reverse=True)
    peaks: list[int] = []
    for i in order:
        if all(abs(i - p) >= min_gap for p in peaks):
            peaks.append(i)
        if len(peaks) >= count:
            break
    return sorted(peaks)


# ---------- תמלול מקוצר עבור Claude ----------

def _fmt(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600:d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def condensed_transcript(segments: list[dict], hype: list[float], chunk_sec: int = 30) -> str:
    lines, buf, chunk_start = [], [], None
    for s in segments:
        if chunk_start is None:
            chunk_start = s["start"]
        buf.append(s["text"])
        if s["end"] - chunk_start >= chunk_sec:
            lines.append(_chunk_line(chunk_start, s["end"], buf, hype))
            buf, chunk_start = [], None
    if buf and chunk_start is not None:
        lines.append(_chunk_line(chunk_start, segments[-1]["end"], buf, hype))
    return "\n".join(lines)


def _chunk_line(a: float, b: float, texts: list[str], hype: list[float]) -> str:
    window = hype[int(a):int(b) + 1] or [0.0]
    level = max(0, min(9, int(round(max(window) * 2 + 2))))
    return f"[{_fmt(a)}–{_fmt(b)} | {int(a)}s | הייפ {level}] {' '.join(texts)}"


# ---------- בחירה עם Claude ----------

CLIP_SCHEMA = {
    "type": "object",
    "properties": {
        "clips": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["long", "short"]},
                    "start_sec": {"type": "number"},
                    "end_sec": {"type": "number"},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "thumbnail_text": {"type": "string"},
                    "why": {"type": "string"},
                },
                "required": ["kind", "start_sec", "end_sec", "title", "description",
                             "tags", "thumbnail_text", "why"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["clips"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """אתה עורך וידאו מנוסה של ערוץ קליפים ביוטיוב לסטרימר ישראלי מ-Kick.
תקבל תמלול של לייב, מחולק לקטעים עם זמן בשניות ו"ציון הייפ" (0–9) שמחושב מקצב הצ'אט ומעוצמת הקול.

המטרה: לבחור את הקטעים שהכי סביר שיקבלו צפיות ביוטיוב.
- סרטונים ארוכים (kind=long): נושא שלם ועצמאי – משחק חדש שהוא מנסה, סיפור, ויכוח, דיון על נושא חם, אתגר. צריך התחלה ברורה וסוף טבעי (לא באמצע משפט).
- שורטס (kind=short): רגע אחד חזק – בדיחה, תגובה מטורפת, פאנץ', רגע מביך, ניצחון/הפסד דרמטי. חייב לעבוד בלי הקשר ולהתחיל ישר באקשן.
- **הכי חשוב – לא לחתוך באמצע:** end_sec חייב להיות רק אחרי שהרגע נגמר לגמרי –
  הסטרימר סיים את המשפט/הסיפור/הוויכוח, והתגובה נרגעה. אם הוא צופה בסרטון, כתבה או קליפ ומגיב –
  הקליף נגמר רק כשהסרטון/הכתבה נגמרו והוא סיים להגיב עליהם. אם המשחק/הסיבוב/האתגר עוד ממשיך – ממשיכים
  עד הסוף שלו. עדיף לסיים כמה שניות מאוחר מדי מאשר שנייה אחת מוקדם מדי.
- start_sec: כמה שניות לפני שהרגע מתחיל, כדי שהצופה יבין מה קורה (בשורטס – ממש לפני האקשן).
- העדף קטעים עם הייפ גבוה, אבל גם נושאים מעניינים עם הייפ נמוך יכולים להיות טובים לסרטון ארוך.
- אל תבחר: המתנות, "אני כבר חוזר", קריאת דונציות שגרתית, פרסומות, קטעים חופפים.
- זה יכול להיות סאבתון 24/7: אם הסטרימר ישן, AFK או שיש רק מוזיקה/שקט – אל תבחר מהקטעים האלה.
  עדיף להחזיר מעט קליפים טובים (או אף אחד) מאשר קליפים משעממים.

כותרות: בעברית, קצרות (עד 70 תווים), מסקרנות, בסגנון יוטיוב ישראלי – בלי קליקבייט שקרי. אפשר אימוג'י אחד.
thumbnail_text: 2–4 מילים בלבד, חזק ובולט (למשל "הוא לא האמין!").
description: 2–3 משפטים על מה קורה בקטע.
tags: 5–12 תגיות רלוונטיות (שם הסטרימר, שם המשחק, נושא)."""


def pick_with_claude(transcript_text: str, streamer: str, stream_title: str,
                     total_sec: float, cfg: dict) -> list[dict]:
    import anthropic

    h = cfg["highlights"]
    user = (
        f"סטרימר: {streamer}\nכותרת הלייב: {stream_title or 'לא ידוע'}\n"
        f"אורך הלייב: {int(total_sec)} שניות\n\n"
        f"בחר עד {h['max_long_clips']} סרטונים ארוכים "
        f"({h['long_min_sec']}–{h['long_max_sec']} שניות) "
        f"ועד {h['max_shorts']} שורטס ({h['short_min_sec']}–{h['short_max_sec']} שניות).\n"
        "start_sec/end_sec בשניות מתחילת הלייב.\n\n"
        f"<transcript>\n{transcript_text}\n</transcript>"
    )
    client = anthropic.Anthropic()
    resp = client.beta.messages.create(
        model=h.get("claude_model", "claude-opus-5-5"),
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        thinking={"type": "adaptive"},
        output_config={"effort": "medium",
                       "format": {"type": "json_schema", "schema": CLIP_SCHEMA}},
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user}],
    )
    if resp.stop_reason in ("refusal", "max_tokens"):
        raise RuntimeError(f"Claude stop_reason={resp.stop_reason}")
    text = next(b.text for b in resp.content if b.type == "text")
    return json.loads(text)["clips"]


# ---------- בחירה בלי AI ----------

def pick_heuristic(hype: list[float], streamer: str, cfg: dict) -> list[dict]:
    h = cfg["highlights"]
    total = len(hype)
    clips = []
    for p in find_peaks(hype, h["max_shorts"], min_gap=90):
        a = max(0, p - 30)
        clips.append({"kind": "short", "start_sec": a, "end_sec": min(total, a + 50),
                      "title": f"{streamer} – רגע מטורף מהלייב 🔥",
                      "description": f"רגע מהלייב האחרון של {streamer} ב-Kick.",
                      "tags": [streamer, "kick", "קליפים", "סטרימר"],
                      "thumbnail_text": "רגע מטורף!", "why": f"שיא הייפ ב-{p}s"})
    # סרטונים ארוכים: החלונות עם סכום ההייפ הגבוה ביותר
    win = min(h["long_max_sec"], max(h["long_min_sec"], 480))
    if total > win:
        sums = []
        acc = sum(hype[:win])
        sums.append((acc, 0))
        for i in range(1, total - win):
            acc += hype[i + win - 1] - hype[i - 1]
            sums.append((acc, i))
        chosen: list[int] = []
        for _, i in sorted(sums, reverse=True):
            if all(abs(i - c) >= win for c in chosen):
                chosen.append(i)
            if len(chosen) >= h["max_long_clips"]:
                break
        for n, i in enumerate(sorted(chosen), 1):
            clips.append({"kind": "long", "start_sec": i, "end_sec": i + win,
                          "title": f"{streamer} – הרגעים הכי טובים מהלייב #{n}",
                          "description": f"קטע מהלייב האחרון של {streamer} ב-Kick.",
                          "tags": [streamer, "kick", "לייב", "סטרימר"],
                          "thumbnail_text": "חייבים לראות", "why": "חלון הייפ גבוה"})
    return clips


def _pauses(segments: list[dict], gap: float = 0.7) -> list[float]:
    """רגעים שבהם הדיבור נעצר (סוף משפט / הפסקה) – נקודות טובות לסיים בהן קליף."""
    words = [w for s in segments for w in (s.get("words") or [])] or [
        {"start": s["start"], "end": s["end"]} for s in segments]
    out = []
    for w, nxt in zip(words, words[1:]):
        if nxt["start"] - w["end"] >= gap:
            out.append(float(w["end"]))
    if words:
        out.append(float(words[-1]["end"]))
    return out


def _speech_starts(segments: list[dict]) -> list[float]:
    return [float(s["start"]) for s in segments]


def _snap(c: dict, segments: list[dict], total: float, lo: float, hi: float, hard: float) -> tuple:
    """מזיז את ההתחלה לתחילת משפט, ואת הסוף לסוף משפט/הפסקה – אף פעם לא באמצע מילה.
    אם צריך לקצר – מקצרים לסוף המשפט האחרון שנכנס, לא חותכים באמצע."""
    a, b = max(0.0, float(c["start_sec"])), min(total, float(c["end_sec"]))
    if not segments:
        return a, min(b, a + hard)
    # התחלה: תחילת המשפט שבו הנקודה נמצאת (או שמתחיל ממש אחריה)
    starts = [s for s in _speech_starts(segments) if s <= a + 1.5]
    if starts and a - starts[-1] < 8:
        a = max(0.0, starts[-1] - 0.3)
    pauses = _pauses(segments)
    window = 12 if c["kind"] == "short" else 90
    after = [p for p in pauses if b - 0.5 <= p <= b + window and p - a <= hard]
    if after:
        b = after[0]
    else:  # אין הפסקה קרובה אחרי – לוקחים את סוף המשפט האחרון לפני
        before = [p for p in pauses if a + lo <= p <= min(b, a + hard)]
        b = before[-1] if before else min(b, a + hard)
    if b - a > hard:
        fit = [p for p in pauses if a + lo <= p <= a + hard]
        b = fit[-1] if fit else a + hard
    return a, min(total, b + 0.6)  # עוד חצי שנייה כדי לא לחתוך את ההברה האחרונה


def validate(clips: list[dict], total: float, cfg: dict, segments: list[dict] | None = None) -> list[dict]:
    h = cfg["highlights"]
    good = []
    for c in clips:
        if c["kind"] == "short":
            lo, hi = h["short_min_sec"], h["short_max_sec"]
            hard = hi                       # שורטס – מגבלה אמיתית של יוטיוב/ההגדרה
        else:
            lo, hi = h["long_min_sec"], h["long_max_sec"]
            hard = hi * 1.5                 # סרטון ארוך – עדיף קצת יותר ארוך מאשר לחתוך נושא באמצע
        a, b = _snap(c, segments or [], total, lo, hi, hard)
        if b - a < lo * 0.8:
            log.debug("מדלג על קליפ קצר מדי: %s", c["title"])
            continue
        c["start_sec"], c["end_sec"] = round(a, 2), round(b, 2)
        good.append(c)
    return good


class ClaudeUnavailable(RuntimeError):
    """אין קרדיט / המפתח לא תקין – לא בוחרים קליפים "עיוורים", מחכים שיסדרו."""


def account_problem(e: Exception) -> str | None:
    """מחזיר הסבר בעברית אם השגיאה היא בעיה בחשבון Claude (ולא תקלה רגעית)."""
    msg = str(e).lower()
    if "credit balance" in msg or "billing" in msg:
        return "נגמר הקרדיט בחשבון Claude"
    if "authentication_error" in msg or "invalid x-api-key" in msg or "401" in msg[:40]:
        return "מפתח ה-Claude לא תקין"
    return None


def select_highlights(video: Path, folder: Path, segments: list[dict], loud: list[float],
                      meta: dict, streamer: str, total: float, cfg: dict) -> list[dict]:
    chat = chat_rate(folder / "chat.jsonl", meta.get("started_at", 0), int(total) + 1)
    hype = hype_curve(chat, loud)
    clips: list[dict] = []
    if cfg["highlights"].get("use_claude", True) and segments:
        try:
            text = condensed_transcript(segments, hype)
            clips = pick_with_claude(text, streamer, meta.get("stream_title", ""), total, cfg)
            log.info("Claude בחר %d קליפים", len(clips))
        except Exception as e:  # noqa: BLE001
            why = account_problem(e)
            if why:
                raise ClaudeUnavailable(why) from e
            log.warning("בחירה עם Claude נכשלה (%s) – עובר לבחירה לפי הייפ", e)
    if not clips:
        clips = pick_heuristic(hype, streamer, cfg)
    return validate(clips, total, cfg, segments)
