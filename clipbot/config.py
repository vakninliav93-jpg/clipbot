from __future__ import annotations

import logging
from pathlib import Path

import yaml

log = logging.getLogger("clipbot")


def load_config(path: str | Path = "config.yaml") -> dict:
    path = Path(path)
    if not path.exists():
        raise SystemExit(f"לא נמצא {path}. העתק את config.example.yaml ל-config.yaml וערוך אותו.")
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    for key in ("recordings", "work", "output"):
        Path(cfg["paths"][key]).mkdir(parents=True, exist_ok=True)
    return cfg


def setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
