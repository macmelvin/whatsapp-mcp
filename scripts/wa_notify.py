#!/usr/bin/env python3
"""Per-message macOS notifications for incoming WhatsApp messages.

Runs as a plain local process (launchd agent com.whatsapp-mcp.notify). It reads
each bridge's local messages.db directly: no network, no Claude, no LLM.

- Only incoming messages (is_from_me = 0) in direct and group chats.
- Only messages newer than the last run. A per-account watermark (timestamp plus
  the ids already seen at that timestamp) lives in a small state file.
- First run for an account only records "now" as the starting point, so the
  existing history is never notified.
- One notification per message: title "<account> · <chat>", body "<sender>: <preview>".
  More than MAX_PER_RUN in one run collapses into a single summary.

Usage:
  wa_notify.py              normal run (what launchd calls every minute)
  wa_notify.py --dry-run    print what would be sent; no notifications, no state change
  wa_notify.py --test       send one test notification and exit
  wa_notify.py --loop       run forever, checking every POLL_SECONDS (5); used by launchd
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
# WA_NOTIFY_ROOT lets a test point at a copy of the bridge stores.
ROOT = Path(os.environ.get("WA_NOTIFY_ROOT", REPO))
BRIDGE_STORES = {
    "whatsapp": ROOT / "whatsapp-bridge/store",
    "whatsapp-2": ROOT / "whatsapp-bridge-2/store",
}
ACCOUNTS = {name: store / "messages.db" for name, store in BRIDGE_STORES.items()}
STATE_DIR = Path(
    os.environ.get("WA_NOTIFY_STATE", Path.home() / "Library/Application Support/whatsapp-notify")
)
STATE = STATE_DIR / "state.json"
INCLUDE_GROUPS = os.environ.get("WA_NOTIFY_GROUPS", "1") == "1"
MAX_PER_RUN = 5
POLL_SECONDS = int(os.environ.get("WA_NOTIFY_POLL", "5"))
PREVIEW = 100
# Same group muted in scripts/wa_check.py.
MUTED = {"6587565668-1621651733@g.us"}
# Newsletters and status broadcasts do not match these, so they are never read.
CHAT_SUFFIXES = ("@lid", "@s.whatsapp.net") + (("@g.us",) if INCLUDE_GROUPS else ())
MEDIA_LABEL = {"image": "[image]", "video": "[video]", "audio": "[audio]",
               "document": "[document]", "sticker": "[sticker]"}


def open_db(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)


def seen_keys_at(con: sqlite3.Connection, ts: str) -> list[str]:
    rows = con.execute("SELECT chat_jid, id FROM messages WHERE timestamp = ?", (ts,)).fetchall()
    return sorted(f"{chat}|{mid}" for chat, mid in rows)


def incoming_since(con: sqlite3.Connection, since: str):
    where = " OR ".join("m.chat_jid LIKE ?" for _ in CHAT_SUFFIXES)
    sql = f"""SELECT m.id, m.chat_jid, m.sender, m.content, m.media_type, m.timestamp, c.name
              FROM messages m LEFT JOIN chats c ON c.jid = m.chat_jid
              WHERE m.is_from_me = 0 AND m.timestamp >= ? AND ({where})
              ORDER BY m.timestamp, m.rowid"""
    return con.execute(sql, [since, *[f"%{s}" for s in CHAT_SUFFIXES]]).fetchall()


def chat_activity_since(con: sqlite3.Connection, since: str):
    """Chats whose last-activity time moved past `since` but have no stored message at that time.

    The bridge updates a chat's last-message time before it checks whether the message
    has readable text or media. A non-text message (template, list, button reply, ...)
    therefore leaves a chat moved forward with no matching row in messages.
    """
    where = " OR ".join("c.jid LIKE ?" for _ in CHAT_SUFFIXES)
    sql = f"""SELECT c.jid, c.name, c.last_message_time FROM chats c
              WHERE c.last_message_time > ? AND ({where})
              AND NOT EXISTS (SELECT 1 FROM messages m
                              WHERE m.chat_jid = c.jid AND m.timestamp = c.last_message_time)
              ORDER BY c.last_message_time"""
    return con.execute(sql, [since, *[f"%{s}" for s in CHAT_SUFFIXES]]).fetchall()


def latest_chat_activity(con: sqlite3.Connection, since: str | None) -> str | None:
    where = " OR ".join("c.jid LIKE ?" for _ in CHAT_SUFFIXES)
    floor = since or ""
    row = con.execute(
        f"SELECT max(c.last_message_time) FROM chats c WHERE c.last_message_time > ? AND ({where})",
        [floor, *[f"%{s}" for s in CHAT_SUFFIXES]],
    ).fetchone()
    return row[0] or since


def sender_name(con: sqlite3.Connection, wa_con: sqlite3.Connection | None, user: str) -> str:
    jids = (f"{user}@lid", f"{user}@s.whatsapp.net")
    for jid in jids:
        row = con.execute("SELECT name FROM chats WHERE jid = ?", (jid,)).fetchone()
        if row and row[0]:
            return row[0]
    if wa_con is not None:
        # Contact names stored by the bridge (whatsmeow_contacts in whatsapp.db).
        for jid in jids:
            row = wa_con.execute(
                """SELECT coalesce(nullif(full_name, ''), nullif(push_name, ''), nullif(first_name, ''))
                   FROM whatsmeow_contacts WHERE their_jid = ?""", (jid,)).fetchone()
            if row and row[0]:
                return row[0]
    return user


def preview(content: str | None, media: str | None) -> str:
    text = " ".join((content or "").split())
    if not text:
        text = MEDIA_LABEL.get(media or "", f"[{media}]" if media else "(no text)")
    return text if len(text) <= PREVIEW else text[: PREVIEW - 1] + "…"


def describe(con, wa_con, account, chat, sender, content, media, chat_name) -> tuple[str, str] | None:
    if chat in MUTED:
        return None
    if chat.endswith("@g.us"):
        group = chat_name or chat.split("@")[0]
        who = sender_name(con, wa_con, sender or "")
        return f"{account} · {group}", f"{who}: {preview(content, media)}"
    name = chat_name or chat.split("@")[0]
    return f"{account} · {name}", preview(content, media)


def notify(title: str, body: str) -> None:
    # Arguments go through argv, so quotes or dashes in messages cannot break the script.
    subprocess.run(
        ["osascript", "-e", "on run argv",
         "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
         "-e", "end run", title, body],
        check=False,
    )


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2))
    os.replace(tmp, STATE)


def main(argv: list[str]) -> int:
    dry = "--dry-run" in argv
    if "--test" in argv:
        notify("whatsapp-notify", "Test: incoming WhatsApp alerts are working.")
        print("sent test notification")
        return 0

    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    new_state: dict = {}
    pending: list[tuple[str, str]] = []

    for account, db in ACCOUNTS.items():
        if not db.exists():
            print(f"{account}: database missing at {db}", file=sys.stderr)
            if account in state:
                new_state[account] = state[account]
            continue
        try:
            con = open_db(db)
        except sqlite3.Error as e:
            print(f"{account}: cannot open database ({e}); skipped this run", file=sys.stderr)
            if account in state:
                new_state[account] = state[account]
            continue
        wa_db = BRIDGE_STORES[account] / "whatsapp.db"
        wa_con = open_db(wa_db) if wa_db.exists() else None
        try:
            last = state.get(account)
            if not last or not last.get("ts"):
                # First run: start from now, notify nothing.
                ts = con.execute("SELECT max(timestamp) FROM messages").fetchone()[0]
                activity = latest_chat_activity(con, None)
                new_state[account] = {"ts": ts, "seen": seen_keys_at(con, ts) if ts else [],
                                      "activity": activity}
                print(f"{account}: starting watermark at {ts}")
                continue

            # Unreadable messages: chat moved forward with no stored message (see chat_activity_since).
            # A state file from before this check has no "activity" key: start it from now, no alerts.
            if last.get("activity"):
                for jid, name, _t in chat_activity_since(con, last["activity"]):
                    if jid in MUTED:
                        continue
                    label = name or jid.split("@")[0]
                    pending.append((f"{account} · {label}",
                                    "New message, but its content couldn't be read"))
                activity = latest_chat_activity(con, last["activity"])
            else:
                activity = latest_chat_activity(con, None)

            rows = incoming_since(con, last["ts"])
            seen = set(last.get("seen", []))
            for mid, chat, sender, content, media, ts, chat_name in rows:
                if f"{chat}|{mid}" in seen:
                    continue
                msg = describe(con, wa_con, account, chat, sender, content, media, chat_name)
                if msg:
                    pending.append(msg)

            # Advance the watermark to the newest row seen; keep ids at that timestamp.
            new_ts = max([r[5] for r in rows] + [last["ts"]])
            new_seen = sorted(f"{r[1]}|{r[0]}" for r in rows if r[5] == new_ts)
            if new_ts == last["ts"]:
                new_seen = sorted(set(new_seen) | seen)
            new_state[account] = {"ts": new_ts, "seen": new_seen, "activity": activity}
        finally:
            con.close()
            if wa_con is not None:
                wa_con.close()

    if len(pending) > MAX_PER_RUN:
        senders = sorted({t for t, _ in pending})
        pending = [(f"{len(pending)} new WhatsApp messages", ", ".join(senders)[:200])]

    for title, body in pending:
        print(f"NOTIFY {title} | {body}")
        if not dry:
            notify(title, body)

    if not dry:
        save_state(new_state)
    return 0


if __name__ == "__main__":
    if "--loop" in sys.argv:
        # Long-running mode for launchd (KeepAlive): check every POLL_SECONDS.
        while True:
            try:
                main([])
            except Exception as e:  # keep the loop alive; the error goes to the log
                print(f"error: {e}", file=sys.stderr)
            time.sleep(POLL_SECONDS)
    sys.exit(main(sys.argv[1:]))
