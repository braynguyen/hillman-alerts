"""Launch the local Hillman study room watcher."""

import json
import re
import sqlite3
import sys
from argparse import ArgumentParser
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from urllib.parse import urlsplit
from uuid import uuid4

from alerts import BOOKING_URL, CAMPUS_TIME, AlertStore, SourceError, Window, refresh
from availability import DemoSource, LibCalSource
from notifications import notify_macos

ROOT = Path(__file__).resolve().parent
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/club.css": ("club.css", "text/css; charset=utf-8"),
    "/fonts/poppins-regular.woff2": ("fonts/poppins-regular.woff2", "font/woff2"),
    "/fonts/poppins-semibold.woff2": ("fonts/poppins-semibold.woff2", "font/woff2"),
    "/fonts/poppins-bold.woff2": ("fonts/poppins-bold.woff2", "font/woff2"),
}
CANCEL_WATCH = re.compile(r"/api/watches/([1-9][0-9]{0,17})\Z")


def build_handler(store, source, changed, demo, hosts, poll_seconds, mac_notifications):
    session = uuid4().hex

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, body, content_type):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; script-src 'self'; style-src 'self'; "
                "font-src 'self'; connect-src 'self'; base-uri 'none'; "
                "form-action 'self'; frame-ancestors 'none'",
            )
            self.end_headers()
            self.wfile.write(body)

        def reply_json(self, status, data):
            self.reply(
                status, json.dumps(data).encode(), "application/json; charset=utf-8"
            )

        def good_host(self):
            if self.headers.get("Host") in hosts:
                return True
            self.reply_json(
                403, {"error": "Use the loopback address printed when the app starts."}
            )
            return False

        def wants_write(self):
            if not self.good_host():
                return False
            if self.headers.get("X-Hillman-Session") == session:
                return True
            self.reply_json(403, {"error": "Reload the page before changing a watch."})
            return False

        def do_GET(self):
            if not self.good_host():
                return
            path = urlsplit(self.path).path
            if path == "/api/state":
                today = datetime.now(CAMPUS_TIME).date()
                self.reply_json(
                    200,
                    {
                        **store.state(),
                        "session": session,
                        "demo": demo,
                        "exampleAvailable": demo and source.available,
                        "today": today.isoformat(),
                        "tomorrow": (today + timedelta(days=1)).isoformat(),
                        "latest": (today + timedelta(days=30)).isoformat(),
                        "bookingUrl": BOOKING_URL,
                        "pollSeconds": poll_seconds,
                        "macNotifications": mac_notifications,
                    },
                )
            elif path in STATIC_FILES:
                name, content_type = STATIC_FILES[path]
                self.reply(200, (ROOT / "static" / name).read_bytes(), content_type)
            else:
                self.reply_json(404, {"error": "Page not found."})

        def do_POST(self):
            if not self.wants_write():
                return
            if self.path == "/api/example" and demo:
                source.available = not source.available
            elif self.path == "/api/watches":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if (
                        not 0 < length <= 4096
                        or self.headers.get_content_type() != "application/json"
                    ):
                        raise ValueError("Enter the watch details as JSON.")
                    data = json.loads(self.rfile.read(length))
                    if not isinstance(data, dict):
                        raise TypeError("Enter the watch details as JSON.")
                    store.add(Window.parse(data, datetime.now(UTC)))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    self.reply_json(400, {"error": "Enter the watch details as JSON."})
                    return
                except (ValueError, TypeError) as error:
                    self.reply_json(400, {"error": str(error)})
                    return
            else:
                self.reply_json(404, {"error": "Page not found."})
                return
            changed.set()
            self.reply_json(200, {"ok": True})

        def do_DELETE(self):
            if not self.wants_write():
                return
            match = CANCEL_WATCH.fullmatch(self.path)
            if not match:
                self.reply_json(404, {"error": "Watch not found."})
                return
            store.remove(int(match[1]))
            self.reply_json(200, {"ok": True})

        def log_request(self, code="-", size="-"):
            if str(code) != "200":
                super().log_request(code, size)

    return Handler


def poll_availability(store, source, changed, stopped, poll_seconds, on_alert):
    while not stopped.is_set():
        try:
            refresh(store, source, on_alert=on_alert)
        except sqlite3.OperationalError as error:
            code = getattr(error, "sqlite_errorcode", 0) & 0xFF
            if code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise
            print("The watch database is busy. Retrying at the next check.", file=sys.stderr, flush=True)
        changed.wait(poll_seconds)
        changed.clear()


def main():
    parser = ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--demo", action="store_true", help="use sample room data")
    mode.add_argument(
        "--live", action="store_true", help="poll Pitt's public LibCal grid"
    )
    mode.add_argument(
        "--check",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="probe read-only live availability on one Pittsburgh date, then exit",
    )
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--state", type=Path, help="override the default mode-specific SQLite file"
    )
    parser.add_argument(
        "--mac-notifications", action="store_true",
        help="send new opening alerts through macOS Notification Center",
    )
    args = parser.parse_args()
    if args.mac_notifications and (sys.platform != "darwin" or args.check):
        parser.error("--mac-notifications requires a running watcher on macOS.")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535.")

    try:
        source = DemoSource() if args.demo else LibCalSource()
        if args.check:
            for room in source.rooms(args.check):
                print(
                    f"{room.id} | {room.name} | capacity {room.capacity} | {len(room.slots)} available starts"
                )
                for slot in sorted(room.slots, key=lambda item: item.start):
                    start = slot.start.astimezone(CAMPUS_TIME).isoformat()
                    end = slot.end.astimezone(CAMPUS_TIME).isoformat()
                    print(f"  {start} to {end}")
            return
    except (ValueError, SourceError) as error:
        parser.exit(1, f"{error}\n")

    state_path = args.state or ROOT / (
        ".hillman-demo.sqlite3" if args.demo else ".hillman-live.sqlite3"
    )
    store = AlertStore(state_path)
    changed = Event()
    stopped = Event()
    poll_seconds = 5 if args.demo else 120
    on_alert = notify_macos if args.mac_notifications else None

    hosts = {f"localhost:{args.port}", f"127.0.0.1:{args.port}"}
    handler = build_handler(
        store, source, changed, args.demo, hosts, poll_seconds, args.mac_notifications
    )
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler) as httpd:
        print(
            f"Hillman alerts ({'sample mode' if args.demo else 'LibCal'}) "
            f"http://127.0.0.1:{args.port}/",
            flush=True,
        )
        Thread(
            target=poll_availability,
            args=(store, source, changed, stopped, poll_seconds, on_alert),
            name="availability",
            daemon=True,
        ).start()
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            stopped.set()
            changed.set()


if __name__ == "__main__":
    main()
