"""OneDrive recovery across chat auth, browser navigation and upload boundaries."""

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from ms_teams import auth, files, http
from ms_teams.config import STATE, CliError


HOST = "example-my.sharepoint.com"
SITE = f"https://{HOST}/personal/test"
ACCOUNT = {"me": "owner", "upn": "test@example.org"}


def session(version):
    return dict(cookie=f"cookie{version}", digest=f"digest{version}", site_url=SITE, base_url=f"https://{HOST}")


class BrowserOutputTests(unittest.TestCase):
    @patch.object(auth, "find_ego_browser", return_value="ego-browser")
    @patch.object(auth.subprocess, "run")
    def test_browser_result_on_either_stream(self, run, _find):
        result = json.dumps({"status": "opened", "url": f"https://{HOST}"}) + '\n[7 "teams-cli-drive" closed]\n'
        for stdout, stderr in [(result, ""), ("", result)]:
            with self.subTest(stdout=bool(stdout)):
                run.return_value = Mock(returncode=0, stdout=stdout, stderr=stderr)
                self.assertEqual(auth.refresh_via_ego_browser(SITE)["status"], "opened")


class DriveRefreshTests(unittest.TestCase):
    def setUp(self):
        STATE.reset_from_env()
        STATE.auto_refresh = True
        self.addCleanup(STATE.reset_from_env)
        self.enter_context(patch.object(auth, "resolve_cookie_source", return_value=("ego-lite", "", "")))
        self.enter_context(patch.object(auth, "find_ego_browser", return_value="ego-browser"))
        self.browser = self.enter_context(patch.object(auth, "refresh_via_ego_browser"))
        self.enter_context(patch.object(files.time, "sleep"))

    def enter_context(self, context):
        result = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        return result

    def test_chat_first_and_concurrent_drive_callers(self):
        with patch.object(auth, "refresh_headless") as headless:
            self.assertTrue(auth.try_auto_refresh())
            with ThreadPoolExecutor(4) as pool:
                self.assertTrue(all(pool.map(auth.try_auto_refresh, [True] * 8)))
            self.assertFalse(auth.try_auto_refresh())
            headless.assert_called_once()
            self.browser.assert_called_once_with(url=auth.ONEDRIVE_LAUNCH_URL)

    def test_drive_first_does_not_consume_chat_refresh(self):
        with patch.object(auth, "refresh_headless") as headless:
            self.assertTrue(auth.try_auto_refresh(True))
            self.assertTrue(auth.try_auto_refresh())
            headless.assert_called_once()

    def test_browser_success_requires_owner_and_digest(self):
        def drive(owner):
            return 200, json.dumps({"owner": {"user": {"id": owner}}, "webUrl": SITE + "/Documents"}).encode()

        rows = [((HOST, "SPOIDCRL", b""), "test")]
        with patch.object(files, "read_cookie_rows", return_value=rows), patch.object(
            files, "spo_raw_request", side_effect=[
                (401, b""), drive("other"), drive("owner"), (200, b"{}"),
                drive("owner"), (200, b'{"FormDigestValue":"fresh"}'),
            ]
        ):
            self.assertEqual(files.load_onedrive_session(ACCOUNT)["digest"], "fresh")
            self.browser.assert_called_once()

    def test_navigation_alone_does_not_prove_login(self):
        with patch.object(files, "read_cookie_rows", return_value=[]):
            with self.assertRaisesRegex(CliError, "onedrive_auth"):
                files.load_onedrive_session(ACCOUNT)
        self.browser.assert_called_once()

    def test_disabled_refresh(self):
        STATE.auto_refresh = False
        with patch.object(files, "_load_onedrive_session_once", return_value=session(1)) as probe:
            spo = files.load_onedrive_session(ACCOUNT)
            with patch.object(http, "spo_raw_request", return_value=(401, b"")) as request:
                with self.assertRaisesRegex(CliError, "onedrive_auth"):
                    http.spo_json(spo, "/path")
                request.assert_called_once()
            probe.assert_called_once()
        self.browser.assert_not_called()

    def test_file_replays_only_rejected_chunk(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "test.txt")
            with path.open("wb") as handle:
                handle.truncate(49 * 1024 * 1024)
            responses = [(200, b"{}"), (404, b""), (200, b"{}"), (200, b"{}"),
                         (401, b""), (200, b"{}"), (200, b"{}"), (200, b"{}"), (200, b"{}"),
                         (200, b'{"id":"item"}'), (200, b'{"sharingLinkInfo":{"Url":"link","ShareId":"id"}}')]
            with patch.object(files, "_load_onedrive_session_once", side_effect=[session(1), None, session(2)]), \
                    patch.object(http, "spo_raw_request", side_effect=responses) as request:
                _, result = files.upload_chat_file(files.load_onedrive_session(ACCOUNT), str(path))
            self.assertEqual(result["name"], path.name)
            self.browser.assert_called_once_with(url=SITE)
            calls = request.call_args_list
            self.assertEqual(len(calls), len(responses))
            self.assertEqual(sum("Files/AddUsingPath" in c.args[0] for c in calls), 1)
            self.assertIn("fileOffset=10485760", calls[4].args[0])
            self.assertEqual(calls[4].args, calls[5].args)
            self.assertIs(calls[4].kwargs["data"], calls[5].kwargs["data"])
            for call in calls[5:9]:
                self.assertEqual(call.kwargs["cookie_hdr"], "cookie2")
                self.assertEqual(call.kwargs["headers"]["X-RequestDigest"], "digest2")

    def test_denied_share_does_not_try_another_link_kind(self):
        with patch.object(files, "_load_onedrive_session_once", side_effect=[session(1), session(2)]), \
                patch.object(http, "spo_raw_request", return_value=(403, b"")) as request:
            with self.assertRaisesRegex(CliError, "onedrive_forbidden"):
                files._create_sp_share_link(files.load_onedrive_session(ACCOUNT), "/test")
            self.assertEqual(request.call_count, 2)
            self.assertEqual(request.call_args_list[0].kwargs["data"], request.call_args_list[1].kwargs["data"])
        self.browser.assert_not_called()

    def test_changed_site_refuses_replay(self):
        fresh = dict(session(2), site_url=SITE + "2")
        with patch.object(files, "_load_onedrive_session_once", side_effect=[session(1), fresh]), \
                patch.object(http, "spo_raw_request", return_value=(401, b"")) as request:
            with self.assertRaisesRegex(CliError, "onedrive_auth"):
                files._available_chat_filename(files.load_onedrive_session(ACCOUNT), "test.txt")
            request.assert_called_once()

    def test_ambiguous_write_failure_never_replayed(self):
        spo = dict(session(1), renew=Mock())
        with patch.object(http, "spo_raw_request", return_value=(503, b"")) as request:
            with self.assertRaisesRegex(CliError, "upload"):
                http.spo_json(spo, "/file", method="POST", data=b"test")
            request.assert_called_once()
            spo["renew"].assert_not_called()

    def test_send_me_after_chat_refresh_and_small_upload_401_posts_once(self):
        from ms_teams import cli, commands

        fake = Mock(account=dict(ACCOUNT, ic3={"token": "test"}), my_name="Test")
        target = {"id": "48:notes", "_session": fake, "kind": "chat", "title": "Notes"}
        self.enter_context(patch.object(commands, "load_accounts", return_value=[fake.account]))
        self.enter_context(patch.object(commands, "resolve_chats", return_value=[target]))
        self.enter_context(patch.object(commands, "external_thread_emails", return_value=[]))
        post = self.enter_context(patch.object(commands, "post_message", return_value=(201, "receipt")))
        self.enter_context(patch.object(commands.ledger, "record"))
        emit = self.enter_context(patch.object(commands, "emit"))
        self.enter_context(patch.object(files, "_drive_jars", return_value={HOST: {}}))
        self.enter_context(patch.object(files, "_load_onedrive_session_once", side_effect=[None, session(1), session(2)]))
        responses = [(200, b"{}"), (404, b""), (401, b""), (200, b"{}"),
                     (200, b'{"id":"item"}'), (200, b'{"sharingLinkInfo":{"Url":"link","ShareId":"id"}}')]
        with tempfile.TemporaryDirectory() as folder, patch.object(auth, "refresh_headless"), \
                patch.object(http, "spo_raw_request", side_effect=responses) as request:
            path = Path(folder, "test.txt")
            path.write_bytes(b"attachment")
            self.assertTrue(auth.try_auto_refresh())
            commands.cmd_send(cli.build_parser().parse_args(["send", "me", "--file", str(path)]))
        self.browser.assert_called_once_with(url=f"https://{HOST}/")
        calls = request.call_args_list
        self.assertEqual(calls[2].args, calls[3].args)
        self.assertEqual(calls[3].kwargs["data"], b"attachment")
        self.assertEqual(calls[3].kwargs["headers"]["X-RequestDigest"], "digest2")
        post.assert_called_once()
        self.assertEqual(post.call_args.args[1], "48:notes")
        self.assertEqual(emit.call_args.args[0]["messages"][0]["id"], "receipt")
