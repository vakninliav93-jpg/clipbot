"""מעקב התקדמות העיבוד והערכת זמן שנשאר.

המערכת לומדת לבד כמה מהר המחשב מעבד (דקות עיבוד לכל דקת וידאו) ומשפרת את ההערכה עם הזמן.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

SPEED_FILE = Path(__file__).resolve().parent.parent / "data" / "speed.json"
DEFAULT_RATE = 0.35          # דקות עיבוד לכל דקת וידאו (הערכה ראשונית עם כרטיס מסך)
WEIGHTS = {"loud": 0.05, "transcribe": 0.5, "select": 0.1, "clips": 0.35}
ORDER = list(WEIGHTS)

_lock = threading.Lock()
CURRENT: dict[str, dict] = {}


def rate() -> float:
    try:
        return float(json.loads(SPEED_FILE.read_text())["rate"])
    except Exception:  # noqa: BLE001
        return DEFAULT_RATE


def start(name: str, video_min: float) -> None:
    with _lock:
        CURRENT[name] = {"t0": time.time(), "video_min": video_min, "frac": 0.0, "stage": "loud"}


def update(name: str, stage: str, sub: float = 0.0) -> None:
    with _lock:
        c = CURRENT.get(name)
        if not c:
            return
        before = sum(WEIGHTS[s] for s in ORDER[:ORDER.index(stage)])
        c["stage"] = stage
        c["frac"] = max(c["frac"], min(0.99, before + WEIGHTS[stage] * max(0.0, min(1.0, sub))))


def finish(name: str, learn: bool = False) -> None:
    with _lock:
        c = CURRENT.pop(name, None)
    if not (c and learn and c["video_min"] >= 5):
        return
    new = (time.time() - c["t0"]) / 60 / c["video_min"]
    old = rate()
    try:
        SPEED_FILE.parent.mkdir(exist_ok=True)
        SPEED_FILE.write_text(json.dumps({"rate": round(old * 0.7 + new * 0.3, 4)}))
    except OSError:
        pass


def info(name: str) -> dict | None:
    """{'percent', 'left_min'} לעיבוד שרץ עכשיו."""
    c = CURRENT.get(name)
    if not c:
        return None
    elapsed = (time.time() - c["t0"]) / 60
    guess = rate() * c["video_min"]
    total = elapsed / c["frac"] if c["frac"] >= 0.08 else guess
    if c["frac"] < 0.08:
        total = max(total, elapsed + 1)
    return {"percent": int(c["frac"] * 100), "left_min": max(0.5, total - elapsed)}


def estimate_min(video_min: float) -> float:
    return rate() * video_min
