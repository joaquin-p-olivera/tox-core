"""Saved text of the chats the owner turned history on for (!h): who said what and when, nothing else.

It lives in a SQLite file of its own (HISTORY_DB_PATH), not in tox.db: the size limit is the size of that file, wiping
it is deleting it, and it holds private conversations (so it is created readable by its owner only and git-ignored).
Past HISTORY_MAX_MB the oldest messages go first, checked at most once a minute and only when something is written
(nothing else makes it grow), so no background thread or second process has to share the file.

What is saved of a message is its text, what kind of media it carried (a photo, a sticker, a voice note...) and which
message it replies to. Photos are the one kind kept too, made small (services/photos.py), and only while their message
is among the latest KEEP_PHOTOS_FOR of its chat: by count and not by time, so a chat that picks up again after hours
still has the photo it was talking about. That is as far back as the context of a question can ever read
(CLAUDE_CONTEXT_MESSAGES), so a photo is gone exactly when no question can reach it any more.
"""

import logging
import os
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from ..config import Settings
from ..models import HistoryChat

logger = logging.getLogger("tox.history")

TRIM_TO = 0.9  # once over the limit, delete down to this fraction of it (so it doesn't trim on every message)
TRIM_EVERY_SECONDS = 60
_DELETE_BATCH = 500
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"  # UTC, sortable as text
KEEP_PHOTOS_FOR = 200  # messages: the most CLAUDE_CONTEXT_MESSAGES can be (config.py)
# What each kind of media is called in a transcript. The bots send the key; anything else is shown as "adjunto".
MEDIA_NAMES = {"photo": "foto", "sticker": "sticker", "video": "video", "gif": "gif", "audio": "audio",
               "document": "documento"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_key TEXT NOT NULL,
    message_id TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    sender_name TEXT,
    text TEXT NOT NULL,
    sent_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_messages_chat_message ON messages (chat_key, message_id);
CREATE INDEX IF NOT EXISTS ix_messages_chat_time ON messages (chat_key, sent_at);
CREATE INDEX IF NOT EXISTS ix_messages_time ON messages (sent_at);
CREATE TABLE IF NOT EXISTS photos (
    chat_key TEXT NOT NULL,
    message_id TEXT NOT NULL,
    data BLOB NOT NULL,
    PRIMARY KEY (chat_key, message_id)
);
"""
# Columns added after the first version: a file created before them gets them on first use
_ADDED_COLUMNS = {"media": "TEXT", "reply_to": "TEXT"}

_last_trim = 0.0
_trim_lock = threading.Lock()


@dataclass(frozen=True)
class Saved:
    sent_at: datetime  # naive UTC
    sender_id: str
    sender_name: str | None
    text: str  # empty for a photo (or any media) sent without a caption
    message_id: str = ""
    media: str | None = None  # a MEDIA_NAMES key
    has_photo: bool = False  # its photo is still kept (`photo`)
    replying_to: "Saved | None" = None  # the saved message it replies to, when that one is still saved


@dataclass(frozen=True)
class Incoming:
    message_id: str
    sender_id: str
    sender_name: str | None
    text: str
    sent_at: datetime  # naive UTC
    media: str | None = None
    reply_to: str | None = None  # the message_id of the message it replies to
    photo: bytes | None = None  # already made small (services/photos.py)


def _connect(settings: Settings) -> sqlite3.Connection:
    path = Path(settings.HISTORY_DB_PATH).expanduser()
    new = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    if new:
        os.chmod(path, 0o600)  # private conversations
    # Only takes effect on a database with no tables yet; lets the file give space back when a chat is deleted
    conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
    conn.executescript(_SCHEMA)
    present = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
    for column, kind in _ADDED_COLUMNS.items():
        if column not in present:
            conn.execute(f"ALTER TABLE messages ADD COLUMN {column} {kind}")
    return conn


def _used_bytes(conn: sqlite3.Connection) -> int:
    """What the data takes: the file is never smaller than this, and it stops growing once it is over the limit
    (freed pages are reused)."""
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    return (pages - free) * page_size


# --- which chats are being saved ---------------------------------------------------------------------------------

def enabled_ids(db: Session, platform: str) -> dict[str, str]:
    """Every id a saved chat is known by (its own and its aliases) -> the chat_key its messages are kept under."""
    ids: dict[str, str] = {}
    for row in db.query(HistoryChat).filter(HistoryChat.chat_key.like(f"{platform}:%")):
        prefix = f"{platform}:"
        ids[row.chat_key[len(prefix):]] = row.chat_key
        for alias in filter(None, row.aliases.split(",")):
            ids[alias] = row.chat_key
    return ids


def chat_key_for(db: Session, platform: str, chat_ids: list[str]) -> str:
    """The key a chat's messages are kept under: the one it was enabled with when any of its ids matches, else the
    plain one from the first id."""
    known = enabled_ids(db, platform)
    for chat_id in chat_ids:
        if chat_id in known:
            return known[chat_id]
    return f"{platform}:{chat_ids[0]}"


# --- messages ----------------------------------------------------------------------------------------------------

def store(settings: Settings, chat_key: str, messages: list[Incoming]) -> int:
    """Saves the messages that are not saved yet (a message id is kept once per chat). Returns how many were new."""
    if not messages:
        return 0
    rows = [(chat_key, m.message_id, m.sender_id, m.sender_name, m.text, m.sent_at.strftime(_TIME_FORMAT), m.media,
             m.reply_to) for m in messages]
    with closing(_connect(settings)) as conn, conn:
        before = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO messages (chat_key, message_id, sender_id, sender_name, text, sent_at, media, "
            "reply_to) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
        stored = conn.total_changes - before
        conn.executemany("INSERT OR IGNORE INTO photos (chat_key, message_id, data) VALUES (?, ?, ?)",
                         [(chat_key, m.message_id, m.photo) for m in messages if m.photo])
        # Every new message pushes the oldest kept photo of the chat one place further back
        conn.execute("DELETE FROM photos WHERE chat_key = ? AND message_id NOT IN (SELECT message_id FROM messages "
                     "WHERE chat_key = ? ORDER BY sent_at DESC, id DESC LIMIT ?)",
                     (chat_key, chat_key, KEEP_PHOTOS_FOR))
    _trim_when_due(settings)
    return stored


_COLUMNS = ("SELECT m.sent_at, m.sender_id, m.sender_name, m.text, m.message_id, m.media, m.reply_to, "
            "p.message_id IS NOT NULL FROM messages m "
            "LEFT JOIN photos p ON p.chat_key = m.chat_key AND p.message_id = m.message_id ")


def _saved(row: tuple, replying_to: "Saved | None" = None) -> Saved:
    at, sender, name, text, message_id, media, _reply_to, has_photo = row
    return Saved(datetime.strptime(at, _TIME_FORMAT), sender, name, text, message_id, media, bool(has_photo),
                 replying_to)


def _with_replies(conn: sqlite3.Connection, chat_key: str, rows: list[tuple]) -> list[Saved]:
    """`rows` as Saved, each with the message it replies to when that one is still saved (in `rows` or not)."""
    wanted = sorted({row[6] for row in rows if row[6]})
    targets: dict[str, Saved] = {}
    if wanted:
        marks = ",".join("?" * len(wanted))
        for row in conn.execute(_COLUMNS + f"WHERE m.chat_key = ? AND m.message_id IN ({marks})", [chat_key, *wanted]):
            targets[row[4]] = _saved(row)
    return [_saved(row, targets.get(row[6]) if row[6] else None) for row in rows]


def recent(settings: Settings, chat_key: str, *, since: datetime | None, limit: int) -> list[Saved]:
    """The latest `limit` messages of a chat (from `since` on, when given), oldest first."""
    query = _COLUMNS + "WHERE m.chat_key = ?"
    args: list = [chat_key]
    if since is not None:
        query += " AND m.sent_at >= ?"
        args.append(since.strftime(_TIME_FORMAT))
    query += " ORDER BY m.sent_at DESC, m.id DESC LIMIT ?"
    args.append(limit)
    with closing(_connect(settings)) as conn:
        return _with_replies(conn, chat_key, list(reversed(conn.execute(query, args).fetchall())))


def photos(settings: Settings, chat_key: str, *, within: int, most: int,
           leave_out: frozenset[str] = frozenset()) -> list[tuple[Saved, bytes]]:
    """The latest `most` photos kept among the latest `within` messages of a chat, oldest first, but the messages in
    `leave_out`. No time limit: how long ago a photo was sent does not matter, only how much was said since."""
    if most <= 0 or within <= 0:
        return []
    with closing(_connect(settings)) as conn:
        rows = conn.execute(
            "SELECT m.sent_at, m.sender_id, m.sender_name, m.text, m.message_id, m.media, m.reply_to, 1, p.data "
            "FROM (SELECT * FROM messages WHERE chat_key = ? ORDER BY sent_at DESC, id DESC LIMIT ?) m "
            "JOIN photos p ON p.chat_key = m.chat_key AND p.message_id = m.message_id "
            "ORDER BY m.sent_at DESC, m.id DESC", (chat_key, within)).fetchall()
    found = [(_saved(row[:8]), row[8]) for row in rows if row[4] not in leave_out][:most]
    return list(reversed(found))


def photo(settings: Settings, chat_key: str, message_id: str) -> tuple[Saved, bytes] | None:
    """One kept photo, by the id of its message."""
    with closing(_connect(settings)) as conn:
        row = conn.execute(
            "SELECT m.sent_at, m.sender_id, m.sender_name, m.text, m.message_id, m.media, m.reply_to, 1, p.data "
            "FROM messages m JOIN photos p ON p.chat_key = m.chat_key AND p.message_id = m.message_id "
            "WHERE m.chat_key = ? AND m.message_id = ?", (chat_key, message_id)).fetchone()
    return (_saved(row[:8]), row[8]) if row else None


def describe(saved: Saved, *, max_line: int, labels: dict[str, str] | None = None) -> str:
    """What a message said, as one line: its text, after what it carried ("[foto #1]", "[sticker]")."""
    text = " ".join(saved.text.split())
    if len(text) > max_line:
        text = text[:max_line] + "…"
    if saved.media:
        what = MEDIA_NAMES.get(saved.media, "adjunto")
        label = (labels or {}).get(saved.message_id)
        text = f"[{what} {label}] {text}" if label else f"[{what}] {text}"
    return text.strip()


def transcript(messages: list[Saved], zone: ZoneInfo, name: Callable[[Saved], str], *, max_line: int,
               max_chars: int, labels: dict[str, str] | None = None) -> str:
    """One line per message ("[13/10 18:02] Ana: ..."), times in `zone`. Past `max_chars` the oldest lines are dropped.
    A reply says what it replies to; `labels` (message_id -> "#1") names the photos that go along with it."""
    lines = []
    quote_chars = min(max_line, 80)
    for saved in messages:
        when = saved.sent_at.replace(tzinfo=timezone.utc).astimezone(zone)
        text = describe(saved, max_line=max_line, labels=labels)
        if saved.replying_to is not None:
            quoted = describe(saved.replying_to, max_line=quote_chars, labels=labels)
            text = f"(respondiendo a {name(saved.replying_to)}: «{quoted}») {text}"
        lines.append(f"[{when:%d/%m %H:%M}] {name(saved)}: {text}")
    while sum(len(line) + 1 for line in lines) > max_chars and len(lines) > 1:
        lines.pop(0)
    return "\n".join(lines)


def count(settings: Settings, chat_key: str) -> int:
    with closing(_connect(settings)) as conn:
        return conn.execute("SELECT COUNT(*) FROM messages WHERE chat_key = ?", (chat_key,)).fetchone()[0]


def total_bytes(settings: Settings) -> int:
    with closing(_connect(settings)) as conn:
        return _used_bytes(conn)


def delete_chat(settings: Settings, chat_key: str) -> int:
    with closing(_connect(settings)) as conn:
        with conn:
            deleted = conn.execute("DELETE FROM messages WHERE chat_key = ?", (chat_key,)).rowcount
            conn.execute("DELETE FROM photos WHERE chat_key = ?", (chat_key,))
        conn.execute("PRAGMA incremental_vacuum")
    return deleted


# --- the size limit ----------------------------------------------------------------------------------------------

def trim(settings: Settings) -> int:
    """Deletes the oldest messages (of every chat) while the data is over HISTORY_MAX_MB, down to TRIM_TO of it.
    Returns how many were deleted."""
    limit = settings.HISTORY_MAX_MB * 1024 * 1024
    deleted = 0
    with closing(_connect(settings)) as conn:
        if _used_bytes(conn) <= limit:
            return 0
        while _used_bytes(conn) > limit * TRIM_TO:
            with conn:
                batch = conn.execute(
                    "DELETE FROM messages WHERE id IN (SELECT id FROM messages ORDER BY sent_at, id LIMIT ?)",
                    (_DELETE_BATCH,)).rowcount
            if batch <= 0:
                break
            deleted += batch
        with conn:
            conn.execute("DELETE FROM photos WHERE NOT EXISTS (SELECT 1 FROM messages m WHERE "
                         "m.chat_key = photos.chat_key AND m.message_id = photos.message_id)")
        conn.execute("PRAGMA incremental_vacuum")
    logger.info("HISTORY over %s MB: deleted the %s oldest messages", settings.HISTORY_MAX_MB, deleted)
    return deleted


def _trim_when_due(settings: Settings) -> None:
    global _last_trim
    with _trim_lock:
        now = time.monotonic()
        if now - _last_trim < TRIM_EVERY_SECONDS:
            return
        _last_trim = now
    try:
        trim(settings)
    except Exception:  # saving messages must never fail because of the cleanup
        logger.exception("HISTORY trim failed")
