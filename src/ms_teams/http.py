"""HTTP transport with bounded retry on idempotent GETs."""

from __future__ import annotations

from collections import Counter
import urllib.parse
import http.client
import json
import ssl
import threading
import time
import urllib.error
import urllib.request

from .config import AMS_CLIENT_VERSION, CliError, redact

_attempt_lock = threading.Lock()
_api_attempts = 0
_purposes = Counter()


def api_breakdown():
    with _attempt_lock:
        return _purposes.copy()


def purpose(url):
    path = urllib.parse.urlsplit(url).path.lower()
    if "conversationfolders" in path:
        return "folders"
    if "/messages" in path:
        return "messages"
    if "/conversations" in path:
        return "chat_list" if path.rstrip("/").endswith("/conversations") else "chat_detail"
    if "/mt/" in path or "/users/" in path:
        return "profiles"
    return "other"



def api_attempts():
    """Process-wide count of Teams JSON request attempts, including retries."""
    with _attempt_lock:
        return _api_attempts


TRANSIENT_HTTP_STATUSES = {429, 502, 503, 504}
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def urlopen_with_retry(
    req: urllib.request.Request,
    timeout: float = 25,
    retryable: bool | None = None,
    timeout_msg: str = "Teams request timed out. Check the connection and retry.",
    *, count_api: bool = False,
) -> tuple[int, bytes]:
    method = (req.get_method() or "GET").upper()
    allow_retry = (method == "GET") if retryable is None else bool(retryable)
    max_attempts = 3 if allow_retry else 1
    last_exc: Exception | None = None

    global _api_attempts
    category = purpose(req.full_url) if count_api else None
    for attempt in range(max_attempts):
        if count_api:
            with _attempt_lock:
                _api_attempts += 1
                _purposes[category] += 1
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            if allow_retry and exc.code in TRANSIENT_HTTP_STATUSES and attempt + 1 < max_attempts:
                delay = 0.4 * (2 ** attempt)
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                if retry_after and str(retry_after).strip().isdigit():
                    delay = min(float(retry_after), 5.0)
                time.sleep(delay)
                continue
            return exc.code, raw
        except TimeoutError as exc:
            last_exc = exc
            if allow_retry and attempt + 1 < max_attempts:
                time.sleep(0.4 * (2 ** attempt))
                continue
            raise CliError({"error": "network", "message": timeout_msg}) from exc
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            ssl.SSLError,
            ConnectionResetError,
            BrokenPipeError,
            OSError,
        ) as exc:
            last_exc = exc
            if allow_retry and attempt + 1 < max_attempts:
                time.sleep(0.4 * (2 ** attempt))
                continue
            reason = getattr(exc, "reason", None) or str(exc)
            raise CliError({"error": "network", "message": redact(str(reason))}) from exc

    raise CliError({"error": "network", "message": redact(str(last_exc or "network error"))})


def request_json(
    url: str,
    token: str,
    method: str = "GET",
    payload=None,
    timeout: float = 25,
) -> tuple[int, bytes]:
    data = None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0",
    }
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    return urlopen_with_retry(req, timeout=timeout, count_api=True)


def parse_json(status: int, raw: bytes, what: str):
    if status == 401:
        raise CliError({
            "error": "expired",
            "message": "Teams session was rejected. Run 'ms-teams refresh' or 'ms-teams login' and retry.",
        })
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        snippet = redact(raw[:180].decode("utf-8", "replace"))
        raise CliError({"error": "http", "status": status, "what": what, "body": snippet}) from exc
    if status < 200 or status >= 300:
        message = ""
        if isinstance(body, dict):
            message = str(body.get("message") or body.get("errorCode") or "")[:180]
        raise CliError({"error": "http", "status": status, "what": what, "message": redact(message)})
    return body


def ams_request(token: str, url: str, method: str, data: bytes, content_type: str) -> tuple[int, bytes]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": BROWSER_USER_AGENT,
        "x-ms-client-version": AMS_CLIENT_VERSION,
        "Content-Type": content_type,
    }
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    return urlopen_with_retry(req, timeout=120)


def spo_raw_request(
    url: str,
    cookie_hdr: str = "",
    method: str = "GET",
    data: bytes | None = None,
    headers: dict | None = None,
    timeout: float = 120,
) -> tuple[int, bytes]:
    req_headers = {
        "Accept": "application/json",
        "User-Agent": BROWSER_USER_AGENT,
    }
    if cookie_hdr:
        req_headers["Cookie"] = cookie_hdr
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    return urlopen_with_retry(
        req,
        timeout=timeout,
        timeout_msg="SharePoint request timed out. Check the connection and retry.",
    )


def spo_session_request(spo: dict, url: str, *, what: str, method: str = "GET", data=None,
                        headers=None, timeout: float = 25, include_cookie: bool = True) -> tuple[int, bytes]:
    """Replay only the explicitly rejected operation, never the whole upload."""
    headers = dict(headers or {})
    for attempt in range(2):
        if "X-RequestDigest" in headers:
            headers["X-RequestDigest"] = spo["digest"]
        status, raw = spo_raw_request(url, cookie_hdr=spo["cookie"] if include_cookie else "",
                                      method=method, data=data, headers=headers, timeout=timeout)
        if status not in (401, 403):
            return status, raw
        renew = spo.get("renew")
        if attempt or not include_cookie or not renew or not renew():
            raise CliError({
                "error": "onedrive_forbidden" if status == 403 else "onedrive_auth",
                "what": what, "status": status,
                "message": "OneDrive denied access. Check permissions." if status == 403 else
                           "OneDrive rejected the session. Run 'ms-teams refresh --method browser'.",
            })


def spo_json(
    spo: dict,
    rel_or_url: str,
    method: str = "GET",
    payload=None,
    data: bytes | None = None,
    extra_headers: dict | None = None,
    include_cookie: bool = True,
    what: str = "onedrive",
    timeout: float = 120,
):
    url = rel_or_url if rel_or_url.startswith("https://") else f"{spo['site_url']}{rel_or_url}"
    headers = dict(extra_headers or {})
    body = data
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    status, raw = spo_session_request(spo, url, what=what, method=method, data=body, headers=headers,
                                      timeout=timeout, include_cookie=include_cookie)
    if status < 200 or status >= 300:
        snippet = redact(raw[:180].decode("utf-8", "replace"))
        raise CliError({"error": "upload", "what": what, "status": status, "message": snippet})
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CliError({"error": "upload", "what": what, "status": status, "message": "Invalid JSON from OneDrive."}) from exc


def download_bytes_request(url: str, headers: dict, timeout: float = 120) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    return urlopen_with_retry(
        req,
        timeout=timeout,
        timeout_msg="Attachment download timed out. Check the connection and retry.",
    )
