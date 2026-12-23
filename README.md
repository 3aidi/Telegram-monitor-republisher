# Telegram Channel Monitor & Auto-Republisher (Financial, Crypto & Streaming Accounts)

An automated, robust Telegram channel monitor and republisher for digital accounts and subscriptions (Netflix, Spotify, Bybit, Crypto.com, Binance, Buddybank, Wise, Revolut, Hetzner, etc.). It monitors a network of supplier channels, cleans and filters listings, flags stolen/cracked accounts, removes emojis, and republishes clean formatted listings to your destination channel with your contact handle for buyer direct messages. Published posts carry a static `Price DM` footer — prices are negotiated in DMs, never republished.

---

## Key Features

1. **Multi-Supplier Monitoring**: Listen to multiple source channels simultaneously using Telethon MTProto. Source channels can be **usernames** (`@channel`) or **numeric channel IDs** (`-1001234567890`).
2. **Emoji Stripping & Cleaning**: Strips all emojis while preserving account specs, durations, and details.
3. **Smart Platform & Intent Extraction**:
   - **Streaming & Watching**: Netflix, Spotify, YouTube Premium, Disney+, Hulu, Prime Video, Apple TV, IPTV, etc.
   - **Crypto Platforms**: Bybit, Crypto.com, Binance, KuCoin, OKX, Coinbase, Kraken, Bitget, etc.
   - **Financial, Neobanks & Payment Gateways**: Buddybank, Indexo, Revolut, Wise, PayPal, Stripe, Payoneer, Skrill, Neteller, Shopify, etc.
   - **Cloud, VPS & KYC**: Hetzner, ChatGPT / OpenAI, AWS, DigitalOcean, OVH, etc.
   - **Category Filtering**: Optionally route specific categories (e.g. `kyc,neobank,exchange`) to manual review via `BLOCKED_PLATFORM_CATEGORIES` in `.env`.
4. **Robust Price Parsing**:
   - Handles thousands separators (`$1,200` → 1200), suffix currencies (`1,200$`), decimal-comma prices (`12,50€` → 12.50), and `price:`/`rate:` prefixes.
   - Falls back to the raw message text so prices placed next to emoji badges are not missed.
5. **Intent Detection**:
   - Detects buy/sell intent: `WTB`, `want to buy`, `wts`, `for sale`, `fs`, `selling`, `buying`, `need`, `available`, etc.
   - Listsings without a price but with a DM/contact signal are routed to manual review.
6. **Stolen / Hacked Account Keyword Blocklist**:
   - Rejects listings with keywords indicating illicit access (`hacked`, `cracked login`, `no email`, `stolen`, `dump`, `no recovery info changed`).
   - Logs matched keywords to SQLite for audit.
7. **Idempotent Storage & Deduplication**:
   - A unique index on `(supplier_id, source_message_id)` guarantees no source message is ever processed twice.
   - Fingerprint-based 8-hour duplicate detection using `(normalized text, price)`, plus a 100s quarantine hold so a burst of identical re-posts is fully present before the first one is decided, plus a 3-hour memory of admin rejections.
   - Dedup is exact (SHA1 of the normalized text). A re-post that changes a price, an emoji, or a word is treated as a new listing.
8. **Contact / DM Footer**:
   - Adds `📞 Contact : @username` to the footer of every republished post so buyers can contact you directly.
   - Price is always shown as the static `Price DM` — never republished, negotiated privately.
9. **Admin Approval Bot**:
    - Inline `[Approve]` and `[Skip]` buttons for ambiguous listings.
    - **Photo listings never auto-publish**: any post with a photo (albums included, as one listing) waits in Pending with the image shown on the review card; approving publishes the post with its photo(s).
    - `/preview <id>` shows the exact formatted post before publishing.
10. **Publish Reliability**:
    - Retry with exponential backoff, automatic FloodWait sleep, and destination throttling.
    - Approved listings are never double-published (`published_message_id IS NULL` guard).
11. **Message Edit & Deletion Handling**:
    - Source message edits update the published post in real-time (with a no-op guard).
    - Source message deletions are safely logged while keeping published posts intact for manual review.
12. **Error Recovery & Logging**:
    - Auto-reconnect loop with capped backoff.
    - Console output + rotating log file (`monitor.log`, 5MB max, 5 backups).
    - Full `audit_log` table for actions (auto-publish, admin approve/skip, edits, blocklist rejections).

---

## Project Structure

```
├── main.py                  # Main entry point & background orchestration engine
├── admin_bot.py             # Admin bot hub, client setup, and callback dispatcher
├── add_forwarder.py         # Root convenience wrapper for scripts/add_forwarder.py
├── test_system.py           # Test suite aggregator (348+ automated tests in tests/)
│
├── admin/                   # Admin bot commands, wizards, UI builders, and callbacks/
├── core/                    # Core runtime, configuration, and UI text constants
├── domain/                  # Country flag custom-emoji catalog and detection
├── pipeline/                # Ingest, evaluation, publishing, workers, filters, parser, rules
├── services/                # AI rephraser, FSM state, publish guard, forwarders manager
├── storage/                 # Database facade (storage/db.py) and domain SQL repositories
├── tests/                   # Split unit & handler-level test modules (13 modules)
│
├── docs/                    # In-depth architectural & operational documentation
│   ├── ARCHITECTURE.md      # Authoritative architectural blueprint & invariants
│   ├── ONBOARDING.md        # Operations & developer onboarding guide
│   └── CHANGES.md           # History of fixes, improvements, and schema migrations
│
├── scripts/                 # Operational and deployment helper scripts
│   ├── add_forwarder.py     # Interactive CLI tool to authenticate forward accounts
│   ├── run.ps1              # Local startup safety script (checks AWS status)
│   ├── start_aws.ps1        # Remote AWS bot start controller
│   └── stop_aws.ps1         # Remote AWS bot stop controller
│
├── .env.example             # Template for environment variables
└── requirements.txt         # Project Python dependencies
```

---

## Documentation

* 📖 **[Architecture Guide](docs/ARCHITECTURE.md)**: System invariants, dual-client MTProto architecture, processing pipeline, and worker lifecycle.
* 🚀 **[Onboarding Guide](docs/ONBOARDING.md)**: Step-by-step developer setup, Telegram API credentials, and AWS deployment.
* 📝 **[Changelog](docs/CHANGES.md)**: Historical evolution, audit findings, and schema versions.


---

## Setup & Installation

### 1. Virtual Environment

```powershell
# Windows (PowerShell)
python -m venv venv
.\venv\Scripts\Activate.ps1
```

```bash
# macOS / Linux
python3 -m venv venv
source venv/bin/activate
```

### 2. Install Dependencies

```bash
pip install -r requirements.txt
```

### 3. Configure `.env`

Copy `.env.example` to `.env`:

```powershell
Copy-Item .env.example .env
```

Edit `.env` with your credentials (see `.env.example` for the full list with comments):

```env
# Telegram MTProto User API (https://my.telegram.org)
API_ID=12345678
API_HASH=0123456789abcdef0123456789abcdef

# Destination Channel where listings will be posted
DEST_CHANNEL=@your_destination_channel

# Monitored Source Channels (comma-separated usernames OR numeric channel IDs)
# ⚠️ OPTIONAL — can be left empty! A fresh deployment starts fine with 0 sources
#    and the admin adds every channel via the admin bot's Sources menu (Add
#    Source, or forward a message from a private channel/group).
#    When set, it is READ ONLY ONCE — on the very first startup with an EMPTY
#    supplier database. After that the database is the single source of truth:
#    manage sources exclusively via the admin bot's Sources menu. Editing this
#    list later has NO effect (and a deleted source will never silently
#    reappear) unless /reseed_from_env is run manually.
SOURCE_CHANNELS=@channel_one, -1003340459479

# Admin Bot Token (from @BotFather)
BOT_TOKEN=123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ

# Your personal Telegram User ID (numeric, from @userinfobot)
ADMIN_USER_ID=123456789

# Contact handle for buyers to DM you
CONTACT_USERNAME=@your_username

# Optional extras:
# BLOCKED_PLATFORM_CATEGORIES=
# DB_PATH=monitor.db
# PUBLISH_INTERVAL=1.5
# PUBLISH_MAX_RETRIES=4
# BACKFILL_ON_START=0
```

> **Migrating an existing database**: `storage/db.py` (`storage/repositories/base.py`) auto-migrates older databases on startup (`PRAGMA user_version`). It adds new columns, removes pre-existing duplicate rows (keeping the newest), and creates unique indexes.
>
> **`SOURCE_CHANNELS` one-time seeding**: entirely optional — a fresh deployment can start with it empty and have the admin add every source through the bot's Sources menu. When set, it is read once on the first startup against an empty supplier database, and on a DB that already has supplier rows (e.g. your existing production DB) the bot detects non-empty supplier data and marks `.env` as "already seeded" **without** re-adding anything — previously deleted sources stay deleted and nothing is duplicated. From then on, `.env` is never consulted for suppliers again. Only `/reseed_from_env` re-reads it, deliberately. Starting with 0 suppliers logs a warning and runs normally (bot monitors nothing until sources are added).

---

## Running the Application

### Option A: Unified Runner (Recommended)

Runs the Telegram listener and the Admin Bot together in a single process:

```powershell
.\run.ps1
# or:
python main.py
```

*Note on First Run:* Telethon will prompt you once in the terminal for your phone number and login code to create `monitor_session.session`. Subsequent runs will connect automatically.

### Option B: Manual / Admin-Only Mode

If you want to run the admin bot and user session for manual approvals without channel ingestion or auto-publishing:

```powershell
python main.py --manual
```

---

## Admin Bot Commands

Message your bot directly on Telegram (only authorized for `ADMIN_USER_ID`):

| Command | Description | Example |
| :--- | :--- | :--- |
| `/suppliers` | List all monitored suppliers and active status | `/suppliers` |
| `/addsupplier <channel>` | Add and activate a new channel (username or numeric ID) | `/addsupplier @kycgroupke` |
| `/removesupplier <channel>` | Permanently delete a channel (history kept) | `/removesupplier @kycgroupke` |
| `/dedupe_suppliers` | Merge duplicate supplier rows (same real channel) | `/dedupe_suppliers` |
| `/reseed_from_env` | Manually re-import `SOURCE_CHANNELS` from `.env` once (confirm required) | `/reseed_from_env` |
| `/status` | View today's stats (processed, published, skipped breakdown) | `/status` |
| `/pending` | Review and approve ambiguous listings | `/pending` |
| `/preview <id>` | Preview the formatted post before publishing | `/preview 15` |
| `/headers` | Manage the pool of custom-emoji post headers (add, delete) | `/headers` |
| `/setchannel <channel>` | Change main destination channel dynamically without restart | `/setchannel @mychannel` or forward a post |

### Post Headers (custom emoji)

Every post is built as:

```
#12
WTB
<blank>
BYBIT
<blank>
<body lines>
──────────
🤑 Price  DM
📞 Contact  : @yourhandle
```

The **header** is a line of exactly 3 Telegram **custom emoji** (no spaces) that you
manage yourself — the AI does not write it and there is no built-in default.

* **The one entry point:** `/headers`. It lists every saved header and echoes it with
  its real emoji so you can check it renders. Tap 🗑 on a row to delete it, or ➕
  **Add Header** to add another — the ➕ row then asks for the 3 custom emoji spelling
  `WTB` as your very next message. They must be real *custom* emoji (the kind with a
  document id), not ordinary ones. Spaces and line breaks between them are fine; any
  other text (a price, a link, a sentence) is rejected rather than half-saved, and a
  rejected capture hands you the ➕ row back so you can simply try again.

  There is deliberately **no Headers button** on the Home screen and **no `/addheader`**
  command — everything happens inside `/headers`, so Home stays a short list of the
  things that get touched constantly and there is only one thing to remember.
* **Random, but sticky:** when a listing is first rendered the bot picks one header
  at random from the pool and pins it to that listing, so the preview you approve is
  byte-for-byte the post that ships. Editing, retrying, or recovering a claim reuses
  the same header; it is never re-rolled.
* **No headers yet:** until you add one, posts go out with **no header line** at all —
  the `#N` banner and the uppercase platform line still render normally.
* Deleting a header does not rewrite history: already-published posts keep the emoji
  they went out with, and a listing still pinned to a deleted header is re-pinned to
  a remaining one (or to nothing) on its next render.

### Ambiguous Listing Approval Flow

When a source message contains a valid platform and price but lacks an explicit WTB/FS keyword:

1. The listing is saved with status `pending_approval`.
2. The Admin Bot sends an alert to your Telegram with post details.
3. Tap **[✅ Approve]** to republish the listing immediately to `DEST_CHANNEL`.
4. Tap **[⏭️ Skip]** to leave it in `/skipped` for later (never published).

If the bot cannot publish (e.g. temporary error), the listing is marked `approved` and the background worker publishes it automatically.

---

## Running Tests

Run the unit test suite to verify parsing, database, filters, handlers, and migrations:

```powershell
python -m unittest test_system
```

# to update code on server with libs updates

ssh -i .\tele-monitor.pem ubuntu@<your-ec2-ip>
cd tele-monitor
venv/bin/pip install <package-name>
sudo systemctl restart tele-monitor
