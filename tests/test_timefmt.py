"""Output time standard: ms_teams.timefmt unit tests and a CLI-wide conformance pass."""

from __future__ import annotations

import copy
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from time_standard import LOCAL, output_violations, pin_tz, text_violations, violations

from ms_teams import auth, cli, config, formatting, session, sink, timefmt

# Guard the import order: time_standard imports ms_teams too, so a wrong sys.path would silently test the installed package.
assert Path(timefmt.__file__).resolve().parent == Path(__file__).resolve().parents[1] / "src" / "ms_teams", timefmt.__file__

UTC = timezone.utc
STAMP = datetime(2026, 12, 21, 8, 30, tzinfo=UTC)  # 16:30 in Asia/Shanghai
STAMP_MS = int(STAMP.timestamp() * 1000)
LOCAL_STAMP = "2026-12-21T16:30:00+08:00"
CONFORMANCE_COMMANDS = [
    ("messages", "--limit", "5"),
    ("messages", "--limit", "5", "--fields", "at,title,sender"),
    ("mentions", "--limit", "5"),
    ("pending", "--limit", "5"),
    ("search", "OKR", "--limit", "5"),
    ("stats",),
    ("stats", "--by", "day"),
    ("today",),
    ("preferences",),
    ("activity", "--since", "7d"),
    ("events", "--since-cursor", "0", "--limit", "5"),
    ("sink", "recent", "--limit", "5"),
    ("sink", "recent", "--compact", "--limit", "5"),
    ("sink", "search", "OKR", "--limit", "5"),
    ("sink", "stats", "--engine", "sqlite"),
    ("sink", "stats", "--by", "chat", "--engine", "sqlite"),
    ("sink", "stats", "--by", "person", "--engine", "sqlite"),
    ("sink", "stats", "--by", "folder", "--engine", "sqlite"),
    ("sink", "stats", "--by", "day", "--engine", "sqlite"),
    ("sink", "query", "SELECT message_id, sent_at, sent_ts_ms FROM messages LIMIT 5", "--engine", "sqlite"),
    ("sink", "status",),
    ("sink", "cadence", "--days", "7"),
]


class TimefmtTest(unittest.TestCase):
    def setUp(self):
        pin_tz(self)

    def test_parse_instant_accepts_every_form(self):
        for value in (
            "2026-12-21T08:30:00+00:00", "2026-12-21T08:30:00Z", "2026-12-21T08:30:00.0000000Z",
            "2026-12-21 08:30:00", "2026-12-21T08:30", "2026-12-21T16:30:00+08:00", "2026-12-21T16:30:00+0800",
            datetime(2026, 12, 21, 8, 30), STAMP_MS, int(STAMP.timestamp()),
            datetime(2026, 12, 21, 16, 30, tzinfo=timezone(timedelta(hours=8))),
        ):
            with self.subTest(value=value):
                self.assertEqual(timefmt.parse_instant(value), STAMP)

    def test_parse_instant_rejects_non_instants(self):
        for value in (
            None, "", "7d", "today", "2026-12-21", "48:notes", True, 0, 86399, 10**15, 1.5,
            "2026-13-45T00:00:00Z", "2026-12-21T08:30:00+25:00", "meeting at 2026-12-21T08:30:00Z",
        ):
            with self.subTest(value=value):
                self.assertIsNone(timefmt.parse_instant(value))

    def test_local_and_utc_forms_drop_sub_seconds(self):
        self.assertEqual(timefmt.local_iso("2026-12-21T08:30:00.242Z"), LOCAL_STAMP)
        self.assertEqual(timefmt.local_iso(STAMP_MS), LOCAL_STAMP)
        self.assertEqual(timefmt.local_iso(STAMP), LOCAL_STAMP)
        self.assertEqual(timefmt.utc_iso("2026-12-21T16:30:00.242+08:00"), "2026-12-21T08:30:00Z")
        self.assertEqual(timefmt.utc_iso("2026-12-21 08:30:00"), "2026-12-21T08:30:00Z")
        self.assertIsNone(timefmt.local_iso("2026-12-21"))
        self.assertIsNone(timefmt.utc_iso("7d"))

    def test_normalize_default_utc_and_untouched_keys(self):
        raw = {
            "last_poll": {"started_at": "2026-12-21T08:00:00Z", "status": "ok"},
            "rows": [{"sent_at": "2026-12-21T08:30:00.242Z", "last_at": STAMP_MS, "id": str(STAMP_MS)}],
            "since": "2026-12-21T00:00:00+00:00",
            "cutoff_utc": "2026-12-21 00:00:00", "day_utc": "2026-12-21", "end_epoch": int(STAMP.timestamp()),
            "offset": 0, "start": 0, "poll_age_sec": 12, "next_cursor": "abc.123",
            "when": STAMP, "text": "see you 2026-12-21 08:30:00",
        }
        untouched = copy.deepcopy(raw)
        out = timefmt.normalize(raw)
        self.assertEqual(raw, untouched)
        self.assertEqual(out["last_poll"], {"started_at": "2026-12-21T16:00:00+08:00", "status": "ok"})
        self.assertEqual(
            out["rows"], [{"sent_at": LOCAL_STAMP, "last_at": LOCAL_STAMP, "id": str(STAMP_MS)}]
        )
        self.assertEqual(out["since"], "2026-12-21T08:00:00+08:00")
        self.assertEqual(out["cutoff_utc"], "2026-12-21T00:00:00Z")
        self.assertEqual(out["when"], LOCAL_STAMP)
        for key in ("day_utc", "end_epoch", "offset", "start", "poll_age_sec", "next_cursor", "text"):
            with self.subTest(key=key):
                self.assertEqual(out[key], raw[key])

    def test_normalize_leaves_relative_echoes_and_tuples(self):
        self.assertEqual(timefmt.normalize({"since": "7d", "until": ""}), {"since": "7d", "until": ""})
        # List members share their key; a bare list has no key, so only datetimes convert.
        self.assertEqual(timefmt.normalize({"first_poll": (STAMP_MS, STAMP)}), {"first_poll": [LOCAL_STAMP, LOCAL_STAMP]})
        self.assertEqual(timefmt.normalize((STAMP_MS, STAMP)), [STAMP_MS, LOCAL_STAMP])

    def test_normalize_compact_rows_by_column_name(self):
        compact = {
            "columns": ["chat_index", "id", "sent_at", "sender"],
            "rows": [[0, "1", "2026-12-21T08:30:00.242Z", "Alice"], {"sent_at": "2026-12-21T08:30:00.242Z"}],
            "chats": [["c", "t"]],
        }
        out = timefmt.normalize(compact)
        self.assertEqual(
            out["rows"],
            [[0, "1", LOCAL_STAMP, "Alice"], {"sent_at": LOCAL_STAMP}],
        )
        self.assertEqual(compact["rows"][0][2], "2026-12-21T08:30:00.242Z")

    def test_normalize_is_a_no_op_on_standard_payloads(self):
        standard = {"last_poll": {"started_at": LOCAL_STAMP}, "since": "7d", "day_utc": "2026-12-21"}
        self.assertEqual(timefmt.normalize(standard), standard)

    def test_conformance_check_catches_each_legacy_form(self):
        cases = {
            "$.sent_at": {"sent_at": "2026-12-21T08:30:00.242Z"},
            "$.at": {"at": "2026-12-21T16:30:00.242000+08:00"},
            "$.last_at": {"last_at": STAMP_MS},
            "$.observed_utc": {"observed_utc": "2026-12-21 08:30:00"},
            "$.last_poll.started_at": {"last_poll": {"started_at": "2026-12-21T08:00:00Z"}},
            "$.startTime": {"startTime": "2026-12-21T08:30:00+00:00"},
            "$.rows[0][2]": {"columns": ["id", "x", "sent_at"], "rows": [["1", 0, "2026-12-21T08:30:00Z"]]},
            "$.cutoff_utc": {"cutoff_utc": "2026-12-21 00:00:00"},
            "$.as_of_utc": {"as_of_utc": int(STAMP.timestamp())},
            "$.seen_at": {"seen_at": "2026-12-21"},
            "$.last_seen": {"last_seen": "2026-12-21T08:30:00+00:00"},
        }
        for path, payload in cases.items():
            with self.subTest(path=path):
                found = violations(payload)
                self.assertTrue(found, path)
                self.assertTrue(all(problem.startswith(path + ":") for problem in found))
        self.assertEqual(
            violations({
                "sent_at": LOCAL_STAMP, "day_utc": "2026-12-21", "since": "7d", "end_epoch": int(STAMP.timestamp()),
                "start": "2026-12-21", "end": "2026-12-22", "day": "2026-12-21", "offset": 0, "last_message_id": "1797783946851",
            }),
            [],
        )

    def test_the_check_reads_text_output_too(self):
        clean = "Last run #443 at 2026-12-21T00:55:33+08:00\n  [2026-12-21 16:30 -> 18:00 +08:00] Townhall\n  [all-day 2026-12-21 -> 2027-01-03] Leave\n"
        self.assertEqual(text_violations(clean), [])
        self.assertEqual(len(text_violations("Last run at 2026-12-20T16:55:33Z\n")), 1)
        self.assertEqual(len(text_violations("Last run at 2026-12-21 00:55:33\n")), 1)
        self.assertEqual(len(text_violations("Last run at 2026-12-21T00:55:33.242+08:00\n")), 1)
        self.assertEqual(output_violations(json.dumps({"since": "7d", "last_at": LOCAL_STAMP})), [])
        self.assertEqual(len(output_violations(json.dumps({"since": "2026-12-21T00:00:00Z"}))), 1)


class TimeStandardTest(unittest.TestCase):
    """Every offline command prints times in the standard form."""

    def setUp(self):
        pin_tz(self)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = os.path.join(temp.name, "fixture.db")
        self.con = sink.open_sink_db(self.path)
        self.addCleanup(self.con.close)
        self.con.executemany(
            "INSERT INTO chats(chat_id,title) VALUES (?,?)", [("c", "项目群"), ("d", "采购")]
        )
        poll = datetime.now(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
        # One run an hour back: cadence only looks at polls before the current 15-minute slot.
        earlier = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.con.executemany(
            "INSERT INTO sync_runs(started_at,finished_at,mode,status) VALUES (?,?,'scheduled','ok')",
            [(poll, poll), (earlier, earlier)],
        )
        base = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        self.con.executemany(
            """INSERT INTO messages(chat_id,message_id,sent_ts_ms,sent_at,text_readable,sender_name,
                    from_me,mentions_me,attachment_count,link_count,reply_to_id)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (
                    cid, str(i), stamp, teams_stamp(stamp), text, author, int(author == "me"),
                    mention, files, links, reply,
                )
                for i, (cid, days, text, author, mention, files, links, reply) in enumerate(
                    [
                        ("c", 1, "预算 100% OKR", "Alice", 1, 2, 1, ""),
                        ("c", 1, "OKR预算调整", "Alice", 1, 0, 1, ""),
                        ("c", 0, "已确认", "me", 0, 0, 0, "1"),
                        ("c", 0, "OKR 预算", "Alice", 0, 2, 0, ""),
                        ("d", 1, "预算", "Bob", 1, 4, 0, ""),
                        ("d", 1, "OKR", "Alice", 0, 1, 0, ""),
                    ],
                    1,
                )
                for stamp in [int((base - timedelta(days=days)).timestamp() * 1000) + 242]
            ],
        )
        self.con.commit()
        for p in (
            patch.object(sink, "SINK_DB_PATH", self.path),
            patch.object(auth, "load_accounts", side_effect=AssertionError("unexpected authentication")),
            patch("socket.socket.connect", side_effect=AssertionError("unexpected network")),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(config.STATE.reset_from_env)

    def invoke(self, *args, code=0):
        out = io.StringIO()
        with (
            redirect_stdout(out),
            redirect_stderr(out),
            self.assertRaises(SystemExit) as caught,
        ):
            cli.main(list(args))
        self.assertEqual(caught.exception.code, code, out.getvalue())
        return json.loads(out.getvalue())

    def emitted(self, payload):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out), self.assertRaises(SystemExit):
            formatting.emit(payload)
        return json.loads(out.getvalue())

    def text(self, *args):
        out = io.StringIO()
        with (
            redirect_stdout(out),
            redirect_stderr(out),
            self.assertRaises(SystemExit) as caught,
        ):
            cli.main([*args, "--output", "text"])
        self.assertEqual(caught.exception.code, 0, out.getvalue())
        return out.getvalue()

    def test_every_offline_command_follows_the_standard(self):
        for command in CONFORMANCE_COMMANDS:
            with self.subTest(command=" ".join(command)):
                self.assertEqual(violations(self.invoke(*command)), [])

    def test_every_offline_command_follows_the_standard_in_text_mode(self):
        for command in CONFORMANCE_COMMANDS:
            if "--compact" in command:
                continue  # compact reads are JSON-only by design
            with self.subTest(command=" ".join(command)):
                self.assertEqual(output_violations(self.text(*command)), [])

    def test_commands_with_legacy_shapes_actually_convert(self):
        def is_local(value):
            return bool(LOCAL.fullmatch(value))

        rows = self.invoke("today")["rows"]
        self.assertTrue(rows)
        self.assertTrue(all(is_local(row["sent_at"]) for row in rows))
        last_poll = self.invoke("today")["last_poll"]
        self.assertEqual((is_local(last_poll["started_at"]), is_local(last_poll["finished_at"])), (True, True))
        preferred = self.invoke("preferences")["rows"]
        self.assertTrue(preferred)
        self.assertTrue(all(isinstance(row["last_at"], str) and is_local(row["last_at"]) for row in preferred))
        events = self.invoke("events", "--since-cursor", "0", "--limit", "5")
        self.assertTrue(events["events"])
        self.assertNotIn("observed_utc", events["events"][0])
        self.assertTrue(is_local(events["events"][0]["observed_at"]))
        recent = self.invoke("sink", "recent", "--limit", "5")
        self.assertTrue(all(is_local(m["sent_at"]) for m in recent["messages"]))
        compact = self.invoke("sink", "recent", "--compact", "--limit", "5")
        at = compact["columns"].index("sent_at")
        self.assertTrue(all(is_local(row[at]) for row in compact["rows"]))
        detail = self.invoke("messages", "--limit", "5", "--fields", "at,title,sender")
        self.assertTrue(all(isinstance(row["at"], str) and is_local(row["at"]) for row in detail["rows"]))
        observed = self.invoke("sink", "cadence", "--days", "7")["observed"]
        self.assertEqual((is_local(observed["first_poll"]), is_local(observed["last_poll"])), (True, True))

    def test_live_message_shape_follows_the_standard(self):
        message = session.public_message({
            "id": "1", "conversationid": "c", "originalarrivaltime": "2026-12-21T08:30:00.242Z",
            "imdisplayname": "Alice", "messagetype": "Text", "content": "hello",
        })
        out = self.emitted({"chat": "c", "messages": [message], "next_cursor": None})
        self.assertEqual(out["messages"][0]["sent_at"], LOCAL_STAMP)
        self.assertEqual(violations(out), [])


def teams_stamp(epoch_ms: int) -> str:
    moment = datetime.fromtimestamp(epoch_ms // 1000, UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S") + f".{epoch_ms % 1000:03d}Z"


if __name__ == "__main__":
    unittest.main()
