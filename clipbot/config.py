from __future__ import annotations

import logging
from pathlib import Path

import yaml

log = logging.getLogger("clipbot")


def load_config(path: str | Path = "config.yaml") -> dict:
    path = Path(path)
    if not path.exists():
        raise SystemExit(f"לא נמצא {path}. העתק את config.example.yaml ל-config.yaml וערוך אותו.")
    try:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if "paths" not in cfg:
            raise ValueError("config.yaml חסר/פגום")
    except Exception:  # noqa: BLE001
        bak = path.with_suffix(".yaml.bak")
        if not bak.exists():
            raise
        logging.getLogger("clipbot").warning("config.yaml פגום – משחזר מהגיבוי")
        cfg = yaml.safe_load(bak.read_text(encoding="utf-8")) or {}
    w = cfg.setdefault("watch", {})
    if not w.get("chunk_v2"):   # שדרוג: חלקים של 45 דק' במקום שעתיים – קליפים מגיעים פי 2–3 מהר יותר
        if float(w.get("chunk_minutes", 120)) == 120:
            w["chunk_minutes"] = 45
        w["chunk_v2"] = True
    for key in ("recordings", "work", "output"):
        Path(cfg["paths"][key]).mkdir(parents=True, exist_ok=True)
    return cfg


def setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
