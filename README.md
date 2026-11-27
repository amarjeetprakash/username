# Auto NFT Username Assignment & Reclaim Bot

A hybrid **Telegram Bot (`python-telegram-bot`) + Owner MTProto Userbot (`Telethon`)** that lets the owner enter a user's phone number, send an assignment request for a collectible `@username` with a strict timeline, and automatically remove & reassign the username back to the `OWNER_ID` when the timeline expires.

## Assignment Format

Single-line command format:

```text
/assign <user_number> <@username> <timeline>
```

Examples:
- `/assign +1234567890 @coolname 7d`
- `/assign +919876543210 coolname 2h30m`
- `/assign 987654321 @coolname 30m` *(Telegram User ID also supported)*
- `/assign @alice @coolname 2026-12-01 18:00` *(explicit date/time in configured `TIMEZONE`)*
- `/assign +1234567890 @coolname 1d channel:-1001234567890` *(managed channel mode)*

Supported timeline units:
- `s` (seconds, min `10s`), `m` (minutes), `h` (hours), `d` (days), `w` (weeks), combinable like `1d12h30m`, or `YYYY-MM-DD HH:MM`.

Or use `/new` for an interactive step-by-step wizard.

## How It Works

1. **Owner sends `/assign`** (restricted strictly to `OWNER_ID`).
2. **Telethon Userbot** resolves the user's phone number (`ImportContactsRequest`, then cleans up the temporary contact) and sends the user a DM containing the `@username`, timeline, auto-reclaim terms, and a one-tap bot link (`https://t.me/<bot>?start=req_<token>`).
3. **User clicks Accept** inside the bot. The assignment moves to `active`, SQLite persists `expires_at`, and APScheduler schedules both a reminder and the auto-reclaim job.
4. **When the timeline expires** (or on `/reclaim`):
   - Cancels/revokes the active lease.
   - Executes automated reclaim via:
     - `FRAGMENT_WEBHOOK_URL` (if you connect an external TON/Fragment signer service), and/or
     - Telethon MTProto (`channels.ToggleUsernameRequest` if `channel:<id>` was used, and `account.ToggleUsernameRequest` to reactivate the collectible on the owner account).
   - Notifies the target user that their timeline ended and notifies `OWNER_ID` (with a direct `fragment.com/username/<name>` link if Fragment wallet confirmation is needed).
5. **Crash-safe recovery:** On startup, any active assignments that expired while the bot was offline are immediately reclaimed.

> **Note on Fragment / TON NFT Usernames:** You can configure direct Fragment web-session cookies (`FRAGMENT_STEL_SSID`, `FRAGMENT_STEL_TOKEN`, `FRAGMENT_STEL_TON_TOKEN` in `.env`) so the bot calls `fragment.com/api` directly for assignment & reclaim (verify anytime with `/fragment_check`), plug in a custom TON signer via `FRAGMENT_WEBHOOK_URL`, or use `channel:<id>` / assisted mode. Note that Fragment restricts browser-session assignments to destinations permitted by your logged-in Telegram/TON wallet session.

## Setup

1. Create and activate the virtual environment, then install dependencies:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and fill in:
   - `BOT_TOKEN` (from `@BotFather`)
   - `OWNER_ID` (your numeric Telegram ID from `@userinfobot`)
   - `API_ID`, `API_HASH`, `OWNER_PHONE` (from `https://my.telegram.org`)
   - *(Optional for direct Fragment API calls)* `FRAGMENT_STEL_SSID`, `FRAGMENT_STEL_TOKEN`, `FRAGMENT_STEL_TON_TOKEN` from `fragment.com` DevTools → Cookies
3. Sign in once with the owner Telegram account to create the Telethon session:
   ```powershell
   python scripts/login_session.py
   ```
4. Start the bot:
   ```powershell
   python main.py
   ```

## Owner Commands

- `/assign <user_number> <@username> <timeline>` — Send a username assignment request
- `/new` — Interactive assignment wizard
- `/format` — Show the assignment format and examples
- `/list` — List pending & active assignments with Reclaim/Cancel buttons
- `/reclaim <id_or_@username>` — Immediately remove and reassign to `OWNER_ID`
- `/extend <id_or_@username> <duration>` — Extend an active assignment timeline
- `/cancel <id_or_@username>` — Cancel a pending request (or reclaim if active)
- `/status <id_or_@username>` — Show detailed assignment status
- `/fragment_check` — Verify whether your Fragment session cookies are active

## Running Tests

```powershell
pytest -v
```
