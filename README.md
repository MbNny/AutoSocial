# AutoSocial — NAS Social Media Publisher & Scheduler

A self-hosted social media scheduling, NAS media auto-fetching, deduplication, and analytics dashboard built with **FastAPI**, **APScheduler**, and **SQLite**. Designed to run on Synology / Linux NAS via Docker.

## Features

- **X (Twitter) via Buffer GraphQL API**: Schedule and publish text, images, and videos to multiple X channels through Buffer without browser automation risk.
- **Bluesky Direct Publishing (AT Protocol)**: Native AT Protocol integration using App Passwords (text with link/hashtag facets, auto-compressed images, video uploads via `video.bsky.app`, and `com.atproto.label.defs#selfLabels` adult/sensitive content self-labeling).
- **Telegram Direct Publishing**: Send NAS media directly to Telegram channels/chats.
- **NAS Auto-Watch Engine**:
  - Recursive folder scanning (automatically skips `@eaDir`, `#recycle`, and hidden files).
  - SHA-256 deduplication (`used_fingerprints` + `fp_cache`).
  - `ffprobe` video duration filter (skips videos longer than 140s / 2:20).
  - Flexible scheduling: interval mode (`minutes` / `hours` / `days` / `weeks` / `months`) with overnight active windows (e.g., `20:00~01:00`) or fixed daily time slots.
- **Content & AI Tools**: Multi-caption `---` pools, categorized text asset library with cooldown tracking, version history, and AI-assisted copywriting.
- **Queue, History & Analytics**: Separate pending queue and searchable post history, plus engagement syncing (`likes`, `reposts`, `replies`, `views`) and top-performing media rankings with one-click repost.
- **Restricted Public Media Relay**: Generates 48-hour temporary tokens at `/public-media/{token}` (supporting `GET`, `HEAD`, and HTTP `Range`) so Buffer can fetch NAS media through a Cloudflare Tunnel while keeping all admin routes private on LAN.

## Quick Start

1. Copy the example Compose file and set your Cloudflare Tunnel token (if using Buffer media relay):
   ```bash
   cp docker-compose.example.yml docker-compose.yml
   export CLOUDFLARED_TOKEN="your-cloudflare-tunnel-token"
   ```
2. Update the NAS media volume mount in `docker-compose.yml` if your media root is not `/volume1`.
3. Build and start:
   ```bash
   docker compose up -d --build
   ```
4. Open `http://<your-nas-ip>:8090` in your browser and configure your Buffer API key, Bluesky App Password, or Telegram bot in **Settings**.

## Security Notes

- Never commit `docker-compose.yml`, `.env`, or `data/` (which contains `xbot.db`, API keys, and tokens).
- If exposing `/public-media/*` via Cloudflare Tunnel, restrict the tunnel ingress rule strictly to `^/public-media/.*$` and return `404` for all other paths.
