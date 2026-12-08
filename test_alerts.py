import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from alerts import AlertStore, Room, Slot, SourceError, Window, matching_slots, refresh
from availability import Catalog, DemoSource, LibCalSource, parse_catalog, parse_grid

DAY = date(2026, 12, 9)
NOW = datetime(2026, 12, 9, 15, tzinfo=UTC)
WATCH = {"day": str(DAY), "start": "12:00", "end": "16:00", "group": 4, "duration": 60}


class MatchingTests(TestCase):
    def test_group_size_duration_and_future_advertised_starts(self):
        window = Window.parse(WATCH, NOW)
        start = datetime(2026, 12, 9, 18, tzinfo=UTC)
        middle = start + timedelta(minutes=30)
        end = middle + timedelta(minutes=30)
        slots = (Slot(start, middle), Slot(middle, end))
        too_small = Room("small", "Small", 3, slots)
        gapped = Room(
            "gap",
            "Gapped",
            8,
            (Slot(start, middle), Slot(end, end + timedelta(minutes=30))),
        )
        good = Room("good", "Good", 4, slots)
        self.assertEqual(
            list(matching_slots(window, (too_small, gapped, good), NOW).values()),
            [
                {
                    "room": "Good",
                    "capacity": 4,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                }
            ],
        )
        self.assertFalse(matching_slots(window, (good,), middle))

    def test_overlapping_intervals_extend_across_previous_gap(self):
        start = datetime(2026, 12, 9, 17, tzinfo=UTC)
        slots = (
            Slot(start, start + timedelta(hours=2)),
            Slot(start + timedelta(minutes=30), start + timedelta(hours=1)),
            Slot(start + timedelta(hours=2), start + timedelta(hours=3)),
        )
        room = Room("overlap", "Overlap", 8, slots)
        window = Window.parse(dict(WATCH, duration=120), NOW)
        self.assertEqual(len(matching_slots(window, (room,), NOW)), 2)

    def test_invalid_windows_are_rejected(self):
        for change in (
            {"duration": 55},
            {"end": "12:29"},
            {"group": False},
            {"day": "2026-12-08"},
            {"start": "12:00:01"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                Window.parse({**WATCH, **change}, NOW)


class PersistenceTests(TestCase):
    def test_open_failure_and_reopen_across_restart(self):
        source = DemoSource()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "alerts.sqlite3"
            store = AlertStore(path)
            store.add(Window.parse(WATCH, NOW))
            store.add(Window.parse(WATCH, NOW))
            refresh(store, source, NOW)
            self.assertEqual(len(store.state()["watches"]), 1)
            self.assertEqual(store.state()["alerts"], [])
            source.available = True
            refresh(store, source, NOW)
            self.assertEqual(len(store.state()["alerts"]), 1)
            self.assertEqual(len(store.state()["alerts"][0]["slots"]), 4)

            class Outage:
                def rooms(self, day):
                    raise SourceError("Test feed unavailable.")

            store = AlertStore(path)
            refresh(store, Outage(), NOW)
            watch = store.state()["watches"][0]
            self.assertEqual(watch["error"], "Test feed unavailable.")
            self.assertEqual(watch["checked"], NOW.isoformat())
            self.assertEqual(len(store.state()["alerts"]), 1)

            refresh(store, source, NOW)
            self.assertEqual(len(store.state()["alerts"]), 1)
            self.assertIsNone(store.state()["watches"][0]["error"])
            source.available = False
            refresh(store, source, NOW)
            source.available = True
            refresh(store, source, NOW)
            self.assertEqual(len(store.state()["alerts"]), 2)
            store.remove(watch["id"])
            self.assertEqual(store.state(), {"watches": [], "alerts": []})


CATALOG = r"""
var springyPage = {
    locationId: 917,
    groupId: 1558,
    resourceRows: 1,
    pageSize: 1,
};
resources.push({
    title: "210\u0020HL\u0020(Max. 10 persons) (Enclosed Room) (Capacity 8)",
    eid: 146780,
    gid: 1558,
    lid: 917,
    capacity: 8,
});
"""


class AdapterTests(TestCase):
    def test_catalog_uses_structured_capacity_and_rejects_incomplete_catalog(self):
        catalog = parse_catalog(CATALOG)
        self.assertEqual(
            catalog.rooms, {"146780": Room("146780", "210 HL (Enclosed Room)", 8, ())}
        )
        for invalid in (
            CATALOG.replace("resourceRows: 1", "resourceRows: 2"),
            CATALOG.replace("gid: 1558", "gid: 1"),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(SourceError):
                parse_catalog(invalid)

    def test_grid_uses_only_available_slots_for_catalogued_rooms(self):
        catalog = parse_catalog(CATALOG)
        available = {
            "itemId": 146780,
            "start": "2026-12-09 12:00:00",
            "end": "2026-12-09 12:30:00",
        }
        blocked = {
            **available,
            "start": "2026-12-09T12:30:00-05:00",
            "end": "2026-12-09T13:00:00-05:00",
            "className": "s-lc-eq-checkout",
        }
        grid = {
            "slots": [available, blocked, {"itemId": 14}],
            "windowEnd": False,
            "isPreCreatedBooking": False,
            "bookings": [],
        }
        times, rooms, window_end = parse_grid(json.dumps(grid), catalog, DAY)
        self.assertEqual(rooms, {"146780"})
        self.assertFalse(window_end)
        self.assertEqual(
            times,
            {
                "146780": {
                    Slot(
                        datetime(2026, 12, 9, 17, tzinfo=UTC),
                        datetime(2026, 12, 9, 17, 30, tzinfo=UTC),
                    )
                }
            },
        )
        for invalid in (
            {**grid, "isPreCreatedBooking": True},
            {**grid, "slots": [{**available, "end": "2026-12-10 12:30:00"}]},
            {
                **grid,
                "slots": [available, {**available, "className": "s-lc-eq-checkout"}],
            },
        ):
            with self.subTest(invalid=invalid), self.assertRaises(SourceError):
                parse_grid(json.dumps(invalid), catalog, DAY)
        self.assertEqual(
            parse_grid(
                json.dumps({**grid, "slots": [], "windowEnd": True}), catalog, DAY
            ),
            ({}, set(), True),
        )

    def test_partial_grid_fails_and_explicit_end_of_window_is_empty(self):
        room = Room("1", "Room 1", 2, ())
        other_room = Room("2", "Room 2", 4, ())
        catalog = Catalog({room.id: room, other_room.id: other_room}, page_size=1)
        response = {
            "slots": [
                {
                    "itemId": 1,
                    "start": "2026-12-09 12:00:00",
                    "end": "2026-12-09 12:30:00",
                }
            ],
            "windowEnd": False,
            "isPreCreatedBooking": False,
            "bookings": [],
        }
        source = LibCalSource()
        with patch.object(source, "read_catalog", return_value=catalog):
            with patch.object(
                source, "read", return_value=json.dumps(response)
            ) as read:
                with self.assertRaisesRegex(SourceError, "every Hillman study room"):
                    source.rooms(DAY)
                self.assertEqual(read.call_count, 2)
            response.update(slots=[], windowEnd=True)
            with patch.object(source, "read", return_value=json.dumps(response)):
                self.assertEqual(source.rooms(DAY), (room, other_room))


class NotificationTests(TestCase):
    def test_only_newly_committed_alerts_reach_the_notifier(self):
        source = DemoSource()
        source.available = True
        with TemporaryDirectory() as directory:
            store = AlertStore(Path(directory) / "alerts.sqlite3")
            store.add(Window.parse(WATCH, NOW))
            delivered = []

            def check_saved(slots):
                self.assertEqual(store.state()["alerts"][0]["slots"], slots)
                delivered.append(slots)

            refresh(store, source, NOW, on_alert=check_saved)
            refresh(store, source, NOW, on_alert=check_saved)
            self.assertEqual(len(delivered), 1)

    def test_macos_notification_uses_standalone_argument(self):
        from notifications import notify_macos

        slots = [{"room": 'Room "A"', "start": "2026-12-09T18:00:00+00:00"}]
        with patch("notifications.subprocess.run") as run:
            notify_macos(slots)
        arguments = run.call_args.args[0]
        self.assertEqual(arguments[:2], ["/usr/bin/osascript", "-e"])
        self.assertNotIn('Room "A"', arguments[2])
        self.assertIn('Room "A"', arguments[3])
