# Hillman study room alerts

Watch a Pittsburgh date and time window for a room that fits your group and minimum booking length. The app records an alert for a newly available start and links to Pitt's reservation page. Availability can change between checks and booking.

## Try the app

Requires Python 3.11+ with the system time zone database.

```bash
python3 server.py --demo
```

Open [the local app](http://127.0.0.1:8765/). Save the prefilled watch, then choose **Release example rooms** and wait for the alert. Use **Enable browser notifications** for desktop notifications while the page stays open. The local server can keep checking with the tab closed. Recorded alerts appear in the inbox when you return.

Watches and alerts persist in SQLite. Demo and live mode use separate databases. Removing a watch removes its local alert history. This Dev Lab proposal runs on loopback for one local operator. Keep the service local to your computer.

## Live availability

The [Pitt Library instructions](https://library.pitt.edu/reserve-group-study) link to the [Hillman booking grid](https://pitt.libcal.com/spaces?lid=917&gid=1558). The watcher reads the public grid and matches available starts to rooms and capacities in Hillman's published catalog. Book directly through Pitt with your Pitt email.

```bash
python3 server.py --check YYYY-MM-DD
python3 server.py --live
```

Replace `YYYY-MM-DD` with the date to check. The first check allows at least 10 seconds between requests and takes at least 20 seconds. Live mode polls watched dates approximately every two minutes. If the feed becomes unavailable, the app shows the failure and keeps the previous successful snapshot for alert deduplication.

## Run at macOS login

From the project directory, install the watcher as a LaunchAgent using the SQLite file you want to keep.

```bash
python3 install_macos.py --state ./state/hillman.sqlite3
```

The agent starts when you sign in and restarts if the watcher exits. It listens on [the local app](http://127.0.0.1:8765/) and writes `hillman-launchd.log` next to the database. The Mac needs to be awake and signed in to check availability.

Add `--mac-notifications` to the install command to use macOS Notification Center with the page closed. In this mode the page keeps the inbox and uses macOS for new notifications. Notification Center settings govern whether alerts are shown. Re-run the installer without the flag to use browser notifications again.

## Verify locally

```bash
python3 -m unittest -v
```
