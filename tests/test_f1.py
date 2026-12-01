import asyncio
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
from bot import handle_event
from commands import LiveCommands
from commands import normalize_command
from f1 import Calendar, Reminders, ReminderStore, parse_calendar


def sample():
    return {"MRData": {"total": "1", "RaceTable": {"Races": [{
        "season": "2026", "round": "24", "raceName": "Example Grand Prix",
        "date": "2026-12-06", "time": "13:00:00Z",
        "FirstPractice": {"date": "2026-12-04", "time": "09:30:00Z"},
        "SprintQualifying": {"date": "2026-12-04", "time": "13:00:00Z"},
        "SprintShootout": {"date": "2026-12-04", "time": "13:00:00Z"},
        "Sprint": {"date": "2026-12-05", "time": "10:00:00Z"},
        "Qualifying": {"date": "2026-12-05", "time": "14:00:00Z"},
        "ThirdPractice": {"date": "2026-12-05"},
    }]}}}


class F1Tests(unittest.TestCase):
    def test_english_and_chinese_commands(self):
        for value, expected in (("/LIVE", "/live"), ("/开播", "/live"),
                                ("/直播", "/直播"), ("/直播状态", "/status"),
                                ("/播放地址", "/play"), ("/赛程", "/schedule")):
            self.assertEqual(normalize_command(value), expected)

    def test_parse_and_local_time(self):
        sessions = parse_calendar(sample(), 2026)
        self.assertEqual([s.kind for s in sessions],
                         ["fp1", "sprint_qualifying", "sprint", "qualifying", "race"])
        self.assertEqual(sessions[0].local_time(), "12-04 17:30")

    def test_schedule_is_readable_by_target_group_members_only(self):
        async def run():
            api = Mock()
            api.post_group_message = AsyncMock()
            calendar = AsyncMock()
            calendar.describe.return_value = "赛程测试"
            commands = LiveCommands(Mock(), "admin", "member", "target")
            for group in ("wrong", "target"):
                await handle_event(api, commands, "GROUP_AT_MESSAGE_CREATE", {
                    "id": "msg", "content": "@bot /schedule", "group_openid": group,
                    "author": {"member_openid": "ordinary-member"},
                }, calendar)
            calendar.describe.assert_awaited_once_with("/schedule")
            api.post_group_message.assert_awaited_once()
            self.assertEqual(api.post_group_message.call_args.args[0], "target")
        asyncio.run(run())

    def test_calendar_query_and_cache(self):
        requests = []
        async def run():
            def respond(request):
                requests.append(request)
                return httpx.Response(200, json=sample())
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                calendar = Calendar(client)
                now = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)
                schedule = await calendar.describe("/schedule", now)
                next_session = await calendar.describe("/next", now)
                self.assertIn("FP1：12-04 17:30", schedule)
                self.assertIn("正赛：12-06 21:00", schedule)
                self.assertIn("还有 0 小时 30 分钟", next_session)
        asyncio.run(run())
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].url.path, "/ergast/f1/2026.json")

    def test_reminder_survives_restart_and_does_not_send_after_start(self):
        async def run(path):
            sessions = parse_calendar(sample(), 2026)
            calendar = AsyncMock()
            calendar.upcoming.return_value = sessions
            send = AsyncMock(return_value=True)
            due = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)
            before = datetime(2026, 12, 4, 8, 59, tzinfo=timezone.utc)
            after = datetime(2026, 12, 4, 9, 31, tzinfo=timezone.utc)
            first = Reminders(calendar, ReminderStore(path), "test-group", (30,), send)
            await first.tick(before)
            self.assertEqual(send.await_count, 0)
            await first.tick(due)
            self.assertEqual(send.await_count, 1)
            self.assertIn("FP1", send.call_args.args[0])
            self.assertIn("30 分钟", send.call_args.args[0])
            second = Reminders(calendar, ReminderStore(path), "test-group", (30,), send)
            await second.tick(due)
            await second.tick(after)
            self.assertEqual(send.await_count, 1)
        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(run(Path(tmp) / "f1.db"))

    def test_failed_send_is_not_retried(self):
        async def run(path):
            calendar = AsyncMock()
            calendar.upcoming.return_value = parse_calendar(sample(), 2026)
            send = AsyncMock(return_value=False)
            now = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)
            reminders = Reminders(calendar, ReminderStore(path), "test-group", (30,), send)
            with self.assertLogs("qq-live-bot.f1", level="WARNING"):
                await reminders.tick(now)
            await reminders.tick(now)
            self.assertEqual(send.await_count, 1)
        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(run(Path(tmp) / "f1.db"))
