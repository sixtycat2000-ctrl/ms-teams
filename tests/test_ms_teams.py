#!/usr/bin/env python3
"""Unit and optional live read-only smoke tests for the ms_teams package.

Run offline unit tests (~0.8s):
  ~/.local/share/ms-teams/venv/bin/python -m unittest discover -s tests -v

Run including live read-only smoke tests:
  MS_TEAMS_LIVE_TEST=1 ~/.local/share/ms-teams/venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import sqlite3
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7

REPO_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import ms_teams
from ms_teams import auth, cli, config, files, http, migrations, session, sink, skill

INSTALLED_BIN = Path.home() / ".local" / "bin" / "ms-teams"
INSTALLED_SKILL = Path.home() / ".agents" / "skills" / "ms-teams" / "SKILL.md"


def make_fake_jwt(claims: dict) -> str:
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"{hdr}.{body}.sig_placeholder"


class TestMsTeamsUnit(unittest.TestCase):
    def setUp(self):
        config.STATE.reset_from_env()
        config.STATE.clear_secrets()

    def test_01_chromium_v24_and_v23_cookie_decryption(self):
        secret = b"unit-test-secret"
        dk = auth.derive_cookie_key(secret)

        def encrypt(raw_bytes: bytes) -> bytes:
            padder = PKCS7(128).padder()
            padded = padder.update(raw_bytes) + padder.finalize()
            enc = Cipher(algorithms.AES(dk), modes.CBC(b" " * 16)).encryptor()
            return b"v10" + enc.update(padded) + enc.finalize()

        host = ".asyncgw.teams.microsoft.com"
        v24_blob = encrypt(hashlib.sha256(host.encode()).digest() + b"tiny")
        self.assertEqual(auth.decrypt_cookie_raw(v24_blob, secret, host_key=host, db_version=24, derived_key=dk), "tiny")
        v23_blob = encrypt(b"legacy-short-val")
        self.assertEqual(auth.decrypt_cookie_raw(v23_blob, secret, host_key=host, db_version=23, derived_key=dk), "legacy-short-val")
        self.assertEqual(auth.decrypt_cookie_raw(b"bad", secret), "")

    def test_02_cookie_source_probe_skips_empty_db_without_keychain(self):
        with tempfile.TemporaryDirectory() as td:
            empty_db = os.path.join(td, "empty.db")
            valid_db = os.path.join(td, "valid.db")
            for p, has_row in ((empty_db, False), (valid_db, True)):
                con = sqlite3.connect(p)
                con.execute("create table cookies (host_key text, name text, path text, encrypted_value blob)")
                if has_row:
                    con.execute("insert into cookies values ('.asyncgw.teams.microsoft.com', 'authtoken_asm', '/', X'763130')")
                con.commit()
                con.close()

            fake_sources = [("empty-src", empty_db, "Empty Safe Storage"), ("valid-src", valid_db, "Valid Safe Storage")]
            with mock.patch.object(auth, "COOKIE_SOURCES", fake_sources), \
                 mock.patch.object(auth, "keychain_secret") as kc_mock, \
                 mock.patch.dict(os.environ, {"TEAMS_COOKIE_DB": ""}, clear=False):
                config.STATE.cookie_source_mode = "auto"
                name, path, svc = auth.resolve_cookie_source(force_rescan=True)
                self.assertEqual((name, path, svc), ("valid-src", valid_db, "Valid Safe Storage"))
                kc_mock.assert_not_called()

    def test_03_encrypted_token_cache_roundtrip_and_security(self):
        with tempfile.TemporaryDirectory() as td:
            cache_file = os.path.join(td, "token-cache.enc")
            future_exp = int(time.time()) + 3600
            ic3 = make_fake_jwt({"upn": "alice@example.com", "oid": "11111111-2222-3333-4444-555555555555", "exp": future_exp})
            mt = make_fake_jwt({"upn": "alice@example.com", "exp": future_exp})
            with mock.patch.object(auth, "TOKEN_CACHE_PATH", cache_file), \
                 mock.patch.object(auth, "resolve_cookie_source", return_value=("ego-lite", "/tmp/x", "ego safe storage")), \
                 mock.patch.object(auth, "keychain_secret", return_value=b"mock-kc-secret"):
                auth.save_token_cache({
                    "alice@example.com": {"upn": "alice@example.com", "me": "11111111-2222-3333-4444-555555555555", "region": "apac-02", "ic3": ic3, "mt": mt}
                })
                self.assertEqual(stat.S_IMODE(os.stat(cache_file).st_mode), 0o600)
                raw = Path(cache_file).read_bytes()
                self.assertTrue(raw.startswith(b"GCM1"))
                self.assertNotIn(b"alice@example.com", raw)
                self.assertNotIn(b"eyJ", raw)

                loaded = auth.load_token_cache()
                self.assertEqual(loaded["alice@example.com"]["ic3"], ic3)
                self.assertEqual(loaded["alice@example.com"]["mt"], mt)

                Path(cache_file).write_bytes(raw[:-1] + bytes([raw[-1] ^ 0xFF]))
                self.assertEqual(auth.load_token_cache(), {})

    def test_04_dynamic_chat_svc_region(self):
        with mock.patch.object(config, "EXPLICIT_CHAT_REGION", ""):
            self.assertEqual(config.chat_svc({"region": "emea-03"}), "https://teams.microsoft.com/api/chatsvc/emea/v1")
            self.assertEqual(config.chat_svc({"region": "amer-01"}), "https://teams.microsoft.com/api/chatsvc/amer/v1")
            self.assertEqual(config.chat_svc({"region": "apac-02"}), "https://teams.microsoft.com/api/chatsvc/apac/v1")
        with mock.patch.object(config, "EXPLICIT_CHAT_REGION", "emea"):
            self.assertEqual(config.chat_svc({"region": "apac-02"}), "https://teams.microsoft.com/api/chatsvc/emea/v1")

    def test_05_mention_resolution_uses_display_name(self):
        oid = "11111111-2222-3333-4444-555555555555"

        class FakeSession:
            account = {"upn": "me@example.com", "mt": {"token": "t"}, "region": "apac-02"}
            def profile(self, target_oid):
                return {"display_name": "Alice Smith", "email": "alice@example.com"}
            def get(self, url, which="ic3"):
                return {"members": [{"id": f"8:orgid:{oid}"}]}

        direct = session.resolve_mention_person([], FakeSession(), "19:abc@thread.v2", oid, {})
        self.assertEqual(direct["name"], "Alice Smith")
        by_name = session.resolve_mention_person([], FakeSession(), "19:abc@thread.v2", "Alice Smith", {})
        self.assertEqual((by_name["object_id"], by_name["name"]), (oid, "Alice Smith"))

    def test_06_unread_detection_from_consumptionhorizon(self):
        me = "11111111-2222-3333-4444-555555555555"
        other = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        acc = {"upn": "me@example.com", "me": me, "region": "apac-02", "ic3": {"claims": {"name": "Me"}}, "mt": None}
        sess = session.Session(acc)

        unread_conv = {
            "id": f"19:{other}_{me}@unq.gbl.spaces",
            "threadProperties": {"productThreadType": "OneToOneChat"},
            "properties": {"consumptionhorizon": "1000;1000;1000"},
            "lastMessage": {"id": "2000", "from": f"https://teams/8:orgid:{other}", "imdisplayname": "Other", "content": "hi", "originalarrivaltime": "2026-12-14T00:00:00Z"},
        }
        self.assertTrue(sess.summarize(unread_conv)["unread"])
        self.assertFalse(sess.summarize({**unread_conv, "properties": {"consumptionhorizon": "2000;2000;2000"}})["unread"])
        self.assertFalse(sess.summarize({**unread_conv, "lastMessage": {**unread_conv["lastMessage"], "from": f"https://teams/8:orgid:{me}"}})["unread"])

    def test_07_public_message_extracts_activity_sender(self):
        row = {
            "id": "1797234161260", "conversationid": "48:mentions",
            "from": "https://teams.microsoft.com/api/chatsvc/apac/v1/users/ME/contacts/8:orgid:self",
            "imdisplayname": "", "messagetype": "RichText/Html", "content": "<p>ping</p>",
            "properties": {"activity": {"sourceUserImDisplayName": "Alice Chen, ENG-1", "sourceThreadId": "19:abc@thread.v2", "sourceMessageId": "1797234161260"}},
        }
        msg = session.public_message(row)
        self.assertEqual(msg["sender"], "Alice Chen, ENG-1")
        self.assertEqual(msg["source_chat"], "19:abc@thread.v2")

    def test_08_since_cutoff_and_dry_run_no_mkdir(self):
        self.assertIsNotNone(config.parse_since_cutoff("24h"))
        with self.assertRaises(config.CliError):
            config.parse_since_cutoff("not-a-date")
        with tempfile.TemporaryDirectory() as td:
            ghost = os.path.join(td, "new_sub", "nested")
            dest = files.safe_output_path(ghost, "doc.pdf", allow_exact_file=True, create_dirs=False)
            self.assertFalse(os.path.exists(ghost))
            self.assertTrue(dest.endswith("doc.pdf"))

    def test_09_urlopen_retry_get_only(self):
        class FakeResp:
            status = 200
            def read(self): return b'{"ok":true}'
            def __enter__(self): return self
            def __exit__(self, *a): return False

        calls = {"n": 0}
        def flaky_urlopen(req, timeout=25):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ssl.SSLEOFError("EOF occurred in violation of protocol")
            return FakeResp()

        with mock.patch("urllib.request.urlopen", side_effect=flaky_urlopen), mock.patch("time.sleep"):
            st, _ = http.request_json("https://example.test/api", "tok", method="GET")
            self.assertEqual((st, calls["n"]), (200, 2))

        post_calls = {"n": 0}
        def fail_post(req, timeout=25):
            post_calls["n"] += 1
            raise ssl.SSLEOFError("EOF")

        with mock.patch("urllib.request.urlopen", side_effect=fail_post), mock.patch("time.sleep"):
            with self.assertRaises(config.CliError):
                http.request_json("https://example.test/send", "tok", method="POST", payload={"x": 1})
            self.assertEqual(post_calls["n"], 1)

    def test_10_headless_oauth_detects_day7_2fa_interaction_required(self):
        headers = {"Location": "https://teams.cloud.microsoft/#error=interaction_required&error_description=AADSTS50076"}
        err = urllib.error.HTTPError("https://login.microsoftonline.com/...", 302, "Found", headers, io.BytesIO(b""))
        fake_opener = mock.MagicMock()
        fake_opener.open.side_effect = err
        with mock.patch("urllib.request.build_opener", return_value=fake_opener):
            with self.assertRaises(config.CliError) as ctx:
                auth.headless_oauth_exchange("ESTSAUTHPERSISTENT=x", "tid", "cid", upn="a@b.com")
            self.assertEqual(ctx.exception.payload["error"], "interactive_login_required")
            self.assertEqual(ctx.exception.payload["aad_error"], "interaction_required")

    def test_11_installed_cli_package_parity_and_embedded_skill(self):
        self.assertTrue(INSTALLED_BIN.exists(), f"Missing {INSTALLED_BIN}")
        self.assertTrue((REPO_DIR / "LICENSE").exists())
        self.assertTrue((REPO_DIR / "pyproject.toml").exists())
        self.assertFalse((REPO_DIR / "scripts").exists(), "Old monolith scripts/ should be removed")

        ver_proc = subprocess.run([str(INSTALLED_BIN), "--version"], capture_output=True, text=True, check=True)
        self.assertEqual(ver_proc.stdout.strip(), f"ms-teams {ms_teams.__version__}")

        stub_proc = subprocess.run([str(INSTALLED_BIN), "skill", "--stub"], capture_output=True, text=True, check=True)
        self.assertEqual(INSTALLED_SKILL.read_text(encoding="utf-8"), stub_proc.stdout)
        self.assertTrue((Path.home() / ".claude" / "skills" / "ms-teams").is_symlink())
        self.assertTrue((Path.home() / ".codex" / "skills" / "ms-teams").is_symlink())
        self.assertFalse((Path.home() / ".zcode" / "skills" / "ms-teams").exists())

        bare = subprocess.run([str(INSTALLED_BIN)], capture_output=True, text=True, check=True)
        self.assertIn("To AI Agent Read", bare.stdout)
        self.assertIn("ms-teams skill", bare.stdout)

        guide = subprocess.run([str(INSTALLED_BIN), "skill"], capture_output=True, text=True, check=True)
        self.assertIn(f"v{ms_teams.__version__}", guide.stdout)
        self.assertTrue(guide.stdout.rstrip().endswith("[ms-teams:skill] end of guide"))

    def test_12_sink_fts5_cjk_duckdb_views_sandbox_and_parquet_export(self):
        with tempfile.TemporaryDirectory() as td:
            dbp = os.path.join(td, "sink.db")
            con = sink.open_sink_db(dbp)
            con.execute(
                "INSERT INTO chats(chat_id, account_upn, kind, title, unread, folder_name, folder_type, is_favorite, last_message_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("19:c1@thread.v2", "me@example.com", "chat", "OKR Review", 0, "Roadmap", "UserCreated", 1, "2026-12-14T08:00:00Z"),
            )
            con.execute(
                "INSERT INTO people(oid, display_name, email, upn, dept_tag, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "Alice Chen, ENG-1", "alice@example.com", "alice@example.com", "ENG-1", int(time.time())),
            )
            now_ms = int(time.time() * 1000)
            row1 = {
                "id": str(now_ms - 600_000),
                "from": "https://teams/8:orgid:aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                "imdisplayname": "Alice Chen, ENG-1",
                "messagetype": "RichText/Html",
                "originalarrivaltime": "2026-12-14T07:50:00Z",
                "content": '<p>请看 <a href="https://example.com">OKR 文档</a> &nbsp; windows 很麻烦</p>',
                "properties": {
                    "mentions": json.dumps([{"mri": "8:orgid:11111111-2222-3333-4444-555555555555"}]),
                    "emotions": [{"key": "like", "users": [{"mri": "8:orgid:11111111-2222-3333-4444-555555555555"}]}],
                },
            }
            row2 = {
                "id": str(now_ms - 300_000),
                "from": "https://teams/8:orgid:11111111-2222-3333-4444-555555555555",
                "imdisplayname": "Bob Lin, ENG-2",
                "messagetype": "RichText/Html",
                "originalarrivaltime": "2026-12-14T07:55:00Z",
                "content": '<blockquote itemtype="http://schema.skype.com/Reply" itemid="' + row1["id"] + '"></blockquote><p>收到，马上处理 `duckdb` 分析</p>',
                "properties": {},
            }
            rec1, att1 = sink.parse_message_for_sink(row1, "19:c1@thread.v2", "me@example.com", "11111111-2222-3333-4444-555555555555")
            rec2, att2 = sink.parse_message_for_sink(row2, "19:c1@thread.v2", "me@example.com", "11111111-2222-3333-4444-555555555555")
            self.assertEqual((rec1["mentions_me"], rec1["reaction_count"], rec1["link_count"]), (1, 1, 1))
            self.assertEqual((rec2["reply_to_id"], rec2["has_code"]), (row1["id"], 1))
            sink.upsert_messages_and_attachments(con, [rec1, rec2], att1 + att2)
            con.commit()
            con.close()

            self.assertEqual(sink.sink_search("很麻烦", db_path=dbp)["count"], 1)
            self.assertEqual(sink.sink_search("很麻烦", folder="Roadmap", favorites_only=True, db_path=dbp)["count"], 1)
            self.assertEqual(sink.sink_search("很麻烦", folder="OtherFolder", db_path=dbp)["count"], 0)
            self.assertEqual(sink.sink_search("收到", db_path=dbp)["count"], 1)
            self.assertEqual(sink.sink_stats(days=30, by="overview", engine="duckdb", db_path=dbp)["summary"]["total_messages"], 2)
            folder_stats = sink.sink_stats(days=30, by="folder", engine="duckdb", db_path=dbp)["rows"]
            self.assertEqual(folder_stats[0]["folder_label"], "Roadmap")
            self.assertEqual(folder_stats[0]["total"], 2)
            self.assertAlmostEqual(sink.sink_stats(days=30, by="latency", engine="duckdb", db_path=dbp)["rows"][0]["median_reply_min"], 5.0, places=1)

            for view_name in ("v_daily_activity", "v_chat_stats", "v_folder_stats", "v_person_interactions", "v_unanswered"):
                self.assertEqual(sink.sink_query(f"-- view check\nSELECT COUNT(*) AS n FROM {view_name}", engine="duckdb", db_path=dbp)["count"], 1)
            for blocked in ("DELETE FROM messages", "PRAGMA database_list", "SELECT * FROM read_text('/etc/hosts')"):
                with self.assertRaises(config.CliError):
                    sink.sink_query(blocked, engine="duckdb", db_path=dbp)

            pq_path = os.path.join(td, "out.parquet")
            jl_path = os.path.join(td, "out.jsonl")
            self.assertEqual(sink.sink_export(pq_path, fmt="parquet", table="messages", db_path=dbp)["rows"], 2)
            self.assertEqual(sink.sink_export(jl_path, fmt="jsonl", table="messages", db_path=dbp)["rows"], 2)
            self.assertGreater(os.path.getsize(pq_path), 0)

    def test_13_all_subcommands_parse_minimal_args_including_send_without_reply_to(self):
        parser = cli.build_parser()
        self.assertIsNone(parser.parse_args(["send", "--chat", "19:abc@thread.v2", "--text", "hi"]).reply_to)
        self.assertEqual(parser.parse_args(["send", "--chat", "19:abc@thread.v2", "--reply-to", "1797233584242", "--text", "hi"]).reply_to, "1797233584242")

        minimal_cases = [
            ["whoami"], ["refresh"], ["refresh", "--method", "headless", "--dry-run"], ["login", "--dry-run"],
            ["skill"], ["skill", "install", "--dry-run"], ["inbox"], ["chats"], ["chats", "--unread", "--limit", "10"], ["folders"],
            ["people", "--query", "Alice"], ["history", "--chat", "19:x@thread.v2"], ["history", "--chat", "19:x@thread.v2", "--since", "24h"],
            ["search", "--recent-chats", "5", "--query", "okr"], ["shared-links", "--chat", "19:x@thread.v2"],
            ["files", "--chat", "19:x@thread.v2"], ["download", "--chat", "19:x@thread.v2", "--message", "12345", "--dry-run"],
            ["message", "--chat", "19:x@thread.v2", "--message", "12345"], ["chat-info", "--chat", "19:x@thread.v2"],
            ["members", "--chat", "19:x@thread.v2"], ["annotations", "--chat", "19:x@thread.v2", "--message", "12345"],
            ["read-positions", "--chat", "19:x@thread.v2"], ["feed", "mentions"], ["recent-teams"],
            ["channels", "--team", "11111111-2222-3333-4444-555555555555"], ["calendar", "--today"], ["calendar", "--days", "7"],
            ["invite", "--subject", "Sync", "--start", "2026-12-15T14:00:00+08:00", "--end", "2026-12-15T14:30:00+08:00", "--attendee", "a@b.com", "--dry-run"],
            ["meeting-tabs", "--chat", "19:meeting_x@thread.v2"], ["group-create", "--person", "Alice", "--person", "Bob", "--dry-run"],
            ["edit", "--chat", "19:x@thread.v2", "--message", "12345", "--text", "ok", "--dry-run"],
            ["delete", "--chat", "19:x@thread.v2", "--message", "12345", "--dry-run"],
            ["react", "--chat", "19:x@thread.v2", "--message", "12345", "--emoji", "like", "--dry-run"],
            ["bookmark", "--chat", "19:x@thread.v2", "--message", "12345", "--dry-run"],
            ["mark-read", "--chat", "19:x@thread.v2", "--message", "12345", "--dry-run"],
            ["reply", "--chat", "19:x@thread.tacv2", "--message", "12345", "--text", "ok", "--dry-run"],
            ["sink", "sync", "--dry-run"], ["sink", "backfill", "--days", "30", "--dry-run"], ["sink", "status"],
            ["sink", "search", "OKR", "--folder", "Roadmap", "--favorites"], ["sink", "stats", "--by", "folder"], ["sink", "stats", "--by", "latency"], ["sink", "query", "SELECT 1"],
            ["sink", "fetch", "--message", "12345", "--dry-run"], ["sink", "export", "--out", "/tmp/x.parquet", "--dry-run"],
            ["sink", "schedule", "status"], ["sink", "migrate", "--dry-run"], ["sink", "doctor"],
        ]
        for argv in minimal_cases:
            self.assertTrue(hasattr(parser.parse_args(argv), "func"), f"No handler for {argv}")

    def test_14_schema_migration_backup_downgrade_guard_and_doctor(self):
        with tempfile.TemporaryDirectory() as td:
            dbp = os.path.join(td, "sink.db")
            blobs = os.path.join(td, "blobs")
            bdir = os.path.join(td, "backups")

            # 1. Build an authentic v1 DB (chats without folder_* columns) with real message data
            con = sqlite3.connect(dbp)
            con.row_factory = sqlite3.Row
            con.executescript("""
                CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO schema_meta VALUES ('schema_version', '1');
                CREATE TABLE chats (
                    chat_id TEXT PRIMARY KEY, account_upn TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL DEFAULT 'chat', title TEXT NOT NULL DEFAULT '',
                    topic TEXT NOT NULL DEFAULT '', other_oid TEXT NOT NULL DEFAULT '',
                    other_email TEXT NOT NULL DEFAULT '', last_message_id TEXT NOT NULL DEFAULT '',
                    last_message_at TEXT NOT NULL DEFAULT '', horizon_read_id TEXT NOT NULL DEFAULT '',
                    unread INTEGER NOT NULL DEFAULT 0, sync_high_watermark_id TEXT NOT NULL DEFAULT '',
                    sync_low_watermark_cursor TEXT NOT NULL DEFAULT '', backfill_done INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE people (
                    oid TEXT PRIMARY KEY, display_name TEXT NOT NULL DEFAULT '',
                    email TEXT NOT NULL DEFAULT '', upn TEXT NOT NULL DEFAULT '',
                    dept_tag TEXT NOT NULL DEFAULT '', updated_at INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE messages (
                    chat_id TEXT NOT NULL, message_id TEXT NOT NULL, account_upn TEXT NOT NULL DEFAULT '',
                    message_type TEXT NOT NULL DEFAULT '', sender_oid TEXT NOT NULL DEFAULT '',
                    sender_name TEXT NOT NULL DEFAULT '', from_me INTEGER NOT NULL DEFAULT 0,
                    sent_at TEXT NOT NULL DEFAULT '', sent_ts_ms INTEGER NOT NULL DEFAULT 0,
                    text_readable TEXT NOT NULL DEFAULT '', reply_to_id TEXT NOT NULL DEFAULT '',
                    mentions_me INTEGER NOT NULL DEFAULT 0, mention_oids_json TEXT NOT NULL DEFAULT '[]',
                    reactions_json TEXT NOT NULL DEFAULT '[]', reaction_count INTEGER NOT NULL DEFAULT 0,
                    links_json TEXT NOT NULL DEFAULT '[]', link_count INTEGER NOT NULL DEFAULT 0,
                    attachment_count INTEGER NOT NULL DEFAULT 0, has_code INTEGER NOT NULL DEFAULT 0,
                    char_count INTEGER NOT NULL DEFAULT 0, word_count INTEGER NOT NULL DEFAULT 0,
                    edited_at TEXT NOT NULL DEFAULT '', deleted INTEGER NOT NULL DEFAULT 0,
                    meta_json TEXT NOT NULL DEFAULT '{}', synced_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (chat_id, message_id)
                );
                CREATE VIRTUAL TABLE messages_fts USING fts5(text_readable, sender_name, content='messages', content_rowid='rowid', tokenize='trigram');
                CREATE TRIGGER trg_messages_ai AFTER INSERT ON messages BEGIN
                    INSERT INTO messages_fts(rowid, text_readable, sender_name) VALUES (new.rowid, new.text_readable, new.sender_name);
                END;
                CREATE TABLE attachments (
                    attachment_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, message_id TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'file', name TEXT NOT NULL DEFAULT '', ext TEXT NOT NULL DEFAULT '',
                    remote_url TEXT NOT NULL DEFAULT '', share_url TEXT NOT NULL DEFAULT '',
                    object_url TEXT NOT NULL DEFAULT '', base_url TEXT NOT NULL DEFAULT '',
                    ams_id TEXT NOT NULL DEFAULT '', size_bytes INTEGER NOT NULL DEFAULT 0,
                    download_state TEXT NOT NULL DEFAULT 'remote', local_path TEXT NOT NULL DEFAULT '',
                    sha256 TEXT NOT NULL DEFAULT '', downloaded_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE sync_runs (run_id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL);
            """)
            con.execute(
                "INSERT INTO chats(chat_id, account_upn, kind, title) VALUES (?, ?, ?, ?)",
                ("19:mig@thread.v2", "me@example.com", "chat", "Migration Test"),
            )
            rec, _ = sink.parse_message_for_sink(
                {
                    "id": "1797230000000",
                    "from": "https://teams/8:orgid:aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                    "imdisplayname": "Alice Chen, ENG-1",
                    "messagetype": "Text",
                    "originalarrivaltime": "2026-12-14T08:00:00Z",
                    "content": "schema evolution survives smoothly",
                },
                "19:mig@thread.v2",
                "me@example.com",
                "11111111-2222-3333-4444-555555555555",
            )
            sink.upsert_messages_and_attachments(con, [rec], [])
            con.commit()

            # 2. Run REAL v1 -> v2 migration (adds folder_id, folder_name, folder_type, is_favorite + v_folder_stats)
            res = migrations.ensure_schema(con, dbp, backups_dir=bdir)
            self.assertEqual((res["from_version"], res["to_version"], res["applied"]), (1, 3, [2, 3]))
            self.assertTrue(res["backup_path"] and os.path.isfile(res["backup_path"]))
            self.assertEqual(stat.S_IMODE(os.stat(res["backup_path"]).st_mode), 0o600)
            cols = migrations.table_columns(con, "chats")
            self.assertTrue({"folder_id", "folder_name", "folder_type", "is_favorite"}.issubset(cols))
            self.assertEqual(migrations.read_schema_version(con), 3)

            # Backup itself is a valid SQLite DB containing v1 data
            bcon = sqlite3.connect(res["backup_path"])
            self.assertEqual(bcon.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 1)
            bcon.close()

            # 3. Existing data and FTS5 search survive untouched after migration
            self.assertEqual(sink.sink_search("survives", db_path=dbp)["count"], 1)

            # 4. Downgrade guard: an older v1 CLI must refuse writing to a v2 DB
            with self.assertRaises(config.CliError) as ctx:
                migrations.ensure_schema(con, dbp, target_version=1, migrations={})
            self.assertEqual(ctx.exception.payload["error"], "schema_too_new")

            # 5. View hash refresh applies updated view SQL without touching tables
            self.assertTrue(migrations.refresh_views_if_changed(con, views_sql=migrations.VIEWS_SQL + "\n-- view bump\n"))
            con.close()

            # 6. Doctor verifies integrity, FTS rebuild & backups
            doc = migrations.run_sink_doctor(dbp, blobs, rebuild_fts=True)
            self.assertTrue(doc["fts_rebuilt"])
            self.assertEqual(doc["integrity"], ["ok"])
            self.assertEqual(doc["messages_count"], doc["fts_count"])
            self.assertEqual(len(doc["backups"]), 1)

    def _cookie_store(self, td: str, name: str, rows: list[tuple[str, str]]) -> str:
        db_path = os.path.join(td, name)
        con = sqlite3.connect(db_path)
        con.execute("create table cookies (host_key text, name text, path text, encrypted_value blob)")
        con.executemany("insert into cookies values (?, ?, '/', X'763130')", rows)
        con.commit()
        con.close()
        return db_path

    def test_sso_probe_checks_the_login_host(self):
        with tempfile.TemporaryDirectory() as td:
            db = self._cookie_store(td, "hosts.db", [
                ("login.microsoftonline.com.example.org", "ESTSAUTH"),
                ("otherlogin.microsoftonline.com", "ESTSAUTHPERSISTENT"),
            ])
            self.assertEqual(auth._count_sign_in_cookies(db), (0, 0))
            domain_db = self._cookie_store(td, "domain.db", [(".login.microsoftonline.com", "ESTSAUTH")])
            self.assertEqual(auth._count_sign_in_cookies(domain_db), (0, 1))

    def test_15_cookie_source_auto_falls_back_to_lone_store_with_sso_cookie(self):
        self.addCleanup(config.STATE.reset_from_env)
        # The Teams web app can drop its authtoken cookies while the Entra ID SSO cookie still refreshes tokens.
        with tempfile.TemporaryDirectory() as td:
            teams_db = self._cookie_store(td, "teams.db", [(".asyncgw.teams.microsoft.com", "authtoken_asm")])
            sso_db = self._cookie_store(td, "sso.db", [("login.microsoftonline.com", "ESTSAUTHPERSISTENT"), ("x.example", "other")])
            sso2_db = self._cookie_store(td, "sso2.db", [("login.microsoftonline.com", "ESTSAUTH")])
            plain_db = self._cookie_store(td, "plain.db", [("y.example", "other")])
            broken_db = os.path.join(td, "broken.db")
            Path(broken_db).write_bytes(b"not a sqlite file")

            def resolve(sources):
                config.STATE.cookie_source_mode = "auto"
                config.STATE.active_source = None
                with mock.patch.object(auth, "COOKIE_SOURCES", sources):
                    return auth.resolve_cookie_source(force_rescan=True)

            with mock.patch.object(auth, "keychain_secret") as kc_mock, \
                 mock.patch.dict(os.environ, {"TEAMS_COOKIE_DB": ""}, clear=False):
                # A Teams app cookie wins wherever it sits in the list; unreadable or unrelated stores never do.
                picked = resolve([("sso-src", sso_db, "S"), ("plain-src", plain_db, "P"), ("broken-src", broken_db, "B"), ("teams-src", teams_db, "T")])
                self.assertEqual(picked, ("teams-src", teams_db, "T"))
                # One readable store holding the SSO cookie is the signed-in one.
                self.assertEqual(resolve([("broken-src", broken_db, "B"), ("plain-src", plain_db, "P"), ("sso-src", sso_db, "S")]), ("sso-src", sso_db, "S"))
                # No Microsoft sign-in anywhere: nothing is guessed.
                with self.assertRaises(config.CliError) as ctx:
                    resolve([("plain-src", plain_db, "P"), ("broken-src", broken_db, "B")])
                self.assertEqual((ctx.exception.payload["error"], ctx.exception.payload["sources_checked"]), ("no_teams", ["plain-src", "broken-src"]))
                # Two such stores: the choice belongs to the caller, who is told which ones.
                with self.assertRaises(config.CliError) as ctx:
                    resolve([("sso-a", sso_db, "S"), ("sso-b", sso2_db, "S")])
                self.assertEqual((ctx.exception.payload["error"], ctx.exception.payload["sso_cookie_stores"]), ("no_teams", ["sso-a", "sso-b"]))
                # Naming one source keeps choosing the store whatever cookies it holds.
                with mock.patch.object(auth, "COOKIE_SOURCES", [("plain-src", plain_db, "P")]):
                    config.STATE.cookie_source_mode = "plain-src"
                    config.STATE.active_source = None
                    self.assertEqual(auth.resolve_cookie_source(force_rescan=True), ("plain-src", plain_db, "P"))
                kc_mock.assert_not_called()


@unittest.skipUnless(os.environ.get("MS_TEAMS_LIVE_TEST") == "1", "Set MS_TEAMS_LIVE_TEST=1 for live read-only smoke tests")
class TestMsTeamsLiveSmoke(unittest.TestCase):
    def _run(self, *args):
        proc = subprocess.run([str(INSTALLED_BIN), *args], capture_output=True, text=True, timeout=35)
        self.assertEqual(proc.returncode, 0, msg=f"cmd={args} rc={proc.returncode} stdout={proc.stdout} stderr={proc.stderr}")
        return proc.stdout

    def test_live_01_whoami_and_health(self):
        data = json.loads(self._run("whoami"))
        self.assertIn("upn", data)
        self.assertGreater(data["expires_in_min"], 0)
        self.assertIsNotNone(data.get("sso_expires_in_days"))

    def test_live_02_inbox_chats_and_send_dry_run(self):
        inbox = json.loads(self._run("inbox", "--limit", "5", "--mentions", "3", "--days", "1"))
        self.assertIn("unread_chats", inbox)
        chats = json.loads(self._run("chats", "--limit", "3"))
        chat_id = chats["chats"][0]["id"]
        self.assertEqual(json.loads(self._run("chat-info", "--chat", chat_id))["chat"], chat_id)
        self.assertIn("messages", json.loads(self._run("history", "--chat", chat_id, "--since", "7d", "--limit", "3")))
        self.assertTrue(json.loads(self._run("send", "--chat", chat_id, "--text", "dry", "--dry-run"))["ok"])

    def test_live_03_calendar_and_sink(self):
        self.assertIn("meetings", json.loads(self._run("calendar", "--today")))
        self.assertTrue(json.loads(self._run("sink", "status"))["exists"])
        self.assertIn("rows", json.loads(self._run("sink", "query", "SELECT * FROM v_daily_activity LIMIT 3")))

    def test_live_04_headless_refresh(self):
        res = json.loads(self._run("refresh", "--method", "headless"))
        self.assertTrue(res["ok"])
        self.assertGreater(res["chat_expires_in_min"], 0)


if __name__ == "__main__":
    unittest.main()
