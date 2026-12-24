"""AMS inline image and OneDrive/SharePoint file attachment upload & download."""

from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.parse
import uuid

from .auth import read_cookie_rows, try_auto_refresh
from .config import AMS_CLIENT_VERSION, AMS_ROOT, OID_RE, STATE, CliError, chat_svc, redact
from .formatting import extension_of
from .http import BROWSER_USER_AGENT, ams_request, download_bytes_request, spo_json, spo_raw_request, spo_session_request


def thread_permissions(session, thread_id: str) -> dict[str, list[str]]:
    permissions = {thread_id: ["read"]}
    encoded = urllib.parse.quote(thread_id, safe="")
    try:
        data = session.get(f"{chat_svc(session.account)}/threads/{encoded}/members")
    except CliError:
        return permissions
    for member in data.get("members") or []:
        member_id = member.get("id")
        if member_id:
            permissions[member_id] = ["read"]
    return permissions


def ams_create(token: str, permissions: dict, kind: str, filename: str) -> str:
    body = json.dumps({"type": kind, "permissions": permissions, "filename": filename}).encode()
    status, raw = ams_request(token, AMS_ROOT, "POST", body, "application/json")
    if status not in (200, 201):
        raise CliError({
            "error": "upload",
            "status": status,
            "message": redact(raw[:180].decode("utf-8", "replace")),
        })
    object_id = json.loads(raw.decode("utf-8")).get("id")
    if not object_id:
        raise CliError({"error": "upload", "message": "AMS object id missing."})
    return object_id


def ams_put(token: str, object_id: str, content_name: str, data: bytes) -> None:
    status, raw = ams_request(
        token,
        f"{AMS_ROOT}/{urllib.parse.quote(object_id, safe='')}/content/{content_name}",
        "PUT",
        data,
        "application/octet-stream",
    )
    if status not in (200, 201):
        raise CliError({
            "error": "upload",
            "status": status,
            "message": redact(raw[:180].decode("utf-8", "replace")),
        })


def _sp_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _drive_jars() -> dict[str, dict[str, str]]:
    jars: dict[str, dict[str, str]] = {}
    for (host, name, _blob), val in read_cookie_rows(
        "select host_key, name, encrypted_value from cookies "
        "where host_key like '%-my.sharepoint.com'"
    ):
        if val:
            jars.setdefault((host or "").lstrip("."), {})[name] = val
    return {host: jar for host, jar in jars.items() if re.fullmatch(r"[a-zA-Z0-9-]+-my\.sharepoint\.com", host)}


def _load_onedrive_session_once(account: dict) -> dict | None:
    jars = _drive_jars()
    me = (account.get("me") or "").lower()
    upn = (account.get("upn") or "").casefold()
    for host, jar in jars.items():
        if "SPOIDCRL" not in jar:
            continue
        cookie_hdr = "; ".join(f"{k}={v}" for k, v in jar.items())
        base_url = f"https://{host}"
        status, raw = spo_raw_request(f"{base_url}/_api/v2.0/drive", cookie_hdr=cookie_hdr, timeout=25)
        if status != 200:
            continue
        try:
            drive = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        user = ((drive.get("owner") or {}).get("user")) or {}
        owner_id = (user.get("id") or "").lower()
        owner_email = (user.get("email") or "").casefold()
        if not ((me and owner_id == me) or (upn and owner_email == upn)):
            continue
        web_url = (drive.get("webUrl") or "").rstrip("/")
        site_url = (web_url[: -len("/Documents")] if web_url.endswith("/Documents") else web_url) or base_url
        if not (site_url == base_url or site_url.startswith(base_url + "/")):
            continue
        ctx_status, ctx_raw = spo_raw_request(
            f"{site_url}/_api/contextinfo",
            cookie_hdr=cookie_hdr,
            method="POST",
            data=b"",
            headers={"Accept": "application/json;odata=verbose"},
            timeout=25,
        )
        digest = ""
        if ctx_status == 200:
            try:
                ctx = json.loads(ctx_raw.decode("utf-8"))
                digest = (
                    (((ctx.get("d") or {}).get("GetContextWebInformation") or {}).get("FormDigestValue"))
                    or ctx.get("FormDigestValue")
                    or ""
                )
            except (UnicodeDecodeError, json.JSONDecodeError):
                digest = ""
        if not digest:
            continue
        return {"base_url": base_url, "cookie": cookie_hdr, "digest": digest, "site_url": site_url}
    return None


def verified_drive(account: dict) -> dict:
    # Chromium can persist the new cookie a little after navigation.
    for delay in (0, 1, 2, 3):
        if delay:
            time.sleep(delay)
        session = _load_onedrive_session_once(account)
        if session:
            return session
    raise CliError({
        "error": "onedrive_auth",
        "message": "Could not verify OneDrive owner and form digest. Open OneDrive for this Teams account and retry.",
    })


def load_onedrive_session(account: dict) -> dict:
    session = _load_onedrive_session_once(account)
    if session is None:
        hosts = list(_drive_jars()) if STATE.auto_refresh else []
        drive_url = f"https://{hosts[0]}/" if len(hosts) == 1 else ""
        if not try_auto_refresh(need_browser=True, drive_url=drive_url):
            raise CliError({"error": "onedrive_auth", "message": "No verified OneDrive session. Open OneDrive and retry."})
        session = verified_drive(account)

    def renew() -> bool:
        if not STATE.auto_refresh:
            return False
        # A stale form digest can be replaced without opening a browser.
        fresh = _load_onedrive_session_once(account)
        if not fresh:
            if not try_auto_refresh(need_browser=True, drive_url=session["site_url"], during_upload=True):
                return False
            fresh = verified_drive(account)
        if fresh["site_url"] != session["site_url"] or fresh["base_url"] != session["base_url"]:
            raise CliError({"error": "onedrive_auth", "message": "OneDrive site changed during upload. Retry."})
        session.update(fresh)
        return True

    session["renew"] = renew
    return session


def _ensure_chat_files_folder(spo: dict, folder_rel: str) -> None:
    qs = urllib.parse.urlencode({"@p": _sp_quote(folder_rel)})
    status, raw = spo_session_request(
        spo,
        f"{spo['site_url']}/_api/web/GetFolderByServerRelativePath(decodedurl=@p)?{qs}",
        what="folder_probe",
        headers={"Accept": "application/json;odata=nometadata"},
        timeout=25,
    )
    if status not in (200, 404):
        raise CliError({"error": "upload", "what": "folder_probe", "status": status})
    exists = False
    if status == 200:
        try:
            exists = bool(json.loads(raw.decode("utf-8")).get("Exists", True))
        except (UnicodeDecodeError, json.JSONDecodeError):
            exists = True
    if status == 404 or not exists:
        spo_json(
            spo,
            f"/_api/web/Folders/AddUsingPath(decodedurl=@p)?{qs}",
            method="POST",
            data=b"",
            extra_headers={"Accept": "application/json;odata=nometadata", "X-RequestDigest": spo["digest"]},
            what="ensure_chat_folder",
        )


def _available_chat_filename(spo: dict, filename: str) -> str:
    stem, dot_ext = os.path.splitext(filename)
    candidate = filename
    for attempt in range(1, 50):
        encoded = urllib.parse.quote(f"Microsoft Teams Chat Files/{candidate}", safe="/")
        status, _ = spo_session_request(
            spo,
            f"{spo['site_url']}/_api/v2.0/drive/root:/{encoded}?$select=id",
            what="filename_probe",
            timeout=25,
        )
        if status == 404:
            return candidate
        if status != 200:
            raise CliError({"error": "upload", "what": "filename_probe", "status": status})
        candidate = f"{stem} ({attempt}){dot_ext}"
    return f"{stem}_{int(time.time())}{dot_ext}"


def _create_sp_share_link(spo: dict, file_rel: str) -> tuple[str, str]:
    fqs = urllib.parse.urlencode({"@p": _sp_quote(file_rel)})
    headers = {
        "Accept": "application/json;odata=nometadata",
        "Content-Type": "application/json;odata=nometadata",
        "X-RequestDigest": spo["digest"],
    }
    for link_kind in (3, 2):
        try:
            resp = spo_json(
                spo,
                f"/_api/web/GetFileByServerRelativePath(decodedurl=@p)/ListItemAllFields/ShareLink?{fqs}",
                method="POST",
                payload={"request": {"createLink": True, "settings": {"linkKind": link_kind}}},
                extra_headers=headers,
                what=f"share_link_{link_kind}",
            )
        except CliError as exc:
            if link_kind == 2 or exc.payload.get("error") != "upload" or exc.payload.get("status") != 400:
                raise
            continue
        info = (
            resp.get("sharingLinkInfo")
            or ((resp.get("d") or {}).get("ShareLink") or {}).get("sharingLinkInfo")
            or {}
        )
        url = info.get("Url") or ""
        share_id = info.get("ShareId") or ""
        if url:
            return share_id, url
    return "", ""


def upload_chat_file(spo: dict, path: str, external_emails: list[str] | None = None) -> tuple[dict, dict]:
    filename = os.path.basename(path)
    site_path = urllib.parse.urlsplit(spo["site_url"]).path.rstrip("/")
    folder_rel = f"{site_path}/Documents/Microsoft Teams Chat Files"
    _ensure_chat_files_folder(spo, folder_rel)
    candidate = _available_chat_filename(spo, filename)
    size = os.path.getsize(path)
    write_headers = {
        "Accept": "application/json;odata=nometadata",
        "X-RequestDigest": spo["digest"],
        "Content-Type": "application/octet-stream",
    }
    add_qs = urllib.parse.urlencode({"@p": _sp_quote(folder_rel), "@f": _sp_quote(candidate)})
    add_url = f"/_api/web/GetFolderByServerRelativePath(decodedurl=@p)/Files/AddUsingPath(decodedurl=@f,overwrite=false)?{add_qs}"
    if size <= 48 * 1024 * 1024:
        with open(path, "rb") as handle:
            data = handle.read()
        uploaded = spo_json(spo, add_url, method="POST", data=data, extra_headers=write_headers, what="upload_small")
    else:
        uploaded = spo_json(spo, add_url, method="POST", data=b"", extra_headers=write_headers, what="upload_init")
        file_rel_init = f"{folder_rel}/{uploaded.get('Name') or candidate}"
        fqs = urllib.parse.urlencode({"@p": _sp_quote(file_rel_init)})
        upload_id = str(uuid.uuid4())
        chunk_size = 10 * 1024 * 1024
        with open(path, "rb") as handle:
            offset = 0
            while offset < size:
                chunk = handle.read(chunk_size)
                is_first = offset == 0
                is_last = offset + len(chunk) >= size
                if is_first and is_last:
                    ep = f"/_api/web/GetFileByServerRelativePath(decodedurl=@p)/FinishUpload(uploadId=guid'{upload_id}',fileOffset=0)?{fqs}"
                elif is_first:
                    ep = f"/_api/web/GetFileByServerRelativePath(decodedurl=@p)/StartUpload(uploadId=guid'{upload_id}')?{fqs}"
                elif is_last:
                    ep = f"/_api/web/GetFileByServerRelativePath(decodedurl=@p)/FinishUpload(uploadId=guid'{upload_id}',fileOffset={offset})?{fqs}"
                else:
                    ep = f"/_api/web/GetFileByServerRelativePath(decodedurl=@p)/ContinueUpload(uploadId=guid'{upload_id}',fileOffset={offset})?{fqs}"
                uploaded = spo_json(spo, ep, method="POST", data=chunk, extra_headers=write_headers, what="upload_chunk")
                offset += len(chunk)
    actual_name = uploaded.get("Name") or candidate
    encoded_rel = urllib.parse.quote(f"Microsoft Teams Chat Files/{actual_name}", safe="/")
    item = spo_json(
        spo,
        f"/_api/v2.0/drive/root:/{encoded_rel}?$select=id,name,webUrl,eTag,sharepointIds,size",
        what="item_metadata",
    )
    item_id = item.get("id")
    if not item_id:
        raise CliError({"error": "upload", "file": filename, "message": "Uploaded OneDrive item id missing."})
    sids = item.get("sharepointIds") or {}
    unique_id = (sids.get("listItemUniqueId") or "").lower()
    if not unique_id:
        etag_match = OID_RE.search(item.get("eTag") or "")
        unique_id = etag_match.group(0).lower() if etag_match else str(uuid.uuid4())
    site_url = (sids.get("siteUrl") or spo["site_url"]).rstrip("/")
    site_url_slash = site_url + "/"
    final_name = item.get("name") or actual_name
    ext = extension_of(final_name)
    object_url = f"{site_url}/Documents/Microsoft Teams Chat Files/{final_name}"
    file_rel = f"{folder_rel}/{final_name}"
    share_id, share_url = _create_sp_share_link(spo, file_rel)
    if not share_id or not share_url:
        perms = spo_json(spo, f"/_api/v2.0/drive/items/{urllib.parse.quote(item_id, safe='')}/permissions", what="item_permissions")
        for perm in perms.get("value") or []:
            if isinstance(perm, dict) and perm.get("link"):
                share_id = share_id or perm.get("id") or ""
                share_url = share_url or (perm.get("link") or {}).get("webUrl") or ""
                if share_id and share_url:
                    break
    share_url = share_url or item.get("webUrl") or object_url
    if external_emails:
        try:
            spo_json(
                spo,
                "/_api/SP.Web.ShareObject",
                method="POST",
                payload={
                    "url": object_url,
                    "peoplePickerInput": json.dumps([{"Key": email} for email in external_emails]),
                    "roleValue": "role:1073741826",
                    "sendEmail": False,
                    "useSimplifiedRoles": True,
                },
                extra_headers={
                    "Accept": "application/json;odata=nometadata",
                    "Content-Type": "application/json;odata=nometadata",
                    "X-RequestDigest": spo["digest"],
                },
                what="invite_external",
            )
        except CliError as exc:
            if exc.payload.get("error") != "upload":
                raise
    chiclet = {
        "itemid": unique_id,
        "fileName": final_name,
        "fileType": ext,
        "fileInfo": {
            "itemId": None,
            "fileUrl": object_url,
            "siteUrl": site_url_slash,
            "serverRelativeUrl": "",
            "shareUrl": share_url,
            "shareId": share_id,
        },
        "fileChicletState": {"serviceName": "p2p", "state": "active"},
        "@type": "http://schema.skype.com/File",
        "version": 2,
        "id": unique_id,
        "baseUrl": site_url_slash,
        "objectUrl": object_url,
        "type": ext,
        "title": final_name,
        "state": "active",
        "botFileProperties": {},
        "isUploadError": False,
        "permissionScope": "organization",
        "filePreview": {"previewUrl": None, "previewHeight": None, "previewWidth": None},
        "sharepointIds": {
            "driveId": None,
            "listId": sids.get("listId"),
            "listItemUniqueId": unique_id,
            "siteId": sids.get("siteId"),
            "siteUrl": site_url,
            "webId": sids.get("webId"),
        },
    }
    summary = {"name": final_name, "type": ext, "size": item.get("size", size), "url": share_url or object_url}
    return chiclet, summary


def load_sharepoint_jars() -> dict[str, str]:
    def _read() -> dict[str, str]:
        jars: dict[str, dict[str, str]] = {}
        for (host, name, _blob), val in read_cookie_rows(
            "select host_key, name, encrypted_value from cookies "
            "where host_key like '%sharepoint.com%'"
        ):
            if val:
                jars.setdefault((host or "").lstrip("."), {})[name] = val
        return {host: "; ".join(f"{k}={v}" for k, v in jar.items()) for host, jar in jars.items() if "SPOIDCRL" in jar}

    found = _read()
    if not found and try_auto_refresh(need_browser=True):
        found = _read()
    return found


def download_sharepoint_file(jars: dict[str, str], item: dict) -> bytes:
    share_url = item.get("share_url") or ""
    object_url = item.get("object_url") or ""
    candidate_url = share_url or object_url
    host = urllib.parse.urlsplit(candidate_url).hostname or urllib.parse.urlsplit(object_url).hostname or ""
    cookie_hdr = jars.get(host)
    if not cookie_hdr:
        raise CliError({
            "error": "onedrive_auth",
            "host": host,
            "message": f"No active SharePoint session (SPOIDCRL) for {host or 'this file host'}. Run 'ms-teams refresh --method browser' and retry.",
        })
    headers = {"Cookie": cookie_hdr, "Accept": "*/*", "User-Agent": BROWSER_USER_AGENT}
    if share_url:
        share_token = "u!" + base64.urlsafe_b64encode(share_url.encode("utf-8")).decode("ascii").rstrip("=")
        status, raw = download_bytes_request(f"https://{host}/_api/v2.0/shares/{share_token}/driveItem/content", headers)
        if 200 <= status < 300:
            return raw
    if object_url:
        obj_path = urllib.parse.unquote(urllib.parse.urlsplit(object_url).path)
        site_url = (item.get("base_url") or "").rstrip("/")
        if not site_url:
            parts = [p for p in obj_path.split("/") if p]
            site_url = f"https://{host}/" + "/".join(parts[:2]) if len(parts) >= 2 else f"https://{host}"
        fqs = urllib.parse.urlencode({"@p": _sp_quote(obj_path)})
        status, raw = download_bytes_request(f"{site_url}/_api/web/GetFileByServerRelativePath(decodedurl=@p)/$value?{fqs}", headers)
        if 200 <= status < 300:
            return raw
        raise CliError({
            "error": "download",
            "file": item.get("name") or "",
            "status": status,
            "message": redact(raw[:180].decode("utf-8", "replace")),
        })
    raise CliError({"error": "download", "file": item.get("name") or "", "message": "File URL could not be downloaded."})


def download_ams_image(token: str, item: dict) -> bytes:
    itemid = item.get("id") or ""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "*/*",
        "User-Agent": BROWSER_USER_AGENT,
        "x-ms-client-version": AMS_CLIENT_VERSION,
    }
    last_status = 0
    last_raw = b""
    for view in ("imgpsh_fullsize", "imgo"):
        url = f"{AMS_ROOT}/{urllib.parse.quote(itemid, safe='')}/views/{view}"
        status, raw = download_bytes_request(url, headers)
        if 200 <= status < 300:
            return raw
        last_status, last_raw = status, raw
    if last_status == 401:
        raise CliError({
            "error": "expired",
            "message": "Teams session was rejected. Run 'ms-teams refresh' or 'ms-teams login' and retry.",
        })
    raise CliError({
        "error": "download",
        "file": item.get("name") or itemid,
        "status": last_status,
        "message": redact(last_raw[:180].decode("utf-8", "replace")),
    })


def safe_output_path(out_arg: str, filename: str, allow_exact_file: bool = False, create_dirs: bool = True) -> str:
    clean_name = os.path.basename(filename or "attachment") or "attachment"
    raw_out = out_arg or "."
    target_path = os.path.abspath(os.path.expanduser(raw_out))
    has_ext = bool(os.path.splitext(os.path.basename(target_path))[1])
    if allow_exact_file and not raw_out.endswith(("/", os.sep)) and not os.path.isdir(target_path) and has_ext:
        parent = os.path.dirname(target_path) or "."
        if create_dirs:
            os.makedirs(parent, exist_ok=True)
        return target_path
    if create_dirs:
        os.makedirs(target_path, exist_ok=True)
    stem, dot_ext = os.path.splitext(clean_name)
    candidate = os.path.join(target_path, clean_name)
    counter = 1
    while os.path.exists(candidate):
        candidate = os.path.join(target_path, f"{stem} ({counter}){dot_ext}")
        counter += 1
    return candidate
