"""התראות לטלפון בטלגרם + אישור קליפים לפני העלאה (👍 / 👎).

הגדרה: יוצרים בוט ב-@BotFather (מקבלים "טוקן"), מדביקים אותו בהגדרות של ClipBot,
ושולחים לבוט הודעה כלשהי בטלגרם – ClipBot מזהה את הצ'אט שלך לבד.
"""
from __future__ import annotations

import json
import logging
import mimetypes
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Callable

log = logging.getLogger("clipbot.telegram")
_cfg: dict = {}
_on_decision: Callable[[str, int, bool], None] | None = None
_thread: threading.Thread | None = None
MAX_VIDEO = 48 * 1024 * 1024   # בוטים יכולים לשלוח עד 50MB


def _tcfg() -> dict:
    return _cfg.setdefault("telegram", {})


def enabled() -> bool:
    t = _tcfg()
    return bool(t.get("token") and t.get("chat_id") and t.get("enabled", True))


def _call(method: str, data: dict | None = None, files: dict | None = None, timeout: int = 30) -> dict:
    token = _tcfg().get("token", "")
    url = f"https://api.telegram.org/bot{token}/{method}"
    if files:
        boundary = uuid.uuid4().hex
        body = b""
        for k, v in (data or {}).items():
            body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n"
                     f"{v if isinstance(v, str) else json.dumps(v)}\r\n").encode()
        for k, p in files.items():
            ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
            body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{p.name}\"\r\n"
                     f"Content-Type: {ctype}\r\n\r\n").encode() + p.read_bytes() + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        req = urllib.request.Request(url, body, {"Content-Type": f"multipart/form-data; boundary={boundary}"})
    else:
        req = urllib.request.Request(url, json.dumps(data or {}).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        res = json.loads(r.read())
    if not res.get("ok"):
        raise RuntimeError(res.get("description", "Telegram error"))
    return res["result"]


def notify(text: str) -> None:
    """שולח הודעה לטלפון. לא מפיל כלום אם טלגרם לא מוגדר או לא עובד."""
    if not enabled():
        return

    def run():
        try:
            _call("sendMessage", {"chat_id": _tcfg()["chat_id"], "text": text,
                                  "disable_web_page_preview": True})
        except Exception as e:  # noqa: BLE001
            log.debug("telegram notify failed: %s", e)
    threading.Thread(target=run, daemon=True).start()


def ask_approval(folder: str, index: int, c: dict) -> bool:
    """שולח את הקליף (או את הטאמבנייל אם הקובץ גדול) עם כפתורי 👍 העלה / 👎 לא."""
    if not enabled():
        return False
    kb = {"inline_keyboard": [[{"text": "👍 להעלות", "callback_data": f"ok|{folder}|{index}"},
                               {"text": "👎 לא", "callback_data": f"no|{folder}|{index}"}]]}
    kind = "📱 שורט" if c.get("kind") == "short" else "🎬 סרטון ארוך"
    caption = (f"{kind} · {c.get('streamer', '')}\n{c.get('title', '')}\n"
               f"{c.get('why', '')}\n\nלהעלות ליוטיוב?")[:1000]
    base = {"chat_id": _tcfg()["chat_id"], "caption": caption, "reply_markup": kb}
    try:
        f = Path(c.get("file") or "")
        if f.is_file() and f.stat().st_size <= MAX_VIDEO:
            _call("sendVideo", {**base, "supports_streaming": "true"}, {"video": f}, timeout=300)
        elif Path(c.get("thumbnail") or "").is_file():
            _call("sendPhoto", {**base, "caption": caption + "\n(הסרטון גדול מדי לטלגרם – אפשר לצפות בו ב-ClipBot)"},
                  {"photo": Path(c["thumbnail"])}, timeout=120)
        else:
            _call("sendMessage", {"chat_id": base["chat_id"], "text": caption, "reply_markup": kb})
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("שליחת קליף לאישור בטלגרם נכשלה: %s", e)
        return False


def find_chat() -> str | None:
    """אחרי שהמשתמש שלח הודעה לבוט – מוצא את מזהה הצ'אט שלו."""
    for u in reversed(_call("getUpdates", {"timeout": 0})):
        chat = (u.get("message") or {}).get("chat")
        if chat:
            return str(chat["id"])
    return None


def _poll() -> None:
    offset = 0
    while True:
        if not enabled():
            time.sleep(20)
            continue
        try:
            ups = _call("getUpdates", {"offset": offset, "timeout": 50,
                                       "allowed_updates": ["callback_query", "message"]}, timeout=70)
        except Exception as e:  # noqa: BLE001
            log.debug("telegram poll: %s", e)
            time.sleep(15)
            continue
        for u in ups:
            offset = u["update_id"] + 1
            q = u.get("callback_query")
            if not q or str(q.get("message", {}).get("chat", {}).get("id")) != str(_tcfg().get("chat_id")):
                continue
            try:
                action, folder, idx = q["data"].split("|")
                ok = action == "ok"
                if _on_decision:
                    _on_decision(folder, int(idx), ok)
                _call("answerCallbackQuery", {"callback_query_id": q["id"],
                                              "text": "מעלה ליוטיוב ✓" if ok else "בסדר, לא מעלה"})
                _call("editMessageReplyMarkup", {"chat_id": q["message"]["chat"]["id"],
                                                 "message_id": q["message"]["message_id"],
                                                 "reply_markup": {"inline_keyboard": [[{
                                                     "text": "✅ אושר – עולה ליוטיוב" if ok else "❌ נדחה",
                                                     "callback_data": "done"}]]}})
            except Exception as e:  # noqa: BLE001
                log.debug("telegram callback: %s", e)


def start(cfg: dict, on_decision: Callable[[str, int, bool], None]) -> None:
    global _cfg, _on_decision, _thread
    _cfg, _on_decision = cfg, on_decision
    if _thread is None:
        _thread = threading.Thread(target=_poll, daemon=True)
        _thread.start()
