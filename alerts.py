"""Store watches and detect newly available Hillman study slots."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

CAMPUS_TIME = ZoneInfo("America/New_York")
BOOKING_URL = "https://pitt.libcal.com/spaces?lid=917&gid=1558"
DURATIONS = (30, 60, 90, 120)


class SourceError(Exception):
    """The source could not supply a complete snapshot."""


@dataclass(frozen=True)
class Slot:
    start: datetime
    end: datetime


@dataclass(frozen=True)
class Room:
    id: str
    name: str
    capacity: int
    slots: tuple[Slot, ...]


class Source(Protocol):
    def rooms(self, day: date) -> tuple[Room, ...]: ...


@dataclass(frozen=True)
class Window:
    day: date
    start: datetime
    end: datetime
    group: int
    duration: int

    @classmethod
    def parse(cls, data: dict, now: datetime) -> Window:
        try:
            day = date.fromisoformat(data["day"])
            start_time = time.fromisoformat(data["start"])
            end_time = time.fromisoformat(data["end"])
            group = data["group"]
            duration = data["duration"]
        except (KeyError, TypeError, ValueError):
            raise ValueError(
                "Enter a date, start time, end time, and group size."
            ) from None

        if type(group) is not int or not 1 <= group <= 100:
            raise ValueError("Enter a group size from 1 to 100.")
        if type(duration) is not int or duration not in DURATIONS:
            raise ValueError("Choose a minimum booking length from the list.")

        today = now.astimezone(CAMPUS_TIME).date()
        if not today <= day <= today + timedelta(days=30):
            raise ValueError("Choose a date within the next 30 days.")
        start = campus_instant(day, start_time)
        end = campus_instant(day, end_time)
        if end - max(start, now) < timedelta(minutes=duration):
            raise ValueError(
                "The remaining time window must fit your minimum booking length."
            )
        return cls(day, start, end, group, duration)


def campus_instant(day: date, clock: time) -> datetime:
    if clock.tzinfo is not None or clock.second or clock.microsecond:
        raise ValueError("Enter a local Pittsburgh time to the nearest minute.")
    local = datetime.combine(day, clock, CAMPUS_TIME)
    instant = local.astimezone(UTC)
    if instant.astimezone(CAMPUS_TIME).replace(tzinfo=None) != local.replace(
        tzinfo=None
    ):
        raise ValueError("Choose a time outside the daylight saving time change.")
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        raise ValueError("Choose a time outside the daylight saving time change.")
    return instant


def starts_in_window(
    slots: tuple[Slot, ...], start: datetime, end: datetime, duration: timedelta
) -> Iterator[datetime]:
    # Merge contiguous slots while retaining the start times the provider advertised.
    runs: list[tuple[list[datetime], datetime]] = []
    for slot in sorted(slots, key=lambda item: item.start):
        if runs and slot.start <= runs[-1][1]:
            starts, covered_end = runs[-1]
            starts.append(slot.start)
            runs[-1] = starts, max(covered_end, slot.end)
        else:
            runs.append(([slot.start], slot.end))
    for starts, covered_end in runs:
        latest_start = min(end, covered_end) - duration
        yield from (
            candidate for candidate in starts if start <= candidate <= latest_start
        )


def matching_slots(
    window: Window, rooms: tuple[Room, ...], now: datetime
) -> dict[str, dict]:
    earliest = max(window.start, now)
    duration = timedelta(minutes=window.duration)
    matches = {}
    for room in rooms:
        if room.capacity < window.group:
            continue
        for start in starts_in_window(room.slots, earliest, window.end, duration):
            key = f"{room.id}/{start.isoformat()}"
            matches[key] = {
                "room": room.name,
                "capacity": room.capacity,
                "start": start.isoformat(),
                "end": (start + duration).isoformat(),
            }
    return matches


class AlertStore:
    def __init__(self, path: Path):
        self.path = path
        with self.connect() as database:
            database.execute("PRAGMA journal_mode = WAL")
            database.executescript("""
                CREATE TABLE IF NOT EXISTS watch (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    day TEXT NOT NULL,
                    start TEXT NOT NULL,
                    end TEXT NOT NULL,
                    group_size INTEGER NOT NULL,
                    duration INTEGER NOT NULL,
                    checked TEXT,
                    error TEXT,
                    matches TEXT NOT NULL DEFAULT '[]',
                    UNIQUE(day, start, end, group_size, duration)
                );
                CREATE TABLE IF NOT EXISTS alert (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    watch_id INTEGER NOT NULL REFERENCES watch(id) ON DELETE CASCADE,
                    created TEXT NOT NULL,
                    slots TEXT NOT NULL
                );
            """)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path)) as database:
            database.row_factory = sqlite3.Row
            database.execute("PRAGMA foreign_keys = ON")
            with database:
                yield database

    def add(self, window: Window) -> None:
        with self.connect() as database:
            database.execute(
                "INSERT OR IGNORE INTO watch (day, start, end, group_size, duration) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    window.day.isoformat(),
                    window.start.isoformat(),
                    window.end.isoformat(),
                    window.group,
                    window.duration,
                ),
            )

    def remove(self, watch_id: int) -> None:
        with self.connect() as database:
            database.execute("DELETE FROM watch WHERE id = ?", (watch_id,))

    def state(self) -> dict:
        with self.connect() as database:
            watches = [
                {
                    **dict(row),
                    "matches": len(json.loads(row["matches"])),
                }
                for row in database.execute("SELECT * FROM watch ORDER BY start")
            ]
            alerts = [
                {
                    **dict(row),
                    "slots": json.loads(row["slots"]),
                }
                for row in database.execute(
                    "SELECT * FROM alert ORDER BY id DESC LIMIT 50"
                )
            ]
        return {"watches": watches, "alerts": alerts}

    def active(self, now: datetime) -> dict[date, list[tuple[int, Window]]]:
        by_day = defaultdict(list)
        with self.connect() as database:
            rows = database.execute(
                "SELECT * FROM watch WHERE end > ?", (now.isoformat(),)
            )
            for row in rows:
                window = Window(
                    date.fromisoformat(row["day"]),
                    datetime.fromisoformat(row["start"]),
                    datetime.fromisoformat(row["end"]),
                    row["group_size"],
                    row["duration"],
                )
                by_day[window.day].append((row["id"], window))
        return by_day

    def record(
        self, watch_id: int, matches: dict[str, dict], checked: datetime
    ) -> list[dict]:
        # Update the previous availability and insert the alert in one transaction.
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            row = database.execute(
                "SELECT matches FROM watch WHERE id = ?", (watch_id,)
            ).fetchone()
            if row is None:
                return []
            prior = set(json.loads(row["matches"]))
            opened = sorted(
                (match for key, match in matches.items() if key not in prior),
                key=lambda item: (item["start"], item["room"]),
            )
            if opened:
                database.execute(
                    "INSERT INTO alert (watch_id, created, slots) VALUES (?, ?, ?)",
                    (watch_id, checked.isoformat(), json.dumps(opened)),
                )
            database.execute(
                "UPDATE watch SET matches = ?, checked = ?, error = NULL WHERE id = ?",
                (json.dumps(sorted(matches)), checked.isoformat(), watch_id),
            )
            return opened

    def failed(self, watches: list[tuple[int, Window]], message: str) -> None:
        with self.connect() as database:
            database.executemany(
                "UPDATE watch SET error = ? WHERE id = ?",
                [(message, watch_id) for watch_id, _ in watches],
            )


def refresh(
    store: AlertStore,
    source: Source,
    now: datetime | None = None,
    *,
    on_alert: Callable[[list[dict]], None] | None = None,
) -> None:
    for day, watches in store.active(now or datetime.now(UTC)).items():
        try:
            rooms = source.rooms(day)
        except SourceError as error:
            store.failed(watches, str(error))
            continue
        checked = now or datetime.now(UTC)
        for watch_id, window in watches:
            opened = store.record(
                watch_id, matching_slots(window, rooms, checked), checked
            )
            if opened and on_alert is not None:
                on_alert(opened)
