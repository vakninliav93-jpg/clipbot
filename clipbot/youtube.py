"""העלאה לערוץ היוטיוב שלך דרך YouTube Data API v3."""
from __future__ import annotations

import json
import logging
import time
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("clipbot.youtube")
SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube"]


def get_service(cfg: dict):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    ycfg = cfg["youtube"]
    token = Path(ycfg["token_file"])
    creds = Credentials.from_authorized_user_file(str(token), SCOPES) if token.exists() else None
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    if not creds or not creds.valid:
        flow = InstalledAppFlow.from_client_secrets_file(ycfg["client_secrets_file"], SCOPES)
        creds = flow.run_local_server(port=0)  # נפתח דפדפן להתחברות לחשבון גוגל
    token.write_text(creds.to_json(), encoding="utf-8")
    return build("youtube", "v3", credentials=creds)


_quota_lock = threading.Lock()


def _yt_day() -> str:
    """המכסה של יוטיוב מתאפסת בחצות לפי שעון קליפורניה (בערך 10:00 בבוקר בישראל)."""
    try:
        from zoneinfo import ZoneInfo
        return str(datetime.now(ZoneInfo("America/Los_Angeles")).date())
    except Exception:  # noqa: BLE001  (ב-Windows בלי tzdata)
        return str((datetime.now(timezone.utc) - timedelta(hours=8)).date())


def _safe_tags(tags: list[str]) -> list[str]:
    """יוטיוב דוחה את כל הסרטון אם התגיות ארוכות מדי (500 תווים ביחד) או עם < >."""
    out, total = [], 0
    for t in tags:
        t = _clean(t).strip()[:60]
        if not t:
            continue
        cost = len(t) + (2 if " " in t else 0) + 1
        if total + cost > 450:
            break
        out.append(t)
        total += cost
    return out


class DailyQuota:
    """סופר העלאות ביום כדי לא לחרוג ממכסת ה-API. בטוח גם כשכמה העלאות רצות במקביל."""

    def __init__(self, path: Path, limit: int):
        self.path, self.limit = path, limit

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def remaining(self) -> int:
        with _quota_lock:
            return self.limit - self._read().get(_yt_day(), 0)

    def add(self) -> None:
        with _quota_lock:
            data = self._read()
            k = _yt_day()
            data = {d: v for d, v in data.items() if d >= str(date.today() - timedelta(days=7))}
            data[k] = data.get(k, 0) + 1
            self.path.write_text(json.dumps(data))


# ---------- תזמון פרסום לשעות שהכי הרבה ישראלים צופים ----------

SLOTS = {"short": [12, 15, 17, 19, 21, 22], "long": [16, 18, 20]}   # שעון ישראל
SCHEDULE_FILE = Path(__file__).resolve().parent.parent / "data" / "schedule.json"
_sched_lock = threading.Lock()


def _il_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("Asia/Jerusalem")
    except Exception:  # noqa: BLE001
        return timezone(timedelta(hours=2))


def next_slot(kind: str, now: datetime | None = None) -> datetime | None:
    """הזמן הפנוי הבא לפרסום (שעה עגולה בשעות השיא, לא שני סרטונים מאותו סוג באותה שעה).
    None = לפרסם עכשיו (יש שעת שיא ממש עכשיו, או שהתור מלא ליותר מיממה)."""
    tz = _il_tz()
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    with _sched_lock:
        try:
            used = json.loads(SCHEDULE_FILE.read_text())
        except (OSError, ValueError):
            used = []
        used = [u for u in used if u >= (now - timedelta(days=2)).isoformat()]
        taken = {u for u in used}
        hours = SLOTS.get(kind, SLOTS["short"])
        for day in range(2):
            d = (now + timedelta(days=day)).date()
            for h in hours:
                slot = datetime(d.year, d.month, d.day, h, 0, tzinfo=tz)
                if slot < now - timedelta(minutes=30) or slot.isoformat() in taken:
                    continue
                if slot - now > timedelta(hours=26):
                    return None
                used.append(slot.isoformat())
                SCHEDULE_FILE.parent.mkdir(exist_ok=True)
                SCHEDULE_FILE.write_text(json.dumps(sorted(used)))
                return None if slot - now < timedelta(minutes=20) else slot
    return None


def _clean(text: str) -> str:
    return text.replace("<", "").replace(">", "")


def upload(service, video: Path, title: str, description: str, tags: list[str],
           thumbnail: Path | None, cfg: dict, kind: str = "short") -> str:
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    ycfg = cfg["youtube"]
    body = {
        "snippet": {"title": _clean(title)[:100], "description": _clean(description)[:4900],
                    "tags": _safe_tags(tags), "categoryId": ycfg.get("category_id", "20"),
                    "defaultLanguage": "he", "defaultAudioLanguage": "he"},
        "status": {"privacyStatus": ycfg.get("privacy", "private"),
                   "selfDeclaredMadeForKids": False},
    }
    when = None
    if body["status"]["privacyStatus"] == "public" and ycfg.get("schedule", True):
        when = next_slot(kind)
        if when:  # עולה עכשיו כפרטי ויוטיוב מפרסם אותו לבד בשעת השיא
            body["status"]["privacyStatus"] = "private"
            body["status"]["publishAt"] = when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    media = MediaFileUpload(str(video), chunksize=8 * 1024 * 1024, resumable=True,
                            mimetype="video/mp4")
    req = service.videos().insert(part="snippet,status", body=body, media_body=media)
    resp, retries = None, 0
    while resp is None:
        try:
            status, resp = req.next_chunk()
            if status:
                log.info("  מעלה... %d%%", int(status.progress() * 100))
        except HttpError as e:
            if e.resp.status in (500, 502, 503, 504) and retries < 5:
                retries += 1
                time.sleep(2 ** retries)
                continue
            raise
        except (OSError, TimeoutError) as e:   # האינטרנט נפל לרגע – ממשיכים מאיפה שעצרנו, לא מההתחלה
            if retries >= 8:
                raise
            retries += 1
            log.info("  📶 ההעלאה נקטעה (%s) – ממשיך מאיפה שעצרתי בעוד %d שניות", str(e)[:60], 5 * retries)
            time.sleep(5 * retries)
    vid = resp["id"]
    log.info("✅ הועלה: https://youtu.be/%s%s", vid,
             f" (יתפרסם אוטומטית ב-{when.strftime('%d/%m %H:%M')} – שעת שיא)" if when else "")
    if thumbnail and thumbnail.exists():
        try:
            push_thumbnail(service, vid, thumbnail)
        except Exception as e:  # noqa: BLE001
            last_thumb_error[vid] = thumb_problem(e)
            log.warning("🖼️ הטאמבנייל לא עלה ליוטיוב: %s (ננסה שוב אוטומטית)", last_thumb_error[vid])
    return vid


last_thumb_error: dict[str, str] = {}


def thumb_problem(e: Exception) -> str:
    msg = str(e)
    if "403" in msg or "forbidden" in msg.lower() or "permission" in msg.lower():
        return ("יוטיוב לא מאפשר טאמבנייל מותאם – צריך לאמת את הערוץ בטלפון (פעם אחת): "
                "https://www.youtube.com/verify")
    if "429" in msg or "uploadRateLimitExceeded" in msg:
        return "יותר מדי טאמבניילים בזמן קצר – יוטיוב ביקש לחכות"
    return msg[:150]


def push_thumbnail(service, video_id: str, thumbnail: Path) -> None:
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload
    for attempt in range(3):
        try:
            service.thumbnails().set(videoId=video_id, media_body=MediaFileUpload(
                str(thumbnail), mimetype="image/jpeg")).execute()
            last_thumb_error.pop(video_id, None)
            return
        except HttpError as e:
            if e.resp.status in (500, 502, 503, 504) and attempt < 2:
                time.sleep(3 * (attempt + 1))
                continue
            raise


def update_meta(cfg: dict, video_id: str, title: str, description: str, tags: list[str]) -> None:
    """משנה כותרת/תיאור/תגיות של סרטון שכבר ביוטיוב (שומר את שאר הפרטים כמו שהם)."""
    service = get_service(cfg)
    items = service.videos().list(part="snippet", id=video_id).execute().get("items", [])
    if not items:
        raise RuntimeError("הסרטון לא נמצא ביוטיוב (נמחק שם?)")
    sn = items[0]["snippet"]
    body = {"id": video_id, "snippet": {
        "title": _clean(title)[:100], "description": _clean(description)[:4900], "tags": _safe_tags(tags),
        "categoryId": sn.get("categoryId", cfg["youtube"].get("category_id", "20")),
        **{k: sn[k] for k in ("defaultLanguage", "defaultAudioLanguage") if k in sn}}}
    service.videos().update(part="snippet", body=body).execute()


def set_thumbnail(cfg: dict, video_id: str, thumbnail: Path) -> None:
    """מחליף את הטאמבנייל של סרטון שכבר עלה ליוטיוב."""
    push_thumbnail(get_service(cfg), video_id, thumbnail)
    log.info("🖼️ הטאמבנייל ביוטיוב עודכן (https://youtu.be/%s)", video_id)
