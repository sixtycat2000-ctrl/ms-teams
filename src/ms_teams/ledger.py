"""Local-only schema, outbound provenance and archive event cursors."""

from __future__ import annotations

import hashlib
import os
import time
from contextlib import closing

from . import config


def install(con):
    # One statement at a time so the migration remains in its caller's transaction.
    for sql in (
        """CREATE TABLE IF NOT EXISTS outbound (
           seq INTEGER PRIMARY KEY, accepted_ms INTEGER NOT NULL, account_upn TEXT NOT NULL,
           chat_id TEXT NOT NULL, message_id TEXT, parent_id TEXT NOT NULL,
           operation TEXT NOT NULL, agent TEXT NOT NULL, attribution TEXT NOT NULL,
           UNIQUE(account_upn,chat_id,message_id))""",
        "CREATE INDEX IF NOT EXISTS outbound_time ON outbound(accepted_ms)",
        """CREATE TABLE IF NOT EXISTS message_events(
           seq INTEGER PRIMARY KEY AUTOINCREMENT, account_upn TEXT NOT NULL,
           chat_id TEXT NOT NULL, message_id TEXT NOT NULL, kind TEXT NOT NULL,
           mentions_me INTEGER NOT NULL, observed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
        "CREATE INDEX IF NOT EXISTS events_account ON message_events(account_upn,seq)",
        """CREATE TABLE IF NOT EXISTS catchup (
            account_upn TEXT NOT NULL, chat_id TEXT NOT NULL, cursor TEXT NOT NULL,
            newest INTEGER NOT NULL, PRIMARY KEY(account_upn,chat_id))""",
        """CREATE TABLE IF NOT EXISTS page_observations (
           run_id INTEGER PRIMARY KEY, pages INTEGER NOT NULL, first_changed INTEGER NOT NULL,
           later_changed INTEGER NOT NULL, later_pulls INTEGER NOT NULL,
           recovery INTEGER NOT NULL, gaps INTEGER NOT NULL)""",
        "INSERT OR IGNORE INTO schema_meta(key,value) VALUES('event_epoch',lower(hex(randomblob(8))))",
    ):
        con.execute(sql)
    fields = (
        "text_readable",
        "edited_at",
        "deleted",
        "mentions_me",
        "attachment_count",
        "reactions_json",
        "reply_to_id",
    )
    different = " OR ".join(f"NEW.{f} IS NOT OLD.{f}" for f in fields)
    for op, ref, condition, kind in [
        ("INSERT", "NEW", "", "CASE WHEN NEW.deleted THEN 'deleted' ELSE 'added' END"),
        (
            "UPDATE",
            "NEW",
            "WHEN " + different,
            "CASE WHEN NEW.deleted THEN 'deleted' ELSE 'updated' END",
        ),
        ("DELETE", "OLD", "WHEN NOT OLD.deleted", "'deleted'"),
    ]:
        con.execute(f"""CREATE TRIGGER IF NOT EXISTS journal_{op} AFTER {op} ON messages
          {condition} BEGIN
          INSERT INTO message_events(account_upn,chat_id,message_id,kind,mentions_me)
          VALUES({ref}.account_upn,{ref}.chat_id,{ref}.message_id,{kind},{ref}.mentions_me);
          END""")


def origin(args):
    explicit = getattr(args, "agent", None)
    if explicit is not None:
        return explicit, "explicit"
    if os.environ.get("MS_TEAMS_AGENT"):
        return os.environ["MS_TEAMS_AGENT"], "environment"
    for key, name in (("CODEX_THREAD_ID", "codex"), ("CLAUDECODE", "claude")):
        if os.environ.get(key):
            return name, "detected"
    return "", "unattributed"


def record(args, account, chat, mid, parent=""):
    """Called after server acceptance only. Never cause a retry of an accepted write."""
    from . import sink

    agent, method = origin(args)
    try:
        with closing(sink.open_sink_db()) as con, con:
            con.execute(
                """INSERT INTO outbound(accepted_ms,account_upn,chat_id,message_id,parent_id,operation,agent,attribution)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(account_upn,chat_id,message_id) DO NOTHING""",
                (
                    int(time.time() * 1000),
                    account,
                    chat,
                    mid or None,
                    parent or "",
                    "reply" if parent else "send",
                    agent,
                    method,
                ),
            )
        return {"recorded": True, "agent": agent or None, "attribution": method}
    except Exception:
        return {
            "recorded": False,
            "warning": "Accepted by Teams. Local attribution failed. Do not resend.",
        }


def account_for(con, account):
    if account:
        return account
    accounts = con.execute("""SELECT DISTINCT account_upn FROM (
       SELECT account_upn FROM chats UNION SELECT account_upn FROM messages
       UNION SELECT account_upn FROM outbound UNION SELECT account_upn FROM message_events)
       WHERE account_upn<>'' LIMIT 2""").fetchall()
    if len(accounts) > 1:
        raise config.CliError(
            {"error": "ambiguous", "message": "Choose an archive with --account UPN."},
            2,
        )
    return accounts[0][0] if accounts else ""


def event_page(con, args, cursor):
    from .brief_filters import _resolve_chat

    account = account_for(con, args.account)
    epoch = con.execute(
        "SELECT value FROM schema_meta WHERE key='event_epoch'"
    ).fetchone()[0]
    prefix = (
        epoch + "." + hashlib.sha256(account.casefold().encode()).hexdigest()[:12] + "."
    )
    high = con.execute("SELECT coalesce(max(seq),0) FROM message_events").fetchone()[0]
    if cursor is None:
        after = high if args.cmd == "watch" else 0
    else:
        seq = cursor.removeprefix(prefix)
        if (
            (cursor != "0" and not cursor.startswith(prefix))
            or len(seq) > 19
            or not seq.isascii()
            or not seq.isdigit()
            or int(seq) > high
        ):
            raise config.CliError(
                {
                    "error": "invalid_cursor",
                    "message": "Archive or account changed. Re-read the snapshot and restart at 0.",
                }
            )
        after = int(seq)
    where = ["e.seq>?", "e.account_upn=? COLLATE NOCASE"]
    params = [after, account]
    if args.chat:
        where.append("e.chat_id=?")
        params.append(_resolve_chat(con, args.chat))
    if args.mentions:
        where.append("e.mentions_me=1")
    if args.contains:
        where.append("m.deleted=0 AND instr(lower(m.text_readable),lower(?))>0")
        params.append(args.contains)
    rows = con.execute(
        f"""SELECT e.seq,e.kind,e.chat_id AS chat,e.message_id AS id,e.mentions_me,
        e.observed_at FROM message_events e LEFT JOIN messages m
        ON m.chat_id=e.chat_id AND m.message_id=e.message_id AND m.account_upn=e.account_upn
        WHERE {" AND ".join(where)} ORDER BY e.seq LIMIT ?""",
        (*params, args.limit + 1),
    ).fetchall()
    more = len(rows) > args.limit
    return {
        "source": "archive",
        "api_calls": 0,
        "events": [dict(r) for r in rows[: args.limit]],
        "next_cursor": prefix + str(rows[args.limit - 1]["seq"] if more else high),
        "has_more": more,
    }


def events(con, args):
    cursor = args.since_cursor
    until = time.monotonic() + args.timeout
    version = None
    while True:
        current = con.execute("PRAGMA data_version").fetchone()[0]
        if current != version:
            version = current
            con.execute("BEGIN")
            try:
                page = event_page(con, args, cursor)
            finally:
                con.rollback()
            cursor = page["next_cursor"]
        remaining = until - time.monotonic()
        if page["events"] or remaining <= 0:
            return page
        time.sleep(min(1, remaining))
