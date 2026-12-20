"""Teams Session, chat/person/directory resolution, message parsing, mentions, and calendar helpers."""

from __future__ import annotations

import json
import re
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from html import escape, unescape

from .auth import (
    directory_list,
    ensure_csa_token,
    identified_account,
    live_accounts,
    load_accounts,
    load_accounts_once,
    select_accounts,
    try_auto_refresh,
)
from .config import (
    OID_RE,
    CliError,
    chat_svc,
    conversation_route,
    message_route,
    middle_tier,
    norm,
)
from .formatting import extract_ams_images, html_to_readable_text, strip_html
from .http import parse_json, request_json
from .timefmt import local_iso, parse_instant


class Session:
    """Authenticated Teams session for one signed-in account."""

    def __init__(self, account: dict, directories: list[dict] | None = None) -> None:
        self.account = account
        self.profiles: dict[str, dict] = {}
        own = [item for item in (directories or []) if item.get("upn") == account["upn"]]
        rest = [item for item in (directories or []) if item.get("upn") != account["upn"]]
        self.directories = own + rest

    @property
    def me(self) -> str:
        return self.account["me"]

    @property
    def my_name(self) -> str:
        return self.account["ic3"]["claims"].get("name") or ""

    def get(self, url: str, which: str = "ic3"):
        ticket = self.account[which]
        if ticket is None:
            raise CliError({"error": "expired", "message": "Profile ticket is missing. Run 'ms-teams refresh' or 'ms-teams login' and retry."})
        status, raw = request_json(url, ticket["token"])
        if status == 401 and try_auto_refresh():
            refreshed = load_accounts_once()
            matched = next((a for a in refreshed if a["upn"].casefold() == self.account["upn"].casefold()), None)
            if matched and matched.get(which):
                self.account = matched
                status, raw = request_json(url, matched[which]["token"])
        return parse_json(status, raw, url.split("?", 1)[0])

    def iter_pages(self, page_size: int = 50, max_pages: int = 8):
        url = f"{chat_svc(self.account)}/users/ME/conversations?view=msnp24Equivalent&pageSize={page_size}"
        for _ in range(max_pages):
            data = self.get(url)
            yield data.get("conversations") or []
            nxt = (data.get("_metadata") or {}).get("backwardLink") or ""
            if not nxt:
                break
            url = nxt

    def profile(self, oid: str) -> dict:
        oid = (oid or "").lower()
        if not oid:
            return {}
        if oid in self.profiles:
            return self.profiles[oid]
        info: dict = {}
        for directory in self.directories:
            url = f"https://teams.microsoft.com/api/mt/part/{directory['region']}/beta/users/{oid}/"
            data = None
            for attempt in range(3):
                status, raw = request_json(url, directory["token"])
                if status in (429, 503) and attempt < 2:
                    time.sleep(0.4 * (attempt + 1))
                    continue
                if status == 200:
                    try:
                        data = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        data = None
                break
            value = data.get("value") if isinstance(data, dict) else {}
            if not isinstance(value, dict):
                continue
            info = {
                "display_name": value.get("displayName") or "",
                "email": value.get("email") or value.get("mail") or "",
            }
            if info["display_name"] or info["email"]:
                break
            info = {}
        self.profiles[oid] = info
        return info

    def summarize(self, conv: dict) -> dict:
        props = conv.get("threadProperties") or {}
        conv_props = conv.get("properties") or {}
        last = conv.get("lastMessage") or {}
        cid = conv.get("id") or ""
        kind = "chat"
        if props.get("productThreadType") == "OneToOneChat" or cid.endswith("@unq.gbl.spaces"):
            kind = "1:1"
        elif props.get("threadType") == "meeting" or "meeting_" in cid:
            kind = "meeting"
        other = ""
        if kind == "1:1":
            oids = [item.lower() for item in OID_RE.findall(cid)]
            others = [item for item in oids if item != (self.me or "").lower()]
            other = others[0] if len(others) == 1 else ""
        topic = props.get("topic") or ""
        if cid == "48:notes":
            topic = "Notes"
        elif cid == "48:notifications":
            topic = "Notifications"
        last_id = str(last.get("id") or "")
        last_from_uri = str(last.get("from") or "")
        from_me = bool(self.me and self.me.lower() in last_from_uri.lower())
        horizon_raw = str(conv_props.get("consumptionhorizon") or "")
        horizon_read_id = horizon_raw.split(";", 1)[0] if horizon_raw else ""
        unread = False
        if last_id.isdigit() and not from_me and cid not in ("48:notes", "48:notifications"):
            if horizon_read_id.isdigit():
                unread = int(last_id) > int(horizon_read_id)
            else:
                unread = bool(last.get("content") or last.get("originalarrivaltime"))
        return {
            "id": cid,
            "kind": kind,
            "topic": topic,
            "other_oid": other,
            "title": topic,
            "email": "",
            "last_from": last.get("imdisplayname") or "",
            "last_message_id": last_id,
            "unread": unread,
            "preview": strip_html(last.get("content") or "")[:120],
            "at": last.get("originalarrivaltime") or "",
        }

    def hydrate(self, rows: list[dict]) -> list[dict]:
        oids = sorted({row["other_oid"] for row in rows if row.get("other_oid")})
        if oids and self.account["mt"] is not None:
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(self.profile, oids))
        my_name = norm(self.my_name)
        for row in rows:
            if row["kind"] != "1:1":
                row["title"] = row["topic"] or "(untitled)"
                continue
            info = self.profile(row["other_oid"]) if row["other_oid"] else {}
            sender = row["last_from"] if norm(row["last_from"]) != my_name else ""
            row["title"] = info.get("display_name") or sender or row["other_oid"] or "(unknown)"
            row["email"] = info.get("email") or ""
        return rows


def public_chat(row: dict) -> dict:
    out = {
        "id": row["id"],
        "account": row.get("account") or "",
        "kind": row["kind"],
        "title": row["title"],
        "email": row["email"],
        "topic": row["topic"],
        "last_from": row["last_from"],
        "unread": bool(row.get("unread", False)),
        "preview": row["preview"],
        "at": row["at"],
    }
    if row.get("last_message_id"):
        out["last_message_id"] = row["last_message_id"]
    return out


def stamp(session: Session, rows: list[dict]) -> list[dict]:
    for row in rows:
        row["account"] = session.account["upn"]
        row["_session"] = session
    return rows


def open_sessions(accounts: list[dict], account_query: str) -> list[Session]:
    chosen = live_accounts(select_accounts(accounts, account_query))
    directories = directory_list(accounts)
    return [Session(account, directories) for account in chosen]


def current_session(accounts: list[dict], account_query: str) -> Session:
    return open_sessions(accounts, account_query)[0]


def match_chats(rows: list[dict], query: str) -> tuple[list[dict], list[dict]]:
    q = norm(query)
    if not q:
        return rows, rows
    people = [r for r in rows if r["kind"] == "1:1" and (q in norm(r["title"]) or q in norm(r.get("email")))]
    if people:
        exact = [
            r for r in people
            if norm(r["title"]) == q
            or norm(r["title"]).startswith(q + " ")
            or norm(r["title"]).startswith(q + ",")
            or ("@" in q and norm(r.get("email")) == q)
        ]
        return (exact or people), people
    topics = [r for r in rows if q in norm(r["topic"]) or q in norm(r["title"]) or q in norm(r.get("email"))]
    exact = [r for r in topics if norm(r["topic"]) == q]
    return (exact or topics), topics


def settled(rows: list[dict], query: str) -> bool:
    chosen, _ = match_chats(rows, query)
    if len(chosen) != 1:
        return False
    q = norm(query)
    title = norm(chosen[0]["title"])
    topic = norm(chosen[0]["topic"])
    email = norm(chosen[0].get("email"))
    return title == q or title.startswith(q + " ") or title.startswith(q + ",") or topic == q or ("@" in q and email == q)


def load_chats(session: Session, query: str = "", max_pages: int = 8, limit: int = 20) -> list[dict]:
    rows = []
    for page in session.iter_pages(max_pages=1 if not query else max_pages):
        batch = [session.summarize(conv) for conv in page]
        if not query:
            rows.extend(batch)
            break
        ones = [r for r in batch if r["kind"] == "1:1"]
        rest = [r for r in batch if r["kind"] != "1:1"]
        session.hydrate(rest)
        ones.sort(key=lambda r: r["at"], reverse=True)
        for start in range(0, len(ones), 6):
            session.hydrate(ones[start : start + 6])
            if settled(rows + batch, query):
                rows.extend(batch)
                return stamp(session, rows)
        rows.extend(batch)
        if settled(rows, query):
            break
    if not query:
        rows.sort(key=lambda r: r["at"], reverse=True)
        session.hydrate(rows[:limit])
    return stamp(session, rows)


def find_chat_with_oid(session: Session, oid: str, max_pages: int = 20) -> list[dict]:
    oid = (oid or "").lower()
    if not oid:
        return []
    for page in session.iter_pages(max_pages=max_pages):
        hits = [session.summarize(conv) for conv in page if oid in (conv.get("id") or "").lower()]
        if hits:
            session.hydrate(hits)
            return stamp(session, hits)
    return []


def dedupe_chats(rows: list[dict]) -> list[dict]:
    seen = {}
    for row in rows:
        key = (row.get("account") or "", row["id"])
        if key not in seen or row["at"] > seen[key]["at"]:
            seen[key] = row
    return list(seen.values())


def resolve_chats(accounts: list[dict], query: str, account_query: str, chat_id: str = "") -> list[dict]:
    sessions = open_sessions(accounts, account_query)
    if chat_id:
        session = sessions[0]
        return [{
            "id": chat_id, "kind": "chat", "title": chat_id, "email": "",
            "topic": "", "last_from": "", "preview": "", "at": "",
            "account": session.account["upn"], "_session": session,
        }]
    target = identified_account(accounts, query)
    if target:
        others = [a for a in accounts if a["me"] != target["me"]]
        found = []
        ordered = sorted(sessions, key=lambda s: s.me != target["me"])
        for session in ordered:
            if session.me == target["me"]:
                for other in others:
                    found.extend(find_chat_with_oid(session, other["me"]))
            else:
                found.extend(find_chat_with_oid(session, target["me"]))
        if found:
            return dedupe_chats(found)
    rows = []
    for session in sessions:
        rows.extend(load_chats(session, query=query))
    if query:
        chosen, _ = match_chats(rows, query)
        return dedupe_chats(chosen)
    return dedupe_chats(rows)


def directory_people(accounts: list[dict], query: str, account_query: str) -> list[dict]:
    query = query.strip()
    if not query:
        raise CliError({"error": "query", "message": "Enter a name, alias, or email."})
    directories = directory_list(select_accounts(accounts, account_query))
    if not directories:
        raise CliError({"error": "expired", "message": "No valid Teams directory session for the selected account."})
    people = {}
    for directory in directories:
        url = f"https://teams.microsoft.com/api/mt/part/{directory['region']}/beta/users/searchV2"
        status, raw = request_json(url, directory["token"], method="POST", payload=query)
        data = parse_json(status, raw, "directory search")
        for person in data.get("value") or []:
            oid = (person.get("objectId") or "").lower()
            if person.get("objectType") != "User" or not OID_RE.fullmatch(oid):
                continue
            account = directory["upn"]
            people.setdefault((account, oid), {
                "name": person.get("displayName") or "",
                "email": person.get("mail") or person.get("email") or "",
                "alias": person.get("alias") or "",
                "upn": person.get("userPrincipalName") or "",
                "object_id": oid,
                "account": account,
            })
    return list(people.values())


def exact_directory_match(person: dict, query: str) -> bool:
    name, upn, email = person["name"], person["upn"], person["email"]
    identifiers = {name, name.partition(",")[0], person["alias"], upn, email}
    identifiers.update(address.partition("@")[0] for address in (email, upn))
    return norm(query) in {norm(v) for v in identifiers if v}


def exact_directory_person(accounts: list[dict], query: str, account_query: str) -> dict:
    people = directory_people(accounts, query, account_query)
    exact = [p for p in people if exact_directory_match(p, query)]
    if len(exact) != 1:
        if not people:
            raise CliError({"error": "person_not_found", "query": query})
        raise CliError({
            "error": "ambiguous",
            "message": "Pass an exact directory name, alias, or email, and --account if needed.",
            "matches": (exact or people)[:20],
        }, code=2)
    return exact[0]


def resolve_person_chat(accounts: list[dict], query: str, account_query: str, start_chat: bool = False) -> list[dict]:
    person = exact_directory_person(accounts, query, account_query)
    session = open_sessions(accounts, person["account"])[0]
    oid = person["object_id"]
    own_oid = (session.me or "").lower()
    if OID_RE.fullmatch(own_oid) and own_oid != oid:
        first, second = sorted((own_oid, oid))
        canonical_id = f"19:{first}_{second}@unq.gbl.spaces"
        reverse_id = f"19:{second}_{first}@unq.gbl.spaces"
        for chat_id in (canonical_id, reverse_id):
            encoded = urllib.parse.quote(chat_id, safe="")
            try:
                conversation = session.get(f"{chat_svc(session.account)}/users/ME/conversations/{encoded}")
            except CliError as exc:
                if exc.payload.get("status") == 404:
                    continue
                raise
            row = session.summarize(conversation)
            if row["id"] == chat_id and row["kind"] == "1:1" and row["other_oid"] == oid:
                row["title"] = person["name"]
                row["email"] = person["email"] or person["upn"]
                return stamp(session, [row])
            if start_chat:
                raise CliError({
                    "error": "unexpected_chat",
                    "message": "Teams returned a conversation that could not be verified as this person's 1:1 chat.",
                    "chat": chat_id,
                })
        if start_chat:
            return stamp(session, [{
                "id": canonical_id, "kind": "1:1", "title": person["name"],
                "email": person["email"] or person["upn"], "topic": "", "last_from": "",
                "preview": "", "at": "", "_first_message": True,
            }])
    found = find_chat_with_oid(session, oid)
    if found:
        return found
    raise CliError({
        "error": "chat_not_found",
        "person": person,
        "message": "No existing 1:1 chat was found for this person. Pass --start-chat to send the first text message.",
    })


def read_target(args) -> dict:
    accounts = load_accounts()
    if args.person:
        return resolve_person_chat(accounts, args.person, args.account)[0]
    session = current_session(accounts, args.account)
    return {"id": args.chat, "_session": session}


def raw_message_attachments(row: dict) -> list[dict]:
    attachments = []
    files_raw = (row.get("properties") or {}).get("files")
    if isinstance(files_raw, str) and files_raw not in ("", "[]"):
        try:
            parsed = json.loads(files_raw)
        except json.JSONDecodeError:
            parsed = []
        if isinstance(parsed, list):
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                info = item.get("fileInfo") if isinstance(item.get("fileInfo"), dict) else {}
                attachments.append({
                    "kind": "file",
                    "id": item.get("itemid") or item.get("id") or "",
                    "name": item.get("fileName") or item.get("title") or "attachment",
                    "type": item.get("fileType") or item.get("type") or "",
                    "share_url": info.get("shareUrl") or "",
                    "object_url": item.get("objectUrl") or info.get("fileUrl") or "",
                    "base_url": item.get("baseUrl") or info.get("siteUrl") or "",
                })
    for img in extract_ams_images(row.get("content") or ""):
        attachments.append({
            "kind": "image", "id": img["id"], "name": img["name"], "type": img["type"], "url": img["url"],
        })
    return attachments


def public_message(row: dict) -> dict:
    content = row.get("content") or ""
    message_type = row.get("messagetype") or ""
    reference = row.get("secondaryReferenceId") or ""
    source, separator, source_id = reference.rpartition("_M_")
    props = row.get("properties") or {}
    activity = props.get("activity") if isinstance(props.get("activity"), dict) else {}
    sender = (
        row.get("imdisplayname")
        or activity.get("sourceUserImDisplayName")
        or row.get("fromDisplayNameInToken")
        or row.get("from")
    )
    result: dict = {
        "id": row.get("id"),
        "chat": row.get("conversationid"),
        "sent_at": row.get("originalarrivaltime"),
        "sender": sender,
        "type": message_type,
        "text": html_to_readable_text(content) if "html" in message_type.casefold() else content,
    }
    if activity.get("sourceThreadId") or row.get("clumpId") or source.startswith("T_"):
        result["source_chat"] = activity.get("sourceThreadId") or row.get("clumpId") or source[2:]
    if activity.get("sourceThreadTopic"):
        result["source_topic"] = activity["sourceThreadTopic"]
    if activity.get("sourceMessageId") or (separator and source_id.isdigit()):
        result["source_message"] = str(activity.get("sourceMessageId") or source_id)
    if reference:
        result["reference"] = reference
    if "html" in message_type.casefold():
        links = re.findall(r"""\bhref=["'](https?://[^"'<>]+)["']""", content, flags=re.I)
        if links:
            result["links"] = list(dict.fromkeys(unescape(link) for link in links))
        images = extract_ams_images(content)
        if images:
            result["images"] = images
    files_raw = props.get("files")
    if isinstance(files_raw, str) and files_raw not in ("", "[]"):
        try:
            parsed_files = json.loads(files_raw)
        except json.JSONDecodeError:
            parsed_files = []
        if isinstance(parsed_files, list) and parsed_files:
            result["files"] = [
                {
                    "name": item.get("fileName") or item.get("title") or "",
                    "type": item.get("fileType") or item.get("type") or "",
                    "url": (item.get("fileInfo") or {}).get("shareUrl") or item.get("objectUrl") or "",
                }
                for item in parsed_files if isinstance(item, dict)
            ]
    return result


def message_page(session: Session, chat: str, limit: int, feed: str = "", cursor: str = "") -> tuple[list[dict], str | None]:
    parameters: dict = {"pageSize": limit, "view": "msnp24Equivalent"}
    if feed and feed != "notes":
        parameters["startTime"] = 1
    cursor_keys = {"startTime", "syncState"}
    if cursor:
        try:
            pagination = dict(urllib.parse.parse_qsl(cursor, strict_parsing=True, max_num_fields=2))
        except ValueError as exc:
            raise CliError({"error": "cursor", "message": "Use next_cursor from the previous page."}) from exc
        if not pagination or pagination.keys() - cursor_keys:
            raise CliError({"error": "cursor", "message": "Use next_cursor from the previous page."})
        parameters.update(pagination)
    url = f"{conversation_route(chat, account=session.account)}/messages?{urllib.parse.urlencode(parameters)}"
    data = session.get(url)
    rows = data.get("messages") or []
    link = (data.get("_metadata") or {}).get("backwardLink") or ""
    next_params = [(k, v) for k, v in urllib.parse.parse_qsl(urllib.parse.urlsplit(link).query) if k in cursor_keys]
    next_cursor = urllib.parse.urlencode(next_params) or None
    return [public_message(row) for row in rows[:limit]], next_cursor


def external_thread_emails(session: Session, thread_id: str, fallback_email: str = "") -> list[str]:
    sender_domain = session.account["upn"].casefold().partition("@")[2]
    emails = {}
    if fallback_email and "@" in fallback_email:
        emails[fallback_email.casefold()] = fallback_email.strip()
    if session.account.get("mt") is not None:
        encoded = urllib.parse.quote(thread_id, safe="")
        try:
            data = session.get(f"{chat_svc(session.account)}/threads/{encoded}/members")
        except CliError:
            data = {}
        oids = []
        me_lower = (session.me or "").lower()
        for member in data.get("members") or []:
            found = OID_RE.findall(member.get("id") or "")
            oid = found[-1].lower() if found else ""
            if oid and oid != me_lower and oid not in oids:
                oids.append(oid)
                if len(oids) >= 25:
                    break
        if oids:
            with ThreadPoolExecutor(max_workers=4) as pool:
                profiles = list(pool.map(session.profile, oids))
            for info in profiles:
                email = (info.get("email") or "").strip()
                if email and "@" in email:
                    emails.setdefault(email.casefold(), email)
    return [addr for key, addr in emails.items() if key.partition("@")[2] != sender_domain]


def resolve_mention_person(accounts: list[dict], session: Session, thread_id: str, query: str, member_cache: dict) -> dict:
    raw = (query or "").strip().lstrip("@").strip()
    if not raw:
        raise CliError({"error": "mention", "message": "Empty --mention value."})

    oid_match = OID_RE.findall(raw)
    if oid_match and (OID_RE.fullmatch(raw.lower()) or raw.lower().startswith("8:orgid:")):
        oid = oid_match[-1].lower()
        info = session.profile(oid)
        display_name = (info.get("display_name") or info.get("name") or info.get("email") or oid).strip()
        return {"object_id": oid, "name": display_name, "email": info.get("email") or ""}

    if "members" not in member_cache:
        member_cache["members"] = []
        if thread_id and session.account.get("mt") is not None:
            encoded = urllib.parse.quote(thread_id, safe="")
            try:
                data = session.get(f"{chat_svc(session.account)}/threads/{encoded}/members")
            except CliError:
                data = {}
            oids = []
            for member in data.get("members") or []:
                found = OID_RE.findall(member.get("id") or "")
                oid = found[-1].lower() if found else ""
                if oid and oid not in oids:
                    oids.append(oid)
                    if len(oids) >= 50:
                        break
            if oids:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    profiles = list(pool.map(session.profile, oids))
                for oid, info in zip(oids, profiles):
                    member_cache["members"].append({
                        "object_id": oid,
                        "name": (info.get("display_name") or info.get("name") or "").strip(),
                        "email": (info.get("email") or "").strip(),
                    })

    q_norm = norm(raw)
    exact_members, partial_members = [], []
    for member in member_cache["members"]:
        name, email = member["name"], member["email"]
        short_name = name.partition(",")[0].strip()
        email_local = email.partition("@")[0].strip()
        exact_keys = {norm(v) for v in (name, short_name, email, email_local) if v}
        if q_norm in exact_keys:
            exact_members.append(member)
        elif any(q_norm in norm(v) for v in (name, email) if v):
            partial_members.append(member)

    if len(exact_members) == 1:
        return exact_members[0]
    if not exact_members and len(partial_members) == 1:
        return partial_members[0]

    person = exact_directory_person(accounts, raw, session.account["upn"])
    return {
        "object_id": person["object_id"].lower(),
        "name": (person["name"] or person["email"] or raw).strip(),
        "email": person.get("email") or "",
    }


def build_mentions(accounts: list[dict], session: Session, thread_id: str, mention_queries: list[str]) -> tuple[list[dict], list[dict]]:
    if not mention_queries:
        return [], []
    member_cache: dict = {}
    resolved = []
    seen_oids = set()
    for query in mention_queries:
        person = resolve_mention_person(accounts, session, thread_id, query, member_cache)
        oid = person["object_id"]
        if oid in seen_oids:
            continue
        seen_oids.add(oid)
        resolved.append({
            "itemid": len(resolved),
            "query": (query or "").strip().lstrip("@").strip(),
            "displayName": person["name"],
            "mri": f"8:orgid:{oid}",
            "email": person.get("email") or "",
        })
    props_list = [
        {
            "@type": "http://schema.skype.com/Mention",
            "itemid": item["itemid"],
            "mri": item["mri"],
            "mentionType": "person",
            "displayName": item["displayName"],
        }
        for item in resolved
    ]
    return resolved, props_list


def build_reply_quote_html(session: Session, chat_id: str, reply_to_id: str) -> tuple[str, dict]:
    row = session.get(message_route(chat_id, reply_to_id, account=session.account))
    sender_name = (row.get("imdisplayname") or "").strip() or "(unknown)"
    sender_uri = str(row.get("from") or "")
    mri = urllib.parse.unquote(sender_uri.rsplit("/", 1)[-1] if "/" in sender_uri else sender_uri)
    preview = strip_html(row.get("content") or "")[:160]
    quote_html = (
        f'<blockquote itemscope="" itemtype="http://schema.skype.com/Reply" itemid="{escape(str(reply_to_id))}">'
        f'<strong itemprop="mri" itemid="{escape(mri)}">{escape(sender_name)}</strong>'
        f'<span itemprop="time" itemid="{escape(str(reply_to_id))}"></span>'
        f'<p itemprop="preview">{escape(preview)}</p>'
        f"</blockquote>"
    )
    return quote_html, {"id": str(reply_to_id), "sender": sender_name, "preview": preview}


def post_message(
    token: str,
    thread_id: str,
    sender: str,
    content: str,
    message_type: str,
    references,
    properties=None,
    account: dict | None = None,
) -> tuple[int, str]:
    encoded = urllib.parse.quote(thread_id, safe="")
    payload: dict = {
        "content": content,
        "messagetype": message_type,
        "contenttype": "text",
        "clientmessageid": f"{int(time.time() * 1000)}{uuid.uuid4().int % 10_000_000:07d}",
        "imdisplayname": sender,
    }
    if references:
        payload["amsreferences"] = references
    if properties:
        payload["properties"] = properties
    status, raw = request_json(
        f"{chat_svc(account)}/users/ME/conversations/{encoded}/messages",
        token,
        method="POST",
        payload=payload,
    )
    if status not in (200, 201, 202):
        parse_json(status, raw, "send")
    message_id = ""
    if raw:
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            body = None
        if isinstance(body, dict):
            message_id = str(body.get("id") or body.get("OriginalArrivalTime") or "")
    return status, message_id


def meeting_chat(event: dict) -> str | None:
    url = event.get("joinOnlineMeetingUrl") or event.get("skypeTeamsMeetingUrl") or ""
    path = urllib.parse.urlsplit(url).path.split("/")
    if "meetup-join" in path:
        index = path.index("meetup-join") + 1
        chat = urllib.parse.unquote(path[index]) if len(path) > index else ""
        if chat.startswith("19:meeting_") and chat.endswith("@thread.v2"):
            return chat
    return None


def fetch_conversation_folders(account: dict) -> list[dict]:
    """Fetch Teams Favorites and UserCreated sidebar folders via CSA API (headless)."""
    csa_tok = ensure_csa_token(account)
    if not csa_tok:
        return []
    reg = ((account.get("region") or "apac").split("-", 1)[0]) or "apac"
    url = f"https://teams.microsoft.com/api/csa/{reg}/api/v1/teams/users/me/conversationFolders"
    status, raw = request_json(url, csa_tok)
    if status == 401:
        csa_tok = ensure_csa_token(account)
        if csa_tok:
            status, raw = request_json(url, csa_tok)
    data = parse_json(status, raw, "conversationFolders")
    folders = []
    for f in data.get("conversationFolders") or []:
        if not isinstance(f, dict) or f.get("isDeleted"):
            continue
        ftype = str(f.get("folderType") or "")
        if ftype not in ("Favorites", "UserCreated"):
            continue
        raw_items = f.get("conversationFolderItems") or f.get("conversations") or []
        conv_ids = []
        for item in raw_items:
            if isinstance(item, dict):
                cid = str(item.get("conversationId") or item.get("id") or "")
            elif isinstance(item, str):
                cid = item
            else:
                cid = ""
            if cid and not cid.endswith("@thread.tacv2"):
                conv_ids.append(cid)
        folders.append({
            "id": str(f.get("id") or ""),
            "name": str(f.get("name") or ftype),
            "folder_type": ftype,
            "is_favorite": ftype == "Favorites",
            "conversation_ids": conv_ids,
        })
    return folders


def fetch_calendar_meetings(session: Session, start_time, end_time, limit: int = 20, offset: int = 0) -> tuple[list[dict], int | None]:
    query = urllib.parse.urlencode({
        "startDate": start_time.isoformat(),
        "endDate": end_time.isoformat(),
        "$top": limit,
        "$skip": offset,
        "$count": "true",
        "$orderby": "startTime asc",
    })
    data = session.get(f"{middle_tier(session)}/v2.1/me/calendars/calendarView?{query}", which="mt")
    meetings = [calendar_meeting(item) for item in data.get("value") or []]
    return meetings, data.get("count")


CALENDAR_FIELDS = (
    "objectId", "organizerName", "isOnlineMeeting", "isCancelled", "location",
    "joinOnlineMeetingUrl", "skypeTeamsMeetingUrl",
)


def calendar_meeting(item: dict) -> dict:
    """calendarView item as printed: local start/end, dates for all-day events."""
    meeting = {"subject": item.get("subject")}
    start, end = parse_instant(item.get("startTime")), parse_instant(item.get("endTime"))
    all_day = str(item.get("isAllDayEvent")).strip().lower() in ("true", "1")
    if start is None or end is None:
        meeting["start"], meeting["end"] = item.get("startTime"), item.get("endTime")
    elif all_day:
        # All-day events are floating dates stored at UTC midnight with an exclusive end (seen live on a +08:00
        # calendar: 2026-12-21T00:00:00+00:00 -> 2026-12-22T00:00:00+00:00, eventTimeZone 'Utc'), so the UTC date is theirs.
        meeting["start"] = start.date().isoformat()
        meeting["end"] = max(end - timedelta(days=1), start).date().isoformat()
    else:
        meeting["start"], meeting["end"] = local_iso(start), local_iso(end)
    meeting["is_all_day"] = all_day
    meeting.update({field: item.get(field) for field in CALENDAR_FIELDS})
    meeting["chat"] = meeting_chat(item)
    return meeting
