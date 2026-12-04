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


def _clean(text: str) -> str:
    return text.replace("<", "").replace(">", "")


def upload(service, video: Path, title: str, description: str, tags: list[str],
           thumbnail: Path | None, cfg: dict) -> str:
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
    vid = resp["id"]
    log.info("✅ הועלה: https://youtu.be/%s", vid)
    if thumbnail and thumbnail.exists():
        try:
            service.thumbnails().set(videoId=vid, media_body=MediaFileUpload(str(thumbnail))).execute()
        except HttpError as e:
            log.warning("העלאת טאמבנייל נכשלה (צריך ערוץ מאומת בטלפון): %s", e)
    return vid


def set_thumbnail(cfg: dict, video_id: str, thumbnail: Path) -> None:
    """מחליף את הטאמבנייל של סרטון שכבר עלה ליוטיוב."""
    from googleapiclient.http import MediaFileUpload
    service = get_service(cfg)
    service.thumbnails().set(videoId=video_id, media_body=MediaFileUpload(str(thumbnail))).execute()
    log.info("🖼️ הטאמבנייל ביוטיוב עודכן (https://youtu.be/%s)", video_id)
