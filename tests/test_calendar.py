"""Calendar output: local times, all-day dates, and naive --start/--end as local wall time."""

from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from time_standard import pin_tz, violations

from ms_teams import cli, commands, config, formatting, session

# Guard the import order: time_standard imports ms_teams too, so a wrong sys.path would silently test the installed package.
assert Path(session.__file__).resolve().parent == Path(__file__).resolve().parents[1] / "src" / "ms_teams", session.__file__

SHANGHAI = timezone(timedelta(hours=8))


class CalendarTest(unittest.TestCase):
    def setUp(self):
        pin_tz(self)
        config.STATE.reset_from_env()
        self.addCleanup(config.STATE.reset_from_env)

    @staticmethod
    def item(**overrides) -> dict:
        return {
            "objectId": "AAMk", "subject": "CIH Townhall",
            "startTime": "2026-12-21T08:30:00+00:00", "endTime": "2026-12-21T10:00:00+00:00",
            "eventTimeZone": "ChinaSt", "organizerName": "CIH Communication", "isAllDayEvent": False,
            "isOnlineMeeting": False, "isCancelled": False, "location": "12F Forum",
            "joinOnlineMeetingUrl": None, "skypeTeamsMeetingUrl": None, **overrides,
        }

    @staticmethod
    def all_day(**overrides) -> dict:
        return CalendarTest.item(**{
            "startTime": "2026-12-21T00:00:00+00:00", "endTime": "2026-12-22T00:00:00+00:00",
            "eventTimeZone": "Utc", "isAllDayEvent": True, **overrides,
        })

    def emitted(self, payload):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out), self.assertRaises(SystemExit):
            formatting.emit(payload)
        return out.getvalue()

    def calendar(self, *argv):
        """Run cmd_calendar offline; return the window sent upstream and the JSON output."""
        fetch = MagicMock(return_value=([], 0))
        fake_session = MagicMock()
        fake_session.account = {"upn": "me"}
        out = io.StringIO()
        with (
            patch.object(commands, "load_accounts", return_value=[fake_session.account]),
            patch.object(commands, "current_session", return_value=fake_session),
            patch.object(commands, "fetch_calendar_meetings", fetch),
            redirect_stdout(out),
            redirect_stderr(out),
            self.assertRaises(SystemExit),
        ):
            commands.cmd_calendar(cli.build_parser().parse_args(["calendar", *argv]))
        return fetch.call_args.args[1:3], json.loads(out.getvalue())

    def test_timed_event_is_local(self):
        meeting = session.calendar_meeting(self.item())
        self.assertEqual(
            (meeting["start"], meeting["end"], meeting["is_all_day"]),
            ("2026-12-21T16:30:00+08:00", "2026-12-21T18:00:00+08:00", False),
        )
        for gone in ("startTime", "endTime", "eventTimeZone"):
            self.assertNotIn(gone, meeting)
        self.assertEqual((meeting["location"], meeting["organizerName"]), ("12F Forum", "CIH Communication"))

    def test_all_day_events_carry_inclusive_dates(self):
        one_day = session.calendar_meeting(self.all_day(subject="迎新活动"))
        leave = session.calendar_meeting(self.all_day(subject="Ken on Leave", endTime="2027-01-04T00:00:00+00:00"))
        self.assertEqual((one_day["start"], one_day["end"], one_day["is_all_day"]), ("2026-12-21", "2026-12-21", True))
        self.assertEqual((leave["start"], leave["end"], leave["is_all_day"]), ("2026-12-21", "2027-01-03", True))

    def test_unparsable_time_keeps_the_upstream_value(self):
        meeting = session.calendar_meeting(self.item(startTime="sometime", endTime=""))
        self.assertEqual((meeting["start"], meeting["end"], meeting["is_all_day"]), ("sometime", "", False))

    def test_fetch_shapes_every_item(self):
        fake = MagicMock()
        fake.get.return_value = {"value": [self.all_day(subject="迎新活动"), self.item()], "count": 2}
        start = datetime(2026, 12, 21, tzinfo=SHANGHAI)
        meetings, count = session.fetch_calendar_meetings(fake, start, start + timedelta(days=1))
        self.assertEqual(count, 2)
        self.assertEqual([m["start"] for m in meetings], ["2026-12-21", "2026-12-21T16:30:00+08:00"])
        url = fake.get.call_args.args[0]
        self.assertIn("/v2.1/me/calendars/calendarView?", url)
        self.assertIn("startDate=2026-12-21T00%3A00%3A00%2B08%3A00", url)

    def test_naive_window_is_local_wall_time(self):
        (start, end), _ = self.calendar("--start", "2026-12-21", "--end", "2026-12-22")
        self.assertEqual((start.isoformat(), end.isoformat()), ("2026-12-21T00:00:00+08:00", "2026-12-22T00:00:00+08:00"))

    def test_date_window_matches_the_quick_window(self):
        today = datetime.now().astimezone().date()
        (explicit, _), _ = self.calendar("--start", today.isoformat(), "--end", (today + timedelta(days=1)).isoformat())
        (quick, _), _ = self.calendar("--today")
        self.assertEqual(explicit.astimezone(timezone.utc), quick.astimezone(timezone.utc))

    def test_explicit_offset_window_is_kept(self):
        (start, end), _ = self.calendar("--start", "2026-12-21T09:00:00+08:00", "--end", "2026-12-21T10:00:00Z")
        self.assertEqual(start.isoformat(), "2026-12-21T09:00:00+08:00")
        self.assertEqual(end.isoformat(), "2026-12-21T10:00:00+00:00")

    @staticmethod
    def frozen_at(moment: datetime):
        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return moment.astimezone(tz) if tz else moment.astimezone().replace(tzinfo=None)

        return Frozen

    def test_windows_stay_on_their_calendar_day_across_dst(self):
        pin_tz(self, "America/New_York")
        # 07:00 in New York on the morning the clocks spring forward: midnight a day later is EDT, not EST.
        with patch.object(commands, "datetime", self.frozen_at(datetime(2026, 3, 8, 12, 0, tzinfo=timezone.utc))):
            (tomorrow, day_after), _ = self.calendar("--tomorrow")
            (start, end), _ = self.calendar("--start", "2026-03-09T09:00", "--end", "2026-12-09T10:00")
        self.assertEqual((tomorrow.isoformat(), day_after.isoformat()), ("2026-03-09T00:00:00-04:00", "2026-03-10T00:00:00-04:00"))
        # A naive time takes the offset of its own date, here EST in December.
        self.assertEqual((start.isoformat(), end.isoformat()), ("2026-03-09T09:00:00-04:00", "2026-12-09T10:00:00-05:00"))
        # The morning after falling back: midnight of that day was still EDT.
        with patch.object(commands, "datetime", self.frozen_at(datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc))):
            (today, _), _ = self.calendar("--today")
        self.assertEqual(today.isoformat(), "2026-11-01T00:00:00-04:00")

    def test_all_day_flag_accepts_the_usual_truthy_spellings(self):
        for flag in (True, "true", "True", 1):
            with self.subTest(flag=flag):
                meeting = session.calendar_meeting(self.all_day(isAllDayEvent=flag))
                self.assertEqual((meeting["is_all_day"], meeting["start"], meeting["end"]), (True, "2026-12-21", "2026-12-21"))
        self.assertFalse(session.calendar_meeting(self.all_day(isAllDayEvent="false"))["is_all_day"])

    def test_a_meeting_without_times_says_so(self):
        self.assertEqual(formatting.format_text_output({"meetings": [{"subject": "TBD", "start": None, "end": ""}]}).splitlines(), ["[no time] TBD ()"])

    def test_json_output_follows_the_standard(self):
        out = json.loads(self.emitted({
            "account": "me", "start": "2026-12-20T16:00:00+00:00", "end": "2026-12-21T16:00:00+00:00",
            "meetings": [session.calendar_meeting(self.item()), session.calendar_meeting(self.all_day())],
            "count": 2, "offset": 0,
        }))
        self.assertEqual(violations(out), [])
        self.assertEqual((out["start"], out["end"]), ("2026-12-21T00:00:00+08:00", "2026-12-22T00:00:00+08:00"))

    def test_text_output_shows_local_time(self):
        meetings = [
            session.calendar_meeting(self.all_day(subject="迎新活动")),
            session.calendar_meeting(self.all_day(subject="Ken on Leave", endTime="2027-01-04T00:00:00+00:00")),
            session.calendar_meeting(self.item()),
            session.calendar_meeting(self.item(
                subject="Late sync", startTime="2026-12-21T15:30:00+00:00", endTime="2026-12-21T16:30:00+00:00",
            )),
        ]
        self.assertEqual(
            formatting.format_text_output({"meetings": meetings}).splitlines(),
            [
                "[all-day 2026-12-21] 迎新活动 (CIH Communication)",
                "[all-day 2026-12-21 -> 2027-01-03] Ken on Leave (CIH Communication)",
                "[2026-12-21 16:30 -> 18:00 +08:00] CIH Townhall (CIH Communication)",
                "[2026-12-21 23:30 -> 2026-12-22 00:30 +08:00] Late sync (CIH Communication)",
            ],
        )
        config.STATE.output_mode = "text"
        self.assertEqual(
            self.emitted({"meetings": meetings[2:3]}).splitlines(),
            ["[2026-12-21 16:30 -> 18:00 +08:00] CIH Townhall (CIH Communication)"],
        )

    def test_inbox_text_shows_local_time(self):
        inbox = {
            "account": "me", "unread_chats": [], "mentions": [], "errors": [],
            "meetings": [session.calendar_meeting(self.item()), session.calendar_meeting(self.all_day(subject="迎新活动"))],
        }
        lines = formatting.format_text_output(inbox).splitlines()
        self.assertIn("  [2026-12-21 16:30 -> 18:00 +08:00] CIH Townhall (CIH Communication)", lines)
        self.assertIn("  [all-day 2026-12-21] 迎新活动 (CIH Communication)", lines)


if __name__ == "__main__":
    unittest.main()
