"""Read-only availability from Hillman's public booking grid."""

from __future__ import annotations

import json
import re
import time as clock
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.robotparser import RobotFileParser

from alerts import BOOKING_URL, CAMPUS_TIME, Room, Slot, SourceError, campus_instant

ORIGIN = "https://pitt.libcal.com"
GRID_URL = ORIGIN + "/spaces/availability/grid"
ROBOTS_URL = ORIGIN + "/robots.txt"
USER_AGENT = "HillmanRoomAlerts/1.0"
LOCATION_ID = 917
CATEGORY_ID = 1558
CACHE_SECONDS = 3600
ROOM_RECORD = re.compile(r"resources\.push\(\{(.*?)\}\);", re.DOTALL)


class DemoSource:
    available = False

    def rooms(self, day: date) -> tuple[Room, ...]:
        start = datetime.combine(day, time(13), CAMPUS_TIME).astimezone(UTC)
        half_hour = timedelta(minutes=30)
        slots = (
            tuple(
                Slot(start + index * half_hour, start + (index + 1) * half_hour)
                for index in range(4)
            )
            if self.available
            else ()
        )
        return Room("example-a", "Example room A", 4, slots), Room(
            "example-b", "Example room B", 8, slots[:2]
        )


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, response, status, message, headers, url):
        # The source is fixed to the public grid and its room catalog.
        return None


@dataclass(frozen=True)
class Catalog:
    rooms: dict[str, Room]
    page_size: int


class LibCalSource:
    def __init__(self):
        self.opener = build_opener(NoRedirects())
        self.catalog: Catalog | None = None
        self.catalog_until = 0.0
        self.next_request = 0.0
        self.delay = 10

    def read(self, url: str, *, data: bytes | None = None) -> str:
        wait = self.next_request - clock.monotonic()
        if wait > self.delay:
            raise SourceError("LibCal limited requests. Waiting to check again.")
        if wait > 0:
            clock.sleep(wait)

        headers = {"User-Agent": USER_AGENT}
        if data is not None:
            headers.update(
                {
                    "Accept": "application/json",
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Referer": BOOKING_URL,
                    "X-Requested-With": "XMLHttpRequest",
                }
            )
        request = Request(url, headers=headers, data=data)
        self.next_request = clock.monotonic() + self.delay
        try:
            with self.opener.open(request, timeout=12) as response:
                body = response.read(4 * 1024 * 1024 + 1)
                if len(body) > 4 * 1024 * 1024:
                    raise SourceError("LibCal returned an unexpectedly large response.")
                return body.decode("utf-8")
        except HTTPError as error:
            status = error.code
            guarded = "error=" in error.headers.get("Proxy-Status", "")
            retry_after = error.headers.get("Retry-After", "")
            error.close()
            if status == 429:
                wait = (
                    int(retry_after)
                    if retry_after.isascii() and retry_after.isdigit()
                    else 300
                )
                self.next_request = clock.monotonic() + max(self.delay, wait)
                raise SourceError(
                    "LibCal limited requests. Waiting to check again."
                ) from None
            if guarded:
                raise SourceError(
                    "The workspace gateway blocked the LibCal request."
                ) from None
            raise SourceError(
                f"LibCal rejected the availability request (HTTP {status})."
            ) from None
        except (URLError, TimeoutError, OSError, HTTPException):
            raise SourceError("Could not connect to LibCal.") from None
        except UnicodeDecodeError:
            raise SourceError("LibCal returned an unreadable response.") from None

    def read_catalog(self) -> Catalog:
        if self.catalog is not None and clock.monotonic() < self.catalog_until:
            return self.catalog
        rules = RobotFileParser(url=ROBOTS_URL)
        rules.parse(self.read(ROBOTS_URL).splitlines())
        if not all(rules.can_fetch(USER_AGENT, url) for url in (BOOKING_URL, GRID_URL)):
            raise SourceError("LibCal does not allow this availability check.")
        self.delay = max(10, rules.crawl_delay(USER_AGENT) or 0)
        self.next_request = clock.monotonic() + self.delay
        self.catalog = parse_catalog(self.read(BOOKING_URL))
        self.catalog_until = clock.monotonic() + CACHE_SECONDS
        return self.catalog

    def rooms(self, day: date) -> tuple[Room, ...]:
        catalog = self.read_catalog()
        slots = defaultdict(set)
        seen_ids: set[str] = set()
        outside_window = False
        pages = (len(catalog.rooms) + catalog.page_size - 1) // catalog.page_size
        for page in range(pages):
            data = urlencode(
                {
                    "lid": LOCATION_ID,
                    "gid": CATEGORY_ID,
                    "eid": -1,
                    "seat": 0,
                    "seatId": 0,
                    "zone": 0,
                    "start": day,
                    "end": day + timedelta(days=1),
                    "pageIndex": page,
                    "pageSize": catalog.page_size,
                }
            ).encode()
            page_slots, room_ids, window_end = parse_grid(
                self.read(GRID_URL, data=data), catalog, day
            )
            seen_ids.update(room_ids)
            for room_id, times in page_slots.items():
                slots[room_id].update(times)
            outside_window = window_end and not seen_ids
            if outside_window or seen_ids.issuperset(catalog.rooms):
                break
        if not outside_window and not seen_ids.issuperset(catalog.rooms):
            raise SourceError(
                "LibCal did not return availability for every Hillman study room."
            )
        return tuple(
            Room(
                room.id,
                room.name,
                room.capacity,
                tuple(sorted(slots[room.id], key=lambda slot: slot.start)),
            )
            for room in catalog.rooms.values()
        )


def number_field(block: str, name: str) -> int:
    match = re.search(rf"^\s*{name}:\s*(\d+)\s*,\s*$", block, re.MULTILINE)
    if not match:
        raise ValueError(f"Missing {name}")
    return int(match[1])


def parse_catalog(page: str) -> Catalog:
    try:
        if (
            number_field(page, "locationId") != LOCATION_ID
            or number_field(page, "groupId") != CATEGORY_ID
        ):
            raise ValueError("Wrong location or category")
        count = number_field(page, "resourceRows")
        page_size = number_field(page, "pageSize")
        if not 1 <= count <= 500 or not 1 <= page_size <= count:
            raise ValueError("Unexpected room count or page size")

        rooms = {}
        for record in ROOM_RECORD.findall(page):
            if (
                number_field(record, "lid") != LOCATION_ID
                or number_field(record, "gid") != CATEGORY_ID
            ):
                raise ValueError("Room is outside the Hillman group study category")
            room_id = str(number_field(record, "eid"))
            capacity = number_field(record, "capacity")
            title = re.search(
                r'^\s*title:\s*("(?:[^"\\]|\\.)*")\s*,\s*$', record, re.MULTILINE
            )
            if title is None or room_id in rooms or capacity < 1:
                raise ValueError("Incomplete room record")
            name = json.loads(title[1])
            # The structured capacity can be lower than older room titles.
            name = re.sub(
                r"\s*\(Max\.\s*\d+\s+persons?\)|\s*\(Capacity \d+\)$", "", name
            )
            if not name.strip():
                raise ValueError("Missing room title")
            rooms[room_id] = Room(room_id, name.strip(), capacity, ())
        if len(rooms) != count:
            raise ValueError("Incomplete room catalog")
        return Catalog(rooms, page_size)
    except ValueError:
        raise SourceError(
            "LibCal did not return the expected Hillman room catalog."
        ) from None


def parse_timestamp(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        return campus_instant(timestamp.date(), timestamp.time())
    return timestamp.astimezone(UTC)


def parse_grid(
    body: str, catalog: Catalog, day: date
) -> tuple[dict[str, set[Slot]], set[str], bool]:
    try:
        data = json.loads(body)
        rows = data["slots"]
        window_end = data["windowEnd"]
        if data["isPreCreatedBooking"] is not False or data["bookings"]:
            raise ValueError("Unexpected booking state")
        if not isinstance(rows, list) or type(window_end) is not bool:
            raise TypeError()
        earliest = datetime.combine(day, time.min, CAMPUS_TIME).astimezone(UTC)
        latest = datetime.combine(
            day + timedelta(days=1), time.min, CAMPUS_TIME
        ).astimezone(UTC)
        slots = defaultdict(set)
        seen_ids = set()
        seen_states = {}
        for row in rows:
            room_id = str(row["itemId"])
            if room_id not in catalog.rooms:
                continue
            start = parse_timestamp(row["start"])
            end = parse_timestamp(row["end"])
            if not earliest <= start < end <= latest:
                raise ValueError("Slot outside requested day")
            state = row.get("className")
            if state is not None and not isinstance(state, str):
                raise TypeError()
            slot = Slot(start, end)
            key = room_id, slot
            available = not state
            if key in seen_states and available != seen_states[key]:
                raise ValueError("Conflicting availability for the same slot")
            seen_states[key] = available
            seen_ids.add(room_id)
            if available:
                slots[room_id].add(slot)
        if not seen_ids and rows:
            raise ValueError("No matching Hillman rooms")
        return dict(slots), seen_ids, window_end
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        raise SourceError(
            "LibCal did not return a complete availability snapshot."
        ) from None
