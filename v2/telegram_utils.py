"""Telegram polling and message handling."""

import asyncio
import json
import os
import logging
import re
import time
from collections import deque
from configparser import ConfigParser
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update, User
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .kasa_utils import QueueEntry, kasa_on

logger = logging.getLogger(__name__)
CONFIG_PATH = Path(__file__).parent / "config.ini"
BANS_PATH = Path(__file__).parent / "bans.json"
SESSIONS_DIR = Path(__file__).parent / "sessions"


BUTTONS_PER_ROW = 4
MAX_NOTE_LENGTH = 40
TOP_PUMPERS = 3
PUMP_CLICK_SECONDS = 1  # What one press of the burst-mode PUMP button adds.
EDIT_GAP_SECONDS = 1.0  # Minimum pause between menu edits.
DEFAULT_BUTTONS = {"button_1_time": 2, "button_2_time": 5, "button_3_time": 10}


@dataclass(frozen=True, slots=True)
class Settings:
    token: str
    buttons: dict[str, int]  # callback_data -> seconds, in display order.
    timeout_seconds: float = 3  # Pause between finishing one entry and starting the next.
    max_user_in_queue: int = 3  # Entries one user may have queued, including the running one.
    liters_per_minute: float = 1.3  # Pump flow rate.
    admin_ids: frozenset[int] = frozenset()  # Telegram user ids allowed to pause or stop.
    burst_timer: float = 5  # Seconds a burst collects clicks before it runs.


def load_settings(path: Path = CONFIG_PATH) -> Settings:
    if not path.exists():
        path.write_text(
            "[TELEGRAM]\nbot_token =\ntimeout_seconds = 3\nmax_user_in_queue = 3\npump_liters_per_minute = 1.3\nadmin_ids =\nburst_timer = 5\nbutton_1_time = 2\nbutton_2_time = 5\nbutton_3_time = 10\n",
            encoding="utf-8",
        )
        path.chmod(0o600)
        raise SystemExit(f"Created {path}. Set TELEGRAM.bot_token and start again.")
    config = ConfigParser(interpolation=None)
    config.read(path, encoding="utf-8-sig")
    section = config["TELEGRAM"] if config.has_section("TELEGRAM") else {}
    token = section.get("bot_token", "").strip()
    if not token:
        raise SystemExit(f"Set TELEGRAM.bot_token in {path}.")

    # Any key named button_<n>_time becomes a button, ordered by n.
    keys = sorted(
        (key for key in section if re.fullmatch(r"button_\d+_time", key)),
        key=lambda key: int(key.split("_")[1]),
    )
    buttons: dict[str, int] = {}
    for key in keys:
        try:
            seconds = int(section[key])
        except ValueError:
            seconds = 0
        if seconds <= 0:
            raise SystemExit(f"TELEGRAM.{key} in {path} must be a positive whole number.")
        buttons[key] = seconds
    try:
        timeout = float(section.get("timeout_seconds", 3))
    except ValueError:
        timeout = -1
    if timeout < 0:
        raise SystemExit(f"TELEGRAM.timeout_seconds in {path} must be a number, 0 or more.")
    try:
        max_user = int(section.get("max_user_in_queue", 3))
    except ValueError:
        max_user = 0
    if max_user < 1:
        raise SystemExit(f"TELEGRAM.max_user_in_queue in {path} must be a whole number, 1 or more.")
    try:
        rate = float(section.get("pump_liters_per_minute", 1.3))
    except ValueError:
        rate = 0
    if rate <= 0:
        raise SystemExit(f"TELEGRAM.pump_liters_per_minute in {path} must be a positive number.")
    try:
        admins = frozenset(
            int(part) for part in section.get("admin_ids", "").replace(",", " ").split()
        )
    except ValueError:
        raise SystemExit(f"TELEGRAM.admin_ids in {path} must be Telegram user ids, comma-separated.")
    try:
        burst_timer = float(section.get("burst_timer", 5))
    except ValueError:
        burst_timer = 0
    if burst_timer <= 0:
        raise SystemExit(f"TELEGRAM.burst_timer in {path} must be a positive number of seconds.")
    return Settings(token, buttons or dict(DEFAULT_BUTTONS), timeout, max_user, rate, admins, burst_timer)


async def print_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not message or not user or not chat:
        return
    remember(context.bot_data, user)
    name = display_name(user)
    content = message.text or message.caption
    if content is None:
        attachment = message.effective_attachment
        content = f"<{type(attachment).__name__ if attachment else 'non-text message'}>"
    print(
        f"[{message.date:%Y-%m-%d %H:%M:%S}] chat={chat.id} ({chat.type}) {name}: {content}",
        flush=True,
    )


def button_label(seconds: int) -> str:
    return f"⚡ {seconds}s"


def build_keyboard(
    buttons: dict[str, int], paused: bool = False, show_admin: bool = False, burst_on: bool = False
) -> InlineKeyboardMarkup:
    timers = [
        InlineKeyboardButton(button_label(seconds), callback_data=key)
        for key, seconds in buttons.items()
    ]
    if burst_on:  # Burst mode replaces the time options with one button.
        timers = [InlineKeyboardButton("PUMP", callback_data="pump")]
    rows = [timers[i : i + BUTTONS_PER_ROW] for i in range(0, len(timers), BUTTONS_PER_ROW)]
    rows.append([InlineKeyboardButton("↻ Refresh", callback_data="status")])
    if show_admin:
        pause = "▶ Resume" if paused else "⏸ Pause"
        rows.append(
            [
                InlineKeyboardButton(pause, callback_data="admin_pause"),
                InlineKeyboardButton("⏹ Stop", callback_data="admin_stop"),
                InlineKeyboardButton(f"💥 Burst: {'ON' if burst_on else 'OFF'}", callback_data="admin_burst"),
            ]
        )
    return InlineKeyboardMarkup(rows)


def display_name(user: User) -> str:
    return f"@{user.username}" if user.username else user.full_name


def format_duration(seconds: float) -> str:
    seconds = round(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    parts = [f"{hours}h" if hours else "", f"{minutes}m" if minutes else ""]
    return " ".join([*filter(None, parts), f"{secs}s"])


LITERS_PER_US_GALLON = 3.785411784


def format_volume(seconds: float, liters_per_minute: float) -> str:
    liters = seconds / 60 * liters_per_minute
    return f"{liters:.2f} L ({liters / LITERS_PER_US_GALLON:.2f} gal)"


def add_pump_time(tally: dict[int, list], user_id: int, name: str, seconds: float) -> None:
    record = tally.setdefault(user_id, [name, 0.0])
    record[0] = name  # Keep the latest display name.
    record[1] += seconds


def credit_entry(tally: dict[int, list], entry: QueueEntry, ran: float) -> None:
    """Credit pump time to whoever caused it. A burst is split by each person's share."""
    if entry.contributors:
        for user_id, name, secs in entry.contributors:
            add_pump_time(tally, user_id, name, ran * secs / entry.seconds)
    else:
        add_pump_time(tally, entry.user_id, entry.user, ran)


def top_pumpers(tally: dict[int, list], count: int = TOP_PUMPERS) -> list[tuple[str, float]]:
    ranked = sorted(tally.values(), key=lambda record: (-record[1], record[0]))
    return [(name, seconds) for name, seconds in ranked[:count] if seconds > 0]


def queue_text(
    queue: deque[QueueEntry],
    active: QueueEntry | None = None,
    total_seconds: float = 0,
    liters_per_minute: float = 1.3,
    max_shown: int = 10,
    paused: bool = False,
    top: list[tuple[str, float]] = (),
    burst_line: str = "",
) -> str:
    lines = [
        f"{position}. {entry.user}: {button_label(entry.seconds)}"
        + (f" - {entry.note}" if entry.note else "")
        + (" (running)" if entry is active else "")
        for position, entry in zip(range(1, max_shown + 1), queue)
    ]
    if len(queue) > max_shown:
        lines.append(f"...and {len(queue) - max_shown} more")
    body = ["Queue:", *lines] if lines else ["Queue is empty."]
    if burst_line:
        body += ["", burst_line]
    return "\n".join(
        [
            *body,
            "",
            f"Total on time: {format_duration(total_seconds)}",
            f"Air pumped: {format_volume(total_seconds, liters_per_minute)}",
            *(
                ["", "Top pumpers"]
                + [f"{rank}. {name}: {format_duration(secs)}" for rank, (name, secs) in enumerate(top, 1)]
                if top
                else []
            ),
            "",
            *(["⏸ Paused. Running entry finishes, then the queue waits.", ""] if paused else []),
            "Choose:",
        ]
    )


def get_queue(context: ContextTypes.DEFAULT_TYPE) -> deque[QueueEntry]:
    return context.bot_data.setdefault("queue", deque())


def render(bot_data: dict) -> tuple[str, InlineKeyboardMarkup]:
    settings: Settings = bot_data["settings"]
    queue = bot_data.setdefault("queue", deque())
    paused = bot_data.get("paused", False)
    burst_on = bot_data.get("burst_mode", False)
    burst: Burst | None = bot_data.get("burst")
    burst_line = ""
    if burst:
        burst_line = f"💥 Burst mode ON. Collecting {click_word(burst.clicks)}, {burst.total}s so far."
    elif burst_on:
        burst_line = "💥 Burst mode ON. The next click starts a burst."
    return (
        queue_text(
            queue,
            bot_data.get("active"),
            bot_data.get("total_seconds", 0),
            settings.liters_per_minute,
            settings.max_user_in_queue,
            paused,
            top_pumpers(bot_data.get("pump_by_user", {})),
            burst_line,
        ),
        build_keyboard(settings.buttons, paused, bool(settings.admin_ids), burst_on),
    )


def request_edit(bot_data: dict, chat_id: int, message_id: int) -> None:
    """Ask for a menu refresh. Never blocks: repeat requests for one message merge."""
    bot_data["pending_edits"].add((chat_id, message_id))
    bot_data["edit_wake"].set()


async def edit_menus(app: Application) -> None:
    """Apply menu edits one at a time, so Telegram backoff never delays the plug."""
    data = app.bot_data
    pending: set[tuple[int, int]] = data["pending_edits"]
    wake: asyncio.Event = data["edit_wake"]
    while True:
        if not pending:
            wake.clear()
            await wake.wait()
            continue
        chat_id, message_id = target = pending.pop()
        text, keyboard = render(data)
        if not session_live(data, chat_id):
            keyboard = None  # A finished session's menus must not get their buttons back.
        try:
            await app.bot.edit_message_text(
                text, chat_id=chat_id, message_id=message_id, reply_markup=keyboard
            )
        except RetryAfter as exc:
            delay = exc.retry_after
            delay = delay.total_seconds() if isinstance(delay, timedelta) else delay
            logger.warning("Telegram flood control. Pausing menu edits for %ss.", delay)
            pending.add(target)
            await asyncio.sleep(delay)
        except BadRequest as exc:
            # Telegram rejects an edit that changes nothing, or a deleted message.
            logger.debug("Could not edit menu: %s", exc)
        except TelegramError as exc:
            logger.warning("Could not edit menu: %s", exc)
        await asyncio.sleep(EDIT_GAP_SECONDS)


async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/menu: post the queue menu in the session chat. Admins only."""
    message, user = update.message, update.effective_user
    if not message or not user:
        return
    settings: Settings = context.bot_data["settings"]
    if user.id not in settings.admin_ids:
        await message.reply_text("Admins only.")
        return
    if not session_live(context.bot_data, message.chat_id):
        await message.reply_text("No session is running in this chat. Use /session start first.")
        return
    text, keyboard = render(context.bot_data)
    sent = await message.reply_text(text, reply_markup=keyboard)
    context.bot_data["session"].menus.append(sent.message_id)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    settings: Settings = context.bot_data["settings"]
    queue = get_queue(context)
    message = query.message
    remember(context.bot_data, query.from_user)
    if refusal := ban_message(context.bot_data, query.from_user.id):
        await query.answer(refusal, show_alert=True)
        return
    if query.data == "pump":
        if not session_live(context.bot_data, getattr(message, "chat_id", None)):
            await query.answer("No session is running.", show_alert=True)
            return
        if not context.bot_data.get("burst_mode") or not isinstance(message, Message):
            await query.answer("Burst mode is off.", show_alert=True)
            request_edit(context.bot_data, message.chat_id, message.message_id) if isinstance(message, Message) else None
            return  # The refresh swaps this stale menu back to the time buttons.
        name = display_name(query.from_user)
        burst = add_to_burst(
            context.bot_data, query.from_user.id, name, PUMP_CLICK_SECONDS, message.chat_id, message.message_id
        )
        await query.answer(f"Added {PUMP_CLICK_SECONDS}s to the burst. Burst total {burst.total}s.")
        announce(
            context.bot_data, message.chat_id, "QUEUE",
            f"{name} pressed PUMP: +{PUMP_CLICK_SECONDS}s (total {burst.total}s, {click_word(burst.clicks)})",
        )
        request_edit(context.bot_data, message.chat_id, message.message_id)
        return
    if query.data in settings.buttons and not session_live(
        context.bot_data, getattr(message, "chat_id", None)
    ):
        await query.answer("No session is running.", show_alert=True)
        return
    if query.data in settings.buttons and isinstance(message, Message):
        if context.bot_data.get("burst_mode"):
            is_admin = query.from_user.id in settings.admin_ids
            amount = settings.buttons[query.data] if is_admin else 1  # Others add 1s per click.
            name = display_name(query.from_user)
            burst = add_to_burst(
                context.bot_data, query.from_user.id, name, amount, message.chat_id, message.message_id
            )
            await query.answer(f"Added {amount}s to the burst. Burst total {burst.total}s.")
            announce(
                context.bot_data, message.chat_id, "QUEUE",
                f"{name} added {amount}s to the burst (total {burst.total}s, {click_word(burst.clicks)})",
            )
            request_edit(context.bot_data, message.chat_id, message.message_id)
            return
        queued = sum(e.user_id == query.from_user.id for e in queue)
        if queued >= settings.max_user_in_queue:
            await query.answer(
                f"Limit reached: you have {queued} in the queue "
                f"(max {settings.max_user_in_queue}). Try again when one finishes.",
                show_alert=True,
            )
            return
        entry = QueueEntry(
            display_name(query.from_user),
            query.from_user.id,
            query.data,
            settings.buttons[query.data],
            message.chat_id,
            message.message_id,
        )
        queue.append(entry)
        context.bot_data["wake"].set()
        await query.answer(f"Queued at position {len(queue)}.")
        announce(
            context.bot_data, message.chat_id, "QUEUE",
            f"{entry.user} queued {entry.seconds}s (position {len(queue)})",
        )
    elif query.data == "status":
        await query.answer()
    elif query.data in ("admin_pause", "admin_stop", "admin_burst"):
        if query.from_user.id not in settings.admin_ids:
            await query.answer("Admins only.", show_alert=True)
            return
        who = display_name(query.from_user)
        if query.data == "admin_burst":
            chat_id = getattr(message, "chat_id", None)
            if not session_live(context.bot_data, chat_id):
                await query.answer("No session is running.", show_alert=True)
                return
            on = not context.bot_data.get("burst_mode", False)
            context.bot_data["burst_mode"] = on
            if not on:
                close_burst(context.bot_data)  # Run what was collected.
            await query.answer("Burst mode on. The next click starts a burst." if on else "Burst mode off.")
            announce(context.bot_data, chat_id, "ADMIN", f"{who} turned burst mode {'on' if on else 'off'}")
            session = context.bot_data["session"]
            for menu_id in session.menus:  # Swap the buttons on every menu, not just this one.
                request_edit(context.bot_data, session.chat_id, menu_id)
        elif query.data == "admin_pause":
            paused = not context.bot_data.get("paused", False)
            context.bot_data["paused"] = paused
            context.bot_data["gate"].clear() if paused else context.bot_data["gate"].set()
            await query.answer("Paused." if paused else "Resumed.")
            session = context.bot_data.get("session")
            if paused and session and session.chat_id == getattr(message, "chat_id", None):
                session.pauses += 1
            announce(context.bot_data, getattr(message, "chat_id", None), "ADMIN",
                     f"{who} {'paused' if paused else 'resumed'} the queue")
        else:
            dropped = stop_queue(context.bot_data)
            ending = context.bot_data.get("session") is not None
            await query.answer(f"Stopped. Cleared {dropped} entries." + (" Ending the session." if ending else ""))
            announce(context.bot_data, getattr(message, "chat_id", None), "ADMIN",
                     f"{who} stopped the queue ({dropped} cleared)")
            context.bot_data["paused"] = False  # A stopped queue must not start the next session paused.
            context.bot_data["burst_mode"] = False
            context.bot_data["gate"].set()
            if ending:
                await wait_until_idle(context.bot_data)  # So the stopped entry's time is counted.
                await end_session(context.bot, context.bot_data, who, "Stop button")
    else:
        await query.answer("Unknown button. Ask an admin to post a new /menu.", show_alert=True)
        return
    if isinstance(message, Message):
        request_edit(context.bot_data, message.chat_id, message.message_id)


@dataclass(frozen=True, slots=True)
class Ban:
    name: str
    until: float | None = None  # Unix time the ban ends. None is permanent.


def load_bans(path: Path = BANS_PATH) -> dict[int, Ban]:
    """A corrupt file stops startup: bans must not vanish silently."""
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text("utf-8"))
        bans = {}
        for user_id, value in raw.items():
            if isinstance(value, str):  # Older files stored only the name.
                value = {"name": value}
            until = value.get("until")
            bans[int(user_id)] = Ban(str(value["name"]), None if until is None else float(until))
        return bans
    except (ValueError, AttributeError, KeyError, TypeError, OSError) as exc:
        raise SystemExit(f"Could not read {path}: {exc}. Fix or remove it.")


def save_bans(bans: dict[int, Ban], path: Path = BANS_PATH) -> None:
    temp = path.with_suffix(".tmp")
    data = {str(k): {"name": v.name, "until": v.until} for k, v in bans.items()}
    temp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(temp, path)  # Atomic, so a crash can't leave a half-written file.


def ban_message(bot_data: dict, user_id: int) -> str | None:
    """Return a refusal text if the user is banned now, else None. Expired bans are dropped."""
    bans: dict[int, Ban] = bot_data["bans"]
    ban = bans.get(user_id)
    if ban is None:
        return None
    if ban.until is None:
        return "You are banned."
    remaining = ban.until - time.time()
    if remaining <= 0:
        del bans[user_id]
        save_bans(bans)
        return None
    return f"You are banned for another {format_duration(remaining)}."


@dataclass(slots=True)
class Session:
    chat_id: int  # Only events in this chat are recorded.
    path: Path
    started: float
    start_total: float  # bot_data["total_seconds"] when the session began.
    entries: int = 0  # Commands queued.
    processed: int = 0  # Entries the pump ran: finished, stopped or failed.
    pauses: int = 0  # Times the queue was paused.
    last_entry: QueueEntry | None = None  # Most recent entry the pump started.
    last_at: float = 0.0
    last_outcome: str = ""
    menus: list[int] = field(default_factory=list)  # Menu message ids posted by /menu.
    pump_by_user: dict[int, list] = field(default_factory=dict)  # user id -> [name, seconds]


def session_live(bot_data: dict, chat_id: int | None) -> bool:
    """True if a session is running in this chat. Buttons and /add work only then."""
    session: Session | None = bot_data.get("session")
    return session is not None and session.chat_id == chat_id


def log_event(bot_data: dict, chat_id: int | None, kind: str, text: str) -> None:
    """Append one line to the open session's transcript, if this chat is the session's."""
    session: Session | None = bot_data.get("session")
    if session is None or chat_id != session.chat_id:
        return
    if kind == "QUEUE":
        session.entries += 1
    line = f"{time.strftime('%H:%M:%S')}  {kind:<8} {' '.join(text.split())}\n"
    try:
        with session.path.open("a", encoding="utf-8") as file:
            file.write(line)
    except OSError as exc:
        logger.warning("Could not write the session transcript: %s", exc)


def announce(bot_data: dict, chat_id: int | None, kind: str, text: str) -> None:
    """Print an event to the console and record it in the session transcript."""
    print(text, flush=True)
    log_event(bot_data, chat_id, kind, text)


def describe_button(settings: Settings, data: str | None) -> str:
    if data in settings.buttons:
        return button_label(settings.buttons[data])
    return {"status": "Refresh", "admin_pause": "Pause/Resume", "admin_stop": "Stop", "admin_burst": "Burst mode", "pump": "PUMP"}.get(
        data or "", f"unknown ({data})"
    )


async def log_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Record commands people send to this bot, before the real handler runs."""
    message, user = update.message, update.effective_user
    if not message or not user or not message.text:
        return
    _, _, addressed = message.text.split()[0].partition("@")
    if addressed and addressed.lower() != (context.bot.username or "").lower():
        return  # Meant for another bot.
    log_event(context.bot_data, message.chat_id, "CMD", f"{display_name(user)}: {message.text}")


async def log_press(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    chat_id = getattr(query.message, "chat_id", None) if query else None
    if query and chat_id is not None:
        settings: Settings = context.bot_data["settings"]
        log_event(
            context.bot_data, chat_id, "BUTTON",
            f"{display_name(query.from_user)}: {describe_button(settings, query.data)}",
        )


def record_pump_start(bot_data: dict, entry: QueueEntry) -> None:
    session: Session | None = bot_data.get("session")
    if session and session.chat_id == entry.chat_id:
        session.last_entry, session.last_at, session.last_outcome = entry, time.time(), "running"


def record_pump_end(bot_data: dict, entry: QueueEntry, outcome: str, ran: float) -> None:
    credit_entry(bot_data.setdefault("pump_by_user", {}), entry, ran)
    session: Session | None = bot_data.get("session")
    if session and session.chat_id == entry.chat_id:
        session.processed += 1
        credit_entry(session.pump_by_user, entry, ran)
        if session.last_entry is entry:
            session.last_outcome = outcome


def session_details(session: Session, ended_at: float, on_time: float, rate: float) -> list[str]:
    def stamp(moment: float) -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(moment))

    def row(label: str, value: object) -> str:
        return f"  {label + ':':<28}{value}"

    last = "none"
    if entry := session.last_entry:
        note = f' "{entry.note}"' if entry.note else ""
        when = time.strftime("%H:%M:%S", time.localtime(session.last_at))
        last = f"{entry.user}, {entry.seconds}s{note} ({session.last_outcome}) at {when}"
    return [
        "Session Details",
        row("Session Start", stamp(session.started)),
        row("Session End", stamp(ended_at)),
        row("Session Duration", format_duration(ended_at - session.started)),
        row("Commands queued", session.entries),
        row("Commands processed", session.processed),
        row("Pauses used", session.pauses),
        row("The one that popped Reknar", last),
        row("Total pump on time", format_duration(on_time)),
        row("Total air volume pumped", format_volume(on_time, rate)),
        *(
            ["  Top pumpers"]
            + [
                f"    {rank}. {name}: {format_duration(secs)}"
                for rank, (name, secs) in enumerate(top_pumpers(session.pump_by_user), 1)
            ]
            if session.pump_by_user
            else ["  Top pumpers                 none"]
        ),
    ]


async def wait_until_idle(bot_data: dict, timeout: float = 5) -> None:
    """Wait for the worker to finish winding down the running entry, so its time is counted."""
    deadline = time.monotonic() + timeout
    while bot_data.get("active") is not None and time.monotonic() < deadline:
        await asyncio.sleep(0.01)


async def end_session(bot: Bot, bot_data: dict, ended_by: str, via: str) -> tuple[list[str], Path, list[int]]:
    """Close the session: write its details, remove the menu buttons, DM the transcript."""
    session: Session = bot_data["session"]
    settings: Settings = bot_data["settings"]
    close_burst(bot_data)  # Keep clicks already collected.
    bot_data["burst_mode"] = False  # The next session must not start in burst mode.
    ended_at = time.time()
    on_time = bot_data.get("total_seconds", 0) - session.start_total
    details = session_details(session, ended_at, on_time, settings.liters_per_minute)
    log_event(bot_data, session.chat_id, "SESSION", f"Ended by {ended_by} ({via}).")
    try:
        with session.path.open("a", encoding="utf-8") as file:
            file.write("\n" + "-" * 40 + "\n" + "\n".join(details) + "\n")
    except OSError as exc:
        logger.warning("Could not write the session details: %s", exc)
    bot_data["session"] = None
    for menu_id in session.menus:  # The edit task also keeps them button-free from now on.
        try:
            await bot.edit_message_reply_markup(session.chat_id, menu_id, reply_markup=None)
        except TelegramError as exc:
            logger.warning("Could not remove buttons from menu %s: %s", menu_id, exc)
    failed = await send_transcript(bot, settings.admin_ids, session.path)
    return details, session.path, failed


async def send_transcript(bot: Bot, admin_ids: frozenset[int], path: Path) -> list[int]:
    """DM the transcript to each admin. Returns the ids that could not be reached."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        logger.warning("Could not read the transcript %s: %s", path, exc)
        return sorted(admin_ids)
    failed = []
    for admin_id in sorted(admin_ids):
        try:
            await bot.send_document(
                admin_id, data, filename=path.name, caption=f"Session transcript {path.stem}"
            )
        except TelegramError as exc:
            # Telegram forbids a bot from messaging someone who hasn't started it.
            logger.warning("Could not send the transcript to admin %s: %s", admin_id, exc)
            failed.append(admin_id)
    return failed


async def session_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/session start | end. Admins only. Records button presses and commands in this chat."""
    message, user, chat = update.message, update.effective_user, update.effective_chat
    if not message or not user or not chat:
        return
    settings: Settings = context.bot_data["settings"]
    if user.id not in settings.admin_ids:
        await message.reply_text("Admins only.")
        return
    session: Session | None = context.bot_data.get("session")
    action = context.args[0].lower() if context.args else ""
    if action == "start":
        if session:
            await message.reply_text("A session is already running. Use /session end first.")
            return
        SESSIONS_DIR.mkdir(exist_ok=True)
        now = time.time()
        path = SESSIONS_DIR / f"{time.strftime('%Y-%m-%d_%H-%M-%S', time.localtime(now))}.txt"
        context.bot_data["session"] = Session(
            chat.id, path, now, context.bot_data.get("total_seconds", 0)
        )
        where = chat.title or chat.type
        log_event(
            context.bot_data, chat.id, "SESSION",
            f"Started by {display_name(user)} in {where} (chat {chat.id}).",
        )
        await message.reply_text(f"Session started. Recording button presses and commands in {path.name}. Use /menu to post the buttons.")
    elif action == "end":
        if not session:
            await message.reply_text("No session is running.")
            return
        details, path, failed = await end_session(
            context.bot, context.bot_data, display_name(user), "/session end"
        )
        sent = len(settings.admin_ids) - len(failed)
        text = f"Session ended. Saved to {path.name}. Sent to {sent} of {len(settings.admin_ids)} admins.\n\n" + "\n".join(details)
        if failed:
            text += "\nCouldn't reach: " + ", ".join(map(str, failed)) + ". They need to message the bot first."
        await message.reply_text(text)
    else:
        state = f"Running since {time.strftime('%H:%M:%S', time.localtime(session.started))}." if session else "No session running."
        await message.reply_text(f"{state}\nUsage: /session start | end")


def remember(bot_data: dict, user: User | None) -> None:
    """Note a username -> id pair. Telegram bots can't look usernames up themselves."""
    if user and user.username:
        bot_data.setdefault("seen", {})[user.username.lower()] = user.id


def resolve_target(update: Update, context: ContextTypes.DEFAULT_TYPE) -> tuple[int, str] | None:
    """Find who a command refers to: a replied-to message, a numeric id, or a known @name."""
    message = update.message
    if message and message.reply_to_message and message.reply_to_message.from_user:
        target = message.reply_to_message.from_user
        if not target.is_bot:
            return target.id, display_name(target)
    if not context.args:
        return None
    arg = context.args[0].lstrip("@")
    if arg.isdecimal():
        ban = context.bot_data["bans"].get(int(arg))
        return int(arg), ban.name if ban else arg
    user_id = context.bot_data.get("seen", {}).get(arg.lower())
    if user_id is None:  # Also match banned names, so /unban @name works after a restart.
        for banned_id, ban in context.bot_data["bans"].items():
            if ban.name.lstrip("@").lower() == arg.lower():
                user_id = banned_id
    return (user_id, f"@{arg}") if user_id is not None else None


def remove_user(bot_data: dict, user_id: int) -> int:
    """Drop a user's waiting entries and cancel their running one. Returns entries removed."""
    queue: deque[QueueEntry] = bot_data["queue"]
    active = bot_data.get("active")
    keep = [e for e in queue if e.user_id != user_id or e is active]
    removed = len(queue) - len(keep)
    queue.clear()
    queue.extend(keep)
    task: asyncio.Task | None = bot_data.get("current")
    if active and active.user_id == user_id and task and not task.done():
        task.cancel()
        removed += 1
    return removed


async def ban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/ban <@name|id>, or reply to the user's message with /ban. Admins only."""
    message, user = update.message, update.effective_user
    if not message or not user:
        return
    settings: Settings = context.bot_data["settings"]
    if user.id not in settings.admin_ids:
        await message.reply_text("Admins only.")
        return
    usage = (
        "Usage: /ban <numeric id or @name> [minutes]\n"
        "Or reply to their message with /ban [minutes]. No minutes means permanent.\n"
        "@name works only for users the bot has seen since it started."
    )
    # When replying, the target comes from the replied message, so every argument is minutes.
    replying = bool(message.reply_to_message and message.reply_to_message.from_user)
    target = resolve_target(update, context)
    if target is None:
        await message.reply_text(usage)
        return
    rest = context.args if replying and not message.reply_to_message.from_user.is_bot else context.args[1:]
    until = None
    if rest:
        try:
            minutes = float(rest[0])
        except ValueError:
            minutes = 0
        if not 0 < minutes < 525600 * 10:  # Up to ten years.
            await message.reply_text(usage)
            return
        until = time.time() + minutes * 60
    user_id, name = target
    if user_id in settings.admin_ids:
        await message.reply_text("Admins can't be banned.")
        return
    bans: dict[int, Ban] = context.bot_data["bans"]
    bans[user_id] = Ban(name, until)
    save_bans(bans)
    removed = remove_user(context.bot_data, user_id)
    length = "permanently" if until is None else f"for {format_duration(minutes * 60)}"
    announce(context.bot_data, message.chat_id, "ADMIN",
             f"{display_name(user)} banned {name} ({user_id}) {length}; removed {removed} entries")
    await message.reply_text(f"Banned {name} {length}. Removed {removed} queue entries.")


async def unban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/unban <@name|id>, or reply to the user's message. Admins only."""
    message, user = update.message, update.effective_user
    if not message or not user:
        return
    settings: Settings = context.bot_data["settings"]
    if user.id not in settings.admin_ids:
        await message.reply_text("Admins only.")
        return
    target = resolve_target(update, context)
    bans: dict[int, Ban] = context.bot_data["bans"]
    if target is None or target[0] not in bans:
        await message.reply_text("That user isn't banned. Use their numeric id or @name.")
        return
    name = bans.pop(target[0]).name
    save_bans(bans)
    announce(context.bot_data, message.chat_id, "ADMIN",
             f"{display_name(user)} unbanned {name} ({target[0]})")
    await message.reply_text(f"Unbanned {name}.")


def click_word(count: int) -> str:
    return f"{count} click" + ("" if count == 1 else "s")


@dataclass(slots=True)
class Burst:
    """One collection window. Clicks inside it merge into a single continuous run."""

    chat_id: int
    contributions: dict[int, list] = field(default_factory=dict)  # user id -> [name, seconds]
    clicks: int = 0
    menus: set[int] = field(default_factory=set)  # Menus to refresh when it closes.
    task: asyncio.Task | None = None

    @property
    def total(self) -> int:
        return sum(seconds for _, seconds in self.contributions.values())


def add_to_burst(
    bot_data: dict, user_id: int, name: str, seconds: int, chat_id: int, menu_id: int
) -> Burst:
    """Add one click to the open window, opening a new one if needed."""
    burst: Burst | None = bot_data.get("burst")
    if burst is None:
        burst = bot_data["burst"] = Burst(chat_id)
        settings: Settings = bot_data["settings"]

        async def close_later() -> None:
            await asyncio.sleep(settings.burst_timer)
            close_burst(bot_data)

        burst.task = asyncio.create_task(close_later())
    record = burst.contributions.setdefault(user_id, [name, 0])
    record[0] = name
    record[1] += seconds
    burst.clicks += 1
    if menu_id:
        burst.menus.add(menu_id)
    return burst


def close_burst(bot_data: dict) -> None:
    """Queue the open window as one entry."""
    burst: Burst | None = bot_data.get("burst")
    if burst is None:
        return
    bot_data["burst"] = None
    bot_data["burst_mode"] = False  # One burst per activation: back to normal mode.
    if burst.task and burst.task is not asyncio.current_task():
        burst.task.cancel()
    session: Session | None = bot_data.get("session")
    for menu_id in session.menus if session else ():  # Swap every menu back to the time buttons.
        request_edit(bot_data, session.chat_id, menu_id)
    if not burst.contributions:
        return
    people = len(burst.contributions)
    entry = QueueEntry(
        "💥 Burst", 0, "burst", burst.total, burst.chat_id, min(burst.menus, default=0),
        f"{click_word(burst.clicks)}, {people} {'person' if people == 1 else 'people'}",
        tuple((uid, name, secs) for uid, (name, secs) in burst.contributions.items()),
    )
    queue: deque[QueueEntry] = bot_data["queue"]
    queue.append(entry)
    bot_data["wake"].set()
    shares = ", ".join(f"{name} {secs}s" for name, secs in burst.contributions.values())
    announce(
        bot_data, burst.chat_id, "BURST",
        f"Burst closed: {burst.total}s from {click_word(burst.clicks)} ({shares}). Position {len(queue)}. Burst mode off.",
    )
    for menu_id in burst.menus:
        request_edit(bot_data, burst.chat_id, menu_id)


def discard_burst(bot_data: dict) -> bool:
    """Throw away the open window without queueing it."""
    burst: Burst | None = bot_data.get("burst")
    if burst is None:
        return False
    bot_data["burst"] = None
    if burst.task:
        burst.task.cancel()
    log_event(bot_data, burst.chat_id, "BURST", f"Burst discarded: {burst.total}s from {click_word(burst.clicks)}.")
    return True


def stop_queue(bot_data: dict) -> int:
    """Abort the running entry and drop everything waiting. Returns entries removed."""
    queue: deque[QueueEntry] = bot_data["queue"]
    active = bot_data.get("active")
    keep = [entry for entry in queue if entry is active]  # The worker removes it itself.
    removed = len(queue)
    queue.clear()
    queue.extend(keep)
    task: asyncio.Task | None = bot_data.get("current")
    if task and not task.done():
        task.cancel()
    if discard_burst(bot_data):
        removed += 1
    return removed


async def add_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/add <seconds> [message]: queue a custom time with a short note."""
    message, user = update.message, update.effective_user
    if not message or not user:
        return
    settings: Settings = context.bot_data["settings"]
    queue = get_queue(context)
    remember(context.bot_data, user)
    if not session_live(context.bot_data, message.chat_id):
        await message.reply_text("No session is running in this chat.")
        return
    if refusal := ban_message(context.bot_data, user.id):
        await message.reply_text(refusal)
        return
    longest = max(settings.buttons.values())
    if not context.args or not context.args[0].isdecimal():
        await message.reply_text("Usage: /add <seconds> [message]")
        return
    seconds = int(context.args[0])
    if not 1 <= seconds <= longest:
        await message.reply_text(f"Seconds must be 1 to {longest}.")
        return
    if context.bot_data.get("burst_mode"):
        amount = seconds if user.id in settings.admin_ids else 1  # Others add 1s per command.
        name = display_name(user)
        burst = add_to_burst(context.bot_data, user.id, name, amount, message.chat_id, 0)
        announce(
            context.bot_data, message.chat_id, "QUEUE",
            f"{name} added {amount}s to the burst via /add (total {burst.total}s, {click_word(burst.clicks)})",
        )
        await message.reply_text(f"Added {amount}s to the burst. Burst total {burst.total}s.")
        return
    if sum(e.user_id == user.id for e in queue) >= settings.max_user_in_queue:
        await message.reply_text(
            f"Limit reached (max {settings.max_user_in_queue}). Try again when one finishes."
        )
        return
    note = " ".join(context.args[1:])[:MAX_NOTE_LENGTH]
    entry = QueueEntry(display_name(user), user.id, "custom", seconds, message.chat_id, 0, note)
    queue.append(entry)
    context.bot_data["wake"].set()
    announce(context.bot_data, message.chat_id, "QUEUE",
             f"{entry.user} queued {seconds}s via /add (position {len(queue)}): {note}")
    await message.reply_text(f"Queued at position {len(queue)}.")


async def process_queue(app: Application) -> None:
    """Run entries one at a time, oldest first. An entry stays queued until done."""
    data = app.bot_data
    settings: Settings = data["settings"]
    queue: deque[QueueEntry] = data.setdefault("queue", deque())
    wake: asyncio.Event = data["wake"]
    gate: asyncio.Event = data["gate"]  # Set while running, cleared while paused.
    while True:
        if not queue:
            wake.clear()
            await wake.wait()
            continue
        if not gate.is_set():
            await gate.wait()
            continue  # The queue may have changed while paused. Look again.
        entry = queue[0]
        data["active"] = entry

        if entry.message_id:
            request_edit(data, entry.chat_id, entry.message_id)
        note = f' "{entry.note}"' if entry.note else ""
        log_event(data, entry.chat_id, "PUMP ON", f"{entry.user} for {entry.seconds}s{note}")
        record_pump_start(data, entry)
        started = time.monotonic()
        # A separate task lets Stop cancel kasa_on without cancelling this worker.
        task = data["current"] = asyncio.create_task(kasa_on(entry))
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            task.cancel()  # Shutting down.
            raise
        finally:
            # Count the time even on failure or Stop: the plug may have been on.
            data["total_seconds"] = data.get("total_seconds", 0) + time.monotonic() - started
            if queue and queue[0] is entry:
                queue.popleft()
            data["active"] = data["current"] = None
        ran = time.monotonic() - started
        if task.cancelled():
            outcome = "stopped"
            logger.info("Stopped %s's entry.", entry.user)
        elif task.exception():
            outcome = "failed"
            logger.error("kasa_on failed for %s", entry.user, exc_info=task.exception())
        else:
            outcome = "finished"
        record_pump_end(data, entry, outcome, ran)
        log_event(data, entry.chat_id, "PUMP OFF", f"{entry.user} after {ran:.1f}s ({outcome})")
        if entry.message_id:
            request_edit(data, entry.chat_id, entry.message_id)
        await asyncio.sleep(settings.timeout_seconds)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    error = context.error
    if isinstance(error, NetworkError):  # Includes TimedOut.
        # Telegram was unreachable. The traceback adds nothing, so keep it short.
        logger.warning("Telegram unreachable, update dropped: %s", error)
    else:
        logger.error("Update failed: %s", error, exc_info=error)


async def on_startup(app: Application) -> None:
    app.bot_data["wake"] = asyncio.Event()
    app.bot_data["gate"] = asyncio.Event()
    app.bot_data["gate"].set()
    app.bot_data["paused"] = False
    app.bot_data.setdefault("bans", load_bans())
    app.bot_data["pending_edits"] = set()
    app.bot_data["edit_wake"] = asyncio.Event()
    try:
        await app.bot.set_my_commands(
            [("menu", "Post the queue menu (admins)"), ("add", "Add seconds and a message: /add 5 hello")]
        )
    except TelegramError as exc:
        logger.warning("Could not set the command menu: %s", exc)
    app.bot_data["tasks"] = [
        asyncio.create_task(process_queue(app)),
        asyncio.create_task(edit_menus(app)),
    ]


async def on_shutdown(app: Application) -> None:
    discard_burst(app.bot_data)
    tasks: list[asyncio.Task] = app.bot_data["tasks"]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def build_application(settings: Settings) -> Application:
    app = (
        Application.builder()
        .token(settings.token)
        .connect_timeout(15)
        .read_timeout(15)
        .write_timeout(15)
        .pool_timeout(15)
        .post_init(on_startup)
        .post_shutdown(on_shutdown)
        .build()
    )
    app.bot_data["settings"] = settings
    app.add_handler(CommandHandler("menu", menu_command))
    app.add_handler(MessageHandler(filters.COMMAND, log_command), group=-1)
    app.add_handler(CallbackQueryHandler(log_press), group=-1)
    app.add_handler(CommandHandler("session", session_command))
    app.add_handler(CommandHandler("add", add_command))
    app.add_handler(CommandHandler("ban", ban_command))
    app.add_handler(CommandHandler("unban", unban_command))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_error_handler(on_error)
    app.add_handler(MessageHandler(filters.ALL, print_message))
    return app


def run_polling(settings: Settings) -> None:
    app = build_application(settings)
    logger.info("Polling Telegram. Press Ctrl+C to stop.")
    app.run_polling(
        allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY],
        drop_pending_updates=True,
    )
