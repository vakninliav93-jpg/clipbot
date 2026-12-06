"""זיהוי הרגעים הטובים בלייב.

שלב 1 – אותות: קצב הודעות בצ'אט + עוצמת קול לכל שנייה => "ציון הייפ".
שלב 2 – Claude קורא את התמלול (עם ציוני ההייפ) ובוחר קטעים: נושאים מעניינים,
          משחק חדש, רגעים מצחיקים. מחזיר גם כותרת, תיאור, תגיות וטקסט לטאמבנייל.
אם אין Claude (או use_claude=false) – בחירה לפי שיאי הייפ בלבד.
"""
from __future__ import annotations

import base64
import io
import json
import logging
import re
import statistics
import subprocess
import tempfile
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
                    "activity": {"type": "string"},
                    "score": {"type": "integer"},
                    "teaser": {"type": "array", "items": {
                        "type": "object",
                        "properties": {"start_sec": {"type": "number"}, "end_sec": {"type": "number"}},
                        "required": ["start_sec", "end_sec"], "additionalProperties": False}},
                },
                "required": ["kind", "start_sec", "end_sec", "title", "description",
                             "tags", "thumbnail_text", "why", "activity", "score", "teaser"],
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
- **שורטס – קצר וחד:** רק הרגע עצמו, בלי שום דבר מסביב. start_sec 1–3 שניות לפני האקשן (לא דקה של הקדמה),
  end_sec 1–3 שניות אחרי הפאנץ'/שיא התגובה – ברגע שהחלק המעניין נגמר, הקליף נגמר. בלי דיבור על נושא אחר,
  בלי "אוקיי אז מה עכשיו", בלי מעבר לנושא הבא. אורך אידיאלי 15–40 שניות. אם הרגע לוקח 20 שניות – הקליף 20 שניות.
- **סרטונים ארוכים – לא לחתוך באמצע:** end_sec חייב להיות רק אחרי שהרגע נגמר לגמרי –
  הסטרימר סיים את המשפט/הסיפור/הוויכוח, והתגובה נרגעה. אם הוא צופה בסרטון, כתבה או קליפ ומגיב –
  הקליף נגמר רק כשהסרטון/הכתבה נגמרו והוא סיים להגיב עליהם. אם המשחק/הסיבוב/האתגר עוד ממשיך – ממשיכים
  עד הסוף שלו. עדיף לסיים כמה שניות מאוחר מדי מאשר שנייה אחת מוקדם מדי.
- הכותרת, הטקסט לטאמבנייל והתיאור חייבים לתאר את מה שקורה **בתוך הקטע הזה בלבד** – לא נושא אחר מהלייב,
  לא כותרת הלייב, ולא משהו שקרה לפני או אחרי. אם לא בטוח מה קורה בקטע – תאר את מה שנאמר בו.
- start_sec: בסרטון ארוך – כמה שניות לפני שהנושא מתחיל, כדי שהצופה יבין מה קורה. בשורטס – ממש לפני האקשן.
- העדף קטעים עם הייפ גבוה, אבל גם נושאים מעניינים עם הייפ נמוך יכולים להיות טובים לסרטון ארוך.
- אל תבחר: המתנות, "אני כבר חוזר", קריאת דונציות שגרתית, פרסומות, קטעים חופפים.
- זה יכול להיות סאבתון 24/7: אם הסטרימר ישן, AFK או שיש רק מוזיקה/שקט – אל תבחר מהקטעים האלה.
  עדיף להחזיר מעט קליפים טובים (או אף אחד) מאשר קליפים משעממים.

**תבין מה באמת קורה בלייב:** מצורפות תמונות מהמסך לאורך הלייב (עם הזמן של כל אחת).
תסתכל עליהן כדי לדעת מה הסטרימר עושה בכל חלק – משחק (איזה? GTA, FIFA...), צופה בסרטון/כתבה/טיקטוק,
מדבר עם הצ'אט, שיחה עם חבר, קזינו, בישול וכו'. כתוב את זה ב-activity (למשל "משחק GTA 6 – בורח מהמשטרה").

**ציון (score, 1–10) – תהיה קשוח, כמו עורך שמחליט מה עולה לערוץ:**
10 = ויראלי, כולם ישתפו. 8–9 = מצחיק/מטורף/דרמטי באמת, הייתי צופה עד הסוף. 7 = טוב ומעניין.
5–6 = בסדר, אבל לא מיוחד. 1–4 = משעמם, שגרתי, "מילוי זמן".
רק קטעים עם 7 ומעלה ייצאו לערוץ, אז אל תנפח ציונים. אם בלייב הזה אין שום דבר מעניין באמת – החזר רשימה ריקה.
שאל את עצמך: "האם מישהו שלא מכיר את הסטרימר היה לוחץ על זה וצופה עד הסוף?"

**teaser (רק לסרטונים ארוכים):** 3–4 רגעים מתוך הקליף לתקציר בתחילת הסרטון – הפאנצ'ים הכי חזקים:
צעקה, צחוק מטורף, משפט מצחיק, רגע ההלם. כל רגע 3–6 שניות, משפט שלם ומובן בלי הקשר (לא חצי מילה),
מסודרים לפי הזמן ומפוזרים לאורך הקליף. התקציר צריך לגרום לצופה להגיד "וואו, אני חייב לראות את זה".
לשורטס – רשימה ריקה.

כותרות: בעברית, קצרות (עד 70 תווים), מסקרנות, בסגנון יוטיוב ישראלי – בלי קליקבייט שקרי. אפשר אימוג'י אחד.
thumbnail_text: 2–4 מילים בלבד, חזק ובולט (למשל "הוא לא האמין!").
description: 2–3 משפטים על מה קורה בקטע.
tags: 5–12 תגיות רלוונטיות (שם הסטרימר, שם המשחק, נושא)."""


def _jpeg_b64(img, max_side: int) -> str:
    img = img.convert("RGB")
    img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=72)
    return base64.b64encode(buf.getvalue()).decode()


def grab_frames(video: Path, times: list[float], max_side: int = 512) -> list[tuple[float, str]]:
    """[(זמן, תמונה כ-base64)] – לשלוח ל-Claude כדי שיראה מה קורה על המסך."""
    from PIL import Image
    out = []
    with tempfile.TemporaryDirectory() as td:
        for i, t in enumerate(times):
            f = Path(td) / f"{i}.jpg"
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{max(0.0, t):.1f}", "-i", str(video),
                            "-frames:v", "1", "-q:v", "4", str(f)], check=False)
            if f.exists():
                try:
                    out.append((t, _jpeg_b64(Image.open(f), max_side)))
                except OSError:
                    pass
    return out


def _images(frames: list[tuple[float, str]], label: str = "תמונה מהמסך") -> list[dict]:
    content = []
    for t, b in frames:
        content.append({"type": "text", "text": f"{label} – {_fmt(t)} ({int(t)}s):"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b}})
    return content


def _ask(cfg: dict, system: str, content: list, schema: dict, effort: str = "medium",
         max_tokens: int = 16000) -> dict:
    import anthropic
    # stream: בקשות ארוכות (הרבה תמלול + תמונות) חייבות להיות בסטרימינג, אחרת הספרייה מסרבת
    with anthropic.Anthropic().beta.messages.stream(
        model=cfg["highlights"].get("claude_model", "claude-opus-5-5"),
        max_tokens=max_tokens,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        thinking={"type": "adaptive"},
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        system=system,
        messages=[{"role": "user", "content": content}],
    ) as stream:
        resp = stream.get_final_message()
    if resp.stop_reason in ("refusal", "max_tokens"):
        raise RuntimeError(f"Claude stop_reason={resp.stop_reason}")
    return json.loads(next(b.text for b in resp.content if b.type == "text"))


def comp_mode(cfg: dict) -> bool:
    return cfg.get("editing", {}).get("long_mode", "compilation") in ("compilation", "both")


def caps(cfg: dict, total_sec: float) -> tuple[int, int]:
    """המספרים בהגדרות הם "לכל שעתיים לייב". חלק קצר יותר (למשל 45 דק') מקבל פחות בהתאם –
    כך שקיצור החלקים מביא קליפים מהר יותר, אבל לא יותר קליפים חלשים."""
    h = cfg["highlights"]
    f = min(1.0, max(total_sec, 1) / 7200)
    n_long = max(1, round(h["max_long_clips"] * f)) if h["max_long_clips"] else 0
    if cfg.get("editing", {}).get("long_mode", "compilation") == "compilation":
        n_long = 0   # הסרטונים הארוכים נבנים מהרגעים הקצרים (compilation.py) – לא קטע רציף
    n_short = max(1, round(h["max_shorts"] * f)) if h["max_shorts"] else 0
    return n_long, n_short


def pick_with_claude(transcript_text: str, streamer: str, stream_title: str,
                     total_sec: float, cfg: dict, frames: list | None = None) -> list[dict]:
    h = cfg["highlights"]
    n_long, n_short = caps(cfg, total_sec)
    extra = ""
    if comp_mode(cfg) and n_short:
        n_short *= 2
        extra = ("הסרטונים הארוכים בערוץ בנויים מרגעים קצרים ברצף – אז תבחר כאן את כל הרגעים הטובים (ציון 7+) כשורטס. "
                 "הכי טובים יעלו כשורט, וכל השאר ייכנסו לסרטון 'הרגעים הכי מטורפים'.\n")
    user = (
        f"סטרימר: {streamer}\nכותרת הלייב: {stream_title or 'לא ידוע'}\n"
        f"אורך הלייב: {int(total_sec)} שניות\n\n"
        f"בחר עד {n_long} סרטונים ארוכים "
        f"({h['long_min_sec']}–{min(h['long_max_sec'], int(total_sec * 0.6))} שניות) "
        f"ועד {n_short} שורטס ({h['short_min_sec']}–{h['short_max_sec']} שניות).\n"
        "start_sec/end_sec בשניות מתחילת הלייב.\n" + extra + "\n"
        f"<transcript>\n{transcript_text}\n</transcript>"
    )
    try:
        from .learning import lessons
        learned = lessons(streamer)
    except Exception:  # noqa: BLE001
        learned = ""
    if learned:
        user = learned + "\n\n" + user
    content = _images(frames or []) + [{"type": "text", "text": user}]
    return _ask(cfg, SYSTEM_PROMPT, content, CLIP_SCHEMA, effort="high", max_tokens=32000)["clips"]


# ---------- בדיקה שנייה: "עורך ראשי" עובר על כל קליף לפני שהוא יוצא ----------

REVIEW_SCHEMA = {
    "type": "object",
    "properties": {"reviews": {"type": "array", "items": {
        "type": "object",
        "properties": {"index": {"type": "integer"}, "keep": {"type": "boolean"},
                       "score": {"type": "integer"}, "reason": {"type": "string"},
                       "what_happens": {"type": "string"}, "title": {"type": "string"},
                       "thumbnail_text": {"type": "string"}, "description": {"type": "string"},
                       "cut_start": {"type": "number"}, "cut_end": {"type": "number"},
                       "teaser": {"type": "array", "items": {
                           "type": "object",
                           "properties": {"start": {"type": "number"}, "end": {"type": "number"}},
                           "required": ["start", "end"], "additionalProperties": False}}},
        "required": ["index", "keep", "score", "reason", "what_happens", "title", "thumbnail_text",
                     "description", "cut_start", "cut_end", "teaser"], "additionalProperties": False}}},
    "required": ["reviews"], "additionalProperties": False,
}

REVIEW_PROMPT = """אתה העורך הראשי של ערוץ קליפים ביוטיוב של סטרימרים ישראלים. עורך אחר הציע קליפים מלייב,
ואתה מחליט מה באמת עולה לערוץ. לכל קליף מצורפים: מה שנאמר בו (תמלול מלא) ותמונות מהמסך מתוכו.
תבדוק לכל קליף:
- האם יש בו באמת משהו מעניין/מצחיק/דרמטי – או שזה סתם דיבור, המתנה, מסך טעינה, AFK, קריאת דונציות?
- האם התמונות מתאימות למה שכתוב (למשל באמת רואים GTA / כתבה / את מה שמתואר)?
- האם הוא עובד לבד, בלי הקשר, ויש לו התחלה וסוף?
תן ציון 1–10 (קשוח: 7 = טוב ומעניין, 8–9 = מצוין, 10 = ויראלי) ו-keep=true רק אם היית מעלה אותו לערוץ שלך.
עדיף ערוץ עם מעט קליפים מעולים מאשר הרבה בינוניים. reason – משפט קצר בעברית.

**הכי חשוב – כותרת וטקסט שתואמים בדיוק למה שקורה בקליף:**
העורך הקודם ראה רק סיכום של כל הלייב, ולפעמים כתב כותרת על משהו שלא קורה בקליף הזה
(למשל משחק אחר, נושא מכותרת הלייב, או משהו שקרה לפני/אחרי). אתה רואה את הקליף עצמו.
- what_happens: תאר בעובדות מה באמת קורה בקליף לפי התמלול והתמונות (מה הוא עושה, על מה מדברים, מה הרגע החזק).
- title: כתוב מחדש (או השאר אם היא מדויקת) כותרת שמתארת רק את מה שקורה בקליף. מסקרנת, עד 70 תווים,
  בעברית, אפשר אימוג'י אחד. אסור להמציא, אסור להבטיח משהו שלא קורה, ואל תשתמש בכותרת הלייב
  אם היא לא קשורה לקליף.
- thumbnail_text: 2–4 מילים שמתאימות לרגע החזק בקליף (לא סתם "מטורף!" כללי אם יש משהו ספציפי).
- description: 2–3 משפטים מדויקים על מה שקורה בקליף.

**חיתוך מדויק (cut_start, cut_end – בשניות מתחילת הקליף, לפי ה-[Ns] בתמלול):**
- בשורט: איפה הרגע המעניין באמת מתחיל ואיפה הוא נגמר. מתחילים 1–2 שניות לפני האקשן,
  ומסיימים מיד אחרי הפאנץ'/שיא התגובה. כל מה שלא קשור לרגע (הקדמה ארוכה, דיבור על נושא אחר אחרי,
  מעבר לנושא הבא) – בחוץ. שורט טוב הוא 15–40 שניות.
- בסרטון ארוך: רק אם יש בהתחלה או בסוף חלק משעמם/לא קשור – תחתוך אותו. אחרת cut_start=0 ו-cut_end=אורך הקליף.
- אף פעם לא באמצע משפט.

**teaser (רק לסרטון ארוך; בשורט – ריק):** 3–4 רגעים לתקציר בתחילת הסרטון (start/end בשניות מתחילת הקליף).
זה ה"הוק" – מה שגורם לצופה להישאר. רק רגעי שיא אמיתיים: צעקה, צחוק מתגלגל, משפט מצחיק/מזעזע,
הרגע שבו משהו מטורף קורה, תגובה חזקה לצ'אט. כל רגע 3–5 שניות, משפט שלם שמובן לבד, בלי לספויל את הסוף.
אסור: משפטי מעבר, "אוקיי", הסברים, שקט, קריאת שמות, רגעים רגילים. אם אין רגע חזק – פחות רגעים, לא רגעים חלשים."""


def review_with_claude(clips: list[dict], segments: list[dict], video: Path, streamer: str,
                       cfg: dict) -> list[dict]:
    if not clips:
        return clips
    content: list = []
    for i, c in enumerate(clips):
        a, b = c["start_sec"], c["end_sec"]
        rows = [f"[{int(s['start'] - a)}s] {s['text']}" for s in segments if s["end"] > a and s["start"] < b]
        text = "\n".join(rows)
        if len(text) > 14000:  # סרטון ארוך מאוד – דוגמים שורות מכל החלקים (לא רק התחלה וסוף)
            step = len(text) / 14000
            text = "\n".join(rows[int(k * step)] for k in range(int(len(rows) / step)))
        content.append({"type": "text", "text":
                        f"\n=== קליף {i} ({'שורט' if c['kind'] == 'short' else 'סרטון ארוך'}, "
                        f"{int(b - a)} שניות) ===\nכותרת שהוצעה: {c['title']}\n"
                        f"טקסט לטאמבנייל שהוצע: {c.get('thumbnail_text', '')}\nמה קורה (לפי העורך הקודם): "
                        f"{c.get('activity', '')}\nלמה נבחר: {c.get('why', '')}\nתמלול:\n{text or '(אין דיבור)'}"})
        n = 3 if c["kind"] == "short" else max(4, min(8, int((b - a) / 120)))
        content += _images(grab_frames(video, [a + (b - a) * (k + 0.5) / n for k in range(n)], 384),
                           label=f"קליף {i}")
    content.append({"type": "text", "text": f"הסטרימר: {streamer}. תבדוק את כל {len(clips)} הקליפים."})
    reviews = {r["index"]: r for r in _ask(cfg, REVIEW_PROMPT, content, REVIEW_SCHEMA)["reviews"]}
    min_score = cfg["highlights"].get("min_score", 7)
    kept = []
    for i, c in enumerate(clips):
        r = reviews.get(i)
        if r is None:
            kept.append(c)
            continue
        c["score"] = min(int(c.get("score", 10)), int(r["score"]))
        if r.get("title", "").strip() and r["title"].strip() != c["title"]:
            log.info("✏️ תיקנתי כותרת כדי שתתאים לקליף: \"%s\" ← \"%s\"", c["title"], r["title"].strip())
            c["title"] = r["title"].strip()[:100]
        for k in ("thumbnail_text", "description"):
            if r.get(k, "").strip():
                c[k] = r[k].strip()
        if r.get("what_happens", "").strip():
            c["activity"] = r["what_happens"].strip()
        _apply_cut(c, r, cfg, segments)
        if c["kind"] == "long" and r.get("teaser"):
            a0 = float(c["start_sec"])
            c["teaser"] = [{"start_sec": a0 + float(t["start"]), "end_sec": a0 + float(t["end"])}
                           for t in r["teaser"] if float(t["end"]) > float(t["start"])]
        if r["keep"] and c["score"] >= min_score:
            kept.append(c)
        else:
            log.info("🗑️ ויתרתי על \"%s\" (ציון %d): %s", c["title"], c["score"], r["reason"])
    return kept


def _apply_cut(c: dict, r: dict, cfg: dict, segments: list[dict]) -> None:
    """הבודק סימן איפה הרגע באמת מתחיל ונגמר – מקצרים (אף פעם לא מאריכים), ומיישרים לסוף משפט."""
    h = cfg["highlights"]
    a, b = float(c["start_sec"]), float(c["end_sec"])
    na = a + max(0.0, float(r.get("cut_start", 0)))
    nb = a + float(r.get("cut_end", b - a) or (b - a))
    nb = min(b, nb)
    lo = h["short_min_sec"] if c["kind"] == "short" else h["long_min_sec"]
    if nb - na < lo * 0.8 or (na - a < 1 and b - nb < 1):
        return
    hi = h["short_max_sec"] if c["kind"] == "short" else h["long_max_sec"] * 1.5
    na2, nb2 = _snap({**c, "start_sec": na, "end_sec": nb}, segments, b, lo, hi, hi, tight=True)
    na2, nb2 = max(a, na2), min(b, nb2)
    if nb2 - na2 >= lo * 0.8:
        log.info("✂️ קיצרתי את \"%s\": %.0f→%.0f שניות (רק החלק המעניין)", c["title"], b - a, nb2 - na2)
        c["start_sec"], c["end_sec"] = round(na2, 2), round(nb2, 2)


# ---------- בחירה בלי AI ----------

def pick_heuristic(hype: list[float], streamer: str, cfg: dict) -> list[dict]:
    h = cfg["highlights"]
    total = len(hype)
    clips = []
    n_long, n_short = caps(cfg, len(hype))
    for p in find_peaks(hype, n_short, min_gap=90):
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
            if len(chosen) >= n_long:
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


def _snap(c: dict, segments: list[dict], total: float, lo: float, hi: float, hard: float,
          tight: bool = False) -> tuple:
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
    # שורט: מסיימים בסוף המשפט הקרוב (עד 4 שנ' אחרי) – לא ממשיכים לדבר על דברים אחרים
    window = (2.5 if tight else 4) if c["kind"] == "short" else (20 if tight else 90)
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
    h = cfg["highlights"]
    if not segments and h.get("use_claude", True):
        # אין דיבור בכלל = הסטרימר לא שם (NO SIGNAL / AFK / מסך המתנה). לא בוחרים "עיוור" לפי הצ'אט.
        log.info("🔇 אין דיבור בקטע הזה – כנראה שהסטרימר לא שם. לא יוצרים ממנו קליפים.")
        return []
    if h.get("use_claude", True):
        try:
            text = condensed_transcript(segments, hype)
            # תמונות מהמסך לאורך הלייב (בערך כל 8 דקות, עד 16) – כדי לדעת מה הוא עושה
            n = int(max(4, min(16, total / 480)))
            frames = grab_frames(video, [total * (k + 0.5) / n for k in range(n)])
            clips = pick_with_claude(text, streamer, meta.get("stream_title", ""), total, cfg, frames)
            min_score = h.get("min_score", 7)
            for c in clips:
                if int(c.get("score", 10)) < min_score:
                    log.info("🗑️ לא מספיק מעניין (ציון %s): %s", c.get("score"), c["title"])
            clips = [c for c in clips if int(c.get("score", 10)) >= min_score]
            clips = drop_static(validate(clips, total, cfg, segments), video)
            log.info("Claude מצא %d קטעים מעניינים – עובר עליהם שוב לבדוק שהם באמת שווים", len(clips))
            try:
                clips = review_with_claude(clips, segments, video, streamer, cfg)
            except Exception as e:  # noqa: BLE001
                if account_problem(e):
                    raise
                log.warning("הבדיקה השנייה נכשלה (%s) – ממשיך עם מה שנבחר", e)
            for c in clips:
                c["teaser"] = pick_teaser(c, segments, hype, c.get("teaser") or [])
            if comp_mode(cfg):   # הכי טובים → שורטס; השאר → רק לסרטון הרגעים
                _, n_short = caps(cfg, total)
                shorts = sorted((c for c in clips if c["kind"] == "short"),
                                key=lambda c: int(c.get("score", 7)), reverse=True)
                for c in shorts[n_short:]:
                    c["kind"] = "moment"
                if shorts[n_short:]:
                    log.info("🎞️ %d רגעים טובים נוספים נשמרו לסרטון הרגעים", len(shorts[n_short:]))
            try:   # שיווק: 6 כותרות לכל קליף → הכי טובה (+ חלופות למבחן A/B), hook, תגיות, תגובה
                from .packaging import package_clips
                package_clips(clips, segments, streamer, cfg, slug=meta.get("slug") or folder.name.rsplit("_", 2)[0])
            except Exception as e:  # noqa: BLE001
                if account_problem(e):
                    raise
                log.warning("שיווק הכותרות נכשל (%s) – ממשיך עם הכותרות הקיימות", e)
            return clips      # גם רשימה ריקה = "לא היה פה שום דבר שווה" (לא ממלאים בכוח)
        except Exception as e:  # noqa: BLE001
            why = account_problem(e)
            if why:
                raise ClaudeUnavailable(why) from e
            # לא בוחרים "עיוור" לפי צ'אט/ווליום – זה הביא קטעים בלי הסטרימר (NO SIGNAL וכו').
            # מחכים ומנסים שוב עם Claude.
            raise RetryLater(f"Claude לא הצליח לבחור קליפים ({str(e)[:120]})") from e
    clips = validate(pick_heuristic(hype, streamer, cfg), total, cfg, segments)
    for c in clips:
        c["heuristic"] = True   # נבחר בלי AI – לא עולה ליוטיוב בלי אישור ידני
    return drop_static(clips, video)


class RetryLater(RuntimeError):
    """תקלה רגעית בבחירה – מחזירים לתור ומנסים שוב עוד מעט (לא בוחרים בלי AI)."""


def _is_static(video: Path, a: float, b: float) -> bool:
    """מסך קפוא/ריק: "NO SIGNAL", "מיד חוזר", מסך שחור, AFK – כמעט אין שום תזוזה לאורך הקטע."""
    import numpy as np
    from PIL import Image
    n = 8
    imgs = []
    with tempfile.TemporaryDirectory() as td:
        for i in range(n):
            t = a + (b - a) * (i + 0.5) / n
            f = Path(td) / f"{i}.jpg"
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", str(video),
                            "-frames:v", "1", "-vf", "scale=160:90", str(f)], check=False)
            if f.exists():
                imgs.append(np.asarray(Image.open(f).convert("L"), dtype=np.float32))
    if len(imgs) < 4:
        return False
    stack = np.stack(imgs)
    diffs = [float(np.mean(np.abs(x - y))) for x, y in zip(imgs, imgs[1:])]
    if sum(d > 2.0 for d in diffs) <= 1:   # כמעט כל הפריימים זהים
        return True
    # NO SIGNAL עם צ'אט/מצלמה קטנה שזזים מעליו: רוב המסך קפוא, רק פינה קטנה זזה
    moving = float(np.mean(stack.std(axis=0) > 8))      # איזה חלק מהמסך באמת זז
    dark = float(np.mean(stack.mean(axis=0) < 30))       # איזה חלק מהמסך שחור
    return moving < 0.10 or (moving < 0.18 and dark > 0.6)


def drop_static(clips: list[dict], video: Path) -> list[dict]:
    out = []
    for c in clips:
        try:
            if _is_static(video, float(c["start_sec"]), float(c["end_sec"])):
                log.info("🚫 ויתרתי על \"%s\": המסך כמעט לא זז (NO SIGNAL / AFK / מסך המתנה)", c["title"])
                continue
        except Exception as e:  # noqa: BLE001
            log.debug("static check: %s", e)
        out.append(c)
    return out


CHAPTER_SCHEMA = {
    "type": "object",
    "properties": {"chapters": {"type": "array", "items": {
        "type": "object", "properties": {"sec": {"type": "number"}, "title": {"type": "string"}},
        "required": ["sec", "title"], "additionalProperties": False}}},
    "required": ["chapters"], "additionalProperties": False,
}


def make_chapters(c: dict, segments: list[dict], cfg: dict, offset: float = 0.0) -> str:
    """פרקים לתיאור ביוטיוב (00:00 פתיח, 01:12 ...). יוטיוב מציג אותם על פס הזמן ואוהב את זה."""
    a, b = c["start_sec"], c["end_sec"]
    if c["kind"] != "long" or b - a < 180:
        return ""
    lines = [f"[{int(s['start'] - a)}s] {s['text']}" for s in segments if a <= s["start"] < b]
    if len(lines) < 10:
        return ""
    text = "\n".join(lines)
    if len(text) > 30000:
        text = text[:30000]
    data = _ask(cfg, "אתה עורך יוטיוב. חלק את הסרטון לפרקים לפי הנושאים שבו.",
                [{"type": "text", "text":
                  f"סרטון: \"{c['title']}\" ({int(b - a)} שניות). בחר 3–7 פרקים: sec = שנייה שבה הנושא מתחיל "
                  "(הראשון ב-0), title = כותרת קצרה ומסקרנת בעברית (2–5 מילים). כל פרק לפחות 30 שניות.\n\n"
                  + text}], CHAPTER_SCHEMA, effort="low", max_tokens=4000)
    ch = sorted((max(0.0, float(x["sec"])), x["title"].strip()) for x in data["chapters"] if x["title"].strip())
    out: list[tuple[float, str]] = [(0.0, "פתיח")] if offset >= 3 else []
    for t, title in ch:
        t = 0.0 if not out and t < 10 else t + offset
        if not out or t - out[-1][0] >= 10:
            out.append((t, title))
    if len(out) < 3 or out[0][0] != 0:
        return ""

    def ts(t):
        t = int(t)
        return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60:02d}:{t % 60:02d}"
    return "\n".join(f"{ts(t)} {title}" for t, title in out)


def _snap_teaser(moments: list[dict], c: dict, segments: list[dict]) -> list[list[float]]:
    """רגעי התקציר: בתוך הקליף, 2.5–6 שניות כל אחד, מתחילים ונגמרים במשפט שלם."""
    if c["kind"] != "long":
        return []
    a0, b0 = c["start_sec"], c["end_sec"]
    starts = _speech_starts(segments)
    pauses = _pauses(segments, gap=0.35)
    out: list[list[float]] = []
    for m in sorted(moments, key=lambda m: m["start_sec"]):
        a, b = float(m["start_sec"]), float(m["end_sec"])
        if not (a0 <= a < b0):
            continue
        near = [s for s in starts if a - 1.5 <= s <= a + 0.5]
        if near:
            a = near[-1] - 0.15
        ends = [p for p in pauses if a + 2.5 <= p <= a + 6.5]
        b = min(ends, key=lambda p: abs(p - b)) + 0.25 if ends else min(max(b, a + 3.0), a + 6.0)
        if all(abs(a - x[0]) > 8 for x in out):
            out.append([round(a, 2), round(min(b, b0), 2)])
    return out[:4]


def punch_window(a0: float, b0: float, hype: list[float], segments: list[dict],
                 length: float = 3.5, exclude: list | None = None) -> list[float] | None:
    """הרגע הכי "חם" בקטע (הכי רועש / הצ'אט הכי מתפוצץ), מיושר למשפט שלם – לתקציר."""
    lo, hi = int(a0) + 2, int(b0) - 2
    if hi - lo < 4:
        return None
    best, p = None, None
    for i in range(lo, min(hi, len(hype))):
        if exclude and any(abs(i - x) < 20 for x in exclude):
            continue
        if best is None or hype[i] > best:
            best, p = hype[i], i
    if p is None:
        return None
    starts = [s for s in _speech_starts(segments) if p - 4 <= s <= p]
    a = (starts[-1] - 0.15) if starts else p - 1.5
    a = max(a0, a)
    ends = [q for q in _pauses(segments, gap=0.35) if max(a + 2.5, p + 1) <= q <= a + 6]
    b = (ends[0] + 0.25) if ends else max(a + length, p + 1.5)   # השיא תמיד בפנים
    return [round(a, 2), round(min(b, b0), 2)]


def _heat(t: list[float], hype: list[float]) -> float:
    w = hype[int(t[0]):int(t[1]) + 1]
    return max(w) if w else -9.0


def pick_teaser(c: dict, segments: list[dict], hype: list[float], proposed: list) -> list[list[float]]:
    """תקציר חזק: הרגעים ש-Claude הציע, רק אם באמת "חם" בהם (קול/צ'אט). רגע חלש מוחלף בשיא אמיתי.
    מסודר כך שהרגע הכי חזק בסוף – נגמר ב"וואו"."""
    if c["kind"] != "long":
        return []
    a0, b0 = float(c["start_sec"]), float(c["end_sec"])
    moments = _snap_teaser(proposed, c, segments)
    inside = sorted(hype[int(a0):int(b0) + 1]) or [0.0]
    bar = inside[int(len(inside) * 0.75)]           # חם יותר מ-75% מהקליף
    good = [m for m in moments if _heat(m, hype) > bar]
    if len(good) < len(moments):
        log.info("🎬 תקציר: הורדתי %d רגעים חלשים מהתקציר של \"%s\"", len(moments) - len(good), c.get("title", ""))
    while len(good) < 3:
        w = punch_window(a0, b0, hype, segments, exclude=[m[0] for m in good])
        if not w or _heat(w, hype) <= bar:
            break
        good.append(w)
    good = sorted(good, key=lambda m: _heat(m, hype))[-4:]     # הכי חזק בסוף
    return good


def hype_for_folder(cfg: dict, name: str) -> list[float]:
    """עקומת ה"חום" (צ'אט + עוצמת קול) של הקלטה – מהקבצים שנשמרו בעיבוד."""
    work = Path(cfg["paths"]["work"]) / name
    rec = Path(cfg["paths"]["recordings"]) / name
    try:
        loud = json.loads((work / "loudness.json").read_text())
    except (OSError, ValueError):
        return []
    try:
        meta = json.loads((rec / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}
    return hype_curve(chat_rate(rec / "chat.jsonl", meta.get("started_at", 0), len(loud) + 1), loud)
