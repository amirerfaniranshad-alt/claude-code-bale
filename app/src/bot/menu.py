"""Main menu: one-tap buttons for every bot action.

The bot shows a persistent reply keyboard (``ReplyKeyboardMarkup``) so the
user can drive it with buttons instead of typing slash commands.  A button
tap arrives as a plain text message whose text is the button label; the
orchestrator maps that label back to a command via ``MENU_LABEL_TO_COMMAND``.
"""

from __future__ import annotations

from typing import Dict, List, Tuple

from telegram import ReplyKeyboardMarkup

# (button label, command key) rows — Persian labels, 2 columns.
MENU_ROWS: List[List[Tuple[str, str]]] = [
    [("🗂 سشن‌ها", "sessions"), ("🆕 سشن جدید", "new")],
    [("📜 تاریخچه", "history"), ("👁 واچ", "watch")],
    [("🤖 مدل", "model"), ("🎚 افورت", "effort")],
    [("📊 وضعیت", "status"), ("📂 ریپو", "repo")],
    [("❓ راهنما", "menu"), ("🔄 ری‌استارت", "restart")],
]

MENU_LABEL_TO_COMMAND: Dict[str, str] = {
    label: command for row in MENU_ROWS for label, command in row
}


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    """Persistent bottom keyboard with one button per bot command."""
    keyboard = [[label for label, _ in row] for row in MENU_ROWS]
    return ReplyKeyboardMarkup(keyboard)
