"""F1 calendar and persistent, opt-in-by-configuration group reminders."""
import asyncio
import logging
import math
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


log = logging.getLogger("qq-live-bot.f1")
BEIJING = ZoneInfo("Asia/Shanghai")
CALENDAR_URL = "https://api.jolpi.ca/ergast/f1/{year}.json"
SESSION_FIELDS = (
    ("FirstPractice", "fp1", "FP1"),
    ("SecondPractice", "fp2", "FP2"),
    ("ThirdPractice", "fp3", "FP3"),
    ("SprintQualifying", "sprint_qualifying", "冲刺排位赛"),
    ("SprintShootout", "sprint_qualifying", "冲刺排位赛"),
    ("Sprint", "sprint", "冲刺赛"),
    ("Qualifying", "qualifying", "排位赛"),
    (None, "race", "正赛"),
)


@dataclass(frozen=True)
class Session:
    season: int
    round: int
    race: str
    kind: str
    label: str
    start: datetime

    @property
    def weekend(self):
        return self.season, self.round

    def local_time(self):
        return self.start.astimezone(BEIJING).strftime("%m-%d %H:%M")


def parse_calendar(payload, year):
    data = payload["MRData"]
    races = data["RaceTable"]["Races"]
    if not isinstance(races, list) or int(data.get("total", len(races))) > len(races):
        raise ValueError("Incomplete F1 calendar")
    sessions = []
    for race in races:
        season, round_number = int(race["season"]), int(race["round"])
        if season != year:
            raise ValueError("Unexpected F1 calendar season")
        seen = set()
        for field, kind, label in SESSION_FIELDS:
            if kind in seen:
                continue
            record = race if field is None else race.get(field)
            if not isinstance(record, dict) or not record.get("date") or not record.get("time"):
                continue
            try:
                start = datetime.fromisoformat(
                    (record["date"] + "T" + record["time"]).replace("Z", "+00:00"))
                if start.tzinfo is None:
                    continue
            except (TypeError, ValueError):
                continue
            sessions.append(Session(season, round_number, str(race["raceName"]),
                                    kind, label, start.astimezone(timezone.utc)))
            seen.add(kind)
    return sorted(sessions, key=lambda session: session.start)


class Calendar:
    def __init__(self, client):
        self.client = client
        self.cache = {}
        self.last_attempt = {}
        self.lock = asyncio.Lock()

    async def year(self, year):
        async with self.lock:
            now = time.monotonic()
            saved = self.cache.get(year)
            if saved and now - saved[0] < 900:
                return saved[1]
            if year in self.last_attempt and now - self.last_attempt[year] < 60:
                if saved and now - saved[0] < 3600:
                    return saved[1]
                raise RuntimeError("F1 calendar temporarily unavailable")
            self.last_attempt[year] = now
            try:
                response = await self.client.get(CALENDAR_URL.format(year=year),
                                                 params={"limit": 100})
                response.raise_for_status()
                sessions = parse_calendar(response.json(), year)
                self.cache[year] = (now, sessions)
                return sessions
            except Exception as exc:
                log.warning("F1 calendar fetch failed: %s", type(exc).__name__)
                if saved and now - saved[0] < 3600:
                    return saved[1]
                raise RuntimeError("F1 calendar unavailable") from None

    async def upcoming(self, now):
        sessions = await self.year(now.astimezone(BEIJING).year)
        if any(s.start >= now for s in sessions):
            return sessions
        return await self.year(now.astimezone(BEIJING).year + 1)

    async def describe(self, command, now=None):
        now = now or datetime.now(timezone.utc)
        try:
            sessions = await self.upcoming(now)
        except Exception:
            return "F1 赛程暂时无法获取，请稍后重试。"
        following = [s for s in sessions if s.start >= now]
        if not following:
            return "暂无已公布具体开赛时间的 F1 赛程。"
        next_session = following[0]
        if command == "/next":
            seconds = max(0, int((next_session.start - now).total_seconds()))
            hours, minutes = divmod(seconds // 60, 60)
            return (f"🏎 F1 下一节比赛\n{next_session.race} · {next_session.label}\n"
                    f"北京时间：{next_session.local_time()}\n"
                    f"还有 {hours} 小时 {minutes} 分钟")
        lines = [f"🏎 F1 第 {next_session.round} 站 · {next_session.race}",
                 "北京时间"]
        for session in sessions:
            if session.weekend == next_session.weekend:
                suffix = "（已开始）" if session.start < now else ""
                lines.append(f"{session.label}：{session.local_time()}{suffix}")
        return "\n".join(lines)


class ReminderStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS f1_reminder (
                target TEXT NOT NULL, season INTEGER NOT NULL, round INTEGER NOT NULL,
                kind TEXT NOT NULL, lead INTEGER NOT NULL, attempted_at INTEGER NOT NULL,
                PRIMARY KEY (target, season, round, kind, lead)
            )""")

    def claim(self, target, session, lead, now):
        # Commit before sending: reconnect/restart never repeats an attempted
        # proactive message whose delivery may already have succeeded.
        with closing(sqlite3.connect(self.path)) as db, db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO f1_reminder VALUES (?, ?, ?, ?, ?, ?)",
                (target, session.season, session.round, session.kind, lead, int(now.timestamp())),
            )
            return cursor.rowcount == 1


def reminder_settings():
    enabled = os.getenv("F1_REMINDERS_ENABLED", "true").strip().lower()
    if enabled not in ("true", "1", "yes", "on"):
        return ()
    offsets = tuple(sorted({int(x.strip()) for x in
                            os.getenv("F1_REMINDER_MINUTES", "30").split(",")}))
    if not offsets or len(offsets) > 3 or not all(1 <= x <= 1440 for x in offsets):
        raise ValueError("Invalid F1_REMINDER_MINUTES")
    return offsets


class Reminders:
    def __init__(self, calendar, store, target, offsets, send):
        self.calendar = calendar
        self.store = store
        self.target = target
        self.offsets = offsets
        self.send = send

    async def tick(self, now=None):
        if not self.target or not self.offsets:
            return
        now = now or datetime.now(timezone.utc)
        sessions = await self.calendar.upcoming(now)
        for session in sessions:
            remaining = (session.start - now).total_seconds()
            due = [lead for lead in self.offsets if 0 < remaining <= lead * 60]
            if not due:
                continue
            lead = min(due)
            if not self.store.claim(self.target, session, lead, now):
                continue
            minutes = max(1, math.ceil(remaining / 60))
            message = (f"🏎 F1 赛程提醒\n{session.race} · {session.label}\n"
                       f"北京时间：{session.local_time()}\n距离开始约 {minutes} 分钟")
            if not await self.send(message):
                log.warning("F1 reminder delivery not confirmed (no automatic duplicate)")

    async def run(self, stop):
        while not stop.is_set():
            try:
                await self.tick()
            except Exception as exc:
                log.warning("F1 reminder check failed: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(stop.wait(), timeout=30)
            except TimeoutError:
                pass
