"""Plug control. Stubbed: no real device is touched yet."""

import asyncio
import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class QueueEntry:
    user: str
    user_id: int  # Telegram id. Names can change or collide, so limits use this.
    button: str  # A key of Settings.buttons.
    seconds: int
    chat_id: int
    message_id: int  # The menu message to refresh when this entry finishes. 0 means none.
    note: str = ""  # Optional short text shown next to the entry.
    contributors: tuple[tuple[int, str, int], ...] = ()  # Burst only: (user id, name, seconds).


async def kasa_on(entry: QueueEntry) -> None:
    """Turn the plug on for entry.seconds. Stub: logs and sleeps."""
    logger.info("[stub] plug ON for %ds (%s)", entry.seconds, entry.user)
    await asyncio.sleep(entry.seconds)
    logger.info("[stub] plug OFF (%s)", entry.user)
