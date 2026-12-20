"""Login: the forced sign-in page, waiting for it, the headless refresh, and the sign-in frequency window."""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from time_standard import LOCAL, pin_tz, violations

from ms_teams import auth, cli, commands, config, formatting

# Guard the import order: time_standard imports ms_teams too, so a wrong sys.path would silently test the installed package.
assert Path(auth.__file__).resolve().parent == Path(__file__).resolve().parents[1] / "src" / "ms_teams", auth.__file__

DAY = 86400
OID = "00000000-0000-0000-0000-000000000001"
ENTRA = "https://login.microsoftonline.com/tid/oauth2/v2.0/authorize?client_id=cid&prompt=login"


def token(**claims) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJIUzI1NiJ9.{payload}.sig"


def row(name: str, exp: int, path: str = "/", **claims) -> dict:
    claims["exp"] = int(exp)
    return {"name": name, "host": "h", "path": path, "token": token(**claims), "claims": claims}


def account(auth_time: int | None = None, exp: int | None = None, **claims) -> dict:
    exp = int(time.time()) + 3600 if exp is None else exp
    rows = [row("authtoken_asm", exp, upn="me@x.com", oid=OID, **claims)]
    if auth_time:
        rows.append(row("authtoken", exp, path=f"/{OID}/", upn="me@x.com", auth_time=auth_time))
    return auth.assemble_account("me@x.com", rows)


def refused(description: str) -> urllib.error.HTTPError:
    query = urllib.parse.urlencode({"error": "interaction_required", "error_description": description})
    return urllib.error.HTTPError(ENTRA, 302, "Found", {"Location": f"https://teams.cloud.microsoft/#{query}"}, io.BytesIO(b""))


def run(func, *args):
    """Call a command handler and return the JSON it emitted."""
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(out), unittest.TestCase().assertRaises(SystemExit):
        func(*args)
    return json.loads(out.getvalue())


class LoginTest(unittest.TestCase):
    def setUp(self):
        pin_tz(self)
        config.STATE.reset_from_env()
        self.addCleanup(config.STATE.reset_from_env)
        # 'login' opens the user's real browser unless the test patches the call; a forgotten patch must fail, not open a tab.
        opener = patch.object(commands.subprocess, "run", side_effect=AssertionError("this test would open a real browser"))
        opener.start()
        self.addCleanup(opener.stop)
        # The cache lock lives next to the cache file, so keep both out of the real state directory.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        cache = patch.object(auth, "TOKEN_CACHE_PATH", os.path.join(temp.name, "token-cache.enc"))
        cache.start()
        self.addCleanup(cache.stop)

    def test_forced_sign_in_url_asks_for_credentials(self):
        with patch.object(auth, "load_accounts_once", return_value=[]):
            self.assertEqual(auth.oauth_target(), ("organizations", config.TEAMS_WEB_CLIENT_ID, config.PREFERRED_UPN, "apac-02", ""))
        with patch.object(auth, "load_accounts_once", return_value=[account(auth_time=1)]):
            url = urllib.parse.urlsplit(auth.forced_sign_in_url())
            query = urllib.parse.parse_qs(url.query)
        self.assertEqual((url.netloc, url.path), ("login.microsoftonline.com", "/organizations/oauth2/v2.0/authorize"))
        self.assertEqual(query["prompt"], ["login"])
        self.assertEqual(query["redirect_uri"], ["https://teams.cloud.microsoft/"])
        self.assertEqual(query["login_hint"], ["me@x.com"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(len(query["code_challenge"][0]), 43)

    def test_sign_in_frequency_error_keeps_the_entra_reason(self):
        opener = MagicMock()
        opener.open.side_effect = refused(
            "AADSTS70044: The session has expired or is invalid due to sign-in frequency checks by conditional access. "
            "Trace ID: 181fe2e8-7b48-48ba-b613-3db065481c00 Correlation ID: 4364 Timestamp: 2026-12-20 16:33:42Z"
        )
        with patch("urllib.request.build_opener", return_value=opener), self.assertRaises(config.CliError) as caught:
            auth.headless_oauth_exchange("ESTSAUTHPERSISTENT=x", "tid", "cid", upn="a@b.com")
        payload = caught.exception.payload
        self.assertEqual((payload["error"], payload["aad_error"]), ("interactive_login_required", "interaction_required"))
        self.assertEqual(payload["aadsts"], "AADSTS70044")
        self.assertEqual(payload["reason"], "sign_in_frequency")
        self.assertEqual(
            payload["error_description"],
            "The session has expired or is invalid due to sign-in frequency checks by conditional access",
        )
        self.assertIn("ms-teams login", payload["message"])

    def test_other_entra_refusals_are_reported_without_the_frequency_reason(self):
        opener = MagicMock()
        opener.open.side_effect = refused("AADSTS50076: UserStrongAuthClientAuthNRequired.")
        with patch("urllib.request.build_opener", return_value=opener), self.assertRaises(config.CliError) as caught:
            auth.headless_oauth_exchange("ESTSAUTHPERSISTENT=x", "tid", "cid")
        payload = caught.exception.payload
        self.assertEqual((payload["aadsts"], payload["error_description"]), ("AADSTS50076", "UserStrongAuthClientAuthNRequired"))
        self.assertNotIn("reason", payload)

    def test_headless_exchange_redeems_the_code_with_the_matching_verifier(self):
        issued = urllib.error.HTTPError(
            ENTRA, 302, "Found", {"Location": "https://teams.cloud.microsoft/#code=abc123&state=s"}, io.BytesIO(b"")
        )
        opener = MagicMock()
        opener.open.side_effect = issued
        grants = []

        def token_endpoint(req, **_options):
            body = urllib.parse.parse_qs(req.data.decode("ascii"))
            grants.append(body)
            access = token(upn="me@x.com") if body["grant_type"] == ["authorization_code"] else token(aud="scope")
            return 200, json.dumps({"access_token": access, "refresh_token": "rt1"}).encode()

        with (
            patch("urllib.request.build_opener", return_value=opener),
            patch.object(auth, "urlopen_with_retry", side_effect=token_endpoint),
        ):
            ic3_tok, mt_tok, csa_tok = auth.headless_oauth_exchange("ESTSAUTH=x", "tid", "cid", upn="me@x.com")
        sent = urllib.parse.parse_qs(urllib.parse.urlsplit(opener.open.call_args.args[0].full_url).query)
        digest = hashlib.sha256(grants[0]["code_verifier"][0].encode("ascii")).digest()
        self.assertEqual(base64.urlsafe_b64encode(digest).decode("ascii").rstrip("="), sent["code_challenge"][0])
        self.assertEqual((sent["prompt"], grants[0]["code"]), (["none"], ["abc123"]))
        self.assertEqual([body["grant_type"] for body in grants], [["authorization_code"], ["refresh_token"], ["refresh_token"]])
        self.assertEqual(
            (auth.jwt_claims(ic3_tok)["upn"], auth.jwt_claims(mt_tok)["aud"], auth.jwt_claims(csa_tok)["aud"]),
            ("me@x.com", "scope", "scope"),
        )

    def test_refresh_headless_stores_the_new_tokens(self):
        now, store = int(time.time()), {}
        other = "00000000-0000-0000-0000-000000000002"

        def save(accounts_map):
            store.update(accounts_map)

        with (
            patch.object(auth, "resolve_cookie_source", return_value=("ego-lite", "/db", "svc")),
            patch.object(auth, "read_cookie_rows", return_value=[(("login.microsoftonline.com", "ESTSAUTHPERSISTENT", b""), "sso")]),
            patch.object(auth, "load_accounts_once", return_value=[account(tid="tid-1", appid="app-1")]),
            patch.object(auth, "load_token_cache", return_value={}),
            patch.object(auth, "save_token_cache", side_effect=save),
            patch.object(auth, "headless_oauth_exchange", return_value=(
                token(upn="me@x.com", oid=other.upper(), exp=now + 3600, auth_time=now - 60), token(exp=now + 3500), token(exp=now + 3700),
            )) as exchange,
        ):
            result = auth.refresh_headless()
        exchange.assert_called_once_with("ESTSAUTHPERSISTENT=sso", "tid-1", "app-1", upn="me@x.com", timeout_sec=20)
        self.assertEqual((result["status"], result["account"], result["chat_expires_in_min"]), ("refreshed", "me@x.com", 59))
        self.assertEqual(result["sign_in_window_days_left"], 7.0)  # from the token just minted, before any cookie says so
        self.assertEqual(violations(result), [])
        self.assertEqual(
            {key: value for key, value in store["me@x.com"].items() if key in ("upn", "me", "region")},
            {"upn": "me@x.com", "me": other, "region": "apac-02"},
        )

    def test_refresh_headless_falls_back_to_the_known_identity(self):
        now, store = int(time.time()), {}
        with (
            patch.object(auth, "resolve_cookie_source", return_value=("ego-lite", "/db", "svc")),
            patch.object(auth, "read_cookie_rows", return_value=[(("login.microsoftonline.com", "ESTSAUTHPERSISTENT", b""), "sso")]),
            patch.object(auth, "load_accounts_once", return_value=[account()]),
            patch.object(auth, "load_token_cache", return_value={}),
            patch.object(auth, "save_token_cache", side_effect=store.update),
            patch.object(auth, "headless_oauth_exchange", return_value=(
                token(upn="me@x.com", exp=now + 3600), token(exp=now + 3500), token(exp=now + 3700),
            )),
        ):
            auth.refresh_headless()
        self.assertEqual(store["me@x.com"]["me"], OID)

    def test_refresh_headless_without_a_session_cookie_says_so(self):
        with (
            patch.object(auth, "resolve_cookie_source", return_value=("ego-lite", "/db", "svc")),
            patch.object(auth, "read_cookie_rows", return_value=[]),
            patch.object(auth, "headless_oauth_exchange") as exchange,
            self.assertRaises(config.CliError) as caught,
        ):
            auth.refresh_headless()
        exchange.assert_not_called()
        self.assertEqual((caught.exception.payload["error"], caught.exception.payload["reason"]), ("interactive_login_required", "no_session"))

    def test_sign_in_window_counts_from_the_last_interactive_sign_in(self):
        fresh = auth.sign_in_window(account(auth_time=int(time.time()) - DAY // 10))
        self.assertEqual(fresh["sign_in_window_days_left"], 6.9)
        self.assertTrue(LOCAL.fullmatch(fresh["sign_in_window_expires_at"]))
        self.assertRegex(fresh["auth_time_utc"], r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
        self.assertEqual(violations(fresh), [])
        lapsed = auth.sign_in_window(account(auth_time=int(time.time()) - 15 * DAY // 2))
        self.assertEqual(lapsed["sign_in_window_days_left"], -0.5)
        self.assertEqual(
            auth.sign_in_window(account()),
            {"auth_time_utc": None, "sign_in_window_days_left": None, "sign_in_window_expires_at": None},
        )

    def test_newest_auth_time_wins_whatever_token_is_in_use(self):
        now = int(time.time())
        old, new = now - 10 * DAY, now - DAY // 10
        cookies = [
            row("authtoken_asm", now + 90000, upn="me@x.com", oid=OID),
            row("authtoken", now + 90000, path=f"/{OID}/", upn="me@x.com", auth_time=old),
        ]
        cached = {"me@x.com": {"upn": "me@x.com", "ic3": token(exp=now + 300), "mt": token(exp=now + 300, auth_time=new)}}
        with (
            patch.object(auth, "load_cookie_rows", return_value=cookies),
            patch.object(auth, "load_token_cache", return_value=cached),
        ):
            merged = auth.load_accounts_once()[0]
            public = auth.account_public(merged)
        self.assertEqual((merged["auth_time"], merged["token_origin"]), (new, "cookie"))
        self.assertEqual(merged["ic3"]["claims"]["exp"], now + 90000)
        self.assertEqual(public["sign_in_window_days_left"], 6.9)
        self.assertEqual(violations(public), [])

    def test_wait_for_sign_in_polls_until_the_refresh_is_accepted(self):
        with (
            patch.object(auth, "refresh_headless", return_value={"status": "refreshed"}) as refresh,
            patch.object(auth.time, "sleep") as sleep,
        ):
            self.assertEqual(auth.wait_for_sign_in(60)["status"], "refreshed")
        refresh.assert_called_once_with(timeout_sec=20)
        sleep.assert_not_called()

        refusals = [config.CliError(auth.interactive_login_payload("interaction_required", "AADSTS70044: lapsed.")) for _ in range(2)]
        with (
            patch.object(auth, "refresh_headless", side_effect=[*refusals, {"status": "refreshed"}]),
            patch.object(auth.time, "sleep") as sleep,
        ):
            self.assertEqual(auth.wait_for_sign_in(60)["status"], "refreshed")
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [10, 10])

    def test_wait_for_sign_in_times_out_with_the_last_reason(self):
        refusal = config.CliError(auth.interactive_login_payload("interaction_required", "AADSTS70044: lapsed."))
        with (
            patch.object(auth, "refresh_headless", side_effect=refusal) as refresh,
            patch.object(auth.time, "sleep") as sleep,
            patch.object(auth.time, "monotonic", side_effect=[100, 100, 110, 120, 130]),
            self.assertRaises(config.CliError) as caught,
        ):
            auth.wait_for_sign_in(25)
        payload = caught.exception.payload
        self.assertEqual((payload["error"], payload["aadsts"]), ("login_timeout", "AADSTS70044"))
        self.assertEqual((payload["last_error"], payload["reason"]), ("interactive_login_required", "sign_in_frequency"))
        self.assertIn("25s", payload["message"])
        self.assertEqual(refresh.call_count, 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [10, 10, 5])
        # Each request only gets the time that is still left.
        self.assertEqual([call.kwargs["timeout_sec"] for call in refresh.call_args_list], [20, 20, 15, 5])

    def test_wait_for_sign_in_keeps_polling_through_transient_errors(self):
        blips = [
            config.CliError({"error": "network"}),
            config.CliError({"error": "refresh_failed", "detail": "token_http_500: busy"}),
            config.CliError({"error": "no_teams", "message": "no cookie store yet"}),
        ]
        with (
            patch.object(auth, "refresh_headless", side_effect=[*blips, {"status": "refreshed"}]) as refresh,
            patch.object(auth.time, "sleep") as sleep,
        ):
            self.assertEqual(auth.wait_for_sign_in(60)["status"], "refreshed")
        self.assertEqual((refresh.call_count, sleep.call_count), (4, 3))

        # Out of time: the wait says what the last attempt died of, and where to finish the sign-in.
        with (
            patch.object(auth, "refresh_headless", side_effect=blips[2]),
            patch.object(auth.time, "sleep"),
            patch.object(auth.time, "monotonic", side_effect=[100, 100, 130]),
            self.assertRaises(config.CliError) as caught,
        ):
            auth.wait_for_sign_in(25, app="Google Chrome")
        payload = caught.exception.payload
        self.assertEqual((payload["error"], payload["last_error"]), ("login_timeout", "no_teams"))
        self.assertNotIn("aadsts", payload)
        self.assertIn("Google Chrome", payload["message"])

        with (
            patch.object(auth, "refresh_headless", side_effect=blips[1]),
            patch.object(auth.time, "sleep"),
            patch.object(auth.time, "monotonic", side_effect=[100, 100, 130]),
            self.assertRaises(config.CliError) as caught,
        ):
            auth.wait_for_sign_in(25)
        self.assertEqual((caught.exception.payload["last_error"], caught.exception.payload["detail"]), ("refresh_failed", "token_http_500: busy"))

    def test_wait_for_sign_in_passes_other_errors_through(self):
        with (
            patch.object(auth, "refresh_headless", side_effect=config.CliError({"error": "keychain"})) as refresh,
            self.assertRaises(config.CliError) as caught,
        ):
            auth.wait_for_sign_in(25)
        self.assertEqual((caught.exception.payload["error"], refresh.call_count), ("keychain", 1))

    def test_wait_for_sign_in_with_no_time_does_not_poll(self):
        with (
            patch.object(auth, "refresh_headless", return_value={"status": "refreshed"}) as refresh,
            self.assertRaises(config.CliError) as caught,
        ):
            auth.wait_for_sign_in(0)
        refresh.assert_not_called()
        self.assertEqual(caught.exception.payload["error"], "login_timeout")

    def test_login_dry_run_plans_a_forced_sign_in_and_touches_nothing(self):
        with (
            patch.object(commands, "forced_sign_in_url", return_value=ENTRA),
            patch.object(commands.subprocess, "run") as opened,
            patch.object(commands, "clear_token_cache") as cleared,
        ):
            result = run(commands.cmd_login, cli.build_parser().parse_args(["login", "--dry-run"]))
        self.assertEqual((result["ok"], result["dry_run"], result["url"], result["timeout_sec"]), (True, True, ENTRA, 180))
        opened.assert_not_called()
        cleared.assert_not_called()

    def test_login_without_waiting_opens_the_page_and_keeps_cached_tokens(self):
        with (
            patch.object(commands, "forced_sign_in_url", return_value=ENTRA),
            patch.object(commands.subprocess, "run") as opened,
            patch.object(commands, "wait_for_sign_in") as waited,
            patch.object(commands, "clear_token_cache") as cleared,
        ):
            result = run(commands.cmd_login, cli.build_parser().parse_args(["login", "--timeout", "0"]))
        opened.assert_called_once_with(["open", "-a", "ego lite", ENTRA], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.assertEqual((result["status"], result["timeout_sec"]), ("opened", 0))
        waited.assert_not_called()
        cleared.assert_not_called()

    def test_login_waits_and_reports_the_new_window(self):
        signed_in = int(time.time()) - 60
        with (
            patch.object(commands, "forced_sign_in_url", return_value=ENTRA),
            patch.object(commands.subprocess, "run"),
            patch.object(commands, "wait_for_sign_in", return_value={"status": "refreshed", "method": "headless", "timeout_sec": 20, "account": "me@x.com"}) as waited,
            patch.object(commands, "resolve_cookie_source"),
            patch.object(commands, "load_accounts", return_value=[account(auth_time=signed_in)]),
        ):
            result = run(commands.cmd_login, cli.build_parser().parse_args(["login"]))
        waited.assert_called_once_with(180, app="ego lite")
        self.assertEqual((result["status"], result["account"], result["operation"]), ("signed_in", "me@x.com", "login"))
        self.assertEqual((result["timeout_sec"], result["cookie_source"], result["sign_in_window_days_left"]), (180, "ego-lite", 7.0))
        self.assertEqual(violations(result), [])

    def test_login_reports_the_account_that_signed_in_not_the_default_one(self):
        just_now = int(time.time()) - 60
        default, other = account(auth_time=just_now - 8 * DAY), account(auth_time=just_now)
        other["upn"] = "other@x.com"
        with (
            patch.object(commands, "forced_sign_in_url", return_value=ENTRA),
            patch.object(commands.subprocess, "run"),
            patch.object(commands, "wait_for_sign_in", return_value={"status": "refreshed", "account": "Other@x.com"}),
            patch.object(commands, "resolve_cookie_source"),
            patch.object(commands, "load_accounts", return_value=[default, other]),
        ):
            result = run(commands.cmd_login, cli.build_parser().parse_args(["login"]))
        self.assertEqual(result["status"], "signed_in")
        self.assertEqual((result["account"], result["sign_in_window_days_left"]), ("other@x.com", 7.0))

    def test_login_still_succeeds_when_the_browser_holds_nothing_readable_yet(self):
        minted = {"status": "refreshed", "account": "me@x.com", "chat_expires_in_min": 79,
                  "auth_time_utc": "2026-12-20T16:34:43Z", "sign_in_window_days_left": 7.0, "sign_in_window_expires_at": "2026-12-28T00:34:43+08:00"}
        stranger = dict(account(), upn="someone-else@x.com")
        for held, warning in (
            ([stranger], None),  # the cookies name no account that just signed in
            (config.CliError({"error": "no_teams"}), "no_teams"),  # a fresh machine: no Teams cookies yet
        ):
            options = {"side_effect": held} if isinstance(held, Exception) else {"return_value": held}
            with (
                self.subTest(held=held),
                patch.object(commands, "forced_sign_in_url", return_value=ENTRA),
                patch.object(commands.subprocess, "run"),
                patch.object(commands, "wait_for_sign_in", return_value=dict(minted)),
                patch.object(commands, "resolve_cookie_source"),
                patch.object(commands, "load_accounts", **options),
            ):
                result = run(commands.cmd_login, cli.build_parser().parse_args(["login"]))
            self.assertEqual((result["ok"], result["status"], result["account"]), (True, "signed_in", "me@x.com"))
            self.assertEqual(result.get("warning"), warning)
            # The window and the account come from the tokens the refresh itself just received.
            self.assertEqual((result["expires_in_min"], result["sign_in_window_days_left"]), (None, 7.0))
            self.assertEqual(violations(result), [])

    def test_login_waits_on_the_cookie_store_of_the_browser_it_opens(self):
        for argv, env, source in (
            ([], {}, "ego-lite"),
            (["--app", "Google Chrome"], {}, "chrome"),
            (["--app", "Firefox"], {}, "auto"),
            ([], {"TEAMS_COOKIE_SOURCE": "chrome"}, "chrome"),  # an explicit choice is left alone and stays visible
            (["--source", "edge"], {}, "edge"),
        ):
            with (
                self.subTest(argv=argv, env=env),
                patch.dict(os.environ, env),
                patch.object(commands, "forced_sign_in_url", return_value=ENTRA),
                patch.object(commands.subprocess, "run"),
                patch.object(commands, "wait_for_sign_in", return_value={"status": "refreshed", "account": "me@x.com"}),
                patch.object(commands, "resolve_cookie_source"),
                patch.object(commands, "load_accounts", return_value=[account()]),
            ):
                # Through cli.main, because that is where --source and the environment reach the state.
                result = run(cli.main, ["login", *argv])
            self.assertEqual((result["cookie_source"], config.STATE.cookie_source_mode), (source, source))

    def test_login_takes_no_automatic_refresh_switches(self):
        # Nothing in the login flow ever read them, so they are gone; before the command name counts too.
        for argv in (
            ["login", "--no-auto-refresh", "--dry-run"], ["login", "--auto-refresh"],
            ["--auto-refresh", "login", "--dry-run"], ["--no-auto-refresh", "login"],
        ):
            with self.subTest(argv=argv):
                err = io.StringIO()
                with redirect_stderr(err), self.assertRaises(SystemExit) as caught:
                    cli.main(argv)
                self.assertEqual(caught.exception.code, 2)
                self.assertIn("--auto-refresh", err.getvalue())
        # The parser itself no longer offers them on login, independent of that check in main.
        parser = cli.build_parser()
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            parser.parse_args(["login", "--no-auto-refresh", "--dry-run"])
        self.assertEqual(caught.exception.code, 2)
        with redirect_stdout(io.StringIO()) as usage, self.assertRaises(SystemExit):
            parser.parse_args(["login", "--help"])
        self.assertNotIn("auto-refresh", usage.getvalue())
        self.assertIn("--source", usage.getvalue())
        options = parser.parse_args(["login", "--source", "edge", "--output", "text", "--dry-run"])
        self.assertEqual((options.source, options.output, options.dry_run), ("edge", "text", True))
        # Splitting the shared options cost no other command its switches: every command still defines them,
        # except the archive-only readers, which never had them, and login.
        subcommands = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
        without = {
            name
            for name, sub in subcommands.choices.items()
            if not any("--no-auto-refresh" in action.option_strings for action in sub._actions)
        }
        self.assertEqual(without, {"login", "mentions", "messages", "pending", "search", "stats"})
        self.assertIs(parser.parse_args(["inbox", "--no-auto-refresh"]).auto_refresh, False)
        self.assertIs(parser.parse_args(["inbox", "--auto-refresh"]).auto_refresh, True)

    def test_login_reports_a_timeout_without_losing_the_context(self):
        with (
            patch.object(commands, "forced_sign_in_url", return_value=ENTRA),
            patch.object(commands.subprocess, "run"),
            patch.object(commands, "wait_for_sign_in", side_effect=config.CliError({"error": "login_timeout", "message": "too slow"})),
            self.assertRaises(config.CliError) as caught,
        ):
            commands.cmd_login(cli.build_parser().parse_args(["login", "--timeout", "5"]))
        payload = caught.exception.payload
        self.assertEqual((payload["ok"], payload["error"], payload["url"], payload["app"]), (False, "login_timeout", ENTRA, "ego lite"))
        self.assertEqual(payload["message"], "too slow")

    def test_login_reports_a_browser_that_did_not_open(self):
        with (
            patch.object(commands, "forced_sign_in_url", return_value=ENTRA),
            patch.object(commands.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "open", stderr="Unable to find application")),
            self.assertRaises(config.CliError) as caught,
        ):
            commands.cmd_login(cli.build_parser().parse_args(["login"]))
        self.assertEqual(
            (caught.exception.payload["error"], caught.exception.payload["message"]), ("login_open_failed", "Unable to find application")
        )

    def test_whoami_shows_the_window_in_json_and_text(self):
        health = {"sso_expires_in_days": 89, "sso_age_days": 0.1, "sso_last_login_utc": "2026-12-20T16:34:46Z", "sharepoint_sessions": []}
        with (
            patch.object(commands, "load_accounts", return_value=[account(auth_time=int(time.time()) - DAY // 10)]),
            patch.object(commands, "resolve_cookie_source", return_value=("ego-lite", "/cookies", "svc")),
            patch.object(commands, "cookie_health_summary", return_value=health),
        ):
            result = run(commands.cmd_whoami, None)
        self.assertEqual((result["sign_in_window_days_left"], result["accounts"][0]["sign_in_window_days_left"]), (6.9, 6.9))
        self.assertTrue(LOCAL.fullmatch(result["sign_in_window_expires_at"]))
        self.assertEqual(violations(result), [])
        self.assertIn("Sign-in window: 6.9d left", formatting.format_text_output(result))
        self.assertIn("Sign-in window: EXPIRED", formatting.format_text_output({**result, "sign_in_window_days_left": -0.5}))
        unknown = {**result, "sign_in_window_days_left": None, "sign_in_window_expires_at": None, "auth_time_utc": None}
        self.assertIn("Sign-in window: unknown", formatting.format_text_output(unknown))

    def test_refresh_reports_the_account_it_renewed(self):
        just_now = int(time.time()) - 60
        default, other = account(auth_time=just_now - 8 * DAY), dict(account(auth_time=just_now), upn="other@x.com")
        renewed = {"ok": True, "status": "refreshed", "account": "other@x.com", "chat_expires_in_min": 79}
        for held, window in (([default, other], 7.0), ([], None)):
            with (
                self.subTest(held=held),
                patch.object(commands, "refresh_headless", return_value=dict(renewed)),
                patch.object(commands, "resolve_cookie_source"),
                patch.object(commands, "load_accounts", return_value=held),
            ):
                result = run(commands.cmd_refresh, cli.build_parser().parse_args(["refresh", "--method", "headless"]))
            self.assertEqual((result["ok"], result["status"], result["account"]), (True, "refreshed", "other@x.com"))
            self.assertEqual(result.get("sign_in_window_days_left"), window)

    def test_the_sign_in_page_needs_no_existing_cookie_store(self):
        missing = config.CliError({"error": "no_teams"})
        with patch.object(auth, "load_accounts_once", side_effect=missing):
            url = urllib.parse.urlsplit(auth.forced_sign_in_url())
            query = urllib.parse.parse_qs(url.query)
            self.assertEqual(auth.oauth_target(), ("organizations", config.TEAMS_WEB_CLIENT_ID, config.PREFERRED_UPN, "apac-02", ""))
            plan = run(commands.cmd_login, cli.build_parser().parse_args(["login", "--dry-run"]))
        self.assertEqual((url.netloc, url.path), ("login.microsoftonline.com", "/organizations/oauth2/v2.0/authorize"))
        self.assertEqual((query["prompt"], query["code_challenge_method"]), (["login"], ["S256"]))
        self.assertEqual((plan["ok"], plan["dry_run"], plan["cookie_source"]), (True, True, "ego-lite"))

    def test_a_cookie_store_macos_refuses_to_read_is_a_cli_error(self):
        denied = PermissionError(1, "Operation not permitted", "/Users/x/Library/Application Support/Google/Chrome/Default/Cookies")
        with (
            patch.object(auth, "resolve_cookie_source", return_value=("chrome", os.path.abspath(__file__), "svc")),  # an existing file
            patch.object(auth, "_copy_sqlite_db", side_effect=denied),
            patch.object(auth, "keychain_secret") as keychain,
            self.assertRaises(config.CliError) as caught,
        ):
            auth.read_cookie_rows("select 1")
        payload = caught.exception.payload
        self.assertEqual((payload["error"], payload["source"]), ("cookie_store_unreadable", "chrome"))
        self.assertIn("Full Disk Access", payload["message"])
        keychain.assert_not_called()

    def test_the_entra_reason_survives_wherever_the_code_sits(self):
        cases = {
            "AADSTS70044: The session has expired due to sign-in frequency checks. Trace ID: 1": ("AADSTS70044", "The session has expired due to sign-in frequency checks"),
            "AADSTS70044: multi line\nsentence. More.": ("AADSTS70044", "multi line sentence"),
            "We couldn't sign you in. (AADSTS50076)": ("AADSTS50076", "We couldn't sign you in"),
            "Policy check failed (AADSTS70044) mid-sentence. Then more.": ("AADSTS70044", "Policy check failed (AADSTS70044) mid-sentence"),
            "AADSTS50076.": ("AADSTS50076", ""),
            "No code here.": ("", ""),
        }
        for description, expected in cases.items():
            with self.subTest(description=description):
                self.assertEqual(auth._aad_reason(description), expected)

    def test_text_errors_show_the_entra_reason(self):
        refusal = auth.interactive_login_payload("interaction_required", "AADSTS50076: Due to a configuration\nchange made by your administrator. Trace ID: 9")
        text = formatting.format_text_output(refusal)
        self.assertIn("[error:interactive_login_required] ", text)
        self.assertIn("[AADSTS50076: Due to a configuration change made by your administrator]", text)
        self.assertIn("ms-teams login", text)
        self.assertEqual(
            formatting.format_text_output({"error": "recipient", "message": "Use one recipient selector."}),
            "[error:recipient] Use one recipient selector.",
        )

    def test_auth_time_that_cannot_be_a_date_is_rescaled_or_ignored(self):
        now = int(time.time())
        self.assertEqual(auth._auth_time({"claims": {"auth_time": str(now * 1000)}}), now)  # written in milliseconds
        for odd in (str(10**15), "17999999999999999999", "-1", "1.5", "yesterday", None, True, ""):
            with self.subTest(odd=odd):
                self.assertEqual(auth._auth_time({"claims": {"auth_time": odd}}), 0)
        # Twenty seconds past the edge round to -0.0 unless the sign is dropped (-0.0 == 0.0, so look at the sign).
        edge = now - 7 * DAY + 20
        left = auth.sign_in_window({"auth_time": edge}, now=edge + 7 * DAY + 20)["sign_in_window_days_left"]
        self.assertEqual((left, math.copysign(1, left)), (0.0, 1.0))
        self.assertEqual(json.dumps({"left": left}), '{"left": 0.0}')

    def test_storing_tokens_keeps_what_another_account_cached(self):
        order, saved = [], {}

        def load():
            order.append("load")
            return {"a@x.com": {"upn": "a@x.com"}}

        def save(accounts_map):
            order.append("save")
            saved.update(accounts_map)

        with (
            patch.object(auth, "load_token_cache", side_effect=load),
            patch.object(auth, "save_token_cache", side_effect=save),
            patch.object(auth.fcntl, "flock", side_effect=lambda *_args: order.append("lock")) as flock,
        ):
            auth.store_cached_account("b@x.com", {"upn": "b@x.com"})
        self.assertEqual(order, ["lock", "load", "save"])
        self.assertEqual(flock.call_args.args[1], fcntl.LOCK_EX)
        self.assertEqual(sorted(saved), ["a@x.com", "b@x.com"])


if __name__ == "__main__":
    unittest.main()
