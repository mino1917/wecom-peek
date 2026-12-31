# WeCom Peek · Hover to Preview Unread WeCom Messages

> Hover over an unread conversation to read the unread messages **without opening it — no read receipt is triggered**. You decide whether to click in after seeing what was said.

Languages: [简体中文](README.md) | **English**

![platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-3B6CF6)
![python](https://img.shields.io/badge/python-3.11-3776AB?logo=python&logoColor=white)
![license](https://img.shields.io/badge/license-MIT-green)
![local only](https://img.shields.io/badge/data-100%25%20local-red)

<p align="center">
  <img src="docs/demo.gif" alt="Hover preview demo (fake data)" width="760">
</p>

---

## Why

In WeCom (WeChat Work) PC, a busy group can flood you with dozens of messages. The only way to see them is to open the conversation — and the moment you do, the sender sees "read".

WeCom Peek changes that: **rest your mouse on an unread conversation for 0.35 s** and a card pops up next to it listing the unread messages with sender, time and text. Read them first, then decide whether to open the chat. **Nothing is clicked, no read receipt is triggered.**

## Features

- **Hover to preview** — OCR only identifies the conversation name under your cursor to match it against the local database; message bodies come from the local message store, not from the screen
- **No read receipts** — no clicks, no synthetic mouse/keyboard input, no injection into WeCom
- **100% local** — everything is processed on your machine, **zero network requests**, nothing is uploaded
- **Fast** — message bodies are fetched on demand only after you dwell on a conversation: **4.3 ms** average (28 ms worst). Idle background refresh is a single `stat` every 0.5 s (0.2 ms)
- **Tray desktop app** — tray icon plus a settings window (hover dwell time, card width, font scale, list preview line, start with Windows) and a pause toggle
- **Non-intrusive card** — always-on-top but never steals focus (`WS_EX_NOACTIVATE`); stays visible while the mouse is over the card
- **Packaged build** — one command builds a portable exe (~250 MB, OCR models and runtime bundled)

## Screenshots

| Preview card (fake data) | Settings |
| --- | --- |
| ![card](docs/card_demo.png) | ![settings](docs/settings_demo.png) |

## How it works

WeCom Peek never touches WeCom's UI logic. It only does two things: **find out which row the mouse is on** and **read the local encrypted message database without modifying it**.

```mermaid
flowchart LR
    subgraph UI["Hover detection (read-only screen capture)"]
        A[Mouse rests on conversation list] --> B[PrintWindow captures the window]
        B --> C[OCR reads the hovered row<br/>name / preview / time / red unread badge]
        C --> D[Fuzzy-match against the conversation table]
    end
    subgraph DB["Local message DB (read-only decrypt)"]
        W[WeCom message.db + WAL] -. incremental sync every 0.5s .-> S[Local decrypted copy<br/>+ sidecar index]
        S --> G[Look up message_id by conversation + server_id]
    end
    D --> E{Unread conversation?}
    E -- yes --> F[Dwell >= 0.35s]
    F --> G --> H[Fetch bodies by primary key] --> I[Show preview card]
    E -- no --> I
```

Key design points:

1. **wxSQLite3 page decryption** — `session.db` / `message.db` in WeCom 4.x are page-level AES-128-CBC encrypted SQLite databases (`page_key = MD5(raw_key ‖ LE32(page_no) ‖ "sAlT")`); see [`app/dbcrypto.py`](app/dbcrypto.py).
2. **Key acquisition** — on first run, the 16-byte raw key is located in the memory of `WXWork.exe` and verified against page 1 ciphertext ([`app/keyfind.py`](app/keyfind.py)). It is then cached in `data/key_store.json` and process memory is never read again.
3. **Incremental sync** — `message.db` has ~1.6M rows / 1.1 GB, so the background thread never scans the message body table. It only decrypts the small `session.db` for unread state, patches new `message.db-wal` frames onto the local plaintext copy, and maintains a sidecar index `(conversation_id, server_id) → message_id` ([`app/dbsource.py`](app/dbsource.py)).
4. **On-demand bodies** — only after the mouse dwells on the same conversation does it query the index once and fetch bodies by primary key, returning in milliseconds.
5. **Row recognition** — no hard-coded UI coordinates. Each capture first auto-detects the two full-height vertical dividers between "nav rail | conversation list | chat pane", then OCRs only a horizontal strip inside the list column around the cursor (~±62 px × scale, ~0.1 s). Boxes are clustered into rows vertically; the row nearest the cursor is taken, and its first line (the conversation name) is fuzzy-matched against the local conversation table (suffix/parenthesis stripping, prefix, similarity). Unread state and counts come straight from the DB table `unread_conversation_table`, not from red-pixel detection. The scale factor is derived from the list column width (240 × scale), so 100% / 125% / 150% scaling and sidebar-width differences between WeCom versions all adapt automatically.

## Performance (measured)

WeCom PC 4.1.28, Windows 11, message.db 1,624,213 rows / 1.1 GB.

| Operation | Time |
| --- | --- |
| First full decrypt of message.db baseline | ≈ 14–46 s (depends on whether WeCom is checkpointing) |
| First sidecar index build (1.62M rows) | ≈ 18–34 s |
| Subsequent launches | a few seconds (if WeCom has just checkpointed, the baseline is rebuilt in the background in ~15–70 s; old data stays usable) |
| Idle CPU (not hovering) | ≈ 0.5% of one core (138 MB RAM) |
| Mouse moving across the list | no capture, no OCR (0 runs) |
| One recognition after the cursor settles (capture + cached dividers + strip OCR + name match) | ≈ 0.2–0.35 s, once per stop |
| Refresh while resting on a row | every 0.22 s only a capture + pixel fingerprint (~15 ms); OCR re-runs only when the strip changes or every 2.5 s |
| On-demand unread body fetch | 4.3 ms avg, 28 ms worst |
| Resident memory | ≈ 140 MB |

## Quick start

### Option 1: Download the exe (recommended for regular users)

Go to [Releases](../../releases) and download the latest asset (currently `WeComPeek-v0.1.2-win-x64.zip`). Extract it to a **writable folder** (Desktop or any drive), then double-click `WeComPeek.exe`.

- First run takes ~1–2 minutes (acquire key → decrypt DB → build index). The tray menu shows progress and turns to "运行中" (running) when ready
- Requires WeCom PC to be running and logged in
- There is no window; the icon lives in the system tray (bottom-right, possibly under `^`). Right-click it for the menu
- The exe is unsigned and may be blocked by SmartScreen or antivirus — allow it manually (reading WeCom process memory on first run can look suspicious to security software)

### Option 2: Run from source

```powershell
pip install -r requirements.txt
python app/wecom_peek.py
```

Or double-click `start_wecom_peek.bat`. Requires Python 3.11 (Windows x64).

### Build the exe yourself

```powershell
pip install pyinstaller
python scripts/build_exe.py
# output: dist/WeComPeek/WeComPeek.exe
```

## Usage

- Hover over an **unread** conversation in the left list of WeCom; after the dwell time (default 0.35 s) a card pops up on the right
- The card stays while your mouse is over it and hides ~0.7 s after you move away
- Right-click the tray icon: status / pause·resume preview / settings… / open data folder / quit
- Settings: hover dwell time, card width, font scale, show list preview line, start with Windows

## Privacy & security

- **Zero network**: no network calls anywhere in the code; everything under `data/` stays on your machine
- **No injection, no control**: no synthetic mouse/keyboard events, no hooks, no modifications to WeCom files
- **Data folder** (`data/` next to the program):
  - `key_store.json` — local message DB key (cached after first acquisition)
  - `work/<account>/` — decrypted local copy and index, ~1.2 GB
  - `settings.json` / `app.log` — settings and log
- **Never share the `data/` folder**: it contains your key and decrypted chat history

## FAQ

**Why is the first launch slow?**
That's expected: it performs a one-time full decrypt and index build (1–2 minutes). Later launches take a few seconds. If WeCom happens to be checkpointing at that moment the baseline check may fail once; the app retries automatically.

**Does it put my PC or WeCom at risk?**
The app is read-only: it reads the WeCom window image and local database files, and scans WeCom process memory once on first run to find the key. It does not modify WeCom, intercept messages, or use the network. Extra cost: ~150–180 MB RAM and 1.2 GB disk.

**Which versions are supported?**
Fully tested on **WeCom PC 4.1.28 / Windows 11 / 150% scaling** only. List geometry is scaled by window DPI (100% / 125% not yet tested). Major WeCom upgrades may change the data format or layout and break the tool — issues are welcome.

**How are non-text messages shown?**
Images, stickers, files and voice messages appear as type placeholders such as `[图片]` (image) or `[文件]` (file).

**Why does a conversation sometimes fail to match?**
Truncated names, special suffixes or occasional OCR misreads can cause misses. The card then says so and falls back to showing the list preview line.

**Hover does nothing at all — what now?**
First check the first line ("status") of the tray right-click menu: it should say `运行中` (running). The first run takes ~1–2 minutes to acquire the key, decrypt and index, and shows no message bodies during that time. If the status is `运行中` but no card appears: right-click the tray icon → "诊断（导出窗口截图）" (Diagnose). The app writes `report.txt` (window geometry, DPI, OCR results) and `window.png` (full-window screenshot, which may contain your chat list) to `data\diag\`; attach both to an issue. The usual cause is a display-scaling factor, WeCom version or sidebar width that differs from the tested 150% layout.

## Disclaimer

- This project is for **personal learning, research and self-use only**, to view unread messages of **your own account** on your own machine.
- Do not use it for unauthorized access, stealing others' data, or any illegal purpose.
- Using this tool may violate WeCom's terms of service. You bear all consequences; the author makes no warranty about accuracy or availability.
- WeCom is a trademark of its owner; this project is not affiliated with Tencent.

## License

[MIT](LICENSE) © 2026 mino1917

If this tool saves you a few awkward "read" receipts, a ⭐ Star is the best way to support it.
