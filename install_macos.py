"""Install the Hillman watcher as a macOS login agent."""

import os
import plistlib
import shutil
import socket
import subprocess
import sys
from argparse import ArgumentParser
from pathlib import Path
from tempfile import NamedTemporaryFile

LABEL = "local.pittcsc.hillman-alerts"
ROOT = Path(__file__).resolve().parent
LAUNCHCTL = "/bin/launchctl"


def available(port: int) -> bool:
    try:
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", port))
            probe.listen(1)
        return True
    except OSError:
        return False


def job_config(state: Path, port: int, mac_notifications: bool) -> dict:
    log = state.parent / "hillman-launchd.log"
    python = shutil.which("python3") or sys.executable
    program = [
        python,
        str(ROOT / "server.py"),
        "--live",
        "--state",
        str(state),
        "--port",
        str(port),
    ]
    if mac_notifications:
        program.append("--mac-notifications")
    return {
        "Label": LABEL,
        "ProgramArguments": program,
        "WorkingDirectory": str(ROOT),
        "LimitLoadToSessionType": "Aqua",
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument(
        "--state", type=Path, default=Path.home() / ".local/state/pittcsc/hillman.sqlite3",
        help="path to the SQLite file used by the watcher",
    )
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--mac-notifications", action="store_true",
        help="use macOS Notification Center for new alerts",
    )
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("The login agent requires macOS.")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535.")

    domain = f"gui/{os.getuid()}"
    service = f"{domain}/{LABEL}"
    path = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
    loaded = subprocess.run(
        [LAUNCHCTL, "print", service], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0
    if not loaded and not available(args.port):
        parser.error(f"Stop the existing watcher on port {args.port} before installing.")

    state = args.state.expanduser().resolve()
    state.parent.mkdir(parents=True, exist_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        plistlib.dump(job_config(state, args.port, args.mac_notifications), file)
        prepared = Path(file.name)
    prepared.replace(path)

    if loaded:
        subprocess.run([LAUNCHCTL, "bootout", service], check=True)
    subprocess.run([LAUNCHCTL, "enable", service], check=True)
    subprocess.run([LAUNCHCTL, "bootstrap", domain, str(path)], check=True)
    print(f"Installed {LABEL} at http://127.0.0.1:{args.port}/")


if __name__ == "__main__":
    main()
