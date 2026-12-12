# Starlink Monitor

A Windows desktop app for watching a Starlink Mini over multiple days: latency, jitter, packet loss, outages, throughput, and local dish telemetry.

It is meant to sit on a PC you leave powered on. Internet checks keep running even when the dish API is unreachable, so you can also use it from another network.

## Quick start on Windows

1. Install [Python 3.11+](https://www.python.org/downloads/) and check **Add python.exe to PATH**.
2. Clone this repo, for example to `C:\Users\bjt\git\starlink-monitor`, and update it later with `git pull`.
3. Double-click `start.bat`.

   PowerShell alternative:

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\start.ps1
   ```

The launcher creates `.venv`, installs dependencies, and opens the dashboard. The first launch downloads packages, so it takes longer than the ones after it. When the window is up, close the black console. The app keeps running in the system tray, so you do not leave a terminal open.

- The window uses Edge WebView2, which is already present on Windows 11 and on updated Windows 10. If WebView2 is missing, the app opens your default browser instead. You can install the [WebView2 runtime](https://developer.microsoft.com/microsoft-edge/webview2/) if you want the native window.
- Closing the dashboard hides it to the system tray and monitoring continues. Use the tray icon to open it again or quit.
- Logs go to `data\monitor.log`.

To run it from a console instead:

```bat
.venv\Scripts\python.exe -m app
.venv\Scripts\python.exe -m app --browser
.venv\Scripts\python.exe -m app --headless
```

`--no-tray` skips the tray icon. The server listens only on `127.0.0.1`.

## What you see

- **Live status:** online / degraded / offline, latency, jitter, loss, last download and upload, dish state, and how long this session has been recording.
- **Time ranges:** 1H, 6H, 24H, 3D, 7D, and All.
- **Charts:** latency and jitter, download and upload, packet loss with outage markers, and dish obstruction plus pop ping when the dish has reported data.
- **Scorecard:** uptime, outage count, total downtime, longest outage, median / p95 / p99 latency, and average / min / max speeds.
- **Readiness:** a practical read on video calls, gaming, streaming, and browsing. The thresholds assume a Starlink link, not a fiber line.
- **Outage log:** every detected outage and micro-dropout, with start, end, duration, severity, and the dish reason when the dish reported one. Filter and sort the table.
- **Settings:** ping interval, speed-test interval, targets, DNS and HTTP checks, dish address, and Keep awake.
- **Export:** CSV or JSON for the selected range. A copy is also written under `data/exports/`.

## How the checks work

Every **2.5 seconds** the app probes `1.1.1.1`, `8.8.8.8`, and `9.9.9.9`, asks `1.1.1.1` and `8.8.8.8` for DNS, and requests `https://cp.cloudflare.com/`. All of that is configurable.

- Latency and jitter come from successful probes. Jitter is the RFC 3550 running variation of those RTTs.
- Packet loss is the share of probe targets that failed, smoothed over the last 20 rounds so the chart is readable. The outage logic uses each round on its own.
- **One target failing is not an outage.** A full outage starts only when every ping target, DNS, and HTTP check fails. A majority of targets failing is logged as instability. A full drop shorter than 10 seconds is a micro-dropout. Longer ones are minor, major, or critical outages.
- A one-sample recovery does not split a flapping outage into many rows. The event closes after two healthy rounds, and the end time is the first of those.
- ICMP ping is used when it works. If ping is blocked but TCP port 443 still connects, probes switch to TCP automatically.

**Keep awake** calls Windows `SetThreadExecutionState` with `ES_CONTINUOUS | ES_SYSTEM_REQUIRED`. The display is allowed to sleep. The toggle is stored locally and is refreshed every minute. On other operating systems it does nothing, which keeps tests portable. It is on by default.

## Speed tests

Scheduled tests run about **30 seconds after launch**, then every **20 minutes**. **Run speed test** starts one immediately. **Pause tests** stops the schedule without blocking a manual run.

Measurements use Cloudflare's public endpoints (`https://speed.cloudflare.com/__down` and `/__up`, with `t0`–`t3.speed.cloudflare.com` for parallel connections). No API key and no external speed-test binary. Each test records download Mbps, upload Mbps, idle latency, and latency while the download is in progress. The progress bar updates while it runs.

A single test moves roughly 10–35 MB. At the default interval that is on the order of a few gigabytes per day, which is fine on an unlimited plan. Lengthen the interval in Settings if you want less traffic.

## Dish telemetry

The Starlink Mini serves status on `192.168.100.1:9200` (gRPC, no app login). When that address answers, the dashboard shows dish state, uptime, obstruction, signal quality, pop ping latency and drop rate, throughput, hardware and software versions, alerts such as thermal throttle or roaming, and outages the dish itself reported.

If you are not on the Starlink Wi-Fi, or there is no route to `192.168.100.1`, the dish badge says unreachable and a short note explains how to enable it. Speed, uptime, and stability monitoring continue either way.

To see dish stats, join the Starlink Wi-Fi, or add a route to `192.168.100.1` through the Starlink router. Change the address in Settings if yours is different.

## Data stays on this PC

The SQLite database, logs, and exports live in `data/` next to the app (`data/monitor.db`, WAL mode). Settings live in that database too. `config.example.json` is only a template.

`data/`, virtual environments, databases, logs, and export files are listed in `.gitignore`. A `git pull` updates the program and does not commit or overwrite your recordings. Do not force-add `data/`.

History is indexed and downsampled for the charts, so a week of multi-second samples stays responsive. Raw CSV/JSON export is limited to 48 hours; longer ranges export one-minute sample buckets plus every speed test and outage in the range.

## Tests

```bat
python -m pip install -r requirements-dev.txt
python -m pytest
```

The suite covers outage detection, probe parsing, Cloudflare speed-test math, SQLite aggregation, dish fallback, and the API. It does not need a dish or a Windows PC.
