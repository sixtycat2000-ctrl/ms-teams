"""Cookie store auto-discovery, macOS Keychain decryption, AES-GCM cache, and silent token refresh."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import sqlite3
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.padding import PKCS7

from .config import (
    COOKIE_SOURCES,
    DEFAULT_KEYCHAIN_SERVICE,
    JWT_RE,
    OID_RE,
    PREFERRED_UPN,
    STATE,
    TEAMS_WEB_CLIENT_ID,
    TEAMS_WEB_URL,
    TOKEN_CACHE_PATH,
    CliError,
    is_preferred_upn,
    minutes_left,
    redact,
)
from .http import urlopen_with_retry
from .timefmt import local_iso

# Conditional-access sign-in frequency: this many days after an interactive sign-in, Entra ID stops
# issuing tokens for the session (AADSTS70044) until the user signs in again. Entra states the length
# nowhere in what the CLI receives, so this is the tenant's policy as observed; a refused refresh is
# the authority whenever it disagrees with the countdown.
# Chromium prefixes domain cookies with a dot and leaves host-only cookies unprefixed.
SSO_HOST_FILTER = "host_key in ('login.microsoftonline.com', '.login.microsoftonline.com')"
SIGN_IN_WINDOW_DAYS = 7
SIGN_IN_FREQUENCY_AADSTS = "AADSTS70044"
TEAMS_SCOPES = "https://ic3.teams.office.com/.default offline_access openid profile"
# Errors that can clear while the user is still completing the sign-in page, so the wait keeps polling through them.
SIGN_IN_WAIT_ERRORS = frozenset({"interactive_login_required", "no_teams", "network", "refresh_failed"})
# Browser app named by 'login --app' -> the cookie store its sign-in page writes to.
LOGIN_APP_SOURCE = {
    "ego lite": "ego-lite",
    "microsoft teams": "teams-desktop",
    "teams": "teams-desktop",
    "google chrome": "chrome",
    "chrome": "chrome",
    "microsoft edge": "edge",
    "edge": "edge",
}


def jwt_claims(token: str) -> dict:
    part = token.split(".")[1]
    part += "=" * ((4 - len(part) % 4) % 4)
    return json.loads(base64.urlsafe_b64decode(part))


def _copy_sqlite_db(src_path: str, tmp_dir: str) -> str:
    dst_path = os.path.join(tmp_dir, "Cookies")
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = src_path + suffix
        if os.path.exists(candidate):
            try:
                shutil.copy2(candidate, dst_path + suffix)
            except OSError:
                if suffix == "":
                    raise
    return dst_path


def _count_sign_in_cookies(db_path: str) -> tuple[int, int] | None:
    """(Teams app cookies, Entra ID SSO cookies) in this store; None when it cannot be copied or opened.

    Only names and hosts are counted, so a probe never needs the Keychain; values are decrypted for the chosen store only.
    """
    if not os.path.isfile(db_path):
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="teams-probe-") as tmp_dir:
            copied = _copy_sqlite_db(db_path, tmp_dir)
            con = sqlite3.connect(f"file:{copied}?mode=ro", uri=True)
            try:
                teams_row = con.execute(
                    "select count(*) from cookies where name in ('authtoken_asm', 'authtoken')"
                ).fetchone()
                sso_row = con.execute(
                    f"select count(*) from cookies where {SSO_HOST_FILTER} "
                    "and name in ('ESTSAUTHPERSISTENT', 'ESTSAUTH')"
                ).fetchone()
                return (teams_row[0] if teams_row else 0, sso_row[0] if sso_row else 0)
            finally:
                con.close()
    except (OSError, sqlite3.Error):
        return None


def _candidate_cookie_sources() -> list[tuple[str, str, str]]:
    custom_db = os.environ.get("TEAMS_COOKIE_DB", "").strip()
    custom_svc = os.environ.get("TEAMS_KEYCHAIN_SERVICE", "").strip()
    if custom_db:
        return [("custom", os.path.expanduser(custom_db), custom_svc or DEFAULT_KEYCHAIN_SERVICE)]
    mode = (STATE.cookie_source_mode or "auto").strip().lower()
    if mode == "auto":
        return list(COOKIE_SOURCES)
    matched = [item for item in COOKIE_SOURCES if item[0] == mode]
    if not matched:
        valid = ", ".join(["auto"] + [item[0] for item in COOKIE_SOURCES])
        raise CliError({
            "error": "source",
            "message": f"Unknown cookie source '{mode}'. Choose one of: {valid}.",
        })
    return matched


def resolve_cookie_source(force_rescan: bool = False) -> tuple[str, str, str]:
    if STATE.active_source is not None and not force_rescan:
        return STATE.active_source
    candidates = _candidate_cookie_sources()
    existing = []
    sso_stores = []
    for name, db_path, service in candidates:
        if not os.path.isfile(db_path):
            continue
        existing.append((name, db_path, service))
        counts = _count_sign_in_cookies(db_path)
        if counts is None:
            continue
        teams_cookies, sso_cookies = counts
        if teams_cookies > 0:
            STATE.active_source = (name, db_path, service)
            return STATE.active_source
        if sso_cookies > 0:
            sso_stores.append((name, db_path, service))
    if len(candidates) == 1 and existing:
        STATE.active_source = existing[0]
        return STATE.active_source
    # Silent refresh can use SSO alone. Ask the caller to disambiguate multiple candidates.
    if len(sso_stores) == 1:
        STATE.active_source = sso_stores[0]
        return STATE.active_source
    checked = [name for name, _, _ in candidates]
    payload = {
        "error": "no_teams",
        "sources_checked": checked,
        "message": (
            f"No signed-in Teams cookie store was found (checked: {', '.join(checked)}). "
            "Sign in via Teams Desktop or ego lite/Chrome/Edge, or pass --source / TEAMS_COOKIE_DB."
        ),
    }
    if len(sso_stores) > 1:
        payload["sso_cookie_stores"] = [name for name, _, _ in sso_stores]
        payload["message"] = (
            "Several browser cookie stores hold a Microsoft sign-in but none the Teams sign-in cookies "
            f"({', '.join(payload['sso_cookie_stores'])}); choose one with --source."
        )
    raise CliError(payload)


def keychain_secret(service: str | None = None) -> bytes:
    svc = service or resolve_cookie_source()[2]
    if svc in STATE.keychain_cache:
        return STATE.keychain_cache[svc]
    try:
        timeout = float(os.environ.get("TEAMS_KEYCHAIN_TIMEOUT", "30") or "30")
    except ValueError:
        timeout = 30.0
    try:
        out = subprocess.check_output(
            ["security", "find-generic-password", "-s", svc, "-w"],
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise CliError({
            "error": "keychain_timeout",
            "service": svc,
            "message": (
                f"Timed out after {int(timeout)}s waiting for macOS Keychain authorization for '{svc}'. "
                "Click 'Always Allow' on the macOS desktop Keychain prompt and retry."
            ),
        }) from exc
    except subprocess.CalledProcessError as exc:
        raise CliError({
            "error": "keychain",
            "service": svc,
            "message": (
                f"Could not read Keychain item '{svc}'. Unlock the login keychain, "
                "click 'Always Allow' when prompted, and keep Teams signed in."
            ),
        }) from exc
    secret = out.strip()
    if not secret:
        raise CliError({"error": "keychain", "service": svc, "message": f"Keychain item '{svc}' is empty."})
    STATE.keychain_cache[svc] = secret
    return secret


def derive_cookie_key(secret: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha1", secret, b"saltysalt", 1003, dklen=16)


def decrypt_cookie_raw(
    blob,
    secret: bytes,
    host_key: str = "",
    db_version: int = 24,
    derived_key: bytes | None = None,
) -> str:
    if not blob:
        return ""
    if isinstance(blob, memoryview):
        blob = blob.tobytes()
    if len(blob) < 4 or blob[:3] not in (b"v10", b"v11"):
        return ""
    key = derived_key if derived_key is not None else derive_cookie_key(secret)
    cipher = Cipher(algorithms.AES(key), modes.CBC(b" " * 16))
    decryptor = cipher.decryptor()
    plain = decryptor.update(blob[3:]) + decryptor.finalize()
    try:
        unpadder = PKCS7(128).unpadder()
        plain = unpadder.update(plain) + unpadder.finalize()
    except ValueError:
        pass
    if db_version >= 24 and len(plain) >= 32:
        if host_key:
            expected_hash = hashlib.sha256(host_key.encode("utf-8")).digest()
            if plain[:32] == expected_hash:
                plain = plain[32:]
            elif len(plain) > 32:
                plain = plain[32:]
        elif len(plain) > 32:
            plain = plain[32:]
    return plain.decode("utf-8", "replace").strip()


def decrypt_cookie(
    blob,
    secret: bytes,
    host_key: str = "",
    db_version: int = 24,
    derived_key: bytes | None = None,
) -> str:
    raw = decrypt_cookie_raw(blob, secret, host_key=host_key, db_version=db_version, derived_key=derived_key)
    if not raw:
        return ""
    match = JWT_RE.search(urllib.parse.unquote(raw))
    return match.group(0) if match else ""


def read_cookie_rows(query: str, params=()) -> list[tuple[tuple, str]]:
    _src_name, db_path, service = resolve_cookie_source()
    if not os.path.isfile(db_path):
        raise CliError({"error": "no_teams", "message": f"Teams cookie store was not found: {db_path}"})
    with tempfile.TemporaryDirectory(prefix="teams-cookies-") as tmp_dir:
        try:
            copied = _copy_sqlite_db(db_path, tmp_dir)
        except OSError as exc:
            # macOS refuses other apps' browser profiles without Full Disk Access; say so instead of a traceback.
            raise CliError({
                "error": "cookie_store_unreadable",
                "source": _src_name,
                "message": (
                    f"Cannot read the '{_src_name}' cookie store ({exc.strerror or exc}). Grant Full Disk Access to the "
                    "app that runs this CLI, or read another store with --source."
                ),
            }) from exc
        db = sqlite3.connect(f"file:{copied}?mode=ro", uri=True)
        try:
            db_version = 24
            try:
                ver_row = db.execute("select value from meta where key='version'").fetchone()
                if ver_row and str(ver_row[0]).isdigit():
                    db_version = int(ver_row[0])
            except sqlite3.Error:
                db_version = 24
            rows = list(db.execute(query, params))
        finally:
            db.close()
    if not rows:
        return []
    secret = keychain_secret(service)
    derived_key = derive_cookie_key(secret)
    results = []
    for row in rows:
        host_key = row[0] if row and isinstance(row[0], str) else ""
        results.append(
            (row, decrypt_cookie_raw(row[-1], secret, host_key=host_key, db_version=db_version, derived_key=derived_key))
        )
    return results


# --- Encrypted short-lived headless token cache (AES-256-GCM, 0600) ---

def _cache_aead_key(service: str) -> bytes:
    secret = keychain_secret(service)
    # The v1 on-disk salt is immutable across product renames.
    return hashlib.pbkdf2_hmac("sha256", secret, b"mo365-teams-token-cache-v1", 100_000, dklen=32)


def clear_token_cache() -> None:
    try:
        os.remove(TOKEN_CACHE_PATH)
    except OSError:
        pass


def load_token_cache() -> dict:
    if not os.path.isfile(TOKEN_CACHE_PATH):
        return {}
    try:
        src_name, _db_path, service = resolve_cookie_source()
        with open(TOKEN_CACHE_PATH, "rb") as handle:
            raw = handle.read()
        if len(raw) < 20 or raw[:4] != b"GCM1":
            return {}
        nonce, ct = raw[4:16], raw[16:]
        plain = AESGCM(_cache_aead_key(service)).decrypt(nonce, ct, src_name.encode("utf-8"))
        data = json.loads(plain.decode("utf-8"))
        if not isinstance(data, dict) or data.get("source") != src_name:
            return {}
        return data.get("accounts") if isinstance(data.get("accounts"), dict) else {}
    except Exception:
        return {}


def save_token_cache(accounts_map: dict) -> None:
    src_name, _db_path, service = resolve_cookie_source()
    os.makedirs(os.path.dirname(TOKEN_CACHE_PATH), mode=0o700, exist_ok=True)
    payload = json.dumps({"source": src_name, "updated_at": int(time.time()), "accounts": accounts_map}).encode("utf-8")
    nonce = secrets.token_bytes(12)
    ct = AESGCM(_cache_aead_key(service)).encrypt(nonce, payload, src_name.encode("utf-8"))
    tmp_path = f"{TOKEN_CACHE_PATH}.{os.getpid()}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(b"GCM1" + nonce + ct)
        os.replace(tmp_path, TOKEN_CACHE_PATH)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def store_cached_account(key: str, entry: dict) -> None:
    """Put one account into the token cache without dropping what another process stored meanwhile."""
    os.makedirs(os.path.dirname(TOKEN_CACHE_PATH), mode=0o700, exist_ok=True)
    with open(f"{TOKEN_CACHE_PATH}.lock", "a", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        cached = load_token_cache()
        cached[key] = entry
        save_token_cache(cached)


# --- Headless OAuth2 PKCE & ego-browser silent refresh ---

def find_ego_browser() -> str:
    found = shutil.which("ego-browser")
    if found:
        return found
    fallback = os.path.expanduser("~/.local/bin/ego-browser")
    return fallback if os.path.isfile(fallback) and os.access(fallback, os.X_OK) else ""


ONEDRIVE_LAUNCH_URL = "https://www.office.com/launch/onedrive?auth=2"


def refresh_via_ego_browser(url: str | None = None, timeout_sec: int = 35, dry_run: bool = False) -> dict:
    target_url = (url or TEAMS_WEB_URL).strip()
    drive = target_url == ONEDRIVE_LAUNCH_URL or (urllib.parse.urlsplit(target_url).hostname or "").endswith("-my.sharepoint.com")
    ego_bin = find_ego_browser()
    plan = {
        "ok": True,
        "dry_run": bool(dry_run),
        "method": "ego-browser",
        "binary": ego_bin or "ego-browser",
        "url": target_url,
        "timeout_sec": timeout_sec,
    }
    if dry_run:
        return plan
    if not ego_bin:
        raise CliError({
            "error": "no_ego_browser",
            "message": "ego-browser was not found on PATH or ~/.local/bin/ego-browser. Cannot run browser refresh.",
        })
    wait_ms = max(int(timeout_sec * 1000), 5000)
    script = f"""
const targetUrl = {json.dumps(target_url)};
const maxWaitMs = {wait_ms};
const drive = {json.dumps(drive)};
const task = await taskSpace(drive ? "teams-cli-drive" : "teams-cli-refresh");
let outcome = {{ status: "timeout", url: "" }};
try {{
  const page = task.page("p1");
  await page.goto(targetUrl, {{ timeout: maxWaitMs }});
  const deadline = Date.now() + maxWaitMs;
  while (Date.now() < deadline) {{
    const curUrl = await page.url();
    const host = new URL(curUrl).hostname;
    if (host === "login.microsoftonline.com" || host === "login.live.com") {{
      const needsInput = await page.evaluate(() => {{
        const pw = document.querySelector('input[type="password"], input[name="otc"], input[name="loginfmt"]');
        return Boolean(pw && pw.offsetParent !== null);
      }}).catch(() => false);
      if (needsInput) {{
        outcome = {{ status: "interactive_login_required", url: curUrl }};
        break;
      }}
    }} else if (drive ? host.endsWith("-my.sharepoint.com") : ["teams.cloud.microsoft", "teams.microsoft.com"].includes(host)) {{
      const ready = await page.evaluate(() => document.readyState === "complete").catch(() => false);
      if (ready) {{
        await page.waitForTimeout(4000);
        outcome = {{ status: drive ? "opened" : "refreshed", url: new URL(curUrl).origin }};
        break;
      }}
    }}
    await page.waitForTimeout(1000);
  }}
}} finally {{
  await task.finish({{ keep: [] }}).catch(() => {{}});
}}
console.log(JSON.stringify(outcome));
"""
    try:
        proc = subprocess.run([ego_bin, "nodejs"], input=script, text=True, capture_output=True, timeout=timeout_sec + 25)
    except subprocess.TimeoutExpired as exc:
        raise CliError({"error": "refresh_timeout", "message": f"Timed out refreshing Teams via ego-browser after {timeout_sec}s."}) from exc
    except OSError as exc:
        raise CliError({"error": "refresh_failed", "message": redact(str(exc))}) from exc
    if proc.returncode != 0:
        detail = redact((proc.stderr or proc.stdout or "").strip()[-240:])
        raise CliError({"error": "refresh_failed", "message": detail or "ego-browser refresh failed."})
    outcome = {}
    # ego-browser 2.3.1 sends console.log to stderr. Prefer stdout on older versions.
    for line in reversed(((proc.stderr or "") + "\n" + (proc.stdout or "")).splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                outcome = json.loads(line)
                break
            except json.JSONDecodeError:
                pass
    status = outcome.get("status") or "unknown"
    if status == "interactive_login_required":
        raise CliError({
            "error": "interactive_login_required",
            "reason": "browser_prompt",
            "url": outcome.get("url") or "",
            "message": "Entra ID is asking for credentials. Run 'ms-teams login' and complete the sign-in.",
        })
    if status != ("opened" if drive else "refreshed"):
        raise CliError({
            "error": "refresh_timeout",
            "status": status,
            "url": outcome.get("url") or "",
            "message": "OneDrive did not finish loading within timeout." if drive else "Teams Web did not finish loading within timeout.",
        })
    return {**plan, "status": status, "final_url": outcome.get("url") or target_url}


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _aad_reason(description: str) -> tuple[str, str]:
    """(AADSTS code, first sentence) of an Entra ID error_description, wherever the code sits in the text."""
    flat = re.sub(r"\s+", " ", description or "").strip()
    code = re.search(r"AADSTS\d+", flat)
    if not code:
        return "", ""
    body = flat[code.end():].lstrip(" :") if code.start() == 0 else flat
    sentence = re.split(r"\.\s+(?=[A-Z0-9(\"'])", body, maxsplit=1)[0].strip()
    return code.group(0), sentence.rstrip(".").strip()[:300]


def interactive_login_payload(aad_error: str, description: str = "", **extra) -> dict:
    """A refused silent refresh, with the Entra ID reason kept intact."""
    aadsts, sentence = _aad_reason(description)
    payload = {
        "error": "interactive_login_required",
        "aad_error": aad_error,
        "message": "Entra ID requires an interactive sign-in. Run 'ms-teams login' and complete it in ego lite.",
        **extra,
    }
    if aadsts:
        payload["aadsts"] = aadsts
        payload["error_description"] = sentence
    if aadsts == SIGN_IN_FREQUENCY_AADSTS:
        payload["reason"] = "sign_in_frequency"
        payload["message"] = (
            f"Sign-in frequency window expired. Conditional access stops issuing tokens {SIGN_IN_WINDOW_DAYS} days "
            "after the last interactive sign-in, even while Teams Web still looks signed in. "
            "Run 'ms-teams login' and complete the sign-in in ego lite."
        )
    return payload


def authorize_url(tid: str, client_id: str, redirect_uri: str, *, prompt: str, upn: str = "", challenge: str = "") -> str:
    """Entra ID authorize endpoint for the Teams Web client."""
    params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "fragment",
        "scope": TEAMS_SCOPES,
        "prompt": prompt,
    }
    if upn:
        params["login_hint"] = upn
    if challenge:
        params["code_challenge"] = challenge
        params["code_challenge_method"] = "S256"
    return f"https://login.microsoftonline.com/{tid}/oauth2/v2.0/authorize?{urllib.parse.urlencode(params)}"


def _pkce_pair() -> tuple[str, str]:
    """(verifier, challenge) for one authorization-code request."""
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    return verifier, challenge


def headless_oauth_exchange(
    sso_cookie_hdr: str,
    tid: str,
    client_id: str,
    upn: str = "",
    timeout_sec: int = 20,
) -> tuple[str, str]:
    opener = urllib.request.build_opener(_NoRedirectHandler)
    redirect_candidates = ("https://teams.cloud.microsoft/", "https://teams.microsoft.com/v2")
    ua = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    last_err = None
    for redir in redirect_candidates:
        verifier, challenge = _pkce_pair()
        auth_url = authorize_url(tid, client_id, redir, prompt="none", upn=upn, challenge=challenge)
        req = urllib.request.Request(auth_url, headers={"Cookie": sso_cookie_hdr, "User-Agent": ua})
        code = ""
        try:
            with opener.open(req, timeout=timeout_sec) as resp:
                html = resp.read().decode("utf-8", "replace")
                aad = re.findall(r"AADSTS\d+", html)
                last_err = ("unexpected_200", aad[0] if aad else "no_redirect")
                continue
        except urllib.error.HTTPError as exc:
            loc = exc.headers.get("Location", "") if exc.headers else ""
            parsed = urllib.parse.urlsplit(loc)
            frag = urllib.parse.parse_qs(parsed.fragment)
            qs = urllib.parse.parse_qs(parsed.query)
            err = (frag.get("error") or qs.get("error") or [""])[0]
            err_desc = (frag.get("error_description") or qs.get("error_description") or [""])[0]
            if err:
                if err in ("interaction_required", "login_required", "consent_required"):
                    raise CliError(interactive_login_payload(err, err_desc))
                last_err = (err, err_desc[:140])
                continue
            code = (frag.get("code") or qs.get("code") or [""])[0]
        except (urllib.error.URLError, http.client.HTTPException, ssl.SSLError, TimeoutError, OSError) as exc:
            raise CliError({"error": "network", "message": redact(str(getattr(exc, "reason", None) or exc))}) from exc

        if not code:
            continue

        origin = f"{urllib.parse.urlsplit(redir).scheme}://{urllib.parse.urlsplit(redir).netloc}"
        token_url = f"https://login.microsoftonline.com/{tid}/oauth2/v2.0/token"
        treq = urllib.request.Request(
            token_url,
            data=urllib.parse.urlencode({
                "client_id": client_id,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redir,
                "code_verifier": verifier,
                "scope": "https://ic3.teams.office.com/.default offline_access",
            }).encode("ascii"),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": origin, "User-Agent": ua},
            method="POST",
        )
        status, raw = urlopen_with_retry(treq, timeout=timeout_sec, retryable=False)
        if status != 200:
            last_err = (f"token_http_{status}", redact(raw[:160].decode("utf-8", "replace")))
            continue
        body = json.loads(raw.decode("utf-8"))
        ic3_tok = body.get("access_token") or ""
        rt = body.get("refresh_token") or ""
        mt_tok = ""
        csa_tok = ""
        if rt:
            try:
                for scope, target_key in (
                    ("https://api.spaces.skype.com/.default offline_access", "mt"),
                    ("https://chatsvcagg.teams.microsoft.com/.default offline_access", "csa"),
                ):
                    mreq = urllib.request.Request(
                        token_url,
                        data=urllib.parse.urlencode({
                            "client_id": client_id,
                            "grant_type": "refresh_token",
                            "refresh_token": rt,
                            "scope": scope,
                        }).encode("ascii"),
                        headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": origin, "User-Agent": ua},
                        method="POST",
                    )
                    mstatus, mraw = urlopen_with_retry(mreq, timeout=timeout_sec, retryable=False)
                    if mstatus == 200:
                        tok_val = json.loads(mraw.decode("utf-8")).get("access_token") or ""
                        if target_key == "mt":
                            mt_tok = tok_val
                        else:
                            csa_tok = tok_val
            finally:
                rt = ""
        if ic3_tok:
            return ic3_tok, mt_tok, csa_tok

    raise CliError({
        "error": "refresh_failed",
        "detail": str(last_err or "no_code"),
        "message": "Headless silent refresh could not obtain a fresh token. Try 'ms-teams refresh --method browser' or 'ms-teams login'.",
    })


def refresh_headless(account_hint: str = "", timeout_sec: int = 20, dry_run: bool = False) -> dict:
    src_name, _db_path, _service = resolve_cookie_source()
    plan = {
        "ok": True,
        "dry_run": bool(dry_run),
        "method": "headless",
        "source": src_name,
        "cache_path": TOKEN_CACHE_PATH,
        "timeout_sec": timeout_sec,
    }
    if dry_run:
        return plan
    sso_jar = {}
    for (_host, name, _blob), val in read_cookie_rows(
        "select host_key, name, encrypted_value from cookies "
        f"where {SSO_HOST_FILTER}"
    ):
        if val:
            sso_jar[name] = val
    if "ESTSAUTHPERSISTENT" not in sso_jar and "ESTSAUTH" not in sso_jar:
        raise CliError({
            "error": "interactive_login_required",
            "reason": "no_session",
            "message": "No Entra ID SSO cookie (ESTSAUTHPERSISTENT) found. Run 'ms-teams login' to sign in once.",
        })
    sso_cookie_hdr = "; ".join(f"{k}={v}" for k, v in sso_jar.items())
    tid, client_id, upn_hint, region, known_me = oauth_target(account_hint)

    ic3_tok, mt_tok, csa_tok = headless_oauth_exchange(sso_cookie_hdr, tid, client_id, upn=upn_hint, timeout_sec=timeout_sec)
    ic3_claims = jwt_claims(ic3_tok)
    mt_claims = jwt_claims(mt_tok) if mt_tok else {}
    upn = ic3_claims.get("upn") or ic3_claims.get("preferred_username") or ic3_claims.get("unique_name") or upn_hint
    me = str(ic3_claims.get("oid") or known_me or "").lower()
    store_cached_account(upn.casefold(), {
        "upn": upn,
        "me": me,
        "region": region,
        "ic3": ic3_tok,
        "mt": mt_tok,
        "csa": csa_tok,
        "cached_at": int(time.time()),
    })
    return {
        **plan,
        "status": "refreshed",
        "account": upn,
        "chat_expires_in_min": minutes_left(ic3_claims),
        "profile_expires_in_min": minutes_left(mt_claims) if mt_tok else None,
        "csa_expires_in_min": minutes_left(jwt_claims(csa_tok)) if csa_tok else None,
        **sign_in_window({"auth_time": _auth_time({"claims": ic3_claims}, {"claims": mt_claims})}),
    }


def _known_accounts() -> list[dict]:
    """Accounts held in the cookie store; empty when none can be read yet, since a first sign-in needs no hints."""
    try:
        return load_accounts_once(include_cache=False)
    except (CliError, OSError):
        return []


def oauth_target(account_hint: str = "") -> tuple[str, str, str, str, str]:
    """(tenant, client id, upn hint, region, oid) for a token request, from a known account or the Teams Web defaults."""
    existing = _known_accounts()
    target = None
    if existing:
        if account_hint:
            query = account_hint.strip().casefold()
            target = next((a for a in existing if query in a["upn"].casefold()), existing[0])
        else:
            target = existing[0]
    claims = target["ic3"]["claims"] if target else {}
    return (
        claims.get("tid") or "organizations",
        claims.get("appid") or TEAMS_WEB_CLIENT_ID,
        (target["upn"] if target else "") or PREFERRED_UPN,
        (target["region"] if target else "") or "apac-02",
        (target["me"] if target else "") or "",
    )


def login_cookie_source(app: str) -> str:
    """Cookie store the sign-in page of this browser app writes to; "auto" for an app that is not a known store."""
    return LOGIN_APP_SOURCE.get((app or "").strip().casefold(), "auto")


def forced_sign_in_url() -> str:
    """Sign-in page that asks for credentials even while Teams Web still holds a valid token."""
    tid, client_id, upn, _region, _me = oauth_target()
    return authorize_url(tid, client_id, "https://teams.cloud.microsoft/", prompt="login", upn=upn, challenge=_pkce_pair()[1])


def wait_for_sign_in(timeout_sec: int = 180, interval_sec: int = 10, app: str = "ego lite") -> dict:
    """Poll the silent refresh until it accepts the sign-in just completed in the browser."""
    deadline = time.monotonic() + timeout_sec
    last: dict = {}
    left = timeout_sec
    while left > 0:
        # Each request gets at most the time still available, so one attempt cannot run far past the deadline.
        try:
            return refresh_headless(timeout_sec=int(max(1, min(20, left))))
        except CliError as exc:
            if exc.payload.get("error") not in SIGN_IN_WAIT_ERRORS:
                raise
            last = {key: exc.payload[key] for key in ("aadsts", "reason", "aad_error", "detail") if key in exc.payload}
            last["last_error"] = exc.payload.get("error")
        left = deadline - time.monotonic()
        if left > 0:
            time.sleep(min(interval_sec, left))
    raise CliError({
        **last,
        "error": "login_timeout",
        "message": f"Sign-in was not completed within {timeout_sec}s. Finish it in {app}, then run 'ms-teams refresh'.",
    })


def ensure_csa_token(account: dict) -> str:
    """Return a live chatsvcagg (CSA) bearer token from cache or headless PKCE."""
    upn_key = (account.get("upn") or "").casefold()
    cached = load_token_cache().get(upn_key) or {}
    csa_tok = cached.get("csa") or ""
    if csa_tok:
        try:
            if minutes_left(jwt_claims(csa_tok)) > 2:
                return csa_tok
        except (ValueError, json.JSONDecodeError, IndexError):
            pass
    refresh_headless(account_hint=account.get("upn") or "")
    refreshed = load_token_cache().get(upn_key) or {}
    return refreshed.get("csa") or ""


# --- Account assembly, selection & health ---

def load_cookie_rows() -> list[dict]:
    found = []
    for (host, name, path, _blob), raw in read_cookie_rows(
        "select host_key, name, path, encrypted_value from cookies "
        "where name in ('authtoken_asm', 'authtoken')"
    ):
        match = JWT_RE.search(urllib.parse.unquote(raw)) if raw else None
        token = match.group(0) if match else ""
        if not token:
            continue
        try:
            claims = jwt_claims(token)
        except (ValueError, json.JSONDecodeError, IndexError):
            continue
        found.append({"name": name, "host": host or "", "path": path or "", "token": token, "claims": claims})
    return found


def account_oid(row: dict) -> str:
    claims = row["claims"]
    for key in ("oid", "objectId"):
        value = str(claims.get(key) or "")
        if OID_RE.fullmatch(value):
            return value.lower()
    found = OID_RE.findall(row["path"])
    return found[-1].lower() if found else ""


def _auth_time(*rows) -> int:
    """Latest interactive sign-in claimed by any of these token rows, in epoch seconds; 0 when none says."""
    latest = 0
    for row in rows:
        value = str((row or {}).get("claims", {}).get("auth_time") or "").strip()
        if not value.isdigit():
            continue
        seconds = int(value)
        if seconds >= 10**12:  # a NumericDate written in milliseconds
            seconds //= 1000
        if 10**8 < seconds < 10**11:  # 1973..5138; anything else cannot be turned into a date
            latest = max(latest, seconds)
    return latest


def assemble_account(upn: str, chosen: list[dict]) -> dict | None:
    ic3 = max(
        (row for row in chosen if row["name"] == "authtoken_asm"),
        key=lambda row: int(row["claims"].get("exp") or 0),
        default=None,
    )
    mt_rows = [row for row in chosen if row["name"] == "authtoken"]
    me = account_oid(ic3) if ic3 else (account_oid(mt_rows[0]) if mt_rows else "")
    mt = max(
        (row for row in mt_rows if not me or me in row["path"].lower()),
        key=lambda row: int(row["claims"].get("exp") or 0),
        default=None,
    )
    if ic3 is None:
        return None
    region = "apac-02"
    if mt:
        match = re.search(r"/part/([^/]+)/", mt["path"])
        if match:
            region = match.group(1)
    return {"upn": upn, "ic3": ic3, "mt": mt, "region": region, "me": me, "auth_time": _auth_time(*chosen)}


def sign_in_window(account: dict, now: float | None = None) -> dict:
    """When conditional access will next demand an interactive sign-in. days_left is negative once it has."""
    auth_time = int(account.get("auth_time") or 0)
    if not auth_time:
        return {"auth_time_utc": None, "sign_in_window_days_left": None, "sign_in_window_expires_at": None}
    expires = auth_time + SIGN_IN_WINDOW_DAYS * 86400
    moment = time.time() if now is None else now
    return {
        "auth_time_utc": datetime.fromtimestamp(auth_time, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sign_in_window_days_left": round((expires - moment) / 86400, 1) + 0.0,  # + 0.0 turns a -0.0 into 0.0
        "sign_in_window_expires_at": local_iso(expires),
    }


def load_accounts_once(include_cache: bool = True) -> list[dict]:
    grouped: dict[str, list[dict]] = {}
    for row in load_cookie_rows():
        claims = row["claims"]
        upn = claims.get("upn") or claims.get("preferred_username") or claims.get("unique_name") or ""
        if upn:
            grouped.setdefault(upn, []).append(row)
    accounts: list[dict] = []
    by_upn: dict[str, dict] = {}
    for upn, chosen in grouped.items():
        account = assemble_account(upn, chosen)
        if account:
            account["token_origin"] = "cookie"
            accounts.append(account)
            by_upn[upn.casefold()] = account

    if include_cache:
        for key, item in load_token_cache().items():
            ic3_tok = item.get("ic3") or ""
            mt_tok = item.get("mt") or ""
            if not ic3_tok:
                continue
            try:
                ic3_claims = jwt_claims(ic3_tok)
            except (ValueError, json.JSONDecodeError, IndexError):
                continue
            if minutes_left(ic3_claims) <= 0:
                continue
            ic3_row = {"name": "authtoken_asm", "host": "headless-cache", "path": "", "token": ic3_tok, "claims": ic3_claims}
            mt_row = None
            if mt_tok:
                try:
                    mt_claims = jwt_claims(mt_tok)
                    if minutes_left(mt_claims) > 0:
                        mt_row = {"name": "authtoken", "host": "headless-cache", "path": "", "token": mt_tok, "claims": mt_claims}
                except (ValueError, json.JSONDecodeError, IndexError):
                    mt_row = None
            existing = by_upn.get(key)
            if existing:
                # auth_time describes the session, so the newest claim wins whatever token is in use.
                existing["auth_time"] = max(existing.get("auth_time") or 0, _auth_time(ic3_row, mt_row))
                if int(ic3_claims.get("exp") or 0) > int(existing["ic3"]["claims"].get("exp") or 0):
                    existing["ic3"] = ic3_row
                    existing["token_origin"] = "headless-cache"
                if mt_row and (existing["mt"] is None or int(mt_row["claims"].get("exp") or 0) > int(existing["mt"]["claims"].get("exp") or 0)):
                    existing["mt"] = mt_row
                    existing["token_origin"] = "headless-cache"
            else:
                upn = item.get("upn") or ic3_claims.get("upn") or ic3_claims.get("preferred_username") or key
                me = (item.get("me") or str(ic3_claims.get("oid") or "")).lower()
                region = item.get("region") or "apac-02"
                acc = {
                    "upn": upn, "ic3": ic3_row, "mt": mt_row, "region": region, "me": me,
                    "auth_time": _auth_time(ic3_row, mt_row), "token_origin": "headless-cache",
                }
                accounts.append(acc)
                by_upn[key] = acc

    accounts.sort(
        key=lambda account: (
            not is_preferred_upn(account["upn"]),
            minutes_left(account["ic3"]["claims"]) <= 0,
            -minutes_left(account["ic3"]["claims"]),
            account["upn"].casefold(),
        )
    )
    return accounts


def cookie_health_summary() -> dict:
    _src_name, db_path, _service = resolve_cookie_source()
    summary: dict = {
        "sso_expires_in_days": None,
        "sso_age_days": None,
        "sso_last_login_utc": None,
        "sharepoint_sessions": [],
    }
    if not os.path.isfile(db_path):
        return summary
    try:
        with tempfile.TemporaryDirectory(prefix="teams-health-") as tmp_dir:
            copied = _copy_sqlite_db(db_path, tmp_dir)
            db = sqlite3.connect(f"file:{copied}?mode=ro", uri=True)
            try:
                rows = db.execute(
                    "select host_key, name, expires_utc, last_update_utc from cookies "
                    "where name in ('ESTSAUTHPERSISTENT', 'SPOIDCRL')"
                ).fetchall()
            finally:
                db.close()
    except (OSError, sqlite3.Error):
        return summary
    now = datetime.now(timezone.utc)
    chrome_epoch = datetime(1601, 1, 1, tzinfo=timezone.utc)
    sp_hosts: dict[str, float] = {}
    for host_key, name, expires_utc, last_update_utc in rows:
        if not expires_utc:
            continue
        try:
            exp_dt = chrome_epoch + timedelta(microseconds=int(expires_utc))
        except (ValueError, OverflowError):
            continue
        delta_sec = (exp_dt - now).total_seconds()
        if name == "ESTSAUTHPERSISTENT":
            days = int(delta_sec // 86400)
            if summary["sso_expires_in_days"] is None or days > summary["sso_expires_in_days"]:
                summary["sso_expires_in_days"] = days
                if last_update_utc:
                    try:
                        upd_dt = chrome_epoch + timedelta(microseconds=int(last_update_utc))
                        summary["sso_last_login_utc"] = upd_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                        summary["sso_age_days"] = round((now - upd_dt).total_seconds() / 86400.0, 1)
                    except (ValueError, OverflowError):
                        pass
        elif name == "SPOIDCRL" and host_key and "sharepoint.com" in host_key:
            host = host_key.lstrip(".")
            hours = round(delta_sec / 3600.0, 1)
            if host not in sp_hosts or hours > sp_hosts[host]:
                sp_hosts[host] = hours
    summary["sharepoint_sessions"] = [
        {"host": host, "expires_in_hours": hours} for host, hours in sorted(sp_hosts.items())
    ]
    return summary


def try_auto_refresh(need_browser: bool = False, *, drive_url: str = "", during_upload: bool = False) -> bool:
    if not STATE.auto_refresh:
        return False
    gate = STATE.drive_refresh if need_browser else STATE.chat_refresh
    if need_browser and during_upload:
        # A long upload can outlive the session obtained before its first request.
        gate = STATE.upload_refresh
    completed_before = gate.completed
    with gate.lock:
        if gate.attempted:
            # A waiting drive caller still needs to verify its own account.
            return (need_browser or not completed_before) and gate.completed
        gate.attempted = True
        if not need_browser:
            try:
                refresh_headless()
                gate.completed = True
                return True
            except CliError as exc:
                if exc.payload.get("error") == "interactive_login_required":
                    raise
        try:
            src_name = resolve_cookie_source()[0]
        except CliError:
            return False
        if src_name == "ego-lite" and find_ego_browser():
            if need_browser:
                refresh_via_ego_browser(url=drive_url or ONEDRIVE_LAUNCH_URL)
            else:
                refresh_via_ego_browser()
                resolve_cookie_source(force_rescan=True)
            gate.completed = True
            return True
        return False


def load_accounts(allow_refresh: bool = True) -> list[dict]:
    accounts = load_accounts_once()
    has_live = any(
        minutes_left(a["ic3"]["claims"]) > 2 and (a["mt"] is None or minutes_left(a["mt"]["claims"]) > 2)
        for a in accounts
    )
    if allow_refresh and not has_live and try_auto_refresh(need_browser=False):
        accounts = load_accounts_once()
    if not accounts:
        raise CliError({
            "error": "expired",
            "message": "Chat ticket (authtoken_asm) is missing. Run 'ms-teams refresh' or 'ms-teams login' and retry.",
        })
    return accounts


def account_name(account: dict) -> str:
    return account["ic3"]["claims"].get("name") or ""


def account_public(account: dict, is_default: bool | None = None) -> dict:
    profile = account["mt"]["claims"] if account["mt"] else None
    return {
        "upn": account["upn"],
        "name": account_name(account),
        "region": account["region"],
        "chat_expires_in_min": minutes_left(account["ic3"]["claims"]),
        "profile_expires_in_min": minutes_left(profile) if profile else None,
        "default": bool(is_default) if is_default is not None else is_preferred_upn(account["upn"]),
        **sign_in_window(account),
    }


def select_accounts(accounts: list[dict], account_query: str) -> list[dict]:
    if not account_query:
        return accounts
    query = account_query.strip().casefold()
    chosen = [
        a for a in accounts
        if query in a["upn"].casefold() or query in account_name(a).casefold()
    ]
    if not chosen:
        raise CliError({
            "error": "account",
            "message": "No signed-in account matches.",
            "signed_in": [a["upn"] for a in accounts],
        })
    if len(chosen) > 1:
        raise CliError({
            "error": "ambiguous",
            "message": "Account query matches more than one signed-in account.",
            "accounts": [a["upn"] for a in chosen],
        }, code=2)
    return chosen


def live_accounts(accounts: list[dict]) -> list[dict]:
    live = [a for a in accounts if minutes_left(a["ic3"]["claims"]) > 0]
    if not live:
        raise CliError({
            "error": "expired",
            "message": "Chat ticket has expired. Run 'ms-teams refresh' or 'ms-teams login' and retry.",
            "signed_in": [a["upn"] for a in accounts],
        })
    return live


def directory_list(accounts: list[dict]) -> list[dict]:
    found = []
    for account in accounts:
        ticket = account["mt"]
        if ticket and minutes_left(ticket["claims"]) > 0:
            found.append({"region": account["region"], "token": ticket["token"], "upn": account["upn"]})
    return found


def identified_account(accounts: list[dict], query: str) -> dict | None:
    text = (query or "").strip().casefold()
    if not text:
        return None
    exact = [a for a in accounts if a["upn"].casefold() == text]
    named = [a for a in accounts if account_name(a).casefold() == text]
    local = [a for a in accounts if a["upn"].split("@", 1)[0].casefold() == text]
    found = exact or named or local
    return found[0] if len(found) == 1 else None
