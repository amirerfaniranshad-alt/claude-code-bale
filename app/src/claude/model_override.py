"""Persist the model picked with /model in the bot.

Stored next to the SQLite database as ``model_override.json`` so the choice
survives a bot restart.  ``None`` means "no override": ``CLAUDE_MODEL`` from
``.env`` (or the CLI default) applies.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

FILENAME = "model_override.json"


def model_override_path(settings: object) -> Optional[Path]:
    db_path = getattr(settings, "database_path", None)
    if not db_path:
        return None
    path = Path(db_path)
    if path.name == ":memory:":
        return None
    return path.parent / FILENAME


def load_model_override(settings: object) -> Optional[str]:
    path = model_override_path(settings)
    if path is None or not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    model = data.get("model") if isinstance(data, dict) else None
    if isinstance(model, str) and model.strip():
        return model.strip()
    return None


def save_model_override(settings: object, model: Optional[str]) -> None:
    path = model_override_path(settings)
    if path is None:
        return
    if model:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"model": model}), encoding="utf-8")
        tmp.replace(path)
    elif path.exists():
        path.unlink()
