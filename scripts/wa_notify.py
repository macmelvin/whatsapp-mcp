#!/usr/bin/env python3
"""macOS notifications for new incoming WhatsApp messages.

Plain local process: reads the bridges' SQLite stores read-only and posts
notifications with osascript. No network, no Claude/LLM calls.

Run by launchd every 60 seconds (see scripts/install-notifier.sh). Each run:
  * reads the watermark for each account (first run: watermark = now, so no
    history is notified),
  * fetches only recent rows (time-filtered), keeps incoming messages that are
    newer than the watermark, skips outgoing messages and newsletters,
  * posts one notification per message (capped per run), then advances the
    watermark.

Messages older than MAX_AGE_MIN at the time of the run are not notified
(e.g. a backlog delivered after the laptop was asleep); the watermark still
moves past them so they are never announced late.
"""

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

HOME = os.path.expanduser("~")
REPO = os.environ.get(
    "WA_REPO", os.path.join(HOME, "macmelvin", "whatsapp-mcp")
)
STATE_DIR = os.path.join(HOME, "Library", "Application Support", "wa-notify")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
LOG_FILE = os.path.join(STATE_DIR, "notify.log")

# label shown in the notification title -> bridge store database
ACCOUNTS = {
    "whatsapp": os.path.join(REPO, "whatsapp-bridge", "store", "messages.db"),
    "whatsapp-2": os.path.join(REPO, "whatsapp-bridge-2", "store", "messages.db"),
}

MAX_AGE_MIN = 30        # do not announce anything older than this
MAX_PER_RUN = 10        # cap notifications per account per run
LOOKBACK_DAYS = 2       # SQL pre-filter window (string prefix compare)
PREVIEW_CHARS = 200

TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(\.\d+)?\s*([+-]\d{2}:?\d{2}|Z)?"
)


def log(msg):
    os.makedirs(STATE_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"{stamp} {msg}\n")


def parse_ts(raw):
    """Parse the Go sqlite driver's TIMESTAMP text into an aware datetime."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(raw, tz=timezone.utc)
    m = TS_RE.match(str(raw))
    if not m:
        return None
    base = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
    tz_raw = m.group(3)
    if not tz_raw or tz_raw == "Z":
        tzinfo = timezone.utc
    else:
        digits = tz_raw.replace(":", "")
        sign = 1 if digits[0] == "+" else -1
        hours, mins = int(digits[1:3]), int(digits[3:5])
        tzinfo = timezone(sign * timedelta(hours=hours, minutes=mins))
    return base.replace(tzinfo=tzinfo)


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_state(state):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)


def open_ro(path):
    # read-only, never creates a database file
    uri = f"file:{path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def describe(content, media_type, filename):
    if content:
        text = " ".join(str(content).split())
        if len(text) > PREVIEW_CHARS:
            text = text[: PREVIEW_CHARS - 1] + "…"
        return text
    if media_type:
        label = {
            "image": "Photo",
            "video": "Video",
            "audio": "Audio message",
            "document": "Document",
            "sticker": "Sticker",
        }.get(media_type, media_type.capitalize())
        return f"[{label}]" + (f" {filename}" if filename else "")
    return "[message]"


def notify(title, subtitle, body):
    # arguments go through argv, never interpolated into the AppleScript source
    script = (
        "on run argv\n"
        "display notification (item 1 of argv) "
        "with title (item 2 of argv) subtitle (item 3 of argv)\n"
        "end run"
    )
    subprocess.run(
        ["/usr/bin/osascript", "-e", script, body, title, subtitle],
        check=False,
        timeout=15,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def process_account(label, db_path, state, now):
    acct = state.setdefault(label, {})
    if not os.path.exists(db_path):
        return 0

    if "watermark" not in acct:
        # first run for this account: start from now, announce nothing old
        acct["watermark"] = now.timestamp()
        acct["ids_at_watermark"] = []
        log(f"{label}: watermark initialised to now")
        return 0

    watermark = float(acct["watermark"])
    seen_at_mark = set(acct.get("ids_at_watermark", []))
    since = (now - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d")

    conn = open_ro(db_path)
    try:
        rows = conn.execute(
            """
            SELECT m.id, m.chat_jid, m.sender, m.content, m.timestamp,
                   m.is_from_me, m.media_type, m.filename,
                   COALESCE(c.name, m.chat_jid)
            FROM messages m
            LEFT JOIN chats c ON c.jid = m.chat_jid
            WHERE m.timestamp >= ?
            ORDER BY m.timestamp
            LIMIT 2000
            """,
            (since,),
        ).fetchall()
    finally:
        conn.close()

    examined = []  # every row newer than the watermark, incoming or not
    fresh = []     # the incoming ones we may announce
    for (mid, chat, sender, content, ts_raw, from_me, mtype, fname, chat_name) in rows:
        ts = parse_ts(ts_raw)
        if ts is None:
            continue
        epoch = ts.timestamp()
        key = f"{mid}|{chat}"
        if epoch < watermark or (epoch == watermark and key in seen_at_mark):
            continue
        examined.append((epoch, key))
        if from_me:
            continue
        if chat.endswith("@newsletter") or chat.endswith("@broadcast"):
            continue
        fresh.append((epoch, mid, chat, sender, content, mtype, fname, chat_name))

    announced = 0
    for epoch, mid, chat, sender, content, mtype, fname, chat_name in fresh:
        age_min = (now.timestamp() - epoch) / 60
        if age_min <= MAX_AGE_MIN and announced < MAX_PER_RUN:
            who = chat_name or sender or chat
            is_group = chat.endswith("@g.us")
            sender_name = sender if sender and is_group else None
            subtitle = who if not sender_name else f"{who} · {sender_name}"
            notify(f"WhatsApp ({label})", subtitle, describe(content, mtype, fname))
            announced += 1

    # advance the watermark past everything examined (incoming or not)
    if examined:
        last_epoch = max(e for e, _ in examined)
        last_keys = {k for e, k in examined if e == last_epoch}
        if last_epoch > watermark:
            acct["watermark"] = last_epoch
            acct["ids_at_watermark"] = sorted(last_keys)
        else:
            acct["ids_at_watermark"] = sorted(seen_at_mark | last_keys)
    log(f"{label}: examined {len(examined)} new rows, {len(fresh)} incoming, announced {announced}")
    return announced


def main():
    now = datetime.now(timezone.utc)
    state = load_state()
    try:
        for label, db_path in ACCOUNTS.items():
            process_account(label, db_path, state, now)
    except Exception as exc:  # keep launchd quiet, but leave a trace
        log(f"error: {exc!r}")
        save_state(state)
        return 1
    save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
