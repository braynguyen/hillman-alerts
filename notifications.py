"""Optional local notifications for watches running on macOS."""

import subprocess
import sys
from datetime import datetime

from alerts import CAMPUS_TIME

APPLESCRIPT = (
    'on run argv\n'
    '    display notification (item 1 of argv) with title "Hillman study room alerts"\n'
    'end run'
)


def notify_macos(slots: list[dict]) -> None:
    first = slots[0]
    start = datetime.fromisoformat(first["start"]).astimezone(CAMPUS_TIME)
    when = start.strftime("%a, %b %d at %I:%M %p ET")
    count = len(slots)
    details = f"{first['room']} · {when}"
    if count > 1:
        details += f" · {count} matching starts"
    try:
        subprocess.run(
            ["/usr/bin/osascript", "-e", APPLESCRIPT, details],
            check=True,
            capture_output=True,
            timeout=8,
        )
    except (OSError, subprocess.SubprocessError) as error:
        print(
            f"macOS notification failed ({type(error).__name__}). The alert is saved.",
            file=sys.stderr,
            flush=True,
        )
