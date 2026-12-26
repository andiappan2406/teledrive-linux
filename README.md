# TeleDrive Linux

A fast, **data-safety-first** virtual cloud drive for Linux backed by your personal Telegram account (via MTProto / Telethon) — built as a Linux equivalent to Windows **Tele2Drive**.

## Key Features
- **Works as a real drive on Linux (WebDAV):** Mount `dav://127.0.0.1:8765/webdav/` natively in GNOME Files (Nautilus), KDE Dolphin, or Thunar with zero `sudo` needed (`gio mount`).
- **Modern Web Dashboard:** Drag-and-drop uploads, folders, rename/move, instant search, inline preview & range streaming (images, video, audio, PDFs).
- **Data-Safety First:**
  - **Chunked atomic uploads** (20 MB default, configurable up to 1500 MB) — reliable, resumable, low memory.
  - **SHA-256 verification** per chunk and per full file on every download and via the **Verify** button.
  - **Optional Client-Side AES-256-GCM Encryption** (scrypt key derivation + unique per-chunk nonce + AAD bound to `file_id` & `chunk_index`).
  - **Safe Trash (Recycle Bin):** Deleting never destroys remote Telegram chunks until you explicitly click **Delete Forever**. Overwriting an existing file also keeps the previous version in Trash.
  - **Disaster Recovery Manifest:** Your entire folder tree, file metadata, checksums, and Telegram message IDs are stored in SQLite (WAL mode, `synchronous=FULL`) **and** synced as a portable JSON manifest inside your Telegram channel. Even if you wipe your PC, you can rebuild your entire drive from Telegram alone.
  - **FloodWait backoff:** Automatically respects Telegram rate limits to protect your account.

## Quick Start

```bash
chmod +x start.sh
./start.sh
```

Your browser opens automatically at `http://127.0.0.1:8765/`.

### First-Time Setup (inside the Web UI)
1. Open **Setup & Security**.
2. Go to [my.telegram.org](https://my.telegram.org) → **API development tools** and copy your `api_id` and `api_hash`.
3. Save credentials, enter your phone number (with country code, e.g. `+91...`), click **Send Login Code**, and sign in (2FA supported).
4. Click **Create Private Channel** (e.g. `TeleDrive Linux Vault`) so your cloud files stay isolated from your chats.
5. *(Recommended)* Enable **AES-256-GCM Encryption** and **write down your passphrase safely**. If lost, encrypted files cannot be recovered.

## Mounting as a Drive in Linux
Open **Mount Drive** in the Web UI and click **Mount Now** (uses `gio mount`), or open your file manager manually:
- **GNOME Files (Nautilus):** Other Locations → `dav://127.0.0.1:8765/webdav/`
- **KDE Dolphin:** `webdav://127.0.0.1:8765/webdav/`
- **Thunar:** `Ctrl+L` → `dav://127.0.0.1:8765/webdav/`

## Disaster Recovery (If you reinstall Linux or change PCs)
1. Run `./start.sh`, log in with the same Telegram account, and select your vault channel.
2. Go to **Backup & Recovery** → **Recover Latest Manifest**.
3. Your entire folder structure and file index are rebuilt automatically from Telegram.

You can also export/import offline backups via CLI:
```bash
.venv/bin/python teledrive_cli.py export-manifest backup.json
.venv/bin/python teledrive_cli.py import-manifest backup.json
```

## Storage & Important Notes
- All app config, SQLite index, Telegram session, and local cache live in `~/.local/share/teledrive/` (override with `TELEDRIVE_DATA_DIR`).
- Never rely on any single free cloud service for irreplaceable data without a second backup.
- Run offline tests with:
  ```bash
  .venv/bin/pytest -v
  ```
