# image-drop

A local, AirDrop-style file transfer for your own Wi-Fi. Run a tiny server on one
PC; every phone, tablet, or computer on the same network joins from its browser,
picks a device from the list, and sends files. The receiver accepts or declines,
then downloads. Nothing touches the internet.

- Targeted sends with **Accept / Decline** (multi-recipient supported)
- Got several files at once? Tick the ones you want, accept them together, and
  download them as one zip, or handle each file on its own
- Photos, videos, or any file type — no size cap (free disk space is checked)
- One sound when someone joins the room, and a different one, plus a
  "(2) image-drop" tab title, on the device being sent a file
- Browser UI with QR code + PIN; nothing to install on phones
- Files stage on your PC and are deleted when delivered, declined, or after
  10 minutes
- Video streaming with HTTP Range support (seeking works)
- Only devices that can reach your PC's private IP and know the PIN can join

## Requirements

- Python 3.11+ (built/tested with 3.13) on the machine hosting the transfer
- All devices on the same Wi-Fi/LAN (guest networks with client isolation will
  not work)

## Setup (first time)

Download the project (or use **Code → Download ZIP** on GitHub and unzip it),
then open PowerShell:

```powershell
git clone https://github.com/samisaqan-hue/File-Sender.git
cd File-Sender
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

## Run

From the project folder:

```powershell
.venv\Scripts\python main.py
```

The console prints the **Room PIN**, the LAN **URL**, and a one-time **host page**
link. Open the host page first:

- The host page auto-joins as "`<PC name>` (this PC)" and shows the QR code and PIN.
- The host link works once; after it is used, reloading it asks for the PIN.
- On any other device, scan the QR (or type the URL), enter the PIN, and tap Join.
- Pick one or more online devices, choose files (or use **Camera / Photos** on a
  phone), and press **Send**.
- The receiver taps **Accept**, then **Download** (or **Decline**).
- When several files arrive together, untick any you do not want, then use
  **Accept selected** and **Download … as zip**. Unticked files stay waiting until
  you accept or decline them, or they expire.

To stop the server, press **Stop server** on the host page. Closing the tab does
not stop it.

The PIN is random on every start, and old sessions are invalidated on restart.
Pending transfers do not survive a restart. Run exactly one server process per
storage folder (the SQLite database and cleanup loop assume a single writer).

### Desktop app (Windows)

Prefer an icon near the clock to a PowerShell window? Create the shortcuts once
(the first line adds the packages it needs, if you set the project up earlier):

```powershell
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python desktop.py --install-shortcut
```

Then open **WiFi File Sender** from your desktop or Start menu. It starts the
server and opens the host page, already signed in. Click the icon near the clock
to open the page again, or right-click it to see the PIN and to stop, start or
quit. Windows may hide the icon behind the **^** arrow; drag it out to keep it
visible. Stopping and starting creates a new PIN, as usual.

Problems are written to `image-drop.log` in the project folder. If you move the
project folder, run the command again.

### Saving to Photos on an iPhone

Safari normally puts downloads in the Files app. For photos, tap **Save to
Photos**, then press and hold the picture until a menu appears, and tap **Save to
Photos** there.

Videos, and many photos at once, need a one-time step: tap **secure page** under
*Incoming*. That opens a second, encrypted address of the same page (port 8443).
The iPhone warns about it, because the certificate comes from your own PC: tap
*Show Details*, scroll to the end, and tap *visit this website*. From then on:

1. Tap **Save to Photos**, or **Save … to Photos** for several.
2. In the iPhone's menu, tap **Save Image**, **Save Video** or **Save … Items**.

Apple does not let a website add to Photos without that last tap. Very large
videos are better saved with **Download**, because the phone has to load the
whole file first.

### Windows Firewall

On the first run Windows asks whether to allow Python. Allow it on **Private
networks** only. If you dismissed the prompt, the phone will not be able to
connect. Fix it in *Windows Security → Firewall & network protection → Allow an
app through firewall*, or via an elevated PowerShell in the project folder:

```powershell
# The venv's python.exe only launches the base Python, so the rule needs that one.
$python = & .venv\Scripts\python -c "import sys; print(sys._base_executable)"
New-NetFirewallRule -DisplayName "image-drop" -Direction Inbound `
  -Program $python -Action Allow -Profile Private
```

## How transfers work

1. Sender uploads to a staging folder on the host PC (`storage/`).
2. Each recipient gets a pending transfer that expires after **10 minutes**.
3. Accepting enables download; downloading marks the transfer delivered.
   A partial/preview request does not count as delivered.
4. Once every recipient's transfer is delivered, declined, canceled, or expired,
   the staged copy is permanently deleted. The database keeps a small history row.

Deleting a staged file in Explorer while a transfer is pending is safe: the next
maintenance pass marks the transfer "failed" and cleans up the record.

## Configuration

Defaults live in `config.py`; everything can be overridden with environment
variables before starting the server:

| Variable | Default | Meaning |
| --- | --- | --- |
| `IMAGEDROP_HOST` | `0.0.0.0` | Address to listen on |
| `IMAGEDROP_PORT` | `8000` | HTTP port |
| `IMAGEDROP_HTTPS_PORT` | `8443` | Encrypted address, needed for iPhone Photos (`0` turns it off) |
| `IMAGEDROP_STORAGE_DIR` | `./storage` | Staging folder |
| `IMAGEDROP_DB_PATH` | `./image-drop.db` | SQLite database |
| `IMAGEDROP_PIN` | random 6 digits | Fixed PIN (4 to 6 digits) instead of random |
| `IMAGEDROP_TRANSFER_TIMEOUT` | `600` | Seconds until a transfer expires |
| `IMAGEDROP_ONLINE_WINDOW` | `75` | Seconds before a device counts offline (keep above 60 so background tabs stay online) |
| `IMAGEDROP_MAX_FILE_SIZE` | unlimited | Hard per-file byte limit |
| `IMAGEDROP_RESERVE_BYTES` | `104857600` | Free space kept on the staging drive |
| `IMAGEDROP_SWEEP_GRACE` | `3600` | Seconds before unreferenced staging files are removed |
| `IMAGEDROP_ADVERTISED_HOST` | auto-detected | Host/IP put in the QR code and room URL |
| `IMAGEDROP_CLEANUP_INTERVAL` | `20` | Seconds between cleanup passes |
| `IMAGEDROP_BANNER` | `true` | Print PIN/URL banner at startup |

Example: `.venv\Scripts\python main.py` with `$env:IMAGEDROP_PIN="482103"` set
for a fixed PIN. If auto-detection picks the wrong network interface (VPN,
virtual adapter), set `IMAGEDROP_ADVERTISED_HOST` to the PC's LAN IP address.

## Troubleshooting

- **Phone can't open the URL** — Different network or guest Wi-Fi with client
  isolation, Windows Firewall blocking on Public networks, or a VPN on either
  device. Confirm both devices are on the same private network and that the
  firewall rule allows Private networks.
- **"connection lost" in the header** — The host PC slept or the server stopped;
  restart `main.py` and rejoin with the new PIN.
- **Prompt never appeared on iPhone** — Safari pauses background tabs. Keep the
  page open while expecting a transfer; pending requests show up when you reopen
  it (within the 10-minute window).
- **No sound when a file arrives** — The host PC plays sounds without any click.
  On other devices the browser blocks sound until you have tapped the page once
  (joining counts). Also check the bell button at the top and the media
  volume. A locked phone, or one showing another app, stays silent. A tab left in the background for a while may only check for new
  files once a minute, so the sound can be late.
- **Port already in use** — The server refuses to start with a clear message.
  Set `IMAGEDROP_PORT` to another value, e.g. `8010`.
- **Large videos** — Uploads stream to disk, so RAM stays flat. An upload
  briefly needs twice its size in free space (a temporary copy plus the staged
  copy), and the server keeps 100 MB free by default.
- **Wrong URL in the QR code** — Auto-detection picked a VPN or virtual adapter.
  Set `IMAGEDROP_ADVERTISED_HOST` to the PC's real LAN IP.

## Tests

```powershell
.venv\Scripts\python -m pip install pytest httpx
.venv\Scripts\python -m pytest tests -q
```

The suite covers joining/PIN throttling, sessions, send/accept/decline/cancel,
multi-recipient delivery, Range requests, inline-preview rules, authorization,
expiry, restarts, size/disk limits, missing-file and orphan cleanup, host-link
single use, port preflight, and filename sanitization.

## Project layout

```
main.py          FastAPI app, routes, cleanup loop
desktop.py       tray icon app for Windows
sounds.py        alert sounds played by the host PC
config.py        settings + env overrides
db.py            SQLite schema and queries
net.py           LAN address detection, QR generation
public/          index.html, styles.css, app.js
tests/           pytest suite
requirements.txt
storage/         staged files (runtime)
certs/           this PC's own certificate (runtime)
image-drop.db    metadata (runtime)
```

## Security notes

- PINs are compared in constant time and throttled (5 failures/minute/IP).
- Session tokens are random, stored hashed in SQLite, and sent as HttpOnly cookies.
- Uploads are stored under random server-side names; original names only appear
  in `Content-Disposition`.
- Inline previews are limited to image/video/audio types and served with a
  sandbox CSP; HTML/SVG are always attachments.
- This is a trusted-LAN tool: anyone on your network who obtains the PIN can
  join. Do not port-forward it to the internet.
