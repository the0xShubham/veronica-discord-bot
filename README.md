# Veronica Discord Bot

A private Discord bot with an AI chat persona, moderation slash commands, Instagram/Reddit link embeds, and a built-in web dashboard. Built for a small group of friends' servers, with a strong focus on access control.

**Tech stack:** Python 3.12, discord.py 2.x, aiohttp, SQLite, yt-dlp, ffmpeg, Docker, GitHub Actions, AWS EC2 (systemd)



## Features

- **AI chat (Veronica):** replies in casual Hinglish when mentioned or replied to. Groq is the primary provider with automatic Gemini failover, per-user cooldowns, a global requests-per-minute cap, and a persona you can edit in `persona.md`.
- **Moderation:** slash commands for kick, ban, unban, timeout, warn, clear, slowmode, lock/unlock, and role management, with role-hierarchy safety checks and five configurable log streams (welcome, leaves/kicks, admin, deleted messages, edited messages).
- **Link embeds:** Instagram and Reddit links are expanded through a fallback chain, ending in `yt-dlp` uploads that are compressed with ffmpeg to fit Discord's upload limit.
- **Web dashboard:** per-server log channels, a live embed designer with test-send, AI settings, a warnings viewer, and a password-protected admin panel (approved servers, cookies, API keys, diagnostics, live logs).
- **Locked down by design:** admin allowlist, server allowlist (optionally auto-leaves unknown servers), silent DM refusal for non-admins, CSRF-protected dashboard with signed sessions and login rate limiting.
- **Deployment-ready:** systemd service with hardening options, Dockerfile, and a CI pipeline that runs `py_compile` and `pytest`.

## About this project

Built with AI-assisted development (Google Antigravity). I designed the features, configured, tested, and deployed it to AWS EC2 myself.

## Project structure

| File | Purpose |
| --- | --- |
| `bot.py` | Entry point, Discord intents, event handlers, command tree setup |
| `config.py` | `.env` / environment parsing, with live overrides from the dashboard |
| `permissions.py` | Admin allowlist (`ADMIN_USER_IDS`), server allowlist (`ALLOWED_GUILD_IDS`), role and target safety checks, DM server resolution |
| `moderation.py` | Slash commands, mod-log embeds, and the customizable embed templates |
| `ai.py` + `persona.md` | Persona prompt, chat history builder, Groq -> Gemini failover, cooldowns, rate cap |
| `social.py` | Instagram (`ddinstagram` embed fixer -> `yt-dlp` -> plain link) and Reddit (Discord embed -> `yt-dlp` -> `og:image`/oEmbed -> plain link) |
| `db.py` | SQLite storage: warnings, log channels, per-server AI settings, embed templates, admin overrides |
| `dashboard.py` | aiohttp web dashboard (servers page and admin panel) |
| `server_bot.py` | Thin wrapper that runs `bot.main()` |
| `deploy/` | `ec2-setup.sh`, `veronica.service` (systemd), optional `nginx-veronica.conf` |
| `tests/` | Unit tests for permissions, config parsing, AI failover/cooldowns/trimming, database, and social helpers |
| `Dockerfile`, `render.yaml` | Container build (includes ffmpeg) and an optional Render blueprint |

## Slash commands

**Admins only** (users listed in `ADMIN_USER_IDS`; most also work from a DM with a `server` option):

- Moderation: `/kick`, `/ban`, `/unban`, `/timeout`, `/warn`, `/warnings`, `/clearwarnings`, `/clear`, `/slowmode`, `/lock`, `/unlock`
- Roles and staff: `/addrole`, `/removerole`, `/dm`
- Logging: `/setlog`, `/setmodlog`, `/logsettings`

**Anyone in an allowed server:** `/serverinfo`, `/help`. To chat, mention `@Veronica` or reply to one of her messages.

## Discord Developer Portal setup

1. Create an application and bot in the [Discord Developer Portal](https://discord.com/developers/applications).
2. Under **Bot**, turn **OFF** **Public Bot** so only you can invite it, and enable both **Privileged Gateway Intents**:
   - **Server Members Intent** (welcome messages, member lookup/autocomplete)
   - **Message Content Intent** (link embeds and AI chat)
3. Under **OAuth2 -> URL Generator**, select the scopes `bot` and `applications.commands`.
4. Tick **only** these bot permissions (**never** Administrator): View Channels, Send Messages, Read Message History, Embed Links, Attach Files, Use Slash Commands, Manage Messages, Manage Roles, Manage Channels, Kick Members, Ban Members, Moderate Members. Optional: View Audit Log (shows which moderator performed kicks and bans done through Discord's UI).
5. After inviting the bot, go to **Server Settings -> Roles** and drag the bot's role **above** any roles it needs to assign, remove, or moderate.

## Configuration

Copy `.env.example` to `.env` and fill it in. Never commit `.env`, `*cookies*.txt`, or `*.db`; all are in `.gitignore`.

| Variable | Notes |
| --- | --- |
| `DISCORD_TOKEN` | Required |
| `ADMIN_USER_IDS` | Comma-separated Discord user IDs; the single source of truth for admin access, including DMs |
| `ALLOWED_GUILD_IDS` | Comma-separated server IDs the bot may operate in |
| `AUTO_LEAVE_UNALLOWED_GUILDS` | `true` makes the bot leave any server not on the list |
| `GROQ_API_KEY`, `GEMINI_API_KEY` | AI providers (Groq primary, Gemini fallback) |
| `DASHBOARD_PASSWORD`, `ADMIN_DASHBOARD_PASSWORD`, `DASHBOARD_SESSION_SECRET` | Three **different** random values of 20+ characters |
| `DASHBOARD_HOST` | Keep `127.0.0.1` and reach the dashboard over an SSH tunnel |
| Optional | Log channel IDs (or use `/setlog`), `AI_ALLOWED_CHANNEL_IDS`, cooldowns, `MAX_UPLOAD_MB`, `IG_COOKIES_FILE` / `REDDIT_COOKIES_FILE` (spare accounts only), optional Discord OAuth2 sign-in for the dashboard |

Generate a random secret with:

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(24))'
```

You can change Veronica's tone anytime in `persona.md` without touching the Python code.

## Run locally

**Windows (PowerShell)**

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
# Edit .env with your real IDs and keys
python bot.py
```

**Linux / macOS**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env with your real IDs and keys
python3 bot.py
```

The dashboard is then available at `http://localhost:8080` (set `DASHBOARD_PASSWORD` first).

## Web dashboard

The dashboard runs inside the same process as the bot, so it sees live Discord servers and channels and writes settings straight to SQLite.

**Servers page (`/`)**
- Log and welcome channels per server, with live channel dropdowns and permission checks
- Embed designer: colors, titles, descriptions, footers, and placeholders, with a live preview and test-send
- Veronica AI settings per server (everyone vs admins only, allowed channels)
- Recent warnings with a per-user clear button

**Admin section (`/admin`)**, protected by a second passphrase (`ADMIN_DASHBOARD_PASSWORD`)
- Approved servers (add, remove, reset to `.env`) applied live
- Spare-account cookie upload, paste, and delete (never displayed after saving)
- AI providers: live test, cooldown reset, and key/model updates
- Upload cap, cooldowns, and Instagram embed-fixer settings
- Diagnostics (gateway latency, uptime, yt-dlp and ffmpeg status, slash-command sync) and a live log tail

## Deploy to AWS EC2

Ubuntu 22.04/24.04 or Amazon Linux 2023.

1. Launch an instance (for example `t3.micro` or `t4g.micro`) with an **encrypted EBS volume**.
2. In the Security Group, allow only inbound TCP `22` from your IP. **Do not open port 8080.**
3. SSH in and clone the repo:
   ```bash
   sudo mkdir -p /opt/veronica && sudo chown "$USER:$USER" /opt/veronica
   git clone https://github.com/the0xShubham/veronica-discord-bot.git /opt/veronica
   cd /opt/veronica
   chmod +x deploy/ec2-setup.sh
   ./deploy/ec2-setup.sh
   ```
   The script installs Python and ffmpeg, creates `.venv`, installs the requirements, creates `.env`, and registers the systemd service.
4. Edit `/opt/veronica/.env` (see [Configuration](#configuration)). Set `AUTO_LEAVE_UNALLOWED_GUILDS=true` and `DASHBOARD_HOST=127.0.0.1`, then check permissions: `chmod 600 .env veronica.db* *cookies*.txt`.
5. Start the service:
   ```bash
   sudo systemctl enable --now veronica
   journalctl -u veronica -f
   ```
6. Open the dashboard through an SSH tunnel from your computer, then visit `http://127.0.0.1:8080`:
   ```bash
   ssh -N -L 8080:127.0.0.1:8080 <user>@<ec2-public-ip>
   ```
7. Keep the OS and ffmpeg updated (`sudo apt-get update && sudo apt-get upgrade -y`, or enable `unattended-upgrades`).

**Update later:**

```bash
cd /opt/veronica && git pull && .venv/bin/pip install -r requirements.txt && sudo systemctl restart veronica
```

**Docker alternative:**

```bash
docker build -t veronica-bot .
docker run -d --name veronica --restart unless-stopped --env-file .env \
  -p 127.0.0.1:8080:8080 -v veronica_data:/var/data -e DB_PATH=/var/data/veronica.db veronica-bot
```

> Run only **one** instance per bot token. Two copies would each reply to messages and double-log.

## Privacy note

Messages Veronica reads to generate a reply (in admin DMs, or the last `AI_HISTORY_MESSAGES` messages of an allowed channel when she is mentioned or replied to) are sent to the configured AI providers (**Groq** primary, **Google Gemini** fallback). Do not share sensitive secrets in channels where Veronica is active, and check each provider's data policy.

The Instagram and Reddit features can use cookies from **spare accounts only**. They are stored on the server, ignored by git, and never shown again after upload.

## Tests and CI

```bash
pytest
python -m py_compile bot.py config.py dashboard.py permissions.py moderation.py ai.py social.py db.py server_bot.py
```

GitHub Actions (`.github/workflows/ci.yml`) runs the same `py_compile` check and `pytest -v` on every push and pull request.

## Manual verification checklist

- [ ] **Admin DM works:** an ID in `ADMIN_USER_IDS` DMs Veronica and she replies in character; `/help` works.
- [ ] **Non-admin DM ignored:** the message is silently ignored, and any slash command in a DM returns "This command is not available."
- [ ] **`/ban` from a DM:** the admin picks `server` and `member` from autocomplete; the member is banned and the mod-log records who, what, and why.
- [ ] **Groq falls back to Gemini:** set `GROQ_API_KEY=invalid` temporarily and `@Veronica` in an allowed channel; she still replies via Gemini with no stack traces.
- [ ] **Instagram reel / image / carousel:** the embed fixer is tried first, then `yt-dlp` uploads up to 4 items under `MAX_UPLOAD_MB`, or a plain link embed is used.
- [ ] **Reddit link:** Discord's own embed is respected if present; otherwise `yt-dlp`, `og:image`/oEmbed, or a plain link embed is used.