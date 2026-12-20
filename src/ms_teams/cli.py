"""Self-explanatory CLI parser and `ms-teams` entry point."""

from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime

from . import commands, personal
from .config import CLI_VERSION, FEEDS, STATE, TEAMS_WEB_URL, CliError
from .formatting import emit
from .routes import TeamsParser
from .skill import AGENT_HELP_EPILOG, cmd_skill


# --- Argument validators ---

def page_limit(value: str) -> int:
    count = int(value)
    if not 1 <= count <= 200:
        raise argparse.ArgumentTypeError("choose a limit between 1 and 200")
    return count


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("choose a positive integer (>= 1)")
    return number


def nonnegative(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("choose a non-negative number")
    return number


def number_id(value: str) -> str:
    if not re.fullmatch(r"[0-9]+", value):
        raise argparse.ArgumentTypeError("message ID must be numeric")
    return value


def invite_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("use ISO 8601, for example 2026-11-24T12:00:00+08:00") from exc
    if parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError("include a timezone offset or Z")
    return parsed


def invite_email(value: str) -> str:
    address = value.strip()
    if not re.fullmatch(r"[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+", address):
        raise argparse.ArgumentTypeError("use one full email address per --attendee")
    return address


def _dispatch_sink(args) -> None:
    # Lazy import so DuckDB is only loaded when sink commands actually run.
    from . import sink
    sink.cmd_sink(args)


def _register_sink_commands(sub, common) -> None:
    sink = sub.add_parser("sink", parents=[common], help="Local SQLite (FTS5) + DuckDB message sink, search, analytics & on-demand media")
    sink_sub = sink.add_subparsers(dest="sink_cmd", required=True)

    from . import brief
    brief.register(sink_sub, common, _dispatch_sink, positive_int, nonnegative, page_limit)

    s_sync = sink_sub.add_parser("sync", parents=[common], help="Incremental delta sync of Teams chats & readable messages into local SQLite sink")
    s_sync.add_argument("--account", default="", help="Signed-in account name or email")
    s_sync.add_argument("--chats", type=positive_int, default=60, help="Max recent chats to scan (default: 60)")
    s_sync.add_argument("--max-chat-pages", type=positive_int, default=2, help="Max conversation list pages (default: 2)")
    s_sync.add_argument("--max-pages-per-chat", type=positive_int, default=3, help="Max message pages per changed chat (default: 3)")
    s_sync.add_argument("--force", action="store_true", help="Ignore high watermark and re-pull latest page for active chats")
    s_sync.add_argument("--reconcile-hours", type=nonnegative, default=0, help="Re-pull chats active within the last N hours to capture edits/reactions")
    s_sync.add_argument("--scheduled", action="store_true", help="Background scheduled mode (respects 6h backoff after Day-7 2FA expiry)")
    s_sync.add_argument("--dry-run", action="store_true", help="Preview sync plan without network or DB writes")
    s_sync.add_argument("--adaptive", action="store_true", help="Use learned intervals for scheduled polls only")
    s_sync.set_defaults(func=_dispatch_sink)

    s_back = sink_sub.add_parser("backfill", parents=[common], help="Resumable historical backfill into local sink")
    s_back.add_argument("--days", type=positive_int, default=30, help="Backfill messages going back N days (default: 30)")
    s_back.add_argument("--chat", default="", help="Optional specific conversation ID to backfill")
    s_back.add_argument("--account", default="", help="Signed-in account name or email")
    s_back.add_argument("--chats", type=positive_int, default=25, help="Max incomplete chats per backfill run (default: 25)")
    s_back.add_argument("--max-pages-per-chat", type=positive_int, default=10, help="Max pages per chat per run (default: 10)")
    s_back.add_argument("--dry-run", action="store_true", help="Preview backfill plan without network or DB writes")
    s_back.set_defaults(func=_dispatch_sink)

    policy = sink_sub.add_parser("policy", parents=[common], help="Show schedule and current local polling decision")
    policy.set_defaults(func=_dispatch_sink)

    s_status = sink_sub.add_parser("status", parents=[common], help="Show local sink DB size, row counts, blob cache, DuckDB & last sync run")
    s_status.set_defaults(func=_dispatch_sink)

    savings = sink_sub.add_parser("savings", parents=[common], help="Measured adaptive sync API attempts and estimated savings")
    savings.add_argument("--days", type=positive_int, default=7)
    savings.set_defaults(func=_dispatch_sink)

    report = sink_sub.add_parser("cadence", parents=[common], help="Offline replay of adaptive vs 15-minute polling")
    report.add_argument("--days", type=positive_int, default=14)
    report.set_defaults(func=_dispatch_sink)

    recent = sink_sub.add_parser("recent", parents=[common], help="Bounded offline message previews with sync age")
    recent.add_argument("--since", default="24h")
    recent.add_argument("--chat", default="", help="Exact archived chat ID")
    recent.add_argument("--mentions", action="store_true")
    recent.add_argument("--limit", type=positive_int, default=20)
    recent.add_argument("--chars", type=positive_int, default=180)
    recent.add_argument("--max-age-sec", type=nonnegative, help="Withhold rows unless last poll was successful and within this age")
    recent.add_argument("--compact", action="store_true", help="Lossless JSON table with deduplicated chat references")
    recent.add_argument("--cursor", default="", help="Resume with next_cursor using the same filters")
    tags = recent.add_mutually_exclusive_group()
    tags.add_argument("--etag", action="store_true", help="Include a reusable preview fingerprint (JSON)")
    tags.add_argument("--if-none-match", help="Return only metadata if this preview fingerprint still matches")
    recent.set_defaults(func=_dispatch_sink)

    batch = sink_sub.add_parser("batch", parents=[common], help="Read up to 32 offline recent queries from a JSON array on stdin")
    batch.set_defaults(func=_dispatch_sink)

    s_search = sink_sub.add_parser("search", parents=[common], help="Instant offline FTS5 search (EN + CJK) across entire local archive")
    s_search.add_argument("query", help="Search phrase (uses FTS5 trigram for >=3 chars, LIKE for 1-2 chars)")
    s_search.add_argument("--chat", default="", help="Filter by conversation ID or title substring")
    s_search.add_argument("--person", default="", help="Filter by sender name substring or OID")
    s_search.add_argument("--folder", default="", help="Filter by Teams sidebar folder name substring (e.g. Favorites, OKR2026)")
    s_search.add_argument("--favorites", action="store_true", help="Filter to chats in your Favorites folder")
    s_search.add_argument("--since", default="", help="Relative duration (e.g. 7d, 30d) or ISO date/time")
    s_search.add_argument("--limit", type=page_limit, default=30)
    s_search.set_defaults(func=_dispatch_sink)

    s_stats = sink_sub.add_parser("stats", parents=[common], help="Analytics & meta-metrics powered by DuckDB")
    s_stats.add_argument("--days", type=positive_int, default=30, help="Lookback window in days (default: 30)")
    s_stats.add_argument("--by", choices=("overview", "chat", "folder", "person", "day", "dept", "latency"), default="overview")
    s_stats.add_argument("--limit", type=page_limit, default=15)
    s_stats.add_argument("--engine", choices=("duckdb", "sqlite"), default="duckdb")
    s_stats.set_defaults(func=_dispatch_sink)

    s_query = sink_sub.add_parser("query", parents=[common], help="Run a read-only SQL query against the local sink (DuckDB or SQLite)")
    s_query.add_argument("sql", help="Read-only SELECT/WITH/DESCRIBE/SUMMARIZE query")
    s_query.add_argument("--engine", choices=("duckdb", "sqlite"), default="duckdb")
    s_query.add_argument("--limit", type=positive_int, default=200)
    s_query.set_defaults(func=_dispatch_sink)

    s_fetch = sink_sub.add_parser("fetch", parents=[common], help="Download indexed attachments on demand into local SHA-256 blob store")
    s_fetch.add_argument("--attachment", default="", help="Attachment ID from sink attachments table")
    s_fetch.add_argument("--chat", default="", help="Optional conversation ID")
    s_fetch.add_argument("--message", default="", help="Message ID to fetch all attachments for")
    s_fetch.add_argument("--out", default="", help="Override blob output directory (default: ~/.local/state/ms-teams/blobs)")
    s_fetch.add_argument("--account", default="", help="Signed-in account name or email")
    s_fetch.add_argument("--dry-run", action="store_true", help="List matching attachments without downloading")
    s_fetch.set_defaults(func=_dispatch_sink)

    s_exp = sink_sub.add_parser("export", parents=[common], help="Export local sink table to Parquet (DuckDB) or JSONL")
    s_exp.add_argument("--format", choices=("parquet", "jsonl"), default="parquet")
    s_exp.add_argument("--table", choices=("messages", "chats", "people", "attachments", "sync_runs"), default="messages")
    s_exp.add_argument("--since", default="", help="Optional --since filter (for messages table)")
    s_exp.add_argument("--out", required=True, help="Output file path")
    s_exp.add_argument("--dry-run", action="store_true", help="Preview export without writing")
    s_exp.set_defaults(func=_dispatch_sink)

    s_sched = sink_sub.add_parser("schedule", parents=[common], help="Manage user LaunchAgent for background incremental sync (no sudo)")
    s_sched.add_argument("schedule_action", nargs="?", choices=("status", "install", "uninstall"), default="status")
    s_sched.add_argument("--interval", type=positive_int, default=900, help="Sync interval in seconds (default: 900 = 15m, min: 300)")
    s_sched.add_argument("--dry-run", action="store_true", help="Preview LaunchAgent changes without applying")
    s_sched.add_argument("--adaptive", action="store_true", help="Learn polling intervals on 900s ticks")
    s_sched.set_defaults(func=_dispatch_sink)

    s_mig = sink_sub.add_parser("migrate", parents=[common], help="Apply pending SQLite schema/view migrations safely (with pre-migration online backup)")
    s_mig.add_argument("--dry-run", action="store_true", help="Preview pending migrations without modifying sink.db")
    s_mig.set_defaults(func=_dispatch_sink)

    s_doc = sink_sub.add_parser("doctor", parents=[common], help="Verify sink DB integrity, schema version, FTS5 parity, blobs, and backups")
    s_doc.add_argument("--rebuild-fts", action="store_true", help="Rebuild the FTS5 trigram index in place")
    s_doc.set_defaults(func=_dispatch_sink)


def _register_teams_commands(sub, common) -> None:
    inbox = sub.add_parser("inbox", parents=[common], help="One-call triage: unread chats, recent mentions, and upcoming meetings")
    inbox.add_argument("--account", default="", help="Signed-in account name or email")
    inbox.add_argument("--limit", type=page_limit, default=15, help="Max unread chats to return (default: 15)")
    inbox.add_argument("--mentions", type=page_limit, default=10, help="Max recent mentions to return (default: 10)")
    inbox.add_argument("--days", type=positive_int, default=1, help="Calendar lookahead in days (default: 1)")
    inbox.set_defaults(func=commands.cmd_inbox)

    history = sub.add_parser("history", parents=[common], help="Read recent chat messages")
    history.add_argument("--limit", type=page_limit, default=20)
    history.add_argument("--since", default="", help="Only messages since relative duration (e.g. 2h, 24h, 7d) or ISO date/time")
    history.add_argument("--max-pages", type=positive_int, default=5, help="Max pages to scan when --since is set (default: 5, max: 20)")
    history.add_argument("--cursor", default="", help="next_cursor from the previous page")
    history.set_defaults(func=commands.cmd_history)

    search = sub.add_parser("live-search", parents=[common], help="Search a page of messages within one conversation or recent chats")
    search.add_argument("--query", required=True, help="Text to find")
    search.add_argument("--limit", type=page_limit, default=50, help="Number of recent messages to search")
    search.add_argument("--cursor", default="", help="next_cursor from the previous page")
    search.set_defaults(func=commands.cmd_search, cmd="search")

    shared = sub.add_parser("shared-links", parents=[common], help="Extract links present in a page of conversation history")
    shared.add_argument("--limit", type=page_limit, default=50)
    shared.add_argument("--cursor", default="", help="next_cursor from the previous page")
    shared.set_defaults(func=commands.cmd_shared_links)

    files_cmd = sub.add_parser("files", parents=[common], help="List file and image attachments in a conversation")
    files_cmd.add_argument("--limit", type=page_limit, default=50)
    files_cmd.add_argument("--cursor", default="", help="next_cursor from the previous page")
    files_cmd.set_defaults(func=commands.cmd_files)

    download = sub.add_parser("download", parents=[common], help="Download file or image attachments from a message")
    download.add_argument("--message", required=True, type=number_id, help="Message ID containing attachments")
    download.add_argument("--name", default="", help="Optional filename or attachment ID substring filter")
    download.add_argument("--out", default=".", help="Output directory or file path (default: current directory)")
    download.add_argument("--dry-run", action="store_true", help="List matched attachments without downloading")
    download.set_defaults(func=commands.cmd_download)

    reads = [history, search, shared, files_cmd, download]
    for name, help_text in (
        ("message", "Read a single message"),
        ("chat-info", "Show hydrated conversation details"),
        ("members", "List conversation members (hydrated names/emails)"),
        ("annotations", "Read message reactions and annotations"),
        ("read-positions", "Read conversation read positions"),
    ):
        command = sub.add_parser(name, parents=[common], help=help_text)
        command.set_defaults(func=commands.cmd_read_chat)
        if name in {"message", "annotations"}:
            options = {"action": "append"} if name == "annotations" else {}
            command.add_argument("--message", required=True, type=number_id, **options)
        if name == "members":
            command.add_argument("--raw", action="store_true", help="Return raw Teams member payload without directory hydration")
        reads.append(command)

    for command in reads:
        command.add_argument("--account", default="", help="Signed-in account name or email")
        selector = command.add_mutually_exclusive_group(required=True)
        selector.add_argument("--chat", help="Conversation ID")
        selector.add_argument("--person", help="Exact directory name, alias, or email for an existing 1:1")
        if command is search:
            selector.add_argument("--recent-chats", type=int, choices=range(1, 21), metavar="N", help="Search up to N recent conversations (1-20)")

    feed = sub.add_parser("feed", parents=[common], help="Read your Teams mentions, saved messages, and other personal feeds")
    feed.add_argument("feed", choices=list(FEEDS))
    feed.add_argument("--account", default="", help="Signed-in account name or email")
    feed.add_argument("--limit", type=page_limit, default=20)
    feed.add_argument("--cursor", default="", help="next_cursor from the previous page")
    feed.set_defaults(func=commands.cmd_feed)

    recent_teams = sub.add_parser("recent-teams", parents=[common], help="Discover teams from channels in your recent activity")
    recent_teams.add_argument("--account", default="", help="Signed-in account name or email")
    recent_teams.add_argument("--limit", type=page_limit, default=30, help="Entries to inspect per activity feed")
    recent_teams.set_defaults(func=commands.cmd_recent_teams)

    channels = sub.add_parser("channels", parents=[common], help="List visible channels for a known team ID")
    channels.add_argument("--account", default="", help="Signed-in account name or email")
    channels.add_argument("--team", required=True, help="Team group ID from ms-teams recent-teams")
    channels.set_defaults(func=commands.cmd_channels)

    calendar = sub.add_parser("calendar", parents=[common], help="List upcoming Teams calendar events")
    calendar.add_argument("--account", default="", help="Signed-in account name or email")
    calendar.add_argument("--start", help="Start of the window, ISO date/time (local time if no timezone is supplied)")
    calendar.add_argument("--end", help="End of the window, ISO date/time (local time if no timezone is supplied). Both edges are inclusive: a meeting that starts at --end or ends at --start is listed")
    cal_quick = calendar.add_mutually_exclusive_group()
    cal_quick.add_argument("--today", action="store_true", help="Show today's events in local timezone")
    cal_quick.add_argument("--tomorrow", action="store_true", help="Show tomorrow's events in local timezone")
    cal_quick.add_argument("--days", type=positive_int, help="Show events from now through the next N days")
    calendar.add_argument("--limit", type=page_limit, default=20)
    calendar.add_argument("--offset", type=nonnegative, default=0)
    calendar.set_defaults(func=commands.cmd_calendar)

    invite = sub.add_parser("invite", parents=[common], help="Send a calendar invitation with or without a Teams meeting")
    invite.add_argument("--account", default="", help="Signed-in organizer account name or email")
    invite.add_argument("--subject", required=True, help="Meeting title")
    invite.add_argument("--start", required=True, type=invite_time, help="ISO 8601 start with a timezone offset")
    invite.add_argument("--end", required=True, type=invite_time, help="ISO 8601 end with a timezone offset")
    invite.add_argument("--attendee", required=True, action="append", type=invite_email, help="Required attendee email; repeat for each attendee")
    invite.add_argument("--body", default="", help="Optional invite text, or - to read stdin")
    invite.add_argument("--format", choices=("markdown", "html", "text"), default="markdown", help="Invite body format: markdown (default), html, or text")
    invite.add_argument("--no-online", action="store_true", help="Send a calendar invitation without a Teams join link")
    invite.add_argument("--dry-run", action="store_true", help="Preview times, attendees, and online status")
    invite.set_defaults(func=commands.cmd_invite)

    tabs = sub.add_parser("meeting-tabs", parents=[common], help="List tabs in a Teams meeting")
    tabs.add_argument("--account", default="", help="Signed-in account name or email")
    tabs.add_argument("--chat", required=True, help="Meeting chat ID from ms-teams calendar")
    tabs.set_defaults(func=commands.cmd_meeting_tabs)

    group = sub.add_parser("group-create", parents=[common], help="Create a group chat from exact directory contacts")
    group.add_argument("--account", default="", help="Signed-in account name or email")
    group.add_argument("--person", action="append", required=True, help="Exact contact; repeat for each member")
    group.add_argument("--topic", default="", help="Optional group chat name")
    group.add_argument("--dry-run", action="store_true", help="Resolve contacts without creating the group")
    group.set_defaults(func=commands.cmd_group_create)

    for name, help_text in (
        ("edit", "Edit a text message you sent"),
        ("delete", "Soft-delete a message you sent"),
        ("react", "Add or remove a message reaction"),
        ("bookmark", "Save or unsave a message"),
        ("mark-read", "Mark a conversation read through a message"),
        ("reply", "Reply to the root message of a channel thread"),
    ):
        command = sub.add_parser(name, parents=[common], help=help_text)
        command.add_argument("--account", default="", help="Signed-in account name or email")
        command.add_argument("--chat", required=True, help="Conversation ID")
        command.add_argument("--message", required=True, type=number_id, help="Message ID")
        command.add_argument("--dry-run", action="store_true", help="Preview without a write")
        if name in {"edit", "reply"}:
            command.add_argument("--text", required=True, help="Text to send, or - to read stdin")
            command.add_argument("--format", choices=("markdown", "html", "text"), default="markdown")
        if name == "reply":
            personal.attribution(command)
            command.add_argument("--mention", action="append", default=[], help="Person to @mention (repeat for multiple)")
        if name in {"react", "bookmark"}:
            command.add_argument("--remove", action="store_true", help="Remove instead of adding")
        if name == "react":
            command.add_argument("--emoji", required=True, help="Teams reaction key, for example like")
        if name == "bookmark":
            command.add_argument("--root", type=number_id, help="Parent post ID when saving a channel reply")
        command.set_defaults(func=commands.cmd_message_action)


def build_parser() -> argparse.ArgumentParser:
    # Every command takes these two. The automatic-refresh switches below only matter where tickets are used.
    store = argparse.ArgumentParser(add_help=False)
    store.add_argument("--output", choices=("json", "pretty", "text"), default=argparse.SUPPRESS, help="Output format: json (default), pretty, or text")
    store.add_argument("--source", choices=("auto", "teams-desktop", "ego-lite", "chrome", "edge"), default=argparse.SUPPRESS, help="Cookie store source (default: auto)")
    common = argparse.ArgumentParser(add_help=False, parents=[store])
    common.add_argument("--auto-refresh", dest="auto_refresh", action="store_true", default=argparse.SUPPRESS, help="Enable automatic headless refresh on expired tokens (default: enabled)")
    common.add_argument("--no-auto-refresh", dest="auto_refresh", action="store_false", default=argparse.SUPPRESS, help="Disable automatic silent refresh")

    parser = TeamsParser(
        prog="ms-teams",
        parents=[common],
        description="Microsoft 365 Teams chat, calendar, file, and local analytics CLI",
        epilog=AGENT_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.root_help = True
    parser.add_argument("--version", "-v", action="version", version=f"%(prog)s {CLI_VERSION}")
    sub = parser.add_subparsers(dest="cmd", required=False)

    skill = sub.add_parser("skill", parents=[common], help="Print the embedded AI Agent usage guide (or install SKILL.md)")
    skill.add_argument("skill_action", nargs="?", choices=("show", "install"), default="show")
    skill.add_argument("--stub", action="store_true", help="Print the compact SKILL.md bootstrap stub")
    skill.add_argument("--dry-run", action="store_true", help="Preview skill install without writing files")
    skill.set_defaults(func=cmd_skill)

    who = sub.add_parser("whoami", parents=[common], help="Show signed-in Teams accounts, cookie source, and SSO/SharePoint health")
    who.set_defaults(func=commands.cmd_whoami)

    ref = sub.add_parser("refresh", parents=[common], help="Silently refresh Teams tokens (headless HTTP by default; zero browser window)")
    ref.add_argument("--method", choices=("auto", "headless", "browser"), default="auto")
    ref.add_argument("--account", default="", help="Signed-in account hint for headless refresh")
    ref.add_argument("--url", default=TEAMS_WEB_URL, help=f"Teams Web URL for browser refresh (default: {TEAMS_WEB_URL})")
    ref.add_argument("--timeout", type=positive_int, default=25, help="Max seconds to wait for refresh (default: 25)")
    ref.add_argument("--clear-cache", action="store_true", help="Clear encrypted headless token cache before refreshing")
    ref.add_argument("--dry-run", action="store_true", help="Preview refresh plan without refreshing")
    ref.set_defaults(func=commands.cmd_refresh)

    # login refreshes on purpose to verify the sign-in, so it takes no automatic-refresh switches.
    login = sub.add_parser("login", parents=[store], help="Open a forced Entra ID sign-in in ego lite and wait until tokens refresh again")
    login.add_argument("--app", default="ego lite", help="Browser app to open; its own cookie store is the one login waits on (default: ego lite)")
    login.add_argument("--url", default="", help="Page to open (default: a forced Entra ID sign-in for Teams Web)")
    login.add_argument("--timeout", type=nonnegative, default=180, help="Seconds to wait for the sign-in and verify it; 0 only opens the page (default: 180)")
    login.add_argument("--dry-run", action="store_true", help="Preview without opening the browser")
    login.set_defaults(func=commands.cmd_login)

    chats = sub.add_parser("chats", parents=[common], help="List recent chats")
    chats.add_argument("--account", default="", help="Signed-in account upn, name, or unique substring")
    chats.add_argument("--query", default="", help="Filter by person, email, or topic")
    chats.add_argument("--unread", action="store_true", help="Show only unread conversations")
    chats.add_argument("--limit", type=page_limit, default=20)
    chats.add_argument("--groups-only", action="store_true", help="Only group chats")
    chats.set_defaults(func=commands.cmd_chats)

    folders = sub.add_parser("folders", parents=[common], help="List your Teams Favorites and custom sidebar folders")
    folders.add_argument("--account", default="", help="Signed-in account upn, name, or unique substring")
    folders.set_defaults(func=commands.cmd_folders)

    people = sub.add_parser("people", parents=[common], help="Search the Teams directory")
    people.add_argument("--account", default="", help="Signed-in account upn, name, or unique substring")
    people.add_argument("--query", required=True, help="Person name, alias, or email")
    people.set_defaults(func=commands.cmd_people)

    send = sub.add_parser("send", parents=[common], help="Send a Teams message with optional images, files, @mentions, or quoted reply")
    send.add_argument("recipient", nargs="?", help="Name or me for personal notes")
    send.add_argument("body", nargs="?", help="Message text")
    personal.attribution(send)
    send.add_argument("--account", default="", help="Signed-in account upn, name, or unique substring")
    send.add_argument("--to", default="", help="Person, email, or topic")
    send.add_argument("--person", default="", help="Exact directory name, alias, or email for a 1:1")
    send.add_argument("--start-chat", action="store_true", help="Allow the first text message to start a 1:1 with --person")
    send.add_argument("--chat", default="", help="Conversation id")
    send.add_argument("--reply-to", default=None, type=number_id, help="Message ID to quote-reply to in a 1:1 or group chat")
    send.add_argument("--text", default="", help="Message text, or - to read stdin")
    send.add_argument("--format", choices=("markdown", "html", "text"), default="markdown")
    send.add_argument("--file", action="append", default=[], help="Image or downloadable file to attach (repeat for multiple)")
    send.add_argument("--mention", action="append", default=[], help="Person to @mention (repeat for multiple)")
    send.add_argument("--as-file", action="store_true", help="Upload image files as downloadable OneDrive attachments instead of inline images")
    send.add_argument("--dry-run", action="store_true", help="Resolve the chat and do not send")
    send.set_defaults(func=commands.cmd_send)

    from . import brief
    brief.register(sub, common, _dispatch_sink, positive_int, nonnegative, page_limit, public=True)
    personal.register(sub, common, positive_int, nonnegative, page_limit)
    _register_sink_commands(sub, common)
    _register_teams_commands(sub, common)
    return parser


def main(argv: list[str] | None = None) -> None:
    args_list = sys.argv[1:] if argv is None else argv
    STATE.reset_from_env()
    parser = build_parser()
    if not args_list:
        parser.print_help()
        raise SystemExit(0)
    args = parser.parse_args(args_list)
    if not args.cmd:
        parser.print_help()
        raise SystemExit(0)
    if args.cmd == "login" and hasattr(args, "auto_refresh"):
        # Also given before the command name, where the root parser shares the switches with every command.
        parser.error("--auto-refresh / --no-auto-refresh do not apply to 'login': it always refreshes once to verify the sign-in")
    STATE.output_mode = getattr(args, "output", "json")
    if hasattr(args, "source"):
        STATE.cookie_source_mode = args.source
    if hasattr(args, "auto_refresh"):
        STATE.auto_refresh = bool(args.auto_refresh)
    try:
        args.func(args)
    except CliError as exc:
        emit(exc.payload, exc.code)
    finally:
        STATE.clear_secrets()
