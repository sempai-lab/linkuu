<div align="center">

<img src="docs/images/icon.png" width="110" alt="Linkuu icon">

# Linkuu &nbsp;<sub>リンクー</sub>

**Share any folder or a whole drive from your Windows PC with another device on the same Wi‑Fi: in a web browser, or in file-manager apps like CX File Explorer (WebDAV).**

*Linkuu mixes the English word "link" with a soft Japanese-style ending (リンクー): it links your devices together.*

![Platform](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0078D6)
![Python](https://img.shields.io/badge/python-3.9%2B-3776AB)
![License](https://img.shields.io/badge/license-MIT-green)
![Size](https://img.shields.io/badge/exe-~14%20MB-blueviolet)

</div>

---

Linkuu turns your PC into a small private file server for your home or office network.
Choose a folder (or `C:` / `D:` / `E:`) and press **Start sharing**. Then open the address it shows on
another PC, phone or tablet, or add it as a WebDAV location in your phone's file manager.

You don't need to install anything on the other device, create an account or log in to a cloud.
Your files never leave your network.

<p align="center">
  <img src="docs/images/app.png" width="640" alt="Linkuu control panel">
</p>

<p align="center">
  <img src="docs/images/web.png" width="820" alt="Linkuu web file browser">
</p>

## Features

- **Share anything:** a single folder or an entire drive, picked from a list that shows each drive's free space.
- **Zero setup for the other device:** any modern browser on Windows, macOS, Linux, Android or iOS.
- **WebDAV for file-manager apps:** connect from **CX File Explorer** (or another WebDAV app) and use the
  PC's files like a normal folder on your phone. No Windows account needed: CX asks for a username/password, and anything you type works.
- **Three modes:** *Web browser*, *CX / WebDAV* or *Both*, switchable even while sharing.
- **Browse and preview:** images, video and audio (with seeking), PDF and text/code files, right in the browser.
- **Download:** single files directly, or folders and multi-selections as a ZIP built while it downloads.
- **Upload:** files *and whole folders*, with a button or drag‑and‑drop, with progress bars and replace/keep-both handling.
- **Manage:** create folders, rename and delete. Deleted items go to the **Recycle Bin** by default.
- **One device at a time:** no passwords to manage. The first device to connect gets the share, and
  others wait (see [below](#one-device-at-a-time)).
- **Read-only switch:** let the other side look and download, but not change anything.
- **Automatic network setup:** detects your local IP and builds the link for you. If the PC's IP
  changes (another Wi‑Fi, router restart), the link updates by itself.
- **Auto-discovery:** the PC announces itself as **`linkuu.local`** (mDNS/Bonjour), so many devices can
  open `http://linkuu.local:8080` without knowing the IP. It also advertises `_http` and `_webdav` services.
- **Activity log:** every connection, download, upload, rename and delete, also saved to a file.
- **Lightweight:** one Python file, three small dependencies, and a single portable `.exe`.

## Quick start

### Option 1: use the ready-made program (no Python needed)

1. Download **[`Linkuu.exe`](https://github.com/sempai-lab/linkuu/releases/latest/download/Linkuu.exe)** from the [latest release](https://github.com/sempai-lab/linkuu/releases/latest).
2. Double-click it. Windows SmartScreen may warn because the file is not code-signed:
   click **More info → Run anyway**.
3. Choose a folder or drive and press **▶ Start sharing**.
4. On the other device, open the address shown in the app, for example `http://192.168.1.10:8080`
   (or `http://linkuu.local:8080`).

> The first time you start sharing, Windows Firewall may ask for permission. Allow access on
> **Private networks**. If the other device still can't connect, run `scripts\Allow_Firewall.bat` once.

### Option 2: run from source

Requires [Python 3.9+](https://www.python.org/downloads/) on Windows.

```bat
git clone <this-repo-url> linkuu
cd linkuu
Start.bat
```

`Start.bat` creates a private virtual environment (`.venv`) on first run, installs the dependencies
and starts the app. You can also run it by hand:

```bat
pip install -r requirements.txt
python src/linkuu.py
```

### Option 3: build the `.exe` yourself

```bat
scripts\Build_EXE.bat
```

This installs PyInstaller into `.venv` and writes a single-file **`release\Linkuu.exe`** with the app icon
embedded. Temporary build files are cleaned up automatically.

## Finding the PC on the network

You can reach the PC in two ways:

| How | When to use it |
|---|---|
| `http://linkuu.local:8080` | No IP needed. Works on Windows 10/11, macOS, iOS/iPadOS and most Linux. On Android it depends on the phone and browser, so use the IP there. |
| `http://<PC-IP>:8080` | Always works. The app shows the current IP and keeps it up to date. |

Auto-discovery can be switched off in the app. If other devices can't find `linkuu.local`, run
`scripts\Allow_Firewall.bat` (it also opens UDP 5353 for mDNS). If two PCs on the same network run
Linkuu, use their IP addresses instead of `linkuu.local`.

## Connect with CX File Explorer (WebDAV)

In **⚙ Settings**, set **Connect with** to **CX / WebDAV** or **Both**, press **Start sharing**, then on your Android phone:

1. Open **CX File Explorer** → **Network** tab → **+ New location** → **Remote** → **WebDAV**.
2. Fill in the values the Linkuu window shows:

   | Field | Value |
   |---|---|
   | Host | your PC's IP, e.g. `192.168.1.10` (or `linkuu.local` if your phone supports it) |
   | Port | `8080` (or the port you chose) |
   | Path | none needed. If your CX shows a Path field (under **More**), leave it empty or use `/dav`. |
   | Username | `linkuu`. Anything works: Linkuu doesn't check it, but CX needs something in the box. |
   | Password | `linkuu`. Anything works. |
   | HTTPS | off |

3. Tap **OK**. The shared folder opens like any other folder, so you can browse, open, copy in, copy out,
   rename and delete (unless **Read-only** is on).

Other apps that speak WebDAV should work the same way with `http://<PC-IP>:<port>` (or `http://<PC-IP>:<port>/dav`).
A browser opening the plain address still gets the normal web page.
The one-device rule applies here too: while a phone is connected through CX, a browser on another device
sees the busy page, and the other way round.

## One device at a time

Linkuu has no accounts or passwords. It lets only **one device** use the share at any moment:

<img src="docs/images/busy.png" width="420" align="right" alt="Busy page shown to a second device">

1. The first device that opens the link takes the connection.
2. Any other device sees *"Someone else is connected"*. The page retries every 10 seconds and opens by
   itself once the share is free.
3. The connection is released when the connected device:
   - closes the tab, or presses **Disconnect** in the web page, or
   - is inactive for **60 seconds**, or
   - is disconnected by you with **Disconnect** in the app. That device must then wait **2 minutes**
     before it can reconnect.

The app always shows which device (IP address) is connected.

<br clear="right">

## Settings

The main window only has the folder, the **Start sharing** button and the address to connect to.
Everything else is behind the **⚙ Settings** button (the *Activity* tab there shows the log).

| Setting | What it does |
|---|---|
| **Shared folder / drive** | The folder or drive root that is shared. Nothing outside it can be reached. |
| **Network** | Which local IP is used in the link (if your PC has several adapters). ⟳ re-detects them. |
| **Port** | Default `8080`. Change it if something else already uses that port. |
| **Auto-discovery** | Announce the PC as `linkuu.local` and advertise the web/WebDAV services on the network. |
| **Connect with** (mode) | *Web browser* (only the web page), *CX / WebDAV* (only file-manager apps) or *Both*. Applies immediately. |
| **Read-only** | Visitors can browse, preview and download, but not upload, rename or delete. |
| **Show hidden files** | Also list files and folders marked hidden or system in Windows. |
| **Recycle Bin** | Deleted items go to the Windows Recycle Bin (falls back to permanent delete on drives without one). |

Settings and `activity.log` are stored in a **`Linkuu_data`** folder next to the program, so the
`.exe` is fully portable.

## Security notes

Linkuu is designed for **trusted home and office networks**.

- ✅ All paths are resolved and checked, so it is impossible to escape the shared folder (no `..`, no
  absolute paths, no alternate data streams, no symlink escapes).
- ✅ State-changing requests require a per-session CSRF token. Cookies are `HttpOnly` and `SameSite=Lax`.
- ✅ Previews run in a sandbox (`Content-Security-Policy: sandbox`), so a shared HTML/SVG file can't run
  scripts in your browser.
- ✅ Uploads (web and WebDAV) are written to a temporary `.part` file and only moved into place when complete.
- ✅ The WebDAV endpoint follows the same rules: shared-folder boundary, Read-only switch and one-device limit.
- ⚠️ There is **no password**. Anyone on your network who opens the link while the share is free can
  use it. Turn on **Read-only** if that matters, and stop sharing when you're done.
- ⚠️ Traffic is plain **HTTP** (not encrypted). Don't use Linkuu on public Wi‑Fi.

## Troubleshooting

| Problem | Fix |
|---|---|
| Other device can't open the link | Both devices must be on the **same network**. Run `scripts\Allow_Firewall.bat`, and check that the Wi-Fi is set to *Private* in Windows. |
| "Could not start on port 8080" | Another program uses the port. Enter another one, for example `8081`. |
| Wrong IP in the link | Pick the right adapter in **Network** (e.g. your Wi-Fi, not a VPN or virtual adapter). |
| CX File Explorer can't connect | **⚙ Settings → Connect with** must be **CX / WebDAV** or **Both**. Choose **http** (not https), no path needed. Username/password can be anything (e.g. `linkuu` / `linkuu`). Check the IP and port match the Linkuu window. |
| CX says the folder is locked / busy | Another device is connected. Wait 60 s, or press **Disconnect** in the app. |
| Phone shows "Someone else is connected" | Another device holds the share. Wait, or press **Disconnect** in the app. |
| A video won't play in preview | The browser doesn't support that codec (common with `.mkv`/`.avi`). Download it instead. |
| SmartScreen blocks the `.exe` | It isn't code-signed. Use **More info → Run anyway**, or run from source. |

## Project structure

```
linkuu/
├── src/
│   └── linkuu.py           # the whole app: Flask server + web UI + CustomTkinter control panel
├── assets/
│   └── icon.ico             # app icon (exe, window, taskbar, browser tab)
├── scripts/
│   ├── Build_EXE.bat        # build release\Linkuu.exe with PyInstaller
│   └── Allow_Firewall.bat   # open the port for the local network (asks for admin)
├── release/
│   └── Linkuu.exe          # latest ready-to-run build
├── docs/
│   └── images/              # screenshots and logo used in this README
├── Start.bat                # run from source (auto-creates .venv on first run)
├── requirements.txt         # flask, customtkinter, zeroconf
├── LICENSE                  # MIT
└── README.md
```

Runtime data (`Linkuu_data/`), the virtual environment (`.venv/`) and build leftovers are ignored by git.

### How it works

- **Server:** [Flask](https://flask.palletsprojects.com/) runs on Werkzeug's threaded server in a background
  thread, so it can be started and stopped from the GUI. Downloads support HTTP range requests (resume and
  video seeking), and ZIPs are streamed without temporary files.
- **WebDAV:** a small built-in WebDAV class 1/2 server, at the plain address and at `/dav` (PROPFIND, GET, PUT, MKCOL, MOVE, COPY,
  DELETE, plus simple LOCK/UNLOCK for client compatibility) with no extra dependencies.
- **Web UI:** plain HTML, CSS and JavaScript embedded in `linkuu.py`, with no build step or external CDNs.
  It works offline on an isolated LAN.
- **Desktop UI:** [CustomTkinter](https://github.com/TomSchimansky/CustomTkinter).
- **Discovery:** [python-zeroconf](https://github.com/python-zeroconf/python-zeroconf) for mDNS/DNS-SD.
- **Packaging:** [PyInstaller](https://pyinstaller.org/) single-file, windowed build.

## Contributing

Contributions are welcome! Ideas that would fit well:

- Optional HTTPS with a self-signed certificate
- Optional PIN / approve-on-connect mode
- Image thumbnails in the web file list
- Translations (日本語 UI!)

Please keep the project **lightweight**: one file and few dependencies. Open an issue to discuss
bigger changes first. Before you send a pull request, run the app from source and check that
browsing, upload, download, rename and delete still work.

## License

[MIT](LICENSE). Free to use, modify and share.
