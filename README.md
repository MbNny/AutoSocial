# AutoSocial — Self-hosted Social Media Publisher & Scheduler

A self-hosted social media scheduling, media auto-fetching, deduplication, and analytics dashboard built with **FastAPI**, **APScheduler**, and **SQLite**. Designed to run in Docker on a NAS (Synology, Unraid, etc.) or any Linux box.

> The web UI is in **Simplified Chinese**. Code comments and this README are in English.

## Features

- **Buffer GraphQL API publishing**: Schedule text, images, and videos to X, Threads, Instagram, Facebook Pages, LinkedIn, and TikTok channels connected to one or more Buffer organizations. No browser automation.
- **Bluesky direct publishing (AT Protocol)** using App Passwords: link/hashtag facets, auto-compressed images, video upload via `video.bsky.app`, and adult/sensitive self-labels.
- **Telegram direct publishing**: send media from your library to Telegram channels or chats through your own bot.
- **Media auto-watch engine**:
  - Recursive folder scanning (skips `@eaDir`, `#recycle`, and hidden files).
  - SHA-256 deduplication so the same file is never posted twice to an account.
  - `ffprobe` video duration filter (skips videos longer than 140 s).
  - Interval scheduling (`minutes` / `hours` / `days` / `weeks` / `months`) with overnight active windows (e.g. `20:00~01:00`), or fixed daily time slots.
- **Content & AI tools**: multi-caption `---` pools, categorized caption library with cooldowns, version history, and AI copywriting / posting plans (OpenAI or Google Gemini, your own key).
- **Queue, history & analytics**: pending queue, searchable history, engagement syncing, and top-media rankings with one-click repost.
- **Users & roles**: built-in admin account plus operator/viewer users with per-page permissions (HTTP Basic Auth).
- **Restricted public media relay**: short-lived tokens at `/public-media/{token}` (`GET`, `HEAD`, HTTP `Range`) so Buffer can fetch your media over HTTPS while everything else stays behind the login.

## Requirements

- Docker and Docker Compose v2
- A folder with your images/videos that the container can read
- At least one publishing target:
  - **Buffer**: a Buffer account with an API key (Buffer → Settings → API). For media posts you also need a public HTTPS URL that points to this app (see *Media relay* below).
  - **Bluesky**: a handle and an [App Password](https://bsky.app/settings/app-passwords).
  - **Telegram**: a bot token from `@BotFather`, with the bot added to your channel/chat.
- Optional: an OpenAI or Gemini API key for the AI features.

## Quick start

```bash
git clone https://github.com/MbNny/autosocial.git
cd autosocial
cp docker-compose.example.yml docker-compose.yml
cp .env.example .env
# edit .env: set AUTOSOCIAL_ADMIN_PASSWORD and AUTOSOCIAL_TZ
# edit docker-compose.yml: change "/volume1" to your media folder
docker compose up -d --build
```

Open `http://<host-ip>:8090`, sign in as `admin` with the password from `.env`, then add your Buffer API key, Bluesky account, or Telegram bot under **Settings**.

## Configuration

All settings are environment variables (put them in `.env`, which Compose reads automatically):

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `AUTOSOCIAL_ADMIN_PASSWORD` | **yes** | – | Password of the built-in admin account. Without it (and with no users created) every admin route returns 503. Can be changed later in the UI. |
| `AUTOSOCIAL_ADMIN_USER` | no | `admin` | Username of the built-in admin account. |
| `AUTOSOCIAL_TZ` | no | `TZ`, then `UTC` | IANA timezone (e.g. `America/New_York`, `Asia/Tokyo`) for schedules, active windows, and the UI clock. |
| `AUTOSOCIAL_DATA_DIR` | no | `/app/data` | Where the SQLite database, settings, thumbnails, and backups live. Mount it as a volume. |
| `AUTOSOCIAL_MEDIA_DIR` | no | `/app/nas_root` | Root of your media library inside the container. |
| `OPENAI_API_KEY` | no | – | Default AI key if none is saved in the UI. |
| `XBOT_AI_MODEL` | no | – | Default AI model name if none is saved in the UI. |
| `CLOUDFLARED_TOKEN` | only with tunnel | – | Cloudflare Tunnel token for the optional `cloudflared` service. |

API keys entered in the UI (Buffer, Bluesky, Telegram, AI) are stored in the data directory, never in the image.

## Media relay for Buffer (optional)

Buffer downloads media from a public URL, so media posts through Buffer need HTTPS access to `/public-media/*`. One way is Cloudflare Tunnel:

1. In Cloudflare Zero Trust, create a tunnel and a public hostname (e.g. `media.example.com`) that points to `http://localhost:8090`.
2. **Restrict the hostname to the path `^/public-media/.*$`** and return 404 for everything else. The admin UI is password-protected, but it should still not be on the internet.
3. Put the tunnel token in `.env` as `CLOUDFLARED_TOKEN` and start with `docker compose --profile tunnel up -d`.
4. In the UI, set the Buffer *public media base URL* to `https://media.example.com`.

Text-only Buffer posts, Bluesky, and Telegram do not need the relay.

## Data, backups, and upgrades

- Everything lives in `./data` (`xbot.db`, settings, thumbnails, backups). Back up this folder.
- The app makes a daily SQLite backup into `data/backups` and keeps the latest few; you can also back up manually in **Settings**.
- Upgrade: `git pull && docker compose up -d --build`. Schema changes are migrated automatically on start.

## Security notes

- Always set a strong `AUTOSOCIAL_ADMIN_PASSWORD`. Basic Auth sends the password on every request, so use HTTPS or keep the UI on your LAN/VPN.
- Never commit `docker-compose.yml`, `.env`, or `data/`.
- Only expose `/public-media/*` to the internet (see above).
- Automated posting may be subject to each platform's terms of service. You are responsible for how you use it.

## License

See [LICENSE](LICENSE).
