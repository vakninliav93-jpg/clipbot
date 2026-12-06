"""בדיקת סטטוס לייב ב-Kick והקלטת הצ'אט."""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

log = logging.getLogger("clipbot.kick")


def get_channel_info(slug: str) -> dict | None:
    """מחזיר את פרטי הערוץ מה-API של Kick (או None אם נחסם).

    Kick יושב מאחורי Cloudflare, לכן משתמשים ב-curl_cffi שמתחזה לדפדפן.
    """
    try:
        from curl_cffi import requests as creq

        r = creq.get(f"https://kick.com/api/v2/channels/{slug}", impersonate="chrome", timeout=20)
        if r.status_code == 200:
            return r.json()
        log.debug("Kick API %s -> %s", slug, r.status_code)
    except Exception as e:  # noqa: BLE001
        log.debug("Kick API error for %s: %s", slug, e)
    return None


def is_live(slug: str) -> tuple[bool, dict | None]:
    """True אם הסטרימר בלייב. קודם API, ואם נחסם – בדיקה דרך streamlink."""
    info = get_channel_info(slug)
    if info is not None:
        return bool(info.get("livestream")), info
    try:
        import streamlink

        streams = streamlink.Streamlink().streams(f"https://kick.com/{slug}")
        return bool(streams), None
    except Exception as e:  # noqa: BLE001
        log.debug("streamlink check failed for %s: %s", slug, e)
        return False, None


# מפתחות/שרתים ש-Kick השתמשו בהם לצ'אט (הראשון שעובד נשמר ל-_working_pusher).
# באוקטובר 2026 Kick החליפו את המפתח הישן (32cb...) – לכן קודם שואלים את Kick מה המפתח הנוכחי.
_PUSHER_FALLBACKS = [("34bf7a0ff419a2a775b9", "us2"), ("32cbd69e4b950bf97679", "us2"),
                     ("eb1d5f283081a78b932c", "us2")]
_working_pusher: list[tuple[str, str]] = []
_live_key: dict = {"at": 0.0, "opt": None}


def current_pusher() -> tuple[str, str] | None:
    """שואל את Kick מה מפתח הצ'אט הנוכחי (כמו שהאתר שלהם עושה). נשמר ל-10 דקות."""
    if _live_key["opt"] and time.time() - _live_key["at"] < 600:
        return _live_key["opt"]
    try:
        from curl_cffi import requests as creq
        r = creq.post("https://web.kick.com/api/v1/realtime/connection", impersonate="chrome", timeout=20,
                      json={"client": {"id": "clipbot", "type": "web"},
                            "capabilities": {"accepted_providers": [{"provider": "pusher"}]}})
        if r.status_code == 200:
            d = r.json()
            d = d.get("data", d) if isinstance(d, dict) else {}
            key = d.get("app_key") or (d.get("pusher") or {}).get("app_key")
            cl = d.get("cluster") or (d.get("pusher") or {}).get("cluster") or "us2"
            if key:
                _live_key.update(at=time.time(), opt=(str(key), str(cl)))
                return _live_key["opt"]
        log.debug("Kick realtime -> %s %s", r.status_code, r.text[:200])
    except Exception as e:  # noqa: BLE001
        log.debug("Kick realtime error: %s", e)
    return None


class ChatLogger:
    """מתחבר לצ'אט של Kick (Pusher websocket) וכותב כל הודעה עם חותמת זמן לקובץ JSONL."""

    def __init__(self, chatroom_id: int, out_file: Path, pusher_key: str, cluster: str):
        self.chatroom_id = chatroom_id
        self.out_file = out_file
        # Kick מחליפים מדי פעם את המפתח/השרת של הצ'אט – מנסים כמה אפשרויות ונשארים עם מה שעובד
        self.options = list(dict.fromkeys(_PUSHER_FALLBACKS + [(pusher_key, cluster)]))
        self._refresh_options()
        self.url = self._url(*(_working_pusher[0] if _working_pusher else self.options[0]))
        self._last_warn = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def _url(key: str, cluster: str) -> str:
        return (f"wss://ws-{cluster}.pusher.com/app/{key}"
                "?protocol=7&client=js&version=8.4.0&flash=false")

    def _refresh_options(self) -> bool:
        """מוסיף בראש הרשימה את המפתח העדכני מ-Kick. True אם הוא חדש."""
        live = current_pusher()
        if live and (not self.options or self.options[0] != live):
            self.options = [live] + [o for o in self.options if o != live]
            return True
        return False

    def _next_option(self) -> None:
        cur = next((o for o in self.options if self._url(*o) == self.url), self.options[0])
        nxt = self.options[(self.options.index(cur) + 1) % len(self.options)]
        self.url = self._url(*nxt)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        import websocket

        while not self._stop.is_set():
            try:
                ws = websocket.create_connection(
                    self.url, timeout=30, origin="https://kick.com",
                    header=["User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"])
                ws.send(json.dumps({
                    "event": "pusher:subscribe",
                    "data": {"auth": "", "channel": f"chatrooms.{self.chatroom_id}.v2"},
                }))
                log.debug("מתחבר לצ'אט (chatroom %s)", self.chatroom_id)
                announced = False
                with self.out_file.open("a", encoding="utf-8") as f:
                    while not self._stop.is_set():
                        try:
                            raw = ws.recv()
                        except websocket.WebSocketTimeoutException:
                            ws.send(json.dumps({"event": "pusher:ping", "data": {}}))
                            continue
                        if not raw:
                            raise ConnectionError("השרת סגר את החיבור")
                        try:
                            msg = json.loads(raw)
                        except json.JSONDecodeError:
                            log.debug("הודעה לא מוכרת מהצ'אט: %r", raw[:200])
                            continue
                        if msg.get("event") == "pusher:error":
                            raise ConnectionError(f"Pusher error: {msg.get('data')}")
                        if msg.get("event") == "pusher:ping":
                            ws.send(json.dumps({"event": "pusher:pong", "data": {}}))
                            continue
                        if msg.get("event") == "pusher_internal:subscription_succeeded" and not announced:
                            announced = True
                            opt = next((o for o in self.options if self._url(*o) == self.url), None)
                            if opt:
                                _working_pusher[:] = [opt]
                            log.info("💬 מחובר לצ'אט (chatroom %s)", self.chatroom_id)
                        if "ChatMessageEvent" not in msg.get("event", ""):
                            continue
                        data = msg["data"] if isinstance(msg["data"], dict) else json.loads(msg["data"])
                        f.write(json.dumps({
                            "t": time.time(),
                            "user": (data.get("sender") or {}).get("username", ""),
                            "text": data.get("content", ""),
                        }, ensure_ascii=False) + "\n")
                        f.flush()
                        self._fails = 0
                ws.close()
            except Exception as e:  # noqa: BLE001
                if not self._stop.is_set():
                    fails = getattr(self, "_fails", 0) + 1
                    self._fails = fails
                    if "4001" in str(e) or "not in this cluster" in str(e):
                        _working_pusher.clear()
                        _live_key["at"] = 0.0            # Kick אולי החליפו מפתח – שואלים שוב
                        if self._refresh_options():
                            self.url = self._url(*self.options[0])
                        else:
                            self._next_option()  # מפתח/שרת לא נכון – מנסים את הבא מיד
                        wait = 5 if fails < len(self.options) else min(600, 30 * fails)
                    else:
                        wait = min(300, 10 * fails)
                    # הצ'אט רק עוזר לבחור רגעים – לא מציפים את היומן: הודעה אחת לשעה לכל צ'אט
                    if time.time() - self._last_warn > 3600:
                        self._last_warn = time.time()
                        log.warning("💬 הצ'אט של chatroom %s לא מתחבר כרגע (%s). ההקלטה ממשיכה כרגיל.",
                                    self.chatroom_id, str(e)[:80])
                    else:
                        log.debug("chat retry %s: %s", self.chatroom_id, e)
                    time.sleep(wait)
