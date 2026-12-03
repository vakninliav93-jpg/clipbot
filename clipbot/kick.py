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


class ChatLogger:
    """מתחבר לצ'אט של Kick (Pusher websocket) וכותב כל הודעה עם חותמת זמן לקובץ JSONL."""

    def __init__(self, chatroom_id: int, out_file: Path, pusher_key: str, cluster: str):
        self.chatroom_id = chatroom_id
        self.out_file = out_file
        self.url = (
            f"wss://ws-{cluster}.pusher.com/app/{pusher_key}"
            "?protocol=7&client=js&version=8.4.0&flash=false"
        )
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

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
                log.info("מחובר לצ'אט (chatroom %s)", self.chatroom_id)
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
                    wait = min(300, 10 * fails)
                    if fails <= 3 or fails % 10 == 0:
                        log.warning("חיבור הצ'אט נפל (%s), מנסה שוב בעוד %d שניות", e, wait)
                    time.sleep(wait)
