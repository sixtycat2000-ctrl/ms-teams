"""Live Teams CLI subcommand handlers."""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from . import ledger
from .auth import (
    ONEDRIVE_LAUNCH_URL,
    account_name,
    account_public,
    clear_token_cache,
    cookie_health_summary,
    forced_sign_in_url,
    load_accounts,
    login_cookie_source,
    refresh_headless,
    refresh_via_ego_browser,
    resolve_cookie_source,
    select_accounts,
    sign_in_window,
    wait_for_sign_in,
)
from .config import (
    FEEDS,
    IMAGE_EXTENSIONS,
    OID_RE,
    STATE,
    CliError,
    chat_svc,
    conversation_route,
    is_preferred_upn,
    message_route,
    middle_tier,
    minutes_left,
    norm,
    parse_sent_at,
    parse_since_cutoff,
    read_text_arg,
    thread_route,
)
from .files import (
    ams_create,
    ams_put,
    download_ams_image,
    download_sharepoint_file,
    load_onedrive_session,
    load_sharepoint_jars,
    safe_output_path,
    thread_permissions,
    upload_chat_file,
    verified_drive,
)
from .formatting import apply_mentions_html, emit, extension_of, image_html, render_message_body
from .http import parse_json, request_json
from .session import (
    Session,
    build_mentions,
    build_reply_quote_html,
    current_session,
    directory_people,
    exact_directory_person,
    external_thread_emails,
    fetch_calendar_meetings,
    fetch_conversation_folders,
    load_chats,
    message_page,
    post_message,
    public_chat,
    public_message,
    raw_message_attachments,
    read_target,
    resolve_chats,
    resolve_person_chat,
    stamp,
)


def cmd_whoami(_args) -> None:
    accounts = load_accounts()
    default = accounts[0]
    src_name, src_path, _ = resolve_cookie_source()
    health = cookie_health_summary()
    origin = default.get("token_origin") or "cookie"
    token_source = f"{src_name}+{origin}" if origin != "cookie" else src_name
    emit({
        "upn": default["upn"],
        "name": account_name(default),
        "source": src_name,
        "token_source": token_source,
        "cookie_db": src_path,
        "expires_in_min": minutes_left(default["ic3"]["claims"]),
        "sso_expires_in_days": health["sso_expires_in_days"],
        "sso_age_days": health["sso_age_days"],
        "sso_last_login_utc": health["sso_last_login_utc"],
        "sharepoint_sessions": health["sharepoint_sessions"],
        **sign_in_window(default),
        "accounts": [account_public(account, is_default=(account is default)) for account in accounts],
    })


def cmd_refresh(args) -> None:
    if getattr(args, "clear_cache", False):
        clear_token_cache()
    method = getattr(args, "method", "auto") or "auto"
    if method == "browser":
        result = refresh_via_ego_browser(url=args.url, timeout_sec=args.timeout, dry_run=args.dry_run)
    elif method == "headless":
        result = refresh_headless(account_hint=getattr(args, "account", ""), timeout_sec=args.timeout, dry_run=args.dry_run)
    else:
        try:
            result = refresh_headless(account_hint=getattr(args, "account", ""), timeout_sec=args.timeout, dry_run=args.dry_run)
        except CliError as exc:
            if exc.payload.get("error") == "interactive_login_required" or args.dry_run:
                raise
            result = refresh_via_ego_browser(url=args.url, timeout_sec=args.timeout, dry_run=args.dry_run)
    if args.dry_run:
        if method == "browser":
            result["verify_onedrive"] = True
        emit(result)
    resolve_cookie_source(force_rescan=True)
    accounts = load_accounts(allow_refresh=False)
    # Report the account the refresh renewed when it named one; the default one otherwise.
    renewed = str(result.get("account") or "").casefold()
    default = next((a for a in accounts if renewed and a["upn"].casefold() == renewed), accounts[0] if accounts else None)
    if method == "browser":
        if not default:
            raise CliError({"error": "onedrive_auth", "message": "No Teams account to verify OneDrive."})
        if result.get("status") != "opened":
            refresh_via_ego_browser(url=ONEDRIVE_LAUNCH_URL, timeout_sec=args.timeout)
        verified_drive(default)
        result.update(status="refreshed", onedrive_verified=True)
    if default:
        result["account"] = default["upn"]
        result["expires_in_min"] = minutes_left(default["ic3"]["claims"])
        result.update(sign_in_window(default))
    result["accounts"] = [account_public(account, is_default=(account is default)) for account in accounts]
    emit(result)


def _signed_in_browser_state(upn: str) -> dict:
    """What the browser now holds for the account that just signed in.

    The refresh alone already proves the sign-in, so a cookie store that is not readable yet, or does not hold
    this account, only costs these extra fields instead of failing the login.
    """
    try:
        resolve_cookie_source(force_rescan=True)
        account = next((a for a in load_accounts(allow_refresh=False) if a["upn"].casefold() == upn.casefold()), None)
    except CliError as exc:
        return {"expires_in_min": None, "warning": exc.payload.get("error")}
    if account is None:
        return {"expires_in_min": None}
    return {"account": account["upn"], "expires_in_min": minutes_left(account["ic3"]["claims"]), **sign_in_window(account)}


def cmd_login(args) -> None:
    # Opening Teams Web is not enough once the sign-in frequency window has lapsed: the page still loads on
    # its unexpired token and never asks for credentials. The authorize endpoint with prompt=login always does.
    app = (args.app or "ego lite").strip()
    if STATE.cookie_source_mode == "auto" and login_cookie_source(app) != "auto":
        # Wait on the cookie store the opened page signs in to, not whichever store auto-detection prefers.
        STATE.cookie_source_mode = login_cookie_source(app)
        STATE.active_source = None
    timeout = int(getattr(args, "timeout", 180) or 0)
    result = {
        "ok": True, "dry_run": bool(args.dry_run), "operation": "login",
        "app": app, "cookie_source": STATE.cookie_source_mode,
        "url": (args.url or forced_sign_in_url()).strip(), "timeout_sec": timeout,
    }
    if args.dry_run:
        emit(result)
    try:
        subprocess.run(["open", "-a", app, result["url"]], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    except subprocess.CalledProcessError as exc:
        raise CliError({"error": "login_open_failed", "message": (exc.stderr or str(exc)).strip()}) from exc
    if not timeout:
        emit({**result, "status": "opened", "message": f"Finish the sign-in in {app}, then run 'ms-teams refresh'."})
    try:
        refreshed = wait_for_sign_in(timeout, app=app)
    except CliError as exc:
        raise CliError({**result, **exc.payload, "ok": False}, exc.code) from exc
    emit({
        **refreshed, **result, "status": "signed_in",
        **_signed_in_browser_state(str(refreshed.get("account") or "")),
    })


def cmd_chats(args) -> None:
    accounts = load_accounts()
    account_query = args.account
    if not account_query and not args.query:
        live = [a for a in accounts if minutes_left(a["ic3"]["claims"]) > 0]
        preferred = next((a for a in live if is_preferred_upn(a["upn"])), None)
        account_query = (preferred or (live[0] if live else accounts[0]))["upn"]
    rows = resolve_chats(accounts, args.query, account_query)
    if getattr(args, "groups_only", False):
        rows = [r for r in rows if r["kind"] == "chat" and r["id"] != "48:notes"]
    if getattr(args, "unread", False):
        rows = [row for row in rows if row.get("unread")]
        by_sess = {}
        for row in rows[: args.limit]:
            if row.get("kind") == "1:1" and not row.get("title"):
                by_sess.setdefault(id(row["_session"]), (row["_session"], []))[1].append(row)
        for sess, batch in by_sess.values():
            sess.hydrate(batch)
    rows.sort(key=lambda row: row["at"], reverse=True)
    emit({"chats": [public_chat(row) for row in rows[: args.limit]]})


def cmd_folders(args) -> None:
    session = current_session(load_accounts(), args.account)
    folders = fetch_conversation_folders(session.account)
    emit({
        "account": session.account["upn"],
        "folders": [
            {
                "id": f["id"],
                "name": f["name"],
                "folder_type": f["folder_type"],
                "is_favorite": f["is_favorite"],
                "count": len(f["conversation_ids"]),
                "conversation_ids": f["conversation_ids"],
            }
            for f in folders
        ],
    })


def cmd_people(args) -> None:
    emit({"people": directory_people(load_accounts(), args.query, args.account)})


def cmd_send(args) -> None:
    if getattr(args,"recipient",None):
        if args.to or args.chat or args.person:
            raise CliError({"error":"recipient","message":"Use one recipient selector."})
        args.to=args.recipient
    if getattr(args,"body",None) is not None:
        if args.text:
            raise CliError({"error":"text","message":"Pass the message once."})
        args.text=args.body
    if args.to.strip().casefold() in ("me","self","我自己","自己"):
        if args.chat:
            raise CliError({"error":"recipient","message":"Use one recipient selector."})
        args.chat,args.to="48:notes",""
    text = read_text_arg(args.text).strip("\n")
    files = args.file or []
    mention_queries = getattr(args, "mention", None) or []
    reply_to_id = getattr(args, "reply_to", None) or ""
    if not text.strip() and not files and not mention_queries:
        raise CliError({"error": "empty", "message": "Pass --text, --file, or --mention."})
    if not args.to and not args.chat and not args.person:
        raise CliError({"error": "recipient", "message": "Pass --to, --chat, or --person."})
    if args.person and (args.to or args.chat):
        raise CliError({"error": "recipient", "message": "Use --person on its own as the recipient selector."})
    if args.start_chat and not args.person:
        raise CliError({"error": "recipient", "message": "--start-chat requires --person."})
    accounts = load_accounts()
    if args.person:
        chosen = resolve_person_chat(accounts, args.person, args.account, start_chat=args.start_chat)
    else:
        chosen = resolve_chats(accounts, args.to, args.account, args.chat)
    if not chosen:
        raise CliError({"error": "not_found", "query": args.chat or args.to})
    if len(chosen) != 1:
        raise CliError({"error": "ambiguous", "matches": [public_chat(row) for row in chosen[:20]]}, code=2)
    target = chosen[0]
    session = target["_session"]
    first_message = target.get("_first_message", False)
    if first_message and files:
        raise CliError({
            "error": "first_message_text_only",
            "message": "Start the 1:1 chat with a text message before sending an attachment.",
        })
    images, documents = [], []
    for path in files:
        if not os.path.isfile(path):
            raise CliError({"error": "file", "message": f"Not a file: {path}"})
        kind = "file" if args.as_file or extension_of(path) not in IMAGE_EXTENSIONS else "image"
        (images if kind == "image" else documents).append(path)
    mentions, mention_props = build_mentions(accounts, session, target["id"], mention_queries)
    reply_quote_html, reply_meta = ("", None)
    if reply_to_id:
        reply_quote_html, reply_meta = build_reply_quote_html(session, target["id"], reply_to_id)
    result: dict = {
        "ok": True,
        "dry_run": bool(args.dry_run),
        "account": target.get("account") or "",
        "chat": target["id"],
        "kind": target["kind"],
        "title": target["title"],
        "email": target.get("email") or "",
        "format": args.format,
        "images": [os.path.basename(p) for p in images],
        "files": [os.path.basename(p) for p in documents],
    }
    if mentions:
        result["mentions"] = [{"itemid": i["itemid"], "name": i["displayName"], "mri": i["mri"]} for i in mentions]
    if reply_meta:
        result["reply_to"] = reply_meta
    if args.start_chat:
        result["chat_exists_before_send"] = not first_message
    if args.dry_run:
        emit(result)

    token = session.account["ic3"]["token"]
    sent = []
    if images or documents:
        parts = [reply_quote_html] if reply_quote_html else []
        if text.strip() or mentions:
            _, caption = render_message_body(text, args.format, require_html=True) if text.strip() else ("RichText/Html", "")
            caption = apply_mentions_html(caption, mentions)
            if caption:
                parts.append(caption)
        refs = []
        if images:
            permissions = thread_permissions(session, target["id"])
            for path in images:
                with open(path, "rb") as handle:
                    data = handle.read()
                object_id = ams_create(token, permissions, "pish/image", os.path.basename(path))
                ams_put(token, object_id, "imgpsh", data)
                refs.append(object_id)
                parts.append("<p>" + image_html(object_id, extension_of(path), data) + "</p>")
        msg_props = {}
        uploaded_files = []
        if documents:
            external_emails = external_thread_emails(session, target["id"], target.get("email") or "")
            spo = load_onedrive_session(session.account)
            chiclets = []
            for path in documents:
                chiclet, summary = upload_chat_file(spo, path, external_emails=external_emails)
                chiclets.append(chiclet)
                uploaded_files.append(summary)
            msg_props["files"] = json.dumps(chiclets, ensure_ascii=False)
        if mention_props:
            msg_props["mentions"] = json.dumps(mention_props, ensure_ascii=False)
        status, message_id = post_message(
            token, target["id"], session.my_name, "".join(parts), "RichText/Html",
            refs or None, properties=msg_props or None, account=session.account,
        )
        kind = "image" if images and not documents else "file" if documents and not images else "media"
        entry: dict = {"kind": kind, "format": args.format, "status": status}
        if images:
            entry["images"] = result["images"]
        if documents:
            entry["files"] = result["files"]
            entry["uploaded_files"] = uploaded_files
        if message_id:
            entry["id"] = message_id
        sent.append(entry)
    elif text.strip() or mentions:
        require_html = bool(mentions or reply_quote_html)
        message_type, body = (
            render_message_body(text, args.format, require_html=require_html)
            if text.strip()
            else ("RichText/Html", "")
        )
        if mentions:
            message_type = "RichText/Html"
            body = apply_mentions_html(body, mentions)
        if reply_quote_html:
            message_type = "RichText/Html"
            body = reply_quote_html + body
        msg_props = {"mentions": json.dumps(mention_props, ensure_ascii=False)} if mention_props else None
        status, message_id = post_message(
            token, target["id"], session.my_name, body, message_type, None,
            properties=msg_props, account=session.account,
        )
        entry = {"kind": "text", "format": args.format, "messagetype": message_type, "status": status}
        if message_id:
            entry["id"] = message_id
        sent.append(entry)
    if sent:
        result["local_origin"]=ledger.record(args,session.account["upn"],target["id"],sent[-1].get("id"),reply_to_id)
    result["messages"] = sent
    emit(result)


def cmd_history(args) -> None:
    target = read_target(args)
    session = target["_session"]
    cutoff = parse_since_cutoff(getattr(args, "since", ""))
    if not cutoff:
        rows, cursor = message_page(session, target["id"], args.limit, cursor=args.cursor)
        emit({"account": session.account["upn"], "chat": target["id"], "messages": rows, "next_cursor": cursor})
    collected = []
    cursor = args.cursor
    max_pages = max(1, min(int(getattr(args, "max_pages", 5) or 5), 20))
    for _ in range(max_pages):
        page_rows, next_cursor = message_page(session, target["id"], min(args.limit, 200), cursor=cursor)
        hit_older = False
        for row in page_rows:
            ts = parse_sent_at(row.get("sent_at"))
            if ts is not None and ts < cutoff:
                hit_older = True
                continue
            collected.append(row)
            if len(collected) >= args.limit:
                break
        cursor = next_cursor
        if len(collected) >= args.limit or hit_older or not cursor:
            break
    emit({
        "account": session.account["upn"],
        "chat": target["id"],
        "since": cutoff.isoformat(),
        "messages": collected[: args.limit],
        "next_cursor": cursor,
    })


def cmd_search_recent(args, query: str) -> None:
    session = current_session(load_accounts(), args.account)
    conversations = next(session.iter_pages(max_pages=1), [])
    rows = [session.summarize(c) for c in conversations if c.get("id") and c.get("id") != "48:notifications"]
    rows.sort(key=lambda r: r["at"], reverse=True)
    chosen = rows[: args.recent_chats]
    session.hydrate(chosen)

    def scan(chat_row):
        try:
            msgs, _ = message_page(session, chat_row["id"], args.limit)
        except CliError:
            return []
        return [
            {**m, "chat_title": chat_row["title"]}
            for m in msgs if query in norm(m["text"])
        ]

    with ThreadPoolExecutor(max_workers=4) as pool:
        found = [m for batch in pool.map(scan, chosen) for m in batch]
    found.sort(key=lambda m: m.get("sent_at") or "", reverse=True)
    emit({
        "account": session.account["upn"],
        "query": args.query,
        "chats_scanned": len(chosen),
        "messages": found,
    })


def cmd_search(args) -> None:
    query = norm(args.query)
    if not query:
        raise CliError({"error": "query", "message": "Enter a non-empty message search query."})
    if args.recent_chats:
        if args.cursor:
            raise CliError({"error": "cursor", "message": "--cursor requires --chat or --person."})
        return cmd_search_recent(args, query)
    target = read_target(args)
    session = target["_session"]
    messages, cursor = message_page(session, target["id"], args.limit, cursor=args.cursor)
    matches = [m for m in messages if query in norm(m["text"])]
    emit({
        "account": session.account["upn"],
        "chat": target["id"],
        "query": args.query,
        "scanned": len(messages),
        "messages": matches,
        "next_cursor": cursor,
    })


def cmd_shared_links(args) -> None:
    target = read_target(args)
    session = target["_session"]
    chat = target["id"]
    messages, cursor = message_page(session, chat, args.limit, cursor=args.cursor)
    links = []
    seen = set()
    for message in messages:
        for url in message.get("links") or []:
            if (message["id"], url) in seen:
                continue
            seen.add((message["id"], url))
            links.append({"url": url, "message": message["id"], "sent_at": message["sent_at"], "sender": message["sender"]})
    emit({"account": session.account["upn"], "chat": chat, "scanned": len(messages), "links": links, "next_cursor": cursor})


def cmd_files(args) -> None:
    target = read_target(args)
    session = target["_session"]
    chat = target["id"]
    messages, cursor = message_page(session, chat, args.limit, cursor=args.cursor)
    items = []
    for message in messages:
        for f in message.get("files") or []:
            items.append({
                "kind": "file", "name": f.get("name") or "", "type": f.get("type") or "",
                "url": f.get("url") or "", "message": message["id"],
                "sent_at": message["sent_at"], "sender": message["sender"],
            })
        for img in message.get("images") or []:
            items.append({
                "kind": "image", "id": img.get("id") or "", "name": img.get("name") or "",
                "type": img.get("type") or "", "url": img.get("url") or "",
                "message": message["id"], "sent_at": message["sent_at"], "sender": message["sender"],
            })
    emit({"account": session.account["upn"], "chat": chat, "scanned": len(messages), "files": items, "next_cursor": cursor})


def cmd_download(args) -> None:
    target = read_target(args)
    session = target["_session"]
    chat = target["id"]
    row = session.get(message_route(chat, args.message, account=session.account))
    attachments = raw_message_attachments(row)
    if args.name:
        q = norm(args.name)
        attachments = [item for item in attachments if q in norm(item.get("name")) or q == norm(item.get("id"))]
    if not attachments:
        raise CliError({
            "error": "no_attachments",
            "chat": chat,
            "message_id": args.message,
            "message": "No matching file or image attachments were found on that message.",
        })
    if args.dry_run:
        emit({
            "ok": True,
            "dry_run": True,
            "account": session.account["upn"],
            "chat": chat,
            "message": args.message,
            "saved": [
                {
                    "name": item["name"],
                    "kind": item["kind"],
                    "type": item.get("type") or "",
                    "path": safe_output_path(args.out, item["name"], allow_exact_file=len(attachments) == 1, create_dirs=False),
                }
                for item in attachments
            ],
        })
    jars = None
    token = session.account["ic3"]["token"]
    saved = []
    allow_exact = len(attachments) == 1
    for item in attachments:
        if item["kind"] == "file":
            if jars is None:
                jars = load_sharepoint_jars()
            data = download_sharepoint_file(jars, item)
        else:
            data = download_ams_image(token, item)
        dest = safe_output_path(args.out, item["name"], allow_exact_file=allow_exact)
        with open(dest, "wb") as handle:
            handle.write(data)
        saved.append({"name": item["name"], "kind": item["kind"], "type": item.get("type") or "", "size": len(data), "path": dest})
    emit({"ok": True, "dry_run": False, "account": session.account["upn"], "chat": chat, "message": args.message, "saved": saved})


def cmd_feed(args) -> None:
    session = current_session(load_accounts(), args.account)
    rows, cursor = message_page(session, FEEDS[args.feed], args.limit, args.feed, args.cursor)
    emit({"account": session.account["upn"], "feed": args.feed, "messages": rows, "next_cursor": cursor})


def cmd_read_chat(args) -> None:
    target = read_target(args)
    session = target["_session"]
    chat = target["id"]
    if args.cmd == "message":
        data = public_message(session.get(message_route(chat, args.message, account=session.account)))
    elif args.cmd == "annotations":
        query = urllib.parse.urlencode({"messageIds": ",".join(args.message)})
        data = session.get(f"{thread_route(chat, account=session.account)}/annotations?{query}")
    elif args.cmd == "chat-info":
        summary = session.summarize(session.get(conversation_route(chat, account=session.account)))
        session.hydrate([summary])
        data = public_chat(stamp(session, [summary])[0])
    elif args.cmd == "members":
        raw_data = session.get(f"{thread_route(chat, account=session.account)}/members")
        if getattr(args, "raw", False):
            data = raw_data
        else:
            raw_members = raw_data.get("members") or []
            oids = []
            for m in raw_members[:60]:
                found = OID_RE.findall(m.get("id") or "")
                oid = found[-1].lower() if found else ""
                if oid and oid not in oids:
                    oids.append(oid)
            if oids and session.account.get("mt") is not None:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    list(pool.map(session.profile, oids))
            hydrated = []
            for m in raw_members:
                mid = m.get("id") or ""
                found = OID_RE.findall(mid)
                oid = found[-1].lower() if found else ""
                info = session.profiles.get(oid, {}) if oid else {}
                hydrated.append({
                    "id": mid, "object_id": oid,
                    "name": info.get("display_name") or m.get("friendlyName") or "",
                    "email": info.get("email") or "",
                    "role": m.get("role") or "", "type": m.get("type") or "",
                })
            data = {"members": hydrated, "count": len(hydrated)}
    else:
        data = session.get(f"{thread_route(chat, account=session.account)}/consumptionhorizons")
    emit({"account": session.account["upn"], "chat": chat, "result": data})


def cmd_recent_teams(args) -> None:
    session = current_session(load_accounts(), args.account)
    feeds = ("mentions", "saved", "reactions", "activity", "followed")

    def read_feed(feed):
        try:
            return message_page(session, FEEDS[feed], args.limit, feed)[0], None
        except CliError as error:
            return [], {"feed": feed, "error": error.payload.get("error"), "status": error.payload.get("status")}

    with ThreadPoolExecutor(max_workers=4) as pool:
        feed_pages = list(pool.map(read_feed, feeds))
    recent, errors = {}, []
    for page, error in feed_pages:
        if error:
            errors.append(error)
        for row in page:
            chat = row.get("source_chat") or ""
            if chat.endswith("@thread.tacv2"):
                recent[chat] = max(recent.get(chat, ""), row.get("sent_at") or "")

    def get_channel(chat):
        try:
            data = session.get(conversation_route(chat, account=session.account))
        except CliError as error:
            return None, {"chat": chat, "error": error.payload.get("error"), "status": error.payload.get("status")}
        properties = data.get("threadProperties") or {}
        team = properties.get("groupId") or ""
        if not OID_RE.fullmatch(team):
            return None, {"chat": chat, "error": "team_id_missing"}
        return (team, properties, chat), None

    with ThreadPoolExecutor(max_workers=4) as pool:
        channel_results = list(pool.map(get_channel, sorted(recent, key=recent.get, reverse=True)))
    teams = {}
    for channel, error in channel_results:
        if error:
            errors.append(error)
            continue
        team, properties, chat = channel
        entry = teams.setdefault(team, {"id": team, "name": properties.get("spaceThreadTopic"), "recent_channels": []})
        entry["recent_channels"].append({"id": chat, "name": properties.get("topicThreadTopic"), "last_seen": recent[chat] or None})
    emit({"account": session.account["upn"], "scope": "recent_activity", "entries_per_feed": args.limit, "teams": list(teams.values()), "errors": errors})


def cmd_channels(args) -> None:
    if not OID_RE.fullmatch(args.team):
        raise CliError({"error": "team_id", "message": "Use a Teams group ID, for example from ms-teams recent-teams."})
    session = current_session(load_accounts(), args.account)
    data = session.get(f"{middle_tier(session)}/beta/teams/{args.team}/channels", which="mt")
    if not isinstance(data, list):
        raise CliError({"error": "unexpected_channels", "message": "Teams did not return a channel list."})
    channels = [
        {"id": r.get("objectId"), "name": r.get("displayName"), "description": r.get("description"), "type": r.get("channelType"), "state": r.get("channelState")}
        for r in data
    ]
    emit({"account": session.account["upn"], "team": args.team, "channels": channels})


def _local_wall_time(value: datetime) -> datetime:
    """A naive wall-clock time on this machine as an instant, with the offset that date really has.

    The offset is read for the date itself, so a window stays on its calendar days across a DST change,
    where reusing today's offset would move it by an hour.
    """
    stamp = time.mktime(value.timetuple()) + value.microsecond / 1_000_000
    return datetime.fromtimestamp(stamp).astimezone()


def _local_midnight(day) -> datetime:
    return _local_wall_time(datetime(day.year, day.month, day.day))


def cmd_calendar(args) -> None:
    session = current_session(load_accounts(), args.account)
    local_today = datetime.now().astimezone().date()
    if getattr(args, "today", False):
        start_time, end_time = _local_midnight(local_today), _local_midnight(local_today + timedelta(days=1))
    elif getattr(args, "tomorrow", False):
        start_time, end_time = _local_midnight(local_today + timedelta(days=1)), _local_midnight(local_today + timedelta(days=2))
    elif getattr(args, "days", None):
        start_time = datetime.now(timezone.utc)
        end_time = start_time + timedelta(days=int(args.days))
    else:
        start = args.start or local_today.isoformat()
        end = args.end or (local_today + timedelta(days=7)).isoformat()
        try:
            start_time = datetime.fromisoformat(start.replace("Z", "+00:00"))
            end_time = datetime.fromisoformat(end.replace("Z", "+00:00"))
        except ValueError as exc:
            raise CliError({"error": "date", "message": "Use ISO dates or times, for example 2026-11-24."}) from exc
        # Naive values are local wall time, as for --since on messages.
        start_time = start_time if start_time.tzinfo else _local_wall_time(start_time)
        end_time = end_time if end_time.tzinfo else _local_wall_time(end_time)
    if start_time >= end_time:
        raise CliError({"error": "date", "message": "--end must be after --start."})
    meetings, count = fetch_calendar_meetings(session, start_time, end_time, limit=args.limit, offset=args.offset)
    emit({"account": session.account["upn"], "start": start_time.isoformat(), "end": end_time.isoformat(), "meetings": meetings, "count": count, "offset": args.offset})


def cmd_inbox(args) -> None:
    session = current_session(load_accounts(), args.account)
    errors = []

    def get_unread():
        try:
            rows = load_chats(session, query="", max_pages=2, limit=max(args.limit * 2, 30))
            unread = sorted((r for r in rows if r.get("unread")), key=lambda r: r["at"], reverse=True)
            need_hydrate = [r for r in unread[: args.limit] if r.get("kind") == "1:1" and not r.get("title")]
            if need_hydrate:
                session.hydrate(need_hydrate)
            return [public_chat(r) for r in unread[: args.limit]]
        except CliError as exc:
            errors.append({"section": "unread_chats", **exc.payload})
            return []

    def get_mentions():
        try:
            return message_page(session, FEEDS["mentions"], args.mentions, "mentions")[0]
        except CliError as exc:
            errors.append({"section": "mentions", **exc.payload})
            return []

    def get_meetings():
        if session.account.get("mt") is None:
            return []
        try:
            start_time = datetime.now(timezone.utc)
            return fetch_calendar_meetings(session, start_time, start_time + timedelta(days=args.days), limit=15)[0]
        except CliError as exc:
            errors.append({"section": "meetings", **exc.payload})
            return []

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_u, f_m, f_c = pool.submit(get_unread), pool.submit(get_mentions), pool.submit(get_meetings)
        emit({
            "account": session.account["upn"],
            "unread_chats": f_u.result(),
            "mentions": f_m.result(),
            "meetings": f_c.result(),
            "errors": errors,
        })


def cmd_meeting_tabs(args) -> None:
    session = current_session(load_accounts(), args.account)
    encoded = urllib.parse.quote(args.chat, safe="")
    data = session.get(f"{middle_tier(session)}/beta/chats/{encoded}/tabs", which="mt")
    tabs = [
        {"id": r.get("id"), "name": r.get("name"), "app_id": r.get("appId"), "entity_id": (r.get("configuration") or {}).get("entityId")}
        for r in data.get("value") or []
    ]
    emit({"account": session.account["upn"], "chat": args.chat, "tabs": tabs})


def _invite_post(url: str, token: str, payload: dict, step: str, online_meeting_created: bool = False):
    try:
        status, raw = request_json(url, token, method="POST", payload=payload)
        if not 200 <= status < 300:
            parse_json(status, raw, step)
    except CliError as error:
        details = {**error.payload, "step": step}
        if online_meeting_created:
            details["online_meeting_created"] = True
        raise CliError(details, code=error.code) from error
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        data = None
    return status, data if isinstance(data, dict) else {}


def cmd_invite(args) -> None:
    subject = args.subject.strip()
    if not subject:
        raise CliError({"error": "subject", "message": "Pass a non-empty meeting subject."})
    start = args.start.astimezone(timezone.utc)
    end = args.end.astimezone(timezone.utc)
    if end <= start:
        raise CliError({"error": "time_range", "message": "--end must be after --start."})
    addresses = {}
    for address in args.attendee:
        addresses.setdefault(address.casefold(), address)

    accounts = load_accounts()
    selected = select_accounts(accounts, args.account)
    account = next((i for i in selected if i["mt"] and int(i["mt"]["claims"].get("exp") or 0) > time.time()), None)
    if account is None:
        raise CliError({"error": "expired", "message": "No valid Teams calendar session for the selected account."})
    organizer = account["upn"]
    account_by_email = {i["upn"].casefold(): i for i in accounts}
    organizer_domain = organizer.casefold().partition("@")[2]
    attendees = []
    for key, address in addresses.items():
        contact = account_by_email.get(key)
        name = account_name(contact) if contact else address
        attendees.append({
            "type": "Required", "address": address, "name": name or address,
            "role": "User" if key.partition("@")[2] == organizer_domain else "Guest",
            "status": {"response": "None"},
        })
    body_text = read_text_arg(args.body)
    _, body_html = render_message_body(body_text, args.format, require_html=True) if body_text.strip() else ("RichText/Html", "")
    result: dict = {
        "ok": True, "dry_run": args.dry_run, "organizer": organizer, "subject": subject,
        "start": args.start.isoformat(), "end": args.end.isoformat(),
        "start_utc": start.isoformat(), "end_utc": end.isoformat(),
        "format": args.format, "attendees": [r["address"] for r in attendees], "online": not args.no_online,
    }
    if args.dry_run:
        emit(result)

    root = middle_tier(Session(account))
    token = account["mt"]["token"]
    event = {
        "subject": subject, "startTime": start.isoformat(), "endTime": end.isoformat(),
        "eventTimeZone": "UTC", "utcOffset": 0, "eventType": "Single",
        "location": "", "showAs": "Busy", "isOnlineMeeting": result["online"], "isAllDayEvent": False,
        "isResponseRequested": True, "bodyContent": body_html,
        "clientOptimisticEventId": str(uuid.uuid4()), "attendees": attendees,
    }
    if args.no_online:
        url = f"{root}/v2.0/me/calendars/default/events?isOnlineMeeting=false&shouldDecryptData=false"
        invite_status, response = _invite_post(url, token, {"calendarEvent": event}, "invite")
    else:
        events = f"{root}/beta/me/calendarEvents/privateMeeting"
        schedule_status, schedule = _invite_post(events + "/schedulingService/create", token, {
            "isStreamEnabled": False, "meetingType": "Scheduled", "subject": subject,
            "startTime": start.isoformat(), "endTime": end.isoformat(),
        }, "schedule")
        online = schedule.get("value")
        links = online.get("links") if isinstance(online, dict) else None
        join_url = (links.get("join") or "") if isinstance(links, dict) else ""
        try:
            join = urllib.parse.urlsplit(join_url) if isinstance(join_url, str) else None
        except ValueError:
            join = None
        if not join or join.scheme != "https" or join.hostname not in {"teams.microsoft.com", "teams.cloud.microsoft"}:
            raise CliError({
                "error": "unexpected_meeting", "step": "schedule", "status": schedule_status,
                "online_meeting_created": True,
                "message": "Teams returned no verified join link. No invitation was submitted.",
            })
        try:
            invite_status, response = _invite_post(
                events + "/exchangeandlink?useGraphApi=false", token,
                {"calendarEvent": event, "schedulingServiceEvent": online}, "invite", online_meeting_created=True,
            )
        except CliError as error:
            raise CliError({**error.payload, "join_url": join_url, "client_event_id": event["clientOptimisticEventId"]}, code=error.code) from error
        result.update(schedule_status=schedule_status, join_url=join_url)

    linked = response.get("value") or response
    if isinstance(linked, dict):
        event_id = linked.get("objectId") or linked.get("eventId") or linked.get("id")
        if event_id:
            result["event_id"] = event_id
    result["invite_status"] = invite_status
    emit(result)


def _write_result(args, session: Session, target: dict, method: str, url: str, payload=None) -> None:
    result = {"ok": True, "dry_run": args.dry_run, "account": session.account["upn"], "operation": args.cmd, **target}
    if args.dry_run:
        emit(result)
    status, raw = request_json(url, session.account["ic3"]["token"], method=method, payload=payload)
    if not 200 <= status < 300:
        parse_json(status, raw, args.cmd)
    result["status"] = status
    if raw and args.cmd == "group-create":
        response = parse_json(status, raw, args.cmd)
        if isinstance(response, dict):
            result["chat"] = (response.get("threadResource") or {}).get("id")
    emit(result)


def cmd_group_create(args) -> None:
    accounts = load_accounts()
    session = current_session(accounts, args.account)
    people = [exact_directory_person(accounts, query, session.account["upn"]) for query in args.person]
    if not OID_RE.fullmatch(session.me or ""):
        raise CliError({"error": "account", "message": "Teams did not return an account user ID."})
    distinct = {p["object_id"]: p for p in people if p["object_id"] != session.me}
    if len(distinct) < 2:
        raise CliError({"error": "members", "message": "Choose at least two distinct people besides yourself."})
    members = [{"id": f"8:orgid:{oid}", "role": "Admin"} for oid in (session.me, *distinct)]
    properties = {"threadType": "chat"}
    if args.topic:
        properties["topic"] = args.topic
    _write_result(
        args, session, {"people": list(distinct.values()), "topic": args.topic},
        "POST", f"{chat_svc(session.account)}/threads", {"members": members, "properties": properties},
    )


def cmd_message_action(args) -> None:
    accounts = load_accounts()
    session = current_session(accounts, args.account)
    chat, message = args.chat, args.message
    url = message_route(chat, message, account=session.account)
    target = {"chat": chat, "message": message}
    if args.cmd in {"edit", "delete"}:
        existing = session.get(url)
        sender = existing.get("from") or ""
        if sender.startswith(("https://", "http://")):
            sender = urllib.parse.unquote(urllib.parse.urlsplit(sender).path.rsplit("/", 1)[-1])
        if sender.casefold() != f"8:orgid:{session.me}".casefold():
            raise CliError({"error": "message_owner", "message": "Choose a message sent by this account."})
        if args.cmd == "delete":
            _write_result(args, session, target, "DELETE", url + "?behavior=softDelete")
        text = read_text_arg(args.text)
        if not text.strip():
            raise CliError({"error": "empty", "message": "Pass non-empty --text."})
        _, body = render_message_body(text, args.format, require_html=True)
        payload: dict = {
            "id": message, "type": "Message", "conversationid": chat,
            "content": body, "messagetype": "RichText/Html",
            "contenttype": "text", "imdisplayname": session.my_name,
        }
        existing_props = existing.get("properties")
        if isinstance(existing_props, dict):
            preserved = {k: existing_props[k] for k in ("files", "cards", "mentions", "links") if existing_props.get(k) not in (None, "", "[]")}
            if preserved:
                payload["properties"] = preserved
        if existing.get("amsreferences"):
            payload["amsreferences"] = existing["amsreferences"]
        target["format"] = args.format
        _write_result(args, session, target, "PUT", url, payload)
    if args.cmd == "react":
        emotion: dict = {"key": args.emoji}
        if not args.remove:
            emotion["value"] = int(time.time() * 1000)
        target.update(emoji=args.emoji, remove=args.remove)
        _write_result(args, session, target, "DELETE" if args.remove else "PUT", url + "/properties?name=emotions", {"emotions": emotion})
    if args.cmd == "bookmark":
        root = urllib.parse.quote(args.root or message, safe="")
        target.update(root=args.root or message, remove=args.remove)
        _write_result(args, session, target, "PUT", f"{conversation_route(chat, account=session.account)}/rcmetadata/{root}", {"s": 0 if args.remove else 1, "mid": int(message)})
    if args.cmd == "mark-read":
        existing = session.get(url)
        version = str(existing.get("version") or "")
        if not version.isdigit():
            raise CliError({"error": "message_version", "message": "Teams did not return a numeric message version."})
        horizon = f"{version};{int(time.time() * 1000)};{message}"
        _write_result(args, session, target, "PUT", f"{conversation_route(chat, account=session.account)}/properties?name=consumptionhorizon", {"consumptionhorizon": horizon})
    if args.cmd == "reply":
        if not chat.endswith("@thread.tacv2"):
            raise CliError({"error": "channel", "message": "Use a Teams channel ID and its root message ID."})
        text = read_text_arg(args.text)
        mention_queries = getattr(args, "mention", None) or []
        if not text.strip() and not mention_queries:
            raise CliError({"error": "empty", "message": "Pass non-empty --text or --mention."})
        session.get(url)
        mentions, mention_props = build_mentions(accounts, session, chat, mention_queries)
        if args.dry_run:
            dry_payload: dict = {"ok": True, "dry_run": True, "account": session.account["upn"], "operation": "reply", "format": args.format, **target}
            if mentions:
                dry_payload["mentions"] = [{"itemid": i["itemid"], "name": i["displayName"], "mri": i["mri"]} for i in mentions]
            emit(dry_payload)
        thread = f"{chat};messageid={message}"
        message_type, body = (
            render_message_body(text, args.format, require_html=bool(mentions))
            if text.strip()
            else ("RichText/Html", "")
        )
        if mentions:
            message_type = "RichText/Html"
            body = apply_mentions_html(body, mentions)
        msg_props = {"mentions": json.dumps(mention_props, ensure_ascii=False)} if mention_props else None
        status, message_id = post_message(
            session.account["ic3"]["token"], thread, session.my_name, body, message_type,
            None, properties=msg_props, account=session.account,
        )
        payload = {"ok": True, "dry_run": False, "account": session.account["upn"], "operation": "reply", "format": args.format, "messagetype": message_type, "status": status, **target}
        if mentions:
            payload["mentions"] = [{"itemid": i["itemid"], "name": i["displayName"], "mri": i["mri"]} for i in mentions]
        if message_id:
            payload["id"] = message_id
        payload["local_origin"]=ledger.record(args,session.account["upn"],chat,message_id,message)
        emit(payload)
