"""Configuration, runtime state, error types, URL routing, and pure utility helpers."""

from __future__ import annotations

import os
import re
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

from . import __version__

CLI_VERSION = __version__
TEAMS_WEB_CLIENT_ID = "5e3ce6c0-2b1f-4285-8d4b-75ee78787346"
TOKEN_CACHE_PATH = os.path.expanduser(
    os.environ.get("MS_TEAMS_CACHE", "~/.local/state/ms-teams/token-cache.enc")
)
PREFERRED_UPN = os.environ.get("TEAMS_DEFAULT_ACCOUNT", "").strip()
EXPLICIT_CHAT_REGION = os.environ.get("TEAMS_CHAT_REGION", "").strip()
TEAMS_WEB_URL = (
    os.environ.get("TEAMS_WEB_URL", "https://teams.cloud.microsoft").strip()
    or "https://teams.cloud.microsoft"
)

COOKIE_SOURCES = [
    (
        "teams-desktop",
        os.path.expanduser(
            "~/Library/Containers/com.microsoft.teams2/Data/Library/Application Support/"
            "Microsoft/MSTeams/EBWebView/WV2Profile_tfw/Cookies"
        ),
        "Microsoft Teams Safe Storage",
    ),
    (
        "ego-lite",
        os.path.expanduser(
            "~/Library/Application Support/Citro Labs/ego lite/Default/Cookies"
        ),
        "ego safe storage",
    ),
    (
        "chrome",
        os.path.expanduser(
            "~/Library/Application Support/Google/Chrome/Default/Cookies"
        ),
        "Chrome Safe Storage",
    ),
    (
        "edge",
        os.path.expanduser(
            "~/Library/Application Support/Microsoft Edge/Default/Cookies"
        ),
        "Microsoft Edge Safe Storage",
    ),
]
DEFAULT_KEYCHAIN_SERVICE = COOKIE_SOURCES[0][2]

AMS_ROOT = "https://as-api.asm.skype.com/v1/objects"
AMS_CLIENT_VERSION = "1415/1.0.0.2018090100"
IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp", "bmp"}
FEEDS = {
    "mentions": "48:mentions",
    "saved": "48:saved",
    "reactions": "48:annotations",
    "activity": "48:notifications",
    "notes": "48:notes",
    "calls": "48:calllogs",
    "followed": "48:threads",
}
OID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.I,
)
JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


class RefreshGate:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.attempted = False
        self.completed = False


class RuntimeState:
    """Explicit per-invocation runtime state (replaces scattered module globals)."""

    def __init__(self) -> None:
        self.output_mode: str = "json"
        self.cookie_source_mode: str = "auto"
        self.auto_refresh: bool = True
        self.active_source: tuple[str, str, str] | None = None
        self.keychain_cache: dict[str, bytes] = {}
        self.reset_from_env()

    def reset_from_env(self) -> None:
        self.output_mode = "json"
        self.cookie_source_mode = (
            os.environ.get("TEAMS_COOKIE_SOURCE", "auto").strip().lower() or "auto"
        )
        self.auto_refresh = (
            os.environ.get("TEAMS_AUTO_REFRESH", "1").strip().lower()
            not in ("0", "false", "no", "off")
        )
        self.active_source = None
        self.chat_refresh = RefreshGate()
        self.drive_refresh = RefreshGate()
        self.upload_refresh = RefreshGate()

    def clear_secrets(self) -> None:
        self.keychain_cache.clear()


STATE = RuntimeState()


class CliError(Exception):
    """Structured CLI error emitted as JSON or text before exiting."""

    def __init__(self, payload: dict, code: int = 1) -> None:
        super().__init__(payload.get("error") if isinstance(payload, dict) else str(payload))
        self.payload = payload
        self.code = code


def chat_svc(account: dict | None = None) -> str:
    region = EXPLICIT_CHAT_REGION
    if not region and isinstance(account, dict):
        acct_region = (account.get("region") or "").strip()
        if acct_region:
            region = acct_region.split("-", 1)[0]
    region = region or "apac"
    return f"https://teams.microsoft.com/api/chatsvc/{region}/v1"


def conversation_route(chat: str, account: dict | None = None) -> str:
    return f"{chat_svc(account)}/users/ME/conversations/{urllib.parse.quote(chat, safe='')}"


def thread_route(chat: str, account: dict | None = None) -> str:
    return f"{chat_svc(account)}/threads/{urllib.parse.quote(chat, safe='')}"


def message_route(chat: str, message: str, account: dict | None = None) -> str:
    return f"{conversation_route(chat, account=account)}/messages/{urllib.parse.quote(message, safe='')}"


def middle_tier(session) -> str:
    return f"https://teams.microsoft.com/api/mt/part/{session.account['region']}"


def is_preferred_upn(upn: str) -> bool:
    if not PREFERRED_UPN or not upn:
        return False
    q = PREFERRED_UPN.casefold()
    u = upn.casefold()
    return u == q or q in u


def redact(text: str | None) -> str:
    return JWT_RE.sub("<redacted>", text or "")


def norm(text: str | None) -> str:
    return " ".join((text or "").casefold().split())


def read_text_arg(value: str | None) -> str:
    if value == "-":
        return sys.stdin.read()
    return value or ""


def minutes_left(claims: dict) -> int:
    exp = int(claims.get("exp") or 0)
    return int((exp - time.time()) // 60)


def parse_since_cutoff(value: str | None, *, now: datetime | None = None) -> datetime | None:
    raw = (value or "").strip()
    if not raw:
        return None
    m = re.fullmatch(r"(\d+)\s*([mhdw])", raw, re.I)
    if m:
        amount = int(m.group(1))
        unit = m.group(2).lower()
        delta = {
            "m": timedelta(minutes=amount),
            "h": timedelta(hours=amount),
            "d": timedelta(days=amount),
            "w": timedelta(weeks=amount),
        }[unit]
        return (now or datetime.now(timezone.utc)) - delta
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CliError({
            "error": "since",
            "message": "Use relative duration (e.g. 2h, 24h, 7d) or ISO date/time (e.g. 2026-12-14).",
        }) from exc
    if parsed.tzinfo is None:
        local_tz = datetime.now().astimezone().tzinfo or timezone.utc
        parsed = parsed.replace(tzinfo=local_tz)
    return parsed.astimezone(timezone.utc)


def parse_sent_at(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None
